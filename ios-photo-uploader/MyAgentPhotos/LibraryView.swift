import Photos
import SwiftUI
import UIKit

/// 보관함 사진을 격자로 보여 주고, 서버로 보낸 사진에 체크 표시를 합니다.
struct LibraryView: View {
    enum Filter: String, CaseIterable, Identifiable {
        case all = "전체", sent = "보낸 사진", unsent = "안 보낸 사진"
        var id: String { rawValue }
    }

    private struct Item: Identifiable {
        let id: String
        let index: Int   // assets 안에서의 위치
    }

    @EnvironmentObject var uploader: Uploader
    @State private var filter = Filter.all
    @State private var assets: PHFetchResult<PHAsset>?
    @State private var items: [Item] = []

    private let columns = [GridItem(.adaptive(minimum: 100), spacing: 2)]

    var body: some View {
        ScrollView {
            if let assets, !items.isEmpty {
                LazyVGrid(columns: columns, spacing: 2) {
                    ForEach(items) { item in
                        LibraryCell(asset: assets.object(at: item.index), status: status(of: item.id))
                    }
                }
            } else if assets != nil {
                Text(filter == .unsent ? "모두 보냈습니다" : "사진이 없습니다")
                    .foregroundStyle(.secondary).padding(.top, 80)
            }
        }
        .safeAreaInset(edge: .top) {
            VStack(spacing: 6) {
                Picker("보기", selection: $filter) {
                    ForEach(Filter.allCases) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                Text("\(items.count)개").font(.caption).foregroundStyle(.secondary)
            }
            .padding(.horizontal).padding(.vertical, 8)
            .background(.bar)
        }
        .navigationTitle("보관함")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear(perform: reload)
        .refreshable { reload() }
        .onChange(of: filter) { _, _ in applyFilter() }
        .onChange(of: uploader.uploadedCount) { _, _ in if filter != .all { applyFilter() } }
    }

    private func status(of id: String) -> LibraryCell.Status {
        if uploader.sentIds.contains(id) { return .sent }
        return uploader.inFlightNames[id] != nil ? .sending : .unsent
    }

    private func reload() {
        // fetchLibrary() 가 최신 촬영일순(creationDate DESC)으로 정렬해 돌려줍니다 — 최신 사진이 먼저 보입니다
        assets = uploader.fetchLibrary()
        applyFilter()
    }

    private func applyFilter() {
        guard let assets else { return }
        let sent = uploader.sentIds, filter = filter
        var next: [Item] = []
        assets.enumerateObjects { asset, index, _ in
            let id = asset.localIdentifier
            if filter == .all || sent.contains(id) == (filter == .sent) { next.append(Item(id: id, index: index)) }
        }
        items = next
    }
}

struct LibraryCell: View {
    enum Status { case sent, sending, unsent }

    let asset: PHAsset
    let status: Status
    @State private var image: UIImage?

    var body: some View {
        Color.secondary.opacity(0.15)
            .aspectRatio(1, contentMode: .fit)
            .overlay {
                if let image { Image(uiImage: image).resizable().scaledToFill() }
            }
            .clipped()
            .overlay(alignment: .bottomTrailing) { badge.padding(4) }
            .overlay(alignment: .topTrailing) {
                if asset.mediaType == .video {
                    Image(systemName: "video.fill").font(.caption2).foregroundStyle(.white).shadow(radius: 2).padding(5)
                }
            }
            .task(id: asset.localIdentifier) {
                image = nil
                for await next in AssetImages.thumbnails(of: asset, pixels: 360) { image = next }
            }
            .accessibilityElement()
            .accessibilityLabel(label)
    }

    @ViewBuilder private var badge: some View {
        switch status {
        case .sent:
            Image(systemName: "checkmark.circle.fill").symbolRenderingMode(.palette)
                .foregroundStyle(.white, .green).font(.title3).shadow(radius: 1)
        case .sending:
            Image(systemName: "arrow.up.circle.fill").symbolRenderingMode(.palette)
                .foregroundStyle(.white, .blue).font(.title3).shadow(radius: 1)
        case .unsent:
            EmptyView()
        }
    }

    private var label: String {
        let kind = asset.mediaType == .video ? "동영상" : "사진"
        switch status {
        case .sent: return "\(kind), 보냄"
        case .sending: return "\(kind), 보내는 중"
        case .unsent: return "\(kind), 아직 안 보냄"
        }
    }
}
