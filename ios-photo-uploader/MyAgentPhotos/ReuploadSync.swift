import Foundation
import Photos
import SwiftUI

/// 🔁 USB 손상 파일 재전송 요청 한 건 (GET /api/phone/reupload-needed)
///
/// USB 자동 복사가 원본을 손상시킨 사진(예: iPhone_USB_손상의심/…) 자리에, 아이폰 사진 보관함의 무손상 원본을
/// 다시 보내 서버의 손상본을 대체합니다.
///  · mapped(matched) — 이 기기가 예전에 올렸던 사진: PHAsset.localIdentifier(assetId)를 압니다.
///  · search          — 이 기기에 asset 매핑이 없는 요청: 촬영 시각(±2초)과 원본 파일 이름으로 보관함을 찾아봅니다.
struct ReuploadTarget: Identifiable, Equatable, Sendable {
    let id: Int
    let fileName: String
    let sizeBytes: Int64
    let takenAt: String            // ISO8601 (예: 2026-06-03T12:35:31+09:00)
    let assetId: String?           // matched — PHAsset.localIdentifier (search 는 nil)
    let expectedSha256: String?    // 정상본으로 알던 SHA-256 (있으면 업로드 전에 앱에서도 대조)
    let mapped: Bool

    init?(json: [String: Any], mapped: Bool) {
        guard let id = json["id"] as? Int, let name = json["file_name"] as? String else { return nil }
        self.id = id
        self.fileName = name
        self.sizeBytes = (json["size_bytes"] as? NSNumber)?.int64Value ?? 0
        self.takenAt = json["taken_at"] as? String ?? ""
        self.assetId = json["asset_id"] as? String
        let expected = json["expected_sha256"] as? String
        self.expectedSha256 = (expected?.isEmpty == false) ? expected?.lowercased() : nil
        self.mapped = mapped
    }

    /// 촬영 시각(ISO8601, 오프셋 포함) → Date
    var takenDate: Date? {
        guard !takenAt.isEmpty else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        if let date = formatter.date(from: takenAt) { return date }
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.date(from: takenAt)
    }
}

/// 재전송 실행 결과 요약
struct ReuploadSummary {
    var total = 0
    var uploaded = 0
    var notFound = 0
    var failed = 0
    var cancelled = false

    var headline: String {
        var text = "재전송 \(uploaded)개 완료"
        if notFound > 0 { text += " · 보관함에 없음 \(notFound)개" }
        if failed > 0 { text += " · 실패 \(failed)개" }
        if cancelled { text += " · 중도 취소됨" }
        return text
    }
}

/// 🔁 USB 손상 파일 재전송 — 수동 버튼으로 실행합니다.
///
/// · checkReuploadNeeded(): GET api/phone/reupload-needed?device_id=… → matched + search 목록을 받아 화면에 표시
/// · runReupload(): 각 요청마다 보관함에서 원본을 찾아(메인 스레드 밖 Task.detached — PHAssetResource 조회가 무거움)
///   원본을 그대로 PUT api/phone/upload + X-Reupload-Id: <id> 로 다시 보냅니다.
///   · 전송 완료 기록(ledger)과 무관하게 처리하고, 동영상 전송 설정(includeVideos)과도 무관합니다
///   · 이름·크기·정상본 SHA-256 을 앱에서 한 번 더 확인한 뒤 보내고, 못 찾으면 reupload-report(not_found),
///     내보내기·검증 실패는 reupload-report(failed)로 알립니다
///   · 서버가 200(saved|duplicate) 또는 409 reupload_done 으로 답하면 완료로 셉니다
@MainActor
final class ReuploadSync: ObservableObject {
    static let shared = ReuploadSync()

    @Published private(set) var checking = false
    /// 한 번이라도 서버에서 목록을 받아 왔는지 (확인 전 표시용)
    @Published private(set) var checked = false
    @Published private(set) var running = false
    @Published private(set) var matched: [ReuploadTarget] = []
    @Published private(set) var search: [ReuploadTarget] = []
    @Published private(set) var processed = 0
    @Published private(set) var total = 0
    @Published private(set) var status = ""
    @Published private(set) var lastError: String?
    @Published private(set) var summary: ReuploadSummary?

