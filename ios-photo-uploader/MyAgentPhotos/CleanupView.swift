import Foundation
import ImageIO
import Photos
import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// 정리 화면의 묶음 하나 (완전 중복 · 비슷한 사진 · 연속 사진)
struct CleanupGroup: Identifiable {
    enum Kind { case duplicate, similar, burst }
    let id: String
    let kind: Kind
    let assets: [PHAsset]        // burst 는 촬영 순서(오래된 것부터)
    let title: String
    let source: String
    let subtitle: String
    let keeperDefault: String?   // 서버가 추천한 대표 asset_id (없으면 해상도로 고름)
    var serverPhotoIds: [String: Int] = [:]   // 서버 사진 id (asset_id → photo_id). 서버가 알려 준 사진만 들어 있음
}

/// 실행 전 확인 Alert 에 담을 내용
struct CleanupConfirm: Identifiable {
    let id = UUID()
    let group: CleanupGroup
    let title: String
    let message: String
    let button: String
    /// true 면 남기는 사진 없이 묶음 전체를 삭제합니다 (`모두 정리`)
    var removesAll = false
}

/// GIF 마법사 3단계 — GIF를 만든 뒤 원본 사진을 어떻게 정리할지 (`cleanup_mode`)
/// 서버 원본은 정리함(.photo_trash, 대시보드에서 복원 가능), 아이폰 사진은 ‘최근 삭제된 항목’(30일 안에 복구)으로 옮깁니다.
enum BurstGIFCleanupMode: String, CaseIterable, Identifiable {
    case keepAll = "keep_all"
    case keepRep = "keep_rep"
    case deleteAll = "delete_all"

    var id: String { rawValue }

    var title: String {
        switch self {
        case .keepAll: return "원본 유지"
        case .keepRep: return "대표 사진만 남기기"
        case .deleteAll: return "모두 지우기 (GIF만 남김)"
        }
    }

    var detail: String {
        switch self {
        case .keepAll: return "아이폰 사진과 서버 원본을 그대로 둬요."
        case .keepRep: return "대표 사진 1장만 남기고 나머지를 정리해요."
        case .deleteAll: return "대표 사진까지 모두 정리해 GIF만 남겨요."
        }
    }

    /// 구버전 서버가 읽는 하위 호환 `cleanup` 불리언 (keep_all 만 false)
    var legacyCleanupFlag: Bool { self != .keepAll }
}

/// GIF 마법사(4단계)에서 고른 값
struct BurstGIFDraft {
    let group: CleanupGroup
    let assets: [PHAsset]     // GIF에 넣을 사진(촬영 순서)
    let keeper: String        // 대표 asset_id (GIF에 반드시 포함)
    let frameMs: Int          // 사진 간격(ms)
    let outputDir: String?    // 서버 저장 위치(사진 폴더 기준 상대 경로). nil 이면 대표 사진과 같은 폴더
    let cleanupMode: BurstGIFCleanupMode   // 만든 뒤 원본 정리 방식 (기본 keep_rep)
}

/// 서버 POST /api/phone/bursts/gif 응답에서 앱이 쓰는 값
struct BurstGIFServerResult {
    let path: String
    let moved: Int?      // 서버 원본을 정리함(.photo_trash)으로 옮긴 파일 수 (응답 `moved`)
    let skipped: Int     // 옮기지 못한 파일 수 (응답 `skipped` 길이)
}

/// GIF 생성 결과 — 결과 문구 · 서버 저장 여부 · 아이폰에서 정리할 사진 · 선택한 정리 모드 · 서버 정리 결과
struct BurstGIFResult {
    let note: String
    let usedServer: Bool
    let cleanupAssets: [PHAsset]      // 아이폰에서 ‘최근 삭제된 항목’으로 옮길 사진 (keep_all 이면 비어 있음)
    let cleanupMode: BurstGIFCleanupMode
    let serverMovedFiles: Int?        // 서버가 정리함으로 옮긴 파일 수 (서버 미사용이면 nil)
    let serverSkippedFiles: Int
}

struct CleanupError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

/// 서버(GET /api/phone/cleanup/groups)가 돌려준 중복·유사 묶음 (asset_id 기준)
struct ServerCleanupGroups {
    struct Duplicate {
        let assetIds: [String]
        let recommended: String?
        let detail: String
    }
    struct Similar {
        let assetIds: [String]
        let bestAssetId: String?
        let detail: String
    }
    var duplicates: [Duplicate] = []
    var similar: [Similar] = []
    /// asset_id → 서버 사진(photo_id). GIF 마법사가 keep_id 로 보낼 수 있게 모아 둡니다.
    var assetPhotoIds: [String: Int] = [:]
}

// MARK: - 서버 API (기기 토큰 Bearer · 집 LAN → 외부 ngrok 자동 전환)

@MainActor
enum CleanupAPI {
    struct APIError: LocalizedError {
        let message: String
        let code: String?
        var errorDescription: String? { message }
    }

    private static func resolveEndpoint(_ routes: APIRoutes) async -> APIEndpoint? {
        let local = routes.localURL.map { routes.endpoint($0, external: false) }
        let external = routes.externalURL.map { routes.endpoint($0, external: true) }
        if let local, await probe(local) { return local }
        if let external { return external }
        return local
    }

    /// /api/phone/ping 으로 닿는지만 봅니다 (2.5초, 토큰·ngrok 헤더 동일)
    private static func probe(_ endpoint: APIEndpoint) async -> Bool {
        var req = URLRequest(url: endpoint.serverURL.appendingPathComponent("api/phone/ping"))
        req.httpMethod = "GET"
        req.timeoutInterval = 2.5
        req.cachePolicy = .reloadIgnoringLocalCacheData
        applyAuth(&req, endpoint)
        do {
            let (_, response) = try await URLSession.lanTrust.data(for: req)
            return response is HTTPURLResponse
        } catch {
            return false
        }
    }

