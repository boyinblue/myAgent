import Foundation
import SwiftUI
import UIKit
import AppIntents
import WidgetKit

// MARK: - 항목

struct PhotoEntry: TimelineEntry {
    let date: Date
    let snapshot: PhotoSnapshot?
    let error: String?
    /// App Group 없이(App Group == nil) 받아 온 썸네일을 위젯 메모리에서 바로 그리기 위한 이미지 데이터 (파일 이름 → JPEG)
    var images: [String: Data] = [:]

    /// 3시간 넘게 갱신하지 못했으면 "마지막 갱신" 으로 표시
    var isStale: Bool {
        guard let snapshot else { return true }
        return date.timeIntervalSince(snapshot.fetchedAt) > 3 * 60 * 60
    }
}

extension PhotoSnapshot {
    /// 위젯 갤러리 미리보기·자리 표시용 (이미지 파일 없이 그라데이션 자리 표시)
    static let placeholder = PhotoSnapshot(
        fetchedAt: Date(),
        photos: [
            RecommendedPhoto(id: 1, takenAt: nil, dateText: "2026.12.14", label: "가족 나들이",
                             labelKind: "tag", mediaType: "image", duration: nil, width: nil, height: nil, imageFile: nil),
            RecommendedPhoto(id: 2, takenAt: nil, dateText: "2026.12.10", label: "평촌 Central Park",
                             labelKind: "folder", mediaType: "image", duration: nil, width: nil, height: nil, imageFile: nil),
            RecommendedPhoto(id: 3, takenAt: nil, dateText: "2026.12.07", label: "가족 외식",
                             labelKind: "note", mediaType: "image", duration: nil, width: nil, height: nil, imageFile: nil),
        ],
        route: "집 Wi-Fi",
        note: nil
    )
}

private let photoClockFormatter: DateFormatter = {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "ko_KR")
    formatter.dateFormat = "HH:mm"
    return formatter
}()

// MARK: - 타임라인

/// 30분마다 스스로 GET /api/photos?sort=weight&per_page=12 를 읽어 선호도 추천 사진을 갱신합니다.
/// 위젯 편집(AppIntent)에 넣은 주소·토큰을 먼저 쓰고, 비어 있으면 App Group 의 앱 설정을 씁니다.
/// 상위 추천 풀 안에서 6시간마다 다른 조합을 보여 주고, 썸네일은 App Group 에 저장하는데
/// App Group 이 없으면(containerURL == nil) 받아 온 썸네일을 entry.images 로 함께 넘겨 그립니다. 민감 사진은 제외합니다.
struct PhotoProvider: AppIntentTimelineProvider {
    func placeholder(in context: Context) -> PhotoEntry {
        PhotoEntry(date: Date(), snapshot: PhotoSnapshot.placeholder, error: nil)
    }

    func snapshot(for configuration: MyAgentWidgetConfigIntent, in context: Context) async -> PhotoEntry {
        if context.isPreview {
            return PhotoEntry(date: Date(), snapshot: PhotoSnapshot.placeholder, error: nil)
        }
        return PhotoEntry(date: Date(), snapshot: WidgetDataStore.loadPhotos(), error: nil)
    }

    func timeline(for configuration: MyAgentWidgetConfigIntent, in context: Context) async -> Timeline<PhotoEntry> {
        let outcome: WidgetDataRefresher.Outcome
        if let config = WidgetConfigResolver.resolve(configuration) {
            outcome = await WidgetDataRefresher.refresh(config: config)
        } else {
            outcome = WidgetDataRefresher.missingConfigOutcome()
        }
        let snapshot = outcome.photos ?? WidgetDataStore.loadPhotos()
        let entry = PhotoEntry(date: Date(), snapshot: snapshot, error: outcome.error, images: outcome.photoImages)
        let next = Date().addingTimeInterval(30 * 60)
        return Timeline(entries: [entry], policy: .after(next))
    }
}

// MARK: - 화면

struct PhotoWidgetView: View {
    @Environment(\.widgetFamily) private var family
    let entry: PhotoEntry

    var body: some View {
        Group {
            if let snapshot = entry.snapshot, let first = snapshot.photos.first {
                if family == .systemSmall {
                    smallView(first, snapshot: snapshot)
                } else {
                    mediumView(snapshot, first: first)
                }
            } else {
                emptyView
            }
        }
        .containerBackground(for: .widget) {
            Color(uiColor: .systemBackground)
        }
    }

    // MARK: Small

