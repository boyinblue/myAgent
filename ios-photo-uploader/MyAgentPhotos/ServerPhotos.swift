import Foundation
import UIKit

/// 서버 앨범 하나 (연도 "2026" · 월 "2026-12" · 주제 "<앨범 id>")
struct ServerAlbum: Decodable, Identifiable, Hashable {
    let key: String
    let title: String
    let count: Int
    let cover: Int?
    var id: String { key }
}

struct ServerAlbums: Decodable {
    let years: [ServerAlbum]
    let months: [ServerAlbum]
    let topics: [ServerAlbum]
}

struct ServerPhoto: Decodable, Identifiable, Hashable {
    let id: Int
    let video: Bool
    /// GIF·움직이는 그림 — 크게 보기에서 원본을 받아 움직이게 보여 줍니다 (예전 서버 응답에는 없을 수 있음)
    let gif: Bool?
    /// 민감한 사진 — 검색 결과에만 나오며 서버가 흐린 그림만 줍니다
    let sensitive: Bool?

    var isGIF: Bool { gif == true }
    var isSensitive: Bool { sensitive == true }
}

struct ServerPhotoPage: Decodable {
    let items: [ServerPhoto]
}

/// 사진 한 장의 속성 — 기기 토큰 GET /api/phone/photos/<id> (앱의 '속성 보기' 시트)
struct ServerPhotoDetail: Decodable {
    let id: Int
    let filename: String?
    let relPath: String?
    let media: String?
    let takenAt: String?
    let width: Int?
    let height: Int?
    let sizeBytes: Int?
    let format: String?
    let mediaType: String?
    let kind: String?
    let isGif: Bool?
    let duration: Double?
    let cameraModel: String?
    let liked: Bool?
    let note: String?
    let tags: [String]?
    let fileCount: Int?
    let gpsLatitude: Double?
    let gpsLongitude: Double?

    enum CodingKeys: String, CodingKey {
        case id, filename, media, width, height, format, duration, liked, note, tags, kind
        case relPath = "rel_path"
        case takenAt = "taken_at"
        case sizeBytes = "size_bytes"
        case mediaType = "media_type"
        case isGif = "is_gif"
        case cameraModel = "camera_model"
        case fileCount = "file_count"
        case gpsLatitude = "gps_latitude"
        case gpsLongitude = "gps_longitude"
    }
}

/// POST /api/phone/photos/<id>/delete 응답 — 서버 휴지통(.photo_trash)으로 옮긴 결과
struct ServerPhotoDeleteResult: Decodable {
    let success: Bool?
    let photoId: Int?
    let moved: Int?
    let deletedPhotoIds: [Int]?

    enum CodingKeys: String, CodingKey {
        case success, moved
        case photoId = "photo_id"
        case deletedPhotoIds = "deleted_photo_ids"
    }
}

enum ServerPhotoError: Error {
    case notConfigured
    case converting      // 아이폰용으로 변환 중인 동영상 — 잠시 뒤 다시
    case alreadyGone     // 다른 곳에서 이미 정리된 사진
    case http(Int)
    case badData
}

/// 서버의 앨범·사진을 읽습니다 (기기 토큰 Bearer, 집 LAN → 외부 주소 자동 전환).
/// 사진 속성 보기·원본 받기·서버 휴지통으로 옮기기(삭제)도 여기서 합니다.
@MainActor
enum ServerPhotos {
    private struct Failure: Decodable { let code: String? }

    private static let endpointLife: TimeInterval = 60
    private static var cached: (key: String, endpoint: APIEndpoint, at: Date)?
    private static var resolving: Task<APIEndpoint?, Never>?

    private static let session: URLSession = {
        let config = URLSessionConfiguration.default
        config.urlCache = URLCache(memoryCapacity: 16 << 20, diskCapacity: 300 << 20)   // 한 번 본 사진은 다시 받지 않게
        config.waitsForConnectivity = false
        return URLSession(configuration: config, delegate: LANTrustDelegate.shared, delegateQueue: nil)
    }()

    private static let memory: NSCache<NSString, UIImage> = {
        let cache = NSCache<NSString, UIImage>()
        cache.totalCostLimit = 120 << 20
        return cache
    }()

    // MARK: 읽기