    private static func applyAuth(_ req: inout URLRequest, _ endpoint: APIEndpoint) {
        req.setValue("Bearer \(endpoint.token)", forHTTPHeaderField: "Authorization")
        if endpoint.isExternal { req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
    }

    private static func send(_ endpoint: APIEndpoint, url: URL, method: String, body: [String: Any]?) async throws -> [String: Any] {
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 90     // 서버가 pHash 쌍을 처음 계산할 때 오래 걸릴 수 있음
        applyAuth(&req, endpoint)
        if let body {
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await URLSession.lanTrust.data(for: req)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        guard status == 200 else {
            throw APIError(message: json["error"] as? String ?? "HTTP \(status)", code: json["error_code"] as? String)
        }
        return json
    }

    /// 이 기기가 올린 사진을 서버 사진 인덱스와 맞춘 중복·유사 묶음. 실패하면 nil (기기 후보만 보여 줌).
    static func fetchGroups(deviceId: String) async -> ServerCleanupGroups? {
        guard let routes = AppSettings.shared.apiRoutes, routes.hasAnyURL,
              let endpoint = await resolveEndpoint(routes),
              var comps = URLComponents(url: endpoint.serverURL.appendingPathComponent("api/phone/cleanup/groups"),
                                        resolvingAgainstBaseURL: false) else { return nil }
        comps.queryItems = [URLQueryItem(name: "device_id", value: deviceId),
                            URLQueryItem(name: "max_distance", value: "6")]
        guard let url = comps.url else { return nil }
        do {
            let json = try await send(endpoint, url: url, method: "GET", body: nil)
            var out = ServerCleanupGroups()
            for item in json["duplicates"] as? [[String: Any]] ?? [] {
                let ids = item["asset_ids"] as? [String] ?? []
                let name = item["file_name"] as? String ?? ""
                let created = prettyDate(item["created_at"] as? String)
                let detail = [name, created].filter { !$0.isEmpty }.joined(separator: " · ")
                out.duplicates.append(.init(assetIds: ids, recommended: item["recommended_asset_id"] as? String,
                                            detail: detail))
            }
            for item in json["similar"] as? [[String: Any]] ?? [] {
                let ids = item["asset_ids"] as? [String] ?? []
                out.similar.append(.init(assetIds: ids, bestAssetId: item["best_asset_id"] as? String, detail: ""))
            }
            // 사진 id — 중복 묶음은 photo_id 하나, 비슷한 묶음·연속 묶음(서버가 보내 줄 때)은 photos[].id
            let dupItems = json["duplicates"] as? [[String: Any]] ?? []
            let simItems = json["similar"] as? [[String: Any]] ?? []
            let burstItems = json["bursts"] as? [[String: Any]] ?? []
            for item in dupItems + simItems + burstItems {
                let ids = item["asset_ids"] as? [String] ?? []
                if let pid = item["photo_id"] as? Int {
                    for id in ids { out.assetPhotoIds[id] = pid }
                }
                for photo in item["photos"] as? [[String: Any]] ?? [] {
                    let pid = (photo["id"] as? Int) ?? (photo["photo_id"] as? Int)
                    guard let pid else { continue }
                    for id in photo["asset_ids"] as? [String] ?? [] { out.assetPhotoIds[id] = pid }
                }
            }
            return out
        } catch {
            return nil
        }
    }

    /// 서버에 GIF 움짤을 만듭니다 (POST /api/phone/bursts/gif). 성공하면 저장된 경로를 돌려줍니다.
    /// frameMs(사진 간격)·keepId(서버 사진 id)·outputDir(미디어 폴더 기준 상대 경로)는 선택 파라미터라
    /// 구버전 서버가 무시해도 기존 방식(delay_ms·대표 사진과 같은 폴더)으로 동작합니다.
    static func createBurstGIF(deviceId: String, assetIds: [String], keepAssetId: String,
                               frameMs: Int? = nil, keepId: Int? = nil,
                               outputDir: String? = nil,
                               cleanupMode: BurstGIFCleanupMode) async -> Result<BurstGIFServerResult, APIError> {
        guard let routes = AppSettings.shared.apiRoutes, routes.hasAnyURL,
              let endpoint = await resolveEndpoint(routes) else {
            return .failure(APIError(message: "서버 설정이 없습니다", code: "no_config"))
        }
        let url = endpoint.serverURL.appendingPathComponent("api/phone/bursts/gif")
        var body: [String: Any] = ["device_id": deviceId, "asset_ids": assetIds, "keep_asset_id": keepAssetId,
                                   "max_distance": 6, "max_gap": 30, "size": 800, "delay_ms": 300]
        // 원본 정리 3가지 옵션 — 새 서버는 cleanup_mode 를, 구버전 서버는 cleanup 불리언을 읽습니다
        body["cleanup_mode"] = cleanupMode.rawValue
        body["cleanup"] = cleanupMode.legacyCleanupFlag
        if let frameMs {
            let ms = min(2000, max(80, frameMs))
            body["frame_ms"] = ms
            body["duration_ms"] = ms
            // 구버전 서버는 delay_ms 를 150/300/600 만 받습니다 — 가장 가까운 값으로 보내고, 새 서버는 frame_ms 를 씁니다
            let legacy = [150, 300, 600].min { abs($0 - ms) < abs($1 - ms) } ?? 300
            body["delay_ms"] = legacy
        }
        if let keepId { body["keep_id"] = keepId }
        if let outputDir {
            let path = outputDir.trimmingCharacters(in: .whitespacesAndNewlines)
            if !path.isEmpty { body["output_dir"] = path }
        }
        do {
            let json = try await send(endpoint, url: url, method: "POST", body: body)
            let skipped = (json["skipped"] as? [Any])?.count ?? 0
            return .success(BurstGIFServerResult(path: json["path"] as? String ?? "",
                                                 moved: json["moved"] as? Int,
                                                 skipped: skipped))
        } catch let error as APIError {
            return .failure(error)
        } catch {
            return .failure(APIError(message: error.localizedDescription, code: "network"))
        }
    }

    private static func prettyDate(_ raw: String?) -> String {
        guard let raw, raw.count >= 16 else { return "" }
        return String(raw.prefix(16)).replacingOccurrences(of: "T", with: " ")
    }
}

// MARK: - 화면 상태 · 스캔 · 정리 동작

@MainActor
final class CleanupModel: ObservableObject {
    enum Segment: String, CaseIterable, Identifiable {
        case duplicates = "중복·유사"
        case bursts = "연속 사진"
        case screenshots = "스크린샷"
        case documents = "문서"
        var id: String { rawValue }
        var isPicker: Bool { self == .screenshots || self == .documents }
    }

    @Published var segment: Segment = .duplicates
    @Published var isScanning = false
    @Published var workingGroupId: String?
    @Published var progressText = ""
    @Published var message = ""
    @Published var lastError: String?
    @Published var groups: [CleanupGroup] = []
    @Published var keepers: [String: String] = [:]

    // MARK: 스크린샷 · 문서 — 기기 안에서만 찾기 (서버·네트워크 사용 없음)
    @Published var screenshotAssets: [PHAsset] = []
    @Published var screenshotSelection: Set<String> = []
    @Published var documentItems: [CleanupPickItem] = []
    @Published var documentSelection: Set<String> = []
    @Published var isDocumentScanning = false
    @Published var documentScanned = 0
    @Published var documentTotal = 0
    @Published var documentScanCompleted = false
    @Published var documentSkippedCloud = 0
    @Published var excludeScreenshotsFromDocuments: Bool =
        UserDefaults.standard.object(forKey: "cleanup.documents.excludeScreenshots") as? Bool ?? true
    @Published var isBatchDeleting = false
    @Published var batchMessage = ""
    @Published var batchError: String?

    private var scanned = false
    private var screenshotLoaded = false
    private var documentStopRequested = false
    private var documentHitById: [String: CleanupPickItem] = [:]
    private var deletedAssetIds = Set<String>()
    private var ocrCache: [String: DocumentOCRRecord] = [:]
    private var ocrCacheLoaded = false
    private nonisolated static let burstGap: TimeInterval = 2.0
    private nonisolated static let maxGIF = 60

    var duplicateGroups: [CleanupGroup] { groups.filter { $0.kind != .burst } }
    /// 연속 사진 묶음 — 장수가 많은 순서(동수면 최신 촬영 순)로 보여 줍니다.
    var burstGroups: [CleanupGroup] {
        groups.filter { $0.kind == .burst }.sorted { lhs, rhs in
            if lhs.assets.count != rhs.assets.count { return lhs.assets.count > rhs.assets.count }
            return Self.newestGroupFirst(lhs, rhs)
        }
    }

    /// 묶음 정렬(최신 순) — 촬영 시각이 같은 초로 동률이면 최신 사진의 파일명을 자연 숫자 비교(최신 순)로 가리고,
    /// 파일명이 없으면 기존처럼 묶음 id 순으로 폴백합니다.
    private nonisolated static func newestGroupFirst(_ lhs: CleanupGroup, _ rhs: CleanupGroup) -> Bool {
        let ld = lhs.assets.compactMap { $0.creationDate }.max() ?? .distantPast
        let rd = rhs.assets.compactMap { $0.creationDate }.max() ?? .distantPast
        if ld != rd { return ld > rd }
        if let la = CleanupAssetSort.latestAsset(in: lhs.assets),
           let ra = CleanupAssetSort.latestAsset(in: rhs.assets) {
            let order = CleanupAssetSort.compareFileNames(la, ra, newestFirst: true)
            if order != .orderedSame { return order == .orderedAscending }
        }
        return lhs.id < rhs.id
    }

    var allScreenshotsSelected: Bool {
        !screenshotAssets.isEmpty && screenshotAssets.allSatisfy { screenshotSelection.contains($0.localIdentifier) }
    }

    var allDocumentsSelected: Bool {
        !documentItems.isEmpty && documentItems.allSatisfy { documentSelection.contains($0.id) }
    }

    func scanIfNeeded() async {
        guard !scanned else { return }
        await scan()
    }

    // MARK: 스캔

    struct Snap {
        let asset: PHAsset
        let date: Date?
        let width: Int
        let height: Int
        let burstId: String?
        let order: Int
    }

    func scan() async {
        guard !isScanning, Uploader.shared.isAuthorized else { return }
        isScanning = true
        lastError = nil
        progressText = "사진 보관함을 살펴보는 중…"
        defer {
            isScanning = false
            progressText = ""
        }

        progressText = "서버 분석 결과를 확인하는 중…"
        let hadServerConfig = AppSettings.shared.apiRoutes != nil
        let server = await CleanupAPI.fetchGroups(deviceId: AppSettings.shared.deviceId)
        if server == nil && hadServerConfig {
            lastError = "서버 분석 결과를 불러오지 못했습니다. 기기에서 찾은 후보만 보여 드려요."
        }
        progressText = "사진 보관함을 살펴보는 중…"
        // 사진 보관함 전체 열거·묶음 만들기는 사진이 많으면 오래 걸려 화면을 막으므로 메인 스레드 밖에서 합니다
        let computed = await Task.detached(priority: .userInitiated) { () -> [CleanupGroup] in
            let snaps = CleanupModel.loadSnaps()
            let bursts = CleanupModel.buildBurstGroups(from: snaps, assetPhotoIds: server?.assetPhotoIds ?? [:])
            let duplicates = CleanupModel.buildDuplicateGroups(from: snaps, server: server)
            // 최신 촬영 순 — 같은 초로 동률이면 최신 사진의 파일명(자연 숫자 비교)으로 가립니다
            return (duplicates + bursts).sorted { CleanupModel.newestGroupFirst($0, $1) }
        }.value
        let all = computed
        groups = all
        var next: [String: String] = [:]
        for group in all {
            if let chosen = keepers[group.id], group.assets.contains(where: { $0.localIdentifier == chosen }) {
                next[group.id] = chosen
            } else {
                next[group.id] = defaultKeeper(for: group)
            }
        }
        keepers = next
        scanned = true
    }

    nonisolated static func loadSnaps() -> [Snap] {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: true)]
        options.predicate = NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)
        let result = PHAsset.fetchAssets(with: options)
        var snaps: [Snap] = []
        snaps.reserveCapacity(result.count)
        result.enumerateObjects { asset, index, _ in
            snaps.append(Snap(asset: asset, date: asset.creationDate, width: asset.pixelWidth,
                              height: asset.pixelHeight, burstId: asset.burstIdentifier, order: index))
        }
        return snaps
    }

    nonisolated static func snapOrder(_ a: Snap, _ b: Snap) -> Bool {
        let da = a.date ?? .distantPast
        let db = b.date ?? .distantPast
        if da != db { return da < db }
        // 같은 초로 동률이면 파일명 자연 숫자 비교(오래된 순) → 파일명이 없으면 localIdentifier 순
        let byName = CleanupAssetSort.compareFileNames(a.asset, b.asset, newestFirst: false)
        if byName != .orderedSame { return byName == .orderedAscending }
        return a.asset.localIdentifier < b.asset.localIdentifier
    }

    /// 긴 연속 촬영은 GIF 최대 장수(60장)마다 나눕니다
    nonisolated static func chunked(_ list: [Snap]) -> [[Snap]] {
        var out: [[Snap]] = []
        var start = 0
        while start < list.count {
            let end = min(start + maxGIF, list.count)
            let part = Array(list[start..<end])
            if part.count >= 2 { out.append(part) }
            start = end
        }
        return out
    }

    /// 연속 사진 묶음 — 같은 burstIdentifier 또는 2초 이내 · 같은 화소 크기로 이어진 촬영
    /// 이미 GIF 로 변환된 파일(`CleanupAssetSort.isGIF`)은 묶음에서 뺍니다.
    nonisolated static func buildBurstGroups(from snaps: [Snap], assetPhotoIds: [String: Int] = [:]) -> [CleanupGroup] {
        var byBurst: [String: [Snap]] = [:]
        var singles: [Snap] = []
        for snap in snaps {
            if let burst = snap.burstId, !burst.isEmpty {
                byBurst[burst, default: []].append(snap)
            } else {
                singles.append(snap)
            }
        }
        var chains: [[Snap]] = []
        for (_, list) in byBurst {
            if list.count >= 2 {
                // burst 후보 중 GIF 는 뺍니다 (GIF 여부는 burst 로 묶인 사진에만 확인 — 보관함 전체를 훑지 않음)
                let original = list.filter { !CleanupAssetSort.isGIF($0.asset) }
                if original.count >= 2 {
                    chains.append(contentsOf: chunked(original.sorted(by: snapOrder)))
                } else if let one = original.first {
                    singles.append(one)
                }
            } else {
                singles.append(contentsOf: list)
            }
        }
        singles.sort(by: snapOrder)
        // 1단계: 2초 이내 · 같은 화소 크기로 이어지는 후보 사슬 (GIF 여부를 아직 보지 않음)
        var rawChains: [[Snap]] = []
        var current: [Snap] = []
        var previous: Snap?
        for snap in singles {
            if let prev = previous, let a = prev.date, let b = snap.date,
               b.timeIntervalSince(a) <= burstGap, prev.width == snap.width, prev.height == snap.height,
               snap.width > 0 {
                current.append(snap)
            } else {
                if current.count >= 2 { rawChains.append(current) }
                current = [snap]
            }
            previous = snap
        }
        if current.count >= 2 { rawChains.append(current) }

        // 2단계: 사슬에 묶인 후보 중 GIF 는 빼고, 빠진 자리에서 2초 넘게 벌어지면 다시 끊습니다.
        // GIF 여부는 사슬에 묶인 소수 후보에만 확인하므로 보관함 전체를 assetResources 로 훑지 않습니다.
        for raw in rawChains {
            var part: [Snap] = []
            func flush() {
                if part.count >= 2 { chains.append(part) }
                part.removeAll(keepingCapacity: true)
            }
            for snap in raw {
                if CleanupAssetSort.isGIF(snap.asset) { continue }
                if let prev = part.last, let a = prev.date, let b = snap.date, b.timeIntervalSince(a) > burstGap {
                    flush()
                }
                part.append(snap)
            }
            flush()
        }

        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "M월 d일 HH:mm"

        let built: [CleanupGroup] = chains.flatMap { chunked($0) }.map { chain in
            let assets = chain.map { $0.asset }
            let ids = assets.map { $0.localIdentifier }
            var subtitle = chain.first?.date.map { formatter.string(from: $0) } ?? ""
            if let start = chain.first?.date, let end = chain.last?.date {
                subtitle += String(format: " · %.1f초 사이", max(0, end.timeIntervalSince(start)))
            }
            var serverIds: [String: Int] = [:]
            for id in ids { if let pid = assetPhotoIds[id] { serverIds[id] = pid } }
            return CleanupGroup(id: "burst|" + ids.joined(separator: ","), kind: .burst, assets: assets,
                                title: "연속 사진 \(assets.count)장", source: "연속 촬영", subtitle: subtitle,
                                keeperDefault: nil, serverPhotoIds: serverIds)
        }
        return built.sorted { lhs, rhs in
            let ld = lhs.assets.first?.creationDate ?? .distantPast
            let rd = rhs.assets.first?.creationDate ?? .distantPast
            if ld != rd { return ld > rd }
            // 같은 초로 동률이면 첫 사진의 파일명 자연 숫자 비교(최신 순) → 파일명이 없으면 묶음 id 순
            if let la = lhs.assets.first, let ra = rhs.assets.first {
                let order = CleanupAssetSort.compareFileNames(la, ra, newestFirst: true)
                if order != .orderedSame { return order == .orderedAscending }
            }
            return lhs.id < rhs.id
        }
    }

    /// 중복·유사 묶음 — 서버 분석(같은 SHA-256 · pHash 유사) 우선 + 기기에서 찾은 후보
    /// (같은 시각·같은 화소 크기 후보에만 온디바이스 dHash 유사도 검증을 더한 사진끼리)
    nonisolated static func buildDuplicateGroups(from snaps: [Snap], server: ServerCleanupGroups?) -> [CleanupGroup] {
        var assetById: [String: PHAsset] = [:]
        for snap in snaps {
            let id = snap.asset.localIdentifier
            assetById[id] = snap.asset
        }
        var groups: [CleanupGroup] = []
        var covered = Set<String>()

        func mappedAssets(_ ids: [String], skippingCovered: Bool) -> [PHAsset] {
            let filtered = ids.filter { id in
                guard let asset = assetById[id], !(skippingCovered && covered.contains(id)) else { return false }
                // 이미 GIF 로 변환된 파일은 중복·유사 묶음에서 뺍니다 (서버가 보내 준 후보만 확인)
                return !CleanupAssetSort.isGIF(asset)
            }
            // 오래된 순 — 같은 초로 동률이면 파일명 자연 숫자 비교
            return filtered.compactMap { assetById[$0] }.sorted { CleanupAssetSort.oldestFirst($0, $1) }
        }

        if let server {
            for item in server.duplicates {
                let list = mappedAssets(item.assetIds, skippingCovered: false)
                guard list.count >= 2 else { continue }
                let ids = list.map { $0.localIdentifier }
                covered.formUnion(ids)
                let recommended = item.recommended.flatMap { ids.contains($0) ? $0 : nil }
                groups.append(CleanupGroup(id: "dup|" + ids.joined(separator: ","), kind: .duplicate, assets: list,
                                           title: "중복 사진 \(list.count)장", source: "서버 · 같은 내용",
                                           subtitle: item.detail, keeperDefault: recommended))
            }
            for item in server.similar {
                let list = mappedAssets(item.assetIds, skippingCovered: true)
                guard list.count >= 2 else { continue }
                let ids = list.map { $0.localIdentifier }
                covered.formUnion(ids)
                let recommended = item.bestAssetId.flatMap { ids.contains($0) ? $0 : nil }
                let subtitle = list.first?.creationDate.map { formatSnapshot($0) } ?? "비슷한 장면"
                groups.append(CleanupGroup(id: "sim|" + ids.joined(separator: ","), kind: .similar, assets: list,
                                           title: "비슷한 사진 \(list.count)장", source: "서버 · 비슷한 장면",
                                           subtitle: subtitle, keeperDefault: recommended))
            }
        }

        // 아직 서버에 없거나 오프라인일 때의 기기 후보: 같은 촬영 시각(초) + 같은 화소 크기, 버스트 사진 제외
        var buckets: [String: [Snap]] = [:]
        for snap in snaps {
            let id = snap.asset.localIdentifier
            guard let date = snap.date, (snap.burstId ?? "").isEmpty, snap.width > 0, snap.height > 0,
                  !covered.contains(id) else { continue }
            let key = "\(Int(date.timeIntervalSince1970))|\(snap.width)x\(snap.height)"
            buckets[key, default: []].append(snap)
        }
        for (_, bucket) in buckets where bucket.count >= 2 {
            // 후보 묶음에 들어간 사진 중 GIF 는 뺍니다 (같은 시각·같은 크기 후보에만 확인 — 보관함 전체를 훑지 않음)
            let sorted = bucket.filter { !CleanupAssetSort.isGIF($0.asset) }.sorted(by: snapOrder)
            guard sorted.count >= 2 else { continue }
            guard sorted.allSatisfy({ !covered.contains($0.asset.localIdentifier) }) else { continue }
            // 같은 시각·같은 크기만으로 묶지 않고, 후보 묶음에 든 소수 사진의 로컬 썸네일(64×64) dHash 로
            // 실제로 비슷한 사진끼리만 연결합니다 (보관함 전체 스캔 아님 — scan() 의 Task.detached 안에서 실행).
            // iCloud 전용·단색 등으로 지문을 못 읽은 사진은 nil → 어떤 묶음에도 넣지 않고 보류합니다.
            let fingerprints = sorted.map { CleanupDuplicateFilter.fingerprint(for: $0.asset) }
            for cluster in CleanupDuplicateFilter.clusters(fingerprints) {
                let members = cluster.map { sorted[$0] }
                let bucketAssets = members.map { $0.asset }
                let ids = bucketAssets.map { $0.localIdentifier }
                guard ids.count >= 2, ids.allSatisfy({ !covered.contains($0) }) else { continue }
                covered.formUnion(ids)
                var subtitle = members.first?.date.map { formatSnapshot($0) } ?? ""
                subtitle += " · 같은 시각·크기 · 비슷한 사진"
                groups.append(CleanupGroup(id: "local|" + ids.joined(separator: ","), kind: .duplicate,
                                           assets: bucketAssets, title: "후보 \(bucketAssets.count)장", source: "기기 후보",
                                           subtitle: subtitle, keeperDefault: nil))
            }
        }
        return groups
    }

    private nonisolated static func formatSnapshot(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.dateFormat = "M월 d일 HH:mm"
        return formatter.string(from: date)
    }

    // MARK: 대표 선택

    func defaultKeeper(for group: CleanupGroup) -> String {
        if let recommended = group.keeperDefault,
           group.assets.contains(where: { $0.localIdentifier == recommended }) {
            return recommended
        }
        guard var best = group.assets.first else { return "" }
        var bestPixels = best.pixelWidth * best.pixelHeight
        for asset in group.assets.dropFirst() {
            let pixels = asset.pixelWidth * asset.pixelHeight
            if pixels > bestPixels {
                best = asset
                bestPixels = pixels
            }
        }
        return best.localIdentifier
    }

    func keeper(for group: CleanupGroup) -> String? {
        if let chosen = keepers[group.id], group.assets.contains(where: { $0.localIdentifier == chosen }) {
            return chosen
        }
        return group.assets.first?.localIdentifier
    }

    func setKeeper(_ id: String, for group: CleanupGroup) {
        keepers[group.id] = id
    }

    // MARK: 스크린샷 · 문서 (기기 안에서만)

    /// 세그먼트를 바꿀 때 필요한 목록을 준비합니다 (스크린샷: 즉시 조회, 문서: 캐시 먼저 + 점진 스캔).
    func segmentChanged(to segment: Segment, force: Bool = false) {
        if force { screenshotLoaded = false }
        batchMessage = ""
        batchError = nil
        switch segment {
        case .screenshots:
            loadScreenshotsIfNeeded()
        case .documents:
            if !isDocumentScanning && !documentScanCompleted {
                Task { await startDocumentScan() }
            }
        default:
            break
        }
    }

    /// 지금 세그먼트에 맞는 새로고침 (툴바 ‘다시 찾기’ · 당겨서 새로고침)
    func refreshCurrent() async {
        switch segment {
        case .duplicates, .bursts:
            await scan()
        case .screenshots:
            await reloadScreenshotsNow()
        case .documents:
            await startDocumentScan()
        }
    }

    // MARK: 스크린샷 — PHAsset.mediaSubtypes(.photoScreenshot) 즉시 조회

    func loadScreenshotsIfNeeded() {
        guard !screenshotLoaded else { return }
        reloadScreenshots()
    }

    /// 스크린샷 목록을 새로 읽습니다 (보관함 열거는 메인 스레드 밖에서).
    func reloadScreenshots() {
        guard Uploader.shared.isAuthorized else { return }
        Task { await reloadScreenshotsNow() }
    }

    /// 스크린샷 목록을 기다려 새로 읽습니다 (툴바 ‘다시 찾기’·당김 새로고침).
    func reloadScreenshotsNow() async {
        guard Uploader.shared.isAuthorized else { return }
        let list = await Task.detached(priority: .userInitiated) { CleanupModel.loadScreenshotAssets() }.value
        applyScreenshots(list)
    }

    nonisolated static func loadScreenshotAssets() -> [PHAsset] {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: true)]
        options.predicate = NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)
        let result = PHAsset.fetchAssets(with: options)
        var list: [PHAsset] = []
        result.enumerateObjects { asset, _, _ in
            if isScreenshot(asset) { list.append(asset) }
        }
        // 오래된 사진이 먼저, 촬영일이 없는 사진은 뒤로 — 같은 초로 동률이면 파일명 자연 숫자 비교
        list.sort { CleanupAssetSort.oldestFirst($0, $1) }
        return list
    }

    private func applyScreenshots(_ list: [PHAsset]) {
        screenshotAssets = list
        screenshotSelection = screenshotSelection.intersection(Set(list.map { $0.localIdentifier }))
        screenshotLoaded = true
    }

    func toggleScreenshotSelection(_ id: String) {
        if screenshotSelection.contains(id) {
            screenshotSelection.remove(id)
        } else {
            screenshotSelection.insert(id)
        }
    }

    func toggleSelectAllScreenshots() {
        if allScreenshotsSelected {
            screenshotSelection.removeAll()
        } else {
            screenshotSelection = Set(screenshotAssets.map { $0.localIdentifier })
        }
    }

    func toggleDocumentSelection(_ id: String) {
        if documentSelection.contains(id) {
            documentSelection.remove(id)
        } else {
            documentSelection.insert(id)
        }
    }

    func toggleSelectAllDocuments() {
        if allDocumentsSelected {
            documentSelection.removeAll()
        } else {
            documentSelection = Set(documentItems.map { $0.id })
        }
    }

    // MARK: 문서 — 온디바이스 Vision OCR 점진 스캔 · 캐시

    func setExcludeScreenshots(_ exclude: Bool) {
        guard excludeScreenshotsFromDocuments != exclude else { return }
        excludeScreenshotsFromDocuments = exclude
        UserDefaults.standard.set(exclude, forKey: "cleanup.documents.excludeScreenshots")
        rebuildDocumentItems()
        pruneDocumentSelection()
        batchMessage = ""
        batchError = nil
    }

    func stopDocumentScan() {
        documentStopRequested = true
    }

    private nonisolated static func isScreenshot(_ asset: PHAsset) -> Bool {
        asset.mediaSubtypes.contains(.photoScreenshot)
    }

    private static func sameModification(_ cached: Double, _ current: Double) -> Bool {
        abs(cached - current) < 0.001
    }

    private nonisolated static func loadImageAssetsNewestFirst() -> [PHAsset] {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        options.predicate = NSPredicate(format: "mediaType == %d", PHAssetMediaType.image.rawValue)
        let result = PHAsset.fetchAssets(with: options)
        var list: [PHAsset] = []
        list.reserveCapacity(result.count)
        result.enumerateObjects { asset, _, _ in list.append(asset) }
        // 최신 촬영 순 — 같은 초로 동률이면 파일명 자연 숫자 비교(최신 순)
        list.sort { CleanupAssetSort.newestFirst($0, $1) }
        return list
    }

    /// 캐시에 맞는 사진은 먼저 결과에 넣고, 새 사진·바뀐 사진만 하나씩 OCR 합니다.
    func startDocumentScan() async {
        guard !isDocumentScanning, Uploader.shared.isAuthorized else { return }
        isDocumentScanning = true
        documentStopRequested = false
        documentScanCompleted = false
        documentSkippedCloud = 0
        batchMessage = ""
        batchError = nil
        defer { isDocumentScanning = false }

        if !ocrCacheLoaded {
            ocrCache = await Task.detached(priority: .userInitiated) { DocumentOCRStore.load() }.value
            ocrCacheLoaded = true
        }

        let includeScreenshots = !excludeScreenshotsFromDocuments
        let allAssets = await Task.detached(priority: .userInitiated) { CleanupModel.loadImageAssetsNewestFirst() }.value
        let candidates = (includeScreenshots ? allAssets : allAssets.filter { !Self.isScreenshot($0) })
            .filter { !deletedAssetIds.contains($0.localIdentifier) }
        documentTotal = candidates.count
        documentScanned = 0
        documentHitById.removeAll()

        var missing: [PHAsset] = []
        missing.reserveCapacity(candidates.count)
        for asset in candidates {
            let id = asset.localIdentifier
            let mod = asset.modificationDate?.timeIntervalSince1970 ?? 0
            if let record = ocrCache[id], Self.sameModification(record.mod, mod) {
                if record.isDocument {
                    documentHitById[id] = CleanupPickItem(id: id, asset: asset, takenAt: asset.creationDate,
                                                         lineCount: record.lineCount, charCount: record.charCount,
                                                         preview: record.preview)
                }
                documentScanned += 1
            } else {
                missing.append(asset)
            }
        }
        rebuildDocumentItems()
        pruneDocumentSelection()
        await Task.yield()

        var sinceSave = 0
        for asset in missing {
            if documentStopRequested || Task.isCancelled { break }
            let id = asset.localIdentifier
            if deletedAssetIds.contains(id) {
                documentScanned += 1
                continue
            }
            let mod = asset.modificationDate?.timeIntervalSince1970 ?? 0
            let outcome = await DocumentOCR.recognize(asset: asset)
            switch outcome {
            case .cloudOnly:
                documentSkippedCloud += 1
            case .unreadable:
                break
            case .recognized(let result):
                if !deletedAssetIds.contains(id) {
                    let record = DocumentOCRRecord(mod: mod, isDocument: result.isDocument, lineCount: result.lineCount,
                                                   charCount: result.charCount, preview: result.preview)
                    ocrCache[id] = record
                    sinceSave += 1
                    if result.isDocument {
                        documentHitById[id] = CleanupPickItem(id: id, asset: asset, takenAt: asset.creationDate,
                                                             lineCount: result.lineCount, charCount: result.charCount,
                                                             preview: result.preview)
                        rebuildDocumentItems()
                        pruneDocumentSelection()
                    }
                    if sinceSave >= 20 {
                        saveOCRCache()
                        sinceSave = 0
                    }
                }
            }
            documentScanned += 1
            await Task.yield()
        }

        let stoppedEarly = documentStopRequested || Task.isCancelled
        documentStopRequested = false
        if !stoppedEarly {
            documentScanCompleted = true
            let alive = Set(allAssets.map { $0.localIdentifier })
            ocrCache = ocrCache.filter { alive.contains($0.key) }
        }
        saveOCRCache()
        rebuildDocumentItems()
        pruneDocumentSelection()
    }

    private func rebuildDocumentItems() {
        let visible = documentHitById.values.filter { item in
            excludeScreenshotsFromDocuments ? !Self.isScreenshot(item.asset) : true
        }
        // 오래된 사진이 먼저, 촬영일이 없는 사진은 뒤로 — 같은 초로 동률이면 파일명 자연 숫자 비교
        documentItems = visible.sorted { lhs, rhs in
            CleanupAssetSort.oldestFirst(lhs.takenAt, lhs.asset, rhs.takenAt, rhs.asset)
        }
    }

    private func pruneDocumentSelection() {
        let visible = Set(documentItems.map { $0.id })
        documentSelection = documentSelection.intersection(visible)
    }

    private func saveOCRCache() {
        guard ocrCacheLoaded else { return }
        let snapshot = ocrCache
        DocumentOCRStore.saveInBackground(snapshot)   // JSON 인코딩·파일 쓰기는 별도 직렬 큐에서 (메인 스레드 보호)
    }

    // MARK: 스크린샷 · 문서 일괄 삭제 (최근 삭제된 항목으로)

    func deleteSelectedScreenshots() async {
        guard !isBatchDeleting else { return }
        let ids = screenshotSelection
        let targets = screenshotAssets.filter { ids.contains($0.localIdentifier) }
        await batchDelete(targets)
    }

    func deleteSelectedDocuments() async {
        guard !isBatchDeleting else { return }
        let ids = documentSelection
        let targets = documentItems.map { $0.asset }.filter { ids.contains($0.localIdentifier) }
        await batchDelete(targets)
    }

    /// 확대 뷰어에서 한 장 삭제 — ‘최근 삭제된 항목’으로 옮기고 목록·선택에서 뺍니다.
    @discardableResult
    func deletePickedAsset(_ asset: PHAsset) async -> Bool {
        await batchDelete([asset])
    }

    /// 삭제 직전에 보관함을 다시 읽어 나눈 결과
    private struct DeletePlan {
        let deletable: [PHAsset]
        let lockedCount: Int        // 보관함에 있지만 앱이 지울 수 없는 사진 (컴퓨터에서 동기화한 사진 등)
        let goneIds: Set<String>    // 다른 곳에서 이미 지워져 보관함에 없는 사진
    }

    private nonisolated static func makeDeletePlan(_ ids: [String]) -> DeletePlan {
        var deletable: [PHAsset] = []
        var lockedCount = 0
        var gone = Set(ids)
        PHAsset.fetchAssets(withLocalIdentifiers: ids, options: nil).enumerateObjects { asset, _, _ in
            gone.remove(asset.localIdentifier)
            if asset.canPerform(.delete) {
                deletable.append(asset)
            } else {
                lockedCount += 1
            }
        }
        return DeletePlan(deletable: deletable, lockedCount: lockedCount, goneIds: gone)
    }

    /// 지울 수 없는 사진이 한 장이라도 섞이면 performChanges 가 묶음 전체를 거절할 수 있어,
    /// 지울 수 있는 사진만 골라 옮기고 나머지는 이유를 알려 줍니다.
    /// - Returns: 목록에서 빠진 사진이 하나라도 있으면 true
    @discardableResult
    private func batchDelete(_ targets: [PHAsset]) async -> Bool {
        guard !targets.isEmpty else { return false }
        guard !isBatchDeleting else { return false }
        isBatchDeleting = true
        batchMessage = ""
        batchError = nil
        defer { isBatchDeleting = false }
        let ids = targets.map { $0.localIdentifier }
        let plan = await Task.detached(priority: .userInitiated) { CleanupModel.makeDeletePlan(ids) }.value
        removeFromPickLists(plan.goneIds)
        if plan.lockedCount > 0 {
            batchError = "\(plan.lockedCount)장은 아이폰이 앱에서 지우지 못하게 막아 둔 사진이라 남겨 두었습니다(컴퓨터에서 동기화한 사진 등)."
        }
        guard !plan.deletable.isEmpty else {
            if !plan.goneIds.isEmpty {
                batchMessage = "이미 지워진 사진 \(plan.goneIds.count)장을 목록에서 뺐습니다."
            }
            return !plan.goneIds.isEmpty
        }
        let deletable = plan.deletable
        do {
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetChangeRequest.deleteAssets(deletable as NSArray)
            }
            let removed = Set(deletable.map { $0.localIdentifier })
            deletedAssetIds.formUnion(removed)
            removeFromPickLists(removed)
            batchMessage = "\(deletable.count)장을 최근 삭제된 항목으로 옮겼습니다."
            return true
        } catch {
            if (error as? PHPhotosError)?.code == .userCancelled {
                batchError = "삭제를 취소했습니다. 아이폰이 띄우는 확인 창에서도 ‘삭제’를 눌러야 지워집니다."
            } else {
                let detail = error as NSError
                batchError = "삭제하지 못했습니다: \(detail.localizedDescription) (\(detail.domain) \(detail.code))"
            }
            return false
        }
    }

    /// 보관함에서 사라진 사진을 스크린샷·문서 목록, 선택, OCR 캐시에서 뺍니다.
    private func removeFromPickLists(_ ids: Set<String>) {
        guard !ids.isEmpty else { return }
        screenshotAssets.removeAll { ids.contains($0.localIdentifier) }
        screenshotSelection.subtract(ids)
        for id in ids { documentHitById.removeValue(forKey: id) }
        if ocrCacheLoaded {
            for id in ids { ocrCache.removeValue(forKey: id) }
        }
        rebuildDocumentItems()
        pruneDocumentSelection()
        saveOCRCache()
    }

    // MARK: 확인 · 실행

    func confirmation(for group: CleanupGroup) -> CleanupConfirm {
        let count = group.assets.count
        return CleanupConfirm(group: group, title: "\(count - 1)장을 정리할까요?",
                              message: "대표로 고른 1장만 남기고 나머지 \(count - 1)장을 아이폰 '최근 삭제된 항목'으로 옮깁니다.\n30일 안에 복구할 수 있고, 서버 파일은 그대로 남습니다.",
                              button: "선택 외 정리")
    }

    /// 묶음의 사진을 남기는 것 없이 전부 지우는 확인 창 (`모두 정리`)
    func deleteAllConfirmation(for group: CleanupGroup) -> CleanupConfirm {
        let count = group.assets.count
        return CleanupConfirm(group: group, title: "이 묶음의 사진 \(count)장을 모두 삭제할까요? (남기는 사진 없음)",
                              message: "대표로 남기는 사진 없이 사진 \(count)장을 모두 아이폰 '최근 삭제된 항목'으로 옮깁니다.\n30일 안에 복구할 수 있고, 서버 파일은 그대로 남습니다.",
                              button: "모두 삭제", removesAll: true)
    }

    func perform(_ confirm: CleanupConfirm) async {
        let group = confirm.group
        guard workingGroupId == nil, group.assets.count >= 2 else { return }
        let remove: [PHAsset]
        if confirm.removesAll {
            // 남기는 사진 없이 묶음 전체를 정리
            remove = group.assets
        } else {
            guard let chosen = keeper(for: group) else { return }
            remove = group.assets.filter { $0.localIdentifier != chosen }
        }
        guard !remove.isEmpty else { return }
        workingGroupId = group.id
        lastError = nil
        message = "정리하는 중…"
        defer { workingGroupId = nil }
        do {
            try await deleteAssets(remove, in: group)
            message = "\(remove.count)장을 최근 삭제된 항목으로 옮겼습니다. 서버 파일은 그대로 남아 있어요."
        } catch {
            message = ""
            lastError = "\(error.localizedDescription) — 사진은 지우지 않았습니다."
        }
    }

    /// 대표를 뺀 나머지(또는 ‘모두 정리’면 묶음 전체)를 최근 삭제된 항목으로 (PHAssetChangeRequest.deleteAssets)
    private func deleteAssets(_ assets: [PHAsset], in group: CleanupGroup) async throws {
        try await PHPhotoLibrary.shared().performChanges {
            PHAssetChangeRequest.deleteAssets(assets as NSArray)
        }
        groups.removeAll { $0.id == group.id }
        keepers.removeValue(forKey: group.id)
    }

    // MARK: GIF 만들기 — 서버 우선, 안 되면 아이폰 안에서 만들어 사진 보관함에 저장

    /// GIF 마법사 4단계에서 고른 값으로 GIF를 만듭니다. 성공하면 결과 문구와 정리 모드·정리할 사진을 돌려줍니다.
    func createBurstGIF(_ draft: BurstGIFDraft) async -> Result<BurstGIFResult, CleanupError> {
        guard workingGroupId == nil else {
            return .failure(CleanupError("다른 작업을 처리하고 있어요. 잠시 뒤 다시 시도해 주세요."))
        }
        guard draft.assets.count >= 2, draft.assets.contains(where: { $0.localIdentifier == draft.keeper }) else {
            return .failure(CleanupError("대표 사진을 포함해 두 장 이상 골라야 GIF를 만들 수 있어요."))
        }
        workingGroupId = draft.group.id
        lastError = nil
        defer { workingGroupId = nil }
        do {
            let made = try await makeGIF(for: draft)
            message = made.note
            let remove: [PHAsset]
            switch draft.cleanupMode {
            case .keepAll: remove = []
            case .keepRep: remove = draft.assets.filter { $0.localIdentifier != draft.keeper }
            case .deleteAll: remove = draft.assets
            }
            return .success(BurstGIFResult(note: made.note, usedServer: made.usedServer,
                                           cleanupAssets: remove, cleanupMode: draft.cleanupMode,
                                           serverMovedFiles: made.serverMovedFiles,
                                           serverSkippedFiles: made.serverSkippedFiles))
        } catch {
            lastError = "\(error.localizedDescription) — 사진은 지우지 않았습니다."
            return .failure(CleanupError(error.localizedDescription))
        }
    }

    /// GIF를 만든 뒤 확인 Alert 에서 허락한 경우에만: 포함한 사진 중 대표 1장만 남기고 '최근 삭제된 항목'으로 옮깁니다.
    @discardableResult
    func cleanupAfterBurstGIF(group: CleanupGroup, keeper: String, remove: [PHAsset], gifNote: String) async -> Bool {
        guard !remove.isEmpty else { return true }
        isBatchDeleting = true
        lastError = nil
        defer { isBatchDeleting = false }
        do {
            try await PHPhotoLibrary.shared().performChanges {
                PHAssetChangeRequest.deleteAssets(remove as NSArray)
            }
            let removed = Set(remove.map { $0.localIdentifier })
            if let index = groups.firstIndex(where: { $0.id == group.id }) {
                let old = groups[index]
                let remaining = old.assets.filter { !removed.contains($0.localIdentifier) }
                if remaining.count >= 2 {
                    groups[index] = CleanupGroup(id: old.id, kind: old.kind, assets: remaining,
                                                 title: "연속 사진 \(remaining.count)장", source: old.source,
                                                 subtitle: old.subtitle, keeperDefault: old.keeperDefault,
                                                 serverPhotoIds: old.serverPhotoIds)
                    keepers[old.id] = keeper
                } else {
                    groups.remove(at: index)
                    keepers.removeValue(forKey: old.id)
                }
            }
            message = "\(gifNote) \(remove.count)장을 최근 삭제된 항목으로 옮겼습니다."
            return true
        } catch {
            message = gifNote
            lastError = "사진을 정리하지 못했습니다: \(error.localizedDescription) — GIF는 만들었고 사진은 지우지 않았습니다."
            return false
        }
    }

    private struct BurstGIFOutcome {
        let note: String
        let usedServer: Bool
        let serverMovedFiles: Int?
        let serverSkippedFiles: Int
    }

    private func makeGIF(for draft: BurstGIFDraft) async throws -> BurstGIFOutcome {
        let ids = draft.assets.map { $0.localIdentifier }
        let allSent = ids.allSatisfy { Uploader.shared.sentIds.contains($0) }
        var serverFailure: String?
        if allSent && AppSettings.shared.apiRoutes != nil {
            let result = await CleanupAPI.createBurstGIF(deviceId: AppSettings.shared.deviceId,
                                                         assetIds: ids, keepAssetId: draft.keeper,
                                                         frameMs: draft.frameMs,
                                                         keepId: draft.group.serverPhotoIds[draft.keeper],
                                                         outputDir: draft.outputDir,
                                                         cleanupMode: draft.cleanupMode)
            switch result {
            case .success(let made):
                let note = made.path.isEmpty ? "서버 사진 목록에 GIF를 저장했습니다."
                                           : "서버 사진 목록에 GIF를 저장했습니다(\(made.path))."
                return BurstGIFOutcome(note: note, usedServer: true,
                                       serverMovedFiles: made.moved, serverSkippedFiles: made.skipped)
            case .failure(let error):
                serverFailure = error.message
            }
        }
        let local = try await makeLocalGIF(for: draft)
        if let serverFailure {
            return BurstGIFOutcome(note: "\(local) (서버 GIF: \(serverFailure))", usedServer: false,
                                   serverMovedFiles: nil, serverSkippedFiles: 0)
        }
        return BurstGIFOutcome(note: local, usedServer: false, serverMovedFiles: nil, serverSkippedFiles: 0)
    }

    private func makeLocalGIF(for draft: BurstGIFDraft) async throws -> String {
        let target = CGSize(width: 800, height: 800)
        var loaded: [(id: String, image: UIImage)] = []
        for asset in draft.assets {
            if let image = await Self.loadImage(for: asset, target: target) {
                loaded.append((asset.localIdentifier, image))
            }
        }
        guard loaded.count >= 2 else {
            throw CleanupError("사진을 불러오지 못해 GIF를 만들지 못했습니다 (iCloud에만 있는 사진일 수 있어요)")
        }
        let keeperImage = loaded.first(where: { $0.id == draft.keeper })?.image ?? loaded[0].image
        let width = max(keeperImage.size.width, 1)
        let height = max(keeperImage.size.height, 1)
        let aspect = width / height
        let canvas: CGSize = aspect >= 1
            ? CGSize(width: 800, height: max(2, (800 / aspect).rounded()))
            : CGSize(width: max(2, (800 * aspect).rounded()), height: 800)
        let frames = loaded.compactMap { Self.gifFrame($0.image, canvas: canvas) }
        let delay = Double(min(2000, max(80, draft.frameMs))) / 1000
        guard frames.count >= 2, let data = Self.encodeGIF(frames: frames, delay: delay) else {
            throw CleanupError("GIF를 만들지 못했습니다")
        }
        let options = PHAssetResourceCreationOptions()
        options.uniformTypeIdentifier = UTType.gif.identifier
        // 로컬에서 만든 GIF 는 파일 안에 EXIF 촬영일이 없어, 그대로 저장하면 사진 보관함이 저장한 시각(지금)을
        // 촬영일로 기록해 원래 사진의 촬영일을 잃습니다. 대표 사진의 촬영일(없으면 포함한 사진 중 가장 이른
        // 촬영일)과 위치를 그대로 물려받아 저장합니다 — 앱은 이 촬영일을 X-Created-At 으로 보내고, 서버는
        // 그 값으로 GIF 의 촬영일(taken_at)을 채웁니다.
        let keeperAsset = draft.assets.first(where: { $0.localIdentifier == draft.keeper })
        let inheritedDate = keeperAsset?.creationDate ?? draft.assets.compactMap { $0.creationDate }.min()
        let inheritedLocation = keeperAsset?.location
        try await PHPhotoLibrary.shared().performChanges {
            let request = PHAssetCreationRequest.forAsset()
            request.addResource(with: .photo, data: data, options: options)
            if let inheritedDate { request.creationDate = inheritedDate }
            if let inheritedLocation { request.location = inheritedLocation }
        }
        return String(format: "아이폰 사진 보관함에 GIF(%d장면 · %.2f초 간격)를 저장했습니다.", frames.count, delay)
    }

    static func loadImage(for asset: PHAsset, target: CGSize) async -> UIImage? {
        await withCheckedContinuation { (continuation: CheckedContinuation<UIImage?, Never>) in
            let options = PHImageRequestOptions()
            options.deliveryMode = .highQualityFormat
            options.resizeMode = .exact
            options.isNetworkAccessAllowed = true
            options.isSynchronous = false
            let once = ResumeOnce()
            PHImageManager.default().requestImage(for: asset, targetSize: target, contentMode: .aspectFit,
                                                  options: options) { image, info in
                let degraded = info?[PHImageResultIsDegradedKey] as? Bool ?? false
                if degraded { return }
                if once.claim() { continuation.resume(returning: image) }
            }
        }
    }

    private static func gifFrame(_ image: UIImage, canvas: CGSize) -> CGImage? {
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1
        format.opaque = true
        let renderer = UIGraphicsImageRenderer(size: canvas, format: format)
        let output = renderer.image { context in
            UIColor.black.setFill()
            context.fill(CGRect(origin: .zero, size: canvas))
            let scale = min(canvas.width / max(image.size.width, 1), canvas.height / max(image.size.height, 1))
            let size = CGSize(width: image.size.width * scale, height: image.size.height * scale)
            let rect = CGRect(x: (canvas.width - size.width) / 2, y: (canvas.height - size.height) / 2,
                              width: size.width, height: size.height)
            image.draw(in: rect)
        }
        return output.cgImage
    }

    private static func encodeGIF(frames: [CGImage], delay: Double) -> Data? {
        let data = NSMutableData()
        guard !frames.isEmpty,
              let dest = CGImageDestinationCreateWithData(data as CFMutableData, UTType.gif.identifier as CFString,
                                                          frames.count, nil) else { return nil }
        let fileProps: [String: Any] = [
            kCGImagePropertyGIFDictionary as String: [kCGImagePropertyGIFLoopCount as String: 0],
        ]
        CGImageDestinationSetProperties(dest, fileProps as CFDictionary)
        let frameProps: [String: Any] = [
            kCGImagePropertyGIFDictionary as String: [
                kCGImagePropertyGIFDelayTime as String: delay,
                kCGImagePropertyGIFUnclampedDelayTime as String: delay,
            ],
        ]
        for frame in frames {
            CGImageDestinationAddImage(dest, frame, frameProps as CFDictionary)
        }
        guard CGImageDestinationFinalize(dest) else { return nil }
        return data as Data
    }
}

