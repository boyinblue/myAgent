import CoreGraphics
import CoreImage
import Foundation
import Photos
import UIKit
import Vision

/// 스크린샷 · 문서 목록에 쓰는 사진 한 장
struct CleanupPickItem: Identifiable {
    let id: String              // PHAsset.localIdentifier
    let asset: PHAsset
    let takenAt: Date?
    let lineCount: Int          // 인식된 텍스트 줄 수 (신뢰도 필터 통과분)
    let charCount: Int          // 인식된 문자 수 (신뢰도 필터 통과분)
    let preview: String         // 첫 줄 미리보기
}

/// 온디바이스 OCR 결과 캐시 한 건 (asset.localIdentifier + modificationDate 기준)
struct DocumentOCRRecord: Codable {
    let mod: Double
    let isDocument: Bool
    let lineCount: Int
    let charCount: Int
    let preview: String
}

/// OCR 캐시 파일 본문 — schemaVersion 이 다르면 예전 판별 결과를 버리고 새 기준으로 다시 읽습니다.
struct DocumentOCRCacheFile: Codable {
    let schemaVersion: Int
    let records: [String: DocumentOCRRecord]
}

/// OCR 캐시 파일 (앱 Application Support 안, 기기 밖으로 나가지 않음)
enum DocumentOCRStore {
    /// 판별 기준 버전 — `DocumentCriteria` 가 바뀌면 올립니다.
    /// v1(버전 없는 맵 형식)은 줄 ≥ 5 또는 문자 ≥ 40 기준이라 비문서 오탐이 많았습니다.
    static let schemaVersion = DocumentCriteria.schemaVersion

    private static var fileURL: URL? {
        let fm = FileManager.default
        guard let base = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else { return nil }
        let dir = base.appendingPathComponent("CleanupOCR", isDirectory: true)
        if !fm.fileExists(atPath: dir.path) {
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir.appendingPathComponent("text-scan-cache.json")
    }

    static func load() -> [String: DocumentOCRRecord] {
        guard let url = fileURL, let data = try? Data(contentsOf: url) else { return [:] }
        if let file = try? JSONDecoder().decode(DocumentOCRCacheFile.self, from: data),
           file.schemaVersion == schemaVersion {
            return file.records
        }
        // v1(버전 없는 [id: record] 맵)이거나 다른 버전이면 폐기 → 다음 스캔에서 새 기준으로 전부 다시 판별합니다.
        return [:]
    }

    static func save(_ records: [String: DocumentOCRRecord]) {
        let file = DocumentOCRCacheFile(schemaVersion: schemaVersion, records: records)
        guard let url = fileURL, let data = try? JSONEncoder().encode(file) else { return }
        try? data.write(to: url, options: .atomic)
    }

    /// JSON 인코딩·파일 쓰기를 별도 직렬 큐에서 합니다 (메인 스레드에서 큰 캐시 저장을 기다리지 않도록).
    /// 직렬 큐라 저장 순서는 부른 순서를 그대로 따릅니다.
    private static let saveQueue = DispatchQueue(label: "com.myagent.photos.ocrcache", qos: .utility)

    static func saveInBackground(_ records: [String: DocumentOCRRecord]) {
        saveQueue.async { save(records) }
    }
}

struct DocumentOCRResult {
    let isDocument: Bool
    let lineCount: Int
    let charCount: Int
    let preview: String
}

/// Vision 이 읽은 글자 줄 하나와 판별 재료
struct DocumentOCRLine {
    let text: String
    let confidence: Float   // VNRecognizedText.confidence (0~1)
    let box: CGRect         // VNRecognizedTextObservation.boundingBox — 0~1 정규화, 원점 왼쪽 아래
}

/// 문서 판별 기준 v2
/// v1(줄 ≥ 5 또는 문자 ≥ 40)은 간판·TV 화면·책 표지·배경 글자까지 문서로 잡아 대량 오탐이 났습니다.
/// v2 는 ① 신뢰도 높은 줄만 세고 ② 글자 양을 크게 올리고 ③ 글자 박스 분포(넓이·폭·가운데)를 확인합니다.
enum DocumentCriteria {
    /// OCR 캐시 형식 버전 — 올리면 기기에 저장된 예전 판별 결과를 버리고 새 기준으로 다시 OCR 합니다.
    static let schemaVersion = 2

