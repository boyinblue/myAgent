import Photos
import SwiftUI
import UIKit

/// 정리 → 연속 사진에서 ‘GIF’를 누르면 열리는 한 화면짜리 편집기.
/// 미리보기 · 속도 · 넣을 사진과 대표(★) · 원본을 어떻게 할지 · 서버 저장 폴더를 한곳에서 고르고 오른쪽 위 버튼으로 만듭니다.
/// 원본 정리(cleanup_mode)를 고르면 서버 원본은 만들 때 정리함(.photo_trash, 대시보드에서 복원 가능)으로 옮기고,
/// 아이폰 사진은 완료 화면의 🗑 → iOS 확인 창을 거쳐 ‘최근 삭제된 항목’으로 옮깁니다(30일 안에 복구).
struct BurstGIFWizardView: View {
    let group: CleanupGroup
    @ObservedObject var model: CleanupModel
    @Environment(\.dismiss) private var dismiss

    @State private var included: Set<String>
    @State private var keeper: String
    @State private var frameMs = 300
    @State private var customDir = ""
    @State private var frameCache: [String: UIImage] = [:]
    @State private var previewIndex = 0
    @State private var isPlaying = true
    @State private var isCreating = false
    @State private var isCleaning = false
    @State private var errorText: String?
    @State private var result: BurstGIFResult?
    @State private var cleanupMode: BurstGIFCleanupMode = .keepRep
    @State private var cleanupDone = false

    private struct PlaybackKey: Equatable {
        let intervalMs: Int
        let playing: Bool
        let count: Int
    }

    private static let minFrameMs = 100
    private static let maxFrameMs = 1500
    private static let frameStepMs = 50

    init(group: CleanupGroup, keeper: String, model: CleanupModel) {
        self.group = group
        self.model = model
        let allIds = group.assets.map { $0.localIdentifier }
        let startKeeper = allIds.contains(keeper) ? keeper : (allIds.first ?? "")
        _included = State(initialValue: Set(allIds))
        _keeper = State(initialValue: startKeeper)
    }

    // MARK: 계산 값

    private var orderedIncluded: [PHAsset] {
        // GIF 장면 순서는 오래된 촬영 순 — 같은 초로 동률이면 파일명 자연 숫자 비교로 가립니다
        group.assets
            .filter { included.contains($0.localIdentifier) }
            .sorted { CleanupAssetSort.oldestFirst($0, $1) }
    }

    private var frameLabel: String { String(format: "%.2f초", Double(frameMs) / 1000) }

