#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 대시보드 500 방어 · facets/태그 캐시 · singleflight · 성능 회귀 테스트

- photos._db(): PRAGMA busy_timeout>=60000 · WAL · synchronous=NORMAL.
- 여러 스레드가 처음 동시에 _db() 를 불러도 스키마 확인·마이그레이션은 한 번만 (duplicate column 500 없음).
- sqlite3.OperationalError(DB 잠김·스키마 오류)·OSError 는 HTML 500 대신 JSON 503 (code: db_busy/db_error/storage_error).
- 잘못된 쿼리 파라미터·JSON 본문(배열·비숫자 id 등)으로 500 이 나지 않습니다.
- 빈 DB 파일 · 예전 스키마 DB 도 스키마를 갖추고 200 으로 응답합니다.
- facets·tags 캐시는 조회수·클릭수(노출 집계) 쓰기에는 비워지지 않고(내용 서명), 내용이 바뀌면 무효화됩니다.
- 같은 키를 여러 요청이 동시에 비우면 singleflight 로 계산은 한 번만 합니다.
- 사진 뷰어: 인물 태그 칩에 마우스·포커스를 올리면 사진 속 얼굴 박스가 is-highlighted 로 강조됩니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, fs_uuid TEXT, fs_type TEXT,
    label TEXT, capacity_bytes INTEGER, last_mount_path TEXT, last_scan_started_at TEXT, last_scan_finished_at TEXT);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT UNIQUE NOT NULL, size_bytes INTEGER, format TEXT,
    mime_type TEXT, width INTEGER, height INTEGER, color_mode TEXT, bit_depth INTEGER, dpi_x REAL, dpi_y REAL,
    has_icc_profile INTEGER, is_animated INTEGER, frame_count INTEGER, orientation INTEGER, taken_at TEXT,
    digitized_at TEXT, exif_modified_at TEXT, camera_make TEXT, camera_model TEXT, lens_make TEXT, lens_model TEXT,
    software TEXT, artist TEXT, copyright TEXT, image_description TEXT, exposure_time TEXT, f_number REAL, iso INTEGER,
    focal_length REAL, focal_length_35mm INTEGER, exposure_program INTEGER, exposure_bias REAL, metering_mode INTEGER,
    flash INTEGER, white_balance INTEGER, gps_latitude REAL, gps_longitude REAL, gps_altitude REAL, gps_timestamp TEXT,
    phash TEXT, phash_variants TEXT, dhash TEXT, exif_json TEXT, error TEXT, first_indexed_at TEXT, analyzed_at TEXT);
CREATE TABLE IF NOT EXISTS photo_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, photo_id INTEGER, media_id INTEGER NOT NULL, rel_path TEXT NOT NULL,
    file_name TEXT, extension TEXT, size_bytes INTEGER, modified_at TEXT, changed_at TEXT,
    missing INTEGER DEFAULT 0, first_seen_at TEXT, last_seen_at TEXT, UNIQUE(media_id, rel_path));
