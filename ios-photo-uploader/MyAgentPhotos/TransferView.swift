import Photos
import SwiftUI

/// 설정 › 전송: 진행 상황과 시작·일시 정지
struct TransferView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @EnvironmentObject var network: NetworkMonitor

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
        }
        .navigationTitle("전송")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await uploader.sync(reason: "당겨서 새로고침") }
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
