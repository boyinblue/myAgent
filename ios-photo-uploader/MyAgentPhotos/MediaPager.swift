import AVKit
import Photos
import SwiftUI
import UIKit

/// 크게 보기의 🗑 버튼. 지금 보는 장의 번호를 받아, 한 번 더 물어본 뒤 지웁니다.
struct ViewerDelete {
    enum Outcome { case deleted, cancelled, failed }

    let isAllowed: @MainActor (Int) -> Bool
    let message: @MainActor (Int) -> String
    let perform: @MainActor (Int) async -> Outcome
}

/// 전체 화면으로 좌우로 넘겨 보는 뷰어. 화면 근처의 장만 만들어 수만 장이어도 가볍습니다.
struct MediaViewer<Page: View>: View {
    let count: Int
    let start: Int
    var delete: ViewerDelete? = nil
    let page: (Int) -> Page
    @Environment(\.dismiss) private var dismiss
    @State private var moved: Int?            // 넘겨서 온 장 (nil 이면 처음 연 장)
    @State private var confirmDelete = false
    @State private var deleting = false
    @State private var deleteFailed = false

    private var current: Int { moved ?? start }

    var body: some View {
        MediaPager(count: count, start: start, onMove: { moved = $0 }, page: page)
            .ignoresSafeArea()
            .overlay(alignment: .topTrailing) {
                Button { dismiss() } label: {
                    Image(systemName: "xmark")
                        .font(.body.weight(.semibold)).foregroundStyle(.white)
                        .frame(width: 40, height: 40)
                        .background(.black.opacity(0.4), in: Circle())
                }
                .padding(12)
                .accessibilityLabel("닫기")
            }
            .overlay(alignment: .topLeading) {
                if let delete, delete.isAllowed(current) { deleteButton }
            }
            .overlay { if deleting { ProgressView().tint(.white).controlSize(.large) } }
            .allowsHitTesting(!deleting)   // 지우는 동안 다른 장으로 넘어가지 않게
            .alert("정말 삭제할까요?", isPresented: $confirmDelete) {
                Button("삭제", role: .destructive) { runDelete(current) }
                Button("취소", role: .cancel) {}
            } message: {
                Text(delete?.message(current) ?? "")
            }
            .alert("삭제하지 못했습니다", isPresented: $deleteFailed) {
                Button("확인", role: .cancel) {}
            } message: {
                Text("잠시 뒤 다시 시도해 주세요.")
            }
            .statusBarHidden(true)
    }

    private var deleteButton: some View {
        Button { confirmDelete = true } label: {
            Image(systemName: "trash")
                .font(.body.weight(.semibold)).foregroundStyle(.white)
                .frame(width: 40, height: 40)
                .background(.black.opacity(0.4), in: Circle())
        }
        .padding(12)
        .accessibilityLabel("삭제")
    }

    private func runDelete(_ index: Int) {
        guard let delete, !deleting else { return }
        deleting = true
        Task {
            let outcome = await delete.perform(index)
            deleting = false
            switch outcome {
            case .deleted: dismiss()
            case .cancelled: break
            case .failed: deleteFailed = true
            }
        }
    }
}

private struct MediaPager<Page: View>: UIViewControllerRepresentable {
    let count: Int
    let start: Int
    let onMove: (Int) -> Void
    let page: (Int) -> Page

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeUIViewController(context: Context) -> UIPageViewController {
        let pager = UIPageViewController(transitionStyle: .scroll, navigationOrientation: .horizontal,
                                         options: [.interPageSpacing: 16])
        pager.view.backgroundColor = UIColor(white: 17 / 255, alpha: 1)   // ZoomingScrollView 와 같은 색
        pager.dataSource = context.coordinator
        pager.delegate = context.coordinator
        if let first = context.coordinator.host(start) {
            pager.setViewControllers([first], direction: .forward, animated: false)
        }
        return pager
    }

    func updateUIViewController(_ pager: UIPageViewController, context: Context) {
        context.coordinator.parent = self   // 앨범을 이어서 받아 장수가 늘어난 경우
    }

