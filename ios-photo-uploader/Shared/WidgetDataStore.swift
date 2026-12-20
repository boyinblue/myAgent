import Foundation

/// 메인 앱(MyAgentPhotos)과 위젯 확장(MyAgentPhotosWidget)이 함께 쓰는 App Group 식별자.
/// 메인 앱 번들 ID(com.myagent.photos)에 맞춰 `group.com.myagent.photos` 를 씁니다.
enum WidgetShared {
    static let defaultAppGroup = "group.com.myagent.photos"
    static let defaultExternalURL = "https://angelia-nonpapistic-interregionally.ngrok-free.dev"
    static let officeWidgetKind = "MyAgentOfficeWidget"
    static let photoWidgetKind = "MyAgentPhotoWidget"
    static let recordWidgetKind = "MyAgentRecordWidget"
    /// 홈 화면 ‘🎙 빠른 녹음’ 위젯이 여는 딥링크 (앱이 열리자마자 녹음 시작)
    static let recordDeepLink = "myagentphotos://record"

    /// App Group 이름 후보.
    /// Sideloadly·SideStore 같은 서명 도구는 무료 Apple ID 에서 App Group 이름을 팀 ID 를 붙여 다시 등록하고
    /// Info.plist 의 `ALTAppGroups` 에 적어 둡니다. 있으면 그것부터 쓰고, 없으면 기본 이름을 씁니다.
    static var appGroupCandidates: [String] {
        var names: [String] = []
        if let list = Bundle.main.object(forInfoDictionaryKey: "ALTAppGroups") as? [String] {
            names.append(contentsOf: list)
        } else if let one = Bundle.main.object(forInfoDictionaryKey: "ALTAppGroups") as? String {
            names.append(one)
        }
        names.append(defaultAppGroup)
        var seen = Set<String>()
        return names.filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    /// App Group 진단 결과 — 어느 후보 이름이 실제로 containerURL 을 열었는지 알려 줍니다.
    struct AppGroupDiagnostic {
        let connected: Bool
        let groupName: String?
        let candidates: [String]
    }

    /// ALTAppGroups 후보와 기본 App Group 이름을 차례로 확인해 실제로 열리는 것을 찾습니다.
    /// Sideloadly + 무료 Apple ID 처럼 App Group 권한이 없는 경우 connected = false, groupName = nil.
    static func diagnoseAppGroup() -> AppGroupDiagnostic {
        let candidates = appGroupCandidates
        for name in candidates {
            if FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: name) != nil {
                return AppGroupDiagnostic(connected: true, groupName: name, candidates: candidates)
            }
        }
        return AppGroupDiagnostic(connected: false, groupName: nil, candidates: candidates)
    }

    /// App Group 공유 컨테이너 (권한이 없거나 프로비저닝이 App Group 을 지원하지 않으면 nil)
    static var containerURL: URL? {
        for name in appGroupCandidates {
            if let url = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: name) {
                return url
            }
        }
        return nil
    }

    static var storeDirectory: URL? {
        guard let base = containerURL else { return nil }
        let dir = base.appendingPathComponent("WidgetData", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir
    }

    static var photoDirectory: URL? {
        guard let store = storeDirectory else { return nil }
        let dir = store.appendingPathComponent("Photos", isDirectory: true)
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        }
        return dir
    }
}

/// 메인 앱이 App Group 에 넘겨 주는 위젯용 설정 (위젯 TimelineProvider 가 직접 서버에 물을 때 사용)
struct SharedWidgetConfig: Codable, Equatable {
    var localURL: String        // 집 LAN 주소 (예: https://192.168.0.21)
    var externalURL: String     // 외부 ngrok 주소
    var token: String           // PHONE_UPLOAD_TOKEN (Bearer 기기 토큰)
    var dashboardToken: String  // (선택) 텔레그램 대시보드 링크의 ?token= 값 — 집 밖 위젯 갱신용 세션 쿠키 발급
    var allowCellular: Bool
    var updatedAt: Date?

    static let empty = SharedWidgetConfig(localURL: "", externalURL: "", token: "",
                                          dashboardToken: "", allowCellular: false, updatedAt: nil)

    /// 집 LAN 주소나 외부 주소가 하나라도 있는지
    var hasURL: Bool {
        !localURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || !externalURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
}

/// /api/office 의 직원 한 명
struct OfficeStaff: Codable, Identifiable, Equatable {
    let key: String
    let name: String
    let role: String
    let state: String       // working / sleeping / off
    let detail: String

    var id: String { key }

    var stateLabel: String {
        switch state {
        case "working": return "작업 중"
        case "sleeping": return "취침"
        default: return "퇴근"
        }
    }
}

/// 가상 사무실 위젯이 보여 줄 스냅샷
struct OfficeSnapshot: Codable, Equatable {
    var fetchedAt: Date
    var staff: [OfficeStaff]
    var route: String       // "집 Wi-Fi" / "외부 ngrok"
    var note: String?

    var workingCount: Int { staff.filter { $0.state == "working" }.count }
    var sleepingCount: Int { staff.filter { $0.state == "sleeping" }.count }
    var offCount: Int { staff.filter { $0.state == "off" }.count }

    func member(_ key: String) -> OfficeStaff? { staff.first { $0.key == key } }