    var neededCount: Int { matched.count + search.count }

    private var task: Task<Void, Never>?

    // MARK: - 서버 목록

    /// 대기 중인 재전송 요청(matched + search)을 서버에서 받아 옵니다. 전송 화면을 열거나 당겨서 새로고침할 때 부릅니다.
    func checkReuploadNeeded() async {
        guard !checking, !running else { return }
        guard AppSettings.shared.transport == .api,
              let routes = AppSettings.shared.apiRoutes,
              let cfg = AppSettings.shared.config else { return }
        checking = true
        defer {
            checking = false
            checked = true
        }
        guard let endpoint = await CleanupAPI.resolveEndpoint(routes) else {
            lastError = "서버 주소를 확인할 수 없습니다"
            return
        }
        do {
            try await loadNeeded(cfg: cfg, endpoint: endpoint)
        } catch {
            lastError = "재전송 목록을 받지 못했습니다: \(error.localizedDescription)"
        }
    }

    private func loadNeeded(cfg: UploadConfig, endpoint: APIEndpoint) async throws {
        guard var comps = URLComponents(url: endpoint.serverURL.appendingPathComponent("api/phone/reupload-needed"),
                                        resolvingAgainstBaseURL: false) else {
            throw UploadError.server("서버 주소가 올바르지 않습니다")
        }
        comps.queryItems = [URLQueryItem(name: "device_id", value: cfg.deviceId)]
        guard let url = comps.url else { throw UploadError.server("서버 주소가 올바르지 않습니다") }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 30
        req.cachePolicy = .reloadIgnoringLocalCacheData
        CleanupAPI.applyAuth(&req, endpoint)
        let (data, response) = try await URLSession.lanTrust.data(for: req)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        guard status == 200 else {
            throw UploadError.server(json["error"] as? String ?? "HTTP \(status)")
        }
        matched = (json["matched"] as? [[String: Any]] ?? []).compactMap { ReuploadTarget(json: $0, mapped: true) }
        search = (json["search"] as? [[String: Any]] ?? []).compactMap { ReuploadTarget(json: $0, mapped: false) }
        lastError = nil
    }

    // MARK: - 재전송 실행 (수동 버튼)

    func runReupload() {
        guard !running else { return }
        task = Task { [weak self] in await self?.run() }
    }

    func cancel() {
        guard running else { return }
        status = "취소하는 중…"
        task?.cancel()
    }

    private func run() async {
        running = true
        processed = 0
        total = 0
        summary = nil
        lastError = nil
        status = "재전송 준비 중…"
        defer {
            running = false
            task = nil
        }

        guard AppSettings.shared.transport == .api else {
            lastError = "재전송은 myAgent 전송 방식에서만 쓸 수 있습니다"
            status = ""
            return
        }
        guard let routes = AppSettings.shared.apiRoutes, let cfg = AppSettings.shared.config else {
            lastError = "설정에서 서버 주소와 업로드 토큰을 입력하세요"
            status = ""
            return
        }
        let auth = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        guard auth == .authorized || auth == .limited else {
            lastError = "사진 접근 권한이 필요합니다"
            status = ""
            return
        }
        guard let endpoint = await CleanupAPI.resolveEndpoint(routes) else {
            lastError = "서버 주소를 확인할 수 없습니다"
            status = ""
            return
        }

        // 서버의 최신 대기 목록으로 다시 채웁니다 (그사이 다른 기기가 끝낸 요청은 빠짐)
        do {
            try await loadNeeded(cfg: cfg, endpoint: endpoint)
        } catch {
            lastError = "재전송 목록을 받지 못했습니다: \(error.localizedDescription)"
            status = ""
            return
        }
        let targets = matched + search
        total = targets.count
        guard !targets.isEmpty else {
            status = "재전송할 사진이 없습니다"
            summary = ReuploadSummary()
            return
        }

        var result = ReuploadSummary()
        result.total = targets.count
        var stopLoopFlag = false
        for (index, target) in targets.enumerated() {
            if Task.isCancelled {
                result.cancelled = true
                break
            }
            status = "\(target.fileName) 찾는 중…"
            // PHAssetResource.assetResources 는 사진마다 무거워 메인 스레드에서 부르면 화면이 멈춥니다 → Task.detached
            let asset = await Task.detached(priority: .userInitiated) {
                ReuploadSync.findAsset(for: target)
            }.value
            guard let asset else {
                result.notFound += 1
                await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target,
                             result: "not_found", message: "아이폰 보관함에 없음")
                processed = index + 1
                continue
            }

            status = "\(target.fileName) 재전송 중…"
            let file: ExportedFile
            do {
                file = try await PhotoExporter.export(asset)
            } catch {
                result.failed += 1
                let message = "원본 내보내기 실패: \(error.localizedDescription)"
                lastError = "\(target.fileName): \(message)"
                await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target, result: "failed", message: message)
                processed = index + 1
                continue
            }
            defer { try? FileManager.default.removeItem(at: file.url) }

