import Photos
import SwiftUI

/// 아이폰 보관함의 사진·동영상 전체 (최신순). 찍거나 지우면 바로 반영합니다.
@MainActor
final class LocalLibrary: NSObject, ObservableObject, PHPhotoLibraryChangeObserver {
    static let shared = LocalLibrary()
    @Published private(set) var assets: PHFetchResult<PHAsset>?
    private var started = false
    private var reloadGeneration = 0

    /// 권한을 받은 뒤에 부릅니다 (그 전에 부르면 iOS가 빈 목록을 줍니다).
    /// 사진 탭에 다시 들어올 때도 불리므로, 두 번째부터도 목록을 새로 읽습니다.
    func start() async {
        if !started {
            started = true
            PHPhotoLibrary.shared().register(self)
        }
        await reload()
    }

    func reload() async {
        reloadGeneration += 1
        let generation = reloadGeneration
        let result = await Task.detached(priority: .userInitiated) {
            let options = PHFetchOptions()
            options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
            options.predicate = NSPredicate(format: "mediaType == %d OR mediaType == %d",
                                            PHAssetMediaType.image.rawValue, PHAssetMediaType.video.rawValue)
            return PHAsset.fetchAssets(with: options)
        }.value
        guard generation == reloadGeneration else { return }   // 늦게 끝난 이전 조회 결과로 되돌리지 않게
        assets = result
    }

    nonisolated func photoLibraryDidChange(_ change: PHChange) {
        Task { @MainActor in
            guard let assets = self.assets else { return }
            if let details = change.changeDetails(for: assets) {
                self.assets = details.fetchResultAfterChanges
            } else {
                await self.reload()   // 증분 변화를 받지 못하면 전체를 다시 읽습니다
            }
        }
    }
}

/// 첫 화면: 아이폰에 있는 사진. 키워드로 검색하면 서버 사진에서 찾은 결과를 대신 보여 줍니다.
struct PhotosView: View {
    @Environment(\.scenePhase) private var scenePhase
    @EnvironmentObject var uploader: Uploader
    @EnvironmentObject var settings: AppSettings
    @ObservedObject private var library = LocalLibrary.shared
    @ObservedObject private var deletion = DeletionSync.shared
    @State private var viewer: ViewerStart?
    @State private var showSettings = false
    @State private var showDeleted = false
    @State private var searchText = ""
    @State private var query = ""     // 검색 버튼을 누른 검색어. 비어 있으면 아이폰 사진
    @State private var resumeReloadAt = Date.distantPast

