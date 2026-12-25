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
    private static let short: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "M/d HH:mm"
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
            Text("아이폰이 스크린샷으로 분류한 사진이 있으면 여기에 최신순으로 바로 보여 줍니다.")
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
                               selected: model.screenshotSelection.contains(asset.localIdentifier)) {
                    model.toggleScreenshotSelection(asset.localIdentifier)
                }
            }
        }
        .padding(.horizontal, 12)
    }

    private var footnote: some View {
        Text("아이폰이 스크린샷으로 분류한 사진만 보여 줍니다(서버·네트워크 사용 없음). 삭제한 사진은 ‘최근 삭제된 항목’으로 옮겨져 30일 안에 되돌릴 수 있습니다.")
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

    var body: some View {
        Button(action: onTap) {
            VStack(alignment: .leading, spacing: 3) {
                PickThumb(asset: asset, selected: selected)
                Text(CleanupDateFormat.text(asset.creationDate))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(selected ? "스크린샷 선택됨" : "스크린샷")
    }
}

// MARK: - 문서 탭

/// 온디바이스 Vision OCR로 문서 기준(글자 10줄·120자 이상, 화면 가운데 넓게 퍼진 높은 신뢰도 글자)을
/// 통과한 사진(서류·영수증·메모)만 점진 스캔해 골라 삭제합니다. 간판·배경 글자는 제외합니다.
struct DocumentCleanupView: View {
    @ObservedObject var model: CleanupModel
    @State private var pending: CleanupBatchConfirm?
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
                DocumentCell(item: item, selected: model.documentSelection.contains(item.id)) {
                    model.toggleDocumentSelection(item.id)
                }
            }
        }
        .padding(.horizontal, 12)
    }

    private var footnote: some View {
        Text("아이폰 안에서 Vision으로 글자를 읽어 서류·영수증·메모 사진을 찾습니다(서버·네트워크 사용 없음). 간판·TV 화면·책 표지 같은 오탐을 줄이려고 글자 10줄·120자 이상(또는 6줄·200자 이상)이면서 인식 신뢰도가 높고 글자 영역이 화면 가운데에 넓게 퍼진 사진만 문서로 셉니다. 결과는 이 기기에 저장되어 다음에는 새 사진만 다시 읽습니다. iCloud에만 있는 사진은 건너뜁니다.")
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

    var body: some View {
        Button(action: onTap) {
            VStack(alignment: .leading, spacing: 3) {
                PickThumb(asset: item.asset, selected: selected)
                Text("\(CleanupDateFormat.text(item.takenAt)) · \(item.lineCount)줄 \(item.charCount)자")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Text(item.preview.isEmpty ? "텍스트 미리보기 없음" : item.preview)
                    .font(.caption2)
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(selected ? "문서 사진 선택됨" : "문서 사진")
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
