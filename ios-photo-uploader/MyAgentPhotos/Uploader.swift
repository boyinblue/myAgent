import Foundation
import Photos
import UIKit

/// 백그라운드 URLSession 의 응답을 모아 두는 델리게이트 (URLSession 이 자기 큐에서 부릅니다)
final class SessionDelegate: NSObject, URLSessionDataDelegate {
    private let lock = NSLock()
    private var buffers: [Int: Data] = [:]
    var onComplete: (@Sendable (_ info: String?, _ status: Int, _ body: Data, _ error: Error?) -> Void)?
    var onFinishEvents: (@Sendable () -> Void)?
    var onProgress: (@Sendable (_ info: String?, _ sent: Int64, _ total: Int64) -> Void)?

    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        onProgress?(task.taskDescription, totalBytesSent, totalBytesExpectedToSend)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        lock.lock()
        buffers[dataTask.taskIdentifier, default: Data()].append(data)
        lock.unlock()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lock.lock()
        let body = buffers.removeValue(forKey: task.taskIdentifier) ?? Data()
        lock.unlock()
        let status = (task.response as? HTTPURLResponse)?.statusCode ?? 0
        onComplete?(task.taskDescription, status, body, error)
    }

    func urlSessionDidFinishEvents(forBackgroundURLSession session: URLSession) {
        onFinishEvents?()
    }

    // 사설 LAN 자체 서명 HTTPS(https://192.168.x.x)만 허용 — 외부 ngrok 주소는 기본 TLS 검증 유지
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        LANTrustDelegate.handle(challenge, completionHandler: completionHandler)
    }
}

/// 업로드 작업 하나에 붙여 두는 정보 (앱이 꺼졌다 켜져도 task.taskDescription 으로 복구)
struct TaskInfo: Codable {
    let assetId: String
    let file: String       // Outbox 안의 임시 파일 이름
    let fileName: String   // 원래 파일 이름 (화면 표시용)
}

/// 설정 화면의 기록 동기화 동작
enum RecordSyncMode: Equatable {
    case resync   // 서버 기록과 다시 맞추기 (로컬 기록은 유지)
    case reset    // 로컬 기록을 완전히 비운 뒤 서버 기록으로 다시 채우기
}

/// 사진 보관함 → myAgent 서버 전송을 맡습니다.
///
/// 같은 사진을 두 번 보내지 않는 장치:
///  1. UploadLedger: 서버가 받았다고 답한 사진은 다시 꺼내지 않음
///  2. 앱 시작 시 백그라운드 세션에 남은 작업을 읽어 "보내는 중"으로 표시 → 다시 큐에 넣지 않음
///  3. 앱을 새로 설치하면(기록이 비어 있음) 서버의 /api/phone/known 으로 이미 받은 사진을 먼저 받아 옴
///  4. 서버도 (기기 ID, 사진 ID)와 내용 SHA-256 으로 한 번 더 걸러 같은 파일을 다시 저장하지 않음
@MainActor
final class Uploader: NSObject, ObservableObject, PHPhotoLibraryChangeObserver {
    static let shared = Uploader()
    static let sessionId = "com.myagent.photos.upload"

    @Published private(set) var authorization = PHPhotoLibrary.authorizationStatus(for: .readWrite)
    @Published private(set) var totalAssets = 0
    @Published private(set) var uploadedCount = 0
    @Published private(set) var pendingCount = 0
    @Published private(set) var inFlightNames: [String: String] = [:]
    /// 사진별 전송 진행률 0~1. 값이 없으면 아직 준비 중(원본 꺼내기·iCloud 내려받기)
    @Published private(set) var progress: [String: Double] = [:]
    @Published private(set) var message = ""
    @Published private(set) var lastError: String?
    @Published private(set) var savedThisRun = 0
    @Published private(set) var duplicateThisRun = 0
    /// 지금 연결에 쓰는 경로 ("집 Wi-Fi" / "외부 ngrok" / "확인 전") — 화면 상태 표시용
    @Published private(set) var routeLabel = "확인 전"
    /// 설정 화면의 ‘서버 기록과 다시 맞추기’ · ‘로컬 기록 초기화 후 다시 맞추기’ 진행 상태
    @Published private(set) var recordSyncMode: RecordSyncMode?
    @Published private(set) var recordSyncStatus = ""
    @Published private(set) var recordSyncError: String?
    /// 기록 다시 맞추기·초기화가 진행 중인지 (버튼 스피너·비활성화용)
    var recordSyncRunning: Bool { recordSyncMode != nil }
    /// 화면 자동 잠금 방지(isIdleTimerDisabled)를 켤 조건: 앱이 활성이고 전송 중이며 설정이 켜져 있을 때
    private var appInForeground = true

    // 앱이 멈춰 있는 동안에도 iOS 가 이어서 보내도록 사진을 미리 꺼내 넉넉히 맡겨 둡니다.
    // 실제로 동시에 보내는 수는 세션의 httpMaximumConnectionsPerHost 로 따로 묶습니다.
    private static let maxConnections = 2                       // 동시에 전송하는 수
    private static let maxPreparing = 2                         // 동시에 보관함에서 꺼내는 수
    private static let maxHanded = 200                          // iOS 에 맡겨 두는 최대 장수
    private static let maxHandedBytes: Int64 = 2_000_000_000    // 맡겨 둔 임시 파일 합계 상한
    private static let minFreeBytes: Int64 = 1_000_000_000      // 여유 공간이 이보다 적으면 예전처럼 2개씩만
    private static let refillLimit: TimeInterval = 20           // iOS 가 잠깐 깨웠을 때 다음 묶음을 채우는 최대 시간
    private let ledger = UploadLedger()
    private let delegate = SessionDelegate()
    private var queue: [String] = []
    private var inFlight = Set<String>()      // 꺼내는 중 + iOS 에 맡긴 것
    private var preparing = Set<String>()     // 그중 아직 보관함에서 꺼내는 중인 것
    private var handedBytes: [String: Int64] = [:]   // 맡긴 임시 파일 크기
    private var failures: [String: Int] = [:]
    private var savedSinceReport = 0
    @Published private var syncing = false
    @Published private var waitingRetry = false   // 서버가 잠시 응답하지 않아 조금 뒤 다시 시도하려고 기다리는 중
    private var retryTask: Task<Void, Never>?
    private var retryDelay: TimeInterval = 10
    private var stopped = false
    private var tasksRestored = false
    private var started = false
    private var backgroundCompletion: (() -> Void)?
    private var backgroundEventsDone = false
    private var refillDone = false
    private var refillRound = 0   // 앞선 깨우기의 시간 제한이 다음 깨우기를 일찍 끝내지 않도록 구분
    private var activeEndpoint: APIEndpoint?   // 지금 선택한 주소 (집 LAN 또는 외부 ngrok)
    private static let lanProbeTimeout: TimeInterval = 2.5
    private var idleWaiters: [CheckedContinuation<Void, Never>] = []
    private var libraryChangeWork: Task<Void, Never>?
    @Published private var remoteActive = false
    private var remoteControl: TransferControl?   // SMB·SFTP·FTP 로 지금 보내는 파일을 멈추는 스위치