CREATE TABLE IF NOT EXISTS photo_flags (
    sha256 TEXT PRIMARY KEY, sensitive INTEGER DEFAULT 0, note TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS photo_similar_pairs (a INTEGER NOT NULL, b INTEGER NOT NULL, distance INTEGER NOT NULL, PRIMARY KEY (a, b));
CREATE INDEX IF NOT EXISTS idx_photo_files_photo ON photo_files(photo_id);
CREATE INDEX IF NOT EXISTS idx_photos_phash ON photos(phash);
CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_at);
"""


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class _ApiBase(unittest.TestCase):
    """진짜 photos._db() 를 temp DB 로 향하게 하고(load_config 패치) API 를 부르는 헬퍼."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.cfg = {"db_path": self.db_path, "media": [{"name": "SSD", "path": str(Path(self.tmp.name) / "no-ssd")}],
                    "extensions": set()}
        p = mock.patch.object(pix, "load_config", side_effect=lambda: dict(self.cfg))
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        old_prop = dashboard_app.app.config.get("PROPAGATE_EXCEPTIONS")
        self.addCleanup(dashboard_app.app.config.__setitem__, "PROPAGATE_EXCEPTIONS", old_prop)
        dashboard_app.app.config["PROPAGATE_EXCEPTIONS"] = False
        photos._facets_cache.clear()
        photos._tags_cache.clear()
        photos._tag_weights_cache.clear()
        photos._data_stamp_cache["value"] = None
        photos._data_stamp_cache["path"] = None
        self._n = 0
        self.make_user()

    def tearDown(self):
        photos._facets_cache.clear()
        photos._tags_cache.clear()
        photos._tag_weights_cache.clear()
        photos._data_stamp_cache["value"] = None
        photos._data_stamp_cache["path"] = None

    def make_user(self):
        with self.client.session_transaction() as s:
            s.clear()
            s["authenticated"] = True
            s["username"] = "family"
            s["role"] = "user"

    def make_admin(self, on=True):
        with self.client.session_transaction() as s:
            if on:
                s["admin_authenticated"] = True
                s["admin_last_active"] = time.time()
                s["role"] = "admin"
            else:
                s.pop("admin_authenticated", None)
                s.pop("admin_last_active", None)

    def call(self, method, path, client=None, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(client or self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, *, taken_at="2026-12-18T09:00:00", tags=(), hidden=False, sensitive=False, missing=False):
        self._n += 1
        sha = hashlib.sha256(f"cache-test-{self._n}".encode()).hexdigest()
        now = pix.now_iso()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, taken_at, now)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at, changed_at) "
                "VALUES (?, 1, ?, ?, 0, ?, ?)",
                (pid, f"2026/12/IMG_{self._n}.JPG", f"IMG_{self._n}.JPG", now, now))
            conn.execute(
                "INSERT INTO photo_flags (sha256, hidden, sensitive, updated_at) VALUES (?, ?, ?, ?)",
                (sha, 1 if hidden else 0, 1 if sensitive else 0, now))
            for t in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", (sha, t))
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()


