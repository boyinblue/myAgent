import Foundation

/// 가상 사무실·추천 사진 위젯이 보여 줄 데이터를 myAgent 서버에서 받아 App Group 저장소에 채웁니다.
/// 메인 앱(위젯 새로고침 버튼·앱 열림·업로드 뒤)과 위젯 TimelineProvider 가 함께 씁니다. (Foundation 만 사용)
///
/// 주소 선택:
///   1) 집 LAN 주소로 `/api/phone/ping` 을 2.5초 안에 짧게 확인
///   2) 응답이 없으면 외부(ngrok) 주소로 자동 전환
/// 인증:
///   - `Authorization: Bearer <PHONE_UPLOAD_TOKEN>` (기기 토큰) 을 항상 함께 보냅니다 (인증 없는 요청 없음).
///   - 외부(ngrok) 주소에는 `ngrok-skip-browser-warning: 1` 헤더를 붙입니다.
///   - 서버는 로그인하지 않은 요청을 모두 막지만, 기기 토큰이 맞으면 위젯이 쓰는 읽기 3가지
///     (`/api/office`, `/api/photos?sort=weight&per_page≤12`, `/api/photos/<id>/image?size=s`)만 열어 줍니다.
///     (집 LAN 로컬 모드·?token= 세션 쿠키만으로는 더 이상 열리지 않습니다.)
///   - 민감 사진은 서버가 기본으로 빼 주고, 응답에 sensitive=true 가 있으면 한 번 더 거릅니다.
enum WidgetDataRefresher {
    static let lanProbeTimeout: TimeInterval = 2.5
    static let requestTimeout: TimeInterval = 12
    static let recommendedCount = 3
    static let fetchPoolSize = 12
    static let rotationInterval: TimeInterval = 6 * 60 * 60   // 6시간마다 추천 풀 안에서 다른 조합

    struct Outcome {
        let route: String
        let officeFresh: Bool
        let photosFresh: Bool
        let office: OfficeSnapshot?
        let photos: PhotoSnapshot?
        /// 추천 사진 썸네일을 파일 이름 → 데이터로 함께 돌려줍니다.
        /// 위젯 TimelineProvider 가 App Group 없이(containerURL == nil)도 바로 그릴 수 있게 합니다.
        let photoImages: [String: Data]
        let message: String
        let error: String?

        init(route: String, officeFresh: Bool, photosFresh: Bool, office: OfficeSnapshot?, photos: PhotoSnapshot?,
             photoImages: [String: Data] = [:], message: String, error: String?) {
            self.route = route
            self.officeFresh = officeFresh
            self.photosFresh = photosFresh
            self.office = office
            self.photos = photos
            self.photoImages = photoImages
            self.message = message
            self.error = error
        }
    }

    private enum RefreshError: LocalizedError {
        case badConfig
        case unauthorized
        case http(Int)
        case badResponse

        var errorDescription: String? {
            switch self {
            case .badConfig: return "서버 주소가 없습니다"
            case .unauthorized: return "권한 없음 (집 밖이면 대시보드 접속 토큰이 필요합니다)"
            case .http(let status): return "HTTP \(status)"
            case .badResponse: return "응답을 읽지 못했습니다"
            }
        }
    }

    private struct Endpoint {
        let base: URL
        let isExternal: Bool
        var label: String { isExternal ? "외부 ngrok" : "집 Wi-Fi" }
    }

