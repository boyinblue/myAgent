import Photos
import SwiftUI
import UIKit

/// 정리 → 연속 사진에서 ‘GIF 만들기’를 누르면 열리는 4단계 마법사.
/// 1) 사진·대표 고르기 → 2) 사진 간격·실시간 미리보기 → 3) 저장 위치·원본 정리 → 4) 요약 확인·생성
/// 원본 정리는 3가지 옵션(cleanup_mode)입니다 — 원본 유지(keep_all) · 대표 사진만 남기기(keep_rep, 기본값) · 모두 지우기(delete_all).
/// 마지막에는 확인 Alert 를 거쳐 아이폰 사진을 ‘최근 삭제된 항목’으로 옮깁니다(30일 안에 복구).
struct BurstGIFWizardView: View {
    let group: CleanupGroup
    @ObservedObject var model: CleanupModel
    @Environment(\.dismiss) private var dismiss

    @State private var step = 1
    @State private var included: Set<String>
    @State private var keeper: String
    @State private var frameMs = 300
    @State private var saveMode: SaveMode = .sameFolder
    @State private var customDir = ""
    @State private var frameCache: [String: UIImage] = [:]
    @State private var previewIndex = 0
    @State private var isPlaying = true
    @State private var isCreating = false
    @State private var isCleaning = false
    @State private var errorText: String?
    @State private var result: BurstGIFResult?
    @State private var confirmCleanup = false
    @State private var cleanupMode: BurstGIFCleanupMode = .keepRep
    @State private var cleanupDone = false
    @State private var cleanedCount = 0

    enum SaveMode: String, CaseIterable, Identifiable {
        case sameFolder
        case custom

        var id: String { rawValue }
        var title: String { self == .sameFolder ? "대표 사진과 같은 폴더" : "직접 입력" }
    }

    private struct IntervalPreset {
        let name: String
        let ms: Int
        let label: String
    }

    private struct PlaybackKey: Equatable {
        let intervalMs: Int
        let playing: Bool
        let count: Int
    }

    private static let stepTitles = ["사진·대표", "간격·미리보기", "저장 위치", "요약·생성"]
    private static let minFrameMs = 100
    private static let maxFrameMs = 1500
    private static let frameStepMs = 50
    private static let presets: [IntervalPreset] = [
        IntervalPreset(name: "빠름", ms: 150, label: "0.15초"),
        IntervalPreset(name: "보통", ms: 300, label: "0.30초"),
        IntervalPreset(name: "느림", ms: 600, label: "0.60초"),
    ]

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

    private var keeperAsset: PHAsset? {
        group.assets.first { $0.localIdentifier == keeper }
    }

    private var keeperName: String {
        guard let asset = keeperAsset else { return "대표 없음" }
        let name = CleanupAssetSort.fileName(asset)
        return name.isEmpty ? "대표 사진" : name
    }

    private var frameSeconds: Double { Double(frameMs) / 1000 }

    private var frameLabel: String { String(format: "%.2f초", frameSeconds) }

