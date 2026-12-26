import Foundation
import SwiftUI

/// 녹음 탭 — 큰 녹음/정지 버튼, 타이머, 레벨 바, 최근 녹음 목록. 상태는 글자 대신 색과 아이콘으로 보여 줍니다.
/// 무음이면 멈추는 음성 감지(VAD)는 설정에서 켜고 끕니다.
struct VoiceRecordView: View {
    @ObservedObject var recorder: VoiceRecorder

    var body: some View {
        NavigationStack {
            List {
                Section {
                    recorderPanel
                        .listRowInsets(EdgeInsets(top: 20, leading: 16, bottom: 20, trailing: 16))
                }

                if !recorder.notes.isEmpty {
                    Section {
                        ForEach(recorder.notes) { VoiceNoteRow(note: $0, recorder: recorder) }
                    }
                }
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if recorder.notes.contains(where: { $0.uploadState == .failed || $0.uploadState == .pending }) {
                    Button { recorder.retryAllFailed() } label: { Image(systemName: "arrow.clockwise.icloud") }
                        .accessibilityLabel("실패한 것 모두 재전송")
                }
            }
        }
    }

    // MARK: - 녹음 패널

    private var recorderPanel: some View {
        VStack(spacing: 14) {
            elapsedText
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
            .accessibilityValue(statusText)
    }

    private var timerColor: Color {
        guard recorder.isRecording else { return .primary }
        if recorder.isPaused { return .orange }
        if recorder.isAutoPaused { return .blue }
        return .red
    }

    private var statusText: String {
        guard recorder.isRecording else { return "대기 중" }
        if recorder.isPaused { return "일시정지" }
        if recorder.isAutoPaused { return "무음 대기 중" }
        return "녹음 중"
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

    /// 녹음 중이 아닐 때도 자리를 남겨 화면이 흔들리지 않게 합니다
    private var secondaryControls: some View {
        Button { recorder.togglePause() } label: {
            Image(systemName: recorder.isPaused ? "play.circle.fill" : "pause.circle.fill").font(.system(size: 40))
        }
        .buttonStyle(.plain)
        .foregroundStyle(.secondary)
        .accessibilityLabel(recorder.isPaused ? "재개" : "일시정지")
        .opacity(recorder.isRecording ? 1 : 0)
        .disabled(!recorder.isRecording)
        .accessibilityHidden(!recorder.isRecording)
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
}

private struct VoiceNoteRow: View {
    let note: VoiceNote
    @ObservedObject var recorder: VoiceRecorder

    var body: some View {
        HStack(spacing: 12) {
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
                Text(note.title.replacingOccurrences(of: " 녹음", with: "")).font(.subheadline).lineLimit(1)
                Text(durationText).monospacedDigit()
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let error = note.uploadError, !error.isEmpty {
                    Text(error).font(.caption2).foregroundStyle(.red).lineLimit(2)
                }
            }

            Spacer(minLength: 4)

            uploadStatus
        }
        .padding(.vertical, 3)
    }

    /// 전송 상태 아이콘 — 전송되지 않은 것은 누르면 다시 보냅니다
    @ViewBuilder private var uploadStatus: some View {
        switch note.uploadState {
        case .uploaded:
            Image(systemName: "checkmark.icloud").foregroundStyle(.secondary).accessibilityLabel(note.uploadState.label)
        case .uploading:
            ProgressView().accessibilityLabel(note.uploadState.label)
        case .pending, .failed:
            Button { recorder.retry(note) } label: {
                Image(systemName: "arrow.clockwise.icloud").font(.title3)
                    .foregroundStyle(note.uploadState == .failed ? Color.red : Color.orange)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("재전송")
        }
    }

    private var durationText: String {
        let total = Int(note.durationSec.rounded())
        return String(format: "%02d:%02d", total / 60, total % 60)
    }
}
