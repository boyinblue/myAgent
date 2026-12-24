#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ IMG_xxxx 로 저장된 사진을 아이폰 원본 파일 이름으로 일괄 변경.

phone_uploads(아이폰 앱이 기록한 내용 SHA-256 → 원래 파일 이름)와 photo_files 를 SHA-256 으로 이어,
현재 이름이 카메라 기본 이름(IMG_1234.JPG)뿐인 파일만 원래 이름으로 바꿉니다.
장소·내용을 붙인 이름(IMG_6861_지스타치킨.JPG)은 건드리지 않고, 같은 폴더에 같은 이름이 있으면 덮어쓰지 않습니다.
바꾼 파일은 photo_files.rel_path·file_name, phone_uploads.rel_path·file_name 을 함께 고치고
photo_history 에 renamed 이벤트(sha256 포함)를 남깁니다.

사용:
    python3 tools/rename_original_names.py                 # 미리보기 (파일·DB 그대로)
    python3 tools/rename_original_names.py --apply --manifest /home/parksejin/rename_orig_20261224/manifest.json
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_index as pix  # noqa: E402


def candidate_items(conn):
    """phone_uploads 와 살아 있는 사진 파일이 내용(SHA-256)으로 이어지는 (sha256, 원본 파일 이름) 목록."""
    rows = conn.execute("""
        SELECT pu.sha256 AS sha256, TRIM(pu.file_name) AS file_name, MAX(pu.uploaded_at) AS uploaded_at
          FROM phone_uploads pu
         WHERE pu.file_name IS NOT NULL AND TRIM(pu.file_name) != ''
           AND EXISTS (SELECT 1 FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
                        WHERE p.sha256 = pu.sha256)
         GROUP BY pu.sha256, TRIM(pu.file_name)
         ORDER BY pu.sha256, uploaded_at
    """).fetchall()
    names = {}
    for r in rows:
        names.setdefault(r["sha256"], []).append(r["file_name"])
    items, multiple = [], []
    for sha, fnames in names.items():
        if len(fnames) > 1:
            multiple.append((sha, fnames))
        items.append((sha, fnames[-1]))   # 이름이 여러 개면 가장 최근에 올린 이름
    return items, multiple


def snapshot_rows(conn, shas):
    """이어지(name) SHA-256 들의 살아 있는 photo_files 행 (변경 전/후 대조용)."""
    out = {}
    for i in range(0, len(shas), 500):
        part = list(shas[i:i + 500])
        marks = ",".join("?" * len(part))
        for r in conn.execute(
                f"""SELECT f.id AS file_id, f.photo_id, f.media_id, f.rel_path, f.file_name, m.name AS media,
                           p.sha256 AS sha256
                      FROM photo_files f JOIN photos p ON p.id = f.photo_id
                      LEFT JOIN media m ON m.id = f.media_id
                     WHERE f.missing = 0 AND p.sha256 IN ({marks})""", part):
            out[r["file_id"]] = dict(r)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="IMG_xxxx 파일을 phone_uploads 원본 파일 이름으로 일괄 변경")
    ap.add_argument("--apply", action="store_true", help="실제로 파일 이름을 바꿉니다 (기본은 미리보기)")
    ap.add_argument("--manifest", help="변경 전/후 매니페스트 JSON 경로")
    ap.add_argument("--limit", type=int, default=0, help="앞의 N건만 처리 (시험용)")
    args = ap.parse_args(argv)

    cfg = pix.load_config()
    conn = pix.connect(cfg["db_path"])
    try:
        items, multiple = candidate_items(conn)
        if args.limit:
            items = items[:args.limit]
        print(f"[i] phone_uploads 와 매칭되는 사진 {len(items)}건 (내용 SHA-256 기준)")
        for sha, names in multiple[:10]:
            print(f"    [!] 같은 사진에 원본 이름이 여러 개: {sha[:12]} {names}")
        if args.apply and pix.scan_running():
            print("[!] 사진 스캔이 실행 중입니다. 끝난 뒤에 다시 실행하세요.")
            return 1
        before = snapshot_rows(conn, [sha for sha, _ in items])
        summary, details = pix.sync_original_filenames(
            conn, items, actor="iPhone 업로드", dry_run=not args.apply)

        by_sha = {d["sha256"]: d for d in details}
        protected_custom = []
        for sha, d in by_sha.items():
            if d["result"] != "skipped_custom":
                continue
            for row in before.values():
                if row["sha256"] == sha:
                    protected_custom.append({"sha256": sha, "file_id": row["file_id"],
                                             "rel_path": row["rel_path"], "file_name": row["file_name"]})

        renamed = []
        if args.apply:
            after = snapshot_rows(conn, [sha for sha, _ in items])
            for fid, old in before.items():
                new = after.get(fid)
                if new and (new["rel_path"] != old["rel_path"] or new["file_name"] != old["file_name"]):
                    renamed.append({"file_id": fid, "photo_id": old["photo_id"], "media_id": old["media_id"],
                                    "media": old["media"], "sha256": old["sha256"],
                                    "old_rel_path": old["rel_path"], "new_rel_path": new["rel_path"],
                                    "new_file_name": new["file_name"]})
            quick = conn.execute("PRAGMA quick_check").fetchone()[0]
        else:
            rows_by_rel = {r["rel_path"]: r for r in before.values()}
            for d in details:
                if d["result"] != "renamed":
                    continue
                for f in d.get("files") or []:
                    old = rows_by_rel.get(f["from"], {})
                    renamed.append({"file_id": old.get("file_id"), "photo_id": old.get("photo_id"),
                                    "media_id": old.get("media_id"), "media": old.get("media"),
                                    "sha256": d["sha256"], "old_rel_path": f["from"], "new_rel_path": f["to"],
                                    "new_file_name": Path(f["to"]).name})
            quick = None

        print(f"[{'APPLY' if args.apply else 'DRY-RUN'}] 변경 {summary['renamed']} · 유지(이미 같음) {summary['skipped_same']}"
              f" · 사용자 이름 보호 {summary['skipped_custom']} · 충돌 {summary['skipped_conflict']}"
              f" · 잘못된 이름 {summary['skipped_invalid']} · 서버에 없음 {summary['not_found']}")
        print(f"    바뀌는 파일 {len(renamed)}개")
        for e in renamed[:40]:
            print(f"    - {e['old_rel_path']} → {e['new_rel_path']}")
        if len(renamed) > 40:
            print(f"    ... 외 {len(renamed) - 40}개")
        if protected_custom:
            print(f"    사용자 이름이 붙어 그대로 둔 파일 {len(protected_custom)}개:")
            for e in protected_custom:
                print(f"    = {e['rel_path']}")

        if args.apply:
            print(f"[i] PRAGMA quick_check = {quick}")

        if args.manifest:
            manifest = {
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "dry_run": not args.apply,
                "db_path": str(cfg["db_path"]),
                "candidate_count": len(items),
                "summary": summary,
                "renamed": renamed,
                "protected_custom": protected_custom,
                "skipped": {k: [d["sha256"] for d in details if d["result"] == k]
                            for k in ("skipped_conflict", "skipped_invalid", "not_found")},
                "quick_check": quick,
            }
            path = Path(args.manifest)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[i] 매니페스트 저장: {path}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
