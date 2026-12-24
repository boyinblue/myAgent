import AVFoundation
import SwiftUI
import UIKit

/// 대시보드 관리자 화면이 만든 1회용 페어링 QR 코드의 내용.
/// QR 에는 토큰 원문이 없고, 짧은 1회용 코드(5분 만료)와 주소만 들어 있습니다.
struct PairingPayload: Equatable {
    let code: String
    let lan: String
    let ext: String

    /// `{"v":1,"type":"myagent-pair","code":"...","lan":"http://...","ext":"https://..."}`
    static func parse(_ raw: String) -> PairingPayload? {
        guard let data = raw.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let type = (json["type"] as? String) ?? ""
        guard type == "myagent-pair" else { return nil }
        let code = ((json["code"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !code.isEmpty else { return nil }
        let lan = ((json["lan"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let ext = ((json["ext"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !lan.isEmpty || !ext.isEmpty else { return nil }
        return PairingPayload(code: code, lan: lan, ext: ext)
    }
}

/// 1회용 코드를 서버에서 사진 업로드 토큰으로 교환합니다. 집 LAN 주소를 먼저 시도하고, 닿지 않으면 외부 주소를 씁니다.
enum PairingExchange {
    struct Result {
        let token: String
        let lanURL: String
        let externalURL: String
    }

    enum ExchangeError: LocalizedError {
        case rejected(String)
        case unreachable

        var errorDescription: String? {
            switch self {
            case .rejected(let message): return message
            case .unreachable: return "서버에 연결하지 못했습니다. 집 와이파이인지 확인하거나 대시보드에서 새 QR 코드를 받아 주세요."
            }
        }
    }

    static func exchange(payload: PairingPayload) async -> Swift.Result<Result, ExchangeError> {
        let bases = [payload.lan, payload.ext].filter { !$0.isEmpty }
        var lastError: ExchangeError = .unreachable
        for (index, base) in bases.enumerated() {
            let isExternal = index > 0 && !base.isEmpty && base == payload.ext
            do {
                let result = try await post(base: base, code: payload.code, timeout: isExternal ? 8 : 4)
                return .success(result)
            } catch let error as ExchangeError {
                lastError = error
                if case .rejected(let message) = error {
                    // 404·410·429 처럼 서버가 코드를 거절한 응답이면 다른 주소로 다시 시도해도 결과가 같습니다.
                    if message.contains("코드") { return .failure(error) }
                }
            } catch is CancellationError {
                return .failure(.unreachable)
            } catch {
                lastError = .unreachable
            }
        }
        return .failure(lastError)
    }

    private static func post(base: String, code: String, timeout: TimeInterval) async throws -> Result {
        guard let baseURL = APIRoutes.normalize(base) else { throw ExchangeError.unreachable }
        var req = URLRequest(url: baseURL.appendingPathComponent("api/phone/pairing/exchange"))
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if baseURL.host?.lowercased().contains("ngrok") == true {
            req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning")
        }
        req.httpBody = try JSONSerialization.data(withJSONObject: ["code": code])

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.lanTrust.data(for: req)
        } catch {
            throw ExchangeError.unreachable
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if status == 200, let token = json?["token"] as? String, !token.isEmpty {
            return Result(token: token,
                          lanURL: (json?["lan_url"] as? String) ?? base,
                          externalURL: (json?["external_url"] as? String) ?? "")
        }
        if let message = json?["error"] as? String, !message.isEmpty {
            throw ExchangeError.rejected(message)
        }
        if status == 0 { throw ExchangeError.unreachable }
        throw ExchangeError.rejected("서버가 연결 정보를 거절했습니다 (HTTP \(status))")
    }
}

/// AVFoundation 카메라로 QR 코드를 읽는 화면 (UIKit 컨트롤러를 SwiftUI 에 감쌉니다).
struct QRScannerView: UIViewControllerRepresentable {
    let onCode: (String) -> Void

    func makeUIViewController(context: Context) -> QRScannerViewController {
        let controller = QRScannerViewController()
        controller.onCode = onCode
        return controller
    }

    func updateUIViewController(_ uiViewController: QRScannerViewController, context: Context) {}
}

final class QRScannerViewController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    var onCode: ((String) -> Void)?

    private let session = AVCaptureSession()
    private let sessionQueue = DispatchQueue(label: "com.myagent.photos.qr-session")
    private var previewLayer: AVCaptureVideoPreviewLayer?
    private var handled = false

    private let hintLabel = UILabel()
    private let permissionLabel = UILabel()
    private let settingsButton = UIButton(type: .system)
    private let frameView = UIView()

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black
        setupOverlay()
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            startScanning()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { [weak self] granted in
                DispatchQueue.main.async {
                    if granted { self?.startScanning() } else { self?.showPermissionMessage() }
                }
            }
        default:
            showPermissionMessage()
        }
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        stopScanning()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        previewLayer?.frame = view.bounds
        let side = min(view.bounds.width, view.bounds.height) * 0.68
        frameView.frame = CGRect(x: (view.bounds.width - side) / 2,
                                 y: (view.bounds.height - side) / 2, width: side, height: side)
        frameView.layer.borderWidth = 3
        frameView.layer.borderColor = UIColor.white.withAlphaComponent(0.9).cgColor
        frameView.layer.cornerRadius = 18
    }

    private func setupOverlay() {
        frameView.backgroundColor = .clear
        frameView.isUserInteractionEnabled = false
        view.addSubview(frameView)

        hintLabel.text = "대시보드의 QR 코드를 사각형 안에 맞춰 주세요"
        hintLabel.textColor = .white
        hintLabel.font = .preferredFont(forTextStyle: .footnote)
        hintLabel.textAlignment = .center
        hintLabel.numberOfLines = 0
        hintLabel.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(hintLabel)
        NSLayoutConstraint.activate([
            hintLabel.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 20),
            hintLabel.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -20),
            hintLabel.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -20),
        ])

        permissionLabel.text = "QR 코드를 찍으려면 카메라 접근 권한이 필요합니다.\n설정에서 카메라를 허용하거나, 위의 주소와 토큰을 직접 입력해 주세요."
        permissionLabel.textColor = .white
        permissionLabel.font = .preferredFont(forTextStyle: .footnote)
        permissionLabel.textAlignment = .center
        permissionLabel.numberOfLines = 0
        permissionLabel.translatesAutoresizingMaskIntoConstraints = false
        permissionLabel.isHidden = true
        view.addSubview(permissionLabel)

        settingsButton.setTitle("설정 열기", for: .normal)
        settingsButton.translatesAutoresizingMaskIntoConstraints = false
        settingsButton.isHidden = true
        settingsButton.addTarget(self, action: #selector(openSettings), for: .touchUpInside)
        view.addSubview(settingsButton)

        NSLayoutConstraint.activate([
            permissionLabel.centerYAnchor.constraint(equalTo: view.centerYAnchor),
            permissionLabel.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 24),
            permissionLabel.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -24),
            settingsButton.topAnchor.constraint(equalTo: permissionLabel.bottomAnchor, constant: 12),
            settingsButton.centerXAnchor.constraint(equalTo: view.centerXAnchor),
        ])
    }

    private func showPermissionMessage() {
        hintLabel.isHidden = true
        frameView.isHidden = true
        permissionLabel.isHidden = false
        settingsButton.isHidden = false
    }

    @objc private func openSettings() {
        if let url = URL(string: UIApplication.openSettingsURLString) {
            UIApplication.shared.open(url)
        }
    }

    private func startScanning() {
        hintLabel.isHidden = false
        frameView.isHidden = false
        permissionLabel.isHidden = true
        settingsButton.isHidden = true
        if previewLayer == nil {
            configureSession()
        }
        sessionQueue.async { [weak self] in
            guard let self else { return }
            if !self.session.isRunning { self.session.startRunning() }
        }
    }

    private func stopScanning() {
        sessionQueue.async { [weak self] in
            guard let self else { return }
            if self.session.isRunning { self.session.stopRunning() }
        }
    }

    private func configureSession() {
        guard let device = AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: device),
              session.canAddInput(input) else { return }
        session.beginConfiguration()
        session.addInput(input)
        let output = AVCaptureMetadataOutput()
        if session.canAddOutput(output) {
            session.addOutput(output)
            output.setMetadataObjectsDelegate(self, queue: .main)
            if output.availableMetadataObjectTypes.contains(.qr) {
                output.metadataObjectTypes = [.qr]
            }
        }
        session.commitConfiguration()

        let layer = AVCaptureVideoPreviewLayer(session: session)
        layer.videoGravity = .resizeAspectFill
        layer.frame = view.bounds
        view.layer.insertSublayer(layer, at: 0)
        previewLayer = layer
    }

    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput metadataObjects: [AVMetadataObject],
                        from connection: AVCaptureConnection) {
        guard !handled else { return }
        guard let object = metadataObjects.first as? AVMetadataMachineReadableCodeObject,
              object.type == .qr, let value = object.stringValue else { return }
        handled = true
        stopScanning()
        onCode?(value)
    }
}