    private var trimmedCustomDir: String {
        customDir.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// 직접 입력한 폴더가 쓸 수 있는 모양인지 (서버가 최종 확인하지만 미리 막아 줍니다). 비우면 대표 사진과 같은 폴더
    private var customDirInvalid: Bool {
        let path = trimmedCustomDir
        if path.hasPrefix("/") || path.hasPrefix("~") { return true }
        return path.split(separator: "/", omittingEmptySubsequences: false).contains { $0 == ".." }
    }

    private var canCreate: Bool {
        orderedIncluded.count >= 2 && included.contains(keeper) && !customDirInvalid
    }

    /// 선택한 정리 모드로 실제 정리될 사진 수 (keep_all 은 0)
    private var cleanupTargetCount: Int {
        switch cleanupMode {
        case .keepAll: return 0
        case .keepRep: return max(orderedIncluded.count - 1, 0)
        case .deleteAll: return orderedIncluded.count
        }
    }

    private var previewImage: UIImage? {
        let list = orderedIncluded
        guard !list.isEmpty else { return nil }
        let index = min(max(previewIndex, 0), list.count - 1)
        return frameCache[list[index].localIdentifier]
    }

    // MARK: 화면

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 20) {
                    previewBox
                    if let result {
                        completion(result)
                    } else {
                        editor
                    }
                    if let errorText {
                        Label(errorText, systemImage: "exclamationmark.triangle")
                            .font(.footnote)
                            .foregroundStyle(.orange)
                    }
                }
                .padding(16)
            }
            .scrollDismissesKeyboard(.interactively)
            .background(Color(.systemGroupedBackground))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button { dismiss() } label: { Image(systemName: "xmark") }
                        .accessibilityLabel("닫기")
                        .disabled(isCreating || isCleaning)
                }
                ToolbarItem(placement: .topBarTrailing) {
                    if isCreating {
                        ProgressView()
                    } else if result == nil {
                        Button("만들기") { Task { await create() } }
                            .disabled(!canCreate)
                    }
                }
            }
            .interactiveDismissDisabled(isCreating || isCleaning)
        }
        .task(id: orderedIncluded.map { $0.localIdentifier }.joined(separator: ",")) {
            await loadPreviewFrames()
        }
    }

    private var editor: some View {
        VStack(spacing: 20) {
            speedRow
            photoGrid
            VStack(spacing: 0) {
                originalsRow
                Divider()
                folderRow
            }
            .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
        }
        .disabled(isCreating)
    }

    private var speedRow: some View {
        HStack(spacing: 12) {
            Image(systemName: "hare").foregroundStyle(.secondary)
            Slider(value: sliderBinding,
                   in: Double(Self.minFrameMs)...Double(Self.maxFrameMs),
                   step: Double(Self.frameStepMs))
                .accessibilityLabel("사진 간격")
                .accessibilityValue(Text(verbatim: frameLabel))
            Image(systemName: "tortoise").foregroundStyle(.secondary)
            Text(verbatim: frameLabel).font(.footnote.monospacedDigit())
        }
    }

    private var sliderBinding: Binding<Double> {
        Binding(get: { Double(frameMs) },
                set: { newValue in
                    let snapped = Int((newValue / Double(Self.frameStepMs)).rounded()) * Self.frameStepMs
                    frameMs = min(Self.maxFrameMs, max(Self.minFrameMs, snapped))
                })
    }

    /// 누르면 대표(★), 오른쪽 위 동그라미로 넣고 빼기
    private var photoGrid: some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: 80), spacing: 6)], spacing: 6) {
            ForEach(group.assets, id: \.localIdentifier) { asset in
                WizardPhotoCell(asset: asset,
                                isIncluded: included.contains(asset.localIdentifier),
                                isKeeper: keeper == asset.localIdentifier,
                                onToggle: { toggleInclude(asset.localIdentifier) },
                                onSelect: { selectKeeper(asset.localIdentifier) })
            }
        }
    }

    /// 만든 뒤 원본을 어떻게 할지 — 지워질 장수를 늘 보여 줍니다
    private var originalsRow: some View {
        HStack {
            Text("원본")
            if cleanupTargetCount > 0 {
                Label("\(cleanupTargetCount)", systemImage: "trash")
                    .font(.footnote)
                    .foregroundStyle(.red)
                    .accessibilityLabel("\(cleanupTargetCount)장 정리")
            }
            Spacer()
            Picker("원본", selection: $cleanupMode) {
                ForEach(BurstGIFCleanupMode.allCases) { Text($0.title).tag($0) }
            }
            .labelsHidden()
        }
        .padding(.leading, 14)
        .padding(.vertical, 5)
    }

    private var folderRow: some View {
        HStack(spacing: 10) {
            Image(systemName: "folder").foregroundStyle(customDirInvalid ? Color.orange : Color.secondary)
            TextField("같은 폴더", text: $customDir)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .submitLabel(.done)
                .foregroundStyle(customDirInvalid ? Color.orange : Color.primary)
                .accessibilityLabel("서버 저장 폴더")
        }
        .padding(14)
    }

    private func toggleInclude(_ id: String) {
        errorText = nil
        if included.contains(id) {
            included.remove(id)
            if keeper == id { keeper = orderedIncluded.first?.localIdentifier ?? id }
        } else {
            included.insert(id)
            if !included.contains(keeper) { keeper = id }
        }
        previewIndex = 0
    }

    private func selectKeeper(_ id: String) {
        errorText = nil
        keeper = id
        included.insert(id)
        previewIndex = 0
    }

    // MARK: 미리보기

    private var previewBox: some View {
        ZStack(alignment: .bottomTrailing) {
            Color.black.opacity(0.9)
            Group {
                if let image = previewImage {
                    Image(uiImage: image).resizable().scaledToFit()
                } else {
                    ProgressView().tint(.white)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            Button {
                isPlaying.toggle()
            } label: {
                Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                    .font(.subheadline.weight(.bold))
                    .foregroundStyle(.white)
                    .frame(width: 36, height: 36)
                    .background(.black.opacity(0.55), in: Circle())
            }
            .padding(10)
            .accessibilityLabel(isPlaying ? "미리보기 일시정지" : "미리보기 재생")
        }
        .frame(height: 300)
        .clipShape(RoundedRectangle(cornerRadius: 16))
        .task(id: PlaybackKey(intervalMs: frameMs, playing: isPlaying, count: orderedIncluded.count)) {
            await playPreview()
        }
    }

    @MainActor
    private func playPreview() async {
        guard isPlaying, orderedIncluded.count > 1 else { return }
        while !Task.isCancelled {
            let nanos = UInt64(max(50, frameMs)) * 1_000_000
            try? await Task.sleep(nanoseconds: nanos)
            if Task.isCancelled { break }
            let count = max(orderedIncluded.count, 1)
            previewIndex = (previewIndex + 1) % count
        }
    }

    @MainActor
    private func loadPreviewFrames() async {
        for asset in orderedIncluded {
            if Task.isCancelled { return }
            let id = asset.localIdentifier
            if frameCache[id] != nil { continue }
            if let image = await CleanupModel.loadImage(for: asset, target: CGSize(width: 640, height: 640)) {
                frameCache[id] = image
            }
        }
    }

    // MARK: 만들기

    @MainActor
    private func create() async {
        guard !isCreating, canCreate else { return }
        isCreating = true
        errorText = nil
        let draft = BurstGIFDraft(group: group, assets: orderedIncluded, keeper: keeper, frameMs: frameMs,
                                  outputDir: trimmedCustomDir.isEmpty ? nil : trimmedCustomDir,
                                  cleanupMode: cleanupMode)
        let outcome = await model.createBurstGIF(draft)
        isCreating = false
        switch outcome {
        case .success(let value):
            result = value
        case .failure(let error):
            errorText = error.errorDescription ?? "GIF를 만들지 못했습니다."
        }
    }

    // MARK: 완료 — 결과와 아이폰 사진 정리

    private func completion(_ outcome: BurstGIFResult) -> some View {
        VStack(spacing: 16) {
            Image(systemName: "checkmark.circle.fill")
                .font(.system(size: 44))
                .foregroundStyle(.green)
                .accessibilityLabel("GIF를 만들었습니다")
            Text(outcome.note)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            if outcome.serverSkippedFiles > 0 {
                Label("서버 원본 \(outcome.serverSkippedFiles)개는 옮기지 못했습니다", systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.orange)
            }
            if !outcome.cleanupAssets.isEmpty {
                if cleanupDone {
                    Label("\(outcome.cleanupAssets.count)장 삭제됨", systemImage: "checkmark.circle")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } else {
                    // 누르면 iOS 가 삭제 확인 창을 띄웁니다
                    Button(role: .destructive) { Task { await cleanup(outcome) } } label: {
                        Group {
                            if isCleaning {
                                ProgressView()
                            } else {
                                Label("아이폰에서 \(outcome.cleanupAssets.count)장 삭제", systemImage: "trash")
                            }
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(.red)
                    .disabled(isCleaning)
                }
            }
        }
    }

    @MainActor
    private func cleanup(_ outcome: BurstGIFResult) async {
        guard !isCleaning else { return }
        isCleaning = true
        errorText = nil
        let ok = await model.cleanupAfterBurstGIF(group: group, keeper: keeper,
                                                  remove: outcome.cleanupAssets, gifNote: outcome.note)
        isCleaning = false
        if ok {
            cleanupDone = true
        } else {
            errorText = model.lastError ?? "사진을 정리하지 못했습니다"
        }
    }
}

/// 사진 한 장 — 누르면 대표 지정, 오른쪽 위 동그라미로 포함/제외
private struct WizardPhotoCell: View {
    let asset: PHAsset
    let isIncluded: Bool
    let isKeeper: Bool
    let onToggle: () -> Void
    let onSelect: () -> Void
    @State private var image: UIImage?

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Button(action: onSelect) {
                ZStack {
                    Color.secondary.opacity(0.15)
                    if let image {
                        Image(uiImage: image)
                            .resizable()
                            .scaledToFill()
                    } else {
                        Image(systemName: "photo")
                            .foregroundStyle(.secondary)
                    }
                }
                .aspectRatio(1, contentMode: .fit)
                .clipped()
            }
            .buttonStyle(.plain)
            .accessibilityLabel(isKeeper ? "대표 사진으로 지정됨" : "대표 사진으로 지정")

            Button(action: onToggle) {
                ZStack {
                    Circle()
                        .fill(isIncluded ? Color.accentColor : Color.black.opacity(0.4))
                    if isIncluded {
                        Image(systemName: "checkmark")
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(.white)
                    } else {
                        Circle()
                            .strokeBorder(Color.white, lineWidth: 1.5)
                    }
                }
                .frame(width: 26, height: 26)
            }
            .buttonStyle(.plain)
            .padding(5)
            .accessibilityLabel(isIncluded ? "GIF에서 빼기" : "GIF에 넣기")
        }
        .overlay(alignment: .bottomTrailing) {
            if isKeeper {
                Image(systemName: "star.fill")
                    .font(.caption)
                    .foregroundStyle(.white)
                    .padding(5)
                    .background(Color.accentColor, in: Circle())
                    .padding(5)
            }
        }
        .overlay {
            if isKeeper {
                RoundedRectangle(cornerRadius: 8)
                    .strokeBorder(Color.accentColor, lineWidth: 3)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .opacity(isIncluded ? 1 : 0.45)
        .task(id: asset.localIdentifier) {
            image = nil
            for await next in AssetImages.thumbnails(of: asset, pixels: 300) { image = next }
        }
    }
}
