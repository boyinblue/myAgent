import Foundation
import UIKit

/// 키체인 (앱을 지웠다 다시 깔아도 남습니다 → 기기 ID가 바뀌지 않아 서버 기록으로 이미 보낸 사진을 알 수 있음)
enum Keychain {
    private static let service = "com.myagent.photos"

    static func get(_ key: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var out: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func set(_ key: String, _ value: String) {
        let base: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
        ]
        SecItemDelete(base as CFDictionary)
        var add = base
        add[kSecValueData as String] = Data(value.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock   // 잠긴 상태의 백그라운드 전송에서도 읽기
        SecItemAdd(add as CFDictionary, nil)
    }
}

/// 사진을 보내는 방식
enum TransportKind: String, CaseIterable, Identifiable {
    case api, smb, sftp, ftp
    var id: String { rawValue }

    var label: String {
        switch self {
        case .api: return "myAgent"
        case .smb: return "SMB"
        case .sftp: return "SFTP"
        case .ftp: return "FTP"
        }
    }

    var defaultPort: Int {
        switch self {
        case .api: return 5000
        case .smb: return 445
        case .sftp: return 22
        case .ftp: return 21
        }
    }
}

/// myAgent 업로드 API 의 한 주소 (집 LAN 또는 외부 ngrok)
struct APIEndpoint {
    let serverURL: URL
    let token: String
    let isExternal: Bool     // true 면 ngrok-skip-browser-warning 헤더를 붙입니다
}

/// 집 LAN 주소와 외부(ngrok) 주소를 함께 가진 API 설정.
/// 업로드·핑·서버 기록 조회 때 집 LAN 주소를 짧게 확인하고, 응답이 없으면 외부 주소로 자동 전환합니다.
struct APIRoutes {
    let localURL: URL?
    let externalURL: URL?
    let token: String

    var hasAnyURL: Bool { localURL != nil || externalURL != nil }

    func endpoint(_ url: URL, external: Bool) -> APIEndpoint {
        APIEndpoint(serverURL: url, token: token, isExternal: external)
    }

    /// 주소 하나만 쓰는 경우(설정 확인 등)의 기본 주소: 집 LAN 먼저
    var preferred: APIEndpoint? {
        if let localURL { return endpoint(localURL, external: false) }
        if let externalURL { return endpoint(externalURL, external: true) }
        return nil
    }

    /// "https://host/" → URL. http/https 가 아니거나 호스트가 없으면 nil.
    static func normalize(_ raw: String) -> URL? {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while text.hasSuffix("/") { text.removeLast() }
        guard !text.isEmpty, let url = URL(string: text),
              let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = url.host, !host.isEmpty else { return nil }
        return url
    }
}

/// SMB·SFTP·FTP 서버 접속 정보
struct RemoteConfig {
    let kind: TransportKind
    let host: String
    let port: Int
    let user: String
    let password: String
    let share: String       // SMB 공유 이름
    let basePath: String    // 이 폴더 아래 <기기 이름>/<연>/<월>/ 에 저장
}

/// 전송 한 번에 쓰는 설정 값 묶음
struct UploadConfig {
    let transport: TransportKind
    let api: APIRoutes?         // myAgent 방식이면 필수. 다른 방식에서도 넣어 두면 전송 뒤 대시보드 스캔을 바로 요청
    let remote: RemoteConfig?   // SMB·SFTP·FTP 방식이면 필수
    let allowCellular: Bool
    let includeVideos: Bool
    let deviceId: String
    let deviceName: String
}

final class AppSettings: ObservableObject {
    static let shared = AppSettings()
    private let defaults = UserDefaults.standard

