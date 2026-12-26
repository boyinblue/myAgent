import Photos
import SwiftUI

struct ContentView: View {
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @EnvironmentObject var network: NetworkMonitor
    @StateObject private var recorder = VoiceRecorder.shared
    @State private var showSettings = false
    @State private var selectedTab = 0

    var body: some View {
        TabView(selection: $selectedTab) {
            transferTab
                .tabItem { Label("전송", systemImage: "photo.on.rectangle.angled") }
                .tag(0)
            VoiceRecordView(recorder: recorder)
                .tabItem { Label("녹음", systemImage: "mic.fill") }
                .tag(1)
            CleanupView()
                .tabItem { Label("정리", systemImage: "wand.and.stars") }
                .tag(2)
        }
        .onOpenURL { url in handleDeepLink(url) }
    }

    /// 홈 화면 `🎙 빠른 녹음` 위젯(`myagentphotos://record`) → 녹음 탭으로 전환하고 즉시 녹음 시작.
    /// 이미 녹음 중이면 VoiceRecorder.startRecording() 이 중복 시작을 무시합니다.
    private func handleDeepLink(_ url: URL) {
        guard url.scheme?.lowercased() == "myagentphotos" else { return }
        let target = (url.host ?? "") + url.path
        guard target.lowercased().contains("record") else { return }
        selectedTab = 1
        recorder.startRecording()
    }

    private var transferTab: some View {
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
                    if settings.transport == .api {
                        LabeledContent("연결 경로") {
                            Text(uploader.routeLabel)
                                .foregroundStyle(uploader.routeLabel.hasPrefix("외부") ? Color.blue : Color.primary)
                        }
                    }
                    LabeledContent("전송 방식", value: "\(settings.transport.label) · " + (settings.allowCellular ? "와이파이 + 데이터" : "와이파이에서만"))
                    LabeledContent("보관함", value: "\(uploader.totalAssets)개")
                    NavigationLink {
                        LibraryView()
                    } label: {
                        LabeledContent("전송 완료", value: "\(uploader.uploadedCount)개")
                    }
                    .disabled(!uploader.isAuthorized)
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
                        ForEach(sendingIds, id: \.self) { assetId in
                            UploadingRow(assetId: assetId, fileName: uploader.inFlightNames[assetId] ?? "",
                                         progress: uploader.progress[assetId])
                        }
                        if uploader.inFlightNames.count > sendingIds.count {
                            Text("그 밖에 \(uploader.inFlightNames.count - sendingIds.count)개를 iOS에 맡겨 두었습니다 (앱을 닫아도 이어서 보냄)")
                                .font(.footnote).foregroundStyle(.secondary)
                        }
                    }
                }

                Section {
                    Button {
                        Task { await uploader.toggle() }
                    } label: {
                        uploader.isRunning
                            ? Label("일시 정지", systemImage: "pause.circle")
                            : Label("전송 시작", systemImage: "play.circle")
                    }
                    .disabled(!uploader.isAuthorized || settings.config == nil)
                } footer: {
                    Text("보관함 사진은 최신 촬영일 순으로 보냅니다. 앱을 닫아도 맡긴 사진은 iOS가 이어서 보내고, 새 사진은 iOS가 틈날 때(주로 충전 중) 앱을 깨워 보냅니다. 앱 전환기에서 위로 쓸어 올려 강제 종료하면 다음에 열 때까지 멈춥니다. 집 LAN에 닿지 않으면 외부(ngrok) 주소로 자동 전환합니다.")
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