/// 설정 화면에서 여는 QR 스캔 시트 — 스캔한 1회용 코드를 토큰으로 바꿔 설정에 자동 저장합니다.
struct QRCodePairingSheet: View {
    @EnvironmentObject var settings: AppSettings
    @Environment(\.dismiss) private var dismiss
    @State private var status = "QR 코드를 준비하는 중…"
    @State private var working = false
    @State private var failed = false
    @State private var scanGeneration = 0

    var body: some View {
        NavigationStack {
            VStack(spacing: 12) {
                ZStack {
                    QRScannerView { raw in handleScan(raw) }
                        .id(scanGeneration)
                        .clipShape(RoundedRectangle(cornerRadius: 16))
                    if working {
                        Color.black.opacity(0.45)
                        ProgressView("연결하는 중…")
                            .tint(.white)
                            .foregroundStyle(.white)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)

                Text(status)
                    .font(.footnote)
                    .foregroundStyle(failed ? Color.orange : Color.secondary)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 16)

                if failed {
                    Button("다시 스캔하기") {
                        failed = false
                        working = false
                        status = "QR 코드를 사각형 안에 맞춰 주세요"
                        scanGeneration += 1
                    }
                    .padding(.bottom, 8)
                }
            }
            .background(Color(.systemBackground))
            .navigationTitle("QR 코드로 연결")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("닫기") { dismiss() }
                }
            }
        }
    }

    private func handleScan(_ raw: String) {
        guard !working else { return }
        guard let payload = PairingPayload.parse(raw) else {
            status = "myAgent QR 코드가 아닙니다. 대시보드 설정 → 아이폰 앱 QR 연결에서 QR 코드를 다시 띄워 주세요."
            failed = true
            scanGeneration += 1
            return
        }
        working = true
        failed = false
        status = "서버에서 업로드 토큰을 받는 중…"
        Task {
            let result = await PairingExchange.exchange(payload: payload)
            await MainActor.run {
                working = false
                switch result {
                case .success(let info):
                    apply(info, fallback: payload)
                case .failure(let error):
                    status = error.localizedDescription
                    failed = true
                    scanGeneration += 1
                }
            }
        }
    }

    private func apply(_ info: PairingExchange.Result, fallback payload: PairingPayload) {
        settings.transport = .api
        let lan = info.lanURL.isEmpty ? payload.lan : info.lanURL
        let ext = info.externalURL.isEmpty ? payload.ext : info.externalURL
        if !lan.isEmpty { settings.serverURL = lan }
        if !ext.isEmpty { settings.externalURL = ext }
        settings.token = info.token
        WidgetBridge.syncSettings()
        Task { @MainActor in
            let outcome = await Uploader.shared.ping()
            status = "연결 완료 ✓ \(outcome)"
            if outcome.hasPrefix("실패") {
                failed = true
            } else {
                status = "연결 완료 ✓ 집 LAN 주소·외부 주소·토큰이 저장되었습니다."
                dismiss()
            }
        }
    }
}
