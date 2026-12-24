import Foundation

/// 서버가 받았다고 확인한 사진(PHAsset.localIdentifier) 목록.
/// 여기에 있는 사진은 다시 보내지 않습니다. 한 줄에 하나씩 덧붙여 쓰는 텍스트 파일 (Application Support).
final class UploadLedger {
    private(set) var ids = Set<String>()
    private let url: URL

    init() {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        url = dir.appendingPathComponent("uploaded_assets.txt")
        if let text = try? String(contentsOf: url, encoding: .utf8) {
            ids = Set(text.split(separator: "\n").map(String.init))
        }
    }

    var count: Int { ids.count }

    func contains(_ id: String) -> Bool { ids.contains(id) }

    /// 로컬 기록을 완전히 비웁니다. 다음 add 때 새 파일로 다시 기록됩니다.
    func reset() {
        ids.removeAll()
        try? FileManager.default.removeItem(at: url)
    }

    func add(_ newIds: [String]) {
        let fresh = Array(Set(newIds).subtracting(ids))
        guard !fresh.isEmpty else { return }
        ids.formUnion(fresh)
        let data = Data((fresh.joined(separator: "\n") + "\n").utf8)
        if let handle = try? FileHandle(forWritingTo: url) {
            defer { try? handle.close() }
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: data)
        } else {
            try? data.write(to: url, options: .atomic)
        }
    }
}
