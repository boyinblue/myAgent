import Foundation
import AppIntents
import WidgetKit

/// 홈 화면 위젯 편집(길게 누르기 › 위젯 편집)에서 주소·토큰을 직접 넣는 위젯 설정.
/// App Group 이 없는 환경(Sideloadly + 무료 Apple ID 등)에서도 위젯이 스스로 서버를 읽을 수 있게 합니다.
/// 비워 둔 항목은 App Group 에 저장된 myAgent 앱 설정(config.json)에서 채웁니다.
struct MyAgentWidgetConfigIntent: WidgetConfigurationIntent {
    static var title: LocalizedStringResource = "myAgent 위젯 설정"
    static var description = IntentDescription("위젯이 myAgent 서버에서 직접 사무실 상태와 추천 사진을 읽을 때 쓰는 주소·토큰입니다. 비워 두면 myAgent 앱 설정을 씁니다.")

    @Parameter(title: "집 LAN 주소", default: "")
    var localURL: String

    @Parameter(title: "외부 주소", default: "")
    var externalURL: String

    @Parameter(title: "기기 토큰 (Bearer)", default: "")
    var token: String

    @Parameter(title: "대시보드 토큰 (선택)", default: "")
    var dashboardToken: String

    @Parameter(title: "셀룰러 허용", default: false)
    var allowCellular: Bool
}

/// 위젯 편집 값(AppIntent)과 App Group 설정을 합쳐 실제 갱신에 쓸 설정을 만듭니다.
/// 우선순위: 위젯 편집에서 비어 있지 않은 값 → App Group 에 저장된 앱 설정 → 빈 기본값.
/// (위젯 편집에 아무것도 넣지 않았으면 App Group 설정을 그대로 쓰고, 그것도 없으면 nil)
enum WidgetConfigResolver {
    static func resolve(_ intent: MyAgentWidgetConfigIntent?) -> SharedWidgetConfig? {
        let stored = WidgetDataStore.loadConfig()
        guard let intent else { return stored }

        let local = trimmed(intent.localURL)
        let external = trimmed(intent.externalURL)
        let token = trimmed(intent.token)
        let dashboard = trimmed(intent.dashboardToken)
        let anyIntentValue = !local.isEmpty || !external.isEmpty || !token.isEmpty || !dashboard.isEmpty

        // 위젯 편집에 아무것도 넣지 않았으면 App Group 설정을 그대로 씁니다 (없으면 nil).
        guard anyIntentValue else { return stored }

        var config = stored ?? SharedWidgetConfig.empty
        if !local.isEmpty { config.localURL = local }
        if !external.isEmpty { config.externalURL = external }
        if !token.isEmpty { config.token = token }
        if !dashboard.isEmpty { config.dashboardToken = dashboard }
        if intent.allowCellular { config.allowCellular = true }
        config.updatedAt = Date()
        return config
    }

    private static func trimmed(_ value: String) -> String {
        value.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}