    private final class NoRedirectDelegate: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)   // 302 를 따라가지 않고 Set-Cookie(session) 를 직접 읽습니다
        }

        // 이 요청에 한해 사설 LAN 자체 서명 HTTPS 도 허용합니다 (외부 호스트는 기본 검증).
        func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
            LANTrustDelegate.handle(challenge, completionHandler: completionHandler)
        }
    }

    // MARK: - 진입점

    /// App Group 에 저장된 설정(메인 앱이 넘겨 준 것)으로 사무실·추천 사진을 갱신합니다.
    static func refresh() async -> Outcome {
        guard let config = WidgetDataStore.loadConfig() else {
            return missingConfigOutcome()
        }
        return await refresh(config: config)
    }

    /// 설정을 하나도 찾지 못했을 때의 결과.
    /// App Group 이 없으면 위젯 편집(AppIntent)에서 직접 주소·토큰을 넣거나 앱에서 새로고침하라고 안내합니다.
    static func missingConfigOutcome() -> Outcome {
        Outcome(route: "", officeFresh: false, photosFresh: false,
                office: WidgetDataStore.loadOffice(), photos: WidgetDataStore.loadPhotos(),
                message: "App Group 설정을 읽지 못했습니다. 홈 화면 위젯을 길게 눌러 ‘위젯 편집’에서 주소·토큰을 직접 입력해 주세요.",
                error: "설정 없음 · 위젯 편집에서 입력하거나 앱에서 새로고침")
    }

    static func refresh(config: SharedWidgetConfig) async -> Outcome {
        let endpoints = await endpointsToTry(config: config)
        guard !endpoints.isEmpty else {
            return Outcome(route: "", officeFresh: false, photosFresh: false,
                           office: WidgetDataStore.loadOffice(), photos: WidgetDataStore.loadPhotos(),
                           message: "집 LAN 주소나 외부 주소를 설정해 주세요 (위젯 편집 또는 myAgent 앱 설정)", error: "서버 주소 없음")
        }

        var office = WidgetDataStore.loadOffice()
        var photos = WidgetDataStore.loadPhotos()
        var photoImages: [String: Data] = [:]
        var officeFresh = false
        var photosFresh = false
        var usedRoute = ""
        var errors: [String] = []

        for endpoint in endpoints {
            if !officeFresh {
                do {
                    let fresh = try await fetchOffice(endpoint, config: config)
                    WidgetDataStore.saveOffice(fresh)
                    office = fresh
                    officeFresh = true
                    usedRoute = endpoint.label
                } catch {
                    errors.append("사무실(\(endpoint.label)): \(error.localizedDescription)")
                }
            }
            if !photosFresh {
                do {
                    let fresh = try await fetchPhotos(endpoint, config: config)
                    WidgetDataStore.savePhotos(fresh.snapshot)
                    photos = fresh.snapshot
                    photoImages = fresh.images
                    photosFresh = true
                    usedRoute = endpoint.label
                } catch {
                    errors.append("추천 사진(\(endpoint.label)): \(error.localizedDescription)")
                }
            }
            if officeFresh && photosFresh { break }
        }

        if usedRoute.isEmpty { usedRoute = endpoints.first?.label ?? "" }
        let message: String
        if officeFresh && photosFresh {
            message = "사무실·추천 사진 갱신 완료 (\(usedRoute))"
        } else if officeFresh || photosFresh {
            let what = officeFresh ? "사무실" : "추천 사진"
            message = "\(what)만 갱신됨 (\(usedRoute)) · \(errors.joined(separator: " / "))"
        } else {
            message = "갱신 실패 · \(errors.joined(separator: " / "))"
        }
        return Outcome(route: usedRoute, officeFresh: officeFresh, photosFresh: photosFresh,
                       office: office, photos: photos, photoImages: photoImages, message: message,
                       error: (officeFresh && photosFresh) ? nil : errors.joined(separator: " / "))
    }

    // MARK: - 주소 선택 (집 LAN 먼저 → 안 되면 외부 ngrok)

    private static func normalize(_ raw: String) -> URL? {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while text.hasSuffix("/") { text.removeLast() }
        guard !text.isEmpty, let url = URL(string: text),
              let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = url.host, !host.isEmpty else { return nil }
        return url
    }

    private static func endpointsToTry(config: SharedWidgetConfig) async -> [Endpoint] {
        let localURL = normalize(config.localURL)
        let externalURL = normalize(config.externalURL)
        var list: [Endpoint] = []
        var localReachable = false
        if let localURL {
            localReachable = await probe(localURL, config: config)
        }
        if let localURL, localReachable {
            list.append(Endpoint(base: localURL, isExternal: false))
        }
        if let externalURL {
            list.append(Endpoint(base: externalURL, isExternal: true))
        }
        if list.isEmpty, let localURL {
            // 외부 주소가 없으면 집 LAN 주소라도 시도해 오류 내용을 돌려줍니다
            list.append(Endpoint(base: localURL, isExternal: false))
        }
        return list
    }

    /// `/api/phone/ping` 으로 2.5초 안에 HTTP 응답이 오는지만 봅니다 (401·503 이어도 서버는 닿은 것).
    private static func probe(_ base: URL, config: SharedWidgetConfig) async -> Bool {
        var req = URLRequest(url: base.appendingPathComponent("api/phone/ping"))
        req.httpMethod = "GET"
        req.timeoutInterval = lanProbeTimeout
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if !config.token.isEmpty {
            req.setValue("Bearer \(config.token)", forHTTPHeaderField: "Authorization")
        }
        do {
            let (_, response) = try await URLSession.lanTrust.data(for: req)
            return response is HTTPURLResponse
        } catch {
            return false
        }
    }

    // MARK: - HTTP

    private static func requestHeaders(endpoint: Endpoint, config: SharedWidgetConfig, cookie: String?,
                                       accept: String) -> [String: String] {
        var result: [String: String] = ["Accept": accept]
        if !config.token.isEmpty { result["Authorization"] = "Bearer \(config.token)" }
        if endpoint.isExternal { result["ngrok-skip-browser-warning"] = "1" }
        if let cookie, !cookie.isEmpty { result["Cookie"] = cookie }
        return result
    }

    private static func getData(_ endpoint: Endpoint, pathAndQuery: String, config: SharedWidgetConfig,
                                accept: String = "application/json") async throws -> Data {
        guard let url = URL(string: endpoint.base.absoluteString + pathAndQuery) else { throw RefreshError.badConfig }
        var cookie = WidgetDataStore.loadCookie()
        for attempt in 0..<2 {
            var req = URLRequest(url: url)
            req.httpMethod = "GET"
            req.timeoutInterval = requestTimeout
            req.cachePolicy = .reloadIgnoringLocalCacheData
            for (key, value) in requestHeaders(endpoint: endpoint, config: config, cookie: cookie, accept: accept) {
                req.setValue(value, forHTTPHeaderField: key)
            }
            let (data, response) = try await URLSession.lanTrust.data(for: req)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if status == 200 { return data }
            if status == 403, attempt == 0 {
                // 세션이 없거나 만료됨 → 대시보드 접속 토큰으로 세션 쿠키를 새로 받아 한 번 더 시도
                if let fresh = await loginForSession(endpoint: endpoint, config: config) {
                    cookie = fresh
                    continue
                }
            }
            if status == 403 { throw RefreshError.unauthorized }
            throw RefreshError.http(status)
        }
        throw RefreshError.unauthorized
    }

    /// 대시보드 접속 토큰(`/?token=...`)으로 Flask 세션 쿠키를 받아 App Group 에 저장합니다.
    /// (집 밖 ngrok 에서는 세션 쿠키가 있어야 `/api/office`·`/api/photos` 가 열립니다.)
    private static func loginForSession(endpoint: Endpoint, config: SharedWidgetConfig) async -> String? {
        let token = config.dashboardToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !token.isEmpty else { return nil }
        var comps = URLComponents(string: endpoint.base.absoluteString + "/")
        comps?.queryItems = [URLQueryItem(name: "token", value: token)]
        guard let url = comps?.url else { return nil }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = requestTimeout
        if endpoint.isExternal { req.setValue("1", forHTTPHeaderField: "ngrok-skip-browser-warning") }
        let delegate = NoRedirectDelegate()
        do {
            let (_, response) = try await URLSession.lanTrust.data(for: req, delegate: delegate)
            guard let http = response as? HTTPURLResponse, let cookie = sessionCookie(from: http) else { return nil }
            WidgetDataStore.saveCookie(cookie)
            return cookie
        } catch {
            return nil
        }
    }

    /// 응답 헤더의 Set-Cookie 에서 `session=...` 만 꺼냅니다.
    private static func sessionCookie(from response: HTTPURLResponse) -> String? {
        var fields: [String] = []
        if let single = response.value(forHTTPHeaderField: "Set-Cookie") { fields.append(single) }
        for (key, value) in response.allHeaderFields {
            if let key = key as? String, key.lowercased() == "set-cookie", let value = value as? String {
                fields.append(value)
            }
        }
        for field in fields {
            for part in field.components(separatedBy: ",") {
                for kv in part.components(separatedBy: ";") {
                    let item = kv.trimmingCharacters(in: .whitespaces)
                    if item.hasPrefix("session=") && item.count > 8 { return item }
                }
            }
        }
        return nil
    }

    // MARK: - 사무실

    private static func fetchOffice(_ endpoint: Endpoint, config: SharedWidgetConfig) async throws -> OfficeSnapshot {
        let data = try await getData(endpoint, pathAndQuery: "/api/office", config: config)
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let rawStaff = object["staff"] as? [[String: Any]] else { throw RefreshError.badResponse }
        let staff: [OfficeStaff] = rawStaff.compactMap { item in
            guard let key = item["key"] as? String, let name = item["name"] as? String else { return nil }
            return OfficeStaff(key: key, name: name,
                               role: item["role"] as? String ?? "",
                               state: item["state"] as? String ?? "off",
                               detail: item["detail"] as? String ?? "")
        }
        return OfficeSnapshot(fetchedAt: Date(), staff: staff, route: endpoint.label, note: nil)
    }

    // MARK: - 추천 사진

    private struct PhotoItem {
        let id: Int
        let takenAt: String?
        let label: String?
        let labelKind: String?

        init?(_ dict: [String: Any]) {
            guard let id = dict["id"] as? Int else { return nil }
            self.id = id
            takenAt = dict["taken_at"] as? String
            if let labelDict = dict["label"] as? [String: Any] {
                label = labelDict["text"] as? String
                labelKind = labelDict["kind"] as? String
            } else {
                label = nil
                labelKind = nil
            }
        }
    }

    private struct PhotoFetch {
        let snapshot: PhotoSnapshot
        let images: [String: Data]
    }

    private static func fetchPhotos(_ endpoint: Endpoint, config: SharedWidgetConfig) async throws -> PhotoFetch {
        // 서버(/api/photos)는 선호도순을 sort=weight, 장수를 per_page 로 받습니다 (최대 200)
        let query = "/api/photos?sort=weight&per_page=\(fetchPoolSize)"
        let data = try await getData(endpoint, pathAndQuery: query, config: config)
        guard let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let rawItems = object["items"] as? [[String: Any]] else { throw RefreshError.badResponse }
        // 민감 사진은 서버가 기본으로 빼지만 응답에 표시가 있으면 한 번 더 거릅니다
        let pool = rawItems.compactMap { dict -> PhotoItem? in
            if (dict["sensitive"] as? Bool) == true { return nil }
            return PhotoItem(dict)
        }
        guard !pool.isEmpty else { throw RefreshError.badResponse }

        // 상위 추천 풀 안에서 6시간마다 다른 조합이 보이도록 시작 위치를 돌립니다
        let slot = Int(Date().timeIntervalSince1970 / rotationInterval)
        let start = pool.count > recommendedCount ? slot % pool.count : 0
        var picked: [PhotoItem] = []
        for offset in 0..<min(recommendedCount, pool.count) {
            picked.append(pool[(start + offset) % pool.count])
        }

        var photos: [RecommendedPhoto] = []
        var images: [String: Data] = [:]
        for item in picked {
            let imageName = "photo-\(item.id).jpg"
            guard let imageData = try? await getData(endpoint, pathAndQuery: "/api/photos/\(item.id)/image?size=s",
                                                     config: config, accept: "image/*"),
                  !imageData.isEmpty else { continue }
            // App Group 에도 저장해 두고(가능하면), App Group 없이도 바로 그릴 수 있게 메모리로도 넘깁니다.
            _ = WidgetDataStore.saveImage(imageData, name: imageName)
            images[imageName] = imageData
            photos.append(RecommendedPhoto(id: item.id, takenAt: item.takenAt,
                                           dateText: dateText(from: item.takenAt),
                                           label: item.label, labelKind: item.labelKind,
                                           mediaType: nil, duration: nil, width: nil, height: nil,
                                           imageFile: imageName))
        }
        guard !photos.isEmpty else { throw RefreshError.badResponse }
        WidgetDataStore.pruneImages(keeping: photos.compactMap { $0.imageFile })
        let snapshot = PhotoSnapshot(fetchedAt: Date(), photos: photos, route: endpoint.label, note: nil)
        return PhotoFetch(snapshot: snapshot, images: images)
    }

    // MARK: - 날짜 표시

    /// 서버의 taken_at(ISO 8601)을 "2026.12.14" 모양으로 바꿉니다. 실패하면 nil.
    static func dateText(from raw: String?) -> String? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        var date: Date?
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime]
        date = iso.date(from: trimmed)
        if date == nil {
            let isoFraction = ISO8601DateFormatter()
            isoFraction.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            date = isoFraction.date(from: trimmed)
        }
        if date == nil {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
            date = formatter.date(from: trimmed)
        }
        if date == nil {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
            date = formatter.date(from: trimmed)
        }
        guard let date else {
            let head = String(trimmed.prefix(10))
            return head.count == 10 ? head.replacingOccurrences(of: "-", with: ".") : nil
        }
        let out = DateFormatter()
        out.locale = Locale(identifier: "ko_KR")
        out.timeZone = TimeZone.current
        out.dateFormat = "yyyy.MM.dd"
        return out.string(from: date)
    }
}
