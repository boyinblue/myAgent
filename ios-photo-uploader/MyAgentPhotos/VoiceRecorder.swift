import AVFoundation
import Combine
import Foundation
import UIKit

/// 녹음 한 건의 로컬 기록 (Documents/VoiceNotes/voice_notes.json 에 저장)
struct VoiceNote: Identifiable, Codable, Equatable {
    enum UploadState: String, Codable {
        case pending      // 대기
        case uploading    // 전송 중
        case uploaded     // 전송됨
        case failed       // 실패 (재전송 가능)

        var label: String {
            switch self {
            case .pending: return "대기"
            case .uploading: return "전송 중"
            case .uploaded: return "전송됨"
            case .failed: return "재전송 필요"
            }
        }
    }

    let id: String
    var fileName: String
    var title: String
    var durationSec: Double
    var recordedAt: Date
    var sizeBytes: Int64
    var uploadState: UploadState
    var serverId: String?
    var uploadError: String?
}

/// `🎙 녹음` 탭과 홈 화면 위젯 딥링크가 함께 쓰는 녹음 엔진.
///
/// - 포맷: AAC(`.m4a`), 44.1kHz, 모노(1채널), 128kbps — 아이폰 기본 음성 메모와 같은 화질(1분에 약 1MB)
/// - 저장: `Documents/VoiceNotes/` 에 남기고, 녹음이 끝나면 집 LAN(`https://192.168.x.x`) → 외부(ngrok)
///   주소 순서로 `POST /api/voice/upload` 에 자동 전송합니다. 실패해도 파일은 남고 `재전송`할 수 있습니다.
/// - 백그라운드 녹음: Info.plist `UIBackgroundModes: audio` 로 화면을 꺼도 이어서 녹음합니다.
@MainActor
final class VoiceRecorder: NSObject, ObservableObject, AVAudioRecorderDelegate, AVAudioPlayerDelegate {
    static let shared = VoiceRecorder()

    @Published private(set) var isRecording = false
    @Published private(set) var isPaused = false
    @Published private(set) var elapsed: TimeInterval = 0
    @Published private(set) var level: Float = 0        // 0...1 미터링
    @Published private(set) var notes: [VoiceNote] = []
    @Published private(set) var playingId: String?
    @Published var errorMessage: String?
    @Published private(set) var uploadRouteLabel = ""

    private var recorder: AVAudioRecorder?
    private var timer: Timer?
    private var player: AVAudioPlayer?
    private var isStarting = false
    private var currentFileURL: URL?
    private var recordingStartedAt = Date()

    private static let notesFile = "voice_notes.json"
    private static let uploadBoundary = "myAgentVoiceBoundary7MA4YWxkTrZu0gW"

    private override init() {
        super.init()
        loadNotes()
    }

    // MARK: - 저장 위치

