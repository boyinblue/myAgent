import Foundation
import Photos
import SwiftUI

/// 원본 파일명 동기화 결과 (서버 응답 건수 합계)
struct OriginalNameSyncSummary {
    var renamed = 0
    var skippedCustom = 0
    var skippedSame = 0
    var skippedConflict = 0
    var skippedInvalid = 0
    var notFound = 0
    var sent = 0
    var failed = 0
    var cancelled = false

    /// 이미 원래 이름이거나 사용자가 붙인 이름이라 그대로 둔 사진
    var kept: Int { skippedCustom + skippedSame }

    /// "N장 변경 · N장 유지 · N장 충돌"
    var headline: String { "\(renamed)장 변경 · \(kept)장 유지 · \(skippedConflict)장 충돌" }

    var detail: String {
        var parts = ["서버에서 확인한 사진 \(sent)장"]
        if skippedInvalid > 0 { parts.append("이름을 쓸 수 없는 사진 \(skippedInvalid)장") }
        if notFound > 0 { parts.append("서버에 없는 사진 \(notFound)장") }
        if failed > 0 { parts.append("원본을 읽지 못한 사진 \(failed)장") }
        if cancelled { parts.append("중도 취소됨") }
        return parts.joined(separator: " · ")
    }

    mutating func add(_ json: [String: Any]) {
        renamed += json["renamed"] as? Int ?? 0
        skippedCustom += json["skipped_custom"] as? Int ?? 0
        skippedSame += json["skipped_same"] as? Int ?? 0
        skippedConflict += json["skipped_conflict"] as? Int ?? 0
        skippedInvalid += json["skipped_invalid"] as? Int ?? 0
        notFound += json["not_found"] as? Int ?? 0
    }

    mutating func merge(_ other: OriginalNameSyncSummary) {
        renamed += other.renamed
        skippedCustom += other.skippedCustom
        skippedSame += other.skippedSame
        skippedConflict += other.skippedConflict
        skippedInvalid += other.skippedInvalid
        notFound += other.notFound
    }
}

/// 🏷 원본 파일명 동기화 — 사진을 다시 올리지 않고, 이미 서버에 올라간 사진의
/// (내용 SHA-256, 아이폰 원래 파일 이름)만 모아 서버로 보내 서버에 IMG_1234.JPG 같은 기본 이름으로
/// 저장된 파일을 원래 이름으로 바꿉니다. 장소·내용을 붙인 이름은 서버가 건드리지 않습니다.
///
/// · 대상: 전송 완료로 기록된 사진(uploadedIds) 중 사진 보관함에 남아 있는 것
/// · sha256 은 원본을 앱의 임시 폴더로 꺼내 해시만 계산하고 바로 지웁니다 (업로드 없음)
/// · 진행률 표시·취소 지원. 서버에는 최대 200건씩 나눠 보냅니다.
@MainActor
final class OriginalNameSyncer: ObservableObject {
    @Published private(set) var running = false
    @Published private(set) var processed = 0
    @Published private(set) var total = 0
    @Published private(set) var status = ""
    @Published private(set) var summary: OriginalNameSyncSummary?
    @Published private(set) var lastError: String?
    /// 실행이 끝날 때마다 1씩 늘어남 — 화면이 결과 알림을 띄우는 신호
    @Published private(set) var finishedTick = 0

    private var task: Task<Void, Never>?
    private let batchSize = 200

    func start(uploadedIds: Set<String>) {
        guard !running else { return }
        task = Task { [weak self] in
            await self?.run(uploadedIds: uploadedIds)
        }
    }

    func cancel() {
        guard running else { return }
        status = "취소하는 중…"
        task?.cancel()
    }

    private func run(uploadedIds: Set<String>) async {
        running = true
        processed = 0
        total = 0
        summary = nil
        lastError = nil
        status = "준비 중…"
        defer {
            running = false
            task = nil
            finishedTick += 1
        }

        let auth = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        guard auth == .authorized || auth == .limited else {
            lastError = "사진 접근 권한이 필요합니다"
            status = ""
            return
        }
        guard AppSettings.shared.apiRoutes != nil else {
            lastError = "설정에서 서버 주소와 업로드 토큰을 입력하세요"
            status = ""
            return
        }
        guard !uploadedIds.isEmpty else {
            status = "서버에 올라간 사진 기록이 없습니다. 먼저 ‘서버 기록과 다시 맞추기’를 눌러 주세요"
            summary = OriginalNameSyncSummary()
            return
        }

        let assets = await Task.detached(priority: .userInitiated) { OriginalNameSyncer.candidateAssets(uploadedIds) }.value
        total = assets.count
        var result = OriginalNameSyncSummary()
        guard !assets.isEmpty else {
            status = "사진 보관함에 동기화할 사진이 없습니다"
            summary = result
            return
        }

        var batch: [[String: Any]] = []
        for (index, asset) in assets.enumerated() {
            if Task.isCancelled {
                result.cancelled = true
                break
            }
            status = "원본 이름·내용 확인 중"
            do {
                let file = try await PhotoExporter.export(asset)
                try? FileManager.default.removeItem(at: file.url)   // 해시만 계산하고 바로 지웁니다
                batch.append(["sha256": file.sha256, "file_name": file.fileName])
                result.sent += 1
            } catch {
                result.failed += 1
                lastError = "사진 원본을 읽지 못했습니다: \(error.localizedDescription)"
            }
            processed = index + 1

            if batch.count >= batchSize {
                if Task.isCancelled {
                    result.cancelled = true
                    batch.removeAll()
                    break
                }
                do {
                    result.merge(try await flush(batch))
                } catch {
                    lastError = "서버 오류: \(error.localizedDescription)"
                    batch.removeAll()
                    break
                }
                batch.removeAll()
            }
        }
        if !batch.isEmpty && !result.cancelled && !Task.isCancelled {
            do {
                result.merge(try await flush(batch))
            } catch {
                lastError = "서버 오류: \(error.localizedDescription)"
            }
            batch.removeAll()
        }
        if Task.isCancelled { result.cancelled = true }
        summary = result
        status = result.cancelled ? "취소됨 — 여기까지 처리한 결과입니다" : "완료"
    }

    /// 이미 서버에 올라간(전송 완료 기록이 있는) 사진만 골라 최신 촬영일순으로 돌려줍니다. (메인 스레드 밖에서 실행)
    private nonisolated static func candidateAssets(_ ids: Set<String>) -> [PHAsset] {
        let options = PHFetchOptions()
        options.sortDescriptors = [NSSortDescriptor(key: "creationDate", ascending: false)]
        let result = PHAsset.fetchAssets(with: options)
        var out: [PHAsset] = []
        result.enumerateObjects { asset, _, _ in
            if ids.contains(asset.localIdentifier) { out.append(asset) }
        }
        // 같은 초로 동률이면 파일명 자연 숫자 비교(최신 순)
        out.sort { CleanupAssetSort.newestFirst($0, $1) }
        return out
    }

    private func flush(_ batch: [[String: Any]]) async throws -> OriginalNameSyncSummary {
        status = "서버에 이름 반영 중…"
        let json = try await Uploader.shared.syncFilenames(items: batch)
        var part = OriginalNameSyncSummary()
        part.add(json)
        return part
    }
}
