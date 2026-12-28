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
        guard let routes = AppSettings.shared.apiRoutes else {
            throw LoginError(message: "먼저 QR 코드로 서버에 연결해 주세요.")
        }
        let endpoint = try await Self.loginEndpoint(routes)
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

    /// 비밀번호를 보낼 주소: 암호화된 연결(https)이고 우리 서버가 답하는 곳. 집 주소를 먼저 봅니다.
    /// 집 주소가 http 로 적혀 있어도 같은 컴퓨터의 https 를 써 봅니다.
    /// 꺼진 ngrok 주소처럼 다른 서버가 답하는 곳에는 비밀번호를 보내지 않습니다.
    private static func loginEndpoint(_ routes: APIRoutes) async throws -> APIEndpoint {
        var candidates: [APIEndpoint] = []
        if let local = routes.localURL {
            var parts = URLComponents(url: local, resolvingAgainstBaseURL: false)
            if parts?.scheme?.lowercased() != "https" {
                parts?.scheme = "https"
                parts?.port = nil
            }
            if let url = parts?.url { candidates.append(routes.endpoint(url, external: false)) }
        }
        if let external = routes.externalURL, external.scheme?.lowercased() == "https" {
            candidates.append(routes.endpoint(external, external: true))
        }
        var outdated = false
        for endpoint in candidates {
            var request = Self.request(endpoint, "api/phone/session", method: "GET")
            request.timeoutInterval = 5
            guard let (data, response) = try? await URLSession.lanTrust.data(for: request),
                  (try? JSONSerialization.jsonObject(with: data)) is [String: Any] else { continue }
            if (response as? HTTPURLResponse)?.statusCode == 401 { return endpoint }   // 로그인 전이면 401 이 정상
            outdated = true
        }
        throw LoginError(message: outdated
            ? "서버가 로그인 요청을 처리하지 못했습니다. 대시보드가 켜져 있는지 확인해 주세요."
            : "https 로 서버에 연결하지 못했습니다. ‘QR 연결’로 주소를 새로 받아 주세요.")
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