    private lazy var session: URLSession = {
        let cfg = URLSessionConfiguration.background(withIdentifier: Self.sessionId)
        cfg.sessionSendsLaunchEvents = true
        cfg.isDiscretionary = false
        cfg.httpMaximumConnectionsPerHost = Self.maxConnections   // 많이 맡겨도 서버·Wi-Fi 부담은 그대로
        cfg.allowsCellularAccess = true          // 요청마다 설정에 맞게 다시 제한합니다
        cfg.timeoutIntervalForResource = 60 * 60 * 24 * 3
        return URLSession(configuration: cfg, delegate: delegate, delegateQueue: nil)
    }()

    private override init() {
        super.init()
        uploadedCount = ledger.count
    }

    // MARK: - 시작

    func start() {
        guard !started else { return }
        started = true
        delegate.onComplete = { [weak self] info, status, body, error in
            let errorText = error.map { ($0 as NSError).localizedDescription }
            let cancelled = (error as? URLError)?.code == .cancelled
            let offline: Set<URLError.Code> = [.cannotConnectToHost, .networkConnectionLost, .timedOut, .cannotFindHost,
                                               .dnsLookupFailed, .notConnectedToInternet]
            let unreachable = (error as? URLError).map { offline.contains($0.code) } ?? false
            Task { @MainActor in
                self?.finished(info: info, status: status, body: body, errorText: errorText, cancelled: cancelled,
                               unreachable: unreachable)
            }
        }
        delegate.onProgress = { [weak self] info, sent, total in
            Task { @MainActor in
                guard let self, let info, let id = self.decode(info)?.assetId else { return }
                self.report(id, sent: sent, total: total)
            }
        }
        delegate.onFinishEvents = { [weak self] in
            Task { @MainActor in
                self?.backgroundEventsDone = true
                self?.completeBackgroundEventsIfReady()
            }
        }
        _ = session   // 남아 있던 백그라운드 세션에 다시 연결
        NetworkMonitor.shared.onChange = { [weak self] in
            Task { @MainActor in self?.networkChanged() }
        }
        if isAuthorized { PHPhotoLibrary.shared().register(self) }
    }

    var isAuthorized: Bool { authorization == .authorized || authorization == .limited }

    func requestAccess() async {
        authorization = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        if isAuthorized {
            PHPhotoLibrary.shared().register(self)
            await sync(reason: "권한 허용")
        }
    }

    /// 앱이 꺼져 있을 때 백그라운드 전송이 끝나 iOS가 앱을 깨운 경우
    /// 완료를 알리면 앱이 곧 다시 멈추므로, 다음 묶음을 맡긴 뒤에 알립니다 (최대 refillLimit 초).
    func attachBackgroundCompletion(_ handler: @escaping () -> Void) {
        backgroundCompletion?()   // 앞선 것이 남아 있으면 먼저 끝냅니다 (핸들러는 반드시 한 번씩 불러야 함)
        backgroundCompletion = handler
        backgroundEventsDone = false
        refillDone = false
        refillRound += 1
        let round = refillRound
        let hold = BackgroundTime()
        Task {
            await sync(reason: "백그라운드 전송 완료")
            hold.end()
            markRefillDoneIfIdle()
        }
        Task {
            try? await Task.sleep(nanoseconds: UInt64(Self.refillLimit * 1_000_000_000))
            hold.end()
            guard round == refillRound else { return }
            refillDone = true
            completeBackgroundEventsIfReady()
        }
    }

    /// 더 꺼낼 것이 없으면(다 채웠거나 · 큐가 비었거나 · 재시도 대기) 다음 묶음 채우기가 끝난 것입니다.
    private func markRefillDoneIfIdle() {
        guard backgroundCompletion != nil, preparing.isEmpty, !syncing else { return }
        refillDone = true
        completeBackgroundEventsIfReady()
    }

    private func completeBackgroundEventsIfReady() {
        guard backgroundEventsDone, refillDone, let handler = backgroundCompletion else { return }
        backgroundCompletion = nil
        handler()
    }

    // MARK: - 동기화

    func sync(reason: String) async {
        authorization = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        refreshIdleTimer()
        guard isAuthorized else { message = "사진 접근 권한이 필요합니다"; return }
        guard let cfg = AppSettings.shared.config else { message = "설정에서 전송할 서버를 입력하세요"; return }
        guard !AppSettings.shared.paused else { message = "일시 정지됨"; return }
        guard !syncing else { return }
        syncing = true
        refreshIdleTimer()
        defer {
            syncing = false
            refreshIdleTimer()
        }
        stopped = false
        cancelRetry()

        await restoreTasks()
        await rebuildQueue()
        guard NetworkMonitor.shared.allows(cellular: cfg.allowCellular) else {
            message = cfg.allowCellular ? "인터넷 연결을 기다리는 중" : "와이파이 연결을 기다리는 중 (설정에서 데이터 전송을 켤 수 있어요)"
            return
        }
        if cfg.transport == .api, let routes = cfg.api {
            // 1) 집 LAN 주소로 짧게 확인 → 2) 응답 없으면 외부(ngrok) 주소로 자동 전환
            guard let endpoint = await resolveEndpoint(routes) else {
                message = "서버 주소를 입력하세요"
                return
            }
            if !UserDefaults.standard.bool(forKey: serverRestoreKey(cfg.deviceId)) {
                guard await restoreFromServer(cfg, endpoint) else { return }
                await rebuildQueue()
            }
            message = "\(routeLabel) 연결 · " + (queue.isEmpty && inFlight.isEmpty ? finishedMessage : "전송 중")
            fill()
        } else if let remote = cfg.remote {
            guard !remoteActive else { return }
            message = queue.isEmpty ? finishedMessage : "\(remote.kind.label)로 전송 중"
            if !queue.isEmpty {
                remoteActive = true
                Task { await runRemote(cfg, remote) }
            }
        }
    }

    /// 앱을 새로 깔았을 때: 서버가 이 기기에서 이미 받은 사진을 알려 주면 기록에 넣습니다.
    private func restoreFromServer(_ cfg: UploadConfig, _ endpoint: APIEndpoint) async -> Bool {
        message = "서버의 전송 기록을 확인하는 중"
        do {
            let result = try await queryServerKnown(cfg, endpoint, assetIds: queue)
            ledger.add(result.known)
            uploadedCount = ledger.count
            // 주소(집 LAN/외부 ngrok)가 바뀌어도 기록 확인을 다시 하지 않게 기기 ID 기준으로 저장합니다
            UserDefaults.standard.set(true, forKey: serverRestoreKey(cfg.deviceId))
            return true
        } catch {
            lastError = "서버 기록 확인 실패: \(error.localizedDescription)"
            message = "서버에 연결하지 못했습니다"
            return false
        }
    }

