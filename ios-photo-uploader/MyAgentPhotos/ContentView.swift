import SwiftUI

/// 탭: 사진(아이폰) · 앨범(서버) · 녹음 · 정리. 전송 화면은 설정 안에 있습니다.
struct ContentView: View {
    private enum Tab: Hashable { case photos, albums, record, cleanup }

    @StateObject private var recorder = VoiceRecorder.shared
    @ObservedObject private var deletion = DeletionSync.shared
    @State private var selectedTab = Tab.photos

    var body: some View {
        VStack(spacing: 0) {
            if let count = deletion.deletedCount { deletedBanner(count) }
            tabs
        }
        .animation(.default, value: deletion.deletedCount)
        .onOpenURL { url in handleDeepLink(url) }
    }

    /// 서버에서 정리한 사진을 아이폰에서도 지운 결과 (✕ 를 누를 때까지 모든 탭 위에 보임)
    private func deletedBanner(_ count: Int) -> some View {
        HStack {
            Text("총 \(count)장의 사진을 삭제하였습니다.").font(.subheadline)
            Spacer()
            Button { deletion.deletedCount = nil } label: {
                Image(systemName: "xmark").frame(width: 44, height: 44).contentShape(Rectangle())
            }
            .accessibilityLabel("닫기")
        }
        .padding(.leading, 16)
        .background(.bar)
    }

    private var tabs: some View {
        TabView(selection: $selectedTab) {
            PhotosView()
                .tabItem { Image(systemName: "photo.on.rectangle").accessibilityLabel("사진") }
                .tag(Tab.photos)
            AlbumsView()
                .tabItem { Image(systemName: "rectangle.stack").accessibilityLabel("앨범") }
                .tag(Tab.albums)
            VoiceRecordView(recorder: recorder)
                .tabItem { Image(systemName: "mic").accessibilityLabel("녹음") }
                .tag(Tab.record)
            CleanupView()
                .tabItem { Image(systemName: "wand.and.stars").accessibilityLabel("정리") }
                .tag(Tab.cleanup)
        }
    }

    /// 홈 화면 `🎙 빠른 녹음` 위젯(`myagentphotos://record`) → 녹음 탭으로 전환하고 즉시 녹음 시작.
    /// 이미 녹음 중이면 VoiceRecorder.startRecording() 이 중복 시작을 무시합니다.
    private func handleDeepLink(_ url: URL) {
        guard url.scheme?.lowercased() == "myagentphotos" else { return }
        let target = (url.host ?? "") + url.path
        guard target.lowercased().contains("record") else { return }
        selectedTab = .record
        recorder.startRecording()
    }
}
