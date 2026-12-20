import Foundation

/// 사설 LAN 주소에 한해서만 자체 서명 HTTPS 인증서를 허용하는 URLSession 델리게이트.
///
/// 집 안 라즈베리파이의 리버스 프록시(`https://192.168.0.21`)는 자체 서명 인증서를 쓰기 때문에
/// 기본 검증으로는 "인증서가 유효하지 않습니다"(`NSURLErrorServerCertificateUntrusted`) 로 막힙니다.
/// 아래 사설 대역·로컬 호스트일 때만 서버 신뢰 챌린지를 통과시키고,
/// 외부 주소(ngrok 등 공인 도메인·IP)는 항상 시스템 기본 TLS 검증을 그대로 사용합니다.
final class LANTrustDelegate: NSObject, URLSessionDelegate {
    static let shared = LANTrustDelegate()

    /// 인증 챌린지를 처리합니다. 사설 LAN 호스트의 `serverTrust` 일 때만 자체 서명 인증서를 신뢰합니다.
    /// 그 밖의 호스트·챌린지는 `.performDefaultHandling` 으로 넘겨 기본 검증을 유지합니다.
    static func handle(_ challenge: URLAuthenticationChallenge,
                       completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              isPrivateLANHost(challenge.protectionSpace.host),
              let trust = challenge.protectionSpace.serverTrust else {
            completionHandler(.performDefaultHandling, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    /// 자체 서명 인증서를 허용해도 되는 사설 LAN 호스트인지 검사합니다.
    ///   - `192.168.x.x` (192.168.0.0/16)
    ///   - `10.x.x.x` (10.0.0.0/8)
    ///   - `172.16.x.x` ~ `172.31.x.x` (172.16.0.0/12)
    ///   - `localhost`, `127.0.0.1`, `::1`
    ///   - `*.local` (mDNS)
    /// 그 밖의 모든 호스트는 false — ngrok 같은 외부 주소는 기본 검증을 유지합니다.
    static func isPrivateLANHost(_ host: String) -> Bool {
        var h = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if h.hasPrefix("["), h.hasSuffix("]") { h = String(h.dropFirst().dropLast()) }
        while h.hasSuffix(".") { h.removeLast() }
        guard !h.isEmpty else { return false }

        if h == "localhost" || h == "127.0.0.1" || h == "::1" { return true }
        if h.hasSuffix(".local") { return h.count > ".local".count }

        let parts = h.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return false }
        var octets: [Int] = []
        for part in parts {
            guard !part.isEmpty, part.allSatisfy({ $0.isASCII && $0.isNumber }),
                  !(part.count > 1 && part.first == "0"),     // "010" 같은 모호한 표기는 거부
                  let value = Int(part), (0...255).contains(value) else { return false }
            octets.append(value)
        }
        switch octets[0] {
        case 10: return true
        case 172: return (16...31).contains(octets[1])
        case 192: return octets[1] == 168
        default: return false
        }
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        LANTrustDelegate.handle(challenge, completionHandler: completionHandler)
    }
}

extension URLSession {
    /// 사설 LAN 자체 서명 HTTPS 만 허용하는 공용 세션(메인 앱·위젯 공유).
    /// 외부 호스트는 `LANTrustDelegate` 가 기본 검증으로 넘기므로 `URLSession.shared` 와 똑같이 동작합니다.
    static let lanTrust: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.waitsForConnectivity = false
        return URLSession(configuration: config, delegate: LANTrustDelegate.shared, delegateQueue: nil)
    }()
}
