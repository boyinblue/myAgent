import Foundation
import Photos
import UniformTypeIdentifiers

/// 촬영 시각(`creationDate` · `takenAt`)으로 사진을 정렬할 때 같은 초로 동률이 된 항목을 가리는 공용 도우미.
/// 파일명을 자연 숫자 비교(`localizedStandardCompare`, IMG_9 < IMG_10)로 가려 연속 촬영 사진의 순서가 뒤집히지 않게 합니다.
/// 파일명이 없는 항목은 기존처럼 `localIdentifier` 순으로 폴백하고, 날짜가 없는 사진은 오래된 순·최신 순 모두 뒤로 보냅니다.
enum CleanupAssetSort {
    /// 사진 리소스 정보(원본 파일명 · GIF 여부) 캐시.
    /// `PHAssetResource.assetResources(for:)` 는 에셋마다 사진 보관함 DB 를 읽는 비싼 조회라
    /// 정렬 비교·화면 그리기마다 부르면 메인 스레드가 오래 막힙니다. 한 번 읽은 정보는 기기 안에서 기억합니다.
    private final class ResourceMeta: NSObject {
        let fileName: String
        let isGIF: Bool
        init(fileName: String, isGIF: Bool) {
            self.fileName = fileName
            self.isGIF = isGIF
        }
    }

    private final class ResourceMetaCache {
        private let cache = NSCache<NSString, ResourceMeta>()
        init() { cache.countLimit = 60_000 }

        func meta(for asset: PHAsset, compute: () -> ResourceMeta) -> ResourceMeta {
            let key = asset.localIdentifier as NSString
            if let hit = cache.object(forKey: key) { return hit }
            let value = compute()
            cache.setObject(value, forKey: key)
            return value
        }
    }

    private static let resourceMetaCache = ResourceMetaCache()

    private static func resourceMeta(_ asset: PHAsset) -> ResourceMeta {
        resourceMetaCache.meta(for: asset) {
            let first = PHAssetResource.assetResources(for: asset).first
            let name = first?.originalFilename ?? ""
            // GIF(움짤) — 파일명이 .gif 로 끝나거나 첫 리소스의 형식(UTI)이 GIF 이면 true
            let gif = name.lowercased().hasSuffix(".gif")
                || first?.uniformTypeIdentifier == UTType.gif.identifier
            return ResourceMeta(fileName: name, isGIF: gif)
        }
    }

    /// 사진의 원본 파일명 (없으면 빈 문자열). 같은 사진은 캐시에서 바로 돌려줍니다.
    static func fileName(_ asset: PHAsset) -> String {
        resourceMeta(asset).fileName
    }

    /// GIF(움짤) 사진인지 — 이미 GIF 로 변환된 파일은 연속 사진·중복 후보에서 뺍니다.
    /// 같은 사진은 한 번만 조회한 결과를 캐시에서 바로 돌려줍니다.
    static func isGIF(_ asset: PHAsset) -> Bool {
        resourceMeta(asset).isGIF
    }

    /// 오래된 순(오름차순) — 촬영 시각 → 파일명(자연 숫자 비교, .orderedAscending) → localIdentifier
    static func oldestFirst(_ lhs: PHAsset, _ rhs: PHAsset) -> Bool {
        comesBefore(lhs.creationDate, lhs, rhs.creationDate, rhs, newestFirst: false)
    }

    /// 최신 순(내림차순) — 촬영 시각 → 파일명(자연 숫자 비교, .orderedDescending) → localIdentifier
    static func newestFirst(_ lhs: PHAsset, _ rhs: PHAsset) -> Bool {
        comesBefore(lhs.creationDate, lhs, rhs.creationDate, rhs, newestFirst: true)
    }

    /// 날짜를 따로 들고 있는 항목(문서 `takenAt` 등)용 오래된 순
    static func oldestFirst(_ lhsDate: Date?, _ lhsAsset: PHAsset, _ rhsDate: Date?, _ rhsAsset: PHAsset) -> Bool {
        comesBefore(lhsDate, lhsAsset, rhsDate, rhsAsset, newestFirst: false)
    }

