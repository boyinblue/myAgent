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

/// 무음 감지(VAD) 녹음 엔진.
///
/// `AVAudioRecorder.pause()` 는 마이크까지 끊어 자동 재개가 불가능하므로
/// `AVAudioEngine` 입력 탭으로 마이크를 계속 들으면서 파일 쓰기만 멈춥니다.
/// - 말소리가 `pauseAfterSilence`(1초) 이상 없으면 파일 저장을 멈추고 **자동 대기(`autoPaused`)**
/// - 말소리가 다시 들리면 최근 `preRollSeconds`(0.3초)를 프리롤로 먼저 써 넣고 **자동 재개**
/// - 연속 무음이 `stopAfterSilence`(5분)를 넘으면 **종료 요청**(`onStopRequested`)
/// - 수동 일시정지(`setManualPaused`) 중에는 버퍼를 버리기만 해 자동 재개되지 않습니다.
///
/// 탭 콜백은 오디오 스레드에서 돌기 때문에 상태는 모두 `lock` 으로 보호하고,
/// UI 갱신은 `VoiceRecorder` 의 타이머가 `snapshot()` 을 읽어 처리합니다.
final class VoiceVADEngine {
    enum Phase: Equatable {
        case recording
        case autoPaused
    }

    struct Snapshot {
        let phase: Phase
        let elapsed: TimeInterval        // 실제 파일에 저장된 음성 길이(초)
        let silenceElapsed: TimeInterval // 연속 무음 경과(초) — 1초에 대기, 300초에 종료
        let level: Float                 // 0...1 실시간 마이크 레벨
        let hasVoice: Bool               // 말소리를 한 번이라도 감지했는지
        let stopRequested: Bool          // 무음 5분 초과 → 녹음 종료 필요
    }

    /// 기본 동작 값
    static let thresholdDb: Float = -42              // 이 값 이상이면 말소리로 봅니다 (dBFS)
    static let pauseAfterSilence: TimeInterval = 1.0
    static let stopAfterSilence: TimeInterval = 300.0
    static let preRollSeconds: TimeInterval = 0.3
    static let resumeConfirmSeconds: TimeInterval = 0.08
    static let sampleRate: Double = 44100

    let fileURL: URL
    /// 무음 5분 초과로 녹음을 마쳐야 할 때 (메인 큐에서 호출)
    var onStopRequested: (() -> Void)?
    /// 전화 수신·경로 변경 등으로 마이크가 끊겼을 때 (메인 큐에서 호출)
    var onInterrupted: (() -> Void)?

    private let engine = AVAudioEngine()
    private let lock = NSLock()
    private var file: AVAudioFile?
    private var converter: AVAudioConverter?
    private var outputFormat: AVAudioFormat?
    private var observers: [NSObjectProtocol] = []
    private var tapInstalled = false

    private var phase: Phase = .recording
    private var manualPaused = false
    private var stopped = false
    private var stopNotified = false
    private var writtenFrames: AVAudioFramePosition = 0
    private var silenceElapsed: TimeInterval = 0
    private var voicedRun: TimeInterval = 0
    private var level: Float = 0
    private var hasVoice = false
    private var preRoll: [AVAudioPCMBuffer] = []
    private var preRollFrames: AVAudioFramePosition = 0

    init(url: URL) {
        self.fileURL = url
    }

    /// 엔진이 아직 돌고 있는지 (백그라운드 전환 뒤 살아 있는지 확인용)
    var isRunning: Bool { engine.isRunning }

    // MARK: - 시작·정리

