#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📦 사진 이동·이름 변경 자동 감지 및 히스토리 sha256 연속성 회귀 테스트

- photo_history.sha256 컬럼·idx_photo_history_sha256 인덱스 자동 생성(새 DB·예전 DB 모두).
- 예전 DB(sha256 컬럼 없는 photo_history)를 열면 ALTER TABLE 로 컬럼을 더하고
  photo_id 로 photos 와 조인해 기존 행의 sha256 을 자동 백필합니다.
- record_photo_history 는 photo_id 로 photos.sha256 을 조회해 함께 저장(호출부가 넘기면 우선).
- list_photo_history 는 photo_id 가 같거나 같은 sha256 인 기록을 중복 없이 시간순으로 돌려줍니다.
- scan_medium/index_file 의 이동 감지:
    파일 이동(폴더 변경) → photo_id·photo_flags·photo_faces·photo_ai·photo_tag·photo_history 유지 + moved
    파일명 변경 → photo_id 유지 + renamed
    폴더명 변경(다수 파일) → 모두 photo_id 유지 + moved
    폴더·파일명 둘 다 변경 → moved
    진짜 복사본(원본 경로 유지) → moved 오발송 없음, 두 파일 행 모두 유지(추가 scanned)
- 이동한 파일은 missing_delete 로 잘못 지워지지 않고, purge_missing_photo_files 뒤에도 살아 있습니다.
- GET /api/photos/<id>/history 는 같은 sha256 의 옛 photo_id 기록도 함께 보여 줍니다.
- dashboard.html '🕒 이 사진의 기록' 타임라인의 moved/renamed 아이콘·라벨·경로 표시.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_move_history.py' -v
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _make_png(path: Path, color=(30, 120, 210)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), color).save(path, "PNG")
    return path


