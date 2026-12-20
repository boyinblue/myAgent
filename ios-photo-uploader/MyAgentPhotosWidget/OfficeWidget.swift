import SwiftUI
import AppIntents
import WidgetKit

// MARK: - 항목

struct OfficeEntry: TimelineEntry {
    let date: Date
    let snapshot: OfficeSnapshot?
    let error: String?

    /// 90분 넘게 갱신하지 못했으면 "마지막 갱신" 으로 표시
    var isStale: Bool {
        guard let snapshot else { return true }
        return date.timeIntervalSince(snapshot.fetchedAt) > 90 * 60
    }
}

extension OfficeSnapshot {
    /// 위젯 갤러리 미리보기·자리 표시용
    static let placeholder = OfficeSnapshot(
        fetchedAt: Date(),
        staff: [
            OfficeStaff(key: "crawler", name: "Crawler", role: "콘텐츠 수집", state: "off", detail: ""),
            OfficeStaff(key: "pixel", name: "Pixel", role: "이미지 분석", state: "working", detail: "40/275 (15%)"),
            OfficeStaff(key: "porter", name: "Porter", role: "아이폰 사진 접수", state: "working", detail: "오늘 12개 받음"),
            OfficeStaff(key: "scribe", name: "Scribe", role: "음성 자막", state: "sleeping", detail: ""),
            OfficeStaff(key: "scout", name: "Scout", role: "사진 스캔", state: "off", detail: ""),
            OfficeStaff(key: "reel", name: "Reel", role: "동영상 변환", state: "off", detail: ""),
            OfficeStaff(key: "cloud", name: "Cloud", role: "Drive 백업", state: "off", detail: ""),
            OfficeStaff(key: "echo", name: "Echo", role: "텔레그램 응대", state: "off", detail: ""),
        ],
        route: "집 Wi-Fi",
        note: nil
    )
}

private let officeClockFormatter: DateFormatter = {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "ko_KR")
    formatter.dateFormat = "HH:mm"
    return formatter
}()

// MARK: - 타임라인

/// 15분마다 스스로 GET /api/office 를 갱신합니다. (집 LAN → 응답 없으면 외부 ngrok)
/// 위젯 편집(AppIntent)에 넣은 주소·토큰을 먼저 쓰고, 비어 있으면 App Group 의 앱 설정을 씁니다.
/// App Group 이 없어도 메모리로 받아 온 스냅샷을 그대로 보여 줍니다.
/// 실패하면 App Group 에 마지막으로 저장된 스냅샷을 그대로 보여 줍니다.
struct OfficeProvider: AppIntentTimelineProvider {
    func placeholder(in context: Context) -> OfficeEntry {
        OfficeEntry(date: Date(), snapshot: OfficeSnapshot.placeholder, error: nil)
    }

    func snapshot(for configuration: MyAgentWidgetConfigIntent, in context: Context) async -> OfficeEntry {
        if context.isPreview {
            return OfficeEntry(date: Date(), snapshot: OfficeSnapshot.placeholder, error: nil)
        }
        return OfficeEntry(date: Date(), snapshot: WidgetDataStore.loadOffice(), error: nil)
    }

    func timeline(for configuration: MyAgentWidgetConfigIntent, in context: Context) async -> Timeline<OfficeEntry> {
        let outcome: WidgetDataRefresher.Outcome
        if let config = WidgetConfigResolver.resolve(configuration) {
            outcome = await WidgetDataRefresher.refresh(config: config)
        } else {
            outcome = WidgetDataRefresher.missingConfigOutcome()
        }
        let snapshot = outcome.office ?? WidgetDataStore.loadOffice()
        let entry = OfficeEntry(date: Date(), snapshot: snapshot, error: outcome.error)
        let next = Date().addingTimeInterval(15 * 60)
        return Timeline(entries: [entry], policy: .after(next))
    }
}

// MARK: - 화면

struct OfficeWidgetView: View {
    @Environment(\.widgetFamily) private var family
    let entry: OfficeEntry

