#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔁 USB 손상 파일 재전송 요청 시드 (1회용)

work/iphone_usb_check/iPhone_USB_손상의심_대조결과.csv (2026-12-29, 36개) 를 myAgent 사진 DB 의
photo_reupload_requests(요청) · photo_reupload_assets(기기별 asset 매핑) 에 넣습니다.

  python3 tools/seed_reupload_requests.py --dry-run --mode confirmed5   # 미리보기 (DB 에 쓰지 않음)
  python3 tools/seed_reupload_requests.py --mode confirmed5            # 확정 5개만 (정상본 sha 보유 · asset 6행)
  python3 tools/seed_reupload_requests.py --mode all36                 # 36개 전부 (나머지 31개는 앱이 보관함 검색)

· 확정 5개 — 아이폰 앱이 예전에 정상본을 올렸던 기록(phone_uploads)이 남아 있는 파일:
    IMG_5325.JPG · IMG_5330.MOV · IMG_5332.MOV · IMG_5333.JPG · IMG_5334.MOV
  2016-12-17/18(및 12-25) 업로드 당시의 (기기, PHAsset.localIdentifier, 정상본 SHA-256) 을 CONFIRMED 에 적어 두었습니다.
  phone_uploads 에서 (파일 이름 · 크기 · 촬영 시각)이 맞는 행이 있으면 그것도 함께 photo_reupload_assets 에 복사합니다.
· damaged_rel_path 는 지금 DB 에 살아 있는 손상본(photo_files.missing = 0)이 있을 때만 채웁니다.
  (27개 이미지는 2026-12-30 삭제되어 backup_deleted 에만 있어 NULL — 그래도 요청 등록·재전송은 됩니다.)
· 여러 번 돌려도 같은 요청/매핑을 두 번 넣지 않습니다 (idempotent).
· 실행 전제: 서버(web-dashboard/phone_upload.py 새 버전)가 배포되어 있거나, 이 스크립트가 테이블을 직접 만듭니다.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 실행되지 않은 상태로 작성만 해 둔 스크립트입니다. 승인 후 아래 명령으로 실행:
#   python3 tools/seed_reupload_requests.py --dry-run
#   python3 tools/seed_reupload_requests.py --mode confirmed5

