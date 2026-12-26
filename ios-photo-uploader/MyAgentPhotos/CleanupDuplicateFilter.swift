import CoreGraphics
import Foundation
import Photos
import UIKit

/// 기기 후보(같은 촬영 시각(초) · 같은 화소 크기) 안에서 실제로 비슷한 사진인지 가려내는 온디바이스 검증 도우미.
///
/// 같은 초에 저장된 카톡·에어드롭 사진은 서로 다른 장면(밤거리·바다·공연장 등)이어도
/// 시각·화소 크기가 같아 한 묶음으로 잡혔습니다. 후보 묶음(bucket)에 든 소수 사진에 대해서만
/// 작은 로컬 썸네일(64×64)을 읽어 9×8 회색조 `dHash`(64비트)를 계산하고,
/// 해밍 거리가 임계값 이하인 사진끼리만 연결 요소(union-find)로 묶습니다.
/// 보관함 전체를 훑지 않으며, iCloud 에만 있어 로컬 썸네일을 못 읽는 사진은 지문을 nil 로 두어
/// 어떤 무리에도 넣지 않습니다(안전하게 보류 — 잘못 묶지 않음).
enum CleanupDuplicateFilter {
    /// 사진 한 장의 지문 — 64비트 dHash 와 9×8 회색조 표본의 밝기 범위
    struct Fingerprint: Equatable {
        let hash: UInt64
        /// 9×8 회색조 표본의 밝기 범위(max − min, 0~255)
        let contrast: Int
    }

    /// 해밍 거리 임계값 — 64비트 중 8비트(12.5%).
    /// 실제 사진 표본으로 재 보면 같은 사진·재압축 사본·같은 장면은 보통 0~8,
    /// 서로 다른 장면은 보통 25~40 이라 8 이하만 비슷한 사진으로 봅니다(보수적 기준).
    static let hammingThreshold = 8

    /// 단색·거의 단색 사진은 dHash 가 모두 0(또는 모두 1)으로 같아지므로 이 밝기 범위 미만은 비교하지 않습니다.
    static let minimumContrast = 8

    /// 세로 그라데이션만 있는 하늘처럼 비트가 지나치게 치우친 사진도 서로 잘못 묶일 수 있어 제외합니다.
    static let minimumOnes = 4
    static let maximumOnes = 60

    // MARK: dHash · 해밍 거리 · 묶기 (순수 함수)

    /// 9×8 회색조 표본(72개, 행 우선)에서 64비트 dHash 를 계산합니다.
    /// 각 행에서 왼쪽 픽셀이 오른쪽 픽셀보다 밝으면 1 — 8행 × 8비교 = 64비트.
    /// 단색이거나 비트가 지나치게 치우친 표본은 오탐 방지를 위해 nil 을 돌려줍니다.
    static func fingerprint(fromGraySamples samples: [UInt8], width: Int = 9, height: Int = 8) -> Fingerprint? {
        guard width >= 2, height >= 1, samples.count >= width * height else { return nil }
        var minValue = UInt8.max
        var maxValue: UInt8 = 0
        for index in 0..<(width * height) {
            minValue = min(minValue, samples[index])
            maxValue = max(maxValue, samples[index])
        }
        let contrast = Int(maxValue) - Int(minValue)
        guard contrast >= minimumContrast else { return nil }

        var hash: UInt64 = 0
        var bit = 0
        for row in 0..<height {
            let base = row * width
            for column in 0..<(width - 1) {
                if samples[base + column] > samples[base + column + 1] {
                    hash |= (UInt64(1) << UInt64(bit))
                }
                bit += 1
            }
        }
        let ones = hash.nonzeroBitCount
        guard ones >= minimumOnes, ones <= maximumOnes else { return nil }
        return Fingerprint(hash: hash, contrast: contrast)
    }

    /// 두 지문의 해밍 거리 — 서로 다른 비트 수 (0~64)
    static func hammingDistance(_ a: UInt64, _ b: UInt64) -> Int {
        (a ^ b).nonzeroBitCount
    }