    /// 위젯에 보여 줄 주요 직원 (Pixel · Porter · Scribe 먼저)
    var keyStaff: [OfficeStaff] {
        let order = ["pixel", "porter", "scribe", "scout", "crawler", "reel", "cloud", "echo"]
        let ordered = order.compactMap { key in staff.first { $0.key == key } }
        return ordered.isEmpty ? staff : ordered
    }
}

/// 추천 사진 위젯에 넣을 사진 한 장 (민감 사진은 넣지 않습니다)
struct RecommendedPhoto: Codable, Identifiable, Equatable {
    let id: Int
    let takenAt: String?
    let dateText: String?       // "2026.12.14" 처럼 미리 포맷한 촬영일
    let label: String?          // 대표 태그·설명 한 줄 (서버의 label.text)
    let labelKind: String?      // note / folder / tag
    let mediaType: String?
    let duration: Double?
    let width: Int?
    let height: Int?
    let imageFile: String?      // App Group WidgetData/Photos 안의 캐시 파일 이름
}

/// 추천 사진 위젯이 보여 줄 스냅샷
struct PhotoSnapshot: Codable, Equatable {
    var fetchedAt: Date
    var photos: [RecommendedPhoto]
    var route: String
    var note: String?
}

/// App Group 컨테이너 안 파일로 스냅샷·설정·대시보드 세션 쿠키·썸네일을 주고받습니다.
/// (UserDefaults 와 달리 프로세스 사이에 바로 보이고, App Group 이 없으면 nil 을 돌려줘 위젯이 안내 문구를 띄웁니다.)
enum WidgetDataStore {
    private static let encoder: JSONEncoder = {
        let e = JSONEncoder()
        e.dateEncodingStrategy = .iso8601
        return e
    }()

    private static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.dateDecodingStrategy = .iso8601
        return d
    }()

    private static let configName = "config.json"
    private static let officeName = "office.json"
    private static let photosName = "photos.json"
    private static let cookieName = "dashboard-cookie.txt"

    private static func read<T: Decodable>(_ type: T.Type, from name: String) -> T? {
        guard let dir = WidgetShared.storeDirectory else { return nil }
        let url = dir.appendingPathComponent(name)
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? decoder.decode(type, from: data)
    }

    @discardableResult
    private static func write<T: Encodable>(_ value: T, to name: String) -> Bool {
        guard let dir = WidgetShared.storeDirectory else { return false }
        let url = dir.appendingPathComponent(name)
        guard let data = try? encoder.encode(value) else { return false }
        do {
            try data.write(to: url, options: .atomic)
            // 잠긴 화면에서도 위젯이 읽을 수 있게 첫 잠금 해제 뒤 보호 등급으로 둡니다
            try? FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: url.path)
            return true
        } catch {
            return false
        }
    }

    // MARK: 설정

    static func saveConfig(_ config: SharedWidgetConfig) {
        _ = write(config, to: configName)
    }

    static func loadConfig() -> SharedWidgetConfig? {
        read(SharedWidgetConfig.self, from: configName)
    }

    // MARK: 스냅샷

    static func saveOffice(_ snapshot: OfficeSnapshot) {
        _ = write(snapshot, to: officeName)
    }

    static func loadOffice() -> OfficeSnapshot? {
        read(OfficeSnapshot.self, from: officeName)
    }

    static func savePhotos(_ snapshot: PhotoSnapshot) {
        _ = write(snapshot, to: photosName)
    }

    static func loadPhotos() -> PhotoSnapshot? {
        read(PhotoSnapshot.self, from: photosName)
    }

    // MARK: 대시보드 세션 쿠키 (집 밖 ngrok 에서 /api/office·/api/photos 읽기용)

    static func saveCookie(_ cookie: String) {
        guard let dir = WidgetShared.storeDirectory else { return }
        let url = dir.appendingPathComponent(cookieName)
        try? Data(cookie.utf8).write(to: url, options: .atomic)
        try? FileManager.default.setAttributes(
            [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: url.path)
    }

    static func loadCookie() -> String? {
        guard let dir = WidgetShared.storeDirectory else { return nil }
        let url = dir.appendingPathComponent(cookieName)
        guard let data = try? Data(contentsOf: url) else { return nil }
        let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let text, !text.isEmpty else { return nil }
        return text
    }

    static func clearCookie() {
        guard let dir = WidgetShared.storeDirectory else { return }
        try? FileManager.default.removeItem(at: dir.appendingPathComponent(cookieName))
    }

    // MARK: 추천 사진 썸네일 캐시

    static func saveImage(_ data: Data, name: String) -> Bool {
        guard let dir = WidgetShared.photoDirectory else { return false }
        let url = dir.appendingPathComponent(name)
        do {
            try data.write(to: url, options: .atomic)
            try? FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: url.path)
            return true
        } catch {
            return false
        }
    }

    static func loadImage(named name: String) -> Data? {
        guard let dir = WidgetShared.photoDirectory else { return nil }
        return try? Data(contentsOf: dir.appendingPathComponent(name))
    }

    /// 이번 갱신에서 쓰지 않는 예전 썸네일 파일을 지웁니다.
    static func pruneImages(keeping names: [String]) {
        guard let dir = WidgetShared.photoDirectory else { return }
        let keep = Set(names)
        let files = (try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []
        for file in files where !keep.contains(file) {
            try? FileManager.default.removeItem(at: dir.appendingPathComponent(file))
        }
    }
}