    private func serverRestoreKey(_ deviceId: String) -> String {
        "serverRestoreDone|device|\(deviceId)"
    }

    /// 서버 /api/phone/known 에 물어 그중 서버가 이미 받은 asset ID 를 돌려받습니다.
    /// 서버는 한 번에 5000개까지만 보므로 2000개씩 나눠 보내고, 진행 상황을 알려 줍니다.
    private struct ServerKnownResult {
        var known: [String]
        var totalForDevice: Int?
    }

    private func queryServerKnown(_ cfg: UploadConfig, _ endpoint: APIEndpoint, assetIds: [String],
                                  progress: ((Int, Int) -> Void)? = nil) async throws -> ServerKnownResult {
        let batchSize = 2000
        let total = assetIds.count
        var known: [String] = []
        var totalForDevice: Int?
        var processed = 0
        repeat {
            let part = Array(assetIds[processed..<min(processed + batchSize, total)])
            let body = try JSONSerialization.data(withJSONObject: ["device_id": cfg.deviceId, "asset_ids": part])
            let data = try await api(endpoint, "api/phone/known", method: "POST", body: body, cellular: cfg.allowCellular)
            let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            known += json?["known"] as? [String] ?? []
            if let value = json?["total_for_device"] as? Int { totalForDevice = value }
            processed = min(processed + batchSize, total)
            progress?(processed, total)
        } while processed < total
        return ServerKnownResult(known: known, totalForDevice: totalForDevice)
    }

    /// 아직 기록되지 않고 전송 중이지도 않은 보관함 사진·동영상의 asset ID.
    /// 보관함 전체 열거는 사진이 많으면 오래 걸려 화면을 막으므로 백그라운드에서 돌립니다.
    private func pendingCandidateIds() async -> [String] {
        let sent = ledger.ids, flying = inFlight
        return await Task.detached(priority: .userInitiated) { () -> [String] in
            let result = PHAsset.fetchAssets(with: nil)
            var ids: [String] = []
            ids.reserveCapacity(result.count)
            result.enumerateObjects { asset, _, _ in
                let id = asset.localIdentifier
                if !sent.contains(id), !flying.contains(id) { ids.append(id) }
            }
            return ids
        }.value
    }

    /// 보관함의 모든 사진·동영상 asset ID (동영상 전송 설정과 관계없이 기록 복구에 씀)
    private func allLibraryAssetIds() async -> [String] {
        await Task.detached(priority: .userInitiated) { () -> [String] in
            let result = PHAsset.fetchAssets(with: nil)
            var ids: [String] = []
            ids.reserveCapacity(result.count)
            result.enumerateObjects { asset, _, _ in ids.append(asset.localIdentifier) }
            return ids
        }.value
    }

    /// 설정 화면의 “서버 기록과 다시 맞추기” — 로컬 기록은 그대로 두고,
    /// 아직 기록되지 않은 사진 중 서버가 이미 받은 사진을 /api/phone/known 으로 확인해 기록에 더합니다.
    /// 진행·완료·오류 메시지는 설정 화면에 바로 보이도록 recordSync* 에 담습니다.
    func resyncWithServer() async {
        guard recordSyncMode == nil else { return }
        recordSyncError = nil
        guard AppSettings.shared.transport == .api else {
            recordSyncStatus = ""
            recordSyncError = "‘서버 기록과 다시 맞추기’는 myAgent 전송 방식에서만 쓸 수 있습니다"
            return
        }
        guard let cfg = AppSettings.shared.config, let routes = cfg.api else {
            recordSyncStatus = ""
            recordSyncError = "설정에서 서버 주소와 업로드 토큰을 입력하세요"
            return
        }
        recordSyncMode = .resync
        recordSyncStatus = "서버에 연결하는 중…"
        defer { recordSyncMode = nil }
        guard let endpoint = await resolveEndpoint(routes) else {
            recordSyncStatus = ""
            recordSyncError = "서버 주소를 확인할 수 없습니다"
            return
        }
        let candidates = await pendingCandidateIds()
        do {
            let result = try await queryServerKnown(cfg, endpoint, assetIds: candidates) { done, total in
                self.recordSyncStatus = "서버 기록을 확인하는 중… (\(done)/\(total))"
            }
            ledger.add(result.known)
            uploadedCount = ledger.count
            UserDefaults.standard.set(true, forKey: serverRestoreKey(cfg.deviceId))
            await rebuildQueue()
            recordSyncStatus = result.known.isEmpty
                ? "서버 기록과 맞췄습니다 · 새로 추가할 기록이 없습니다 (전송 완료 \(ledger.count)개)"
                : "서버 기록과 맞췄습니다 · 서버에 이미 있던 사진 \(result.known.count)개를 기록에 추가했습니다 (전송 완료 \(ledger.count)개)"
            fill()   // 일시 정지 상태가 아니면 남은 사진을 이어서 보냅니다
        } catch {
            recordSyncStatus = ""
            recordSyncError = "서버 기록을 확인하지 못했습니다: \(error.localizedDescription)"
        }
    }

    /// 설정 화면의 “로컬 기록 초기화 후 다시 맞추기”.
    /// 로컬 업로드 기록(ledger)을 완전히 비운 뒤, 이 기기 보관함의 사진·동영상 전체를 서버 /api/phone/known 에 물어
    /// 서버가 받은 기록으로 다시 채웁니다. 키체인 기기 ID 와 서버 주소·토큰은 건드리지 않으며 사진을 다시 올리지 않습니다.
    func resetLocalRecordsAndResync() async {
        guard recordSyncMode == nil else { return }
        recordSyncError = nil
        guard AppSettings.shared.transport == .api else {
            recordSyncStatus = ""
            recordSyncError = "‘로컬 기록 초기화 후 다시 맞추기’는 myAgent 전송 방식에서만 쓸 수 있습니다"
            return
        }
        guard let cfg = AppSettings.shared.config, let routes = cfg.api else {
            recordSyncStatus = ""
            recordSyncError = "설정에서 서버 주소와 업로드 토큰을 입력하세요"
            return
        }
        guard isAuthorized else {
            recordSyncStatus = ""
            recordSyncError = "사진 접근 권한이 필요합니다"
            return
        }
        recordSyncMode = .reset
        recordSyncStatus = "서버에 연결하는 중…"
        defer { recordSyncMode = nil }
        guard let endpoint = await resolveEndpoint(routes) else {
            recordSyncStatus = ""
            recordSyncError = "서버 주소를 확인할 수 없습니다"
            return
        }
        // 1) 로컬 업로드 기록을 완전히 비웁니다 (기기 ID·서버 주소·토큰은 그대로 유지)
        ledger.reset()
        uploadedCount = 0
        UserDefaults.standard.removeObject(forKey: serverRestoreKey(cfg.deviceId))
        await rebuildQueue()
        recordSyncStatus = "서버 기록을 다시 받는 중…"
        do {
            // 2) 보관함 전체를 서버 기록과 대조해 다시 채웁니다 (열거는 백그라운드에서)
            let ids = await allLibraryAssetIds()
            let result = try await queryServerKnown(cfg, endpoint, assetIds: ids) { done, total in
                self.recordSyncStatus = "서버 기록을 다시 받는 중… (\(done)/\(total))"
            }
            ledger.add(result.known)
            uploadedCount = ledger.count
            UserDefaults.standard.set(true, forKey: serverRestoreKey(cfg.deviceId))
            await rebuildQueue()
            var summary = "로컬 기록을 비우고 서버 기록 \(result.known.count)개로 다시 맞췄습니다"
            if let totalForDevice = result.totalForDevice, totalForDevice > result.known.count {
                summary += " (서버 전체 \(totalForDevice)개 중 이 아이폰 보관함에 남은 사진 기준)"
            }
            recordSyncStatus = summary
            fill()   // 일시 정지 상태가 아니면 남은 사진을 이어서 보냅니다
        } catch {
            // 로컬 기록은 비워진 상태 — 기기 ID 가 그대로라 다음 동기화 때 서버 기록으로 다시 채워집니다
            recordSyncStatus = ""
            recordSyncError = "서버 기록을 다시 받지 못했습니다: \(error.localizedDescription). 로컬 기록은 비워진 상태이며 다음 동기화 때 서버 기록으로 다시 채워집니다."
        }
    }

