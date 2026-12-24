import Foundation
import SwiftUI

/// `🎙 녹음` 탭 — 큰 원형 녹음/정지 버튼, 일시정지, 타이머, 레벨 바, 최근 녹음 목록(업로드 상태·재전송·재생).
/// 음성 감지(VAD)가 켜져 있으면 무음 1초에 자동 대기, 말하면 자동 재개, 무음 5분에 자동 종료·전송합니다.
struct VoiceRecordView: View {
    @ObservedObject var recorder: VoiceRecorder
    @EnvironmentObject var settings: AppSettings
    @EnvironmentObject var network: NetworkMonitor

    var body: some View {
        NavigationStack {
            List {
                Section {
                    recorderPanel
                        .listRowInsets(EdgeInsets(top: 20, leading: 16, bottom: 20, trailing: 16))
                }

                Section {
                    voiceDetectionToggle
                    LabeledContent("녹음 품질", value: "AAC · 44.1kHz · 모노 · 128kbps")
                    LabeledContent("서버") {
                        if settings.apiRoutes == nil {
                            Text("설정에서 주소·토큰 필요").foregroundStyle(.orange)
                        } else {
                            Text(serverStatusText).foregroundStyle(.secondary)
                        }
                    }
                    if !recorder.uploadRouteLabel.isEmpty {
                        LabeledContent("최근 전송 경로", value: recorder.uploadRouteLabel)
                    }
                } header: {
                    Text("녹음 설정")
                } footer: {
                    Text("녹음이 끝나면 집 Wi-Fi 주소를 먼저 확인하고, 닿지 않으면 외부(ngrok) 주소로 자동 전송합니다. 실패해도 녹음 파일은 아이폰 안에 남아 있어 ‘재전송’할 수 있습니다. 홈 화면의 ‘🎙 빠른 녹음’ 위젯을 누르면 앱이 열리며 바로 녹음이 시작됩니다.")
                }

                Section {
                    if recorder.notes.isEmpty {
                        Text("아직 녹음이 없습니다. 위의 빨간 버튼을 눌러 녹음을 시작하세요.")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    } else {
                        ForEach(recorder.notes) { note in
                            VoiceNoteRow(note: note, recorder: recorder)
                        }
                    }
                } header: {
                    HStack {
                        Text("최근 녹음")
                        Spacer()
                        if recorder.notes.contains(where: { $0.uploadState == .failed || $0.uploadState == .pending }) {
                            Button("실패한 것 모두 재전송") { recorder.retryAllFailed() }
                                .font(.caption)
                        }
                    }
                }
            }
            .navigationTitle("녹음")
        }
    }

