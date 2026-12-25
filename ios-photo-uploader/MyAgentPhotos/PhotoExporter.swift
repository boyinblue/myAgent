import CryptoKit
import Foundation
import Photos

struct ExportedFile {
    let url: URL
    let fileName: String
    let sha256: String
    let size: Int64
}

enum UploadError: LocalizedError {
    case noResource
    case server(String)

    var errorDescription: String? {
        switch self {
        case .noResource: return "원본 파일을 찾지 못했습니다"
        case .server(let msg): return msg
        }
    }
}

/// 사진 보관함의 원본 파일(HEIC/JPG/DNG/MOV …)을 앱의 임시 폴더(Outbox)로 꺼냅니다.
/// 편집한 사진도 원본을 보냅니다. 라이브 포토는 사진 부분만 보냅니다.
enum PhotoExporter {
    /// 앱 임시 폴더(Outbox) — 한 번만 찾아 두어 잦은 호출에서도 파일 시스템을 보지 않습니다
    static let outbox: URL = {
        let dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent("Outbox")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }()

    static func primaryResource(for asset: PHAsset) -> PHAssetResource? {
        let resources = PHAssetResource.assetResources(for: asset)
        let wanted: [PHAssetResourceType] = asset.mediaType == .video
            ? [.video, .fullSizeVideo]
            : [.photo, .alternatePhoto, .fullSizePhoto]
        for type in wanted {
            if let r = resources.first(where: { $0.type == type }) { return r }
        }
        return resources.first
    }

    /// iCloud에만 있는 원본은 내려받습니다 (와이파이 전용 설정이면 와이파이일 때만 여기까지 옵니다).
    static func export(_ asset: PHAsset) async throws -> ExportedFile {
        guard let resource = primaryResource(for: asset) else { throw UploadError.noResource }
        let dest = outbox.appendingPathComponent(UUID().uuidString)
        let options = PHAssetResourceRequestOptions()
        options.isNetworkAccessAllowed = true
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            PHAssetResourceManager.default().writeData(for: resource, toFile: dest, options: options) { error in
                if let error { cont.resume(throwing: error) } else { cont.resume() }
            }
        }
        do {
            let (sha, size) = try hash(dest)
            return ExportedFile(url: dest, fileName: resource.originalFilename, sha256: sha, size: size)
        } catch {
            try? FileManager.default.removeItem(at: dest)
            throw error
        }
    }

    static func hash(_ url: URL) throws -> (String, Int64) {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        var size: Int64 = 0
        while true {
            let chunk = try autoreleasepool { try handle.read(upToCount: 1 << 20) } ?? Data()
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
            size += Int64(chunk.count)
        }
        return (hasher.finalize().map { String(format: "%02x", $0) }.joined(), size)
    }
}