    @Published var transport: TransportKind { didSet { defaults.set(transport.rawValue, forKey: "transport") } }
    /// 집 LAN 주소 (예: https://192.168.0.21 또는 http://192.168.0.21:5000)
    @Published var serverURL: String {
        didSet { defaults.set(serverURL, forKey: "serverURL"); WidgetBridge.syncSettings() }
    }
    /// 집 밖에서 쓰는 외부(ngrok) 주소. 비워 두면 집 LAN 주소만 씁니다.
    @Published var externalURL: String {
        didSet { defaults.set(externalURL, forKey: "externalURL"); WidgetBridge.syncSettings() }
    }
    /// 업로드 API 기기 토큰 (PHONE_UPLOAD_TOKEN)
    @Published var token: String {
        didSet { Keychain.set("token", token); WidgetBridge.syncSettings() }
    }
    /// (선택) 위젯이 집 밖에서도 /api/office·/api/photos 를 읽을 때 쓰는 대시보드 접속 토큰 (텔레그램 링크의 ?token= 값)
    @Published var dashboardToken: String {
        didSet { Keychain.set("dashboardToken", dashboardToken); WidgetBridge.syncSettings() }
    }
    @Published var remoteHost: String { didSet { defaults.set(remoteHost, forKey: "remoteHost") } }
    @Published var remotePort: String { didSet { defaults.set(remotePort, forKey: "remotePort") } }
    @Published var remoteUser: String { didSet { defaults.set(remoteUser, forKey: "remoteUser") } }
    @Published var remotePassword: String { didSet { Keychain.set("remotePassword", remotePassword) } }
    @Published var smbShare: String { didSet { defaults.set(smbShare, forKey: "smbShare") } }
    @Published var remoteBase: String { didSet { defaults.set(remoteBase, forKey: "remoteBase") } }
    /// 기본값 false = 와이파이에서만 전송
    @Published var allowCellular: Bool {
        didSet { defaults.set(allowCellular, forKey: "allowCellular"); WidgetBridge.syncSettings() }
    }
    @Published var includeVideos: Bool { didSet { defaults.set(includeVideos, forKey: "includeVideos") } }
    /// 전송이 진행되는 동안 화면 자동 잠금을 막습니다 (기본값 true). 끄면 화면 잠금 시 사진 내보내기가 멈출 수 있습니다.
    @Published var keepScreenOn: Bool { didSet { defaults.set(keepScreenOn, forKey: "keepScreenOn") } }
    @Published var deviceName: String { didSet { defaults.set(deviceName, forKey: "deviceName") } }
    @Published var paused: Bool { didSet { defaults.set(paused, forKey: "paused") } }
    /// 음성 감지 녹음 — 말소리가 1초간 없으면 자동 대기, 말하면 자동 재개, 5분간 무음이면 자동 종료·전송 (기본값 true)
    @Published var voiceAutoPause: Bool { didSet { defaults.set(voiceAutoPause, forKey: "voiceAutoPause") } }
    let deviceId: String

    private init() {
        transport = TransportKind(rawValue: defaults.string(forKey: "transport") ?? "") ?? .api
        serverURL = defaults.string(forKey: "serverURL") ?? ""
        externalURL = defaults.string(forKey: "externalURL") ?? WidgetShared.defaultExternalURL
        token = Keychain.get("token") ?? ""
        dashboardToken = Keychain.get("dashboardToken") ?? ""
        remoteHost = defaults.string(forKey: "remoteHost") ?? ""
        remotePort = defaults.string(forKey: "remotePort") ?? ""
        remoteUser = defaults.string(forKey: "remoteUser") ?? ""
        remotePassword = Keychain.get("remotePassword") ?? ""
        smbShare = defaults.string(forKey: "smbShare") ?? ""
        remoteBase = defaults.string(forKey: "remoteBase") ?? ""
        allowCellular = defaults.bool(forKey: "allowCellular")
        includeVideos = defaults.object(forKey: "includeVideos") as? Bool ?? true
        keepScreenOn = defaults.object(forKey: "keepScreenOn") as? Bool ?? true
        deviceName = defaults.string(forKey: "deviceName") ?? UIDevice.current.name
        paused = defaults.bool(forKey: "paused")
        voiceAutoPause = defaults.object(forKey: "voiceAutoPause") as? Bool ?? true
        if let id = Keychain.get("deviceId") {
            deviceId = id
        } else {
            let id = UUID().uuidString
            Keychain.set("deviceId", id)
            deviceId = id
        }
    }

    /// 집 LAN 주소와 외부(ngrok) 주소, 기기 토큰. 주소가 하나도 없거나 토큰이 비면 nil.
    var apiRoutes: APIRoutes? {
        let key = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !key.isEmpty else { return nil }
        let local = APIRoutes.normalize(serverURL)
        let external = APIRoutes.normalize(externalURL)
        guard local != nil || external != nil else { return nil }
        return APIRoutes(localURL: local, externalURL: external, token: key)
    }

    /// 주소 하나만 필요할 때(표시용): 집 LAN 주소 먼저
    var apiEndpoint: APIEndpoint? { apiRoutes?.preferred }

    var remoteConfig: RemoteConfig? {
        guard transport != .api else { return nil }
        let host = remoteHost.trimmingCharacters(in: .whitespacesAndNewlines)
        let user = remoteUser.trimmingCharacters(in: .whitespacesAndNewlines)
        let share = smbShare.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !host.isEmpty, transport == .ftp || !user.isEmpty, transport != .smb || !share.isEmpty else { return nil }
        var base = remoteBase.trimmingCharacters(in: .whitespacesAndNewlines)
        while base.count > 1 && base.hasSuffix("/") { base.removeLast() }
        return RemoteConfig(kind: transport, host: host,
                            port: Int(remotePort.trimmingCharacters(in: .whitespaces)) ?? transport.defaultPort,
                            user: user.isEmpty ? "anonymous" : user, password: remotePassword, share: share,
                            basePath: base.isEmpty ? "iPhone" : base)
    }

    /// 지금 고른 방식으로 보낼 수 있으면 설정 묶음, 아니면 nil
    var config: UploadConfig? {
        let api = apiRoutes
        let remote = remoteConfig
        if transport == .api ? api == nil : remote == nil { return nil }
        let name = deviceName.trimmingCharacters(in: .whitespaces)
        return UploadConfig(transport: transport, api: api, remote: remote, allowCellular: allowCellular,
                            includeVideos: includeVideos, deviceId: deviceId, deviceName: name.isEmpty ? "iPhone" : name)
    }
}
