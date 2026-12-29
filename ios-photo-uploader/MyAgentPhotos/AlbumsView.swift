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

    @Environment(\.scenePhase) private var scenePhase
    @State private var albums: ServerAlbums?
    @State private var failed = false
    @State private var loading = false
    @State private var resumeReloadAt = Date.distantPast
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
        .onChange(of: scenePhase) { _, phase in
            // 백그라운드에 있다가 돌아오면 앨범 목록을 다시 받습니다 (처음 불러오기 전에는 하지 않음)
            guard phase == .active, albums != nil || failed else { return }
            let now = Date()
            guard now.timeIntervalSince(resumeReloadAt) > 1.5 else { return }   // 연이은 복귀 알림으로 중복 요청하지 않게
            resumeReloadAt = now
            Task { await load() }
        }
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
                        ServerPhotoGrid(source: .album(kind, album))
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
        guard !loading else { return }   // 당겨서 새로고침·복귀 재조회가 겹쳐도 한 번만 요청
        loading = true
        defer { loading = false }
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
    var slowMessage = "서버에서 앨범을 집계하고 있을 수 있어요"
    @State private var slow = false

    var body: some View {
        VStack(spacing: 10) {
            ProgressView()
            Text(message).font(.subheadline)
            if slow {
                Text(slowMessage)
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

/// 서버 사진 격자 (앨범 · 키워드 검색 결과). 아래로 내리면 이어서 받습니다.
/// 탭 → 전체 화면 크게 보기 · 길게 누르기 → 크게 보기 · 속성 보기 · 아이폰에 저장 · 삭제
/// 민감한 사진은 흐리게만 보이고, 속성·저장·삭제는 할 수 없습니다.
struct ServerPhotoGrid: View {
    enum Source {
        case album(AlbumsView.Kind, ServerAlbum)
        case search(String)
    }

    let source: Source

    private static let perPage = 200
    @Environment(\.scenePhase) private var scenePhase
    @State private var photos: [ServerPhoto] = []
    @State private var refreshing = false
    @State private var resumeReloadAt = Date.distantPast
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
                RetryButton { await reloadFirstPage() }
            } else if photos.isEmpty && !loaded {
                if case .search = source {
                    LoadingNotice(message: "검색하는 중…", slowMessage: "사진이 많으면 몇 초 걸릴 수 있어요")
                } else {
                    LoadingNotice(message: "앨범 사진 불러오는 중…")
                }
            } else if photos.isEmpty, case .search(let query) = source {
                ContentUnavailableView.search(text: query)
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
                            Text("사진 더 불러오는 중…").font(.caption).foregroundStyle(.secondary)
                        }
                        .padding()
                    }
                }
                .refreshable { await reloadFirstPage() }
            }
        }
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .task {
            // 처음에는 첫 페이지를 이어 붙이고, 다시 나타날 때(탭 복귀 등)는 첫 페이지부터 새로 받습니다
            if loaded { await reloadFirstPage() } else { await loadMore() }
        }
        .onChange(of: scenePhase) { _, phase in
            // 백그라운드에 있다가 돌아오면 목록을 다시 받습니다 (처음 불러오기 전에는 하지 않음)
            guard phase == .active, loaded || failed else { return }
            let now = Date()
            guard now.timeIntervalSince(resumeReloadAt) > 1.5 else { return }   // 연이은 복귀 알림으로 중복 요청하지 않게
            resumeReloadAt = now
            Task { await reloadFirstPage() }
        }
        .overlay(alignment: .bottom) { noticeView }
        .fullScreenCover(item: $viewer) { start in
            // 장수와 목록이 어긋나지 않게 같은 순간의 목록을 씁니다 (삭제하면 목록이 줄어듦)
            MediaViewer(count: photos.count, start: start.id, delete: viewerDelete(photos)) { [photos] index in
                MediaPage(server: photos[index])
                    .overlay { if photos[index].isSensitive { sensitiveNotice } }
                    .onAppear { prefetch(index) }
            }
        }
        .sheet(item: $properties) { photo in
            ServerPhotoPropertiesSheet(photo: photo)
        }
        .alert("정말 삭제할까요?", isPresented: $confirmDelete) {
            Button("삭제", role: .destructive) {
                if let photo = pendingDelete { Task { await delete(photo) } }
            }
            Button("취소", role: .cancel) { pendingDelete = nil }
        } message: {
            Text(pendingDelete.map { deleteMessage($0) } ?? "")
        }
        .task(id: notice) {
            guard notice != nil else { return }
            try? await Task.sleep(for: .seconds(3))
            if !Task.isCancelled { notice = nil }
        }
    }

    private var title: String {
        if case .album(_, let album) = source { return album.title }
        return ""
    }

    private var sensitiveNotice: some View {
        Label("민감한 사진이라 흐리게 보여 줍니다", systemImage: "eye.slash.fill")
            .font(.footnote).foregroundStyle(.white)
            .padding(.horizontal, 12).padding(.vertical, 8)
            .background(.black.opacity(0.5), in: Capsule())
            .allowsHitTesting(false)
    }

    /// 크게 보기의 🗑 — 확인 창은 뷰어가 띄웁니다
    private func viewerDelete(_ photos: [ServerPhoto]) -> ViewerDelete {
        ViewerDelete(isAllowed: { photos.indices.contains($0) && !photos[$0].isSensitive },
                     message: { photos.indices.contains($0) ? deleteMessage(photos[$0]) : "" },
                     perform: { index in
                         guard photos.indices.contains(index) else { return .failed }
                         return await delete(photos[index])
                     })
    }

    // MARK: 길게 누르기 메뉴

    @ViewBuilder
    private func menu(photo: ServerPhoto, index: Int) -> some View {
        Button {
            viewer = ViewerStart(id: index)
        } label: {
            Label("크게 보기", systemImage: "arrow.up.left.and.arrow.down.right")
        }
        if !photo.isSensitive { fileMenu(photo) }
    }

    @ViewBuilder
    private func fileMenu(_ photo: ServerPhoto) -> some View {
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

    private func deleteMessage(_ photo: ServerPhoto) -> String {
        photo.video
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
    @discardableResult
    private func delete(_ photo: ServerPhoto) async -> ViewerDelete.Outcome {
        guard deletingId == nil else { return .failed }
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
                return .deleted
            } else {
                showNotice("일부 사본만 휴지통으로 옮겼습니다", error: true)
            }
        } catch ServerPhotoError.alreadyGone {
            // 다른 곳에서 이미 정리된 사진 — 목록에서 뺍니다
            photos.removeAll { $0.id == photo.id }
            showNotice("이미 정리된 사진이라 목록에서 뺐습니다")
            return .deleted
        } catch {
            showNotice("삭제하지 못했습니다. 잠시 뒤 다시 시도해 주세요", error: true)
        }
        return .failed
    }

    private func prefetch(_ index: Int) {
        if index >= photos.count - 60 { Task { await loadMore() } }
    }

    private func requestPage(_ pageNumber: Int) async throws -> ServerPhotoPage {
        var query = ["page": "\(pageNumber)", "per_page": "\(Self.perPage)"]
        let path: String
        switch source {
        case .album(let kind, let album):
            path = "api/phone/albums/photos"
            query["kind"] = kind.rawValue
            query["key"] = album.key
        case .search(let text):
            path = "api/phone/photos/search"
            query["q"] = text
        }
        return try await ServerPhotos.json(ServerPhotoPage.self, path, query)
    }

    private func loadMore() async {
        guard !loading, !refreshing, !finished else { return }
        loading = true
        failed = false
        defer { loading = false }
        do {
            let page = try await requestPage(nextPage)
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

    /// 첫 페이지를 다시 받아 목록을 통째로 교체합니다 (당겨서 새로고침 · 앱 복귀).
    /// 새 응답을 받은 뒤에 바꿔 끼우므로 실패해도 보고 있던 사진은 그대로 남습니다.
    private func reloadFirstPage() async {
        guard !loading, !refreshing else { return }
        refreshing = true
        defer { refreshing = false }
        do {
            let page = try await requestPage(1)
            photos = page.items
            nextPage = 2
            finished = page.items.count < Self.perPage
            loaded = true
            failed = false
        } catch {
            if Task.isCancelled { return }
            if photos.isEmpty { failed = true }   // 보고 있던 사진이 있으면 그대로 둡니다
        }
    }
}
