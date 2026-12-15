import AMSMB2
import Citadel
import Foundation
import Network
import NIOCore
import NIOSSH

/// 지금까지 보낸 바이트 수를 알립니다. false 를 돌려주면 전송을 멈춥니다 (일시 정지).
typealias TransferProgress = @Sendable (_ sentBytes: Int64) -> Bool

/// 다른 스레드에서 진행 중인 전송을 멈추게 하는 표시
final class TransferControl: @unchecked Sendable {
    private let lock = NSLock()
    private var cancelled = false

    func cancel() {
        lock.lock()
        cancelled = true
        lock.unlock()
    }

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }
}

/// SMB·SFTP·FTP 서버에 파일을 올리는 공통 인터페이스.
/// 올릴 때는 "<이름>.part" 로 쓴 뒤 이름을 바꿔, 중간에 끊긴 파일이 완성본으로 보이지 않게 합니다.
protocol RemoteStore: AnyObject {
    func connect() async throws
    /// 파일이 있으면 크기, 없으면 nil
    func size(of path: String) async -> Int64?
    /// 경로의 폴더들을 차례로 만듭니다 (이미 있으면 그대로)
    func makeDirectories(_ path: String) async
    /// 중간에 멈추면 CancellationError 를 던지고, 완성된 이름의 파일은 남기지 않습니다
    func upload(_ local: URL, to path: String, progress: @escaping TransferProgress) async throws
    func close() async
}

enum RemoteError: LocalizedError {
    case badAddress
    case notConnected
    case hostKeyChanged(String)
    case ftp(String)

    var errorDescription: String? {
        switch self {
        case .badAddress: return "서버 주소가 올바르지 않습니다"
        case .notConnected: return "서버에 연결되어 있지 않습니다"
        case .hostKeyChanged(let host): return "\(host) 의 SSH 호스트 키가 처음 접속 때와 다릅니다. 서버를 바꿨다면 설정에서 ‘호스트 키 초기화’를 누르세요"
        case .ftp(let msg): return "FTP: \(msg)"
        }
    }
}

extension RemoteConfig {
    func makeStore() throws -> RemoteStore {
        switch kind {
        case .smb: return try SMBStore(self)
        case .sftp: return SFTPStore(self)
        case .ftp: return FTPStore(self)
        case .api: throw RemoteError.badAddress
        }
    }
}

/// "a/b/c" → ["a", "a/b", "a/b/c"] (절대 경로면 "/a", "/a/b" …)
func pathPrefixes(_ path: String) -> [String] {
    let absolute = path.hasPrefix("/")
    let parts = path.split(separator: "/").map(String.init)
    return parts.indices.map { i in (absolute ? "/" : "") + parts[0...i].joined(separator: "/") }
}

// MARK: - SMB (윈도우 공유 폴더, 라즈베리파이 Samba, NAS)

final class SMBStore: RemoteStore {
    private let manager: SMB2Manager
    private let share: String

    init(_ cfg: RemoteConfig) throws {
        var comps = URLComponents()
        comps.scheme = "smb"
        comps.host = cfg.host
        if cfg.port != TransportKind.smb.defaultPort { comps.port = cfg.port }
        let credential = URLCredential(user: cfg.user, password: cfg.password, persistence: .forSession)
        guard let url = comps.url, let manager = SMB2Manager(url: url, credential: credential) else {
            throw RemoteError.badAddress
        }
        self.manager = manager
        share = cfg.share
    }

    private func clean(_ path: String) -> String {
        var p = path
        while p.hasPrefix("/") { p.removeFirst() }   // SMB 경로는 공유 폴더 기준
        return p
    }

    func connect() async throws {
        try await manager.connectShare(name: share)
    }

    func size(of path: String) async -> Int64? {
        guard let attrs = try? await manager.attributesOfItem(atPath: clean(path)) else { return nil }
        return (attrs[.fileSizeKey] as? NSNumber)?.int64Value ?? 0
    }

    func makeDirectories(_ path: String) async {
        for dir in pathPrefixes(clean(path)) {
            try? await manager.createDirectory(atPath: dir)
        }
    }

    func upload(_ local: URL, to path: String, progress: @escaping TransferProgress) async throws {
        let dest = clean(path)
        let tmp = dest + ".part"
        try? await manager.removeItem(atPath: tmp)
        // AMSMB2 는 progress 가 false 를 돌려주면 오류 없이 중간에 끝냅니다. 잘린 파일의 이름을 바꾸지 않도록 따로 기억합니다.
        let aborted = TransferControl()
        try await manager.uploadItem(at: local, toPath: tmp, progress: { sent in
            let keepGoing = progress(sent)
            if !keepGoing { aborted.cancel() }
            return keepGoing
        })
        if aborted.isCancelled {
            try? await manager.removeItem(atPath: tmp)
            throw CancellationError()
        }
        try await manager.moveItem(atPath: tmp, toPath: dest)
    }

    func close() async {
        try? await manager.disconnectShare(gracefully: true)
    }
}

// MARK: - SFTP (SSH)