# ---- manifest (iPhone_USB_손상의심_대조결과.csv 36행) ----------------------------------------
# (파일명, 크기(바이트), 촬영시각 KST ISO, 손상본 SHA-256)
MANIFEST = [
    ("IMG_0017.MOV", 3907602, "2025-08-08T20:02:56+09:00", "467f4258ed28c755f677690aed7dc2fc20c13e129fa8161acb4fc20db14d9bc4"),
    ("IMG_5054.MOV", 63565861, "2026-05-11T18:21:12+09:00", "737ddb06ec20a3cc3f49e6e93c68910acee2f7a0d2d37ab6d30380eac783d345"),
    ("IMG_5325.JPG", 5460262, "2026-06-02T12:04:03+09:00", "6c79ff6c694e4f88ac998a2ae4b35c13caf0a9f5539ec71a3413bbd144415414"),
    ("IMG_5330.MOV", 23454055, "2026-06-03T12:35:31+09:00", "e41a82cf2236fc1f6b53598bec950ecf38b9f7dc9f7e996c01fa4094f23090bc"),
    ("IMG_5332.MOV", 30750539, "2026-06-03T12:37:12+09:00", "10816d1edbbf3b936f1a14fbcb98f5dd3f1afc034f0d135c4ce96091ddf62a92"),
    ("IMG_5333.JPG", 8002985, "2026-06-03T12:39:19+09:00", "821d5a1ac8480a5b73e51755de9699ea1c1764e2f1ba1ce3d8520c6616879dfa"),
    ("IMG_5334.MOV", 30578381, "2026-06-03T13:01:20+09:00", "cc4e0942bbf9f1a2a94ca5981b74fb01272ad46d550935aceb066dbe6dff20d2"),
    ("IMG_6663.JPG", 8536856, "2026-09-15T09:35:47+09:00", "29fbbd2c73e4d523afe4a429f60992196ee387de53e3ab311a4aa242915a5c2f"),
    ("IMG_6926.JPG", 5677939, "2026-10-18T12:27:48+09:00", "ba76cca796b123c1b5ff0c858d2026d49b8509caeba12b2fc1aab13c6a4c1974"),
    ("IMG_6935.JPG", 4529676, "2026-10-18T12:36:40+09:00", "1f6cd16311fb419d1d6d5738167ab1d0eb905a302dff558fcd90c7ce89732366"),
    ("IMG_6943.JPG", 6484909, "2026-10-19T01:08:45+09:00", "c45c3c98dda294dae56da064e38a19eaf4e20e23e8546aa895dce6e236a0be36"),
    ("IMG_6946.PNG", 2435501, "2026-10-19T20:44:47+09:00", "52f719a9eb06396d352921fcd109d0a4ba25b976745158ab4d4f4a48c498fe08"),
    ("IMG_6949.JPG", 12070564, "2026-10-21T00:22:03+09:00", "87f8891c210a227e38380b7c5cf3ae9c7c8ee53f9f9386f300d9351273acf8c7"),
    ("IMG_7024.JPG", 6370400, "2026-10-28T18:25:19+09:00", "5808750f9163fad7f2aede3e50973becb1761c6d59ceb18bcede35edce3c4742"),
    ("IMG_7026.JPG", 4720935, "2026-10-28T18:27:05+09:00", "3a2ccdbf466b62d482816979c6f27895f23bb7bd05323b82f322ebae0d42fb00"),
    ("IMG_7030.JPG", 6388225, "2026-10-28T18:33:25+09:00", "6550593808a6535d825348d45a73bfb70c063589e73fc2565439e04f025a16f7"),
    ("IMG_7234.JPG", 1667457, "2026-11-11T07:58:37+09:00", "056e268f403e3109640649003826b8d1e6f7cce7bf7d9b04fe6aa07dc6e7a365"),
    ("IMG_7240.JPG", 1768207, "2026-11-11T07:58:40+09:00", "09029d21ac272759638b38bf12440a6273a3077dd7c29e9429ef7da780e5eb2d"),
    ("IMG_7244.JPG", 1774150, "2026-11-11T07:58:42+09:00", "380836cf85f0d9757e581e8b5fa09d2480337f8d05d6969ae89a81bf84b9d4ae"),
    ("IMG_7379.JPG", 2022206, "2026-11-11T08:01:51+09:00", "f0ae2c20b7d3b8d3c35e93388d7671ce8eda6dd4b43aac17549f8b50532d3b4d"),
    ("IMG_7679.JPG", 4667734, "2026-11-16T13:51:45+09:00", "3f08672678dfe9da58575edbf4a42522eff997a64b8722a300697f04fdd2ad29"),
    ("IMG_7683.JPG", 4567244, "2026-11-16T21:33:14+09:00", "9843b2666e67e12e5463cbe8b97fbbbf913d820a06f1b2bc141d8c197a7e6775"),
    ("IMG_7685.JPG", 5450756, "2026-11-16T21:37:46+09:00", "498ff99bf35bbc63a575a4521184ab64a2805834be61a22e47482155f86d1c9d"),
    ("IMG_7710.MOV", 20849369, "2026-11-18T18:17:06+09:00", "3a1c1862a7ea82d044e83ae61983b283d8517a2cd22feac93289f1e778a72f92"),
    ("IMG_7712.MOV", 300897954, "2026-11-18T19:01:46+09:00", "89368ab83d44561d015d81c5de8e5b28e0bcb6f21702bcca239dc1da8fff8213"),
    ("IMG_7713.MOV", 342016793, "2026-11-18T19:05:07+09:00", "5884e9bdc68f2ed74c05bf6356e9d88e92451b4dfd25d0f2af15971e3a7385d2"),
    ("IMG_7813.MOV", 12844043, "2026-11-21T21:03:58+09:00", "e3ab3ed62560606b2635cb717aa02ca332fe747ca6ce9150ae428ac1aa8dc11b"),
    ("IMG_7847.JPG", 8663350, "2026-11-23T14:17:05+09:00", "a3597ba8d8a97fd54d2006f334133526c7b50796ec089dec164e4c8f42e09730"),
    ("IMG_7855.JPG", 6593423, "2026-11-23T19:14:11+09:00", "2e1b3e643f8204b82a243e76a32ed1eb4fd89814a560d78bc9312af02108e3cb"),
    ("IMG_7860.JPG", 7007824, "2026-11-24T10:24:22+09:00", "8c3d473210f75943e39f58f27ae33f7c6b0d07d96cd7b630dcc7d2f041e8b91d"),
    ("IMG_7875.JPG", 5755549, "2026-11-25T23:53:36+09:00", "4423e6727deb03ebd85ff442c41b4e91a99024e7a06792b4f5a45ec285f0cf1f"),
    ("IMG_7916.JPG", 5029219, "2026-11-29T13:48:09+09:00", "e6480bccf52fa7e207b8986af5278cd6c528bb1de091b2a1cddce06c6291821a"),
    ("IMG_7934.JPG", 9896846, "2026-12-01T13:38:00+09:00", "0607002ac06f2874b8a99d16c28566663661ece2deb0b900b9fa678abd8dd643"),
    ("IMG_8046.JPG", 4985703, "2026-12-08T12:56:52+09:00", "2102e9b09d21193c0c554758b53ea47c44ce4d70441c299192bce8664b6732cb"),
    ("IMG_8078.JPG", 4424462, "2026-12-08T17:53:23+09:00", "6cef97a1e7f1cec90d236da891f9f6152f176212949b46a97ab4276f032caff1"),
    ("IMG_8080.JPG", 4873224, "2026-12-08T18:12:45+09:00", "72e0a6394936995dc8bb2c7adf90842d0310496345bab8456b1491b24b1263bf"),
]