class Photo500HardeningTest(_ApiBase):
    def test_db_connection_sets_busy_timeout_wal_and_synchronous(self):
        conn, cfg = photos._db()
        try:
            self.assertGreaterEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 60000)
            self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)   # NORMAL
        finally:
            conn.close()

    def test_concurrent_first_db_call_migrates_once_without_duplicate_column_error(self):
        # 예전 photo_flags 표(hidden·liked 등 새 컬럼이 없는 DB)로 되돌린다
        self.add_photo(tags=("family",))
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            PRAGMA journal_mode=DELETE;
            DROP INDEX IF EXISTS idx_photo_flags_cov;
            ALTER TABLE photo_flags RENAME TO photo_flags_old;
            CREATE TABLE photo_flags (sha256 TEXT PRIMARY KEY, sensitive INTEGER DEFAULT 0, note TEXT, updated_at TEXT);
            INSERT INTO photo_flags SELECT sha256, sensitive, note, updated_at FROM photo_flags_old;
            DROP TABLE photo_flags_old;
        """)
        conn.commit()
        conn.close()
        photos._schema_ready.clear()
        errs = []

        def worker():
            try:
                c, _ = photos._db()
                c.close()
            except Exception as exc:   # noqa: BLE001
                errs.append((type(exc).__name__, str(exc)))

        ts = [threading.Thread(target=worker) for _ in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [], f"동시 첫 연결에서 오류: {errs[:3]}")
        conn = sqlite3.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertTrue({"hidden", "liked", "low_priority", "click_count", "rotation"} <= cols)
            idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_flags_cov", idx)
        finally:
            conn.close()

    def test_sqlite_locked_error_returns_json_503_not_500(self):
        for path in ("/api/photos/facets", "/api/photos", "/api/photos/tags", "/api/photos/days",
                     "/api/photos/1", "/api/faces/status"):
            with self.subTest(path=path):
                self.make_admin(True)
                with mock.patch.object(photos, "_db",
                                       side_effect=sqlite3.OperationalError("database is locked")):
                    resp = self.call("get", path)
                self.assertEqual(resp.status_code, 503, resp.get_data(as_text=True)[:200])
                self.assertTrue(resp.is_json, resp.content_type)
                data = resp.get_json()
                self.assertEqual(data["code"], "db_busy")
                self.assertIn("사용 중", data["error"])

    def test_other_sqlite_error_and_os_error_return_json_503(self):
        with mock.patch.object(photos, "_db", side_effect=sqlite3.OperationalError("no such column: xyz")):
            resp = self.call("get", "/api/photos/facets")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["code"], "db_error")
        with mock.patch.object(photos, "_db", side_effect=PermissionError(13, "Permission denied")):
            resp = self.call("get", "/api/photos")
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(resp.is_json)
        self.assertEqual(resp.get_json()["code"], "storage_error")

    def test_malformed_params_and_bodies_never_500(self):
        p = self.add_photo(tags=("family",))
        self.make_admin(True)
        cases = [
            ("get", "/api/photos?media=abc", {}),
            ("get", "/api/photos?media=1.5", {}),
            ("get", "/api/photos?page=abc&per_page=xyz&sort=weight", {}),
            ("put", f"/api/photos/{p['id']}/notes", {"json": {"links": ["str"]}}),
            ("put", f"/api/photos/{p['id']}/notes", {"json": {"tags": [{"a": 1}], "links": [{"url": "https://a.b"}]}}),
            ("put", f"/api/photos/{p['id']}/notes", {"json": [1, 2]}),
            ("post", "/api/photos/sensitive", {"json": {"ids": ["x"]}}),
            ("post", "/api/photos/sensitive", {"json": {"ids": 5}}),
            ("post", "/api/photos/hidden", {"json": [1]}),
            ("post", "/api/photos/cleanup/duplicates", {"json": {"groups": [1]}}),
            ("post", "/api/photos/cleanup/duplicates", {"json": {"groups": [{"photo_id": "x"}]}}),
            ("post", "/api/photos/cleanup/duplicates", {"json": {"groups": [{"photo_id": p["id"], "keep_file_ids": "x"}]}}),
            ("post", f"/api/photos/{p['id']}/vote", {"json": [1]}),
            ("post", f"/api/photos/{p['id']}/rotate", {"json": [1]}),
            ("put", "/api/photos/day-tags/2026-12-18", {"json": [1]}),
            ("post", "/api/photos/missing/purge", {"json": {"file_ids": "x"}}),
            ("post", "/api/photos/1/move", {"json": {"person_id": True}}),
        ]
        for method, path, kw in cases:
            with self.subTest(method=method, path=path, kw=kw):
                resp = self.call(method, path, **kw)
                self.assertLess(resp.status_code, 500, resp.get_data(as_text=True)[:200])
        # 숫자가 아닌 media 조건은 무시하고(400/500 아님) 그대로 목록을 돌려줍니다
        resp = self.call("get", "/api/photos?media=abc")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["total"], 1)

    def test_empty_db_file_initializes_schema_and_serves_200(self):
        empty = Path(self.tmp.name) / "empty.db"
        empty.write_bytes(b"")
        self.cfg["db_path"] = empty
        photos._schema_ready.clear()
        self.make_admin(True)
        for path in ("/api/photos", "/api/photos/facets", "/api/photos/tags", "/api/photos/days",
                     "/api/photos/missing", "/api/photos/hidden-rules", "/api/faces/status"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
                self.assertTrue(resp.is_json)
        facets = self.call("get", "/api/photos/facets").get_json()
        self.assertTrue(facets["available"])
        self.assertEqual(facets["total"], 0)

    def test_old_schema_db_migrates_and_serves_200(self):
        old = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old)
        conn.executescript(OLD_SCHEMA)
        conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        sha = hashlib.sha256(b"old-photo").hexdigest()
        pid = conn.execute("INSERT INTO photos (sha256, size_bytes, format, taken_at) VALUES (?, 10, 'JPEG', '2024-05-01T10:00:00')",
                           (sha,)).lastrowid
        conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, '2024/a.JPG', 'a.JPG', 0)",
                     (pid,))
        conn.commit()
        conn.close()
        self.cfg["db_path"] = old
        photos._schema_ready.clear()
        self.make_admin(True)
        for path in ("/api/photos", "/api/photos/facets", "/api/photos/tags", "/api/photos/days",
                     "/api/photos/1", "/api/photos/1/neighbors", "/api/faces/status", "/api/faces/photo/1"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        conn = sqlite3.connect(old)
        try:
            self.assertIn("hidden", {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")})
            self.assertIn("ignored", {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")})
            idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertTrue(set(pix.SCHEMA_INDEXES) <= idx, set(pix.SCHEMA_INDEXES) - idx)
        finally:
            conn.close()


class PhotoCacheAndSingleflightTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.p1 = self.add_photo(tags=("family", "trip"), taken_at="2026-12-18T09:00:00")
        self.p2 = self.add_photo(tags=("family",), taken_at="2026-12-19T09:00:00")
        self.p3 = self.add_photo(tags=("secret_tag",), hidden=True)
        self.make_admin(True)

    def _stamp(self):
        conn, cfg = photos._db()
        try:
            photos._data_stamp_cache["value"] = None
            return photos._data_stamp(conn, cfg["db_path"])
        finally:
            conn.close()

    def test_schema_indexes_exist(self):
        conn = sqlite3.connect(self.db_path)
        try:
            idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        finally:
            conn.close()
        for name in ("idx_photo_tags_tag_sha_src", "idx_photo_tags_sha_cover", "idx_photo_flags_cov",
                     "idx_photo_files_live_cov", "idx_photo_ai_caption"):
            self.assertIn(name, idx)

    def test_data_stamp_ignores_view_count_but_detects_content_change(self):
        before = self._stamp()
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE photo_flags SET view_count = COALESCE(view_count, 0) + 5, click_count = 3, "
                     "updated_at = '2026-12-20T10:00:00' WHERE sha256 = ?", (self.p1["sha256"],))
        conn.execute("INSERT OR IGNORE INTO photo_flags (sha256, view_count, updated_at) VALUES ('new-sha', 1, 'now')")
        conn.commit()
        conn.close()
        self.assertEqual(self._stamp(), before)   # 조회수·클릭수·updated_at 은 내용 서명을 바꾸지 않습니다
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, 'added_tag', 'ai')", (self.p1["sha256"],))
        conn.commit()
        conn.close()
        self.assertNotEqual(self._stamp(), before)   # 태그 추가는 서명이 바뀝니다

    def test_facets_cache_survives_impression_writes(self):
        orig = photos._facets_heavy
        with mock.patch.object(photos, "_facets_heavy", side_effect=orig) as spy:
            first = self.call("get", "/api/photos/facets")
            self.assertEqual(first.status_code, 200, first.get_data(as_text=True)[:200])
            self.assertEqual(first.get_json()["total"], 2)
            self.assertEqual(spy.call_count, 1)
            # 사진을 스크롤할 때마다 들어오는 노출 집계 쓰기
            imp = self.call("post", "/api/photos/impressions", json={"ids": [self.p1["id"], self.p2["id"]]})
            self.assertEqual(imp.status_code, 200, imp.get_data(as_text=True)[:200])
            click = self.call("post", f"/api/photos/{self.p1['id']}/click", json={})
            self.assertEqual(click.status_code, 200)
            second = self.call("get", "/api/photos/facets")
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.get_json()["total"], 2)
            self.assertEqual(spy.call_count, 1, "노출 집계 쓰기 때문에 facets 캐시가 다시 계산되면 안 됩니다")

    def test_tags_cache_survives_impression_writes(self):
        orig = photos._tags_heavy
        with mock.patch.object(photos, "_tags_heavy", side_effect=orig) as spy:
            first = self.call("get", "/api/photos/tags").get_json()["tags"]
            self.assertEqual({t["tag"]: t["count"] for t in first}, {"family": 2, "trip": 1})
            self.assertEqual(spy.call_count, 1)
            self.call("post", "/api/photos/impressions", json={"ids": [self.p1["id"]]})
            second = self.call("get", "/api/photos/tags").get_json()["tags"]
            self.assertEqual({t["tag"]: t["count"] for t in second}, {"family": 2, "trip": 1})
            self.assertEqual(spy.call_count, 1, "노출 집계 쓰기 때문에 태그 캐시가 다시 계산되면 안 됩니다")

    def test_cache_invalidated_when_content_changes(self):
        first = self.call("get", "/api/photos/facets").get_json()
        self.assertEqual(first["total"], 2)
        self.assertEqual(self.call("get", "/api/photos/tags").get_json()["tags"][0]["tag"], "family")
        # 숨김 처리 (내용 변경) → 쓰기 API 가 캐시를 비우고 바로 새 결과
        resp = self.call("post", "/api/photos/hidden", json={"ids": [self.p2["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(photos._facets_cache, {})
        self.assertEqual(photos._tags_cache, {})
        self.assertEqual(self.call("get", "/api/photos/facets").get_json()["total"], 1)
        tags = {t["tag"]: t["count"] for t in self.call("get", "/api/photos/tags").get_json()["tags"]}
        self.assertEqual(tags, {"family": 1, "trip": 1})
        # 관리자가 숨김 보기를 켜면 다른 가시성 키로 새로 계산
        shown = self.call("get", "/api/photos/tags?show_hidden=1").get_json()["tags"]
        self.assertEqual({t["tag"]: t["count"] for t in shown}, {"family": 2, "trip": 1, "secret_tag": 1})

    def test_facets_singleflight_concurrent_requests_compute_once(self):
        self._run_singleflight("/api/photos/facets", "_facets_heavy", "total", 6)

    def test_tags_singleflight_concurrent_requests_compute_once(self):
        self._run_singleflight("/api/photos/tags", "_tags_heavy", "tags", 5)

    def _run_singleflight(self, path, fn_name, field, n):
        photos._facets_cache.clear()
        photos._tags_cache.clear()
        photos._data_stamp_cache["value"] = None
        orig = getattr(photos, fn_name)
        calls = {"n": 0}
        lock = threading.Lock()

        def slow(conn):
            with lock:
                calls["n"] += 1
            time.sleep(0.18)
            return orig(conn)

        barrier = threading.Barrier(n)
        results = []

        def worker(i):
            client = dashboard_app.app.test_client()
            login_viewer(client)
            with client.session_transaction() as s:
                s["authenticated"] = True
                s["username"] = "family"
                s["role"] = "admin"
                s["admin_authenticated"] = True
                s["admin_last_active"] = time.time()
            barrier.wait()
            try:
                resp = self.call("get", path, client=client)
                results.append((i, resp.status_code, resp.get_json()))
            except Exception as exc:   # noqa: BLE001
                results.append((i, 0, {"error": f"{type(exc).__name__}: {exc}", "tb": traceback.format_exc()}))

        with mock.patch.object(photos, fn_name, side_effect=slow):
            ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        codes = [r[1] for r in results]
        self.assertEqual(codes, [200] * n, f"응답 상태: {results}")
        self.assertTrue(all(field in r[2] for r in results))
        self.assertEqual(calls["n"], 1, f"동시 요청 {n}개인데 계산이 {calls['n']}번 돌았습니다 (singleflight 실패)")


class ViewerFaceHighlightUxTest(unittest.TestCase):
    """상세보기의 인물 태그 칩 호버/포커스 → 사진 속 얼굴 박스 강조."""

    def test_template_wiring(self):
        for needle in (".photo-face-box.is-highlighted", ".photo-face-box.is-highlighted .photo-face-tag",
                       "highlightViewerFaceChip(this)", "clearViewerFaceHighlight()",
                       "onmouseenter=\"highlightViewerFaceChip(this)\"", "onmouseleave=\"clearViewerFaceHighlight()\"",
                       "onfocus=\"highlightViewerFaceChip(this)\"", "onblur=\"clearViewerFaceHighlight()\"",
                       "data-face-name=", "applyViewerFaceHighlight()"):
            self.assertIn(needle, TEMPLATE, needle)
        # 인물 태그(source='face') 칩에만 강조 배선
        chip = _fn("viewerTagChipHtml")
        self.assertIn("src === 'face'", chip)
        self.assertIn("data-face-name=", chip)
        self.assertIn("highlightViewerFaceChip(this)", chip)
        # 얼굴 칩(👥 인물 태그)에도 배선 + face_id 전달
        chips = _fn("renderViewerFaceChips")
        self.assertIn("data-face-id=\"${fid}\"", chips)
        self.assertIn("onmouseenter=\"highlightViewerFaceChip(this)\"", chips)
        self.assertIn("onfocus=\"highlightViewerFaceChip(this)\"", chips)
        overlay = _fn("renderPhotoFaceOverlay")
        self.assertIn("applyViewerFaceHighlight()", overlay)
        clear = _fn("clearPhotoFaceOverlay")
        self.assertIn("viewerFaceHighlight = null", clear)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_highlight_toggles_boxes_by_name_and_clears(self):
        ctx = quickjs.Context()
        ctx.eval("var photoState = {};")
        ctx.eval(_fn("highlightViewerFaceChip"))
        ctx.eval(_fn("setViewerFaceHighlight"))
        ctx.eval(_fn("applyViewerFaceHighlight"))
        ctx.eval(_fn("clearViewerFaceHighlight"))
        ctx.eval("""
          var boxes = [
            {dataset: {name: 'Person A', faceId: '11'}, classes: {}},
            {dataset: {name: 'Person A', faceId: '12'}, classes: {}},
            {dataset: {name: 'Person B', faceId: '13'}, classes: {}},
            {dataset: {faceId: '14'}, classes: {}},
          ];
          boxes.forEach(function (b) {
            b.classList = {
              toggle: function (c, on) { b.classes[c] = !!on; },
              remove: function (c) { delete b.classes[c]; },
            };
          });
          var overlay = { querySelectorAll: function (sel) {
            if (sel === '.photo-face-box') return boxes;
            if (sel === '.photo-face-box.is-highlighted') return boxes.filter(function (b) { return b.classes['is-highlighted']; });
            return [];
          } };
          var document = { getElementById: function (id) { return id === 'photoFaceOverlay' ? overlay : null; } };
        """)
        # 같은 이름의 얼굴이 여러 개면 모두 강조
        ctx.eval("highlightViewerFaceChip({dataset: {name: 'Person A'}});")
        self.assertTrue(ctx.eval("!!boxes[0].classes['is-highlighted']"))
        self.assertTrue(ctx.eval("!!boxes[1].classes['is-highlighted']"))
        self.assertFalse(ctx.eval("!!boxes[2].classes['is-highlighted']"))
        self.assertFalse(ctx.eval("!!boxes[3].classes['is-highlighted']"))
        # mouseleave/focusout → 빠짐
        ctx.eval("clearViewerFaceHighlight();")
        self.assertFalse(ctx.eval("boxes.some(function (b) { return !!b.classes['is-highlighted']; })"))
        # source='face' 태그 칩 — data-face-name 으로도 같은 강조 (대소문자 무시)
        ctx.eval("highlightViewerFaceChip({dataset: {faceName: 'person b'}});")
        self.assertTrue(ctx.eval("!!boxes[2].classes['is-highlighted']"))
        self.assertFalse(ctx.eval("!!boxes[0].classes['is-highlighted']"))
        # 이름 없는 얼굴(미분류)은 강조하지 않음
        ctx.eval("clearViewerFaceHighlight(); highlightViewerFaceChip({dataset: {}});")
        self.assertFalse(ctx.eval("boxes.some(function (b) { return !!b.classes['is-highlighted']; })"))
        # 얼굴이 늦게 그려져도(renderPhotoFaceOverlay → applyViewerFaceHighlight) 유지
        ctx.eval("setViewerFaceHighlight({name: 'Person A'});")
        ctx.eval("boxes.forEach(function (b) { b.classes = {}; });")
        ctx.eval("applyViewerFaceHighlight();")
        self.assertTrue(ctx.eval("!!boxes[0].classes['is-highlighted']"))
        self.assertTrue(ctx.eval("!!boxes[1].classes['is-highlighted']"))
        self.assertFalse(ctx.eval("!!boxes[2].classes['is-highlighted']"))
        # 얼굴 id 로도 강조 가능
        ctx.eval("clearViewerFaceHighlight(); setViewerFaceHighlight({faceId: '14'});")
        self.assertTrue(ctx.eval("!!boxes[3].classes['is-highlighted']"))


if __name__ == "__main__":
    unittest.main()