    func start() throws {
        let input = engine.inputNode
        let inputFormat = input.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0, inputFormat.channelCount > 0 else {
            throw NSError(domain: "VoiceVADEngine", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "마이크 입력을 찾지 못했습니다."])
        }

        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatMPEG4AAC),
            AVSampleRateKey: Self.sampleRate,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 128000,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
        ]
        let audioFile = try AVAudioFile(forWriting: fileURL, settings: settings,
                                        commonFormat: .pcmFormatFloat32, interleaved: false)
        let procFormat = audioFile.processingFormat

        let matches = inputFormat.commonFormat == procFormat.commonFormat
            && inputFormat.isInterleaved == procFormat.isInterleaved
            && inputFormat.sampleRate == procFormat.sampleRate
            && inputFormat.channelCount == procFormat.channelCount
        var newConverter: AVAudioConverter?
        if !matches {
            guard let created = AVAudioConverter(from: inputFormat, to: procFormat) else {
                throw NSError(domain: "VoiceVADEngine", code: 2,
                              userInfo: [NSLocalizedDescriptionKey: "오디오 형식을 변환할 수 없습니다."])
            }
            newConverter = created
        }

        lock.lock()
        file = audioFile
        converter = newConverter
        outputFormat = procFormat
        lock.unlock()

        input.installTap(onBus: 0, bufferSize: 1024, format: inputFormat) { [weak self] buffer, _ in
            self?.handleTap(buffer)
        }
        tapInstalled = true
        installObservers()

        engine.prepare()
        do {
            try engine.start()
        } catch {
            cleanup()
            throw error
        }
    }

    /// 지금까지 쓴 파일을 닫고(마무리) 엔진을 내립니다. 여러 번 불러도 안전합니다.
    func stop() {
        lock.lock()
        stopped = true
        lock.unlock()
        cleanup()
    }

    func cleanup() {
        for observer in observers {
            NotificationCenter.default.removeObserver(observer)
        }
        observers.removeAll()
        if tapInstalled {
            engine.inputNode.removeTap(onBus: 0)
            tapInstalled = false
        }
        if engine.isRunning {
            engine.stop()
        }
        lock.lock()
        file = nil          // AVAudioFile 이 해제되며 .m4a 헤더를 마무리합니다
        converter = nil
        outputFormat = nil
        preRoll.removeAll()
        preRollFrames = 0
        lock.unlock()
    }

    private func installObservers() {
        let center = NotificationCenter.default
        let interruption = center.addObserver(forName: AVAudioSession.interruptionNotification,
                                              object: AVAudioSession.sharedInstance(),
                                              queue: nil) { [weak self] note in
            guard let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: raw),
                  type == .began else { return }
            self?.notifyInterrupted()
        }
        let configuration = center.addObserver(forName: .AVAudioEngineConfigurationChange,
                                               object: engine,
                                               queue: nil) { [weak self] _ in
            self?.notifyInterrupted()
        }
        observers = [interruption, configuration]
    }

    private func notifyInterrupted() {
        DispatchQueue.main.async { [weak self] in
            self?.onInterrupted?()
        }
    }

    // MARK: - 상태 읽기·수동 제어

    func snapshot() -> Snapshot {
        lock.lock()
        defer { lock.unlock() }
        return Snapshot(phase: phase,
                        elapsed: Double(writtenFrames) / Self.sampleRate,
                        silenceElapsed: silenceElapsed,
                        level: manualPaused ? 0 : level,
                        hasVoice: hasVoice,
                        stopRequested: stopNotified)
    }

    /// 수동 일시정지. 켜는 동안에는 버퍼를 버리기만 해서 자동 대기·자동 재개가 일어나지 않습니다.
    func setManualPaused(_ paused: Bool) {
        lock.lock()
        defer { lock.unlock() }
        manualPaused = paused
        if paused {
            level = 0
        } else if !stopped {
            phase = .recording
            silenceElapsed = 0
            voicedRun = 0
            preRoll.removeAll()
            preRollFrames = 0
        }
    }

    // MARK: - 오디오 탭 처리

    private func handleTap(_ buffer: AVAudioPCMBuffer) {
        lock.lock()
        let timedOut = process(buffer)
        lock.unlock()
        if timedOut {
            DispatchQueue.main.async { [weak self] in
                self?.onStopRequested?()
            }
        }
    }

    /// 잠금을 잡은 상태에서 한 버퍼를 처리합니다. 이번에 5분 무음을 넘기면 true.
    private func process(_ buffer: AVAudioPCMBuffer) -> Bool {
        guard !stopped, let file, let format = outputFormat else { return false }
        guard let out = convert(buffer, converter: converter, to: format), out.frameLength > 0 else { return false }
        let frames = Int(out.frameLength)
        let duration = Double(frames) / Self.sampleRate

        // 레벨·음성 판별 (RMS → dBFS)
        var sum: Float = 0
        if let samples = out.floatChannelData?[0] {
            for i in 0..<frames {
                let v = samples[i]
                sum += v * v
            }
        }
        let rms = sqrt(sum / Float(max(frames, 1)))
        let db = 20 * log10(max(rms, 0.0000001))
        let voiced = db >= Self.thresholdDb
        level = max(0, min(1, (db + 50) / 50))

        if manualPaused {
            level = 0
            return false
        }

        if phase == .recording {
            guard write(out, to: file, frames: frames) else { return false }
            if voiced {
                silenceElapsed = 0
                hasVoice = true
            } else {
                silenceElapsed += duration
                if silenceElapsed >= Self.pauseAfterSilence {
                    phase = .autoPaused
                    voicedRun = 0
                    preRoll.removeAll()
                    preRollFrames = 0
                }
            }
            return false
        }

        // 자동 대기 중: 파일에는 쓰지 않고 최근 0.3초를 프리롤로 담아 둡니다
        if voiced {
            voicedRun += duration
            if voicedRun >= Self.resumeConfirmSeconds {
                writePreRoll(to: file)
                guard write(out, to: file, frames: frames) else { return false }
                phase = .recording
                hasVoice = true
                silenceElapsed = 0
                voicedRun = 0
            } else {
                appendPreRoll(out)
            }
            return false
        }

        voicedRun = 0
        appendPreRoll(out)
        silenceElapsed += duration
        if silenceElapsed >= Self.stopAfterSilence {
            stopped = true
            if !stopNotified {
                stopNotified = true
                return true
            }
        }
        return false
    }

    private func write(_ buffer: AVAudioPCMBuffer, to file: AVAudioFile, frames: Int) -> Bool {
        do {
            try file.write(from: buffer)
        } catch {
            stopped = true
            return false
        }
        writtenFrames += AVAudioFramePosition(frames)
        return true
    }

    private func writePreRoll(to file: AVAudioFile) {
        for buffer in preRoll {
            do {
                try file.write(from: buffer)
                writtenFrames += AVAudioFramePosition(buffer.frameLength)
            } catch {
                stopped = true
                break
            }
        }
        preRoll.removeAll()
        preRollFrames = 0
    }

    private func appendPreRoll(_ buffer: AVAudioPCMBuffer) {
        preRoll.append(buffer)
        preRollFrames += AVAudioFramePosition(buffer.frameLength)
        let limit = AVAudioFramePosition(Self.preRollSeconds * Self.sampleRate)
        while preRollFrames > limit, !preRoll.isEmpty {
            let dropped = preRoll.removeFirst()
            preRollFrames -= AVAudioFramePosition(dropped.frameLength)
        }
    }

    /// 입력 버퍼를 파일의 처리 포맷(44.1kHz 모노 Float32)으로 복사·변환합니다.
    private func convert(_ buffer: AVAudioPCMBuffer, converter: AVAudioConverter?, to format: AVAudioFormat) -> AVAudioPCMBuffer? {
        let frames = buffer.frameLength
        guard frames > 0 else { return nil }

        if let converter {
            let ratio = format.sampleRate / buffer.format.sampleRate
            let capacity = AVAudioFrameCount((Double(frames) * ratio).rounded(.up)) + 64
            guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return nil }
            var consumed = false
            var conversionError: NSError?
            let status = converter.convert(to: out, error: &conversionError) { _, inputStatus in
                if consumed {
                    inputStatus.pointee = .noDataNow
                    return nil
                }
                consumed = true
                inputStatus.pointee = .haveData
                return buffer
            }
            if status == .error || out.frameLength == 0 { return nil }
            return out
        }

        guard buffer.format.commonFormat == .pcmFormatFloat32,
              let source = buffer.floatChannelData?[0],
              let copy = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames),
              let destination = copy.floatChannelData?[0] else { return nil }
        copy.frameLength = frames
        memcpy(destination, source, Int(frames) * MemoryLayout<Float>.size)
        return copy
    }
}