# 확정 5개 — 아이폰 앱 정상본 업로드 기록(phone_uploads)이 남아 있던 파일의 (기기, localIdentifier, 정상본 SHA-256).
# 2026-12-30 23:45 설계 조사(reupload_design.md §0)에서 확인한 값 그대로입니다.
CONFIRMED_FILES = {"IMG_5325.JPG", "IMG_5330.MOV", "IMG_5332.MOV", "IMG_5333.JPG", "IMG_5334.MOV"}
CONFIRMED = [
    ("IMG_5325.JPG", "954746AE-5C88-4FE1-92B3-57D87D6F11B2", "C0405659-5268-4D82-B7CF-63183E97AA04/L0/001",
     "afce90c0846d0914c9e44e6f52cdd095948b7db2a5c3602a572ddd1960cc92a0"),
    ("IMG_5325.JPG", "0C1E8004-7656-4C35-9D81-47026F9EB51A", "9123A760-6F45-4C46-A73A-53311EC6C373/L0/001",
     "afce90c0846d0914c9e44e6f52cdd095948b7db2a5c3602a572ddd1960cc92a0"),
    ("IMG_5330.MOV", "954746AE-5C88-4FE1-92B3-57D87D6F11B2", "0A078AC1-C551-4C39-B8D1-155754616782/L0/001",
     "bfb454f7fe2e17249304ec251e1e4bc8582a2a48ec30a4d5e6d8a1580475142e"),
    ("IMG_5332.MOV", "954746AE-5C88-4FE1-92B3-57D87D6F11B2", "2DA00E75-E5C3-4F3F-8B78-7F7D473559F9/L0/001",
     "1abd9261259dc41e9e6c24879d8166ab5860f0787cc257f17673e0ebfcad5933"),
    ("IMG_5333.JPG", "954746AE-5C88-4FE1-92B3-57D87D6F11B2", "4D690742-0256-4DAD-BD81-1FE9232FBD5A/L0/001",
     "2a4a1c8c4bdd318f0edf0890908d25045d5e926f80fe86dfeb0d50a20e100ad5"),
    ("IMG_5334.MOV", "954746AE-5C88-4FE1-92B3-57D87D6F11B2", "3737DD05-522E-4D76-8F20-9DAF5A389D22/L0/001",
     "fc4a5098ed65539d534098b3c9ed8778eb649b0a6050e4680203aac4dbb07122"),
]