    @MainActor
    final class Coordinator: NSObject, UIPageViewControllerDataSource, UIPageViewControllerDelegate {
        var parent: MediaPager

        init(_ parent: MediaPager) { self.parent = parent }

        func host(_ index: Int) -> UIViewController? {
            guard index >= 0, index < parent.count else { return nil }
            let host = UIHostingController(rootView: parent.page(index))
            host.view.backgroundColor = .clear
            host.view.tag = index
            return host
        }

        func pageViewController(_ pager: UIPageViewController,
                                viewControllerBefore controller: UIViewController) -> UIViewController? {
            host(controller.view.tag - 1)
        }

        func pageViewController(_ pager: UIPageViewController,
                                viewControllerAfter controller: UIViewController) -> UIViewController? {
            host(controller.view.tag + 1)
        }

        func pageViewController(_ pager: UIPageViewController, didFinishAnimating finished: Bool,
                                previousViewControllers: [UIViewController], transitionCompleted completed: Bool) {
            if completed, let shown = pager.viewControllers?.first { parent.onMove(shown.view.tag) }
        }
    }
}

/// 뷰어 한 장: 사진은 확대, 동영상은 ▶ 를 누르면 재생
struct MediaPage: View {
    let isVideo: Bool
    /// 작은 것부터 선명한 것까지 차례로
    let images: @MainActor () -> AsyncStream<UIImage>
    /// 재생할 동영상. 아직 재생할 수 없으면 nil
    let video: @MainActor () async -> AVPlayerItem?

    private enum Playback { case idle, loading, unavailable }

    @State private var image: UIImage?
    @State private var failed = false
    @State private var player: AVPlayer?
    @State private var playback = Playback.idle

