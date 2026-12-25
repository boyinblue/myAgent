import Foundation

/// 서버가 받았다고 확인한 사진(PHAsset.localIdentifier) 목록.
/// 여기에 있는 사진은 다시 보내지 않습니다. 한 줄에 하나씩 덧붙여 쓰는 텍스트 파일 (Application Support).
///
/// 목록은 메모리에 두고 `lock` 으로 지키며, 디스크 쓰기·삭제는 전용 직렬 큐에서 비동기로 합니다
/// (전송이 끝날 때마다 메인 스레드가 파일 쓰기를 기다리지 않도록).
final class UploadLedger {
    private let lock = NSLock()
    private var storage = Set<String>()
    private let url: URL
    private let ioQueue = DispatchQueue(label: "com.myagent.photos.ledger", qos: .utility)

    init() {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        url = dir.appendingPathComponent("uploaded_assets.txt")
        if let text = try? String(contentsOf: url, encoding: .utf8) {
            storage = Set(text.split(separator: "\n").map(String.init))
        }
    }

    /// 기록된 사진 ID 들의 복사본
    var ids: Set<String> {
        lock.lock()
        defer { lock.unlock() }
        return storage
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return storage.count
    }

    func contains(_ id: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return storage.contains(id)
    }

    /// 로컬 기록을 완전히 비웁니다. 다음 add 때 새 파일로 다시 기록됩니다.
    /// (앞서 줄 세워 둔 쓰기가 끝난 뒤 지워지도록 직렬 큐에서 차례를 기다립니다)
    func reset() {
        lock.lock()
        storage.removeAll()
        lock.unlock()
        let url = self.url
        ioQueue.sync { try? FileManager.default.removeItem(at: url) }
    }

    func add(_ newIds: [String]) {
        lock.lock()
        let fresh = Array(Set(newIds).subtracting(storage))
        if !fresh.isEmpty { storage.formUnion(fresh) }
        lock.unlock()
        guard !fresh.isEmpty else { return }
        let data = Data((fresh.joined(separator: "\n") + "\n").utf8)
        let url = self.url
        ioQueue.async {
            if let handle = try? FileHandle(forWritingTo: url) {
                defer { try? handle.close() }
                _ = try? handle.seekToEnd()
                try? handle.write(contentsOf: data)
            } else {
                try? data.write(to: url, options: .atomic)
            }
        }
    }
}
