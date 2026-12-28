import BackgroundTasks
import SwiftUI
import UIKit

@main
struct MyAgentPhotosApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(Uploader.shared)
                .environmentObject(AppSettings.shared)
                .environmentObject(NetworkMonitor.shared)
        }
        .onChange(of: phase) { newPhase in
            // 전송 중 화면 자동 잠금 방지(isIdleTimerDisabled)는 앱이 활성일 때만 켜고, 비활성·백그라운드가 되면 바로 풉니다
            Uploader.shared.setAppForeground(newPhase == .active)
            switch newPhase {
            case .active:
                Task { await AppSession.shared.verify() }
                Task { await Uploader.shared.sync(reason: "앱 열림") }
                Task { await DeletionSync.shared.syncOnOpen() }   // 서버에서 정리한 사진 목록만 받아 🗑 배지 갱신 (자동으로 지우지 않음)
                Task { _ = await WidgetBridge.refresh() }   // 홈 화면 위젯(가상 사무실·추천 사진)도 새로 받아 둡니다
            case .background: BackgroundScheduler.schedule()
            default: break
            }
        }
    }
}

@MainActor
final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        // 위젯이 읽을 서버 설정을 App Group 에 넘겨 둡니다 — 설정 읽기는 메인에서, 파일 쓰기는 백그라운드에서
        let widgetConfig = WidgetBridge.currentConfig()
        DispatchQueue.global(qos: .utility).async { WidgetDataStore.saveConfig(widgetConfig) }
        DispatchQueue.global(qos: .utility).async { ServerPhotos.clearVideos() }
        BackgroundScheduler.register()
        Uploader.shared.start()
        return true
    }

    /// 앱이 꺼져 있는 동안 백그라운드 전송이 끝나면 iOS가 앱을 잠깐 깨워 여기로 옵니다.
    func application(_ application: UIApplication, handleEventsForBackgroundURLSession identifier: String,
                     completionHandler: @escaping () -> Void) {
        guard identifier == Uploader.sessionId else { return completionHandler() }
        Uploader.shared.start()
        Uploader.shared.attachBackgroundCompletion(completionHandler)
    }

    /// 앱이 비활성되는 순간(앱 전환·잠금 등) 화면 자동 잠금 방지를 바로 풉니다.
    func applicationWillResignActive(_ application: UIApplication) {
        Uploader.shared.setAppForeground(false)
    }

    func applicationDidBecomeActive(_ application: UIApplication) {
        Uploader.shared.setAppForeground(true)
    }
}

/// iOS가 적당한 때(충전 중·와이파이 등) 앱을 깨워 새 사진을 보내게 합니다.
/// 정확한 시각은 iOS가 정하며, 앱을 강제 종료(위로 쓸어 올림)하면 다음에 열 때까지 깨우지 않습니다.
enum BackgroundScheduler {
    static let processingId = "com.myagent.photos.sync"     // 길게 (주로 밤에 충전 중)
    static let refreshId = "com.myagent.photos.refresh"     // 짧게 (30초 안팎)

    static func register() {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: processingId, using: nil) { task in
            handle(task, timeout: nil)
        }
        BGTaskScheduler.shared.register(forTaskWithIdentifier: refreshId, using: nil) { task in
            handle(task, timeout: 25)
        }
    }

    static func schedule() {
        let processing = BGProcessingTaskRequest(identifier: processingId)
        processing.requiresNetworkConnectivity = true
        processing.requiresExternalPower = false
        processing.earliestBeginDate = Date(timeIntervalSinceNow: 15 * 60)
        try? BGTaskScheduler.shared.submit(processing)

        let refresh = BGAppRefreshTaskRequest(identifier: refreshId)
        refresh.earliestBeginDate = Date(timeIntervalSinceNow: 30 * 60)
        try? BGTaskScheduler.shared.submit(refresh)
    }

    private static func handle(_ task: BGTask, timeout: TimeInterval?) {
        schedule()   // 다음 차례 예약
        task.expirationHandler = {
            Task { @MainActor in Uploader.shared.expire() }   // runInBackground 가 돌아오며 완료 처리
        }
        Task { @MainActor in
            Uploader.shared.start()
            await Uploader.shared.runInBackground(timeout: timeout)
            task.setTaskCompleted(success: true)
        }
    }
}
