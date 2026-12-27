import Photos
import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// 서버에서 정리(삭제)한 사진을 아이폰에서도 정리합니다.
///
/// 앱을 열면 서버(GET /api/phone/deleted)가 알려 준 목록만 받아 🗑 배지 건수만 갱신합니다 — 자동으로 지우지 않습니다.
/// 사용자가 왼쪽 위 🗑 화면에서 어떤 사진인지 눈으로 확인하고 휴지통 버튼을 눌렀을 때만 iOS 확인 창을 띄워 지웁니다
/// ('최근 삭제된 항목'에서 30일 동안 복구할 수 있습니다).
/// 서버에 대신 남긴 대표 사진(kept)은 같은 🗑 화면에서 원본 그대로(또는 GIF 는 움직이는 원본으로) 아이폰 사진 보관함에 저장할 수 있습니다.
/// 아이폰에만 남은 사본과 사용자가 남기기로 고른 사진은 지우지 않습니다.
@MainActor
final class DeletionSync: ObservableObject {
    static let shared = DeletionSync()

    struct Item: Identifiable {
        let asset: PHAsset
        /// 서버에는 대신 남긴 사진이 있지만 아이폰에는 없음 → 지우면 아이폰에서 완전히 사라지므로 기본은 고르지 않음
        let onlyCopyOnPhone: Bool
        /// 서버에 살아 있는 대표(남긴) 사진 — 🗑 화면의 '대표 사진 받기'로 원본을 내려받습니다 (없으면 nil)
        let keptPhotoId: Int?
        /// "gif" · "video" · "image"
        let keptKind: String?
        let keptFilename: String?
        let keptSize: Int?
        var id: String { asset.localIdentifier }
        var isGIF: Bool { keptKind == "gif" }
        var canDownloadKept: Bool { keptPhotoId != nil }
    }

    private struct Response: Decodable {
        struct Entry: Decodable {
            let asset_id: String
            let kept: Bool
            let kept_asset_ids: [String]
            let kept_photo_id: Int?
            let kept_kind: String?
            let kept_filename: String?
            let kept_size: Int?
        }
        let items: [Entry]
    }

    private static let keepKey = "deletionKeepOnPhone"

    @Published private(set) var items: [Item] = []
    @Published private(set) var busy = false
    @Published private(set) var failed = false
    /// 아이폰에 남기기로 고른 사진 (다음에 열어도 유지)
    @Published private var keep = Set(UserDefaults.standard.stringArray(forKey: DeletionSync.keepKey) ?? [])
    /// 기본으로 고르지 않는 사진 중 직접 고른 것
    @Published private var chosen = Set<String>()

    /// 지운 사진 수 — 앱 상단 알림. ✕ 를 누르면 nil
    @Published var deletedCount: Int?
    /// 🗑 화면에서 직접 고르는 중이면 자동으로 지우지 않습니다
    var reviewing = false
    private var syncing = false
    /// 대표 사진을 서버에서 내려받아 저장하는 중인 항목 id
    @Published private(set) var saving = Set<String>()
    /// 모두 받기를 진행 중인지
    @Published private(set) var savingAll = false
    /// 이번에 사진 보관함에 저장한 항목 id (이미 받음 표시)
    @Published private(set) var saved = Set<String>()
    /// 저장 완료 안내 — 잠시 보여 주고 사라집니다
    @Published var savedNote: String?
    /// 마지막 저장이 실패했는지
    @Published var saveFailed = false

    private init() {}

    /// 앱이 열릴 때: 서버 목록만 받아와 🗑 배지 건수(items)만 갱신합니다.
    /// 예전처럼 바로 iOS 삭제 확인 창을 띄우지 않고, 절대 스스로 지우지 않습니다 — 삭제는 사용자가 🗑 화면에서 누를 때만.
    func syncOnOpen() async {
        guard !syncing, !busy, Uploader.shared.isAuthorized, AppSettings.shared.apiRoutes != nil else { return }
        syncing = true
        defer { syncing = false }
        guard let fresh = try? await load(), !busy else { return }
        items = fresh
    }

