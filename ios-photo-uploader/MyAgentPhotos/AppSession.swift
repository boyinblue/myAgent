import SwiftUI

/// 앱 로그인 (대시보드와 같은 아이디·비밀번호). 비밀번호는 저장하지 않고, 서버가 준 세션만 키체인에 둡니다.
/// 백그라운드 사진 전송과 위젯은 기기 토큰으로 돌므로 로그인하지 않아도 계속됩니다.
@MainActor
final class AppSession: ObservableObject {
    static let shared = AppSession()

    struct User: Codable, Equatable {
        let username: String
        let displayName: String
        let role: String

        enum CodingKeys: String, CodingKey {
            case username, role
            case displayName = "display_name"
        }

        var name: String { displayName.isEmpty ? username : displayName }
    }

    struct LoginError: LocalizedError {
        let message: String
        var errorDescription: String? { message }
    }

    private struct Saved: Codable {
        let session: String
        let user: User
    }

    private struct Failure: Decodable {
        let error: String?
        let code: String?
    }

    private static let keychainKey = "appSession"
    @Published private var saved: Saved?
    /// 로그인 화면에 보여 줄 안내 (세션이 끝나 로그인 화면으로 돌아온 경우)
    @Published private(set) var notice: String?

    var user: User? { saved?.user }
    var token: String? { saved?.session }

    private init() {
        if let text = Keychain.get(Self.keychainKey) {
            saved = try? JSONDecoder().decode(Saved.self, from: Data(text.utf8))
        }
    }

    func login(username: String, password: String) async throws {
        guard let routes = AppSettings.shared.apiRoutes, var endpoint = await CleanupAPI.resolveEndpoint(routes) else {
            throw LoginError(message: "먼저 QR 코드로 서버에 연결해 주세요.")
        }
        // 비밀번호는 암호화된 연결로만 보냅니다. 집 주소가 http 면 외부(https) 주소를 씁니다.
        if endpoint.serverURL.scheme?.lowercased() != "https" {
            guard let external = routes.externalURL, external.scheme?.lowercased() == "https" else {
                throw LoginError(message: "비밀번호는 https 주소로만 보냅니다. 서버 설정에 https 주소를 넣어 주세요.")
            }
            endpoint = routes.endpoint(external, external: true)
        }
        var request = Self.request(endpoint, "api/phone/login", method: "POST")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: ["username": username, "password": password])
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.lanTrust.data(for: request)
        } catch {
            throw LoginError(message: "서버에 연결하지 못했습니다.")
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200, let fresh = try? JSONDecoder().decode(Saved.self, from: data) else {
            throw LoginError(message: Self.message(status, data))
        }
        store(fresh)
        notice = nil
    }

    func logout() async {
        if let token, let routes = AppSettings.shared.apiRoutes, let endpoint = await CleanupAPI.resolveEndpoint(routes) {
            var request = Self.request(endpoint, "api/phone/session", method: "DELETE")
            request.setValue(token, forHTTPHeaderField: "X-App-Session")
            _ = try? await URLSession.lanTrust.data(for: request)   // 서버에 닿지 않아도 이 아이폰에서는 로그아웃합니다
        }
        store(nil)
    }

    /// 앱을 열 때 세션이 살아 있는지 확인합니다. 서버에 닿지 않으면 로그인 상태를 그대로 둡니다.
    func verify() async {
        guard let token, let routes = AppSettings.shared.apiRoutes,
              let endpoint = await CleanupAPI.resolveEndpoint(routes) else { return }
        var request = Self.request(endpoint, "api/phone/session", method: "GET")
        request.setValue(token, forHTTPHeaderField: "X-App-Session")
        guard let (data, response) = try? await URLSession.lanTrust.data(for: request) else { return }
        noteResponse(status: (response as? HTTPURLResponse)?.statusCode ?? 0, data: data, sentToken: token)
    }

    /// 서버가 세션이 끝났다고 답하면 로그인 화면으로 돌아갑니다 (기기 토큰이 틀린 401 은 해당하지 않음).
    func noteResponse(status: Int, data: Data, sentToken: String?) {
        guard status == 401, let sentToken, sentToken == token,
              (try? JSONDecoder().decode(Failure.self, from: data))?.code == "login_required" else { return }
        store(nil)
        notice = "로그인이 만료되었습니다. 다시 로그인해 주세요."
    }

    private func store(_ value: Saved?) {
        let text = value.flatMap { try? JSONEncoder().encode($0) }.map { String(decoding: $0, as: UTF8.self) }
        Keychain.set(Self.keychainKey, text ?? "")
        ServerPhotos.clearCaches()   // 다른 계정으로 받은 사진이 남지 않게
        saved = value
    }

    private static func request(_ endpoint: APIEndpoint, _ path: String, method: String) -> URLRequest {
        var request = URLRequest(url: endpoint.serverURL.appendingPathComponent(path))
        request.httpMethod = method
        request.timeoutInterval = 20
        CleanupAPI.applyAuth(&request, endpoint)
        return request
    }

    private static func message(_ status: Int, _ data: Data) -> String {
        let failure = try? JSONDecoder().decode(Failure.self, from: data)
        switch status {
        case 404: return "서버가 아직 앱 로그인을 지원하지 않습니다. 서버를 업데이트해 주세요."
        case 429: return "여러 번 틀려 잠시 막혔습니다. 잠시 뒤 다시 시도해 주세요."
        default: return failure?.error ?? "로그인하지 못했습니다 (HTTP \(status))."
        }
    }
}