/// `🎙 녹음` 탭과 홈 화면 위젯 딥링크가 함께 쓰는 녹음 엔진.
///
/// - 포맷: AAC(`.m4a`), 44.1kHz, 모노(1채널), 128kbps — 아이폰 기본 음성 메모와 같은 화질(1분에 약 1MB)
/// - 저장: `Documents/VoiceNotes/` 에 남기고, 녹음이 끝나면 집 LAN(`https://192.168.x.x`) → 외부(ngrok)
///   주소 순서로 `POST /api/voice/upload` 에 자동 전송합니다. 실패해도 파일은 남고 `재전송`할 수 있습니다.
/// - 백그라운드 녹음: Info.plist `UIBackgroundModes: audio` 로 화면을 꺼도 이어서 녹음합니다.
/// - 음성 감지 켜짐(기본): `VoiceVADEngine` — 무음 1초면 자동 대기, 말하면 자동 재개, 무음 5분이면 자동 종료·전송.
///   꺼짐: 기존 `AVAudioRecorder` 방식.
@MainActor
final class VoiceRecorder: NSObject, ObservableObject, AVAudioRecorderDelegate, AVAudioPlayerDelegate {
    static let shared = VoiceRecorder()

    @Published private(set) var isRecording = false
    @Published private(set) var isPaused = false
    @Published private(set) var isAutoPaused = false          // 무음 1초 이상 → 자동 대기
    @Published private(set) var elapsed: TimeInterval = 0     // 실제 저장된 음성 길이
    @Published private(set) var silenceElapsed: TimeInterval = 0 // 연속 무음 경과(5분에서 종료)
    @Published private(set) var level: Float = 0              // 0...1 미터링
    @Published private(set) var notes: [VoiceNote] = []
    @Published private(set) var playingId: String?
    @Published var errorMessage: String?
    @Published var noticeMessage: String?                     // 빈 녹음 정리·중단 안내
    @Published private(set) var uploadRouteLabel = ""