    private func delete(_ targets: [Item]) async throws {
        let assets = targets.map(\.asset)
        try await PHPhotoLibrary.shared().performChanges {
            PHAssetChangeRequest.deleteAssets(assets as NSArray)
        }
        let removed = Set(targets.map(\.id))
        items.removeAll { removed.contains($0.id) }
        chosen.subtract(removed)
        deletedCount = (deletedCount ?? 0) + removed.count
    }

    func isSelected(_ item: Item) -> Bool {
        item.onlyCopyOnPhone ? chosen.contains(item.id) : !keep.contains(item.id)
    }

    var selectedCount: Int { items.filter { isSelected($0) }.count }

    func toggle(_ item: Item) { setSelected([item], !isSelected(item)) }

    func setSelected(_ targets: [Item], _ on: Bool) {
        for item in targets {
            if item.onlyCopyOnPhone {
                if on { chosen.insert(item.id) } else { chosen.remove(item.id) }
            } else {
                if on { keep.remove(item.id) } else { keep.insert(item.id) }
            }
        }
        UserDefaults.standard.set(Array(keep), forKey: Self.keepKey)
    }

    func refresh() async {
        guard !busy, Uploader.shared.isAuthorized, AppSettings.shared.apiRoutes != nil else { return }
        if let fresh = try? await load(), !busy { items = fresh }
    }

    /// 고른 사진을 지웁니다. 그사이 서버에서 되돌린 사진을 지우지 않도록 목록을 다시 받아 확인하고, 못 받으면 지우지 않습니다.
    func deleteSelected() async {
        guard !busy else { return }
        busy = true
        failed = false
        defer { busy = false }
        let wanted = Set(items.filter { isSelected($0) }.map(\.id))
        do {
            items = try await load()
            let targets = items.filter { wanted.contains($0.id) && isSelected($0) }
            guard !targets.isEmpty else { return }
            try await delete(targets)
        } catch {
            failed = (error as? PHPhotosError)?.code != .userCancelled
        }
    }

    /// 서버에 남은 대표(kept) 사진의 원본을 받아 아이폰 사진 보관함에 저장합니다.
    /// GIF 는 움직이는 원본 그대로 저장합니다. 사용자가 🗑 화면에서 직접 눌렀을 때만 실행합니다.
    func saveKept(_ item: Item) async {
        guard let photoId = item.keptPhotoId, !saving.contains(item.id) else { return }
        saving.insert(item.id)
        saveFailed = false
        defer { saving.remove(item.id) }
        do {
            let data = try await ServerPhotos.raw(photoId)
            try await Self.addToLibrary(data: data, item: item)
            saved.insert(item.id)
            savedNote = item.isGIF ? "GIF를 사진 보관함에 저장했습니다"
                : (item.keptKind == "video" ? "동영상을 사진 보관함에 저장했습니다" : "대표 사진을 사진 보관함에 저장했습니다")
        } catch {
            saveFailed = true
        }
    }

    /// 아직 받지 않은 대표 사진·GIF 를 모두 받아 저장합니다 (🗑 화면 위쪽 '대표·GIF 모두 받기').
    func saveAllKept() async {
        guard !savingAll else { return }
        savingAll = true
        defer { savingAll = false }
        for item in items where item.canDownloadKept && !saved.contains(item.id) {
            await saveKept(item)
            if saveFailed { break }
        }
    }

    /// 내려받은 원본 데이터를 사진 보관함에 추가합니다 (GIF 는 애니메이션이 살아 있게 형식을 그대로 지정).
    private static func addToLibrary(data: Data, item: Item) async throws {
        let ext = ((item.keptFilename ?? "") as NSString).pathExtension.lowercased()
        let type = UTType(filenameExtension: ext)
            ?? (item.isGIF ? UTType.gif : (item.keptKind == "video" ? UTType.mpeg4Movie : UTType.jpeg))
        let options = PHAssetResourceCreationOptions()
        options.uniformTypeIdentifier = type.identifier
        let resource: PHAssetResourceType = item.keptKind == "video" ? .video : .photo
        try await PHPhotoLibrary.shared().performChanges {
            let request = PHAssetCreationRequest.forAsset()
            request.addResource(with: resource, data: data, options: options)
            // 지우는 사진의 촬영일·위치를 그대로 물려받아 보관함에서 같은 날짜 옆에 보이게 합니다
            if let created = item.asset.creationDate { request.creationDate = created }
            if let location = item.asset.location { request.location = location }
        }
    }