    var body: some View {
        ZStack {
            if let player {
                VideoPlayer(player: player)
            } else {
                if let image {
                    ZoomingImageView(image: image)
                } else if failed {
                    Image(systemName: "photo.badge.exclamationmark").font(.largeTitle).foregroundStyle(.white.opacity(0.6))
                        .accessibilityLabel("사진을 불러올 수 없음")
                } else {
                    ProgressView().tint(.white)
                }
                if isVideo { playButton }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .ignoresSafeArea()
        .task {
            guard image == nil else { return }
            failed = false
            for await next in images() { image = next }
            failed = image == nil
        }
        .onDisappear { player?.pause() }
    }

    private var playButton: some View {
        Button {
            playback = .loading
            Task {
                guard let item = await video() else {
                    playback = .unavailable
                    return
                }
                let fresh = AVPlayer(playerItem: item)
                player = fresh
                playback = .idle
                fresh.play()
            }
        } label: {
            Group {
                switch playback {
                case .idle: Image(systemName: "play.fill")
                case .loading: ProgressView().tint(.white)
                case .unavailable: Image(systemName: "hourglass")   // 서버가 변환 중이거나 받지 못함 — 다시 누르면 재시도
                }
            }
            .font(.title).foregroundStyle(.white)
            .frame(width: 72, height: 72)
            .background(.black.opacity(0.45), in: Circle())
        }
        .disabled(playback == .loading)
        .accessibilityLabel(playback == .unavailable ? "아직 재생할 수 없음, 다시 시도" : "재생")
    }
}

extension MediaPage {
    /// 아이폰 보관함의 사진·동영상
    init(asset: PHAsset) {
        self.init(isVideo: asset.mediaType == .video,
                  images: { AssetImages.large(of: asset) },
                  video: { await AssetImages.playerItem(of: asset) })
    }

    /// 서버의 사진·동영상
    init(server photo: ServerPhoto) {
        self.init(isVideo: photo.video && !photo.isSensitive,
                  images: {
                      AsyncStream { continuation in
                          let task = Task { @MainActor in
                              if photo.isSensitive {
                                  if let image = try? await ServerPhotos.blurred(photo.id) { continuation.yield(image) }
                                  continuation.finish()
                                  return
                              }
                              for large in [false, true] {
                                  if let image = try? await ServerPhotos.image(photo.id, large: large) { continuation.yield(image) }
                              }
                              // GIF·움직이는 그림은 원본을 받아 프레임이 살아 있게 바꿔 보여 줍니다
                              if photo.isGIF, let moving = try? await ServerPhotos.animatedImage(photo.id) {
                                  continuation.yield(moving)
                              }
                              continuation.finish()
                          }
                          continuation.onTermination = { _ in task.cancel() }
                      }
                  },
                  video: { (try? await ServerPhotos.video(photo.id)).map { AVPlayerItem(url: $0) } })
    }
}

extension AssetImages {
    /// 크게 보기용. 원본이 iCloud에만 있으면 내려받습니다 (사용자가 직접 연 사진이므로).
    static func large(of asset: PHAsset) -> AsyncStream<UIImage> {
        AsyncStream { continuation in
            let options = PHImageRequestOptions()
            options.deliveryMode = .opportunistic
            options.isNetworkAccessAllowed = true
            let request = PHImageManager.default().requestImage(
                for: asset, targetSize: CGSize(width: 2400, height: 2400), contentMode: .aspectFit, options: options
            ) { image, info in
                if let image { continuation.yield(image) }
                if !(info?[PHImageResultIsDegradedKey] as? Bool ?? false) { continuation.finish() }
            }
            continuation.onTermination = { _ in PHImageManager.default().cancelImageRequest(request) }
        }
    }

    static func playerItem(of asset: PHAsset) async -> AVPlayerItem? {
        await withCheckedContinuation { continuation in
            let options = PHVideoRequestOptions()
            options.isNetworkAccessAllowed = true
            PHImageManager.default().requestPlayerItem(forVideo: asset, options: options) { item, _ in
                continuation.resume(returning: item)
            }
        }
    }
}

/// 격자 한 칸 (아이폰 사진·서버 사진 공용)
struct MediaCell: View {
    let image: UIImage?
    let isVideo: Bool

    var body: some View {
        Color.secondary.opacity(0.15)
            .aspectRatio(1, contentMode: .fit)
            .overlay { if let image { Image(uiImage: image).resizable().scaledToFill() } }
            .clipped()
            .overlay(alignment: .bottomTrailing) {
                if isVideo {
                    Image(systemName: "play.fill").font(.caption2).foregroundStyle(.white).shadow(radius: 2).padding(6)
                }
            }
            .contentShape(Rectangle())
            .accessibilityElement()
            .accessibilityLabel(isVideo ? "동영상" : "사진")
            .accessibilityAddTraits(.isButton)
    }

    static let columns = [GridItem(.adaptive(minimum: 100), spacing: 2)]
}

struct AssetCell: View {
    let asset: PHAsset
    @State private var image: UIImage?

    var body: some View {
        MediaCell(image: image, isVideo: asset.mediaType == .video)
            .task(id: asset.localIdentifier) {
                image = nil
                for await next in AssetImages.thumbnails(of: asset, pixels: 360) { image = next }
            }
    }
}

struct ServerCell: View {
    let photo: ServerPhoto
    @State private var image: UIImage?

    var body: some View {
        MediaCell(image: image, isVideo: photo.video)
            .overlay(alignment: .topLeading) {
                if photo.isGIF {
                    Text("GIF")
                        .font(.caption2.weight(.heavy))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 5).padding(.vertical, 2)
                        .background(Color.orange, in: RoundedRectangle(cornerRadius: 4))
                        .padding(4)
                        .accessibilityHidden(true)
                }
            }
            .overlay {
                if photo.isSensitive {
                    Image(systemName: "eye.slash.fill").font(.title3).foregroundStyle(.white).shadow(radius: 3)
                        .accessibilityHidden(true)
                }
            }
            .accessibilityLabel(photo.isSensitive ? "민감한 사진, 흐리게 표시됨" : (photo.video ? "동영상" : "사진"))
            .task(id: photo.id) {
                if photo.isSensitive {
                    image = try? await ServerPhotos.blurred(photo.id)
                } else {
                    image = try? await ServerPhotos.image(photo.id, large: false)
                }
            }
    }
}

/// fullScreenCover(item:) 에 넘기는 시작 위치
struct ViewerStart: Identifiable {
    let id: Int
}