    var body: some View {
        Group {
            if let snapshot = entry.snapshot {
                if family == .systemSmall {
                    smallView(snapshot)
                } else {
                    mediumView(snapshot)
                }
            } else {
                emptyView
            }
        }
        .containerBackground(for: .widget) {
            LinearGradient(colors: [Color(red: 0.08, green: 0.11, blue: 0.20),
                                    Color(red: 0.12, green: 0.17, blue: 0.30)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
        }
    }

    // MARK: Small

    private func smallView(_ snapshot: OfficeSnapshot) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 4) {
                Text("🏢").font(.system(size: 11))
                Text("가상 사무실").font(.system(size: 11, weight: .semibold)).foregroundStyle(Color.white.opacity(0.92))
                Spacer(minLength: 0)
                Text(entry.isStale ? "마지막 갱신 \(officeClockFormatter.string(from: snapshot.fetchedAt))"
                                   : officeClockFormatter.string(from: snapshot.fetchedAt))
                    .font(.system(size: 8.5))
                    .foregroundStyle(entry.isStale ? Color.orange.opacity(0.9) : Color.white.opacity(0.55))
            }
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Text("\(snapshot.workingCount)")
                    .font(.system(size: 24, weight: .bold, design: .rounded))
                    .foregroundStyle(Color.green)
                Text("명 일하는 중")
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundStyle(Color.white.opacity(0.85))
                Spacer(minLength: 0)
            }
            Text("취침 \(snapshot.sleepingCount) · 퇴근 \(snapshot.offCount)")
                .font(.system(size: 9.5))
                .foregroundStyle(Color.white.opacity(0.6))
            Divider().overlay(Color.white.opacity(0.18))
            VStack(alignment: .leading, spacing: 2) {
                ForEach(Array(snapshot.keyStaff.prefix(3))) { staff in
                    staffRow(staff, showRole: false)
                }
            }
            Spacer(minLength: 0)
        }
    }

    // MARK: Medium

    private func mediumView(_ snapshot: OfficeSnapshot) -> some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 4) {
                    Text("🏢").font(.system(size: 12))
                    Text("가상 사무실").font(.system(size: 12, weight: .semibold)).foregroundStyle(Color.white.opacity(0.92))
                }
                HStack(alignment: .firstTextBaseline, spacing: 3) {
                    Text("\(snapshot.workingCount)")
                        .font(.system(size: 28, weight: .bold, design: .rounded))
                        .foregroundStyle(Color.green)
                    Text("명 일하는 중")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(Color.white.opacity(0.85))
                }
                Text("취침 \(snapshot.sleepingCount) · 퇴근 \(snapshot.offCount)")
                    .font(.system(size: 10))
                    .foregroundStyle(Color.white.opacity(0.6))
                Spacer(minLength: 0)
                Text("\(officeClockFormatter.string(from: snapshot.fetchedAt)) \(entry.isStale ? "마지막 갱신" : "갱신") · \(snapshot.route)")
                    .font(.system(size: 8.5))
                    .foregroundStyle(entry.isStale ? Color.orange.opacity(0.9) : Color.white.opacity(0.55))
                    .lineLimit(1)
            }
            .frame(width: 96, alignment: .leading)

            VStack(alignment: .leading, spacing: 5) {
                ForEach(Array(snapshot.keyStaff.prefix(6))) { staff in
                    staffRow(staff, showRole: true)
                }
                Spacer(minLength: 0)
            }
        }
    }

    // MARK: 직원 한 줄

    private func staffRow(_ staff: OfficeStaff, showRole: Bool) -> some View {
        HStack(spacing: 5) {
            Circle()
                .fill(stateColor(staff.state))
                .frame(width: 7, height: 7)
            Text(staff.name)
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(Color.white)
                .frame(width: showRole ? 44 : nil, alignment: .leading)
            if showRole {
                Text(staff.role)
                    .font(.system(size: 9.5))
                    .foregroundStyle(Color.white.opacity(0.55))
                    .lineLimit(1)
                if !staff.detail.isEmpty {
                    Text("· \(staff.detail)")
                        .font(.system(size: 9.5, weight: staff.state == "working" ? .medium : .regular))
                        .foregroundStyle(detailColor(staff.state))
                        .lineLimit(1)
                }
            } else {
                Text(primaryLine(staff))
                    .font(.system(size: 9.5, weight: staff.state == "working" ? .medium : .regular))
                    .foregroundStyle(detailColor(staff.state))
                    .lineLimit(1)
            }
            Spacer(minLength: 0)
        }
    }

    private func primaryLine(_ staff: OfficeStaff) -> String {
        staff.detail.isEmpty ? staff.role : staff.detail
    }

    private func stateColor(_ state: String) -> Color {
        switch state {
        case "working": return Color.green
        case "sleeping": return Color.orange
        default: return Color.white.opacity(0.28)
        }
    }

    private func detailColor(_ state: String) -> Color {
        switch state {
        case "working": return Color.green.opacity(0.95)
        case "sleeping": return Color.orange.opacity(0.9)
        default: return Color.white.opacity(0.6)
        }
    }

    // MARK: 빈 화면

    private var emptyView: some View {
        VStack(spacing: 6) {
            Text("🏢").font(.system(size: 28))
            Text("가상 사무실").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.white)
            Text(entry.error ?? "위젯 편집에서 주소·토큰을 입력하거나 myAgent 앱에서 ‘위젯 데이터 새로고침’을 눌러 주세요")
                .font(.system(size: 9.5))
                .foregroundStyle(Color.white.opacity(0.65))
                .multilineTextAlignment(.center)
                .lineLimit(4)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct OfficeWidget: Widget {
    var body: some WidgetConfiguration {
        AppIntentConfiguration(kind: WidgetShared.officeWidgetKind,
                               intent: MyAgentWidgetConfigIntent.self,
                               provider: OfficeProvider()) { entry in
            OfficeWidgetView(entry: entry)
        }
        .configurationDisplayName("가상 사무실")
        .description("myAgent 직원들이 지금 작업 중인지, 취침·퇴근인지 한눈에 봅니다.")
        .supportedFamilies([.systemSmall, .systemMedium])
    }
}
