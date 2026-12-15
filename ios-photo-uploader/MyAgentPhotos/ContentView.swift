import Photos
import SwiftUI

struct ContentView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @EnvironmentObject var network: NetworkMonitor
    @State private var showSettings = false

    var body: some View {
        NavigationStack {
            List {
                if !uploader.isAuthorized {
                    Section {
                        permissionRow
                    }
                } else if uploader.authorization == .limited {
                    Section {
                        Label("‘선택한 사진만’ 허용되어 있어 일부만 보냅니다. 설정 › 개인정보 보호 › 사진에서 ‘전체 접근’으로 바꿔 주세요.",
                              systemImage: "exclamationmark.triangle")
                            .font(.footnote)
                    }
                }
                if settings.config == nil {
                    Section {
                        Button("전송할 서버 정보 입력하기") { showSettings = true }
                    }
                }

                Section("상태") {
                    LabeledContent("네트워크") {
                        Text(network.label).foregroundStyle(networkOK ? Color.primary : Color.orange)
                    }
                    LabeledContent("전송 방식", value: "\(settings.transport.label) · " + (settings.allowCellular ? "와이파이 + 데이터" : "와이파이에서만"))
                    LabeledContent("보관함", value: "\(uploader.totalAssets)개")
                    LabeledContent("전송 완료", value: "\(uploader.uploadedCount)개")
                    LabeledContent("남은 사진", value: "\(uploader.pendingCount)개")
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
                    if uploader.savedThisRun + uploader.duplicateThisRun > 0 {
                        Text("이번에 새로 저장 \(uploader.savedThisRun)개 · 서버에 이미 있던 사진 \(uploader.duplicateThisRun)개")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                }

                if !uploader.inFlightNames.isEmpty {
                    Section("보내는 중") {
                        ForEach(uploader.inFlightNames.sorted(by: { $0.key < $1.key }), id: \.key) { _, name in
                            HStack {
                                ProgressView()
                                Text(name).lineLimit(1)
                            }
                        }
                    }
                }

                Section {
                    Button {
                        Task { await uploader.sync(reason: "직접") }
                    } label: {
                        Label("지금 확인하고 보내기", systemImage: "arrow.up.circle")
                    }
                    .disabled(settings.paused || !uploader.isAuthorized)
                    Button {
                        Task { await uploader.setPaused(!settings.paused) }
                    } label: {
                        settings.paused
                            ? Label("다시 시작", systemImage: "play.circle")
                            : Label("일시정지", systemImage: "pause.circle")
                    }
                } footer: {
                    Text("앱을 닫아도 맡긴 사진은 iOS가 이어서 보내고, 새 사진은 iOS가 틈날 때(주로 충전 중) 앱을 깨워 보냅니다. 앱 전환기에서 위로 쓸어 올려 강제 종료하면 다음에 열 때까지 멈춥니다.")
                }
            }
            .navigationTitle("myAgent 사진")
            .toolbar {
                Button { showSettings = true } label: { Image(systemName: "gearshape") }
            }
            .sheet(isPresented: $showSettings) {
                SettingsView()
            }
            .refreshable { await uploader.sync(reason: "당겨서 새로고침") }
        }
    }

    private var networkOK: Bool { network.allows(cellular: settings.allowCellular) }

    @ViewBuilder private var permissionRow: some View {
        if uploader.authorization == .notDetermined {
            Button("사진 접근 허용하기") { Task { await uploader.requestAccess() } }
        } else {
            VStack(alignment: .leading, spacing: 8) {
                Text("사진 접근이 거부되어 있습니다.")
                Button("설정 열기") {
                    if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
                }
            }
        }
    }
}