class PhotoHistoryShaSchemaTest(unittest.TestCase):
    """photo_history.sha256 컬럼·인덱스·백필·기록·조회."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"

    def test_new_db_has_sha256_column_and_index(self):
        conn = pix.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_history)")}
            self.assertIn("sha256", cols)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_history_sha256", indexes)
            self.assertIn("idx_photo_history_sha256", pix.SCHEMA_INDEXES)
            self.assertIn("sha256", photos.SCHEMA_REQUIRED_COLUMNS["photo_history"])
            self.assertIn("photo_history", photos.SCHEMA_REQUIRED_TABLES)
        finally:
            conn.close()

    def test_legacy_history_table_gets_sha256_column_and_backfill(self):
        # 예전 스키마(sha256 컬럼 없는 photo_history)를 가진 DB 를 만듭니다
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (5, 'sha-5', 't')")
            conn.execute("DROP TABLE photo_history")
            conn.execute(
                "CREATE TABLE photo_history ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, photo_id INTEGER NOT NULL, event_type TEXT NOT NULL,"
                " actor TEXT, model TEXT, detail TEXT, created_at REAL NOT NULL)")
            conn.execute("CREATE INDEX idx_photo_history_photo_id ON photo_history(photo_id, created_at DESC)")
            conn.execute("INSERT INTO photo_history (photo_id, event_type, actor, detail, created_at) "
                         "VALUES (5, 'registered', '스캔', 'SSD:a.jpg', 100.0)")
            conn.execute("INSERT INTO photo_history (photo_id, event_type, actor, detail, created_at) "
                         "VALUES (5, 'rotated', '관리자', '오른쪽 90°', 200.0)")
            # 이미 지워진 photo_id(99) 의 옛 기록은 채울 sha256 이 없어 NULL 로 남습니다
            conn.execute("INSERT INTO photo_history (photo_id, event_type, actor, detail, created_at) "
                         "VALUES (99, 'registered', '스캔', 'SSD:gone.jpg', 50.0)")
            conn.commit()
        finally:
            conn.close()
        # 다시 열면 자동 마이그레이션(ALTER TABLE + 백필 + 인덱스)
        conn = pix.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_history)")}
            self.assertIn("sha256", cols)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_history_sha256", indexes)
            rows = conn.execute("SELECT photo_id, event_type, sha256 FROM photo_history ORDER BY created_at").fetchall()
            self.assertEqual(len(rows), 3)
            by_key = {(r["photo_id"], r["event_type"]): r["sha256"] for r in rows}
            self.assertEqual(by_key[(5, "registered")], "sha-5")
            self.assertEqual(by_key[(5, "rotated")], "sha-5")
            self.assertIsNone(by_key[(99, "registered")])
            # 기존 기록은 그대로 보입니다
            events = pix.list_photo_history(conn, 5)
            self.assertEqual([e["event_type"] for e in events], ["rotated", "registered"])
        finally:
            conn.close()

    def test_record_auto_fills_sha256_and_explicit_value_wins(self):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (7, 'sha-7', 't')")
            self.assertTrue(pix.record_photo_history(conn, 7, "registered", actor="스캔", created_at=1000.0))
            self.assertTrue(pix.record_photo_history(conn, 7, "rotated", detail="오른쪽 90°",
                                                     created_at=2000.0, sha256="sha-explicit"))
            self.assertTrue(pix.record_photo_history_by_sha(conn, "sha-7", "tag_updated", detail="#가족"))
            conn.commit()
            rows = conn.execute("SELECT event_type, sha256 FROM photo_history ORDER BY created_at").fetchall()
            got = {r["event_type"]: r["sha256"] for r in rows}
            self.assertEqual(got["registered"], "sha-7")
            self.assertEqual(got["rotated"], "sha-explicit")
            self.assertEqual(got["tag_updated"], "sha-7")
        finally:
            conn.close()

    def test_list_merges_same_sha_across_photo_ids_without_duplicates(self):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (20, 'sha-same', 't')")
            # 지금 photo_id(20) 의 기록
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (20, 'sha-same', 'registered', '스캔', 'SSD:B.jpg', 3000.0)")
            # 예전에 갈렸던 photo_id(10) 의 같은 내용 기록
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (10, 'sha-same', 'rotated', '관리자', '오른쪽 90°', 1000.0)")
            # 같은 옛 photo_id 라도 다른 내용이면 섞이지 않습니다
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (10, 'sha-other', 'ai_analyzed', 'AI', '다른 사진', 2000.0)")
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (10, NULL, 'scanned', '스캔', 'sha 없음', 500.0)")
            conn.commit()
            events = pix.list_photo_history(conn, 20)
            self.assertEqual([e["event_type"] for e in events], ["registered", "rotated"])
            ids = [e["id"] for e in events]
            self.assertEqual(len(ids), len(set(ids)))     # 중복 id 없음
            # 직접 sha256 을 넘겨도 같습니다
            self.assertEqual([e["event_type"] for e in pix.list_photo_history(conn, 20, sha256="sha-same")],
                             ["registered", "rotated"])
            # 다른 사진(photo_id 30)은 아무 기록도 없습니다
            self.assertEqual(pix.list_photo_history(conn, 30), [])
        finally:
            conn.close()

    def test_record_by_sha_and_list_survive_legacy_table_without_sha_column(self):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (3, 'sha-3', 't')")
            conn.execute("DROP TABLE photo_history")
            conn.execute("CREATE TABLE photo_history (id INTEGER PRIMARY KEY AUTOINCREMENT, photo_id INTEGER NOT NULL,"
                         " event_type TEXT NOT NULL, actor TEXT, model TEXT, detail TEXT, created_at REAL NOT NULL)")
            conn.execute("INSERT INTO photo_history (photo_id, event_type, created_at) VALUES (3, 'registered', 1.0)")
            conn.commit()
            # sha256 컬럼이 없어도 photo_id 기준으로 조회는 살아 있습니다
            self.assertEqual([e["event_type"] for e in pix.list_photo_history(conn, 3)], ["registered"])
            # 기록은 sha256 컬럼이 없으면 조용히 실패하고 본 작업을 깨지 않습니다
            self.assertFalse(pix.record_photo_history(conn, 3, "rotated"))
        finally:
            conn.close()


class PhotoMoveScanTest(unittest.TestCase):
    """스캐너의 이동·이름 변경 자동 감지 (photo_id·다른 표·히스토리 유지)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path), "fill_exif_dates": False,
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
        }), encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.config)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.cfg = pix.load_config()
        self.m = self.cfg["media"][0]
        self._color = 10

    # ---- helpers ----
    def put(self, rel):
        self._color = (self._color + 37) % 256
        return _make_png(self.media / rel, (self._color, (self._color * 3) % 256, 120))

    def scan(self):
        with contextlib.redirect_stdout(io.StringIO()):
            pix.scan_medium(self.conn, self.m, self.cfg)

    def photos(self):
        return self.conn.execute("SELECT id, sha256 FROM photos ORDER BY id").fetchall()

    def files(self):
        return self.conn.execute("SELECT * FROM photo_files ORDER BY id").fetchall()

    def events(self, photo_id):
        return pix.list_photo_history(self.conn, photo_id)

    def add_extras(self, photo_id, sha):
        now = pix.now_iso()
        self.conn.execute("INSERT INTO photo_flags (sha256, liked, note, updated_at) VALUES (?, 1, '내 메모', ?)",
                          (sha, now))
        self.conn.execute("INSERT INTO photo_ai (sha256, caption, analyzed_at) VALUES (?, '공원 산책', ?)",
                          (sha, now))
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '가족', 'user')", (sha,))
        self.conn.execute("INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, created_at, updated_at) "
                          "VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.9, ?, ?)", (sha, now, now))
        self.assertTrue(pix.record_photo_history(self.conn, photo_id, "rotated", actor="관리자",
                                                 detail="오른쪽 90°", created_at=1.0))
        self.conn.commit()

    def assert_extras_intact(self, sha):
        self.assertEqual(self.conn.execute("SELECT liked, note FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()[:],
                         (1, "내 메모"))
        self.assertEqual(self.conn.execute("SELECT caption FROM photo_ai WHERE sha256 = ?", (sha,)).fetchone()[0],
                         "공원 산책")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?", (sha,)).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_faces WHERE sha256 = ?", (sha,)).fetchone()[0], 1)

    # ---- tests ----
    def test_move_to_another_folder_keeps_photo_id_and_records_moved(self):
        src = self.put("2026/01/IMG_0001.png")
        self.scan()
        p = self.photos()[0]
        pid, sha = p["id"], p["sha256"]
        self.add_extras(pid, sha)
        before = self.conn.execute("SELECT first_seen_at FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()[0]

        dest = self.media / "2026/02/IMG_0001.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        self.scan()

        # 새 photo_id 가 생기지 않고 기존 photo_id 가 그대로 유지됩니다
        self.assertEqual([(r["id"], r["sha256"]) for r in self.photos()], [(pid, sha)])
        self.assert_extras_intact(sha)
        rows = self.files()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["photo_id"], pid)
        self.assertEqual(rows[0]["rel_path"], "2026/02/IMG_0001.png")
        self.assertEqual(rows[0]["file_name"], "IMG_0001.png")
        self.assertEqual(rows[0]["missing"], 0)
        self.assertEqual(rows[0]["first_seen_at"], before)

        ev = self.events(pid)
        kinds = [e["event_type"] for e in ev]
        self.assertEqual(kinds.count("moved"), 1)
        self.assertNotIn("renamed", kinds)
        moved = [e for e in ev if e["event_type"] == "moved"][0]
        self.assertEqual(moved["label"], "이동")
        self.assertEqual(moved["icon"], "📁")
        self.assertEqual(moved["actor"], "스캔")
        self.assertIn("2026/01/IMG_0001.png → 2026/02/IMG_0001.png", moved["detail"])
        self.assertIn("TestMedia:", moved["detail"])
        # 이전 기록(등록·회전)도 그대로 남아 있고, '새 위치에서 발견(scanned)' 이벤트가 대신 들어가지 않았습니다
        self.assertIn("registered", kinds)
        self.assertIn("rotated", kinds)
        self.assertNotIn("scanned", kinds)
        # 이동은 사라짐 삭제(missing_delete)로 기록되지 않습니다
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_auto_log WHERE action = 'missing_delete'").fetchone()[0], 0)

    def test_rename_in_same_folder_keeps_photo_id_and_records_renamed(self):
        src = self.put("2026/01/IMG_0001.png")
        self.scan()
        p = self.photos()[0]
        pid, sha = p["id"], p["sha256"]
        src.rename(self.media / "2026/01/부산_여행.png")
        self.scan()

        self.assertEqual(len(self.photos()), 1)
        self.assertEqual(self.photos()[0]["id"], pid)
        rows = self.files()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "2026/01/부산_여행.png")
        self.assertEqual(rows[0]["file_name"], "부산_여행.png")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_files").fetchone()[0], 1)
        ev = self.events(pid)
        renamed = [e for e in ev if e["event_type"] == "renamed"]
        self.assertEqual(len(renamed), 1)
        self.assertEqual(renamed[0]["label"], "이름 변경")
        self.assertEqual(renamed[0]["icon"], "✏️")
        self.assertEqual(renamed[0]["detail"], "TestMedia:2026/01/IMG_0001.png → 2026/01/부산_여행.png")
        self.assertNotIn("moved", [e["event_type"] for e in ev])

    def test_folder_and_name_change_together_is_moved(self):
        src = self.put("A/IMG_0001.png")
        self.scan()
        pid = self.photos()[0]["id"]
        dest = self.media / "B/다른이름.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        self.scan()
        kinds = [e["event_type"] for e in self.events(pid)]
        self.assertEqual(kinds.count("moved"), 1)
        self.assertNotIn("renamed", kinds)

    def test_folder_rename_moves_every_file(self):
        for i, name in enumerate(("IMG_0001.png", "IMG_0002.png", "IMG_0003.png")):
            self.put(f"2026/여행/{name}")
        self.scan()
        before = {r["sha256"]: r["id"] for r in self.photos()}
        self.assertEqual(len(before), 3)
        (self.media / "2026/여행").rename(self.media / "2026/부산여행")
        self.scan()

        after = {r["sha256"]: r["id"] for r in self.photos()}
        self.assertEqual(after, before)     # 세 장 모두 photo_id 유지
        rows = self.files()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["rel_path"].startswith("2026/부산여행/") for r in rows))
        self.assertEqual(sum(int(r["missing"] or 0) for r in rows), 0)
        for pid in before.values():
            kinds = [e["event_type"] for e in self.events(pid)]
            self.assertEqual(kinds.count("moved"), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_auto_log WHERE action = 'missing_delete'").fetchone()[0], 0)

    def test_true_copy_is_not_reported_as_move(self):
        src = self.put("2026/01/IMG_0001.png")
        self.scan()
        pid = self.photos()[0]["id"]
        copy = self.media / "백업/IMG_0001_복사.png"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(src.read_bytes())     # 원본 경로는 그대로 살아 있음
        self.scan()

        self.assertEqual(len(self.photos()), 1)
        rows = self.files()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["rel_path"] for r in rows}, {"2026/01/IMG_0001.png", "백업/IMG_0001_복사.png"})
        self.assertTrue(all(r["photo_id"] == pid and int(r["missing"] or 0) == 0 for r in rows))
        ev = self.events(pid)
        kinds = [e["event_type"] for e in ev]
        self.assertNotIn("moved", kinds)
        self.assertNotIn("renamed", kinds)
        scanned = [e for e in ev if e["event_type"] == "scanned"]
        self.assertTrue(any("백업/IMG_0001_복사.png" in (e["detail"] or "") for e in scanned))

        # 복사본이 생긴 뒤 원본만 지우면 그건 이동이 아니라 삭제입니다 (남은 사본은 그대로)
        src.unlink()
        self.scan()
        rows = self.files()
        self.assertEqual([r["rel_path"] for r in rows], ["백업/IMG_0001_복사.png"])
        self.assertEqual(rows[0]["photo_id"], pid)
        self.assertEqual(len(self.photos()), 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_auto_log WHERE action = 'missing_delete'").fetchone()[0], 1)
        kinds = [e["event_type"] for e in self.events(pid)]
        self.assertNotIn("moved", [k for k in kinds][-1:])   # 삭제 뒤 새 moved 이벤트 없음
        self.assertEqual(kinds.count("moved"), 0)

    def test_moved_file_is_not_deleted_by_missing_delete_and_survives_purge(self):
        src = self.put("2026/01/IMG_0001.png")
        self.scan()
        p = self.photos()[0]
        pid, sha = p["id"], p["sha256"]
        self.add_extras(pid, sha)
        dest = self.media / "2026/03/IMG_0001.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        self.scan()

        # missing 행이 남지 않고, 사라짐 정리(missing_delete→purge)를 돌려도 이동 파일은 그대로입니다
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_files WHERE missing = 1").fetchone()[0], 0)
        res = pix.purge_missing_photo_files(self.conn)
        self.assertEqual(res["deleted_files"], 0)
        self.assertEqual(res["deleted_photos"], 0)
        self.assertEqual(len(self.photos()), 1)
        self.assertEqual(self.files()[0]["rel_path"], "2026/03/IMG_0001.png")
        self.assert_extras_intact(sha)
        events = self.events(pid)
        self.assertIn("moved", [e["event_type"] for e in events])
        self.assertIn("rotated", [e["event_type"] for e in events])
        for e in events:
            # 새로 쌓인 기록에도 sha256 이 함께 저장됩니다
            row = self.conn.execute("SELECT sha256 FROM photo_history WHERE id = ?", (e["id"],)).fetchone()
            self.assertEqual(row[0], sha)

    def test_previously_missing_row_is_revived_by_move(self):
        src = self.put("2026/01/IMG_0001.png")
        self.scan()
        pid = self.photos()[0]["id"]
        # 사라짐으로 표시돼 있던 옛 행 (예전 스캔에서 폴더를 못 읽어 missing=1 로 남은 경우)
        self.conn.execute("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (pid,))
        self.conn.commit()
        dest = self.media / "2026/02/IMG_0001.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        self.scan()
        rows = self.files()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "2026/02/IMG_0001.png")
        self.assertEqual(rows[0]["missing"], 0)
        self.assertEqual(len(self.photos()), 1)
        self.assertIn("moved", [e["event_type"] for e in self.events(pid)])

    def test_dashboard_rename_and_move_record_history(self):
        self.put("2026/01/IMG_0001.png")
        self.scan()
        pid = self.photos()[0]["id"]
        fid = self.files()[0]["id"]
        self.assertEqual(pix.rename_file(self.conn, self.cfg, fid, "새이름"), "2026/01/새이름.png")
        renamed = [e for e in self.events(pid) if e["event_type"] == "renamed"]
        self.assertEqual(len(renamed), 1)
        self.assertEqual(renamed[0]["actor"], "관리자")
        self.assertEqual(renamed[0]["detail"], "TestMedia:2026/01/IMG_0001.png → 2026/01/새이름.png")
        self.assertEqual(pix.move_file(self.conn, self.cfg, fid, "2026/02"), "2026/02/새이름.png")
        moved = [e for e in self.events(pid) if e["event_type"] == "moved"]
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["actor"], "관리자")
        self.assertEqual(moved[0]["detail"], "TestMedia:2026/01/새이름.png → 2026/02/새이름.png")
        # 다시 스캔해도 이력이 중복으로 쌓이지 않고 photo_id 도 그대로입니다
        self.scan()
        self.assertEqual(len(self.photos()), 1)
        self.assertEqual(self.photos()[0]["id"], pid)
        self.assertEqual(self.files()[0]["rel_path"], "2026/02/새이름.png")
        kinds = [e["event_type"] for e in self.events(pid)]
        self.assertEqual(kinds.count("moved"), 1)
        self.assertEqual(kinds.count("renamed"), 1)

    def test_genuinely_deleted_file_is_still_purged(self):
        keep = self.put("2026/01/IMG_0001.png")
        gone = self.put("2026/01/IMG_0002.png")
        self.scan()
        self.assertEqual(len(self.photos()), 2)
        gone.unlink()
        self.scan()
        self.assertEqual(len(self.photos()), 1)
        rows = self.files()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rel_path"], "2026/01/IMG_0001.png")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_auto_log WHERE action = 'missing_delete'").fetchone()[0], 1)
        self.assertTrue(keep.exists())