    private var trimmedCustomDir: String {
        customDir.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// 직접 입력한 상대 경로가 쓸 수 있는 모양인지 (서버가 최종 확인하지만 미리 막아 줍니다)
    private var customDirInvalid: Bool {
        let path = trimmedCustomDir
        if path.isEmpty { return true }
        if path.hasPrefix("/") || path.hasPrefix("~") { return true }
        let parts = path.split(separator: "/", omittingEmptySubsequences: false)
        return parts.contains(where: { $0 == ".." })
    }

    private var outputDir: String? {
        saveMode == .custom ? trimmedCustomDir : nil
    }

    private var canAdvance: Bool {
        switch step {
        case 1: return orderedIncluded.count >= 2 && included.contains(keeper)
        case 2: return orderedIncluded.count >= 2
        case 3: return saveMode == .sameFolder || !customDirInvalid
        case 4: return canCreate
        default: return false
        }
    }

    /// 4단계 ‘GIF 만들기’ 버튼 조건 — 앞 단계에서 고른 사진·대표·저장 위치가 모두 유효해야 합니다.
    private var canCreate: Bool {
        orderedIncluded.count >= 2 && included.contains(keeper) && (saveMode == .sameFolder || !customDirInvalid)
    }

    private var locationSummary: String {
        switch saveMode {
        case .sameFolder: return "대표 사진과 같은 폴더"
        case .custom: return "직접 입력: \(trimmedCustomDir)"
        }
    }

    /// 선택한 정리 모드로 실제 정리될 사진 수 (keep_all 은 0)
    private var cleanupTargetCount: Int {
        switch cleanupMode {
        case .keepAll: return 0
        case .keepRep: return max(orderedIncluded.count - 1, 0)
        case .deleteAll: return orderedIncluded.count
        }
    }

    /// 4단계 요약에 보여 줄 원본 정리 문구 — 선택한 모드와 정리될 사진 수
    private var cleanupSummaryLine: String {
        switch cleanupMode {
        case .keepAll: return "원본 유지 (정리 안 함)"
        case .keepRep: return "대표 사진만 남기기 — 대표 1장만 남고 \(cleanupTargetCount)장 정리"
        case .deleteAll: return "모두 지우기 (GIF만 남김) — \(cleanupTargetCount)장 모두 정리"
        }
    }

    private var stepLocationFootnote: String {
        switch cleanupMode {
        case .keepAll:
            return "GIF는 서버 사진 목록에 저장되고, 아이폰 사진과 서버 원본 모두 그대로 둬요. 서버에서 만들지 못하면 아이폰 안에서 만들어 ‘사진 앱’(사진 보관함)에 GIF로 저장해요."
        case .keepRep:
            return "GIF는 서버 사진 목록에 저장되고, 만든 뒤 서버 원본은 대표 1장만 남기고 정리함(.photo_trash)으로 옮겨요(대시보드에서 복원 가능). 아이폰 사진은 확인을 거쳐 대표 1장만 남기고 ‘최근 삭제된 항목’으로 옮겨요. 서버에서 만들지 못하면 아이폰 안에서 만들어 ‘사진 앱’(사진 보관함)에 GIF로 저장해요."
        case .deleteAll:
            return "GIF는 서버 사진 목록에 저장되고, 만든 뒤 서버 원본과 아이폰 사진 모두(대표 사진 포함)를 정리해요. 서버는 정리함(.photo_trash, 대시보드에서 복원 가능), 아이폰은 ‘최근 삭제된 항목’(30일 안에 복구)으로 옮겨요."
        }
    }

    private var summaryFootnote: String {
        switch cleanupMode {
        case .keepAll:
            return "원본 유지 — GIF를 만든 뒤에도 아이폰 사진과 서버 원본을 그대로 둬요."
        case .keepRep:
            return "GIF를 만든 뒤 서버 원본은 대표 1장만 남기고 정리함(.photo_trash)으로, 아이폰 사진은 확인을 거쳐 대표 1장만 남기고 ‘최근 삭제된 항목’으로 옮겨요(30일 안에 복구)."
        case .deleteAll:
            return "GIF를 만든 뒤 서버 원본은 정리함(.photo_trash)으로, 아이폰 사진은 확인을 거쳐 전부 ‘최근 삭제된 항목’으로 옮겨요. 서버 원본은 대시보드에서 복원할 수 있고, 아이폰 사진은 30일 안에 복구할 수 있어요."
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
            Group {
                if let result {
                    completionView(result)
                } else {
                    wizardContent
                }
            }
            .navigationTitle("GIF 만들기")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("닫기") { dismiss() }
                        .disabled(isCreating || isCleaning)
                }
            }
            .interactiveDismissDisabled(isCreating || isCleaning)
        }
    }

    private var wizardContent: some View {
        VStack(spacing: 0) {
            stepHeader
            Divider()
            ScrollView {
                Group {
                    switch step {
                    case 1: stepPhotos
                    case 2: stepInterval
                    case 3: stepLocation
                    default: stepSummary
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 14)
            }
            .scrollDismissesKeyboard(.interactively)
            Divider()
            bottomBar
        }
        .background(Color(.systemGroupedBackground))
    }

    private var stepHeader: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                ForEach(0..<Self.stepTitles.count, id: \.self) { index in
                    Capsule()
                        .fill(index + 1 <= step ? Color.accentColor : Color.secondary.opacity(0.25))
                        .frame(height: 4)
                }
            }
            HStack(alignment: .firstTextBaseline) {
                Text(verbatim: "\(step)단계 · \(Self.stepTitles[step - 1])")
                    .font(.headline)
                Spacer()
                Text(verbatim: "\(step)/4")
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 10)
        .padding(.bottom, 10)
        .background(Color(.systemBackground))
    }

    private var bottomBar: some View {
        HStack(spacing: 12) {
            if step > 1 {
                Button {
                    errorText = nil
                    withAnimation { step -= 1 }
                } label: {
                    Label("이전", systemImage: "chevron.left")
                }
                .buttonStyle(.bordered)
                .disabled(isCreating)
            }
            Spacer(minLength: 8)
            if step < 4 {
                Button {
                    errorText = nil
                    withAnimation { step += 1 }
                } label: {
                    HStack(spacing: 4) {
                        Text("다음")
                        Image(systemName: "chevron.right")
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(!canAdvance)
            } else {
                Button {
                    Task { await create() }
                } label: {
                    if isCreating {
                        HStack(spacing: 8) {
                            ProgressView()
                            Text("GIF 만드는 중…")
                        }
                    } else {
                        Label("GIF 만들기", systemImage: "wand.and.stars")
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(isCreating || !canCreate)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(.ultraThinMaterial)
    }

    // MARK: 1단계 — 사진·대표 고르기

    private var stepPhotos: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .firstTextBaseline) {
                Text(verbatim: "GIF에 넣을 사진 \(orderedIncluded.count)장 · 대표 1장")
                    .font(.subheadline.weight(.semibold))
                Spacer()
                Button(included.count == group.assets.count ? "전체 빼기" : "전체 넣기") {
                    toggleAll()
                }
                .font(.footnote.weight(.semibold))
            }
            Text("사진을 누르면 대표 사진이 되고, 오른쪽 위 동그라미로 GIF에 넣고 뺄 수 있어요. 대표는 GIF에 꼭 들어갑니다.")
                .font(.footnote)
                .foregroundStyle(.secondary)
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 96), spacing: 8)], spacing: 10) {
                ForEach(group.assets, id: \.localIdentifier) { asset in
                    WizardPhotoCell(asset: asset,
                                    order: orderNumber(for: asset.localIdentifier),
                                    isIncluded: included.contains(asset.localIdentifier),
                                    isKeeper: keeper == asset.localIdentifier,
                                    onToggle: { toggleInclude(asset.localIdentifier) },
                                    onSelect: { selectKeeper(asset.localIdentifier) })
                }
            }
            if orderedIncluded.count < 2 {
                Label("GIF를 만들려면 두 장 이상 포함해야 해요.", systemImage: "exclamationmark.circle")
                    .font(.footnote)
                    .foregroundStyle(.orange)
            }
        }
    }

    private func orderNumber(for id: String) -> Int? {
        guard let index = orderedIncluded.firstIndex(where: { $0.localIdentifier == id }) else { return nil }
        return index + 1
    }

    private func toggleInclude(_ id: String) {
        errorText = nil
        if included.contains(id) {
            included.remove(id)
            if keeper == id { keeper = orderedIncluded.first?.localIdentifier ?? id }
        } else {
            included.insert(id)
        }
        previewIndex = 0
    }

    private func selectKeeper(_ id: String) {
        errorText = nil
        keeper = id
        included.insert(id)
        previewIndex = 0
    }

    private func toggleAll() {
        errorText = nil
        if included.count == group.assets.count {
            included = [keeper]
        } else {
            included = Set(group.assets.map { $0.localIdentifier })
        }
        if !included.contains(keeper) { keeper = orderedIncluded.first?.localIdentifier ?? keeper }
        previewIndex = 0
    }

    // MARK: 2단계 — 사진 간격·실시간 미리보기

    private var stepInterval: some View {
        VStack(alignment: .leading, spacing: 14) {
            previewBox
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .firstTextBaseline) {
                    Text("사진 간격")
                        .font(.subheadline.weight(.semibold))
                    Spacer()
                    Text(verbatim: "\(frameLabel) (\(frameMs) ms)")
                        .font(.subheadline.monospacedDigit().weight(.semibold))
                        .foregroundStyle(Color.accentColor)
                }
                Slider(value: sliderBinding,
                       in: Double(Self.minFrameMs)...Double(Self.maxFrameMs),
                       step: Double(Self.frameStepMs))
                    .accessibilityLabel("사진 간격")
                    .accessibilityValue(Text(verbatim: "\(frameLabel), \(frameMs)밀리초"))
                HStack {
                    Text("0.10초")
                    Spacer()
                    Text("1.50초")
                }
                .font(.caption2)
                .foregroundStyle(.secondary)
            }
            HStack(spacing: 8) {
                ForEach(Self.presets, id: \.ms) { preset in
                    presetButton(preset)
                }
            }
            Text("간격이 짧을수록 빠르게 움직여요. 슬라이더를 움직이면 위 미리보기가 바로 바뀝니다.")
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
        .task(id: orderedIncluded.map { $0.localIdentifier }.joined(separator: ",")) {
            await loadPreviewFrames()
        }
    }

    private var sliderBinding: Binding<Double> {
        Binding(get: { Double(frameMs) },
                set: { newValue in
                    let snapped = Int((newValue / Double(Self.frameStepMs)).rounded()) * Self.frameStepMs
                    frameMs = min(Self.maxFrameMs, max(Self.minFrameMs, snapped))
                })
    }

    private func presetButton(_ preset: IntervalPreset) -> some View {
        let selected = frameMs == preset.ms
        return Button {
            frameMs = preset.ms
            previewIndex = 0
        } label: {
            VStack(spacing: 2) {
                Text(preset.name).font(.footnote.weight(.semibold))
                Text(preset.label).font(.caption2.monospacedDigit())
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 8)
            .background(
                RoundedRectangle(cornerRadius: 8)
                    .fill(selected ? Color.accentColor.opacity(0.15) : Color.clear)
            )
        }
        .buttonStyle(.bordered)
        .tint(selected ? Color.accentColor : Color.secondary)
        .accessibilityLabel("\(preset.name) \(preset.label)")
        .accessibilityAddTraits(selected ? AccessibilityTraits.isSelected : AccessibilityTraits())
    }

    private var previewBox: some View {
        ZStack {
            Color.black.opacity(0.9)
            if let image = previewImage {
                Image(uiImage: image)
                    .resizable()
                    .scaledToFit()
                    .padding(6)
            } else {
                VStack(spacing: 8) {
                    ProgressView().tint(.white)
                    Text("미리보기를 불러오는 중…")
                        .font(.caption)
                        .foregroundStyle(.white.opacity(0.8))
                }
            }
            VStack {
                HStack {
                    Text("미리보기")
                        .font(.caption2.weight(.bold))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(.black.opacity(0.55), in: Capsule())
                    Spacer()
                    Text(verbatim: "\(previewIndex + 1) / \(max(orderedIncluded.count, 1))")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.white)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(.black.opacity(0.55), in: Capsule())
                }
                Spacer()
                HStack {
                    Text(frameLabel)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.white)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(.black.opacity(0.55), in: Capsule())
                    Spacer()
                    Button {
                        isPlaying.toggle()
                    } label: {
                        Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                            .font(.subheadline.weight(.bold))
                            .foregroundStyle(.white)
                            .frame(width: 36, height: 36)
                            .background(.black.opacity(0.55), in: Circle())
                    }
                    .accessibilityLabel(isPlaying ? "미리보기 일시정지" : "미리보기 재생")
                }
            }
            .padding(10)
        }
        .aspectRatio(1, contentMode: .fit)
        .frame(maxWidth: .infinity)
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

    // MARK: 3단계 — 저장 위치

    private var stepLocation: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 8) {
                Text("서버 저장 위치")
                    .font(.subheadline.weight(.semibold))
                VStack(spacing: 0) {
                    locationRow(.sameFolder, detail: "대표 사진이 있는 폴더에 GIF를 저장해요.")
                    Divider()
                    locationRow(.custom, detail: "myAgent 사진 폴더 기준 상대 경로에 저장해요.")
                }
                .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
            }
            if saveMode == .custom {
                VStack(alignment: .leading, spacing: 6) {
                    TextField("상대 폴더 경로 (예: 연속사진/2026-12)", text: $customDir)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .submitLabel(.done)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 10)
                        .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 10))
                    if trimmedCustomDir.isEmpty {
                        Text("폴더 경로를 입력해 주세요.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else if customDirInvalid {
                        Text("사진 폴더 기준 상대 경로만 쓸 수 있어요. 맨 앞의 / 나 .. 는 허용되지 않아요.")
                            .font(.caption)
                            .foregroundStyle(.orange)
                    } else {
                        Text(verbatim: "‘\(trimmedCustomDir)’ 폴더에 저장해요.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }
            VStack(alignment: .leading, spacing: 8) {
                Text("원본 정리")
                    .font(.subheadline.weight(.semibold))
                VStack(spacing: 0) {
                    ForEach(Array(BurstGIFCleanupMode.allCases), id: \.self) { mode in
                        if mode != .keepAll { Divider() }
                        cleanupModeRow(mode)
                    }
                }
                .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
                if cleanupMode == .deleteAll {
                    Label("대표 사진까지 모두 정리함(.photo_trash)으로 옮깁니다 (대시보드에서 복원 가능)", systemImage: "exclamationmark.triangle")
                        .font(.caption)
                        .foregroundStyle(.orange)
                }
            }
            Label {
                Text(stepLocationFootnote)
            } icon: {
                Image(systemName: "info.circle")
            }
            .font(.footnote)
            .foregroundStyle(.secondary)
        }
    }

    private func cleanupModeRow(_ mode: BurstGIFCleanupMode) -> some View {
        let selected = cleanupMode == mode
        return Button {
            errorText = nil
            cleanupMode = mode
        } label: {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(selected ? Color.accentColor : Color.secondary)
                    .font(.body)
                VStack(alignment: .leading, spacing: 2) {
                    Text(mode.title)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(.primary)
                    Text(mode.detail)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? AccessibilityTraits.isSelected : AccessibilityTraits())
    }

    private func locationRow(_ mode: SaveMode, detail: String) -> some View {
        let selected = saveMode == mode
        return Button {
            errorText = nil
            saveMode = mode
        } label: {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(selected ? Color.accentColor : Color.secondary)
                    .font(.body)
                VStack(alignment: .leading, spacing: 2) {
                    Text(mode.title)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(.primary)
                    Text(detail)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? AccessibilityTraits.isSelected : AccessibilityTraits())
    }

    // MARK: 4단계 — 요약 확인·생성

    private var stepSummary: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(spacing: 0) {
                summaryRow("포함", "\(orderedIncluded.count)장 (전체 \(group.assets.count)장 중)")
                Divider()
                summaryRow("대표 사진", keeperName)
                Divider()
                summaryRow("사진 간격", "\(frameLabel) · \(frameMs) ms (한 바퀴 약 \(roundTripLabel)초)")
                Divider()
                summaryRow("저장 위치", locationSummary)
                Divider()
                summaryRow("원본 정리", cleanupSummaryLine)
            }
            .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
            Label(summaryFootnote, systemImage: "checkmark.shield")
                .font(.footnote)
                .foregroundStyle(.secondary)
            if let errorText {
                Label(errorText, systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.orange)
            }
        }
    }

    private var roundTripLabel: String {
        String(format: "%.1f", Double(orderedIncluded.count) * frameSeconds)
    }

    private func summaryRow(_ title: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text(title)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .frame(width: 68, alignment: .leading)
            Text(value)
                .font(.subheadline.weight(.medium))
                .multilineTextAlignment(.leading)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
    }

    @MainActor
    private func create() async {
        guard !isCreating else { return }
        isCreating = true
        errorText = nil
        let draft = BurstGIFDraft(group: group, assets: orderedIncluded, keeper: keeper,
                                  frameMs: frameMs, outputDir: outputDir, cleanupMode: cleanupMode)
        let outcome = await model.createBurstGIF(draft)
        isCreating = false
        switch outcome {
        case .success(let value):
            result = value
        case .failure(let error):
            errorText = error.errorDescription ?? "GIF를 만들지 못했습니다."
        }
    }

    // MARK: 완료 — 생성 결과 + 확인 후 아이폰 사진 정리

    private func completionView(_ outcome: BurstGIFResult) -> some View {
        ScrollView {
            VStack(spacing: 18) {
                Image(systemName: "checkmark.circle.fill")
                    .font(.system(size: 56))
                    .foregroundStyle(.green)
                Text("GIF를 만들었어요")
                    .font(.title3.weight(.bold))
                Text(outcome.note)
                    .font(.subheadline)
                    .multilineTextAlignment(.center)
                    .foregroundStyle(.secondary)
                VStack(spacing: 0) {
                    summaryRow("포함", "\(orderedIncluded.count)장")
                    Divider()
                    summaryRow("대표 사진", keeperName)
                    Divider()
                    summaryRow("사진 간격", "\(frameLabel) · \(frameMs) ms")
                    Divider()
                    summaryRow("저장 위치", outcome.usedServer ? locationSummary : "아이폰 사진 보관함(사진 앱)")
                    Divider()
                    summaryRow("원본 정리", outcome.cleanupMode.title)
                }
                .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))

                if let serverLine = serverCleanupLine(outcome) {
                    Label(serverLine, systemImage: "trash")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(14)
                        .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
                }

                if !outcome.cleanupAssets.isEmpty {
                    VStack(alignment: .leading, spacing: 10) {
                        Text("아이폰 사진 정리")
                            .font(.subheadline.weight(.semibold))
                        if cleanupDone {
                            Label("\(cleanedCount)장을 ‘최근 삭제된 항목’으로 옮겼습니다. 30일 안에 복구할 수 있어요.", systemImage: "checkmark.circle")
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                        } else {
                            Text(iphoneCleanupMessage(outcome))
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                            Button(role: .destructive) {
                                confirmCleanup = true
                            } label: {
                                if isCleaning {
                                    HStack(spacing: 6) {
                                        ProgressView()
                                        Text("정리 중…")
                                    }
                                } else {
                                    Label(iphoneCleanupButtonTitle(outcome), systemImage: "trash")
                                }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.red)
                            .disabled(isCleaning)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(14)
                    .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
                } else if outcome.cleanupMode == .keepAll {
                    Label("원본 유지 — 아이폰 사진은 정리하지 않았습니다.", systemImage: "checkmark.shield")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(14)
                        .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 12))
                }
                if let errorText {
                    Label(errorText, systemImage: "exclamationmark.triangle")
                        .font(.footnote)
                        .foregroundStyle(.orange)
                }
                Button("닫기") { dismiss() }
                    .buttonStyle(.bordered)
                    .disabled(isCleaning)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 20)
        }
        .frame(maxWidth: .infinity)
        .background(Color(.systemGroupedBackground))
        .alert("아이폰 사진을 정리할까요?", isPresented: $confirmCleanup) {
            Button("정리하기", role: .destructive) {
                Task { await cleanup(outcome) }
            }
            Button("취소", role: .cancel) {}
        } message: {
            Text(cleanupAlertMessage(outcome))
        }
    }

    /// 완료 화면에 보여 줄 서버 원본 정리 결과 — 실제로 정리함(.photo_trash)으로 옮긴 파일 수
    private func serverCleanupLine(_ outcome: BurstGIFResult) -> String? {
        switch outcome.cleanupMode {
        case .keepAll:
            return outcome.usedServer ? "원본 유지 — 서버 원본 사진도 그대로 남겨 두었습니다." : nil
        case .keepRep, .deleteAll:
            guard outcome.usedServer else {
                return "서버 GIF를 만들지 않아 서버 원본 사진은 그대로 남아 있어요."
            }
            let moved = outcome.serverMovedFiles ?? 0
            var text = "서버 원본 \(moved)개 파일을 정리함(.photo_trash)으로 옮겼습니다."
            if outcome.serverSkippedFiles > 0 {
                text += " 옮기지 못한 파일 \(outcome.serverSkippedFiles)개는 그대로 남아 있어요."
            }
            return text
        }
    }

    private func iphoneCleanupMessage(_ outcome: BurstGIFResult) -> String {
        switch outcome.cleanupMode {
        case .deleteAll:
            return "GIF에 넣은 \(orderedIncluded.count)장 모두(대표 사진 포함)를 ‘최근 삭제된 항목’으로 옮길까요? 30일 안에 복구할 수 있어요."
        case .keepRep, .keepAll:
            return "GIF에 넣은 \(orderedIncluded.count)장 중 대표 1장만 남기고 \(outcome.cleanupAssets.count)장을 ‘최근 삭제된 항목’으로 옮길까요? 30일 안에 복구할 수 있어요."
        }
    }

    private func iphoneCleanupButtonTitle(_ outcome: BurstGIFResult) -> String {
        switch outcome.cleanupMode {
        case .deleteAll:
            return "\(outcome.cleanupAssets.count)장 모두 정리…"
        case .keepRep, .keepAll:
            return "대표 1장만 남기고 \(outcome.cleanupAssets.count)장 정리…"
        }
    }

    private func cleanupAlertMessage(_ outcome: BurstGIFResult) -> String {
        switch outcome.cleanupMode {
        case .deleteAll:
            return "대표 사진을 포함한 \(outcome.cleanupAssets.count)장을 ‘최근 삭제된 항목’으로 옮깁니다. 30일 안에 복구할 수 있어요."
        case .keepRep, .keepAll:
            return "대표 1장만 남기고 \(outcome.cleanupAssets.count)장을 ‘최근 삭제된 항목’으로 옮깁니다. 30일 안에 복구할 수 있어요."
        }
    }

    @MainActor
    private func cleanup(_ outcome: BurstGIFResult) async {
        guard !isCleaning else { return }
        isCleaning = true
        errorText = nil
        let targets = outcome.cleanupAssets
        let ok = await model.cleanupAfterBurstGIF(group: group, keeper: keeper,
                                                  remove: targets, gifNote: outcome.note)
        isCleaning = false
        if ok {
            cleanedCount = targets.count
            cleanupDone = true
        } else {
            errorText = model.lastError ?? "사진을 정리하지 못했습니다. GIF는 만들어졌어요."
        }
    }
}

/// 마법사 1단계 사진 한 장 — 누르면 대표 지정, 오른쪽 위 동그라미로 포함/제외
private struct WizardPhotoCell: View {
    let asset: PHAsset
    let order: Int?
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
        .overlay(alignment: .bottomLeading) {
            if let order {
                Text(verbatim: "\(order)")
                    .font(.caption2.weight(.bold).monospacedDigit())
                    .foregroundStyle(.white)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(.black.opacity(0.6), in: Capsule())
                    .padding(5)
            }
        }
        .overlay(alignment: .bottomTrailing) {
            if isKeeper {
                Text("대표")
                    .font(.caption2.bold())
                    .foregroundStyle(.white)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(Color.accentColor, in: Capsule())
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
