import SwiftUI
import WidgetKit

/// 홈 화면 `🎙 빠른 녹음` 위젯.
/// App Group 없이도 100% 동작하도록, 탭하면 딥링크(`myagentphotos://record`)로 메인 앱을 열어
/// 곧바로 녹음을 시작합니다. (네트워크·설정 없이 항상 쓸 수 있는 원탭 녹음 버튼)
struct RecordEntry: TimelineEntry {
    let date: Date
}

struct RecordProvider: TimelineProvider {
    func placeholder(in context: Context) -> RecordEntry {
        RecordEntry(date: Date())
    }

    func getSnapshot(in context: Context, completion: @escaping (RecordEntry) -> Void) {
        completion(RecordEntry(date: Date()))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<RecordEntry>) -> Void) {
        completion(Timeline(entries: [RecordEntry(date: Date())], policy: .never))
    }
}

struct RecordWidgetView: View {
    var body: some View {
        ZStack {
            LinearGradient(colors: [Color(red: 0.78, green: 0.10, blue: 0.14),
                                    Color(red: 0.48, green: 0.04, blue: 0.10)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
            VStack(spacing: 6) {
                HStack(spacing: 4) {
                    Text("🎙").font(.system(size: 13))
                    Text("빠른 녹음")
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(Color.white.opacity(0.95))
                    Spacer(minLength: 0)
                }
                Spacer(minLength: 0)
                ZStack {
                    Circle()
                        .fill(Color.white.opacity(0.16))
                        .frame(width: 62, height: 62)
                    Circle()
                        .strokeBorder(Color.white.opacity(0.55), lineWidth: 2)
                        .frame(width: 62, height: 62)
                    Image(systemName: "mic.fill")
                        .font(.system(size: 26, weight: .bold))
                        .foregroundStyle(Color.white)
                }
                Spacer(minLength: 0)
                Text("탭하면 바로 녹음 시작")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(Color.white.opacity(0.92))
                    .lineLimit(1)
                Text("myAgent")
                    .font(.system(size: 8.5))
                    .foregroundStyle(Color.white.opacity(0.6))
            }
            .padding(12)
        }
        .containerBackground(for: .widget) {
            LinearGradient(colors: [Color(red: 0.78, green: 0.10, blue: 0.14),
                                    Color(red: 0.48, green: 0.04, blue: 0.10)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
        }
        .widgetURL(URL(string: WidgetShared.recordDeepLink))
    }
}

struct RecordWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: WidgetShared.recordWidgetKind, provider: RecordProvider()) { _ in
            RecordWidgetView()
        }
        .configurationDisplayName("🎙 빠른 녹음")
        .description("탭하면 myAgent 앱이 열리며 바로 녹음을 시작합니다.")
        .supportedFamilies([.systemSmall])
    }
}