    /// 지문이 있는 항목끼리 해밍 거리 <= threshold 인 연결 요소(union-find)를 묶습니다.
    /// - Parameter fingerprints: 원래 순서대로의 지문. nil 인 항목(iCloud 전용·단색 등)은 어떤 무리에도 들어가지 않습니다.
    /// - Returns: 원래 인덱스를 오름차순으로 담은 2장 이상 무리만, 첫 인덱스 순서로 정렬해 돌려줍니다.
    static func clusters(_ fingerprints: [Fingerprint?],
                         threshold: Int = CleanupDuplicateFilter.hammingThreshold) -> [[Int]] {
        let valid = fingerprints.indices.filter { fingerprints[$0] != nil }
        guard valid.count >= 2 else { return [] }

        var parent: [Int: Int] = [:]
        for index in valid { parent[index] = index }

        func root(_ index: Int) -> Int {
            var current = index
            while let next = parent[current], next != current { current = next }
            // 지나온 길을 뿌리로 압축
            var walk = index
            while let next = parent[walk], next != current {
                parent[walk] = current
                walk = next
            }
            return current
        }

        func unite(_ lhs: Int, _ rhs: Int) {
            let a = root(lhs), b = root(rhs)
            guard a != b else { return }
            // 뿌리를 더 작은 인덱스로 고정해 묶음 순서를 결정적으로 만듭니다
            if a < b { parent[b] = a } else { parent[a] = b }
        }

        for i in 0..<(valid.count - 1) {
            guard let left = fingerprints[valid[i]] else { continue }
            for j in (i + 1)..<valid.count {
                guard let right = fingerprints[valid[j]] else { continue }
                if hammingDistance(left.hash, right.hash) <= threshold {
                    unite(valid[i], valid[j])
                }
            }
        }

        var members: [Int: [Int]] = [:]
        for index in valid {
            members[root(index), default: []].append(index)
        }
        return members.values
            .filter { $0.count >= 2 }
            .map { $0.sorted() }
            .sorted { $0[0] < $1[0] }
    }

    // MARK: 사진 보관함 — 로컬 썸네일만 (iCloud 다운로드 없음)

    /// 후보 사진 한 장의 지문을 로컬 썸네일(64×64)에서 읽어 계산합니다.
    /// iCloud 에만 있어 로컬 썸네일을 못 읽거나 단색 등 비교 기준을 못 채우면 nil.
    /// 동기 썸네일 요청이라 `scan()` 의 `Task.detached` 안(메인 스레드 밖)에서만 부릅니다.
    static func fingerprint(for asset: PHAsset) -> Fingerprint? {
        guard let cgImage = thumbnail(for: asset) else { return nil }
        return fingerprint(from: cgImage)
    }

    /// 64×64 로컬 썸네일만 읽습니다. iCloud 에서 내려받지 않으며(`isNetworkAccessAllowed = false`),
    /// 같은 스레드에서 바로 결과를 돌려받습니다(`isSynchronous = true`).
    private static func thumbnail(for asset: PHAsset) -> CGImage? {
        let options = PHImageRequestOptions()
        options.isSynchronous = true
        options.isNetworkAccessAllowed = false
        options.deliveryMode = .fastFormat
        options.resizeMode = .fast
        var result: CGImage?
        PHImageManager.default().requestImage(for: asset, targetSize: CGSize(width: 64, height: 64),
                                              contentMode: .aspectFit, options: options) { image, _ in
            if let image, let cgImage = image.cgImage, result == nil {
                result = cgImage
            }
        }
        return result
    }

    /// CGImage 를 9×8 회색조로 줄여 지문을 계산합니다.
    static func fingerprint(from cgImage: CGImage) -> Fingerprint? {
        let width = 9
        let height = 8
        var samples = [UInt8](repeating: 0, count: width * height)
        let colorSpace = CGColorSpaceCreateDeviceGray()
        let drawn: Bool = samples.withUnsafeMutableBytes { buffer in
            guard let context = CGContext(data: buffer.baseAddress, width: width, height: height,
                                          bitsPerComponent: 8, bytesPerRow: width, space: colorSpace,
                                          bitmapInfo: CGImageAlphaInfo.none.rawValue) else {
                return false
            }
            context.interpolationQuality = .high
            context.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))
            return true
        }
        guard drawn else { return nil }
        return fingerprint(fromGraySamples: samples, width: width, height: height)
    }
}