    private func smallView(_ photo: RecommendedPhoto, snapshot: PhotoSnapshot) -> some View {
        ZStack(alignment: .bottomLeading) {
            photoImage(photo)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .clipped()
            LinearGradient(colors: [Color.black.opacity(0.0), Color.black.opacity(0.78)],
                           startPoint: .center, endPoint: .bottom)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 3) {
                    Image(systemName: "sparkles").font(.system(size: 9, weight: .bold))
                    Text("추천 사진").font(.system(size: 10, weight: .semibold))
                    Spacer(minLength: 0)
                    Text(photoClockFormatter.string(from: snapshot.fetchedAt))
                        .font(.system(size: 8.5))
                        .opacity(0.8)
                }
                Spacer(minLength: 0)
                Text(dateText(photo)).font(.system(size: 11, weight: .semibold))
                Text(caption(photo)).font(.system(size: 11)).lineLimit(1)
            }
            .foregroundStyle(Color.white)
            .padding(8)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .clipShape(RoundedRectangle(cornerRadius: 14))
    }

    // MARK: Medium

    private func mediumView(_ snapshot: PhotoSnapshot, first: RecommendedPhoto) -> some View {
        HStack(alignment: .top, spacing: 8) {
            ZStack(alignment: .bottomLeading) {
                photoImage(first)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .clipped()
                LinearGradient(colors: [Color.black.opacity(0.0), Color.black.opacity(0.78)],
                               startPoint: .center, endPoint: .bottom)
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 3) {
                        Image(systemName: "sparkles").font(.system(size: 9, weight: .bold))
                        Text("추천 사진").font(.system(size: 10, weight: .semibold))
                    }
                    Spacer(minLength: 0)
                    Text(dateText(first)).font(.system(size: 11, weight: .semibold))
                    Text(caption(first)).font(.system(size: 11)).lineLimit(1)
                }
                .foregroundStyle(Color.white)
                .padding(8)
            }
            .frame(width: 150)
            .clipShape(RoundedRectangle(cornerRadius: 14))

            VStack(alignment: .leading, spacing: 5) {
                ForEach(Array(snapshot.photos.dropFirst().prefix(2))) { photo in
                    HStack(spacing: 6) {
                        photoImage(photo)
                            .frame(width: 40, height: 40)
                            .clipShape(RoundedRectangle(cornerRadius: 8))
                        VStack(alignment: .leading, spacing: 1) {
                            Text(dateText(photo)).font(.system(size: 10, weight: .semibold))
                            Text(caption(photo))
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                        Spacer(minLength: 0)
                    }
                }
                Spacer(minLength: 0)
                Text("\(photoClockFormatter.string(from: snapshot.fetchedAt)) \(entry.isStale ? "마지막 갱신" : "갱신") · \(snapshot.route)")
                    .font(.system(size: 8.5))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // MARK: 사진

    @ViewBuilder
    private func photoImage(_ photo: RecommendedPhoto) -> some View {
        if let name = photo.imageFile,
           let data = entry.images[name] ?? WidgetDataStore.loadImage(named: name),
           let image = UIImage(data: data) {
            Image(uiImage: image)
                .resizable()
                .scaledToFill()
        } else {
            LinearGradient(colors: [Color.accentColor.opacity(0.6), Color.purple.opacity(0.45)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
                .overlay {
                    Image(systemName: "photo")
                        .font(.system(size: 20, weight: .semibold))
                        .foregroundStyle(Color.white.opacity(0.85))
                }
        }
    }

    private func dateText(_ photo: RecommendedPhoto) -> String {
        if let text = photo.dateText, !text.isEmpty { return text }
        return "촬영일 없음"
    }

    private func caption(_ photo: RecommendedPhoto) -> String {
        if let label = photo.label, !label.isEmpty { return label }
        return "추천 사진"
    }

    // MARK: 빈 화면

    private var emptyView: some View {
        VStack(spacing: 6) {
            Image(systemName: "photo.on.rectangle.angled")
                .font(.system(size: 26, weight: .semibold))
                .foregroundStyle(.secondary)
            Text("추천 사진").font(.system(size: 13, weight: .semibold))
            Text(entry.error ?? "위젯 편집에서 주소·토큰을 입력하거나 myAgent 앱에서 ‘위젯 데이터 새로고침’을 눌러 주세요")
                .font(.system(size: 9.5))
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .lineLimit(4)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct PhotoWidget: Widget {
    var body: some WidgetConfiguration {
        AppIntentConfiguration(kind: WidgetShared.photoWidgetKind,
                               intent: MyAgentWidgetConfigIntent.self,
                               provider: PhotoProvider()) { entry in
            PhotoWidgetView(entry: entry)
        }
        .configurationDisplayName("추천 사진")
        .description("선호도가 높은 추천 사진을 보여 줍니다. 민감 사진은 제외합니다.")
        .supportedFamilies([.systemSmall, .systemMedium])
    }
}