    private func load() async throws -> [Item] {
        let response = try await ServerPhotos.json(Response.self, "api/phone/deleted",
                                                   ["device_id": AppSettings.shared.deviceId])
        let entries = response.items
        guard !entries.isEmpty else { return [] }
        return await Task.detached(priority: .userInitiated) { () -> [Item] in
            let ids = Set(entries.flatMap { [$0.asset_id] + $0.kept_asset_ids })
            var found: [String: PHAsset] = [:]
            PHAsset.fetchAssets(withLocalIdentifiers: Array(ids), options: nil).enumerateObjects { asset, _, _ in
                found[asset.localIdentifier] = asset
            }
            return entries.compactMap { entry -> Item? in
                guard let asset = found[entry.asset_id], asset.canPerform(.delete) else { return nil }
                let keeperHere = entry.kept_asset_ids.contains { found[$0] != nil }
                return Item(asset: asset, onlyCopyOnPhone: entry.kept && !keeperHere,
                            keptPhotoId: entry.kept_photo_id, keptKind: entry.kept_kind,
                            keptFilename: entry.kept_filename, keptSize: entry.kept_size)
            }
            .sorted { ($0.asset.creationDate ?? .distantPast) > ($1.asset.creationDate ?? .distantPast) }
        }.value
    }
}

/// 서버에서 정리한 사진 확인 화면: 누르면 고르기/빼기, 오른쪽 위 휴지통으로 삭제,
/// 칸마다 서버에 남은 대표 사진(·GIF)을 원본으로 받아 사진 보관함에 저장
struct ServerDeletedView: View {
    @ObservedObject private var deletion = DeletionSync.shared
    @Environment(\.dismiss) private var dismiss

    /// 아직 받지 않은 대표 사진·GIF 수
    private var pendingDownloadCount: Int {
        deletion.items.filter { $0.canDownloadKept && !deletion.saved.contains($0.id) }.count
    }