// MARK: - 화면

struct CleanupView: View {
    @EnvironmentObject var uploader: Uploader
    @StateObject private var model = CleanupModel()
    @State private var confirm: CleanupConfirm?
    @State private var gifGroup: CleanupGroup?

    var body: some View {
        NavigationStack {
            Group {
                if uploader.isAuthorized {
                    authorizedContent
                } else {
                    permissionContent
                }
            }
            .navigationTitle("정리")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await model.refreshCurrent() }
                    } label: {
                        Label("다시 찾기", systemImage: "arrow.clockwise")
                    }
                    .disabled(!uploader.isAuthorized || model.isScanning || model.isDocumentScanning || model.isBatchDeleting)
                }
            }
            .alert(item: $confirm) { item in
                Alert(title: Text(item.title), message: Text(item.message),
                      primaryButton: .destructive(Text(item.button)) {
                          Task { await model.perform(item) }
                      },
                      secondaryButton: .cancel(Text("취소")))
            }
            .onAppear {
                if uploader.isAuthorized {
                    model.segmentChanged(to: model.segment)
                    Task { await model.scanIfNeeded() }
                }
            }
            .onChange(of: uploader.authorization) { _, newValue in
                if newValue == .authorized || newValue == .limited {
                    Task { await model.scan() }
                    model.segmentChanged(to: model.segment, force: true)
                }
            }
            .onChange(of: model.segment) { _, newValue in
                model.segmentChanged(to: newValue)
            }
            .sheet(item: $gifGroup) { group in
                BurstGIFWizardView(group: group,
                                   keeper: model.keeper(for: group) ?? group.assets.first?.localIdentifier ?? "",
                                   model: model)
            }
        }
    }

    /// 권한이 있으면 늘 위쪽에 구분 선택을 두고, 세그먼트에 따라 화면을 바꿉니다.
    private var authorizedContent: some View {
        VStack(spacing: 0) {
            segmentPicker
            if model.segment == .screenshots {
                ScreenshotCleanupView(model: model)
            } else if model.segment == .documents {
                DocumentCleanupView(model: model)
            } else {
                listContent
            }
        }
        .background(Color(.systemGroupedBackground))
    }

    private var segmentPicker: some View {
        Picker("구분", selection: $model.segment) {
            ForEach(CleanupModel.Segment.allCases) { segment in
                Text(segment.rawValue).tag(segment)
            }
        }
        .pickerStyle(.segmented)
        .padding(.horizontal, 16)
        .padding(.top, 4)
        .padding(.bottom, 8)
    }

    private var listContent: some View {
        List {
            if model.isScanning {
                Section {
                    HStack(spacing: 10) {
                        ProgressView()
                        Text(model.progressText.isEmpty ? "찾는 중…" : model.progressText)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            if !model.message.isEmpty {
                Section {
                    Label(model.message, systemImage: "checkmark.circle")
                        .font(.footnote)
                }
            }
            if let error = model.lastError {
                Section {
                    Label(error, systemImage: "exclamationmark.triangle")
                        .font(.footnote)
                        .foregroundStyle(.orange)
                }
            }

            if model.segment == .bursts {
                burstSection
            } else {
                duplicatesSection
            }

            Section {
                Text(model.segment == .bursts
                     ? "사진을 누르면 대표 사진이 바뀝니다. ‘GIF 만들기’를 누르면 넣을 사진·대표·사진 간격·저장 위치를 단계별로 고를 수 있어요. 정리한 사진은 아이폰의 '최근 삭제된 항목'으로 옮겨져 30일 안에 되돌릴 수 있습니다. 서버에 이미 올라간 파일은 서버에서 지워지지 않습니다."
                     : "사진을 누르면 대표 사진이 바뀝니다. 정리한 사진은 아이폰의 '최근 삭제된 항목'으로 옮겨져 30일 안에 되돌릴 수 있습니다. 서버에 이미 올라간 파일은 서버에서 지워지지 않습니다.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        .listStyle(.insetGrouped)
        .refreshable { await model.scan() }
    }

    @ViewBuilder private var duplicatesSection: some View {
        if model.duplicateGroups.isEmpty {
            if !model.isScanning {
                Section {
                    emptyRow("정리할 중복·유사 사진이 없어요 🎉")
                }
            }
        } else {
            Section("중복·유사 \(model.duplicateGroups.count)묶음") {
                ForEach(model.duplicateGroups) { group in
                    GroupCard(group: group,
                              keeperId: model.keeper(for: group),
                              isWorking: model.workingGroupId == group.id,
                              actionTitle: "선택 외 정리",
                              onSelect: { model.setKeeper($0, for: group) },
                              onAction: { confirm = model.confirmation(for: group) },
                              secondaryActionTitle: "모두 정리",
                              onSecondaryAction: { confirm = model.deleteAllConfirmation(for: group) })
                }
            }
        }
    }

    @ViewBuilder private var burstSection: some View {
        if model.burstGroups.isEmpty {
            if !model.isScanning {
                Section {
                    emptyRow("연속으로 찍은 사진이 없어요 🎉")
                }
            }
        } else {
            Section("연속 사진 \(model.burstGroups.count)묶음") {
                ForEach(model.burstGroups) { group in
                    GroupCard(group: group,
                              keeperId: model.keeper(for: group),
                              isWorking: model.workingGroupId == group.id,
                              actionTitle: "GIF 만들기",
                              onSelect: { model.setKeeper($0, for: group) },
                              onAction: { gifGroup = group })
                }
            }
        }
    }

    private func emptyRow(_ text: String) -> some View {
        Text(text)
            .foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .center)
            .padding(.vertical, 24)
    }

    @ViewBuilder private var permissionContent: some View {
        if uploader.authorization == .notDetermined {
            ContentUnavailableView {
                Label("사진 접근 권한이 필요합니다", systemImage: "photo.on.rectangle")
            } description: {
                Text("중복·연속 사진을 찾아 정리하려면 사진 보관함 읽기·쓰기 권한이 필요합니다.")
            } actions: {
                Button("사진 접근 허용하기") {
                    Task {
                        await uploader.requestAccess()
                        if uploader.isAuthorized { await model.scan() }
                    }
                }
                .buttonStyle(.borderedProminent)
            }
        } else {
            ContentUnavailableView {
                Label("사진 접근이 꺼져 있습니다", systemImage: "photo.on.rectangle")
            } description: {
                Text("설정 › 개인정보 보호 › 사진에서 myAgent 사진을 '전체 접근'으로 바꿔 주세요.")
            } actions: {
                Button("설정 열기") {
                    if let url = URL(string: UIApplication.openSettingsURLString) {
                        UIApplication.shared.open(url)
                    }
                }
                .buttonStyle(.borderedProminent)
            }
        }
    }
}

/// 묶음 카드 — 썸네일 가로 스트립(눌러서 대표 선택) + 실행 버튼
private struct GroupCard: View {
    let group: CleanupGroup
    let keeperId: String?
    let isWorking: Bool
    let actionTitle: String
    let onSelect: (String) -> Void
    let onAction: () -> Void
    /// 보조 destructive 버튼 (예: 중복·유사 카드의 `모두 정리`) — 없으면 표시하지 않습니다
    let secondaryActionTitle: String?
    let onSecondaryAction: (() -> Void)?

    init(group: CleanupGroup, keeperId: String?, isWorking: Bool, actionTitle: String,
         onSelect: @escaping (String) -> Void, onAction: @escaping () -> Void,
         secondaryActionTitle: String? = nil, onSecondaryAction: (() -> Void)? = nil) {
        self.group = group
        self.keeperId = keeperId
        self.isWorking = isWorking
        self.actionTitle = actionTitle
        self.onSelect = onSelect
        self.onAction = onAction
        self.secondaryActionTitle = secondaryActionTitle
        self.onSecondaryAction = onSecondaryAction
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text(group.title).font(.subheadline).fontWeight(.semibold)
                Spacer()
                Text(group.source).font(.caption).foregroundStyle(.secondary)
            }
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 4) {
                    ForEach(group.assets, id: \.localIdentifier) { asset in
                        Button {
                            onSelect(asset.localIdentifier)
                        } label: {
                            CleanupThumb(asset: asset, selected: asset.localIdentifier == keeperId)
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            if !group.subtitle.isEmpty {
                Text(group.subtitle).font(.caption).foregroundStyle(.secondary)
            }
            Button(role: .destructive) {
                onAction()
            } label: {
                if isWorking {
                    HStack(spacing: 6) {
                        ProgressView()
                        Text("처리 중…")
                    }
                } else {
                    Label(actionTitle, systemImage: "wand.and.stars")
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(isWorking)
            if let secondaryActionTitle, let onSecondaryAction {
                // 메인 버튼과 구분되는 보조 destructive 버튼 — 남기는 사진 없이 묶음 전체를 지웁니다
                Button(role: .destructive) {
                    onSecondaryAction()
                } label: {
                    Label(secondaryActionTitle, systemImage: "trash")
                }
                .buttonStyle(.bordered)
                .tint(.red)
                .font(.subheadline)
                .disabled(isWorking)
            }
        }
        .padding(.vertical, 4)
    }
}

/// 작은 사진 한 장 (대표 선택하면 테두리와 '대표' 표시)
private struct CleanupThumb: View {
    let asset: PHAsset
    let selected: Bool
    @State private var image: UIImage?

    private static let side: CGFloat = 72

    var body: some View {
        ZStack {
            Color.secondary.opacity(0.15)
                .overlay {
                    if let image {
                        Image(uiImage: image).resizable().scaledToFill()
                    }
                }
                .frame(width: Self.side, height: Self.side)
                .clipped()
            if selected {
                RoundedRectangle(cornerRadius: 6)
                    .strokeBorder(Color.accentColor, lineWidth: 3)
                VStack {
                    Spacer()
                    HStack {
                        Spacer()
                        Text("대표")
                            .font(.caption2.bold())
                            .foregroundStyle(.white)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 2)
                            .background(Color.accentColor, in: Capsule())
                            .padding(4)
                    }
                }
            }
        }
        .frame(width: Self.side, height: Self.side)
        .clipShape(RoundedRectangle(cornerRadius: 6))
        .contentShape(RoundedRectangle(cornerRadius: 6))
        .task(id: asset.localIdentifier) {
            image = nil
            for await next in AssetImages.thumbnails(of: asset, pixels: 216) { image = next }
        }
        .accessibilityElement()
        .accessibilityLabel(selected ? "대표 사진" : "사진")
    }
}
