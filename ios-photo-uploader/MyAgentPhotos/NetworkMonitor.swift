import Foundation
import Network

/// 지금 네트워크가 와이파이인지, 셀룰러(데이터)인지 알려줍니다.
/// iOS에서 "비싼(expensive)" 경로 = 셀룰러 또는 아이폰 개인용 핫스팟, "제한(constrained)" = 저데이터 모드.
final class NetworkMonitor: ObservableObject {
    static let shared = NetworkMonitor()

    @Published private(set) var connected = false
    @Published private(set) var expensive = false
    @Published private(set) var constrained = false
    @Published private(set) var onWiFi = false
    var onChange: (() -> Void)?

    private let monitor = NWPathMonitor()

    private init() {
        monitor.pathUpdateHandler = { [weak self] path in
            DispatchQueue.main.async {
                guard let self else { return }
                let changed = self.connected != (path.status == .satisfied) || self.expensive != path.isExpensive
                    || self.constrained != path.isConstrained
                self.connected = path.status == .satisfied
                self.expensive = path.isExpensive
                self.constrained = path.isConstrained
                self.onWiFi = path.usesInterfaceType(.wifi) || path.usesInterfaceType(.wiredEthernet)
                if changed { self.onChange?() }
            }
        }
        monitor.start(queue: DispatchQueue(label: "com.myagent.photos.network"))
    }

    /// 설정상 지금 전송해도 되는지
    func allows(cellular: Bool) -> Bool {
        connected && (cellular || (!expensive && !constrained))
    }

    var label: String {
        if !connected { return "인터넷 연결 없음" }
        if expensive { return onWiFi ? "개인용 핫스팟 (데이터)" : "셀룰러 데이터" }
        if constrained { return "와이파이 (저데이터 모드)" }
        return onWiFi ? "와이파이" : "연결됨"
    }
}