    var body: some View {
        let groups = Dictionary(grouping: deletion.items, by: \.onlyCopyOnPhone)
        NavigationStack {
            ScrollView {
                VStack(spacing: 0) {
                    if pendingDownloadCount > 0 { downloadAllBar }
                    LazyVGrid(columns: MediaCell.columns, spacing: 2) {
                        section("서버에서 삭제됨", groups[false] ?? [])
                        section("서버에만 다른 사본 있음", groups[true] ?? [])
                    }
                }
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button { dismiss() } label: { Image(systemName: "xmark") }
                        .accessibilityLabel("닫기")
                }
                ToolbarItem(placement: .topBarTrailing) { deleteButton }
            }
            .overlay(alignment: .bottom) { notices }
        }
        .onAppear { deletion.reviewing = true }
        .onDisappear { deletion.reviewing = false }
        .onChange(of: deletion.items.isEmpty) { _, empty in if empty { dismiss() } }
        .onChange(of: deletion.deletedCount) { _, count in if count != nil { dismiss() } }   // 결과 알림이 보이게
        .task(id: deletion.savedNote) {   // 저장 완료 안내는 잠시 뒤 사라집니다
            guard deletion.savedNote != nil else { return }
            try? await Task.sleep(for: .seconds(3))
            if !Task.isCancelled { deletion.savedNote = nil }
        }
    }

    /// 상단 일괄 버튼 — 아직 받지 않은 대표 사진·GIF 를 한 번에 받아 저장
    private var downloadAllBar: some View {
        Button { Task { await deletion.saveAllKept() } } label: {
            HStack(spacing: 6) {
                if deletion.savingAll {
                    ProgressView().controlSize(.small)
                } else {
                    Image(systemName: "arrow.down.circle")
                }
                Text("대표·GIF 모두 받기 (\(pendingDownloadCount))").font(.subheadline.weight(.semibold))
                Spacer()
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
            .contentShape(Rectangle())
            .background(.bar)
        }
        .buttonStyle(.plain)
        .disabled(deletion.savingAll || !deletion.saving.isEmpty)
    }

    @ViewBuilder private var notices: some View {
        VStack(spacing: 6) {
            if let note = deletion.savedNote {
                Label(note, systemImage: "checkmark.circle.fill")
                    .font(.footnote).padding(.horizontal, 12).padding(.vertical, 8).background(.bar, in: Capsule())
            }
            if deletion.saveFailed {
                Label("대표 사진을 저장하지 못했습니다", systemImage: "exclamationmark.triangle")
                    .font(.footnote).padding(.horizontal, 12).padding(.vertical, 8).background(.bar, in: Capsule())
            }
            if deletion.failed {
                Label("삭제하지 못했습니다", systemImage: "exclamationmark.triangle")
                    .font(.footnote).padding(.horizontal, 12).padding(.vertical, 8).background(.bar, in: Capsule())
            }
        }
        .padding(.bottom, 8)
    }

    @ViewBuilder private func section(_ title: String, _ items: [DeletionSync.Item]) -> some View {
        if !items.isEmpty {
            let all = items.allSatisfy { deletion.isSelected($0) }
            Section {
                ForEach(items) { item in
                    cell(item)
                }
            } header: {
                Button { deletion.setSelected(items, !all) } label: {
                    HStack {
                        Text("\(title) \(items.count)").font(.subheadline.weight(.semibold))
                        Spacer()
                        Image(systemName: all ? "checkmark.circle.fill" : "circle")
                    }
                    .padding(12)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(title) \(items.count)장, \(all ? "모두 빼기" : "모두 고르기")")
            }
            .disabled(deletion.busy)
        }
    }

    private func cell(_ item: DeletionSync.Item) -> some View {
        AssetCell(asset: item.asset)
            .overlay(alignment: .topTrailing) { check(deletion.isSelected(item)).padding(5) }
            .overlay(alignment: .topLeading) { if item.isGIF { gifBadge } }
            .overlay(alignment: .bottom) { if item.canDownloadKept { downloadButton(item).padding(4) } }
            .onTapGesture { deletion.toggle(item) }
            .accessibilityAddTraits(deletion.isSelected(item) ? .isSelected : [])
    }

    private var gifBadge: some View {
        Text("GIF")
            .font(.caption2.weight(.heavy))
            .foregroundStyle(.white)
            .padding(.horizontal, 5).padding(.vertical, 2)
            .background(Color.orange, in: RoundedRectangle(cornerRadius: 4))
            .padding(4)
            .accessibilityLabel("GIF 원본")
    }

    @ViewBuilder private func downloadButton(_ item: DeletionSync.Item) -> some View {
        let done = deletion.saved.contains(item.id)
        let busy = deletion.saving.contains(item.id)
        Button {
            Task { await deletion.saveKept(item) }
        } label: {
            HStack(spacing: 3) {
                if busy {
                    ProgressView().controlSize(.mini).tint(.white)
                } else {
                    Image(systemName: done ? "checkmark.circle.fill" : "arrow.down.circle.fill")
                }
                Text(done ? "받음" : (item.isGIF ? "GIF 받기" : (item.keptKind == "video" ? "동영상 받기" : "대표 사진 받기")))
                    .lineLimit(1).minimumScaleFactor(0.7)
            }
            .font(.caption2.weight(.semibold))
            .foregroundStyle(.white)
            .padding(.horizontal, 7).padding(.vertical, 4)
            .background(done ? Color.green.opacity(0.85) : Color.black.opacity(0.65), in: Capsule())
        }
        .buttonStyle(.plain)
        .disabled(busy || deletion.busy)
        .accessibilityLabel(done ? "대표 사진 받음" : (item.isGIF ? "GIF 받기" : "대표 사진 받기"))
    }

    private func check(_ on: Bool) -> some View {
        Image(systemName: on ? "trash.circle.fill" : "circle")
            .symbolRenderingMode(.palette)
            .foregroundStyle(.white, on ? Color.red : Color.white)
            .font(.title3).shadow(radius: 2)
    }

    @ViewBuilder private var deleteButton: some View {
        if deletion.busy {
            ProgressView()
        } else {
            Button(role: .destructive) { Task { await deletion.deleteSelected() } } label: {
                HStack(spacing: 4) {
                    Image(systemName: "trash")
                    Text("\(deletion.selectedCount)").monospacedDigit()
                }
            }
            .tint(.red)
            .disabled(deletion.selectedCount == 0)
            .accessibilityLabel("\(deletion.selectedCount)장 삭제")
        }
    }
}