    /// 날짜를 따로 들고 있는 항목용 최신 순
    static func newestFirst(_ lhsDate: Date?, _ lhsAsset: PHAsset, _ rhsDate: Date?, _ rhsAsset: PHAsset) -> Bool {
        comesBefore(lhsDate, lhsAsset, rhsDate, rhsAsset, newestFirst: true)
    }

    /// 파일 이름 문자열 두 개를 자연 숫자 비교합니다. 어느 한쪽이 비어 있거나 같으면 `.orderedSame`
    /// (호출부가 기존 id/localIdentifier 순으로 폴백합니다).
    /// - Parameter newestFirst: true 면 최신 순이므로 `.orderedDescending` 쪽이 먼저 옵니다.
    static func compareNames(_ lhs: String, _ rhs: String, newestFirst: Bool) -> ComparisonResult {
        guard !lhs.isEmpty, !rhs.isEmpty else { return .orderedSame }
        let order = lhs.localizedStandardCompare(rhs)
        guard order != .orderedSame else { return .orderedSame }
        return newestFirst ? flipped(order) : order
    }

    /// 파일명만 자연 숫자 비교합니다. 어느 한쪽에 파일명이 없거나 파일명이 같으면 `.orderedSame`
    /// (호출부가 기존 id/localIdentifier 순으로 폴백합니다).
    /// - Parameter newestFirst: true 면 최신 순이므로 `.orderedDescending` 쪽이 먼저 옵니다.
    static func compareFileNames(_ lhs: PHAsset, _ rhs: PHAsset, newestFirst: Bool) -> ComparisonResult {
        compareNames(fileName(lhs), fileName(rhs), newestFirst: newestFirst)
    }

    /// 묶음 안에서 가장 늦게 찍은 사진 (같은 시각이면 파일명이 가장 뒤인 사진, 날짜가 있는 사진 우선)
    static func latestAsset(in assets: [PHAsset]) -> PHAsset? {
        let dated = assets.filter { $0.creationDate != nil }
        let pool = dated.isEmpty ? assets : dated
        return pool.max { lhs, rhs in
            comesBefore(lhs.creationDate, lhs, rhs.creationDate, rhs, newestFirst: false)
        }
    }

    // MARK: 내부 비교

    private static func comesBefore(_ lhsDate: Date?, _ lhsAsset: PHAsset,
                                    _ rhsDate: Date?, _ rhsAsset: PHAsset,
                                    newestFirst: Bool) -> Bool {
        compare(lhsDate, lhsAsset, rhsDate, rhsAsset, newestFirst: newestFirst) == .orderedAscending
    }

    private static func compare(_ lhsDate: Date?, _ lhsAsset: PHAsset,
                                _ rhsDate: Date?, _ rhsAsset: PHAsset,
                                newestFirst: Bool) -> ComparisonResult {
        // 1) 촬영 시각 — 날짜가 없는 사진은 오래된 순·최신 순 모두 뒤로
        switch (lhsDate, rhsDate) {
        case let (l?, r?) where l != r:
            let ascending: ComparisonResult = l < r ? .orderedAscending : .orderedDescending
            return newestFirst ? flipped(ascending) : ascending
        case (_?, nil):
            return .orderedDescending
        case (nil, _?):
            return .orderedAscending
        default:
            break
        }
        // 2) 같은 초로 동률이면 파일명 자연 숫자 비교
        let byName = compareFileNames(lhsAsset, rhsAsset, newestFirst: newestFirst)
        if byName != .orderedSame { return byName }
        // 3) 파일명이 없거나 같으면 기존처럼 localIdentifier 순으로 폴백
        if lhsAsset.localIdentifier == rhsAsset.localIdentifier { return .orderedSame }
        return lhsAsset.localIdentifier < rhsAsset.localIdentifier ? .orderedAscending : .orderedDescending
    }

    private static func flipped(_ result: ComparisonResult) -> ComparisonResult {
        switch result {
        case .orderedAscending: return .orderedDescending
        case .orderedDescending: return .orderedAscending
        default: return .orderedSame
        }
    }
}
