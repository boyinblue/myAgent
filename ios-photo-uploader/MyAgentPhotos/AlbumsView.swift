import SwiftUI

/// 서버 앨범 보기 (연도 · 월 · 주제). 앨범은 서버 대시보드에서만 만듭니다.
struct AlbumsView: View {
    enum Kind: String, CaseIterable, Identifiable {
        case year, month, topic
        var id: String { rawValue }
        var label: String {
            switch self {
            case .year: return "연도"
            case .month: return "월"
            case .topic: return "주제"
            }
        }
    }

    @State private var albums: ServerAlbums?
    @State private var failed = false
    @State private var kind = Kind.year

    private let columns = [GridItem(.adaptive(minimum: 150), spacing: 12)]

    var body: some View {
        NavigationStack {
            Group {
                if let albums {
                    grid(list(albums))
                } else if failed {
                    RetryButton { await load() }
                } else {
                    LoadingNotice(message: "서버에서 앨범 목록 불러오는 중…")
                }
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .principal) {
                    Picker("앨범 종류", selection: $kind) {
                        ForEach(Kind.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 240)
                }
            }
        }
        .task { await load() }
    }

    private func list(_ albums: ServerAlbums) -> [ServerAlbum] {
        switch kind {
        case .year: return albums.years
        case .month: return albums.months
        case .topic: return albums.topics
        }
    }

    private func grid(_ items: [ServerAlbum]) -> some View {
        ScrollView {
            if items.isEmpty {
                Image(systemName: "rectangle.stack").font(.system(size: 44)).foregroundStyle(.tertiary)
                    .padding(.top, 120)
                    .accessibilityLabel("앨범 없음")
            }
            LazyVGrid(columns: columns, spacing: 12) {
                ForEach(items) { album in
                    NavigationLink {
                        AlbumPhotosView(kind: kind, album: album)
                    } label: {
                        AlbumCard(album: album)
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(12)
        }
        .refreshable { await load() }
    }

    private func load() async {
        failed = false
        do {
            albums = try await ServerPhotos.json(ServerAlbums.self, "api/phone/albums")
        } catch {
            failed = albums == nil   // 이미 받아 둔 목록이 있으면 그대로 보여 줍니다
        }
    }
}

/// 로딩 중 안내 — 무엇을 기다리는지 문구로 보여 주고, 2초 넘게 걸리면 보조 문구를 덧붙입니다.
private struct LoadingNotice: View {
    let message: String
    @State private var slow = false

    var body: some View {
        VStack(spacing: 10) {
            ProgressView()
            Text(message).font(.subheadline)
            if slow {
                Text("서버에서 앨범을 집계하고 있을 수 있어요")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task {
            try? await Task.sleep(for: .seconds(2))
            if !Task.isCancelled { slow = true }
        }
        .accessibilityElement(children: .combine)
    }
}

private struct RetryButton: View {
    let action: () async -> Void

    var body: some View {
        Button { Task { await action() } } label: {
            Image(systemName: "arrow.clockwise").font(.system(size: 36))
        }
        .accessibilityLabel("서버에 연결하지 못함, 다시 시도")
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

private struct AlbumCard: View {
    let album: ServerAlbum
    @State private var image: UIImage?

    var body: some View {
        Color.secondary.opacity(0.15)
            .aspectRatio(1, contentMode: .fit)
            .overlay { if let image { Image(uiImage: image).resizable().scaledToFill() } }
            .overlay(alignment: .bottomLeading) {
                HStack(alignment: .firstTextBaseline) {
                    Text(album.title).font(.headline).lineLimit(1)
                    Spacer(minLength: 4)
                    Text("\(album.count)").font(.caption).monospacedDigit().opacity(0.85)
                }
                .foregroundStyle(.white)
                .padding(10)
                .background(LinearGradient(colors: [.clear, .black.opacity(0.6)], startPoint: .top, endPoint: .bottom))
            }
            .clipShape(RoundedRectangle(cornerRadius: 12))
            .contentShape(Rectangle())
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(album.title), \(album.count)장")
            .task(id: album.cover) {
                guard let cover = album.cover else { return }
                image = try? await ServerPhotos.image(cover, large: false)
            }
    }
}

/// 앨범 안의 사진. 아래로 내리면 이어서 받습니다.
private struct AlbumPhotosView: View {
    let kind: AlbumsView.Kind
    let album: ServerAlbum

    private static let perPage = 200
    @State private var photos: [ServerPhoto] = []
    @State private var nextPage = 1
    @State private var finished = false
    @State private var loaded = false
    @State private var loading = false
    @State private var failed = false
    @State private var viewer: ViewerStart?

    var body: some View {
        Group {
            if photos.isEmpty && failed {
                RetryButton { await loadMore() }
            } else if photos.isEmpty && !loaded {
                LoadingNotice(message: "앨범 사진 불러오는 중…")
            } else {
                ScrollView {
                    LazyVGrid(columns: MediaCell.columns, spacing: 2) {
                        ForEach(Array(photos.enumerated()), id: \.element.id) { index, photo in
                            ServerCell(photo: photo)
                                .onTapGesture { viewer = ViewerStart(id: index) }
                                .onAppear { prefetch(index) }
                        }
                    }
                    if loading {
                        HStack(spacing: 8) {
                            ProgressView()
                            Text("앨범 사진 불러오는 중…").font(.caption).foregroundStyle(.secondary)
                        }
                        .padding()
                    }
                }
            }
        }
        .navigationTitle(album.title)
        .navigationBarTitleDisplayMode(.inline)
        .task { if photos.isEmpty { await loadMore() } }
        .fullScreenCover(item: $viewer) { start in
            MediaViewer(count: photos.count, start: start.id) { index in
                MediaPage(server: photos[index]).onAppear { prefetch(index) }
            }
        }
    }

    private func prefetch(_ index: Int) {
        if index >= photos.count - 60 { Task { await loadMore() } }
    }

    private func loadMore() async {
        guard !loading, !finished else { return }
        loading = true
        failed = false
        defer { loading = false }
        do {
            let page = try await ServerPhotos.json(ServerPhotoPage.self, "api/phone/albums/photos",
                                                   ["kind": kind.rawValue, "key": album.key,
                                                    "page": "\(nextPage)", "per_page": "\(Self.perPage)"])
            // 보는 사이 서버에 사진이 늘면 쪽이 밀려 같은 사진이 다시 올 수 있습니다
            let known = Set(photos.map(\.id))
            photos += page.items.filter { !known.contains($0.id) }
            finished = page.items.count < Self.perPage
            nextPage += 1
            loaded = true
        } catch {
            failed = true
        }
    }
}
