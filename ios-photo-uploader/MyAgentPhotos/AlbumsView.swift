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

    /// 아이폰 앱은 2016년 이후의 연도·월 앨범만 봅니다 (서버가 걸러 주지만 예전 서버 응답에도 대비)
    private static let minAlbumYear = 2016

    private static func isVisibleYear(_ key: String) -> Bool {
        let head = key.prefix(4)
        guard head.count == 4, let year = Int(head) else { return true }   // 날짜 키가 아니면 그대로 둡니다
        return year >= minAlbumYear
    }

    private func list(_ albums: ServerAlbums) -> [ServerAlbum] {
        switch kind {
        case .year: return albums.years.filter { Self.isVisibleYear($0.key) }
        case .month: return albums.months.filter { Self.isVisibleYear($0.key) }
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
/// 탭 → 전체 화면 크게 보기 · 길게 누르기 → 크게 보기 · 속성 보기 · 아이폰에 저장 · 삭제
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
    @State private var properties: ServerPhoto?
    @State private var pendingDelete: ServerPhoto?
    @State private var confirmDelete = false
    @State private var savingId: Int?          // 아이폰에 저장 중인 사진 id
    @State private var deletingId: Int?        // 서버에서 삭제 중인 사진 id
    @State private var notice: String?
    @State private var noticeIsError = false

    var body: some View {
        Group {
            if photos.isEmpty && failed {
                RetryButton { await loadMore() }
            } else if photos.isEmpty && !loaded {
                LoadingNotice(message: "앨범 사진 불러오는 중…")
            } else if photos.isEmpty {
                Image(systemName: "photo.on.rectangle").font(.system(size: 44)).foregroundStyle(.tertiary)
                    .accessibilityLabel("사진 없음")
            } else {
                ScrollView {
                    LazyVGrid(columns: MediaCell.columns, spacing: 2) {
                        ForEach(Array(photos.enumerated()), id: \.element.id) { index, photo in
                            // 탭 = 크게 보기(Button), 길게 누르기 = 팝업 메뉴(.contextMenu).
                            // .onTapGesture 를 같은 뷰에 겹치면 길게 누르기가 탭 제스처와 부딪혀 메뉴가 뜨지 않으므로
                            // 탭은 Button 에 맡기고, 길게 누르기 판정 영역은 .interaction contentShape 로 잡습니다.
                            Button {
                                viewer = ViewerStart(id: index)
                            } label: {
                                ServerCell(photo: photo)
                                    .overlay { busyOverlay(photo) }
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .contentShape(.interaction, Rectangle())
                            .contentShape(.contextMenuPreview, Rectangle())
                            .contextMenu { menu(photo: photo, index: index) }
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
        .overlay(alignment: .bottom) { noticeView }
        .fullScreenCover(item: $viewer) { start in
            MediaViewer(count: photos.count, start: start.id) { index in
                MediaPage(server: photos[index]).onAppear { prefetch(index) }
            }
        }
        .sheet(item: $properties) { photo in
            ServerPhotoPropertiesSheet(photo: photo)
        }
        .alert("서버에서 삭제할까요?", isPresented: $confirmDelete) {
            Button("삭제", role: .destructive) {
                if let photo = pendingDelete { Task { await delete(photo) } }
            }
            Button("취소", role: .cancel) { pendingDelete = nil }
        } message: {
            Text(deleteMessage)
        }
        .task(id: notice) {
            guard notice != nil else { return }
            try? await Task.sleep(for: .seconds(3))
            if !Task.isCancelled { notice = nil }
        }
    }

    // MARK: 길게 누르기 메뉴

    @ViewBuilder
    private func menu(photo: ServerPhoto, index: Int) -> some View {
        Button {
            viewer = ViewerStart(id: index)
        } label: {
            Label("크게 보기", systemImage: "arrow.up.left.and.arrow.down.right")
        }
        Button {
            properties = photo
        } label: {
            Label("속성 보기", systemImage: "info.circle")
        }
        Button {
            Task { await save(photo) }
        } label: {
            Label(saveLabel(photo), systemImage: "square.and.arrow.down")
        }
        .disabled(savingId != nil || deletingId != nil)
        Divider()
        Button(role: .destructive) {
            pendingDelete = photo
            confirmDelete = true
        } label: {
            Label("삭제", systemImage: "trash")
        }
        .disabled(savingId != nil || deletingId != nil)
    }

    private func saveLabel(_ photo: ServerPhoto) -> String {
        if savingId == photo.id { return "저장 중…" }
        if photo.video { return "아이폰에 저장 (동영상)" }
        return photo.isGIF ? "아이폰에 저장 (GIF)" : "아이폰에 저장 (원본)"
    }

    @ViewBuilder
    private func busyOverlay(_ photo: ServerPhoto) -> some View {
        if savingId == photo.id || deletingId == photo.id {
            ZStack {
                Color.black.opacity(0.35)
                ProgressView().tint(.white)
            }
        }
    }

    @ViewBuilder
    private var noticeView: some View {
        if let notice {
            Label(notice, systemImage: noticeIsError ? "exclamationmark.triangle" : "checkmark.circle.fill")
                .font(.footnote)
                .padding(.horizontal, 12).padding(.vertical, 8)
                .background(.bar, in: Capsule())
                .padding(.bottom, 8)
                .accessibilityLabel(notice)
        }
    }

    private var deleteMessage: String {
        pendingDelete?.video == true
            ? "동영상을 서버 휴지통으로 옮깁니다. 대시보드에서 되돌릴 수 있습니다."
            : "사진을 서버 휴지통으로 옮깁니다. 대시보드에서 되돌릴 수 있습니다."
    }

    // MARK: 동작

    private func showNotice(_ text: String, error: Bool = false) {
        noticeIsError = error
        notice = text
    }

    /// 원본 그대로 아이폰 사진 보관함에 저장 (GIF 는 움직이는 원본 · 동영상은 원본 · 촬영일·위치 보존)
    private func save(_ photo: ServerPhoto) async {
        guard savingId == nil, deletingId == nil else { return }
        savingId = photo.id
        defer { savingId = nil }
        do {
            let detail = try? await ServerPhotos.detail(photo.id)
            let kind = detail?.kind ?? (photo.video ? "video" : (photo.isGIF ? "gif" : "image"))
            try await ServerPhotoSaver.save(photoId: photo.id, detail: detail, kind: kind)
            switch kind {
            case "gif": showNotice("GIF를 사진 보관함에 저장했습니다")
            case "video": showNotice("동영상을 사진 보관함에 저장했습니다")
            default: showNotice("사진을 사진 보관함에 저장했습니다")
            }
        } catch {
            showNotice("아이폰에 저장하지 못했습니다", error: true)
        }
    }

    /// 서버 휴지통으로 이동 (되돌릴 수 있음) — 성공하면 그리드에서 바로 뺍니다
    private func delete(_ photo: ServerPhoto) async {
        guard deletingId == nil else { return }
        deletingId = photo.id
        defer {
            deletingId = nil
            pendingDelete = nil
        }
        do {
            let result = try await ServerPhotos.delete(photo.id)
            if result.deletedPhotoIds?.contains(photo.id) ?? true {
                photos.removeAll { $0.id == photo.id }
                showNotice(photo.video ? "동영상을 서버 휴지통으로 옮겼습니다" : "사진을 서버 휴지통으로 옮겼습니다")
            } else {
                showNotice("일부 사본만 휴지통으로 옮겼습니다", error: true)
            }
        } catch ServerPhotoError.http(let status) where status == 409 {
            // 다른 곳에서 이미 정리된 사진 — 목록에서 뺍니다
            photos.removeAll { $0.id == photo.id }
            showNotice("이미 정리된 사진이라 목록에서 뺐습니다")
        } catch {
            showNotice("삭제하지 못했습니다. 잠시 뒤 다시 시도해 주세요", error: true)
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
            // 보는 사이 서버에 사진이 늘면 쪽이 밀려 같은 사진이 다시 올 수 있지만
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