    static var notesDirectory: URL {
        let base = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let dir = base.appendingPathComponent("VoiceNotes", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir
    }

    func fileURL(for note: VoiceNote) -> URL {
        Self.notesDirectory.appendingPathComponent(note.fileName)
    }

    private static var notesIndexURL: URL {
        notesDirectory.appendingPathComponent(notesFile)
    }

    private func loadNotes() {
        let url = Self.notesIndexURL
        guard let data = try? Data(contentsOf: url),
              let decoded = try? JSONDecoder().decode([VoiceNote].self, from: data) else { return }
        // 앱이 꺼진 사이 '전송 중'이던 항목은 다시 보낼 수 있게 '대기'로 되돌립니다
        notes = decoded.map { note in
            var copy = note
            if copy.uploadState == .uploading { copy.uploadState = .pending }
            return copy
        }
    }

    private func saveNotes() {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(notes) {
            try? data.write(to: Self.notesIndexURL, options: .atomic)
        }
    }

    // MARK: - 녹음 권한·시작

    private func ensureMicrophonePermission() async -> Bool {
        let session = AVAudioSession.sharedInstance()
        switch session.recordPermission {
        case .granted:
            return true
        case .denied:
            return false
        case .undetermined:
            return await withCheckedContinuation { continuation in
                session.requestRecordPermission { granted in
                    continuation.resume(returning: granted)
                }
            }
        @unknown default:
            return false
        }
    }

    /// 위젯 딥링크(`myagentphotos://record`)로 앱이 열리면 즉시 부릅니다. 이미 녹음 중이면 무시합니다.
    func startRecording() {
        guard !isRecording, !isStarting else { return }
        isStarting = true
        Task {
            await beginRecording()
            isStarting = false
        }
    }

    private func beginRecording() async {
        errorMessage = nil
        let granted = await ensureMicrophonePermission()
        guard granted else {
            errorMessage = "마이크 권한이 필요합니다. 설정 › 개인정보 보호 › 마이크에서 myAgent 사진을 허용해 주세요."
            return
        }
        guard !isRecording else { return }
        stopPlayback()

        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker])
            try session.setActive(true)
        } catch {
            errorMessage = "오디오 세션을 열지 못했습니다: \(error.localizedDescription)"
            return
        }

        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyyMMdd_HHmmss"
        let stamp = formatter.string(from: Date())
        var url = Self.notesDirectory.appendingPathComponent("voice_\(stamp).m4a")
        var n = 1
        while FileManager.default.fileExists(atPath: url.path) {
            url = Self.notesDirectory.appendingPathComponent("voice_\(stamp)_\(n).m4a")
            n += 1
        }

        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
            AVSampleRateKey: 44100.0,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 128000,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
        ]

        do {
            let recorder = try AVAudioRecorder(url: url, settings: settings)
            recorder.isMeteringEnabled = true
            recorder.delegate = self
            guard recorder.prepareToRecord(), recorder.record() else {
                errorMessage = "녹음을 시작하지 못했습니다."
                return
            }
            self.recorder = recorder
            currentFileURL = url
            recordingStartedAt = Date()
            elapsed = 0
            level = 0
            isPaused = false
            isRecording = true
            startTimer()
        } catch {
            errorMessage = "녹음기를 만들지 못했습니다: \(error.localizedDescription)"
        }
    }

    // MARK: - 일시정지·재개·정지

    func pauseRecording() {
        guard isRecording, !isPaused, let recorder else { return }
        recorder.pause()
        isPaused = true
        level = 0
    }

    func resumeRecording() {
        guard isRecording, isPaused, let recorder else { return }
        recorder.record()
        isPaused = false
    }

    func togglePause() {
        if isPaused { resumeRecording() } else { pauseRecording() }
    }

    func stopRecording() {
        guard isRecording, let recorder else { return }
        let duration = recorder.currentTime
        recorder.stop()
        finishRecording(duration: duration, success: true)
    }

    private func finishRecording(duration: TimeInterval, success: Bool) {
        timer?.invalidate()
        timer = nil
        let url = currentFileURL
        recorder = nil
        currentFileURL = nil
        isRecording = false
        isPaused = false
        elapsed = 0
        level = 0
        try? AVAudioSession.sharedInstance().setActive(false, options: [.notifyOthersOnDeactivation])

        guard success, let url else { return }
        let attributes = try? FileManager.default.attributesOfItem(atPath: url.path)
        let size = (attributes?[.size] as? NSNumber)?.int64Value ?? 0
        guard size > 0 else {
            try? FileManager.default.removeItem(at: url)
            return
        }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "M월 d일 HH:mm 녹음"
        let note = VoiceNote(id: UUID().uuidString,
                             fileName: url.lastPathComponent,
                             title: formatter.string(from: recordingStartedAt),
                             durationSec: duration,
                             recordedAt: recordingStartedAt,
                             sizeBytes: size,
                             uploadState: .pending,
                             serverId: nil,
                             uploadError: nil)
        notes.insert(note, at: 0)
        saveNotes()
        Task { await upload(noteID: note.id) }
    }

    nonisolated func audioRecorderDidFinishRecording(_ recorder: AVAudioRecorder, successfully flag: Bool) {
        // 통화·다른 앱의 녹음 등으로 중단된 경우에도 지금까지 녹음한 파일을 저장합니다
        Task { @MainActor in
            guard self.recorder === recorder, self.isRecording else { return }   // stopRecording() 이 이미 정리한 경우
            self.finishRecording(duration: recorder.currentTime, success: flag)
        }
    }

    private func startTimer() {
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.updateMeters() }
        }
    }

    private func updateMeters() {
        guard let recorder, isRecording else { return }
        elapsed = recorder.currentTime
        if isPaused {
            level = 0
            return
        }
        recorder.updateMeters()
        let power = recorder.averagePower(forChannel: 0)   // -160...0 dB
        let normalized = (power + 50) / 50                  // -50dB 이하 → 0
        level = max(0, min(1, normalized))
    }

    // MARK: - 업로드

    /// 실패한 녹음도 같은 함수로 다시 보낼 수 있습니다.
    func upload(noteID: String) async {
        guard let index = notes.firstIndex(where: { $0.id == noteID }) else { return }
        if notes[index].uploadState == .uploading { return }
        let note = notes[index]
        let url = fileURL(for: note)
        guard FileManager.default.fileExists(atPath: url.path) else {
            updateNote(noteID) { $0.uploadState = .failed; $0.uploadError = "로컬 녹음 파일이 없습니다" }
            return
        }

        let settings = AppSettings.shared
        guard let routes = settings.apiRoutes else {
            updateNote(noteID) { $0.uploadState = .failed; $0.uploadError = "설정에서 서버 주소와 토큰을 입력하세요" }
            return
        }
        guard NetworkMonitor.shared.allows(cellular: settings.allowCellular) else {
            updateNote(noteID) {
                $0.uploadState = .failed
                $0.uploadError = settings.allowCellular ? "인터넷 연결을 기다리는 중" : "와이파이 연결을 기다리는 중 (설정에서 데이터 전송을 켤 수 있어요)"
            }
            return
        }

        updateNote(noteID) { $0.uploadState = .uploading; $0.uploadError = nil }

        var candidates: [APIEndpoint] = []
        if let local = routes.localURL { candidates.append(routes.endpoint(local, external: false)) }
        if let external = routes.externalURL { candidates.append(routes.endpoint(external, external: true)) }

        let fileData: Data
        do {
            fileData = try await Task.detached(priority: .utility) { try Data(contentsOf: url) }.value
        } catch {
            updateNote(noteID) { $0.uploadState = .failed; $0.uploadError = "녹음 파일을 읽지 못했습니다" }
            return
        }

        var lastError = "서버 주소를 입력하세요"
        for endpoint in candidates {
            do {
                let result = try await send(endpoint, note: note, fileData: fileData, allowCellular: settings.allowCellular)
                if result.ok {
                    uploadRouteLabel = endpoint.isExternal ? "외부 ngrok" : "집 Wi-Fi"
                    updateNote(noteID) {
                        $0.uploadState = .uploaded
                        $0.serverId = result.id
                        $0.uploadError = nil
                    }
                    return
                }
                lastError = result.message
                if [400, 401, 413, 503].contains(result.status) { break }
            } catch {
                lastError = error.localizedDescription
            }
        }
        updateNote(noteID) { $0.uploadState = .failed; $0.uploadError = lastError }
    }

    func retry(_ note: VoiceNote) {
        Task { await upload(noteID: note.id) }
    }

    /// 아직 못 보낸 녹음을 한 번에 다시 시도합니다.
    func retryAllFailed() {
        for note in notes where note.uploadState == .failed || note.uploadState == .pending {
            Task { await upload(noteID: note.id) }
        }
    }

    private func updateNote(_ id: String, _ change: (inout VoiceNote) -> Void) {
        guard let index = notes.firstIndex(where: { $0.id == id }) else { return }
        var copy = notes[index]
        change(&copy)
        notes[index] = copy
        saveNotes()
    }

    private struct SendResult {
        let ok: Bool
        let status: Int
        let message: String
        let id: String?
    }

    private func send(_ endpoint: APIEndpoint, note: VoiceNote, fileData: Data, allowCellular: Bool) async throws -> SendResult {
        var request = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/voice/upload"))
        request.httpMethod = "POST"
        request.timeoutInterval = 180
        request.allowsCellularAccess = allowCellular
        request.allowsExpensiveNetworkAccess = allowCellular
        request.allowsConstrainedNetworkAccess = allowCellular
        request.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        if endpoint.isExternal { request.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
        request.setValue("multipart/form-data; boundary=\(Self.uploadBoundary)", forHTTPHeaderField: "Content-Type")
        request.httpBody = multipartBody(note: note, fileData: fileData)

        let (data, response) = try await URLSession.lanTrust.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if status == 200 {
            return SendResult(ok: true, status: status, message: "", id: json?["id"] as? String)
        }
        let message = (json?["error"] as? String) ?? "서버 오류 \(status)"
        return SendResult(ok: false, status: status, message: message, id: nil)
    }

    private func multipartBody(note: VoiceNote, fileData: Data) -> Data {
        var body = Data()
        let boundary = Self.uploadBoundary
        func append(_ text: String) { body.append(Data(text.utf8)) }

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"title\"\r\n\r\n")
        append("\(note.title)\r\n")

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"duration_sec\"\r\n\r\n")
        append("\(String(format: "%.1f", note.durationSec))\r\n")

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"recorded_at\"\r\n\r\n")
        append("\(ISO8601DateFormatter().string(from: note.recordedAt))\r\n")

        append("--\(boundary)\r\n")
        append("Content-Disposition: form-data; name=\"file\"; filename=\"\(note.fileName)\"\r\n")
        append("Content-Type: audio/mp4\r\n\r\n")
        body.append(fileData)
        append("\r\n--\(boundary)--\r\n")
        return body
    }

    // MARK: - 로컬 재생

    func togglePlayback(_ note: VoiceNote) {
        if playingId == note.id {
            stopPlayback()
            return
        }
        stopPlayback()
        if isRecording { return }   // 녹음 중에는 재생하지 않습니다
        let url = fileURL(for: note)
        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playback, mode: .default)
            try session.setActive(true)
            let player = try AVAudioPlayer(contentsOf: url)
            player.delegate = self
            guard player.play() else { return }
            self.player = player
            playingId = note.id
        } catch {
            errorMessage = "녹음을 재생하지 못했습니다: \(error.localizedDescription)"
        }
    }

    func stopPlayback() {
        player?.stop()
        player = nil
        playingId = nil
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in
            self.player = nil
            self.playingId = nil
        }
    }
}
