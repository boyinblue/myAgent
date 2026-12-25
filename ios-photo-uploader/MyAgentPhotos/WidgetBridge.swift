import Foundation
import WidgetKit

/// 메인 앱 → App Group 위젯 저장소로 설정을 넘기고, 가상 사무실·추천 사진 데이터를 갱신합니다.
/// 위젯 TimelineProvider 도 App Group 에 저장된 설정을 읽어 스스로 갱신하지만,
/// 앱이 열렸을 때·업로드가 끝났을 때·설정의 새로고침 버튼을 누를 때도 여기서 미리 받아 둡니다.
enum WidgetBridge {
    private static var lastRefresh: Date?

    /// AppSettings 의 서버 설정을 App Group(config.json)에 씁니다. (위젯 TimelineProvider 가 읽음)
    static func syncSettings() {
        WidgetDataStore.saveConfig(currentConfig())
    }

    /// 지금 설정을 위젯용 값으로 꺼냅니다. 메인 스레드에서 읽어 두고 파일 쓰기만 백그라운드로 보낼 때 씁니다.
    static func currentConfig() -> SharedWidgetConfig {
        let settings = AppSettings.shared
        return SharedWidgetConfig(
            localURL: settings.serverURL.trimmingCharacters(in: .whitespacesAndNewlines),
            externalURL: settings.externalURL.trimmingCharacters(in: .whitespacesAndNewlines),
            token: settings.token.trimmingCharacters(in: .whitespacesAndNewlines),
            dashboardToken: settings.dashboardToken.trimmingCharacters(in: .whitespacesAndNewlines),
            allowCellular: settings.allowCellular,
            updatedAt: Date()
        )
    }

    /// 사무실·추천 사진을 받아 App Group 에 저장하고 홈 화면 위젯을 다시 그립니다.
    /// 60초 안에 이미 갱신했으면 건너뜁니다(force: true 면 항상).
    @discardableResult
    static func refresh(force: Bool = false) async -> WidgetDataRefresher.Outcome {
        syncSettings()
        if !force, let last = lastRefresh, Date().timeIntervalSince(last) < 60 {
            let office = WidgetDataStore.loadOffice()
            let photos = WidgetDataStore.loadPhotos()
            return WidgetDataRefresher.Outcome(route: office?.route ?? photos?.route ?? "",
                                               officeFresh: false, photosFresh: false,
                                               office: office, photos: photos,
                                               message: "방금 갱신했습니다", error: nil)
        }
        let outcome = await WidgetDataRefresher.refresh()
        lastRefresh = Date()
        WidgetCenter.shared.reloadAllTimelines()
        return outcome
    }
}
