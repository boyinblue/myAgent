import Photos
import SwiftUI

/// 서버에서 정리(삭제)한 사진을 아이폰에서도 정리합니다.
///
/// 서버(GET /api/phone/deleted)가 이 기기가 올린 사진 중 정리한 것을 알려 주면 보관함에 남아 있는 것만 보여 주고,
/// 사용자가 휴지통 버튼을 누른 뒤 iOS 확인 창에서 승인해야 지웁니다 ('최근 삭제된 항목'에서 30일 동안 복구 가능).
@MainActor
final class DeletionSync: ObservableObject {
    static let shared = DeletionSync()

    struct Item: Identifiable {
        let asset: PHAsset
        /// 서버에는 대신 남긴 사진이 있지만 아이폰에는 없음 → 지우면 아이폰에서 완전히 사라지므로 기본은 고르지 않음
        let onlyCopyOnPhone: Bool
        var id: String { asset.localIdentifier }
    }

    private struct Response: Decodable {
        struct Entry: Decodable {
            let asset_id: String
            let kept: Bool
            let kept_asset_ids: [String]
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

    private init() {}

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
            let targets = items.filter { wanted.contains($0.id) && isSelected($0) }.map(\.asset)
            guard !targets.isEmpty else { return }
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetChangeRequest.deleteAssets(targets as NSArray)
            }
            let removed = Set(targets.map(\.localIdentifier))
            items.removeAll { removed.contains($0.id) }
            chosen.subtract(removed)
        } catch {
            failed = (error as? PHPhotosError)?.code != .userCancelled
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
                return Item(asset: asset, onlyCopyOnPhone: entry.kept && !keeperHere)
            }
            .sorted { ($0.asset.creationDate ?? .distantPast) > ($1.asset.creationDate ?? .distantPast) }
        }.value
    }
}

/// 서버에서 정리한 사진 확인 화면: 누르면 고르기/빼기, 오른쪽 위 휴지통으로 삭제
struct ServerDeletedView: View {
    @ObservedObject private var deletion = DeletionSync.shared
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let groups = Dictionary(grouping: deletion.items, by: \.onlyCopyOnPhone)
        NavigationStack {
            ScrollView {
                LazyVGrid(columns: MediaCell.columns, spacing: 2) {
                    section("서버에서 삭제됨", groups[false] ?? [])
                    section("서버에만 다른 사본 있음", groups[true] ?? [])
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
            .overlay(alignment: .bottom) {
                if deletion.failed {
                    Label("삭제하지 못했습니다", systemImage: "exclamationmark.triangle")
                        .font(.footnote).padding(10).background(.bar, in: Capsule()).padding()
                }
            }
        }
        .onChange(of: deletion.items.isEmpty) { _, empty in if empty { dismiss() } }
    }

    @ViewBuilder private func section(_ title: String, _ items: [DeletionSync.Item]) -> some View {
        if !items.isEmpty {
            let all = items.allSatisfy { deletion.isSelected($0) }
            Section {
                ForEach(items) { item in
                    AssetCell(asset: item.asset)
                        .overlay(alignment: .topTrailing) { check(deletion.isSelected(item)).padding(5) }
                        .onTapGesture { deletion.toggle(item) }
                        .accessibilityAddTraits(deletion.isSelected(item) ? .isSelected : [])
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
