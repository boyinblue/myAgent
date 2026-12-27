import CoreLocation
import Photos
import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// 서버 사진을 아이폰 사진 보관함에 원본 그대로 저장합니다 (GIF 는 움직이는 원본 · 동영상은 원본).
/// 촬영일·위치가 있으면 함께 넣어 보관함에서 원래 날짜 옆에 보이게 합니다.
@MainActor
enum ServerPhotoSaver {
    static func save(photoId: Int, detail: ServerPhotoDetail?, kind: String) async throws {
        let ext = ((detail?.filename ?? "") as NSString).pathExtension.lowercased()
        let isVideo = kind == "video" || detail?.mediaType == "video"
        let isGIF = kind == "gif" || detail?.isGif == true
        let options = PHAssetResourceCreationOptions()
        let type = UTType(filenameExtension: ext)
            ?? (isGIF ? UTType.gif : (isVideo ? UTType.mpeg4Movie : UTType.jpeg))
        options.uniformTypeIdentifier = type.identifier
        let created = parseDate(detail?.takenAt)
        let location = parseLocation(detail)
        if isVideo {
            // 큰 동영상은 파일로 내려받아 넘깁니다 (메모리에 통째로 올리지 않음)
            let url = try await ServerPhotos.rawFile(photoId, fileExtension: ext.isEmpty ? "mov" : ext)
            defer { try? FileManager.default.removeItem(at: url) }
            try await PHPhotoLibrary.shared().performChanges {
                let request = PHAssetCreationRequest.forAsset()
                request.addResource(with: .video, fileURL: url, options: options)
                if let created { request.creationDate = created }
                if let location { request.location = location }
            }
        } else {
            let data = try await ServerPhotos.raw(photoId)
            try await PHPhotoLibrary.shared().performChanges {
                let request = PHAssetCreationRequest.forAsset()
                request.addResource(with: .photo, data: data, options: options)
                if let created { request.creationDate = created }
                if let location { request.location = location }
            }
        }
    }

    /// 서버의 촬영일시 문자열 ("2026-12-19T10:00:00" · "...+09:00" · "...Z") → Date
    nonisolated static func parseDate(_ text: String?) -> Date? {
        guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = iso.date(from: text) { return date }
        iso.formatOptions = [.withInternetDateTime]
        if let date = iso.date(from: text) { return date }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = .current
        for format in ["yyyy-MM-dd'T'HH:mm:ss", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd'T'HH:mm", "yyyy-MM-dd"] {
            formatter.dateFormat = format
            if let date = formatter.date(from: text) { return date }
        }
        return nil
    }

    private static func parseLocation(_ detail: ServerPhotoDetail?) -> CLLocation? {
        guard let lat = detail?.gpsLatitude, let lng = detail?.gpsLongitude else { return nil }
        guard (-90...90).contains(lat), (-180...180).contains(lng), !(lat == 0 && lng == 0) else { return nil }
        return CLLocation(latitude: lat, longitude: lng)
    }
}

extension ServerPhotoDetail {
    var kindKey: String {
        if let kind, !kind.isEmpty { return kind }
        if mediaType == "video" { return "video" }
        return isGif == true ? "gif" : "image"
    }

    var takenText: String {
        guard let raw = takenAt?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else { return "—" }
        guard let date = ServerPhotoSaver.parseDate(raw) else { return raw }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "yyyy년 M월 d일 E a h:mm"
        return formatter.string(from: date)
    }

    var resolutionText: String {
        guard let w = width, let h = height, w > 0, h > 0 else { return "—" }
        return "\(w) × \(h)"
    }

    var sizeText: String {
        guard let bytes = sizeBytes, bytes > 0 else { return "—" }
        return ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file)
    }

    var durationText: String {
        guard let seconds = duration, seconds > 0 else { return "—" }
        let total = Int(seconds.rounded())
        return String(format: "%d:%02d", total / 60, total % 60)
    }

    var formatText: String {
        let fmt = (format ?? "").trimmingCharacters(in: .whitespaces).uppercased()
        let kindWord: String
        switch kindKey {
        case "gif": kindWord = "GIF · 움직이는 그림"
        case "video": kindWord = "동영상"
        default: kindWord = "사진"
        }
        if fmt.isEmpty || (kindKey == "gif" && fmt == "GIF") { return kindWord }
        return "\(fmt) · \(kindWord)"
    }

    var pathText: String {
        var parts: [String] = []
        if let media, !media.isEmpty { parts.append("[\(media)]") }
        if let relPath, !relPath.isEmpty { parts.append(relPath) }
        if parts.isEmpty { return "—" }
        if let fileCount, fileCount > 1 { parts.append("(사본 \(fileCount)개)") }
        return parts.joined(separator: " ")
    }

    var tagsText: String {
        let list = (tags ?? []).filter { !$0.isEmpty }
        return list.isEmpty ? "—" : list.map { "#\($0)" }.joined(separator: " ")
    }

    var noteText: String {
        let text = (note ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return text.isEmpty ? "—" : text
    }
}

/// 사진 속성 시트 — 파일명 · 촬영일시 · 해상도 · 용량 · 파일 경로 · 형식/GIF 여부 · 태그 · 메모 · 좋아요
struct ServerPhotoPropertiesSheet: View {
    let photo: ServerPhoto
    @Environment(\.dismiss) private var dismiss
    @State private var detail: ServerPhotoDetail?
    @State private var failed = false

    var body: some View {
        NavigationStack {
            Group {
                if let detail {
                    Form {
                        Section("파일") {
                            row("파일명", detail.filename)
                            row("촬영일시", detail.takenText)
                            row("해상도", detail.resolutionText)
                            row("용량", detail.sizeText)
                            row("형식", detail.formatText)
                            if detail.kindKey == "video" { row("길이", detail.durationText) }
                            row("파일 경로", detail.pathText)
                        }
                        Section("기록") {
                            row("태그", detail.tagsText)
                            row("메모", detail.noteText)
                            row("좋아요", detail.liked == true ? "좋아요" : "아니요")
                        }
                        if let camera = detail.cameraModel, !camera.isEmpty {
                            Section("카메라") {
                                row("기기", camera)
                            }
                        }
                    }
                } else if failed {
                    VStack(spacing: 10) {
                        Image(systemName: "exclamationmark.triangle").font(.largeTitle).foregroundStyle(.secondary)
                        Text("속성을 불러오지 못했습니다").font(.subheadline).foregroundStyle(.secondary)
                        Button("다시 시도") { Task { await load() } }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ProgressView("속성 불러오는 중…")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
            .navigationTitle("사진 속성")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("완료") { dismiss() }
                }
            }
        }
        .task { if detail == nil { await load() } }
    }

    private func row(_ title: String, _ value: String?) -> some View {
        LabeledContent {
            Text(value?.isEmpty == false ? value! : "—")
                .multilineTextAlignment(.trailing)
                .textSelection(.enabled)
        } label: {
            Text(title)
        }
    }

    private func load() async {
        failed = false
        do {
            detail = try await ServerPhotos.detail(photo.id)
        } catch {
            failed = true
        }
    }
}