            // 보내기 전에 앱에서도 한 번 확인 — 엉뚱한 파일(손상본 등)을 큰 동영상째 보내지 않도록
            if file.size != target.sizeBytes {
                result.failed += 1
                let message = "파일 크기가 재전송 요청과 다릅니다 (요청 \(target.sizeBytes), 아이폰 \(file.size))"
                lastError = "\(target.fileName): \(message)"
                await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target, result: "failed", message: message)
                processed = index + 1
                continue
            }
            if let expected = target.expectedSha256, expected != file.sha256.lowercased() {
                result.failed += 1
                let message = "아이폰 보관함의 파일이 정상본 SHA-256 과 다릅니다"
                lastError = "\(target.fileName): \(message)"
                await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target, result: "failed", message: message)
                processed = index + 1
                continue
            }

            var stopLoop = false
            do {
                let outcome = try await sendReupload(endpoint: endpoint, cfg: cfg, target: target,
                                                     assetId: asset.localIdentifier, createdAt: asset.creationDate,
                                                     file: file)
                switch outcome {
                case .done:
                    result.uploaded += 1
                    Uploader.shared.markReuploaded(asset.localIdentifier)
                case .failed(let message):
                    result.failed += 1
                    lastError = "\(target.fileName): \(message)"
                    await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target,
                                 result: "failed", message: message)
                case .offline(let message):
                    result.failed += 1
                    lastError = "\(target.fileName): \(message)"
                    status = "서버 연결을 기다리는 중 — \(message)"
                    stopLoop = true   // 연결이 끊기면 나머지는 다음에 다시 시도
                }
            } catch {
                result.failed += 1
                lastError = "\(target.fileName): \(error.localizedDescription)"
                await report(endpoint: endpoint, deviceId: cfg.deviceId, target: target,
                             result: "failed", message: error.localizedDescription)
            }
            processed = index + 1
            if stopLoop { stopLoopFlag = true; break }
        }
        if Task.isCancelled { result.cancelled = true }
        summary = result
        status = result.cancelled ? "취소됨 — 여기까지 처리한 결과입니다" : "완료"
        // 남은 대기 목록을 다시 받아 화면 숫자를 맞춥니다 (통신이 안 되면 그대로 둠)
        if !result.cancelled && !stopLoopFlag {
            do { try await loadNeeded(cfg: cfg, endpoint: endpoint) } catch { /* 목록 갱신 실패는 무시 */ }
        }
    }

    // MARK: - 보관함에서 원본 찾기

    /// 재전송 대상 사진을 아이폰 사진 보관함에서 찾습니다. (메인 스레드 밖에서 실행)
    ///  1) asset_id(PHAsset.localIdentifier)가 있으면 그 사진 — iCloud 에만 있어도 잡힙니다
    ///  2) 없거나 그 사진이 보관함에 없으면 촬영 시각 ±2초 범위에서 PHAssetResource.originalFilename 이
    ///     파일 이름과 같은 사진 (대소문자 무시)
    nonisolated static func findAsset(for target: ReuploadTarget) -> PHAsset? {
        if let localId = target.assetId, !localId.isEmpty {
            let fetched = PHAsset.fetchAssets(withLocalIdentifiers: [localId], options: nil)
            if let asset = fetched.firstObject { return asset }
        }
        guard let date = target.takenDate else { return nil }
        let options = PHFetchOptions()
        options.predicate = NSPredicate(format: "creationDate >= %@ AND creationDate <= %@",
                                        date.addingTimeInterval(-2) as NSDate,
                                        date.addingTimeInterval(2) as NSDate)
        let candidates = PHAsset.fetchAssets(with: options)
        var found: PHAsset?
        candidates.enumerateObjects { asset, _, stop in
            let name = PhotoExporter.primaryResource(for: asset)?.originalFilename ?? ""
            if name.caseInsensitiveCompare(target.fileName) == .orderedSame {
                found = asset
                stop.pointee = true
            }
        }
        return found
    }

    // MARK: - 서버 통신

    private enum SendOutcome {
        case done
        case failed(String)
        case offline(String)
    }

    /// 원본 파일을 PUT api/phone/upload + X-Reupload-Id 로 보냅니다 (수동 실행이라 포그라운드 세션 · 진행률 표시).
    private func sendReupload(endpoint: APIEndpoint, cfg: UploadConfig, target: ReuploadTarget,
                              assetId: String, createdAt: Date?, file: ExportedFile) async throws -> SendOutcome {
        var req = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/phone/upload"))
        req.httpMethod = "PUT"
        req.timeoutInterval = 60 * 60
        let cellular = cfg.allowCellular && AppSettings.shared.allowCellular
        req.allowsCellularAccess = cellular
        req.allowsExpensiveNetworkAccess = cellular
        req.allowsConstrainedNetworkAccess = cellular
        CleanupAPI.applyAuth(&req, endpoint)
        req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        req.setValue(ReuploadSync.enc(cfg.deviceId), forHTTPHeaderField: "X-Device-Id")
        req.setValue(ReuploadSync.enc(cfg.deviceName), forHTTPHeaderField: "X-Device-Name")
        req.setValue(ReuploadSync.enc(assetId), forHTTPHeaderField: "X-Asset-Id")
        req.setValue(ReuploadSync.enc(file.fileName), forHTTPHeaderField: "X-File-Name")
        req.setValue(file.sha256, forHTTPHeaderField: "X-Content-Sha256")
        req.setValue(String(target.id), forHTTPHeaderField: "X-Reupload-Id")
        if let date = createdAt ?? target.takenDate {
            req.setValue(ReuploadSync.enc(ISO8601DateFormatter().string(from: date)), forHTTPHeaderField: "X-Created-At")
        }
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.lanTrust.upload(for: req, fromFile: file.url)
        } catch let error as URLError where [.cannotConnectToHost, .networkConnectionLost, .timedOut, .cannotFindHost,
                                             .dnsLookupFailed, .notConnectedToInternet].contains(error.code) {
            return .offline(error.localizedDescription)
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        let result = json["status"] as? String
        if status == 200, let result, ["saved", "duplicate", "already"].contains(result) {
            return .done
        }
        if status == 409 {
            let code = json["code"] as? String ?? ""
            if code == "reupload_done" || code == "reupload_unknown" { return .done }   // 그사이 처리됨 → 할 일 없음
            if code == "reupload_bad_id" { return .failed(json["error"] as? String ?? "재전송 요청 번호 오류") }
            return .failed(json["error"] as? String ?? "재전송 검증 실패 (\(code))")
        }
        if status == 503 && json["error"] == nil { return .offline("서버가 잠시 쉬는 중") }
        return .failed(json["error"] as? String ?? "서버 오류 \(status)")
    }

    /// 실패·찾지 못함을 서버에 알립니다 (요청은 pending 으로 남아 다른 기기가 계속 시도할 수 있음).
    private func report(endpoint: APIEndpoint, deviceId: String, target: ReuploadTarget, result: String,
                        message: String) async {
        let body: [String: Any] = ["device_id": deviceId, "id": target.id, "result": result,
                                   "message": String(message.prefix(500))]
        var req = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/phone/reupload-report"))
        req.httpMethod = "POST"
        req.timeoutInterval = 30
        CleanupAPI.applyAuth(&req, endpoint)
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        _ = try? await URLSession.lanTrust.data(for: req)
    }

    /// HTTP 헤더는 ASCII 만 되므로 한글 파일 이름 등은 퍼센트 인코딩 (서버가 되돌림)
    private static let headerSafe = CharacterSet(charactersIn:
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

    private static func enc(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: headerSafe) ?? value
    }
}