class PhotoHistoryShaApiTest(unittest.TestCase):
    """GET /api/photos/<id>/history — 같은 sha256 의 다른 photo_id 기록도 함께."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        login_viewer(self.client)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def test_history_includes_same_sha_rows_from_old_photo_id(self):
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute("INSERT INTO photos (id, sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                               "VALUES (20, 'sha-shared', 100, 'PNG', 'image', '2026-12-18T09:00:00', ?)",
                               (pix.now_iso(),)).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                         "VALUES (20, 1, '2026/02/IMG.JPG', 'IMG.JPG', 0)")
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (20, 'sha-shared', 'registered', '스캔', 'SSD:2026/01/IMG.JPG', 3000.0)")
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (10, 'sha-shared', 'rotated', '관리자', '오른쪽 90°', 1000.0)")
            conn.execute("INSERT INTO photo_history (photo_id, sha256, event_type, actor, detail, created_at) "
                         "VALUES (10, 'sha-other', 'ai_analyzed', 'AI', '다른 사진', 2000.0)")
            conn.commit()
        finally:
            conn.close()
        resp = self.call("get", f"/api/photos/{pid}/history")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["sha256"], "sha-shared")
        self.assertEqual(data["count"], 2)
        self.assertEqual([e["event_type"] for e in data["events"]], ["registered", "rotated"])
        self.assertEqual(len({e["id"] for e in data["events"]}), 2)


class PhotoMoveHistoryTemplateTest(unittest.TestCase):
    """dashboard.html 타임라인의 moved/renamed 아이콘·라벨·경로 표시."""

    def test_labels_and_icons_defined(self):
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["moved"], ("이동", "📁"))
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["renamed"], ("이름 변경", "✏️"))

    def test_template_formats_move_detail(self):
        for needle in ("photoHistoryDetailHtml", "ev.event_type === 'moved' || ev.event_type === 'renamed'",
                       "ph-move", "ph-from", "ph-arrow", "ph-to",
                       '.photo-history-item[data-event="moved"]', '.photo-history-item[data-event="renamed"]',
                       "photoHistoryDetailHtml(ev)"):
            self.assertIn(needle, TEMPLATE, f"dashboard.html 에 {needle!r} 가 없습니다")

    def test_js_syntax_esprima(self):
        import re
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