    var body: some View {
        NavigationStack {
            Group {
                if query.isEmpty {
                    content
                } else {
                    ServerPhotoGrid(source: .search(query)).id(query)
                }
            }
                .navigationBarTitleDisplayMode(.inline)
                .searchable(text: $searchText, placement: .navigationBarDrawer(displayMode: .always),
                            prompt: "서버 사진 검색 (장소·사물·글자·태그)")
                .onSubmit(of: .search) { query = searchText.trimmingCharacters(in: .whitespacesAndNewlines) }
                .onChange(of: searchText) { if searchText.isEmpty { query = "" } }
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        if !deletion.items.isEmpty { deletedButton }
                    }
                    ToolbarItem(placement: .topBarTrailing) { settingsButton }
                }
        }
        .task(id: uploader.isAuthorized) {
            if uploader.isAuthorized {
                await library.start()   // 사진 탭에 다시 들어올 때도 목록을 새로 읽습니다
                Task { await deletion.syncOnOpen() }   // 탭을 옮겨도 끊기지 않게 따로 돌립니다
            } else if uploader.authorization == .notDetermined {
                Task { await uploader.requestAccess() }   // 허용하는 순간 이 task 가 다시 시작되며 취소되므로 따로 돌립니다
            }
        }
        .onChange(of: scenePhase) { _, phase in
            // 백그라운드에 있다가 돌아오면 보관함 목록을 다시 읽습니다 (처음 불러오기 전에는 하지 않음)
            guard phase == .active, library.assets != nil else { return }
            let now = Date()
            guard now.timeIntervalSince(resumeReloadAt) > 1.5 else { return }   // 연이은 복귀 알림으로 중복 조회하지 않게
            resumeReloadAt = now
            Task { await library.reload() }
        }
        .sheet(isPresented: $showSettings) { SettingsView() }
        .sheet(isPresented: $showDeleted) { ServerDeletedView() }
    }

    @ViewBuilder private var content: some View {
        if let assets = library.assets {
            ScrollView {
                LazyVGrid(columns: MediaCell.columns, spacing: 2) {
                    ForEach(0..<assets.count, id: \.self) { index in
                        AssetCell(asset: assets.object(at: index))
                            .onTapGesture { viewer = ViewerStart(id: index) }
                    }
                }
            }
            .refreshable {
                await library.reload()
                await deletion.refresh()
                await uploader.sync(reason: "당겨서 새로고침")
            }
            .fullScreenCover(item: $viewer) { start in
                // 보는 동안 보관함이 바뀌어도 순서가 흔들리지 않게 연 순간의 목록을 씁니다
                AssetViewer(assets: assets, start: start.id)
            }
        } else if uploader.authorization == .denied || uploader.authorization == .restricted {
            Button {
                if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
            } label: {
                Image(systemName: "lock.fill").font(.system(size: 44))
            }
            .accessibilityLabel("사진 접근 허용하러 가기")
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private var deletedButton: some View {
        Button { showDeleted = true } label: {
            HStack(spacing: 4) {
                Image(systemName: "trash")
                if deletion.selectedCount > 0 { Text("\(deletion.selectedCount)").monospacedDigit() }
            }
        }
        .accessibilityLabel("서버에서 정리한 사진 \(deletion.selectedCount)장")
    }

    /// 전송 설정이 없거나 오류가 있으면 주황 점을 붙입니다 (자세한 내용은 설정 › 전송)
    private var settingsButton: some View {
        let warning = settings.config == nil || uploader.lastError != nil
        return Button { showSettings = true } label: {
            Image(systemName: "gearshape")
                .overlay(alignment: .topTrailing) {
                    if warning { Circle().fill(.orange).frame(width: 8, height: 8).offset(x: 3, y: -3) }
                }
        }
        .accessibilityLabel(warning ? "설정, 확인 필요" : "설정")
    }
}

private struct AssetViewer: View {
    @State private var assets: PHFetchResult<PHAsset>
    private let start: Int

    init(assets: PHFetchResult<PHAsset>, start: Int) {
        _assets = State(initialValue: assets)
        self.start = start
    }

    var body: some View {
        MediaViewer(count: assets.count, start: start, delete: delete) { MediaPage(asset: assets.object(at: $0)) }
    }

    private var delete: ViewerDelete {
        ViewerDelete(isAllowed: { assets.object(at: $0).canPerform(.delete) },
                     message: { index in
                         let sent = Uploader.shared.sentIds.contains(assets.object(at: index).localIdentifier)
                         return "아이폰에서 지웁니다. ‘최근 삭제된 항목’에서 30일 안에 되돌릴 수 있습니다.\n"
                             + (sent ? "서버에 올라간 사본은 지우지 않습니다." : "⚠️ 아직 서버에 올라가지 않은 사진입니다.")
                     },
                     perform: { index in
                         let asset = assets.object(at: index)
                         do {
                             try await PHPhotoLibrary.shared().performChanges {
                                 PHAssetChangeRequest.deleteAssets([asset] as NSArray)
                             }
                             await LocalLibrary.shared.reload()   // 보관함 변경 알림을 기다리지 않고 목록에서 바로 빠지게
                             return .deleted
                         } catch let error as PHPhotosError where error.code == .userCancelled {
                             return .cancelled   // iOS 확인 창에서 취소
                         } catch {
                             return .failed
                         }
                     })
    }
}
