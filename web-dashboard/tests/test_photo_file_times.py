#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🗂️ 사진 상세보기 정보 패널 — 파일 수정 시각 · 파일 생성 시각 회귀 테스트

- GET /api/photos/<id> 응답의 modified_at · created_at (KST ISO 'YYYY-MM-DDTHH:MM:SS'):
  · 살아 있는 첫 파일의 실제 디스크 stat 을 우선합니다 (수정 시각 = st_mtime).
  · 생성 시각 = birth time (리눅스 ext4 statx STATX_BTIME). 파일시스템이 지원하지 않으면 null.
  · 매체가 연결되지 않았거나 파일이 없으면 DB 의 photo_files.modified_at(UTC)을 KST 로 바꿔 수정 시각으로 대신합니다.
  · photo_files 행의 modified_at(DB 원본 UTC 문자열)은 그대로 유지합니다.
- dashboard.html: 상세보기 <dl> 정보 패널에 '파일 수정 시각'·'파일 생성 시각'(없으면 '기록 없음') 2줄 배선.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_file_times.py' -v
"""

import ctypes
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
DAY = "2026-12-18"
# 2016-02-20 12:05:52 UTC = 2016-02-20 21:05:52 KST (실제 Pi DB photo_files.modified_at 형식)
DB_UTC = "2016-02-20T12:05:52+00:00"
DB_UTC_KST = "2016-02-20T21:05:52"
# 디스크 파일 mtime: 2024-10-26 13:45:30 UTC = 2024-10-26 22:45:30 KST
DISK_MTIME = datetime(2024, 10, 26, 13, 45, 30, tzinfo=timezone.utc).timestamp()
DISK_MTIME_KST = "2024-10-26T22:45:30"
# 파일 생성 시각: 2026-12-21 13:09:51 UTC = 2026-12-21 22:09:51 KST
BTIME = datetime(2026, 12, 21, 13, 9, 51, tzinfo=timezone.utc).timestamp()
BTIME_KST = "2026-12-21T22:09:51"


class FileTimeHelperTest(unittest.TestCase):
    def test_kst_iso_from_epoch(self):
        epoch = datetime(2016, 2, 20, 12, 5, 52, tzinfo=timezone.utc).timestamp()
        self.assertEqual(photos._kst_iso_from_epoch(epoch), DB_UTC_KST)
        self.assertEqual(photos._kst_iso_from_epoch(DISK_MTIME), DISK_MTIME_KST)
        for bad in (None, 0, -1, float("nan"), float("inf"), "abc"):
            self.assertIsNone(photos._kst_iso_from_epoch(bad), bad)

    def test_kst_iso_from_db(self):
        self.assertEqual(photos._kst_iso_from_db(DB_UTC), DB_UTC_KST)
        # 오프셋이 빠진 예전 값은 UTC 로 봅니다
        self.assertEqual(photos._kst_iso_from_db("2016-02-20T12:05:52"), DB_UTC_KST)
        self.assertEqual(photos._kst_iso_from_db("2024-10-26T13:45:30+00:00"), DISK_MTIME_KST)
        for bad in (None, "", "   ", "garbage"):
            self.assertIsNone(photos._kst_iso_from_db(bad), bad)

    def test_statx_struct_size_matches_linux_abi(self):
        self.assertEqual(ctypes.sizeof(photos._Statx), 256)

    def test_file_time_metadata_uses_st_mtime_and_birthtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.jpg"
            p.write_bytes(b"x")
            os.utime(p, (DISK_MTIME, DISK_MTIME))
            with mock.patch.object(photos, "_file_birthtime_epoch", return_value=None):
                mod, cre = photos._file_time_metadata(p)
            self.assertEqual(mod, DISK_MTIME_KST)
            self.assertIsNone(cre)
            with mock.patch.object(photos, "_file_birthtime_epoch", return_value=BTIME):
                mod, cre = photos._file_time_metadata(p)
            self.assertEqual((mod, cre), (DISK_MTIME_KST, BTIME_KST))
            # 없는 파일은 (None, None) — 예외를 내지 않습니다
            self.assertEqual(photos._file_time_metadata(Path(tmp) / "nope.jpg"), (None, None))

    def test_file_birthtime_epoch_is_real_value_or_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "b.jpg"
            p.write_bytes(b"x")
            got = photos._file_birthtime_epoch(p)
            # 이 테스트 환경(리눅스)이 birth time 을 주면 2000년 이후의 실제 시각이어야 합니다
            self.assertTrue(got is None or got > 946684800, got)


class PhotoFileTimesApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.ssd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        photos._schema_ready.clear()
        self._n = 0

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, *, on_disk=True, missing=False, db_modified_at=DB_UTC, mtime=DISK_MTIME):
        self._n += 1
        sha = hashlib.sha256(f"file-times-test-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', 'image', ?, ?)",
                (sha, f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            rel = f"2026/12/IMG_{pid}.JPG"
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, modified_at, missing) "
                "VALUES (?, 1, ?, ?, ?, ?)",
                (pid, rel, rel.rsplit("/", 1)[-1], db_modified_at, 1 if missing else 0)).lastrowid
            conn.commit()
            if on_disk and not missing:
                p = self.ssd_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
                os.utime(p, (mtime, mtime))
            return {"id": int(pid), "sha256": sha, "file_id": int(fid), "rel": rel}
        finally:
            conn.close()

    def test_detail_returns_disk_mtime_and_birthtime_in_kst(self):
        p = self.add_photo()
        with mock.patch.object(photos, "_file_birthtime_epoch", return_value=BTIME):
            resp = self.call("get", f"/api/photos/{p['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        d = resp.get_json()
        # 디스크 st_mtime 이 DB 값(DB_UTC_KST)보다 우선합니다
        self.assertEqual(d["modified_at"], DISK_MTIME_KST)
        self.assertEqual(d["created_at"], BTIME_KST)
        # photo_files 행의 modified_at 은 DB 원본(UTC) 그대로입니다
        self.assertEqual(d["files"][0]["modified_at"], DB_UTC)

    def test_detail_created_at_is_null_when_birthtime_unsupported(self):
        p = self.add_photo()
        with mock.patch.object(photos, "_file_birthtime_epoch", return_value=None):
            d = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertEqual(d["modified_at"], DISK_MTIME_KST)
        self.assertIsNone(d["created_at"])

    def test_detail_falls_back_to_db_modified_at_when_file_missing(self):
        p = self.add_photo(on_disk=False, missing=True)
        d = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertEqual(d["modified_at"], DB_UTC_KST)
        self.assertIsNone(d["created_at"])

    def test_detail_falls_back_to_db_modified_at_when_file_not_found_on_disk(self):
        p = self.add_photo(on_disk=False, missing=False)
        d = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertTrue(d["disconnected"])
        self.assertEqual(d["modified_at"], DB_UTC_KST)
        self.assertIsNone(d["created_at"])

    def test_detail_skips_copy_missing_on_disk_and_uses_live_file(self):
        p = self.add_photo()
        # 두 번째 매체(이름 'AAA' → ORDER BY m.name 에서 먼저)에 디스크에는 없는 사본을 넣습니다
        self.media.append({"name": "AAA", "path": str(Path(self.tmp.name) / "aaa"), "allow_root_filesystem": True})
        (Path(self.tmp.name) / "aaa").mkdir()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (2, 'AAA', 'u2', 'ext4', 'AAA')")
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, modified_at, missing) "
                "VALUES (?, 2, '2024/IMG_gone.JPG', 'IMG_gone.JPG', ?, 0)", (p["id"], DB_UTC))
            conn.commit()
        finally:
            conn.close()
        with mock.patch.object(photos, "_file_birthtime_epoch", return_value=BTIME):
            d = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertEqual(d["files"][0]["media"], "AAA")
        self.assertFalse(d["files"][0]["exists"])
        self.assertEqual(d["modified_at"], DISK_MTIME_KST)
        self.assertEqual(d["created_at"], BTIME_KST)


class PhotoFileTimesTemplateTest(unittest.TestCase):
    def test_viewer_info_panel_shows_file_times(self):
        for needle in (
            "${row('파일 수정 시각', formatTakenAt(d.modified_at))}",
            "${row('파일 생성 시각', d.created_at ? formatTakenAt(d.created_at) : '기록 없음')}",
            "function formatTakenAt(takenAt)",
        ):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # 기존 메타 항목(파일 크기) 바로 뒤, 형식 앞에 놓입니다
        block = TEMPLATE[TEMPLATE.index("${takenAtRowHtml(d.id)}"):TEMPLATE.index("${row('형식', d.format)}")]
        self.assertIn("'파일 수정 시각'", block)
        self.assertIn("'파일 생성 시각'", block)
        self.assertIn("row('파일 크기'", block)

    @unittest.skipUnless(esprima is not None, "esprima 없음")
    def test_main_script_still_parses(self):
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