    // 1) 글자 양: (줄 ≥ 10 이고 글자 ≥ 120) 또는 (글자 ≥ 200 이고 줄 ≥ 6)
    static let minLines = 10
    static let minCharacters = 120
    static let denseMinLines = 6
    static let denseMinCharacters = 200

    // 2) 인식 신뢰도: 나뭇잎·타일 같은 저신뢰 오인식 줄은 버리고 센다
    static let minLineConfidence: Float = 0.4
    static let minAverageConfidence = 0.45
    static let minLineCharacters = 2

    // 3) 글자 영역 분포 — 화면 한쪽 구석의 작은 글자·좁은 띠 글자·흩어진 글자 제외 (화면 대비 0~1 비율)
    static let minVerticalSpan = 0.25     // 글자 영역 세로 폭 ≥ 화면 높이의 25%
    static let minHorizontalSpan = 0.18   // 글자 영역 가로 폭 ≥ 화면 너비의 18%
    static let minTotalBoxArea = 0.05     // 줄 박스 면적 합 ≥ 화면의 5%
    static let minBlockArea = 0.09        // 전체 글자 영역 박스 ≥ 화면의 9%
    static let minBlockFill = 0.12        // 줄 박스 면적 합 / 전체 영역 박스 (드문드문 흩어진 글자 제외)
    static let centerMin = 0.15           // 글자 영역 중심이 화면 가장자리로 치우치지 않을 것
    static let centerMax = 0.85
}

/// 판별에 쓴 특징량 (임계값과 함께 문서 여부를 결정)
struct DocumentOCRFeatures {
    let lineCount: Int
    let charCount: Int
    let averageConfidence: Double
    let verticalSpan: Double
    let horizontalSpan: Double
    let totalBoxArea: Double
    let blockArea: Double
    let blockFill: Double
    let centerX: Double
    let centerY: Double

    var hasEnoughText: Bool {
        (lineCount >= DocumentCriteria.minLines && charCount >= DocumentCriteria.minCharacters)
            || (charCount >= DocumentCriteria.denseMinCharacters && lineCount >= DocumentCriteria.denseMinLines)
    }

    var hasReliableConfidence: Bool {
        lineCount > 0 && averageConfidence >= DocumentCriteria.minAverageConfidence
    }

    var hasDocumentLayout: Bool {
        verticalSpan >= DocumentCriteria.minVerticalSpan
            && horizontalSpan >= DocumentCriteria.minHorizontalSpan
            && totalBoxArea >= DocumentCriteria.minTotalBoxArea
            && blockArea >= DocumentCriteria.minBlockArea
            && blockFill >= DocumentCriteria.minBlockFill
            && centerX >= DocumentCriteria.centerMin && centerX <= DocumentCriteria.centerMax
            && centerY >= DocumentCriteria.centerMin && centerY <= DocumentCriteria.centerMax
    }

    var isDocument: Bool {
        hasEnoughText && hasReliableConfidence && hasDocumentLayout
    }
}

/// 아이폰 안에서만 도는 Vision 텍스트 인식 (서버·네트워크 사용 없음, iCloud에만 있는 사진은 건너뜀)
enum DocumentOCR {
    enum Outcome {
        case recognized(DocumentOCRResult)
        case cloudOnly
        case unreadable
    }

    static func recognize(asset: PHAsset) async -> Outcome {
        let loaded = await loadImage(for: asset)
        guard let image = loaded.image else {
            return loaded.inCloud ? .cloudOnly : .unreadable
        }
        guard let cgImage = Self.cgImage(from: image) else { return .unreadable }
        let result = await Task.detached(priority: .userInitiated) { () -> DocumentOCRResult? in
            DocumentOCR.recognize(cgImage: cgImage)
        }.value
        guard let result else { return .unreadable }
        return .recognized(result)
    }

    // MARK: 이미지 불러오기