/// 처음 접속한 서버의 호스트 키를 기억하고, 다음부터 키가 바뀌면 접속을 거부합니다 (중간자 공격 방지).
final class TrustOnFirstUseValidator: NIOSSHClientServerAuthenticationDelegate, @unchecked Sendable {
    static func storeKey(host: String, port: Int) -> String { "sshHostKey|\(host):\(port)" }

    private let host: String
    private let port: Int

    init(host: String, port: Int) {
        self.host = host
        self.port = port
    }

    func validateHostKey(hostKey: NIOSSHPublicKey, validationCompletePromise: EventLoopPromise<Void>) {
        let key = String(openSSHPublicKey: hostKey)
        let storeKey = Self.storeKey(host: host, port: port)
        if let saved = UserDefaults.standard.string(forKey: storeKey) {
            if saved == key {
                validationCompletePromise.succeed(())
            } else {
                validationCompletePromise.fail(RemoteError.hostKeyChanged(host))
            }
        } else {
            UserDefaults.standard.set(key, forKey: storeKey)
            validationCompletePromise.succeed(())
        }
    }
}

final class SFTPStore: RemoteStore {
    private let cfg: RemoteConfig
    private var client: SSHClient?
    private var sftp: SFTPClient?

    init(_ cfg: RemoteConfig) {
        self.cfg = cfg
    }

    func connect() async throws {
        let client = try await SSHClient.connect(
            host: cfg.host, port: cfg.port,
            authenticationMethod: .passwordBased(username: cfg.user, password: cfg.password),
            hostKeyValidator: .custom(TrustOnFirstUseValidator(host: cfg.host, port: cfg.port)),
            reconnect: .never)
        self.client = client
        sftp = try await client.openSFTP()
    }

    func size(of path: String) async -> Int64? {
        guard let sftp, let attrs = try? await sftp.getAttributes(at: path) else { return nil }
        return Int64(attrs.size ?? 0)
    }

    func makeDirectories(_ path: String) async {
        guard let sftp else { return }
        for dir in pathPrefixes(path) {
            try? await sftp.createDirectory(atPath: dir)
        }
    }

    func upload(_ local: URL, to path: String, progress: @escaping TransferProgress) async throws {
        guard let sftp else { throw RemoteError.notConnected }
        let tmp = path + ".part"
        try? await sftp.remove(at: tmp)
        let file = try await sftp.openFile(filePath: tmp, flags: [.write, .create, .truncate])
        do {
            let handle = try FileHandle(forReadingFrom: local)
            defer { try? handle.close() }
            var offset: UInt64 = 0
            while true {
                let chunk = try autoreleasepool { try handle.read(upToCount: 1 << 20) } ?? Data()
                if chunk.isEmpty { break }
                try await file.write(ByteBuffer(bytes: chunk), at: offset)
                offset += UInt64(chunk.count)
                if !progress(Int64(offset)) { throw CancellationError() }
            }
            try await file.close()
        } catch {
            try? await file.close()
            throw error
        }
        try await sftp.rename(at: tmp, to: path)
    }

    func close() async {
        try? await sftp?.close()
        try? await client?.close()
        sftp = nil
        client = nil
    }
}

// MARK: - FTP (암호화 없음 — 집 안 네트워크에서만 권장)

final class FTPStore: RemoteStore {
    private let cfg: RemoteConfig
    private var control: NWConnection?
    private var buffer = Data()
    private let queue = DispatchQueue(label: "com.myagent.photos.ftp")

    init(_ cfg: RemoteConfig) {
        self.cfg = cfg
    }

    private struct Reply {
        let code: Int
        let text: String
    }

    func connect() async throws {
        guard let port = NWEndpoint.Port(rawValue: UInt16(clamping: cfg.port)) else { throw RemoteError.badAddress }
        let conn = NWConnection(host: NWEndpoint.Host(cfg.host), port: port, using: .tcp)
        try await start(conn)
        control = conn
        buffer = Data()
        try check(try await readReply(), [220])
        var reply = try await command("USER \(cfg.user)")
        if reply.code == 331 {
            reply = try await command("PASS \(cfg.password)")
        }
        try check(reply, [230])
        _ = try? await command("OPTS UTF8 ON")   // 한글 파일 이름
        try check(try await command("TYPE I"), [200])
    }

    func size(of path: String) async -> Int64? {
        guard let reply = try? await command("SIZE \(path)"), reply.code == 213 else { return nil }
        return Int64(reply.text.trimmingCharacters(in: .whitespaces)) ?? 0
    }

    func makeDirectories(_ path: String) async {
        for dir in pathPrefixes(path) {
            _ = try? await command("MKD \(dir)")
        }
    }