/// 로그인했으면 앱 화면, 아니면 로그인 화면
struct RootView: View {
    @ObservedObject private var session = AppSession.shared

    var body: some View {
        if session.user == nil {
            LoginView()
        } else {
            ContentView()
        }
    }
}

struct LoginView: View {
    private enum Field: Hashable { case username, password }

    @EnvironmentObject var settings: AppSettings
    @ObservedObject private var session = AppSession.shared
    @State private var username = ""
    @State private var password = ""
    @State private var working = false
    @State private var error: String?
    @State private var showQRScanner = false
    @FocusState private var focus: Field?

    private var name: String { username.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var connected: Bool { settings.apiRoutes != nil }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("아이디", text: $username)
                        .textContentType(.username)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .focused($focus, equals: .username)
                        .submitLabel(.next)
                        .onSubmit { focus = .password }
                    SecureField("비밀번호", text: $password)
                        .textContentType(.password)
                        .focused($focus, equals: .password)
                        .submitLabel(.go)
                        .onSubmit { submit() }
                } footer: {
                    if let message = error ?? session.notice {
                        Text(message).foregroundStyle(.red)
                    } else {
                        Text("웹 대시보드와 같은 아이디·비밀번호입니다.")
                    }
                }
                Section {
                    Button { submit() } label: {
                        HStack {
                            Text("로그인")
                            if working { Spacer(); ProgressView() }
                        }
                    }
                    .disabled(working || !connected || name.isEmpty || password.isEmpty)
                }
                Section {
                    Button { showQRScanner = true } label: {
                        Label("QR 연결", systemImage: "qrcode.viewfinder")
                    }
                    NavigationLink { ServerSettingsView() } label: {
                        Label("서버", systemImage: "server.rack")
                    }
                } footer: {
                    if !connected { Text("처음이면 대시보드의 QR 코드로 서버에 먼저 연결해 주세요.") }
                }
            }
            .navigationTitle("로그인")
            .sheet(isPresented: $showQRScanner) {
                QRCodePairingSheet().environmentObject(settings)
            }
        }
    }

    private func submit() {
        guard !working, connected, !name.isEmpty, !password.isEmpty else { return }
        working = true
        error = nil
        Task {
            do {
                try await session.login(username: name, password: password)
            } catch {
                self.error = error.localizedDescription
            }
            password = ""
            working = false
        }
    }
}
