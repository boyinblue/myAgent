import SwiftUI

/// 탭: 사진(아이폰) · 앨범(서버) · 녹음 · 정리. 전송 화면은 설정 안에 있습니다.
struct ContentView: View {
    private enum Tab: Hashable { case photos, albums, record, cleanup }

    @StateObject private var recorder = VoiceRecorder.shared
    @State private var selectedTab = Tab.photos

    var body: some View {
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
        .onOpenURL { url in handleDeepLink(url) }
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