    static func json<T: Decodable>(_ type: T.Type, _ path: String, _ query: [String: String] = [:]) async throws -> T {
        let raw = try await fetch(path, query, useCache: false)
        return try JSONDecoder().decode(type, from: raw)
    }

    static func image(_ id: Int, large: Bool) async throws -> UIImage {
        let size = large ? "l" : "s"
        let key = "\(id)-\(size)" as NSString
        if let hit = memory.object(forKey: key) { return hit }
        let raw = try await fetch("api/phone/photos/\(id)/image", ["size": size], useCache: true)
        guard let image = await decode(raw) else { throw ServerPhotoError.badData }
        memory.setObject(image, forKey: key, cost: Int(image.size.width * image.size.height * image.scale * image.scale * 4))
        return image
    }

    /// 민감한 사진의 흐린 미리보기 (서버가 흐리게 만들어 보내고, 아이폰 디스크에 남기지 않습니다)
    static func blurred(_ id: Int) async throws -> UIImage {
        let raw = try await fetch("api/phone/photos/\(id)/blurred", [:], useCache: false)
        guard let image = await decode(raw) else { throw ServerPhotoError.badData }
        return image
    }

    /// 받아 둔 사진을 모두 비웁니다 (로그인·로그아웃 때)
    static func clearCaches() {
        memory.removeAllObjects()
        session.configuration.urlCache?.removeAllCachedResponses()
        clearVideos()
    }

    /// 사진 원본 파일 그대로 (GIF 는 움직이는 원본 · 동영상도 원본). 서버에 남은 대표 사진을 보관함에 저장할 때 씁니다.
    static func raw(_ id: Int) async throws -> Data {
        try await fetch("api/phone/photos/\(id)/raw", [:], useCache: false)
    }

    /// 사진 한 장의 속성 (파일명·촬영일시·해상도·용량·경로·형식/GIF·태그·메모·좋아요·촬영 위치)
    static func detail(_ id: Int) async throws -> ServerPhotoDetail {
        try await json(ServerPhotoDetail.self, "api/phone/photos/\(id)")
    }

    /// 사진을 서버 휴지통으로 옮깁니다 (되돌릴 수 있는 정리함 이동 — 영구 삭제 아님)
    static func delete(_ id: Int) async throws -> ServerPhotoDeleteResult {
        let raw = try await post("api/phone/photos/\(id)/delete")
        return try JSONDecoder().decode(ServerPhotoDeleteResult.self, from: raw)
    }

    /// GIF·움직이는 그림의 원본을 받아 프레임이 살아 있는 UIImage 로 돌려줍니다.
    static func animatedImage(_ id: Int) async throws -> UIImage {
        let data = try await raw(id)
        guard let image = UIImage(data: data) else { throw ServerPhotoError.badData }
        return image
    }

    /// 큰 원본 파일(동영상 등)을 임시 폴더로 내려받아 파일 주소를 돌려줍니다 — 사진 보관함에 저장할 때 씁니다.
    static func rawFile(_ id: Int, fileExtension: String = "") async throws -> URL {
        let request = try await makeRequest("api/phone/photos/\(id)/raw", [:], useCache: false)
        let (temp, response) = try await session.download(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            try? FileManager.default.removeItem(at: temp)
            throw ServerPhotoError.http(status)
        }
        try FileManager.default.createDirectory(at: rawFolder, withIntermediateDirectories: true)
        let ext = fileExtension.trimmingCharacters(in: CharacterSet(charactersIn: ". ")).lowercased()
        let dest = rawFolder.appendingPathComponent(ext.isEmpty ? "\(id)-\(UUID().uuidString)" : "\(id)-\(UUID().uuidString).\(ext)")
        try? FileManager.default.removeItem(at: dest)
        try FileManager.default.moveItem(at: temp, to: dest)
        return dest
    }