DDL = """
CREATE TABLE IF NOT EXISTS photo_reupload_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT NOT NULL,
    size_bytes INTEGER,
    taken_at TEXT,
    damaged_sha256 TEXT,
    damaged_rel_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    new_sha256 TEXT,
    new_rel_path TEXT,
    new_photo_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS photo_reupload_assets (
    request_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    expected_sha256 TEXT,
    PRIMARY KEY (request_id, device_id)
);
CREATE TABLE IF NOT EXISTS photo_reupload_misses (
    request_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    result TEXT,
    message TEXT,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (request_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_photo_reupload_requests_status ON photo_reupload_requests(status);
"""


def db_path_from_config(config_path):
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f).get("photo_index", {})
    db = cfg.get("db", "./archive/photo_index.db")
    return (PROJECT_ROOT / db).resolve() if not os.path.isabs(db) else Path(db)


def same_time(a, b):
    """ISO 문자열 두 개가 같은 시각인지 (오프셋 표기가 달라도 시각이 같으면 True)."""
    if not a or not b:
        return False
    a, b = str(a).strip(), str(b).strip()
    if a == b:
        return True
    try:
        da = datetime.fromisoformat(a.replace("Z", "+00:00"))
        db = datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return False
    if (da.tzinfo is None) != (db.tzinfo is None):
        return False
    return da == db


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def main(argv=None):
    parser = argparse.ArgumentParser(description="USB 손상 파일 재전송 요청 시드 (1회용)")
    parser.add_argument("--mode", choices=("confirmed5", "all36"), default="confirmed5",
                        help="confirmed5=확정 5개만(기본) · all36=36개 전부")
    parser.add_argument("--dry-run", action="store_true", help="DB 에 쓰지 않고 계획만 출력")
    parser.add_argument("--config", default=os.environ.get("PHOTO_INDEX_CONFIG") or str(PROJECT_ROOT / "config.json"),
                        help="config.json 경로 (기본: myAgent/config.json 또는 PHOTO_INDEX_CONFIG)")
    parser.add_argument("--db", default=None, help="사진 DB(sqlite) 경로 (기본: config.json photo_index.db)")
    args = parser.parse_args(argv)

    db_path = Path(args.db).expanduser().resolve() if args.db else db_path_from_config(args.config)
    if not db_path.is_file():
        print(f"[!] 사진 DB 가 없습니다: {db_path}", file=sys.stderr)
        return 2

    if args.dry_run:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if not args.dry_run:
            conn.executescript(DDL)
            conn.commit()
            tables_ready = True
        else:
            tables_ready = has_table(conn, "photo_reupload_requests")

        manifest = MANIFEST if args.mode == "all36" else [m for m in MANIFEST if m[0] in CONFIRMED_FILES]
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        actions = []

        for file_name, size_bytes, taken_at, damaged_sha in manifest:
            existing = None
            if tables_ready:
                existing = conn.execute(
                    "SELECT id, damaged_rel_path FROM photo_reupload_requests WHERE file_name = ? AND damaged_sha256 = ? "
                    "ORDER BY id LIMIT 1", (file_name, damaged_sha)).fetchone()
            damaged_rel = None
            if has_table(conn, "photos") and has_table(conn, "photo_files"):
                live = conn.execute(
                    "SELECT f.rel_path FROM photo_files f JOIN photos p ON p.id = f.photo_id "
                    "WHERE p.sha256 = ? AND f.missing = 0 ORDER BY f.id LIMIT 1", (damaged_sha,)).fetchone()
                damaged_rel = live["rel_path"] if live else None

            if existing is not None:
                request_id = existing["id"]
                if damaged_rel and not existing["damaged_rel_path"]:
                    actions.append(f"  · 요청 #{request_id} {file_name}: damaged_rel_path ← {damaged_rel}")
                    if not args.dry_run:
                        conn.execute("UPDATE photo_reupload_requests SET damaged_rel_path = ? WHERE id = ?",
                                     (damaged_rel, request_id))
            else:
                request_id = None
                actions.append(f"  + 요청 {file_name} ({size_bytes}B, {taken_at}) damaged_rel_path={damaged_rel or 'NULL(라이브 아님)'}")
                if not args.dry_run:
                    cur = conn.execute(
                        "INSERT INTO photo_reupload_requests (file_name, size_bytes, taken_at, damaged_sha256, "
                        "damaged_rel_path, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                        (file_name, size_bytes, taken_at, damaged_sha, damaged_rel, now))
                    request_id = cur.lastrowid

            # 기기별 asset 매핑 — ① phone_uploads 에서 (파일 이름 · 크기 · 촬영 시각)이 맞는 행 복사
            assets = {}
            if has_table(conn, "phone_uploads"):
                for r in conn.execute(
                        "SELECT device_id, asset_id, sha256, size_bytes, created_at FROM phone_uploads "
                        "WHERE file_name = ?", (file_name,)).fetchall():
                    if r["size_bytes"] == size_bytes and same_time(r["created_at"], taken_at):
                        assets[(r["device_id"], r["asset_id"])] = (r["sha256"] or "").lower() or None
            # ② 확정 5개의 명시 매핑(설계 조사에서 확인한 localIdentifier·정상본 sha) 최우선
            if args.mode == "confirmed5" or file_name in CONFIRMED_FILES:
                for c_file, device_id, asset_id, expected in CONFIRMED:
                    if c_file == file_name:
                        assets[(device_id, asset_id)] = expected.lower()

            if request_id is not None:
                for (device_id, asset_id), expected in assets.items():
                    if tables_ready and args.dry_run:
                        known = conn.execute(
                            "SELECT expected_sha256 FROM photo_reupload_assets WHERE request_id = ? AND device_id = ?",
                            (request_id, device_id)).fetchone()
                        if known is not None and (known[0] or "").lower() == (expected or ""):
                            continue
                    actions.append(f"      ↳ asset 기기 …{device_id[-8:]} {asset_id} expected={(expected or 'None')[:16]}…")
                    if not args.dry_run:
                        conn.execute(
                            "INSERT INTO photo_reupload_assets (request_id, device_id, asset_id, expected_sha256) "
                            "VALUES (?, ?, ?, ?) ON CONFLICT(request_id, device_id) DO UPDATE SET "
                            "asset_id = excluded.asset_id, expected_sha256 = excluded.expected_sha256",
                            (request_id, device_id, asset_id, expected))
            else:
                for (device_id, asset_id), expected in assets.items():
                    actions.append(f"      ↳ (새 요청) asset 기기 …{device_id[-8:]} {asset_id} expected={(expected or 'None')[:16]}…")

        if not args.dry_run:
            conn.commit()

        mode_text = "미리보기(dry-run, 쓰기 없음)" if args.dry_run else "적용 완료"
        print(f"🔁 재전송 요청 시드 — {args.mode} · {mode_text} · DB {db_path}")
        print(f"대상 {len(manifest)}개 · 변경 {sum(1 for a in actions if a.lstrip().startswith(('+', '·')))}건 · "
              f"asset {sum(1 for a in actions if '↳' in a)}건")
        for line in actions:
            print(line)
        if not tables_ready:
            print("(아직 재전송 테이블이 없어 dry-run 에서는 새로 넣을 요청만 표시했습니다)")
        if args.dry_run:
            print("실제로 적용하려면 --dry-run 을 빼고 실행하세요.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
