import Photos
import SwiftUI
import UIKit

/// 스크린샷 · 문서 일괄 삭제 확인 Alert 내용
struct CleanupBatchConfirm: Identifiable {
    let id = UUID()
    let count: Int
    var title: String { "선택한 \(count)장을 삭제할까요?" }
    var message: String { "선택한 \(count)장을 아이폰 ‘최근 삭제된 항목’으로 옮깁니다. 30일 안에 복구할 수 있어요." }
}

private enum CleanupDateFormat {
    /// 연도를 네 자리로 보여 줍니다 (2024.12.25 14:03) — 스크린샷·문서 셀과 크게 보기 캡션 공용
    private static let short: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "yyyy.MM.dd HH:mm"
        return formatter
    }()

    static func text(_ date: Date?) -> String {
        guard let date else { return "날짜 없음" }
        return short.string(from: date)
    }
}

// MARK: - 스크린샷 탭

/// PHAsset.mediaSubtypes(.photoScreenshot) 로 즉시 조회한 스크린샷을 최신순 그리드로 보고 골라서 삭제합니다.
struct ScreenshotCleanupView: View {
    @ObservedObject var model: CleanupModel
    @State private var pending: CleanupBatchConfirm?
    @State private var preview: CleanupPreviewItem?
    private let columns = [GridItem(.adaptive(minimum: 86), spacing: 6)]

    var body: some View {
        content
            .safeAreaInset(edge: .bottom) { deleteBar }
            .alert(item: $pending) { confirm in
                Alert(title: Text(confirm.title), message: Text(confirm.message),
                      primaryButton: .destructive(Text("삭제")) {
                          Task { await model.deleteSelectedScreenshots() }
                      },
                      secondaryButton: .cancel(Text("취소")))
            }
            .fullScreenCover(item: $preview) { item in
                CleanupAssetPreview(item: item)
            }
    }