    /// 동영상을 임시 폴더로 받아 재생할 파일 주소를 돌려줍니다.
    /// (AVPlayer 는 집 서버의 자체 서명 인증서를 받아들이지 않아 바로 이어 보기를 쓰지 않습니다)
    static func video(_ id: Int) async throws -> URL {
        let dest = videoFolder.appendingPathComponent("\(id).mov")
        if FileManager.default.fileExists(atPath: dest.path) { return dest }
        let request = try await makeRequest("api/phone/photos/\(id)/video", [:], useCache: false)
        let (temp, response) = try await session.download(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            try? FileManager.default.removeItem(at: temp)
            throw status == 202 ? ServerPhotoError.converting : ServerPhotoError.http(status)
        }
        try FileManager.default.createDirectory(at: videoFolder, withIntermediateDirectories: true)
        try? FileManager.default.removeItem(at: dest)
        try FileManager.default.moveItem(at: temp, to: dest)
        return dest
    }

    /// 지난번에 본 동영상·임시 원본 파일을 지웁니다 (앱을 새로 열 때 한 번).
    nonisolated static func clearVideos() {
        try? FileManager.default.removeItem(at: videoFolder)
        try? FileManager.default.removeItem(at: rawFolder)
    }

    // MARK: 도우미

    nonisolated private static var videoFolder: URL {
        FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent("ServerVideos")
    }

    nonisolated private static var rawFolder: URL {
        FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].appendingPathComponent("ServerRaw")
    }

    nonisolated private static func decode(_ data: Data) async -> UIImage? {
        guard let image = UIImage(data: data) else { return nil }
        return await image.byPreparingForDisplay() ?? image
    }

    private static func fetch(_ path: String, _ query: [String: String], useCache: Bool) async throws -> Data {
        let request = try await makeRequest(path, query, useCache: useCache)
        do {
            let (data, response) = try await session.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            AppSession.shared.noteResponse(status: status, data: data, sentToken: request.value(forHTTPHeaderField: "X-App-Session"))
            guard status == 200 else { throw ServerPhotoError.http(status) }
            return data
        } catch let error as URLError where error.code != .cancelled {
            cached = nil   // 집을 나왔거나 들어왔을 수 있으니 다음에는 주소를 다시 고릅니다
            throw error
        }
    }

    /// 본문 없이 POST (기기 토큰 인증은 makeRequest 가 붙입니다)
    private static func post(_ path: String, _ query: [String: String] = [:]) async throws -> Data {
        var request = try await makeRequest(path, query, useCache: false)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data("{}".utf8)
        do {
            let (data, response) = try await session.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            AppSession.shared.noteResponse(status: status, data: data, sentToken: request.value(forHTTPHeaderField: "X-App-Session"))
            if status == 409, (try? JSONDecoder().decode(Failure.self, from: data))?.code == "already_missing" {
                throw ServerPhotoError.alreadyGone
            }
            guard status == 200 else { throw ServerPhotoError.http(status) }
            return data
        } catch let error as URLError where error.code != .cancelled {
            cached = nil
            throw error
        }
    }

    private static func makeRequest(_ path: String, _ query: [String: String], useCache: Bool) async throws -> URLRequest {
        let endpoint = try await currentEndpoint()
        var parts = URLComponents(url: endpoint.serverURL.appendingPathComponent(path), resolvingAgainstBaseURL: false)
        if !query.isEmpty { parts?.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        guard let url = parts?.url else { throw ServerPhotoError.notConfigured }
        var request = URLRequest(url: url)
        request.timeoutInterval = 60
        request.cachePolicy = useCache ? .useProtocolCachePolicy : .reloadIgnoringLocalCacheData
        CleanupAPI.applyAuth(&request, endpoint)
        if let token = AppSession.shared.token { request.setValue(token, forHTTPHeaderField: "X-App-Session") }
        return request
    }

    private static func currentEndpoint() async throws -> APIEndpoint {
        guard let routes = AppSettings.shared.apiRoutes else { throw ServerPhotoError.notConfigured }
        let key = [routes.localURL?.absoluteString ?? "", routes.externalURL?.absoluteString ?? "", routes.token].joined(separator: "|")
        if let cached, cached.key == key, Date().timeIntervalSince(cached.at) < endpointLife { return cached.endpoint }
        // 썸네일 여러 장이 한꺼번에 물어도 주소 확인은 한 번만 합니다
        let task = resolving ?? Task { await CleanupAPI.resolveEndpoint(routes) }
        resolving = task
        let found = await task.value
        resolving = nil
        guard let found else { throw ServerPhotoError.notConfigured }
        cached = (key: key, endpoint: found, at: Date())
        return found
    }
}