    private var voiceDetectionToggle: some View {
        Toggle(isOn: $settings.voiceAutoPause) {
            VStack(alignment: .leading, spacing: 2) {
                Text("음성 감지 (1초 대기 · 5분 종료)")
                    .font(.subheadline.weight(.semibold))
                Text("말소리가 1초간 없으면 저장을 멈추고, 말하면 자동으로 이어 녹음합니다. 5분간 무음이면 녹음을 끝내고 자동 전송합니다.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .disabled(recorder.isRecording)
    }

    private var serverStatusText: String {
        if !network.allows(cellular: settings.allowCellular) {
            return settings.allowCellular ? "인터넷 연결 대기 중" : "와이파이 연결 대기 중"
        }
        return "준비됨"
    }

    // MARK: - 녹음 패널

    private var recorderPanel: some View {
        VStack(spacing: 14) {
            elapsedText
            statusBadge
            silenceHint
            levelBar
            recordButton
            secondaryControls
            messages
        }
        .frame(maxWidth: .infinity)
    }

    private var elapsedText: some View {
        Text(timeText(recorder.elapsed))
            .font(.system(size: 44, weight: .bold, design: .rounded))
            .monospacedDigit()
            .foregroundStyle(timerColor)
    }

    private var timerColor: Color {
        guard recorder.isRecording else { return .primary }
        if recorder.isPaused { return .orange }
        if recorder.isAutoPaused { return .blue }
        return .red
    }

    @ViewBuilder private var statusBadge: some View {
        if recorder.isRecording {
            Text(statusText)
                .font(.footnote.weight(.semibold))
                .padding(.horizontal, 12)
                .padding(.vertical, 5)
                .background(statusColor.opacity(0.15), in: Capsule())
                .foregroundStyle(statusColor)
        } else {
            Text("대기 중")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
    }

    @ViewBuilder private var silenceHint: some View {
        if recorder.isRecording, recorder.isAutoPaused, !recorder.isPaused {
            Text("무음 대기 \(shortTime(recorder.silenceElapsed)) / 5:00")
                .font(.footnote.monospacedDigit())
                .foregroundStyle(.secondary)
        }
    }

    private var statusColor: Color {
        if recorder.isPaused { return .orange }
        if recorder.isAutoPaused { return .blue }
        return .red
    }

    private var statusText: String {
        guard recorder.isRecording else { return "대기 중" }
        if recorder.isPaused { return "일시정지" }
        if recorder.isAutoPaused { return "💤 무음 대기 중 — 말하면 자동 재개" }
        return "🎙️ 녹음 중"
    }

    private var recordButton: some View {
        Button {
            if recorder.isRecording {
                recorder.stopRecording()
            } else {
                recorder.startRecording()
            }
        } label: {
            ZStack {
                Circle()
                    .fill(recorder.isRecording ? Color.red.opacity(0.18) : Color.red)
                    .frame(width: 104, height: 104)
                Circle()
                    .strokeBorder(Color.red.opacity(recorder.isRecording ? 0.5 : 0), lineWidth: 4)
                    .frame(width: 120, height: 120)
                Image(systemName: recorder.isRecording ? "stop.fill" : "mic.fill")
                    .font(.system(size: recorder.isRecording ? 34 : 40, weight: .bold))
                    .foregroundStyle(recorder.isRecording ? Color.red : Color.white)
            }
            .frame(height: 128)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(recorder.isRecording ? "녹음 정지" : "녹음 시작")
    }

    @ViewBuilder private var secondaryControls: some View {
        if recorder.isRecording {
            Button {
                recorder.togglePause()
            } label: {
                Label(recorder.isPaused ? "재개" : "일시정지",
                      systemImage: recorder.isPaused ? "play.circle.fill" : "pause.circle.fill")
                    .font(.headline)
            }
            .buttonStyle(.bordered)
        } else {
            Text("버튼을 누르면 바로 녹음이 시작됩니다")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    @ViewBuilder private var messages: some View {
        if let message = recorder.errorMessage {
            Text(message)
                .font(.footnote)
                .foregroundStyle(.red)
                .multilineTextAlignment(.center)
        }
        if let notice = recorder.noticeMessage {
            Text(notice)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
        }
    }

    private var levelBar: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(Color.secondary.opacity(0.18))
                Capsule()
                    .fill(LinearGradient(colors: [Color.green, Color.yellow, Color.red],
                                         startPoint: .leading, endPoint: .trailing))
                    .frame(width: max(6, geo.size.width * CGFloat(recorder.isRecording ? recorder.level : 0)))
                    .animation(.easeOut(duration: 0.08), value: recorder.level)
            }
        }
        .frame(height: 10)
        .padding(.horizontal, 24)
    }

    private func timeText(_ seconds: TimeInterval) -> String {
        let total = max(0, seconds)
        let minutes = Int(total) / 60
        let secs = Int(total) % 60
        let tenths = Int((total - floor(total)) * 10)
        return String(format: "%02d:%02d.%d", minutes, secs, tenths)
    }

    private func shortTime(_ seconds: TimeInterval) -> String {
        let total = Int(max(0, seconds))
        return String(format: "%d:%02d", total / 60, total % 60)
    }
}

private struct VoiceNoteRow: View {
    let note: VoiceNote
    @ObservedObject var recorder: VoiceRecorder

    private static let dateFormatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "M/d HH:mm"
        return formatter
    }()

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Button {
                recorder.togglePlayback(note)
            } label: {
                Image(systemName: recorder.playingId == note.id ? "stop.circle.fill" : "play.circle.fill")
                    .font(.system(size: 28))
                    .foregroundStyle(recorder.playingId == note.id ? Color.red : Color.accentColor)
            }
            .buttonStyle(.plain)
            .disabled(recorder.isRecording)
            .accessibilityLabel(recorder.playingId == note.id ? "재생 정지" : "녹음 재생")

            VStack(alignment: .leading, spacing: 3) {
                Text(note.title).font(.subheadline.weight(.semibold)).lineLimit(1)
                Text("\(durationText) · \(sizeText) · \(Self.dateFormatter.string(from: note.recordedAt))")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let error = note.uploadError, !error.isEmpty {
                    Text(error).font(.caption2).foregroundStyle(.red).lineLimit(2)
                }
            }

            Spacer(minLength: 4)

            VStack(alignment: .trailing, spacing: 5) {
                Text(note.uploadState.label)
                    .font(.caption2.weight(.semibold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 3)
                    .background(stateColor.opacity(0.15), in: Capsule())
                    .foregroundStyle(stateColor)
                if note.uploadState == .failed || note.uploadState == .pending {
                    Button("재전송") { recorder.retry(note) }
                        .font(.caption)
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                }
            }
        }
        .padding(.vertical, 3)
    }

    private var stateColor: Color {
        switch note.uploadState {
        case .uploaded: return .green
        case .uploading: return .blue
        case .pending: return .orange
        case .failed: return .red
        }
    }

    private var durationText: String {
        let total = Int(note.durationSec.rounded())
        return String(format: "%02d:%02d", total / 60, total % 60)
    }

    private var sizeText: String {
        ByteCountFormatter.string(fromByteCount: note.sizeBytes, countStyle: .file)
    }
}
