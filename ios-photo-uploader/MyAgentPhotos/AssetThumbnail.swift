import Photos
import SwiftUI
import UIKit

/// 보내는 중인 사진 한 줄: 미리보기, 파일 이름, 촬영 날짜
struct UploadingRow: View {
    let assetId: String
    let fileName: String
    @State private var image: UIImage?
    @State private var takenAt: Date?
    @State private var videoLength: String?

    private static let side: CGFloat = 72

    var body: some View {
        HStack(spacing: 12) {
            thumbnail
            VStack(alignment: .leading, spacing: 4) {
                Text(fileName).lineLimit(1).truncationMode(.middle)
                if let takenAt {
                    Text(takenAt, format: .dateTime.year().month().day().hour().minute())
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 0)
            ProgressView()
        }
        .task(id: assetId) { await load() }
    }

    private var thumbnail: some View {
        ZStack(alignment: .bottomTrailing) {
            if let image {
                Image(uiImage: image).resizable().scaledToFill()
                    .frame(width: Self.side, height: Self.side)
            } else {
                Color.secondary.opacity(0.15)
                    .overlay { Image(systemName: "photo").foregroundStyle(.secondary) }
            }
            if let videoLength {
                Text(videoLength).font(.caption2).monospacedDigit().foregroundStyle(.white)
                    .padding(.horizontal, 4).background(.black.opacity(0.6), in: Capsule()).padding(3)
            }
        }
        .frame(width: Self.side, height: Self.side)
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .accessibilityHidden(true)
    }

    private func load() async {
        image = nil
        takenAt = nil
        videoLength = nil
        guard let asset = PHAsset.fetchAssets(withLocalIdentifiers: [assetId], options: nil).firstObject else { return }
        takenAt = asset.creationDate
        if asset.mediaType == .video {
            let seconds = Int(asset.duration.rounded())
            videoLength = String(format: "%d:%02d", seconds / 60, seconds % 60)
        }
        for await next in Self.thumbnails(of: asset) { image = next }
    }

    /// 흐린 미리보기가 먼저, 선명한 것이 뒤에 올 수 있어 여러 장을 차례로 돌려줍니다.
    /// 화면 표시만을 위해 iCloud에서 내려받지는 않습니다 (데이터 사용 방지).
    private static func thumbnails(of asset: PHAsset) -> AsyncStream<UIImage> {
        AsyncStream { continuation in
            let options = PHImageRequestOptions()
            options.deliveryMode = .opportunistic
            options.resizeMode = .fast
            options.isNetworkAccessAllowed = false
            let pixels = side * 3
            let request = PHImageManager.default().requestImage(
                for: asset, targetSize: CGSize(width: pixels, height: pixels), contentMode: .aspectFill, options: options
            ) { image, info in
                if let image { continuation.yield(image) }
                let degraded = info?[PHImageResultIsDegradedKey] as? Bool ?? false
                if !degraded { continuation.finish() }
            }
            continuation.onTermination = { _ in PHImageManager.default().cancelImageRequest(request) }
        }
    }
}
