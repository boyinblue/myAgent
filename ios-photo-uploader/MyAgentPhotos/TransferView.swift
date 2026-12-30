import Photos
import SwiftUI

/// 설정 › 전송: 진행 상황과 시작·일시 정지
struct TransferView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @EnvironmentObject var network: NetworkMonitor
    @ObservedObject private var reupload = ReuploadSync.shared

    var body: some View {
        List {
            if !uploader.isAuthorized {
                Section { permissionRow }
            } else if uploader.authorization == .limited {
                Section {
                    Button { openSystemSettings() } label: {
                        Label("일부 사진만 허용됨", systemImage: "exclamationmark.triangle")
                    }
                }
            }

            Section {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("\(uploader.uploadedCount)").font(.title2.weight(.semibold)).monospacedDigit()
                        Text("/ \(uploader.totalAssets)").monospacedDigit().foregroundStyle(.secondary)
                        Spacer()
                        toggleButton
                    }
                    if uploader.totalAssets > 0 {
                        ProgressView(value: Double(min(uploader.uploadedCount, uploader.totalAssets)),
                                     total: Double(uploader.totalAssets))
                    }
                    if !uploader.message.isEmpty {
                        Text(uploader.message).font(.footnote).foregroundStyle(.secondary)
                    }
                    if let error = uploader.lastError {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                }
                .padding(.vertical, 4)
            }

            if !uploader.inFlightNames.isEmpty {
                Section {
                    ForEach(sendingIds, id: \.self) { assetId in
                        UploadingRow(assetId: assetId, fileName: uploader.inFlightNames[assetId] ?? "",
                                     progress: uploader.progress[assetId])
                    }
                    if uploader.inFlightNames.count > sendingIds.count {
                        Label("+\(uploader.inFlightNames.count - sendingIds.count)", systemImage: "tray.full")
                            .font(.footnote).foregroundStyle(.secondary)
                            .accessibilityLabel("그 밖에 \(uploader.inFlightNames.count - sendingIds.count)개 대기 중")
                    }
                }
            }

            Section {
                LabeledContent {
                    Text(network.label).foregroundStyle(networkOK ? Color.secondary : Color.orange)
                } label: {
                    Label("네트워크", systemImage: "wifi")
                }
                LabeledContent {
                    Text(settings.transport == .api ? uploader.routeLabel : settings.transport.label)
                } label: {
                    Label("경로", systemImage: "point.topleft.down.to.point.bottomright.curvepath")
                }
                NavigationLink { LibraryView() } label: {
                    Label("보낸 사진", systemImage: "checkmark.circle")
                }
                .disabled(!uploader.isAuthorized)
            }

            reuploadSection
        }
        .navigationTitle("전송")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable {
            await reupload.checkReuploadNeeded()
            await uploader.sync(reason: "당겨서 새로고침")
        }
        .task { await reupload.checkReuploadNeeded() }
    }

    /// 🔁 USB 손상 파일 재전송 — 서버에 대기 중인 요청 수와 수동 [재전송 시작] 버튼
    private var reuploadSection: some View {
        Section {
            LabeledContent("재전송 필요") {
                HStack(spacing: 6) {
                    if reupload.checking { ProgressView() }
                    Text(reupload.checked ? "\(reupload.neededCount)개" : "확인 전")
                        .foregroundStyle(.secondary).monospacedDigit()
                }
            }
            if uploader.isAuthorized {
                if reupload.running {
                    if reupload.total > 0 {
                        ProgressView(value: Double(min(reupload.processed, reupload.total)),
                                     total: Double(max(reupload.total, 1)))
                    }
                    HStack {
                        Text(reupload.total > 0 ? "\(reupload.processed) / \(reupload.total) · \(reupload.status)" : reupload.status)
                            .font(.footnote).foregroundStyle(.secondary)
                        Spacer()
                        Button("취소", role: .cancel) { reupload.cancel() }
                            .font(.footnote)
                    }
                } else {
                    Button {
                        reupload.runReupload()
                    } label: {
                        Label("재전송 시작", systemImage: "arrow.clockwise")
                    }
                    .disabled(reupload.checking || reupload.neededCount == 0)
                }
            }
            if !reupload.running, let summary = reupload.summary {
                Text(summary.headline).font(.footnote).foregroundStyle(.secondary)
            }
            if let error = reupload.lastError {
                Text(error).font(.footnote).foregroundStyle(.red)
            }
        } header: {
            Label("USB 손상 파일 재전송", systemImage: "arrow.triangle.2.circlepath")
        } footer: {
            Text("USB 복사 때 원본이 손상된 사진 자리에, 아이폰 사진 보관함의 원본을 다시 보내 서버의 손상본을 대체합니다. 이름·크기·정상본 SHA-256 으로 한 번 더 확인한 뒤 보내고, 서버에서는 손상본이 정리함(되돌리기 가능)으로 옮겨집니다. 동영상 전송 설정과 관계없이 처리하고, 실패한 항목은 다시 시도할 수 있습니다.")
        }
    }

    private var toggleButton: some View {
        Button {
            Task { await uploader.toggle() }
        } label: {
            Image(systemName: uploader.isRunning ? "pause.circle.fill" : "play.circle.fill").font(.system(size: 40))
        }
        .buttonStyle(.borderless)
        .disabled(!uploader.isAuthorized || settings.config == nil)
        .accessibilityLabel(uploader.isRunning ? "일시 정지" : "전송 시작")
    }

    /// 화면에 줄로 보여 줄 사진: 실제로 전송 중인 것과 꺼내는 중인 것. 맡겨 두고 차례를 기다리는 것은 개수만 보여 줍니다.
    private var sendingIds: [String] {
        let ids = uploader.inFlightNames.keys.sorted()
        let active = ids.filter { (uploader.progress[$0] ?? 0) > 0 }
        let preparing = ids.filter { uploader.progress[$0] == nil }
        return Array((active + preparing).prefix(4))
    }

    private var networkOK: Bool { network.allows(cellular: settings.allowCellular) }

    @ViewBuilder private var permissionRow: some View {
        if uploader.authorization == .notDetermined {
            Button { Task { await uploader.requestAccess() } } label: {
                Label("사진 접근 허용", systemImage: "lock.open")
            }
        } else {
            Button { openSystemSettings() } label: {
                Label("사진 접근 허용", systemImage: "lock")
            }
        }
    }

    private func openSystemSettings() {
        if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
    }
}