    @ViewBuilder private var content: some View {
        if model.screenshotAssets.isEmpty {
            emptyState
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    banner
                    header
                    grid
                    footnote
                }
                .padding(.bottom, 12)
            }
            .refreshable { await model.refreshCurrent() }
        }
    }

    private var emptyState: some View {
        ContentUnavailableView {
            Label("스크린샷이 없어요", systemImage: "camera.viewfinder")
        } description: {
            Text("아이폰이 스크린샷으로 분류한 사진이 있으면 여기에 오래된 순으로 바로 보여 줍니다.")
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    @ViewBuilder private var banner: some View {
        if !model.batchMessage.isEmpty {
            Label(model.batchMessage, systemImage: "checkmark.circle")
                .font(.footnote)
                .padding(.horizontal, 16)
                .padding(.top, 4)
        }
        if let error = model.batchError {
            Label(error, systemImage: "exclamationmark.triangle")
                .font(.footnote)
                .foregroundStyle(.orange)
                .padding(.horizontal, 16)
                .padding(.top, 4)
        }
    }

    private var header: some View {
        HStack {
            Text("스크린샷 \(model.screenshotAssets.count)장")
                .font(.subheadline.weight(.semibold))
            Spacer()
            Button {
                model.toggleSelectAllScreenshots()
            } label: {
                Text(verbatim: model.allScreenshotsSelected ? "전체 해제" : "전체 선택")
                    .font(.footnote.weight(.semibold))
            }
            .disabled(model.screenshotAssets.isEmpty)
        }
        .padding(.horizontal, 16)
        .padding(.top, 2)
    }

    private var grid: some View {
        LazyVGrid(columns: columns, spacing: 8) {
            ForEach(model.screenshotAssets, id: \.localIdentifier) { asset in
                ScreenshotCell(asset: asset,
                               selected: model.screenshotSelection.contains(asset.localIdentifier),
                               onTap: { model.toggleScreenshotSelection(asset.localIdentifier) },
                               onPreview: {
                                   preview = CleanupPreviewItem(
                                       id: asset.localIdentifier, asset: asset,
                                       caption: "스크린샷 · \(CleanupDateFormat.text(asset.creationDate))")
                               })
            }
        }
        .padding(.horizontal, 12)
    }

    private var footnote: some View {
        Text("아이폰이 스크린샷으로 분류한 사진만 오래된 순으로 보여 줍니다(서버·네트워크 사용 없음). 사진을 한 번 누르면 선택, 두 번 탭하면 크게 볼 수 있습니다. 삭제한 사진은 ‘최근 삭제된 항목’으로 옮겨져 30일 안에 되돌릴 수 있습니다.")
            .font(.footnote)
            .foregroundStyle(.secondary)
            .padding(.horizontal, 16)
            .padding(.top, 4)
    }

    private var deleteBar: some View {
        CleanupDeleteBar(selectedCount: model.screenshotSelection.count,
                         isWorking: model.isBatchDeleting,
                         onDelete: {
                             guard !model.screenshotSelection.isEmpty else { return }
                             pending = CleanupBatchConfirm(count: model.screenshotSelection.count)
                         })
    }
}

private struct ScreenshotCell: View {
    let asset: PHAsset
    let selected: Bool
    let onTap: () -> Void
    let onPreview: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            PickThumb(asset: asset, selected: selected)
            Text(CleanupDateFormat.text(asset.creationDate))
                .font(.caption2)
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
        }
        .contentShape(Rectangle())
        .cleanupTapOrDoubleTap(onTap: onTap, onDoubleTap: onPreview)
        .contextMenu {
            Button {
                onPreview()
            } label: {
                Label("크게 보기", systemImage: "arrow.up.left.and.arrow.down.right")
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(selected ? "스크린샷 선택됨" : "스크린샷")
        .accessibilityAddTraits(.isButton)
        .accessibilityAction(named: Text("크게 보기")) { onPreview() }
    }
}

// MARK: - 문서 탭

/// 온디바이스 Vision OCR로 문서 기준(글자 10줄·120자 이상, 화면 가운데 넓게 퍼진 높은 신뢰도 글자)을
/// 통과한 사진(서류·영수증·메모)만 점진 스캔해 골라 삭제합니다. 간판·배경 글자는 제외합니다.
struct DocumentCleanupView: View {
    @ObservedObject var model: CleanupModel
    @State private var pending: CleanupBatchConfirm?
    @State private var preview: CleanupPreviewItem?
    private let columns = [GridItem(.adaptive(minimum: 118), spacing: 8)]

    var body: some View {
        content
            .safeAreaInset(edge: .bottom) { deleteBar }
            .alert(item: $pending) { confirm in
                Alert(title: Text(confirm.title), message: Text(confirm.message),
                      primaryButton: .destructive(Text("삭제")) {
                          Task { await model.deleteSelectedDocuments() }
                      },
                      secondaryButton: .cancel(Text("취소")))
            }
            .onChange(of: model.excludeScreenshotsFromDocuments) { _, exclude in
                if !exclude && !model.isDocumentScanning {
                    Task { await model.startDocumentScan() }
                }
            }
            .fullScreenCover(item: $preview) { item in
                CleanupAssetPreview(item: item)
            }
    }

    private var content: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                filterToggle
                scanPanel
                banner
                if model.documentItems.isEmpty {
                    emptyText
                } else {
                    header
                    grid
                }
                footnote
            }
            .padding(.bottom, 12)
        }
        .refreshable { await model.refreshCurrent() }
    }

    private var filterToggle: some View {
        Toggle(isOn: Binding(get: { model.excludeScreenshotsFromDocuments },
                             set: { model.setExcludeScreenshots($0) })) {
            VStack(alignment: .leading, spacing: 2) {
                Text("스크린샷 제외")
                    .font(.subheadline.weight(.semibold))
                Text("스크린샷은 ‘스크린샷’ 탭에서 따로 정리하도록 문서 목록에서 뺍니다. 끄면 스크린샷도 문서로 찾습니다.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .disabled(model.isDocumentScanning)
        .padding(.horizontal, 16)
        .padding(.top, 2)
    }

    @ViewBuilder private var scanPanel: some View {
        VStack(alignment: .leading, spacing: 6) {
            if model.isDocumentScanning {
                ProgressView(value: progressValue)
                HStack(alignment: .center) {
                    Text("글자를 읽는 중… \(model.documentScanned)/\(max(model.documentTotal, 1))")
                        .font(.caption)
                        .monospacedDigit()
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button("중지") { model.stopDocumentScan() }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                }
                Text("문서 \(model.documentItems.count)장 찾음\(skippedCloudText)")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            } else {
                HStack(alignment: .center, spacing: 8) {
                    Text(idleScanText)
                        .font(.caption)
                        .monospacedDigit()
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button {
                        Task { await model.startDocumentScan() }
                    } label: {
                        Text(verbatim: scanButtonTitle)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                }
            }
        }
        .padding(.horizontal, 16)
    }

    private var progressValue: Double {
        guard model.documentTotal > 0 else { return 0 }
        return Double(model.documentScanned) / Double(model.documentTotal)
    }

    private var skippedCloudText: String {
        model.documentSkippedCloud > 0 ? " · iCloud에만 있어 건너뜀 \(model.documentSkippedCloud)장" : ""
    }

    private var scanButtonTitle: String {
        if model.documentScanned > 0 && model.documentScanned < model.documentTotal { return "계속 스캔" }
        return "다시 스캔"
    }

    private var idleScanText: String {
        if model.documentTotal == 0 {
            return model.documentScanCompleted ? "사진이 없어 문서를 찾지 않았습니다" : "스캔 준비 중…"
        }
        if model.documentScanned >= model.documentTotal {
            return "문서 \(model.documentItems.count)장 · 사진 \(model.documentTotal)장 확인"
        }
        return "중지됨 · \(model.documentScanned)/\(model.documentTotal) 확인 · 문서 \(model.documentItems.count)장"
    }

    @ViewBuilder private var banner: some View {
        if !model.batchMessage.isEmpty {
            Label(model.batchMessage, systemImage: "checkmark.circle")
                .font(.footnote)
                .padding(.horizontal, 16)
        }
        if let error = model.batchError {
            Label(error, systemImage: "exclamationmark.triangle")
                .font(.footnote)
                .foregroundStyle(.orange)
                .padding(.horizontal, 16)
        }
    }

    @ViewBuilder private var emptyText: some View {
        if model.isDocumentScanning {
            Text("아직 찾은 문서가 없어요. 스캔이 끝나면 여기에 보여 줍니다.")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .center)
                .padding(.vertical, 24)
        } else if model.documentScanned >= model.documentTotal && model.documentTotal > 0 {
            VStack(spacing: 4) {
                Text("기준에 맞는 문서 사진이 없어요 🎉")
                    .foregroundStyle(.secondary)
                Text("글자 10줄·120자 이상(또는 6줄·200자 이상)이면서 화면 가운데에 넓게 퍼진 글자만 문서로 셉니다.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
            .frame(maxWidth: .infinity, alignment: .center)
            .padding(.horizontal, 24)
            .padding(.vertical, 24)
        } else if model.documentScanned > 0 {
            Text("중지된 곳까지는 문서가 없었어요. ‘계속 스캔’을 누르면 이어서 찾습니다.")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .center)
                .padding(.vertical, 24)
        }
    }

    private var header: some View {
        HStack {
            Text("문서 \(model.documentItems.count)장")
                .font(.subheadline.weight(.semibold))
            Spacer()
            Button {
                model.toggleSelectAllDocuments()
            } label: {
                Text(verbatim: model.allDocumentsSelected ? "전체 해제" : "전체 선택")
                    .font(.footnote.weight(.semibold))
            }
            .disabled(model.documentItems.isEmpty)
        }
        .padding(.horizontal, 16)
        .padding(.top, 2)
    }

    private var grid: some View {
        LazyVGrid(columns: columns, spacing: 10) {
            ForEach(model.documentItems) { item in
                DocumentCell(item: item,
                             selected: model.documentSelection.contains(item.id),
                             onTap: { model.toggleDocumentSelection(item.id) },
                             onPreview: { preview = previewItem(for: item) })
            }
        }
        .padding(.horizontal, 12)
    }

    private func previewItem(for item: CleanupPickItem) -> CleanupPreviewItem {
        let caption = ["문서 · \(CleanupDateFormat.text(item.takenAt)) · \(item.lineCount)줄 \(item.charCount)자",
                       item.preview]
            .filter { !$0.isEmpty }
            .joined(separator: "\n")
        return CleanupPreviewItem(id: item.id, asset: item.asset, caption: caption)
    }

    private var footnote: some View {
        Text("아이폰 안에서 Vision으로 글자를 읽어 서류·영수증·메모 사진을 찾습니다(서버·네트워크 사용 없음). 간판·TV 화면·책 표지 같은 오탐을 줄이려고 글자 10줄·120자 이상(또는 6줄·200자 이상)이면서 인식 신뢰도가 높고 글자 영역이 화면 가운데에 넓게 퍼진 사진만 문서로 셉니다. 오래된 사진부터 보여 주며, 사진을 한 번 누르면 선택, 두 번 탭하면 크게 볼 수 있습니다. 결과는 이 기기에 저장되어 다음에는 새 사진만 다시 읽습니다. iCloud에만 있는 사진은 건너뜁니다.")
            .font(.footnote)
            .foregroundStyle(.secondary)
            .padding(.horizontal, 16)
            .padding(.top, 4)
    }

    private var deleteBar: some View {
        CleanupDeleteBar(selectedCount: model.documentSelection.count,
                         isWorking: model.isBatchDeleting,
                         onDelete: {
                             guard !model.documentSelection.isEmpty else { return }
                             pending = CleanupBatchConfirm(count: model.documentSelection.count)
                         })
    }
}

private struct DocumentCell: View {
    let item: CleanupPickItem
    let selected: Bool
    let onTap: () -> Void
    let onPreview: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            PickThumb(asset: item.asset, selected: selected)
            Text("\(CleanupDateFormat.text(item.takenAt)) · \(item.lineCount)줄 \(item.charCount)자")
                .font(.caption2)
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            Text(item.preview.isEmpty ? "텍스트 미리보기 없음" : item.preview)
                .font(.caption2)
                .foregroundStyle(.primary)
                .lineLimit(1)
                .truncationMode(.tail)
        }
        .contentShape(Rectangle())
        .cleanupTapOrDoubleTap(onTap: onTap, onDoubleTap: onPreview)
        .contextMenu {
            Button {
                onPreview()
            } label: {
                Label("크게 보기", systemImage: "arrow.up.left.and.arrow.down.right")
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(selected ? "문서 사진 선택됨" : "문서 사진")
        .accessibilityAddTraits(.isButton)
        .accessibilityAction(named: Text("크게 보기")) { onPreview() }
    }
}

// MARK: - 공용 썸네일 · 선택 표시 · 삭제 막대

private struct PickThumb: View {
    let asset: PHAsset
    let selected: Bool
    @State private var image: UIImage?

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Color.secondary.opacity(0.15)
                .aspectRatio(1, contentMode: .fit)
                .overlay {
                    if let image {
                        Image(uiImage: image)
                            .resizable()
                            .scaledToFill()
                    } else {
                        Image(systemName: "photo")
                            .foregroundStyle(.secondary)
                    }
                }
                .clipped()
            PickCheck(selected: selected)
                .padding(4)
        }
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .contentShape(RoundedRectangle(cornerRadius: 8))
        .task(id: asset.localIdentifier) {
            image = nil
            for await next in AssetImages.thumbnails(of: asset, pixels: 320) { image = next }
        }
    }
}

private struct PickCheck: View {
    let selected: Bool

    var body: some View {
        ZStack {
            Circle()
                .fill(selected ? Color.accentColor : Color.black.opacity(0.35))
            if selected {
                Image(systemName: "checkmark")
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(.white)
            } else {
                Circle()
                    .strokeBorder(Color.white, lineWidth: 1.5)
            }
        }
        .frame(width: 24, height: 24)
    }
}

private struct CleanupDeleteBar: View {
    let selectedCount: Int
    let isWorking: Bool
    let onDelete: () -> Void

    var body: some View {
        HStack(spacing: 12) {
            Text(selectedCount == 0 ? "사진을 눌러 선택하세요" : "\(selectedCount)장 선택됨")
                .font(.footnote)
                .foregroundStyle(.secondary)
            Spacer(minLength: 8)
            Button(role: .destructive, action: onDelete) {
                if isWorking {
                    HStack(spacing: 6) {
                        ProgressView()
                        Text("삭제 중…")
                    }
                } else {
                    Label("선택한 \(selectedCount)장 삭제", systemImage: "trash")
                }
            }
            .buttonStyle(.borderedProminent)
            .tint(.red)
            .disabled(selectedCount == 0 || isWorking)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(.ultraThinMaterial)
    }
}

// MARK: - 크게 보기 (더블탭 미리보기)

/// 정리 탭 썸네일을 크게 볼 때 넘기는 대상
struct CleanupPreviewItem: Identifiable {
    let id: String
    let asset: PHAsset
    let caption: String
}

/// 썸네일 한 번 탭 = 선택 토글, 두 번 탭 = 크게 보기.
/// ExclusiveGesture라서 두 번 탭이면 한 번 탭(선택)은 실행되지 않습니다.
private struct CleanupTapModifier: ViewModifier {
    let onTap: () -> Void
    let onDoubleTap: () -> Void

    func body(content: Content) -> some View {
        content.gesture(
            ExclusiveGesture(TapGesture(count: 2), TapGesture(count: 1))
                .onEnded { value in
                    switch value {
                    case .first: onDoubleTap()
                    case .second: onTap()
                    }
                }
        )
    }
}

private extension View {
    func cleanupTapOrDoubleTap(onTap: @escaping () -> Void, onDoubleTap: @escaping () -> Void) -> some View {
        modifier(CleanupTapModifier(onTap: onTap, onDoubleTap: onDoubleTap))
    }
}

/// 스크린샷·문서 썸네일을 크게 여는 전체 화면 미리보기.
/// 핀치로 확대(최대 6배)·이동, 두 번 탭으로 확대/원래 크기 전환, 오른쪽 위 닫기 버튼으로 닫습니다.
/// 기기에 있는 원본에서 고화질로 불러오며(iCloud 내려받기 없음) 서버·네트워크를 쓰지 않습니다.
struct CleanupAssetPreview: View {
    let item: CleanupPreviewItem
    @Environment(\.dismiss) private var dismiss
    @State private var image: UIImage?
    @State private var inCloud = false
    @State private var failed = false

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if let image {
                ZoomingImageView(image: image)
                    .ignoresSafeArea()
            } else if failed {
                VStack(spacing: 10) {
                    Image(systemName: inCloud ? "icloud.slash" : "photo.badge.exclamationmark")
                        .font(.largeTitle)
                    Text(inCloud ? "이 사진은 iCloud에만 있어 기기에서 불러올 수 없습니다." : "사진을 불러올 수 없습니다.")
                        .font(.subheadline)
                        .multilineTextAlignment(.center)
                }
                .foregroundStyle(.white.opacity(0.85))
                .padding(.horizontal, 32)
            } else {
                ProgressView()
                    .controlSize(.large)
                    .tint(.white)
            }

            VStack(spacing: 0) {
                HStack {
                    Spacer()
                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.headline.weight(.bold))
                            .foregroundStyle(.white)
                            .frame(width: 40, height: 40)
                            .background(.black.opacity(0.55), in: Circle())
                    }
                    .accessibilityLabel("닫기")
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)

                Spacer()

                if !item.caption.isEmpty {
                    Text(item.caption)
                        .font(.footnote)
                        .foregroundStyle(.white)
                        .multilineTextAlignment(.center)
                        .lineLimit(3)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(.black.opacity(0.55), in: RoundedRectangle(cornerRadius: 12))
                        .padding(.horizontal, 16)
                        .padding(.bottom, 20)
                }
            }
        }
        .task(id: item.id) { await load() }
        .statusBarHidden(true)
    }

    private func load() async {
        image = nil
        failed = false
        inCloud = false
        let loaded = await PreviewImageLoader.load(item.asset)
        image = loaded.image
        inCloud = loaded.inCloud
        failed = loaded.image == nil
    }
}