    /// 백그라운드 세션에 남아 있는 작업(앱이 꺼진 사이에도 계속 전송 중)을 "보내는 중"으로 표시합니다.
    private func restoreTasks() async {
        guard !tasksRestored else { return }
        let tasks = await session.allTasks
        var files = Set<String>()
        for task in tasks {
            guard let desc = task.taskDescription, let info = decode(desc) else { continue }
            guard task.state == .running || task.state == .suspended else { continue }
            if ledger.contains(info.assetId) {
                // 예전 버전(예: 15·24)에서 남은 백그라운드 작업인데 그사이 다른 업로드로 이미 전송 완료된 사진 —
                // 보내는 중 자리를 차지하지 않도록 취소합니다 (곧바로 requeue 되지만 기록에 있어 다시 보내지 않음)
                task.cancel()
                continue
            }
            inFlight.insert(info.assetId)
            inFlightNames[info.assetId] = info.fileName
            progress[info.assetId] = 0   // 아직 차례가 안 온 작업이 '준비 중'으로 보이지 않게
            report(info.assetId, sent: task.countOfBytesSent, total: task.countOfBytesExpectedToSend)
            files.insert(info.file)
            let path = PhotoExporter.outbox.appendingPathComponent(info.file).path
            handedBytes[info.assetId] = ((try? FileManager.default.attributesOfItem(atPath: path))?[.size] as? NSNumber)?.int64Value ?? 0
        }
        // 작업에 연결되지 않은 임시 파일(내보내다 앱이 꺼진 것)은 지웁니다 — 폴더 훑기는 메인 스레드 밖에서
        let outbox = PhotoExporter.outbox
        await Task.detached(priority: .utility) {
            for name in (try? FileManager.default.contentsOfDirectory(atPath: outbox.path)) ?? [] where !files.contains(name) {
                try? FileManager.default.removeItem(at: outbox.appendingPathComponent(name))
            }
        }.value
        tasksRestored = true
    }

    /// 서버가 받았다고 확인한 사진들의 ID
    var sentIds: Set<String> { ledger.ids }

    /// 🔁 USB 손상 파일 재전송(ReuploadSync)으로 서버에 다시 올라간 사진을 전송 완료 기록에 더합니다.
    /// (재전송 자체는 기록(ledger)과 무관하게 처리되지만, 같은 사진을 일반 전송이 다시 보내지 않도록 기록을 맞춰 둡니다)
    func markReuploaded(_ assetId: String) {
        ledger.add([assetId])
        uploadedCount = ledger.count
    }

