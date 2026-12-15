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

/// myAgent 업로드 API 주소와 토큰
struct APIEndpoint {
    let serverURL: URL
    let token: String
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
    let api: APIEndpoint?       // myAgent 방식이면 필수. 다른 방식에서도 넣어 두면 전송 뒤 대시보드 스캔을 바로 요청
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
    @Published var serverURL: String { didSet { defaults.set(serverURL, forKey: "serverURL") } }
    @Published var token: String { didSet { Keychain.set("token", token) } }
    @Published var remoteHost: String { didSet { defaults.set(remoteHost, forKey: "remoteHost") } }
    @Published var remotePort: String { didSet { defaults.set(remotePort, forKey: "remotePort") } }
    @Published var remoteUser: String { didSet { defaults.set(remoteUser, forKey: "remoteUser") } }
    @Published var remotePassword: String { didSet { Keychain.set("remotePassword", remotePassword) } }
    @Published var smbShare: String { didSet { defaults.set(smbShare, forKey: "smbShare") } }
    @Published var remoteBase: String { didSet { defaults.set(remoteBase, forKey: "remoteBase") } }
    /// 기본값 false = 와이파이에서만 전송
    @Published var allowCellular: Bool { didSet { defaults.set(allowCellular, forKey: "allowCellular") } }
    @Published var includeVideos: Bool { didSet { defaults.set(includeVideos, forKey: "includeVideos") } }
    @Published var deviceName: String { didSet { defaults.set(deviceName, forKey: "deviceName") } }
    @Published var paused: Bool { didSet { defaults.set(paused, forKey: "paused") } }
    let deviceId: String

    private init() {
        transport = TransportKind(rawValue: defaults.string(forKey: "transport") ?? "") ?? .api
        serverURL = defaults.string(forKey: "serverURL") ?? ""
        token = Keychain.get("token") ?? ""
        remoteHost = defaults.string(forKey: "remoteHost") ?? ""
        remotePort = defaults.string(forKey: "remotePort") ?? ""
        remoteUser = defaults.string(forKey: "remoteUser") ?? ""
        remotePassword = Keychain.get("remotePassword") ?? ""
        smbShare = defaults.string(forKey: "smbShare") ?? ""
        remoteBase = defaults.string(forKey: "remoteBase") ?? ""
        allowCellular = defaults.bool(forKey: "allowCellular")
        includeVideos = defaults.object(forKey: "includeVideos") as? Bool ?? true
        deviceName = defaults.string(forKey: "deviceName") ?? UIDevice.current.name
        paused = defaults.bool(forKey: "paused")
        if let id = Keychain.get("deviceId") {
            deviceId = id
        } else {
            let id = UUID().uuidString
            Keychain.set("deviceId", id)
            deviceId = id
        }
    }

    var apiEndpoint: APIEndpoint? {
        var raw = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while raw.hasSuffix("/") { raw.removeLast() }
        let key = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, !key.isEmpty, let url = URL(string: raw), url.scheme == "http" || url.scheme == "https" else {
            return nil
        }
        return APIEndpoint(serverURL: url, token: key)
    }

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
        let api = apiEndpoint
        let remote = remoteConfig
        if transport == .api ? api == nil : remote == nil { return nil }
        let name = deviceName.trimmingCharacters(in: .whitespaces)
        return UploadConfig(transport: transport, api: api, remote: remote, allowCellular: allowCellular,
                            includeVideos: includeVideos, deviceId: deviceId, deviceName: name.isEmpty ? "iPhone" : name)
    }
}