    private static func loadImage(for asset: PHAsset) async -> (image: UIImage?, inCloud: Bool) {
        await withCheckedContinuation { (continuation: CheckedContinuation<(image: UIImage?, inCloud: Bool), Never>) in
            let options = PHImageRequestOptions()
            options.deliveryMode = .highQualityFormat
            options.resizeMode = .fast
            options.isNetworkAccessAllowed = false     // iCloud에서 내려받지 않음 (오프라인·네트워크 0)
            options.isSynchronous = false
            let once = ResumeOnce()
            PHImageManager.default().requestImage(
                for: asset, targetSize: CGSize(width: 1280, height: 1280),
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

    private static func cgImage(from image: UIImage) -> CGImage? {
        if let cg = image.cgImage { return cg }
        if let ci = image.ciImage {
            return CIContext().createCGImage(ci, from: ci.extent)
        }
        return nil
    }

    // MARK: Vision

    /// .fast 는 한국어(ko-KR)를 지원하지 않아(Apple 지원 목록: en·fr·it·de·es·pt),
    /// 이 기기의 .fast 가 ko-KR 을 지원하면 .fast 를, 아니면 한글 인식을 위해 .accurate 를 씁니다.
    private static func makeRequest() -> VNRecognizeTextRequest {
        let preferred = ["ko-KR", "en-US"]
        let fastProbe = VNRecognizeTextRequest()
        fastProbe.recognitionLevel = .fast
        let fastSupported = (try? fastProbe.supportedRecognitionLanguages()) ?? []

        let request = VNRecognizeTextRequest()
        if fastSupported.contains("ko-KR") {
            request.recognitionLevel = .fast
            request.recognitionLanguages = preferred.filter { fastSupported.contains($0) }
        } else {
            request.recognitionLevel = .accurate
            let accurateProbe = VNRecognizeTextRequest()
            accurateProbe.recognitionLevel = .accurate
            let accurateSupported = (try? accurateProbe.supportedRecognitionLanguages()) ?? []
            let matched = preferred.filter { accurateSupported.contains($0) }
            request.recognitionLanguages = matched.isEmpty ? preferred : matched
        }
        request.usesLanguageCorrection = false
        return request
    }

    private static func recognize(cgImage: CGImage) -> DocumentOCRResult? {
        let request = makeRequest()
        let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
        do {
            try handler.perform([request])
        } catch {
            if request.recognitionLanguages != ["en-US"] {
                request.recognitionLanguages = ["en-US"]
                do {
                    try handler.perform([request])
                } catch {
                    return nil
                }
            } else {
                return nil
            }
        }
        let lines: [DocumentOCRLine] = (request.results ?? []).compactMap { observation in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { return nil }
            return DocumentOCRLine(text: text, confidence: candidate.confidence, box: observation.boundingBox)
        }
        return classify(lines: lines)
    }

    /// 인식된 줄 전체를 문서 판별 기준 v2로 분류합니다.
    /// - 저신뢰(개별 < 0.4)·짧은 잡음 줄(1자 이하)·기호만 있는 줄은 버리고 줄/글자 수를 셉니다.
    /// - 남은 줄의 평균 신뢰도, 글자 양, 바운딩 박스 분포를 모두 통과해야 문서입니다.
    static func classify(lines: [DocumentOCRLine]) -> DocumentOCRResult {
        let kept = lines.filter { line in
            line.confidence >= DocumentCriteria.minLineConfidence
                && line.text.count >= DocumentCriteria.minLineCharacters
                && line.text.contains(where: { $0.isLetter || $0.isNumber })
        }
        let lineCount = kept.count
        let charCount = kept.reduce(0) { $0 + $1.text.count }
        let averageConfidence = kept.isEmpty
            ? 0
            : Double(kept.reduce(Float(0)) { $0 + $1.confidence }) / Double(kept.count)

        let unit = CGRect(x: 0, y: 0, width: 1, height: 1)
        var block = CGRect.null
        var totalBoxArea = 0.0
        for line in kept {
            let box = line.box.standardized.intersection(unit)
            guard !box.isNull, box.width > 0, box.height > 0 else { continue }
            block = block.union(box)
            totalBoxArea += Double(box.width * box.height)
        }
        let blockArea = block.isNull ? 0 : Double(block.width * block.height)
        let features = DocumentOCRFeatures(
            lineCount: lineCount,
            charCount: charCount,
            averageConfidence: averageConfidence,
            verticalSpan: block.isNull ? 0 : Double(block.height),
            horizontalSpan: block.isNull ? 0 : Double(block.width),
            totalBoxArea: totalBoxArea,
            blockArea: blockArea,
            blockFill: blockArea > 0 ? totalBoxArea / blockArea : 0,
            centerX: block.isNull ? 0 : Double(block.midX),
            centerY: block.isNull ? 0 : Double(block.midY)
        )
        let preview = String((kept.first?.text ?? "").prefix(80))
        return DocumentOCRResult(isDocument: features.isDocument, lineCount: lineCount, charCount: charCount, preview: preview)
    }
}