    /// 보낼 대상인 사진·동영상 전체 — 최신 촬영일순(creationDate DESC)
    func fetchLibrary() -> PHFetchResult<PHAsset> {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        options.predicate = AppSettings.shared.includeVideos
            ? NSPredicate(format: "mediaType == %d OR mediaType == %d", PHAssetMediaType.image.rawValue, PHAssetMediaType.video.rawValue)
            : NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)
        return PHAsset.fetchAssets(with: options)
    }

    /// 전송 큐 계산 결과
    struct QueueComputation {
        let ids: [String]
        let total: Int
    }

    /// 전송 큐를 다시 만듭니다. 보관함 전체를 훑는 PhotoKit 열거·정렬은 사진이 많으면 수십 초가 걸려
    /// 메인 스레드를 막으므로(화면은 뜨는데 터치가 안 먹는 원인) 백그라운드에서 계산하고 결과만 반영합니다.
    private func rebuildQueue() async {
        let sent = ledger.ids, flying = inFlight, failed = failures
        let includeVideos = AppSettings.shared.includeVideos
        let computed = await Task.detached(priority: .userInitiated) { () -> QueueComputation in
            Uploader.computeQueue(sent: sent, flying: flying, failed: failed, includeVideos: includeVideos)
        }.value
        totalAssets = computed.total
        queue = computed.ids
        uploadedCount = ledger.count
        updatePending()
    }

    /// 보낼 대상인 사진·동영상 asset ID 를 최신 촬영일순(creationDate DESC)으로 추립니다. (메인 스레드 밖에서 실행)
    /// 파일 이름 조회(`PHAssetResource.assetResources`)는 에셋마다 비싼 조회라
    /// 촬영 시각이 같은 초로 동률인 사진에만 부릅니다.
    nonisolated static func computeQueue(sent: Set<String>, flying: Set<String>, failed: [String: Int],
                                         includeVideos: Bool) -> QueueComputation {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        options.predicate = includeVideos
            ? NSPredicate(format: "mediaType == %d OR mediaType == %d", PHAssetMediaType.image.rawValue, PHAssetMediaType.video.rawValue)
            : NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)
        let result = PHAsset.fetchAssets(with: options)
        var candidates: [(id: String, date: Date?, order: Int, asset: PHAsset)] = []
        candidates.reserveCapacity(result.count)
        result.enumerateObjects { asset, index, _ in
            let id = asset.localIdentifier
            guard !sent.contains(id), !flying.contains(id), (failed[id] ?? 0) < 3 else { return }
            candidates.append((id: id, date: asset.creationDate, order: index, asset: asset))
        }
        // PHFetchResult 는 이미 creationDate 내림차순이지만, 촬영일이 같은 사진·촬영일이 없는 사진까지
        // 순서를 확정하기 위해 Swift 에서 한 번 더 최신 촬영일순(creationDate DESC)으로 정렬합니다.
        candidates.sort { a, b in
            switch (a.date, b.date) {
            case let (da?, db?) where da != db: return da > db
            case (_?, nil): return true
            case (nil, _?): return false
            default: return a.order < b.order   // 같은 촬영 시각이면 보관함(최신) 순서 — 아래에서 파일명으로 다시 가립니다
            }
        }
        var ids: [String] = []
        ids.reserveCapacity(candidates.count)
        var start = 0
        while start < candidates.count {
            // 같은 촬영 시각(촬영일이 없는 사진은 서로 같음)이 이어지는 구간을 찾습니다
            var end = start + 1
            while end < candidates.count, candidates[end].date == candidates[start].date { end += 1 }
            if end - start == 1 {
                ids.append(candidates[start].id)
            } else {
                // 촬영일이 같은 초로 동률이면 파일명 자연 숫자 비교(최신 순)로 가립니다
                let tied = candidates[start..<end].map { item -> (id: String, order: Int, name: String) in
                    (id: item.id, order: item.order, name: CleanupAssetSort.fileName(item.asset))
                }.sorted { a, b in
                    let byName = CleanupAssetSort.compareNames(a.name, b.name, newestFirst: true)
                    if byName != .orderedSame { return byName == .orderedDescending }
                    return a.order < b.order   // 파일명이 없으면 보관함(최신) 순서 그대로
                }
                ids.append(contentsOf: tied.map { $0.id })
            }
            start = end
        }
        return QueueComputation(ids: ids, total: result.count)
    }

    private func fill() {
        guard !stopped, !waitingRetry, !AppSettings.shared.paused, let cfg = AppSettings.shared.config,
              cfg.transport == .api, let endpoint = activeEndpoint,
              UserDefaults.standard.bool(forKey: serverRestoreKey(cfg.deviceId)),   // 새로 설치했으면 서버 기록부터 받은 뒤에
              NetworkMonitor.shared.allows(cellular: cfg.allowCellular) else {
            checkIdle()
            return
        }
        while !queue.isEmpty, canPrepareMore() {
            let id = queue.removeFirst()
            if ledger.contains(id) || inFlight.contains(id) { continue }
            inFlight.insert(id)
            preparing.insert(id)
            inFlightNames[id] = "준비 중…"
            Task { await prepareAndSend(id, cfg, endpoint) }
        }
        updatePending()
        checkIdle()
    }

    /// 사진을 더 꺼내 맡겨도 되는지: 꺼내는 수 · 맡긴 장수 · 임시 파일 합계 · 아이폰 여유 공간을 봅니다.
    private func canPrepareMore() -> Bool {
        guard preparing.count < Self.maxPreparing else { return false }
        if inFlight.count < Self.maxConnections { return true }   // 큰 동영상 하나가 상한을 넘어도 최소한은 보냄
        guard inFlight.count < Self.maxHanded,
              handedBytes.values.reduce(0, +) < Self.maxHandedBytes else { return false }
        let values = try? FileManager.default.attributesOfFileSystem(forPath: PhotoExporter.outbox.path)
        let free = (values?[.systemFreeSize] as? NSNumber)?.int64Value ?? 0
        return free > Self.minFreeBytes
    }

    private func prepareAndSend(_ id: String, _ cfg: UploadConfig, _ endpoint: APIEndpoint) async {
        let bgTask = BackgroundTime()   // 내보내는 도중 앱이 백그라운드로 가도 조금 더 실행
        defer { bgTask.end() }
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [id], options: nil).firstObject else {
            done(id)   // 그사이 지워진 사진
            return
        }
        do {
            let file = try await PhotoExporter.export(asset)
            if AppSettings.shared.paused {   // 준비하는 동안 일시 정지를 누른 경우
                try? FileManager.default.removeItem(at: file.url)
                requeue(id)
                done(id)
                return
            }
            inFlightNames[id] = file.fileName
            progress[id] = 0
            var req = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/phone/upload"))
            req.httpMethod = "PUT"
            let cellular = cfg.allowCellular && AppSettings.shared.allowCellular   // 꺼내는 동안 설정을 껐을 수 있음
            req.allowsCellularAccess = cellular
            req.allowsExpensiveNetworkAccess = cellular
            req.allowsConstrainedNetworkAccess = cellular
            req.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
            if endpoint.isExternal { req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
            req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
            req.setValue(enc(cfg.deviceId), forHTTPHeaderField: "X-Device-Id")
            req.setValue(enc(cfg.deviceName), forHTTPHeaderField: "X-Device-Name")
            req.setValue(enc(id), forHTTPHeaderField: "X-Asset-Id")
            req.setValue(enc(file.fileName), forHTTPHeaderField: "X-File-Name")
            req.setValue(file.sha256, forHTTPHeaderField: "X-Content-Sha256")
            if let date = asset.creationDate {
                req.setValue(enc(ISO8601DateFormatter().string(from: date)), forHTTPHeaderField: "X-Created-At")
            }
            let task = session.uploadTask(with: req, fromFile: file.url)
            task.taskDescription = encode(TaskInfo(assetId: id, file: file.url.lastPathComponent, fileName: file.fileName))
            task.resume()
            handedBytes[id] = file.size
            preparing.remove(id)
            fill()   // 전송이 끝나기를 기다리지 않고 다음 사진도 미리 맡깁니다
            markRefillDoneIfIdle()
        } catch {
            failures[id, default: 0] += 1
            lastError = "내보내기 실패: \(error.localizedDescription)"
            done(id)
        }
    }

    private func finished(info desc: String?, status: Int, body: Data, errorText: String?, cancelled: Bool,
                          unreachable: Bool) {
        guard let desc, let info = decode(desc) else { return }
        // 업로드가 끝난 임시 파일은 백그라운드에서 지웁니다 (메인 스레드에서 큰 파일 삭제를 기다리지 않도록)
        let fileURL = PhotoExporter.outbox.appendingPathComponent(info.file)
        Task.detached(priority: .utility) { _ = try? FileManager.default.removeItem(at: fileURL) }
        let json = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any]
        let result = json?["status"] as? String
        if errorText == nil, status == 200, let result, ["saved", "duplicate", "already"].contains(result) {
            ledger.add([info.assetId])
            uploadedCount = ledger.count
            failures[info.assetId] = nil
            retryDelay = 10
            if result == "saved" {
                savedThisRun += 1
                savedSinceReport += 1
            } else {
                duplicateThisRun += 1
            }
            lastError = nil
        } else if cancelled {
            requeue(info.assetId)   // 일시 정지 → 다시 시작하면 맨 먼저 보냄
        } else if unreachable || status == 502 || status == 504 || (status == 503 && json?["error"] == nil) {
            // 서버가 재시작 중이거나 잠시 안 닿음: 사진 탓이 아니니 실패로 세지 않고 조금 뒤 다시 보냅니다
            requeue(info.assetId)   // 최신순 맨 앞으로 되돌려 두고 다시 시도합니다
            retryLater(status == 0 ? "연결 안 됨" : "오류 \(status)")
        } else if status == 401 || status == 503 {
            lastError = (json?["error"] as? String) ?? "서버 오류 \(status)"
            queue.removeAll()   // 토큰·저장 매체 문제는 다른 사진도 똑같이 실패하니 이번 차례는 멈춤
            message = "오류로 멈췄습니다. 해결한 뒤 ‘전송 시작’을 누르세요"
        } else {
            failures[info.assetId, default: 0] += 1
            lastError = errorText ?? (json?["error"] as? String) ?? "서버 오류 \(status)"
        }
        done(info.assetId)
    }

    private func done(_ id: String) {
        inFlight.remove(id)
        preparing.remove(id)
        handedBytes[id] = nil
        inFlightNames[id] = nil
        progress[id] = nil
        fill()
        markRefillDoneIfIdle()
    }

    /// 10초 뒤 다시 시도하고, 계속 안 되면 간격을 두 배씩 최대 5분까지 늘립니다.
    private func retryLater(_ reason: String) {
        guard !waitingRetry else { return }
        let delay = retryDelay
        retryDelay = min(delay * 2, 300)
        waitingRetry = true
        refreshIdleTimer()
        message = "서버가 잠시 응답하지 않습니다 (\(reason)). \(Int(delay))초 뒤 다시 시도합니다"
        retryTask = Task {
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            guard !Task.isCancelled else { return }
            waitingRetry = false
            refreshIdleTimer()
            // 그사이 집을 나왔거나 와이파이가 바뀌었을 수 있으니 주소를 다시 고릅니다
            if let cfg = AppSettings.shared.config, cfg.transport == .api, let routes = cfg.api {
                _ = await resolveEndpoint(routes)
            }
            message = "전송 중"
            fill()
        }
    }

    private func cancelRetry() {
        retryTask?.cancel()
        retryTask = nil
        waitingRetry = false
        refreshIdleTimer()
    }

    private func requeue(_ id: String) {
        if !queue.contains(id) { queue.insert(id, at: 0) }
    }

    private func report(_ id: String, sent: Int64, total: Int64) {
        guard inFlight.contains(id), total > 0 else { return }   // 끝난 뒤 늦게 온 알림은 버림
        let value = min(1, max(0, Double(sent) / Double(total)))
        let old = progress[id] ?? -1
        if abs(value - old) >= 0.01 || (value >= 1 && old < 1) { progress[id] = value }   // 1% 단위로만 화면 갱신
    }

    private var finishedMessage: String {
        let failed = failures.values.filter { $0 >= 3 }.count
        return failed == 0 ? "모두 전송했습니다" : "\(failed)개는 전송하지 못했습니다. ‘전송 시작’을 누르면 다시 시도합니다"
    }

    private func updatePending() {
        pendingCount = queue.count + inFlight.count
        refreshIdleTimer()
    }

    private func checkIdle() {
        updatePending()
        guard inFlight.isEmpty, !remoteActive else { return }
        if AppSettings.shared.paused {
            message = "일시 정지됨"
        } else if queue.isEmpty && lastError == nil && tasksRestored {
            message = finishedMessage
        } else if queue.isEmpty && message.hasSuffix("전송 중") {
            message = "일부를 보내지 못했습니다. ‘전송 시작’을 누르면 다시 시도합니다"
        }
        if savedSinceReport > 0 {
            let saved = savedSinceReport
            savedSinceReport = 0
            let endpoint = activeEndpoint
            let routes = AppSettings.shared.apiRoutes
            Task {   // 서버가 새 파일을 스캔해 대시보드에 나오게 (SMB 등으로 보냈어도 myAgent API 를 넣어 두었으면)
                var target = endpoint
                if target == nil, let routes {
                    target = await self.resolveEndpoint(routes)
                }
                guard let target else { return }
                let body = try? JSONSerialization.data(withJSONObject: ["saved": saved])
                _ = try? await self.api(target, "api/phone/sync-done", method: "POST", body: body, cellular: nil)
            }
            Task { _ = await WidgetBridge.refresh() }   // 홈 화면 위젯(가상 사무실·추천 사진)도 새로 받아 둡니다
        }
        let waiters = idleWaiters
        idleWaiters.removeAll()
        waiters.forEach { $0.resume() }
    }

    // MARK: - SMB·SFTP·FTP 전송
    // 백그라운드 URLSession 은 HTTP 만 되므로, 이 방식들은 앱이 실행 중일 때(화면에 있거나 iOS가 백그라운드 작업 시간을
    // 줄 때)만 보냅니다. 연결 하나로 한 장씩 차례로 보냅니다.

    private func runRemote(_ cfg: UploadConfig, _ remote: RemoteConfig) async {
        remoteActive = true
        refreshIdleTimer()
        var store: RemoteStore?
        var consecutiveErrors = 0
        while !stopped, !AppSettings.shared.paused, NetworkMonitor.shared.allows(cellular: cfg.allowCellular),
              !queue.isEmpty {
            let id = queue.removeFirst()
            if ledger.contains(id) { continue }
            guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [id], options: nil).firstObject else { continue }
            inFlight = [id]
            inFlightNames = [id: "준비 중…"]
            progress = [:]
            updatePending()
            let control = TransferControl()
            remoteControl = control
            let bgTask = BackgroundTime()
            var exported: ExportedFile?
            do {
                if store == nil {
                    message = "\(remote.kind.label) 서버에 연결하는 중"
                    let fresh = try remote.makeStore()
                    try await fresh.connect()
                    store = fresh
                    message = "\(remote.kind.label)로 전송 중"
                }
                let file = try await PhotoExporter.export(asset)
                exported = file
                if control.isCancelled { throw CancellationError() }
                inFlightNames[id] = file.fileName
                progress[id] = 0
                let total = file.size
                let saved = try await sendRemote(file, asset: asset, store: store!, cfg: cfg, remote: remote) { [weak self] sent in
                    Task { @MainActor in self?.report(id, sent: sent, total: total) }
                    return !control.isCancelled
                }
                ledger.add([id])
                uploadedCount = ledger.count
                failures[id] = nil
                if saved {
                    savedThisRun += 1
                    savedSinceReport += 1
                } else {
                    duplicateThisRun += 1
                }
                consecutiveErrors = 0
                lastError = nil
            } catch {
                if control.isCancelled {
                    requeue(id)   // 일시 정지 → 실패로 세지 않고 다시 시작하면 맨 먼저 보냄
                } else {
                    failures[id, default: 0] += 1
                    consecutiveErrors += 1
                    lastError = "\(remote.kind.label) 전송 실패: \(error.localizedDescription)"
                }
                await store?.close()
                store = nil   // 다음 사진에서 다시 연결
            }
            if let exported { try? FileManager.default.removeItem(at: exported.url) }
            bgTask.end()
            if consecutiveErrors >= 3 {   // 주소·비밀번호·권한 문제면 모든 사진이 실패하니 이번 차례는 멈춤
                queue.removeAll()
                message = "연달아 실패해 멈췄습니다. 설정을 확인하세요"
            }
        }
        await store?.close()
        inFlight.removeAll()
        inFlightNames.removeAll()
        progress.removeAll()
        remoteControl = nil
        remoteActive = false
        checkIdle()
        // 마무리하는 사이 '전송 시작'을 다시 누른 경우 이어서 보냅니다
        if !stopped, !AppSettings.shared.paused, !queue.isEmpty { await sync(reason: "이어서 전송") }
    }

    /// 저장 경로: <기본 폴더>/<기기 이름>/<연>/<월>/<원래 파일 이름>.
    /// 같은 경로에 같은 크기의 파일이 이미 있으면 보낸 것으로 칩니다 (앱을 다시 깔았을 때 다시 보내지 않도록).
    /// 크기가 다르면 다른 사진이 같은 이름을 쓰는 것이니 이름 뒤에 내용 해시 8자리를 붙입니다.
    /// 반환: 새로 올렸으면 true, 이미 있었으면 false
    private func sendRemote(_ file: ExportedFile, asset: PHAsset, store: RemoteStore, cfg: UploadConfig,
                            remote: RemoteConfig, progress: @escaping TransferProgress) async throws -> Bool {
        let date = asset.creationDate ?? Date()
        let parts = Calendar.current.dateComponents([.year, .month], from: date)
        let dir = [remote.basePath, safeName(cfg.deviceName, fallback: "iPhone"),
                   String(format: "%04d", parts.year ?? 0), String(format: "%02d", parts.month ?? 0)].joined(separator: "/")
        await store.makeDirectories(dir)
        let name = safeName(file.fileName, fallback: "IMG_\(file.sha256.prefix(8))")
        var path = dir + "/" + name
        if let existing = await store.size(of: path) {
            if existing == file.size { return false }
            let ext = (name as NSString).pathExtension
            let stem = (name as NSString).deletingPathExtension
            let tag = String(file.sha256.prefix(8))
            let renamed = ext.isEmpty ? "\(stem)_\(tag)" : "\(stem)_\(tag).\(ext)"
            path = "\(dir)/\(renamed)"
            if await store.size(of: path) != nil { return false }
        }
        try await store.upload(file.url, to: path, progress: progress)
        return true
    }

    private func safeName(_ name: String, fallback: String) -> String {
        let bad = CharacterSet(charactersIn: "\\/:*?\"<>|").union(.controlCharacters)
        let cleaned = String(name.unicodeScalars.map { bad.contains($0) ? "_" : Character($0) })
            .trimmingCharacters(in: CharacterSet(charactersIn: ". "))
        return cleaned.isEmpty ? fallback : String(cleaned.prefix(120))
    }

    private func testRemote(_ remote: RemoteConfig) async -> String {
        do {
            let store = try remote.makeStore()
            try await store.connect()
            await store.makeDirectories(remote.basePath)
            let ok = await store.size(of: remote.basePath) != nil || remote.kind == .ftp
            await store.close()
            return ok ? "연결됨 ✓ \(remote.basePath) 폴더를 쓸 수 있습니다" : "연결됨, 그러나 \(remote.basePath) 폴더를 만들지 못했습니다"
        } catch {
            return "실패: \(error.localizedDescription)"
        }
    }

    // MARK: - 멈춤 / 백그라운드 작업

    /// 보내는 중이거나, 와이파이가 되면 보내려고 기다리는 중인지 → 버튼이 '일시 정지'로 보임
    var isRunning: Bool {
        guard isAuthorized, !AppSettings.shared.paused, let cfg = AppSettings.shared.config else { return false }
        return syncing || remoteActive || waitingRetry || !inFlightNames.isEmpty
            || (pendingCount > 0 && !NetworkMonitor.shared.allows(cellular: cfg.allowCellular))
    }

    /// 실제로 사진을 내보내거나 보내는 중인지 (화면 자동 잠금 방지 기준).
    /// 와이파이를 기다리거나 서버 재시도만 기다리는 상태는 전송이 진행 중인 것이 아니므로 뺍니다.
    var isTransferring: Bool {
        isRunning && (syncing || remoteActive || waitingRetry || !inFlightNames.isEmpty)
    }

    /// 전송 중 화면 켜 두기(설정) · 앱 활성 상태 · 실제 전송 여부를 보고 화면 자동 잠금을 막거나 풉니다.
    /// 끝나거나 · 멈추거나 · 오류나거나 · 앱이 비활성화되면 반드시 false 로 되돌립니다.
    func refreshIdleTimer() {
        let shouldDisable = appInForeground && AppSettings.shared.keepScreenOn && isTransferring
        if UIApplication.shared.isIdleTimerDisabled != shouldDisable {
            UIApplication.shared.isIdleTimerDisabled = shouldDisable
        }
    }

    /// 앱이 활성(scenePhase .active)인지 알려 줍니다. 비활성·백그라운드가 되면 화면 자동 잠금 방지를 바로 풉니다.
    func setAppForeground(_ foreground: Bool) {
        appInForeground = foreground
        refreshIdleTimer()
    }

    /// '전송 시작 / 일시 정지' 버튼
    func toggle() async {
        if isRunning {
            await pause()
        } else {
            AppSettings.shared.paused = false
            failures.removeAll()   // 여러 번 실패해 건너뛰던 사진도 다시 시도
            lastError = nil
            await sync(reason: "전송 시작")
        }
    }

    /// 보내는 중인 것도 취소합니다 (취소된 사진은 다시 시작하면 처음부터 보냄).
    /// 앱을 다시 열거나 새 사진이 생겨도 '전송 시작'을 누를 때까지 보내지 않습니다.
    private func pause() async {
        AppSettings.shared.paused = true
        message = "일시 정지됨"
        cancelRetry()
        remoteControl?.cancel()
        refreshIdleTimer()
        for task in await session.allTasks { task.cancel() }
        checkIdle()
    }

    /// '셀룰러 데이터로도 전송'을 끄면, 데이터 허용으로 이미 맡긴 작업을 취소하고 와이파이 전용으로 다시 맡깁니다.
    /// (허용 여부는 맡길 때 요청에 박히므로, 그대로 두면 맡겨 둔 사진이 데이터로 나갑니다)
    func cellularSettingChanged() async {
        guard !AppSettings.shared.allowCellular else { return }
        for task in await session.allTasks where task.originalRequest?.allowsCellularAccess == true { task.cancel() }
    }

    /// BGTask 에서 부릅니다. 할 일이 없어지거나 timeout(초)이 지나면 돌아옵니다.
    /// 돌아온 뒤에도 이미 맡긴 업로드는 iOS가 백그라운드에서 계속 보냅니다.
    func runInBackground(timeout: TimeInterval?) async {
        await sync(reason: "백그라운드")
        guard let cfg = AppSettings.shared.config, !stopped, !AppSettings.shared.paused,
              NetworkMonitor.shared.allows(cellular: cfg.allowCellular),
              !inFlight.isEmpty || !queue.isEmpty else { return }
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            idleWaiters.append(cont)
            if let timeout {
                Task {
                    try? await Task.sleep(nanoseconds: UInt64(timeout * 1_000_000_000))
                    self.releaseWaiters()
                }
            }
        }
    }

    /// BGTask 시간이 끝남: 새로 내보내기를 멈춥니다 (맡긴 업로드는 계속).
    func expire() {
        stopped = true
        releaseWaiters()
    }

    private func releaseWaiters() {
        let waiters = idleWaiters
        idleWaiters.removeAll()
        waiters.forEach { $0.resume() }
    }

    private func networkChanged() {
        guard let cfg = AppSettings.shared.config else { return }
        if NetworkMonitor.shared.allows(cellular: cfg.allowCellular) {
            Task { await sync(reason: "네트워크 변경") }
        } else if !cfg.allowCellular {
            message = "와이파이 연결을 기다리는 중"
        }
    }

    // MARK: - 사진 보관함 변경 (새로 찍은 사진)

    nonisolated func photoLibraryDidChange(_ changeInstance: PHChange) {
        Task { @MainActor in
            self.libraryChangeWork?.cancel()
            self.libraryChangeWork = Task {
                try? await Task.sleep(nanoseconds: 3_000_000_000)   // 연속 촬영 등은 모아서 한 번에
                guard !Task.isCancelled else { return }
                await self.sync(reason: "새 사진")
            }
        }
    }

    // MARK: - 서버 연결 확인

    func ping() async -> String {
        guard let cfg = AppSettings.shared.config else { return "전송할 서버 정보를 모두 입력하세요" }
        if let remote = cfg.remote {
            return await testRemote(remote)
        }
        guard let routes = cfg.api else { return "서버 주소와 토큰을 입력하세요" }
        guard let endpoint = await resolveEndpoint(routes) else { return "서버 주소와 토큰을 입력하세요" }
        let route = endpoint.isExternal ? "외부 ngrok" : "집 Wi-Fi"
        do {
            let data = try await api(endpoint, "api/phone/ping", method: "GET", body: nil, cellular: nil)
            let json = (try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
            if json["storage_ready"] as? Bool == true { return "\(route) 연결됨 ✓ 서버 저장소 준비됨" }
            return "\(route) 연결됨, 그러나 저장소를 쓸 수 없음: \(json["storage_error"] as? String ?? "?")"
        } catch {
            return "실패(\(route)): \(error.localizedDescription)"
        }
    }

    // MARK: - 원본 파일명 동기화

    /// 이미 서버에 있는 사진의 (내용 SHA-256, 아이폰 원래 파일 이름) 목록을 보내
    /// 서버에 IMG_xxxx 로 저장된 파일 이름을 원래 이름으로 맞춥니다 (사진 재업로드 없음).
    func syncFilenames(items: [[String: Any]]) async throws -> [String: Any] {
        guard let routes = AppSettings.shared.apiRoutes, routes.hasAnyURL else {
            throw UploadError.server("설정에서 서버 주소와 업로드 토큰을 입력하세요")
        }
        guard let endpoint = await resolveEndpoint(routes) else {
            throw UploadError.server("설정에서 서버 주소와 업로드 토큰을 입력하세요")
        }
        let body = try JSONSerialization.data(withJSONObject: ["items": items])
        let data = try await api(endpoint, "api/phone/sync-filenames", method: "POST", body: body, cellular: nil)
        return (try JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }

    // MARK: - 연결 경로 선택 (집 LAN → 외부 ngrok 자동 전환)

    /// 1) 집 LAN 주소로 /api/phone/ping 을 짧게(2.5초) 확인하고,
    /// 2) 응답이 없으면 외부(ngrok) 주소로 자동 전환합니다.
    /// HTTP 응답이 하나라도 오면(401 포함) 서버는 닿는 것으로 보고 집 LAN 을 먼저 씁니다.
    private func resolveEndpoint(_ routes: APIRoutes) async -> APIEndpoint? {
        let local = routes.localURL.map { routes.endpoint($0, external: false) }
        let external = routes.externalURL.map { routes.endpoint($0, external: true) }
        if let local {
            if await probeEndpoint(local) {
                activeEndpoint = local
                routeLabel = "집 Wi-Fi"
                return local
            }
        }
        if let external {
            activeEndpoint = external
            routeLabel = "외부 ngrok"
            return external
        }
        // 외부 주소가 없으면 집 LAN 주소라도 시도해 오류 내용을 보여 줍니다
        if let local {
            activeEndpoint = local
            routeLabel = "집 Wi-Fi"
            return local
        }
        activeEndpoint = nil
        routeLabel = "확인 전"
        return nil
    }

    /// /api/phone/ping 으로 닿는지만 봅니다 (timeout 2.5초, 토큰·ngrok 헤더 동일).
    private func probeEndpoint(_ endpoint: APIEndpoint) async -> Bool {
        var req = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/phone/ping"))
        req.httpMethod = "GET"
        req.timeoutInterval = Self.lanProbeTimeout
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        if endpoint.isExternal { req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
        do {
            let (_, response) = try await URLSession.lanTrust.data(for: req)
            return response is HTTPURLResponse
        } catch {
            return false
        }
    }

    // MARK: - 도우미

    /// cellular: nil 이면 어떤 네트워크든, false 면 와이파이에서만
    private func api(_ endpoint: APIEndpoint, _ path: String, method: String, body: Data?, cellular: Bool?) async throws -> Data {
        var req = URLRequest(url: endpoint.serverURL.appendingPathComponent(path))
        req.httpMethod = method
        req.timeoutInterval = 30
        req.httpBody = body
        if let cellular {
            req.allowsCellularAccess = cellular
            req.allowsExpensiveNetworkAccess = cellular
            req.allowsConstrainedNetworkAccess = cellular
        }
        req.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        if endpoint.isExternal { req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
        if body != nil { req.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        let (data, response) = try await URLSession.lanTrust.data(for: req)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            let msg = ((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])?["error"] as? String
            throw UploadError.server(msg ?? "HTTP \(status)")
        }
        return data
    }

    /// HTTP 헤더는 ASCII 만 되므로 한글 파일 이름 등은 퍼센트 인코딩 (서버가 되돌림)
    private static let headerSafe = CharacterSet(charactersIn:
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

    private func enc(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: Self.headerSafe) ?? value
    }

    private func encode(_ info: TaskInfo) -> String {
        String(data: (try? JSONEncoder().encode(info)) ?? Data(), encoding: .utf8) ?? ""
    }

    private func decode(_ desc: String) -> TaskInfo? {
        try? JSONDecoder().decode(TaskInfo.self, from: Data(desc.utf8))
    }
}

/// beginBackgroundTask 를 한 번만 끝내도록 감싼 것
@MainActor
final class BackgroundTime {
    private var id: UIBackgroundTaskIdentifier = .invalid

    init() {
        id = UIApplication.shared.beginBackgroundTask(withName: "export") { [weak self] in self?.end() }
    }

    func end() {
        guard id != .invalid else { return }
        UIApplication.shared.endBackgroundTask(id)
        id = .invalid
    }
}