/// 크게 보기용 고화질 이미지 — 기기에 있는 자산만 불러옵니다(iCloud 내려받기 안 함, 네트워크 0).
private enum PreviewImageLoader {
    static func load(_ asset: PHAsset) async -> (image: UIImage?, inCloud: Bool) {
        await withCheckedContinuation { (continuation: CheckedContinuation<(image: UIImage?, inCloud: Bool), Never>) in
            let options = PHImageRequestOptions()
            options.deliveryMode = .highQualityFormat
            options.resizeMode = .none
            options.isNetworkAccessAllowed = false
            options.isSynchronous = false
            let once = ResumeOnce()
            PHImageManager.default().requestImage(
                for: asset, targetSize: PHImageManagerMaximumSize,
                contentMode: .aspectFit, options: options
            ) { image, info in
                let degraded = info?[PHImageResultIsDegradedKey] as? Bool ?? false
                if degraded { return }
                let inCloud = info?[PHImageResultIsInCloudKey] as? Bool ?? false
                if once.claim() {
                    continuation.resume(returning: (image, inCloud))
                }
            }
        }
    }
}

/// 핀치 확대·이동·두 번 탭 확대를 지원하는 UIKit 스크롤 뷰 래퍼
private struct ZoomingImageView: UIViewRepresentable {
    let image: UIImage