    private var recorder: AVAudioRecorder?
    private var vad: VoiceVADEngine?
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
        // 앱이 강제 종료(위로 쓸어 올림 등)될 때도 지금까지 녹음한 파일을 마무리해 둡니다
        NotificationCenter.default.addObserver(forName: UIApplication.willTerminateNotification,
                                               object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.isRecording else { return }
                self.stopRecording()
            }
        }
        // 백그라운드에서는 오디오 백그라운드 모드(UIBackgroundModes: audio)로 녹음을 계속합니다.
        // 다만 시스템이 마이크를 내려 버린 경우에는 그때까지를 안전하게 저장하고 마칩니다.
        for name in [UIApplication.didEnterBackgroundNotification, UIApplication.didBecomeActiveNotification] {
            NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor in self?.handleLifecycleCheck() }
            }
        }
    }

    private func handleLifecycleCheck() {
        guard isRecording, let vad else { return }
        if !vad.isRunning {
            finishVAD(reason: "백그라운드에서 마이크가 멈춰 여기까지 저장했습니다.")
        }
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
        noticeMessage = nil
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

        // 음성 감지(VAD)가 켜져 있으면 AVAudioEngine 엔진으로 시작하고,
        // 열지 못하면 기존 AVAudioRecorder 방식으로 이어서 녹음합니다.
        if AppSettings.shared.voiceAutoPause, startVAD(url: url) {
            return
        }
        startRecorder(url: url)
    }

    private func startVAD(url: URL) -> Bool {
        let engine = VoiceVADEngine(url: url)
        engine.onStopRequested = { [weak self] in
            Task { @MainActor in self?.handleVADTimeout() }
        }
        engine.onInterrupted = { [weak self] in
            Task { @MainActor in self?.handleVADInterrupted() }
        }
        do {
            try engine.start()
        } catch {
            engine.cleanup()
            return false
        }
        vad = engine
        currentFileURL = url
        recordingStartedAt = Date()
        elapsed = 0
        silenceElapsed = 0
        level = 0
        isPaused = false
        isAutoPaused = false
        isRecording = true
        startTimer()
        return true
    }

    private func startRecorder(url: URL) {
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
            silenceElapsed = 0
            level = 0
            isPaused = false
            isAutoPaused = false
            isRecording = true
            startTimer()
        } catch {
            errorMessage = "녹음기를 만들지 못했습니다: \(error.localizedDescription)"
        }
    }

    // MARK: - 일시정지·재개·정지

    func pauseRecording() {
        guard isRecording, !isPaused else { return }
        if let vad {
            vad.setManualPaused(true)
            isPaused = true
            level = 0
            return
        }
        guard let recorder else { return }
        recorder.pause()
        isPaused = true
        level = 0
    }

    func resumeRecording() {
        guard isRecording, isPaused else { return }
        if let vad {
            vad.setManualPaused(false)
            isPaused = false
            return
        }
        guard let recorder else { return }
        recorder.record()
        isPaused = false
    }

    func togglePause() {
        if isPaused { resumeRecording() } else { pauseRecording() }
    }

    func stopRecording() {
        if vad != nil {
            finishVAD(reason: nil)
            return
        }
        guard isRecording, let recorder else { return }
        let duration = recorder.currentTime
        recorder.stop()
        finishRecording(duration: duration, success: true)
    }

    private func handleVADTimeout() {
        guard isRecording, vad != nil else { return }
        finishVAD(reason: nil)
    }

    private func handleVADInterrupted() {
        guard isRecording, vad != nil else { return }
        finishVAD(reason: "전화·다른 앱 사용 등으로 마이크가 끊겨 여기까지 저장했습니다.")
    }

    /// 음성 감지 녹음을 마칩니다. 말이 한 마디도 없다가 5분 무음으로 끝난 녹음은 저장하지 않고 지웁니다.
    private func finishVAD(reason: String?) {
        guard isRecording, let engine = vad else { return }
        let snapshot = engine.snapshot()
        engine.stop()
        vad = nil
        timer?.invalidate()
        timer = nil
        let url = currentFileURL
        currentFileURL = nil
        isRecording = false
        isPaused = false
        isAutoPaused = false
        elapsed = 0
        silenceElapsed = 0
        level = 0
        try? AVAudioSession.sharedInstance().setActive(false, options: [.notifyOthersOnDeactivation])

        guard let url else { return }
        guard snapshot.hasVoice, snapshot.elapsed >= 0.2 else {
            try? FileManager.default.removeItem(at: url)
            noticeMessage = reason ?? "음성이 감지되지 않아 녹음을 저장하지 않았습니다."
            return
        }
        if let reason { noticeMessage = reason }
        saveCompletedRecording(url: url, duration: snapshot.elapsed)
    }

    private func finishRecording(duration: TimeInterval, success: Bool) {
        timer?.invalidate()
        timer = nil
        let url = currentFileURL
        recorder = nil
        currentFileURL = nil
        isRecording = false
        isPaused = false
        isAutoPaused = false
        elapsed = 0
        silenceElapsed = 0
        level = 0
        try? AVAudioSession.sharedInstance().setActive(false, options: [.notifyOthersOnDeactivation])

        guard success, let url else { return }
        saveCompletedRecording(url: url, duration: duration)
    }

    private func saveCompletedRecording(url: URL, duration: TimeInterval) {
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
        if let vad {
            let snapshot = vad.snapshot()
            elapsed = snapshot.elapsed
            silenceElapsed = snapshot.silenceElapsed
            let autoPaused = snapshot.phase == .autoPaused
            if isAutoPaused != autoPaused { isAutoPaused = autoPaused }
            level = isPaused ? 0 : snapshot.level
            if snapshot.stopRequested {
                finishVAD(reason: nil)   // 무음 5분 경과 → 자동 종료·전송
            }
            return
        }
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
