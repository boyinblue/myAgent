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
    let lineCount: Int          // 인식된 텍스트 줄 수
    let charCount: Int          // 인식된 문자 수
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

/// OCR 캐시 파일 (앱 Application Support 안, 기기 밖으로 나가지 않음)
enum DocumentOCRStore {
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
        return (try? JSONDecoder().decode([String: DocumentOCRRecord].self, from: data)) ?? [:]
    }

    static func save(_ records: [String: DocumentOCRRecord]) {
        guard let url = fileURL, let data = try? JSONEncoder().encode(records) else { return }
        try? data.write(to: url, options: .atomic)
    }
}

struct DocumentOCRResult {
    let isDocument: Bool
    let lineCount: Int
    let charCount: Int
    let preview: String
}

/// 아이폰 안에서만 도는 Vision 텍스트 인식 (서버·네트워크 사용 없음, iCloud에만 있는 사진은 건너뜀)
enum DocumentOCR {
    enum Outcome {
        case recognized(DocumentOCRResult)
        case cloudOnly
        case unreadable
    }

    /// 분류 기준: 인식된 줄 5줄 이상 또는 문자 40자 이상 (서류·영수증·메모)
    static let minLines = 5
    static let minCharacters = 40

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
        let lines: [String] = (request.results ?? [])
            .compactMap { $0.topCandidates(1).first?.string }
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        let text = lines.joined(separator: " ")
        let charCount = text.count
        let lineCount = lines.count
        let isDocument = lineCount >= minLines || charCount >= minCharacters
        let preview = String((lines.first ?? "").prefix(80))
        return DocumentOCRResult(isDocument: isDocument, lineCount: lineCount, charCount: charCount, preview: preview)
    }
}