    func makeUIView(context: Context) -> ZoomingScrollView {
        let view = ZoomingScrollView()
        view.display(image)
        return view
    }

    func updateUIView(_ uiView: ZoomingScrollView, context: Context) {
        uiView.display(image)
    }
}

final class ZoomingScrollView: UIScrollView, UIScrollViewDelegate {
    private let imageView = UIImageView()
    private var shownImage: UIImage?

    override init(frame: CGRect) {
        super.init(frame: frame)
        configure()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        configure()
    }

    private func configure() {
        delegate = self
        backgroundColor = .black
        showsVerticalScrollIndicator = false
        showsHorizontalScrollIndicator = false
        contentInsetAdjustmentBehavior = .never
        bouncesZoom = true
        minimumZoomScale = 1
        maximumZoomScale = 6
        imageView.contentMode = .scaleAspectFit
        addSubview(imageView)
        let doubleTap = UITapGestureRecognizer(target: self, action: #selector(handleDoubleTap(_:)))
        doubleTap.numberOfTapsRequired = 2
        addGestureRecognizer(doubleTap)
    }

    /// 같은 이미지면 그대로 두고, 새 이미지면 1배·원위치로 다시 보여 줍니다.
    func display(_ image: UIImage) {
        if shownImage === image { return }
        shownImage = image
        imageView.image = image
        zoomScale = 1
        contentInset = .zero
        contentOffset = .zero
        setNeedsLayout()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        if zoomScale <= 1 {
            imageView.frame = CGRect(origin: .zero, size: bounds.size)
            contentSize = bounds.size
        }
    }

    func viewForZooming(in scrollView: UIScrollView) -> UIView? { imageView }

    func scrollViewDidZoom(_ scrollView: UIScrollView) {
        // 축소된 이미지가 화면보다 작을 때 가운데에 둡니다.
        let insetX = max(0, (bounds.width - contentSize.width) / 2)
        let insetY = max(0, (bounds.height - contentSize.height) / 2)
        contentInset = UIEdgeInsets(top: insetY, left: insetX, bottom: insetY, right: insetX)
    }

    @objc private func handleDoubleTap(_ recognizer: UITapGestureRecognizer) {
        if zoomScale > 1.01 {
            setZoomScale(1, animated: true)
            return
        }
        let point = recognizer.location(in: imageView)
        let scale = min(maximumZoomScale, 2.5)
        let size = CGSize(width: bounds.width / scale, height: bounds.height / scale)
        let rect = CGRect(x: point.x - size.width / 2, y: point.y - size.height / 2,
                          width: size.width, height: size.height)
        zoom(to: rect, animated: true)
    }
}