    func upload(_ local: URL, to path: String, progress: @escaping TransferProgress) async throws {
        let tmp = path + ".part"
        _ = try? await command("DELE \(tmp)")
        let data = try await openDataConnection()
        defer { data.cancel() }
        try check(try await command("STOR \(tmp)"), [125, 150])
        let handle = try FileHandle(forReadingFrom: local)
        defer { try? handle.close() }
        var sent: Int64 = 0
        while true {
            let chunk = try autoreleasepool { try handle.read(upToCount: 256 * 1024) } ?? Data()
            if chunk.isEmpty { break }
            try await send(chunk, on: data, final: false)
            sent += Int64(chunk.count)
            if !progress(sent) { throw CancellationError() }
        }
        try await send(nil, on: data, final: true)
        try check(try await readReply(), [226, 250])
        try check(try await command("RNFR \(tmp)"), [350])
        try check(try await command("RNTO \(path)"), [250])
    }

    func close() async {
        if control != nil { _ = try? await command("QUIT") }
        control?.cancel()
        control = nil
    }

    // 패시브 모드 데이터 연결 (EPSV, 안 되면 PASV). 주소는 제어 연결과 같은 호스트를 씁니다.
    private func openDataConnection() async throws -> NWConnection {
        var dataPort: UInt16?
        if let reply = try? await command("EPSV"), reply.code == 229,
           let open = reply.text.firstIndex(of: "("), let close = reply.text.lastIndex(of: ")") {
            let inner = reply.text[reply.text.index(after: open)..<close]
            dataPort = UInt16(inner.split(separator: "|").last.map(String.init) ?? "")
        }
        if dataPort == nil {
            let reply = try await command("PASV")
            try check(reply, [227])
            let digits = reply.text.split(whereSeparator: { !$0.isNumber }).compactMap { Int($0) }
            guard digits.count >= 6 else { throw RemoteError.ftp("PASV 응답을 해석하지 못했습니다: \(reply.text)") }
            let p1 = digits[digits.count - 2], p2 = digits[digits.count - 1]
            dataPort = UInt16(clamping: p1 * 256 + p2)
        }
        guard let dataPort, let port = NWEndpoint.Port(rawValue: dataPort) else { throw RemoteError.ftp("데이터 포트를 얻지 못했습니다") }
        let conn = NWConnection(host: NWEndpoint.Host(cfg.host), port: port, using: .tcp)
        try await start(conn)
        return conn
    }

    @discardableResult
    private func command(_ line: String) async throws -> Reply {
        guard let control else { throw RemoteError.notConnected }
        try await send(Data((line + "\r\n").utf8), on: control, final: false)
        return try await readReply()
    }

    private func check(_ reply: Reply, _ ok: [Int]) throws {
        guard ok.contains(reply.code) else { throw RemoteError.ftp("\(reply.code) \(reply.text)") }
    }

    /// 응답 읽기. 여러 줄 응답("123-…" … "123 …")도 처리합니다.
    private func readReply() async throws -> Reply {
        let first = try await readLine()
        guard first.count >= 3, let code = Int(first.prefix(3)) else { throw RemoteError.ftp("알 수 없는 응답: \(first)") }
        var text = String(first.dropFirst(4))
        if first.dropFirst(3).first == "-" {
            while true {
                let line = try await readLine()
                if line.hasPrefix("\(code) ") {
                    text = String(line.dropFirst(4))
                    break
                }
            }
        }
        return Reply(code: code, text: text)
    }

    private func readLine() async throws -> String {
        while true {
            if let range = buffer.range(of: Data("\r\n".utf8)) ?? buffer.range(of: Data("\n".utf8)) {
                let line = buffer.subdata(in: buffer.startIndex..<range.lowerBound)
                buffer.removeSubrange(buffer.startIndex..<range.upperBound)
                return String(decoding: line, as: UTF8.self)
            }
            guard let control else { throw RemoteError.notConnected }
            let more = try await receive(on: control)
            if more.isEmpty { throw RemoteError.ftp("서버가 연결을 끊었습니다") }
            buffer.append(more)
        }
    }

    // MARK: Network.framework 비동기 래퍼

    private func start(_ conn: NWConnection) async throws {
        let once = ResumeOnce()
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            conn.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    if once.claim() { cont.resume() }
                case .failed(let error):
                    if once.claim() { cont.resume(throwing: error) }
                case .waiting(let error):
                    conn.cancel()
                    if once.claim() { cont.resume(throwing: error) }
                case .cancelled:
                    if once.claim() { cont.resume(throwing: RemoteError.notConnected) }
                default:
                    break
                }
            }
            conn.start(queue: queue)
        }
    }

    private func send(_ data: Data?, on conn: NWConnection, final: Bool) async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            conn.send(content: data, contentContext: final ? .finalMessage : .defaultMessage, isComplete: final,
                      completion: .contentProcessed { error in
                          if let error { cont.resume(throwing: error) } else { cont.resume() }
                      })
        }
    }

    private func receive(on conn: NWConnection) async throws -> Data {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Data, Error>) in
            conn.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, isComplete, error in
                if let error {
                    cont.resume(throwing: error)
                } else {
                    cont.resume(returning: data ?? (isComplete ? Data() : Data()))
                }
            }
        }
    }
}

/// continuation 을 한 번만 resume 하도록
final class ResumeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false

    func claim() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if done { return false }
        done = true
        return true
    }
}
