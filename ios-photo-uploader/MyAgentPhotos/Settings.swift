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

/// 전송 한 번에 쓰는 설정 값 묶음
struct UploadConfig {
    let serverURL: URL
    let token: String
    let allowCellular: Bool
    let includeVideos: Bool
    let deviceId: String
    let deviceName: String
}

final class AppSettings: ObservableObject {
    static let shared = AppSettings()
    private let defaults = UserDefaults.standard

    @Published var serverURL: String { didSet { defaults.set(serverURL, forKey: "serverURL") } }
    @Published var token: String { didSet { Keychain.set("token", token) } }
    /// 기본값 false = 와이파이에서만 전송
    @Published var allowCellular: Bool { didSet { defaults.set(allowCellular, forKey: "allowCellular") } }
    @Published var includeVideos: Bool { didSet { defaults.set(includeVideos, forKey: "includeVideos") } }
    @Published var deviceName: String { didSet { defaults.set(deviceName, forKey: "deviceName") } }
    @Published var paused: Bool { didSet { defaults.set(paused, forKey: "paused") } }
    let deviceId: String

    private init() {
        serverURL = defaults.string(forKey: "serverURL") ?? ""
        token = Keychain.get("token") ?? ""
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

    var config: UploadConfig? {
        var raw = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while raw.hasSuffix("/") { raw.removeLast() }
        let key = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, !key.isEmpty, let url = URL(string: raw), url.scheme == "http" || url.scheme == "https" else {
            return nil
        }
        let name = deviceName.trimmingCharacters(in: .whitespaces)
        return UploadConfig(serverURL: url, token: key, allowCellular: allowCellular, includeVideos: includeVideos,
                            deviceId: deviceId, deviceName: name.isEmpty ? "iPhone" : name)
    }
}
