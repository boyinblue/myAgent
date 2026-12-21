#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""photo_index.db SQLite 락 재시도 · 짧은 배치 트랜잭션 · busy_timeout 전수 적용 회귀 테스트

- 실제 별도 스레드/연결이 BEGIN IMMEDIATE 로 잠시 DB 를 잠근 상태에서
  purge_missing_photo_files · /api/photos/missing/purge · /api/photos/absent/purge ·
  /api/history/events 저장이 재시도로 성공합니다.
- 잠김이 계속되면 사진 DB 정리 API 와 history.py 가 JSON 503 {"code": "db_busy"} 와
  한국어 안내 문구를 돌려줍니다.
- photo_index.db 에 연결하는 모든 경로가 busy_timeout >= 60000 · WAL · synchronous=NORMAL ·
  timeout >= 60 을 적용합니다.
- 대량 purge 는 150건 안팎의 짧은 배치로 커밋합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import gemini_usage  # noqa: E402
import history  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DB_BUSY_MESSAGE = "다른 백그라운드 작업(스캔/AI/얼굴 분석)이 DB를 사용 중입니다. 잠시 후 다시 시도해 주세요."
FAST_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


class _WriteLockThread(threading.Thread):
    """별도 연결로 BEGIN IMMEDIATE 쓰기 잠금을 잡고 있다가 hold_seconds 뒤 놓습니다.
    hold_seconds=None 이면 release 이벤트를 기다릴 때까지 계속 잡습니다."""

    def __init__(self, db_path, hold_seconds=None):
        super().__init__(daemon=True)
        self.db_path = Path(db_path)
        self.hold_seconds = hold_seconds
        self.ready = threading.Event()
        self.release = threading.Event()
        self.error = None

    def run(self):
        conn = None
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            self.ready.set()
            if self.hold_seconds is not None:
                self.release.wait(self.hold_seconds)
            else:
                self.release.wait(10)
        except Exception as exc:   # noqa: BLE001
            self.error = exc
            self.ready.set()
        finally:
            if conn is not None:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                conn.close()


class DbLockRetryTest(unittest.TestCase):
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
        self._orig_photos_db = photos._db
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self._n = 0

    def _fresh_db(self):
        """테스트용 짧은 busy_timeout 연결 — 실제 잠금 중 재시도(백오프)를 빠르게 확인합니다."""
        conn = sqlite3.connect(str(self.db_path), timeout=0.1)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 100")
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, missing=1):
        self._n += 1
        sha = hashlib.sha256(f"db-lock-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at) "
                "VALUES (?, 1, ?, ?, ?, '2026-12-19T10:00:00')",
                (pid, f"2026/12/IMG_{self._n}.JPG", f"IMG_{self._n}.JPG", missing)).lastrowid
            conn.commit()
            return {"id": pid, "sha256": sha, "file_id": fid}
        finally:
            conn.close()

    def scalar(self, sql, params=()):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    def start_lock(self, hold_seconds=None):
        thread = _WriteLockThread(self.db_path, hold_seconds=hold_seconds)
        thread.start()
        self.assertTrue(thread.ready.wait(3), "잠금 스레드 준비 실패")
        self.assertIsNone(thread.error, thread.error)
        return thread

    # ---- 0. 설정값·연결 PRAGMA ----

    def test_retry_delays_and_batch_size_constants(self):
        self.assertEqual(pix.DB_BUSY_TIMEOUT_MS, 60000)
        self.assertGreaterEqual(pix.DB_CONNECT_TIMEOUT, 60.0)
        self.assertGreaterEqual(pix.DB_WRITE_BUSY_TIMEOUT_MS, 120000)
        # 긴 락을 버틸 수 있게 기존 5회(0.2~3초)보다 재시도 횟수·총 대기 창이 늘어났습니다
        self.assertEqual(pix.DB_LOCK_RETRY_DELAYS[:5], (0.2, 0.5, 1.0, 2.0, 3.0))
        self.assertGreater(len(pix.DB_LOCK_RETRY_DELAYS), 5)
        self.assertGreaterEqual(sum(pix.DB_LOCK_RETRY_DELAYS), 60.0)
        self.assertGreaterEqual(pix.DB_PURGE_BATCH_SIZE, 100)
        self.assertLessEqual(pix.DB_PURGE_BATCH_SIZE, 200)

    def test_with_db_retry_accepts_injected_sleep_and_delays(self):
        slept = []
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        conn = sqlite3.connect(str(self.db_path))
        try:
            res = pix.with_db_retry(conn, flaky, delays=(5, 9, 1), sleep_fn=slept.append)
        finally:
            conn.close()
        self.assertEqual(res, "ok")
        self.assertEqual(slept, [5, 9])

    def test_all_photo_db_connections_apply_busy_timeout_and_wal(self):
        def assert_tuned(conn, label, *, ro=False):
            try:
                self.assertGreaterEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 60000, label)
                if not ro:
                    self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1, label)
            finally:
                conn.close()

        assert_tuned(pix.connect(self.db_path), "photo_index.connect")
        # WAL 은 파일 DB 의 공용 설정
        c = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        finally:
            c.close()

        with mock.patch.object(photos.pix, "load_config", return_value={"db_path": self.db_path, "media": []}):
            conn, _ = self._orig_photos_db()
        assert_tuned(conn, "photos._db")

        with mock.patch.object(phone_upload.pix, "load_config", return_value={"db_path": self.db_path, "media": []}):
            assert_tuned(phone_upload._db(), "phone_upload._db")

        assert_tuned(gemini_usage._connect(self.db_path), "gemini_usage._connect")

    def test_tool_scripts_use_shared_connect_with_pragmas(self):
        for name in ("photo_ai.py", "photo_faces.py", "photo_stt.py", "photo_rename_dates.py",
                     "photo_dedupe.py", "photo_share.py"):
            src = (TOOLS_DIR / name).read_text(encoding="utf-8")
            self.assertIn("pix.connect(", src, f"{name} 이 공용 pix.connect 를 쓰지 않습니다")
        photos_src = (WEB_DASHBOARD_DIR / "photos.py").read_text(encoding="utf-8")
        history_src = (WEB_DASHBOARD_DIR / "history.py").read_text(encoding="utf-8")
        self.assertIn("with_db_retry", photos_src)
        self.assertIn("with_db_retry", history_src)
        self.assertIn("BEGIN IMMEDIATE", (TOOLS_DIR / "photo_index.py").read_text(encoding="utf-8"))

    # ---- 1. 실제 잠금 중 재시도로 성공 ----

    def test_purge_missing_photo_files_retries_while_locked_then_succeeds(self):
        photo = self.add_photo(missing=1)
        thread = self.start_lock(hold_seconds=0.35)
        conn, _ = self._fresh_db()
        try:
            with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
                res = pix.purge_missing_photo_files(conn)
            self.assertFalse(conn.in_transaction)
        finally:
            conn.close()
            thread.release.set()
            thread.join(3)
        self.assertEqual(res["deleted_files"], 1)
        self.assertEqual(res["deleted_photos"], 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (photo["id"],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (photo["file_id"],)), 0)

    def test_api_missing_purge_retries_while_locked_then_succeeds(self):
        photo = self.add_photo(missing=1)
        self.make_admin(True)
        thread = self.start_lock(hold_seconds=0.35)
        with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
            resp = self.call("post", "/api/photos/missing/purge", json={})
        thread.release.set()
        thread.join(3)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (photo["id"],)), 0)

    def test_api_absent_purge_retries_while_locked_then_succeeds(self):
        photo = self.add_photo(missing=0)   # 디스크에 파일 없음 → absent purge 대상
        self.make_admin(True)
        thread = self.start_lock(hold_seconds=0.35)
        with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
            resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [photo["file_id"]]})
        thread.release.set()
        thread.join(3)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (photo["id"],)), 0)

    def test_history_save_retries_while_locked_then_succeeds(self):
        self.make_admin(True)
        seeded = self.call("get", "/api/history")
        self.assertEqual(seeded.status_code, 200)
        person_id = seeded.get_json()["people"][0]["id"]
        title = "락 재시도 시점"
        thread = self.start_lock(hold_seconds=0.35)
        with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
            resp = self.call("post", "/api/history/events",
                             json={"date": "2026-12-20", "title": title, "note": "잠금 중 저장", "people": [person_id]})
        thread.release.set()
        thread.join(3)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["id"])
        self.assertIn(title, [e["title"] for e in data["events"]])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM history_events WHERE title = ?", (title,)), 1)

    # ---- 2. 계속 잠긴 경우 JSON 503 db_busy ----

    def test_api_purge_endpoints_return_json_503_db_busy_when_lock_persists(self):
        photo = self.add_photo(missing=1)
        absent = self.add_photo(missing=0)
        self.make_admin(True)
        thread = self.start_lock(hold_seconds=None)
        try:
            with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
                for path, body in (("/api/photos/missing/purge", {"file_ids": [photo["file_id"]]}),
                                   ("/api/photos/absent/purge", {"file_ids": [absent["file_id"]]})):
                    with self.subTest(path=path):
                        resp = self.call("post", path, json=body)
                        self.assertEqual(resp.status_code, 503, resp.get_data(as_text=True)[:300])
                        self.assertTrue(resp.is_json, resp.content_type)
                        data = resp.get_json()
                        self.assertEqual(data["code"], "db_busy")
                        self.assertEqual(data["error"], DB_BUSY_MESSAGE)
        finally:
            thread.release.set()
            thread.join(3)
        # 잠금이 풀린 뒤에도 정리하지 않았습니다
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 2)

    def test_history_save_returns_json_503_db_busy_when_lock_persists(self):
        self.make_admin(True)
        seeded = self.call("get", "/api/history")
        person_id = seeded.get_json()["people"][0]["id"]
        thread = self.start_lock(hold_seconds=None)
        try:
            with mock.patch.object(pix, "DB_LOCK_RETRY_DELAYS", FAST_DELAYS):
                resp = self.call("post", "/api/history/events",
                                 json={"date": "2026-12-20", "title": "잠김", "note": "", "people": [person_id]})
            self.assertEqual(resp.status_code, 503, resp.get_data(as_text=True)[:300])
            self.assertTrue(resp.is_json, resp.content_type)
            data = resp.get_json()
            self.assertEqual(data["code"], "db_busy")
            self.assertEqual(data["error"], DB_BUSY_MESSAGE)
        finally:
            thread.release.set()
            thread.join(3)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM history_events WHERE title = '잠김'"), 0)

    # ---- 3. 배치 커밋으로 트랜잭션을 짧게 유지 ----

    def test_purge_missing_photo_files_commits_in_small_batches(self):
        photos_rows = [self.add_photo(missing=1) for _ in range(7)]
        conn, _ = self._fresh_db()
        commits = []
        conn.set_trace_callback(lambda sql: commits.append(sql) if sql.strip().upper().startswith("COMMIT") else None)
        try:
            res = pix.purge_missing_photo_files(conn, batch_size=3)
            self.assertFalse(conn.in_transaction)
        finally:
            conn.set_trace_callback(None)
            conn.close()
        self.assertEqual(res["deleted_files"], 7)
        self.assertEqual(res["deleted_photos"], 7)
        # 7건을 3건씩 → 3개 배치가 각각 커밋 (마지막 커밋 포함 3회 이상)
        self.assertGreaterEqual(len(commits), 3)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 0)
        self.assertTrue(photos_rows)


TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoDbPurgeProgressTemplateTest(unittest.TestCase):
    """사진 DB 정리 진행률 바(관리자 블록 안) · 프론트 배치 호출 회귀 테스트."""

    def test_progress_bar_is_admin_only_and_has_required_parts(self):
        for needle in ('id="photoDbProgress"', 'id="photoDbProgressTitle"', 'id="photoDbProgressFill"',
                       'id="photoDbProgressElapsed"', 'id="photoDbProgressText"',
                       'role="status"', 'aria-live="polite"'):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        idx = TEMPLATE.index('id="photoDbProgress"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx, "진행률 바가 관리자 블록 밖에 있습니다")
        self.assertLess(idx, close_if, "진행률 바가 관리자 블록 밖에 있습니다")

    def test_frontend_splits_batches_and_updates_real_progress(self):
        for needle in ("const PHOTO_DB_PURGE_CHUNK = 80;",
                       "function photoDbProgressShow(title)",
                       "function photoDbProgressUpdate(done, total, text)",
                       "function photoDbProgressFinish(text, ok = true)",
                       "async function runPhotoDbPurge(fileIds, endpoint, title, opts = {})",
                       "async function collectPhotoMissingFileIds(total)",
                       "DB 잠금 대기 중…", "초 경과", "정리 중: ", "error.partial",
                       "남은 ${remaining.toLocaleString()}건", "photoDbProgressHideSoon();"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # /api/photos/missing/purge 는 file_ids 를 배치로 나눠 순차 호출합니다
        self.assertIn("fetch('/api/photos/missing/purge'", TEMPLATE)
        self.assertIn("ids.slice(i, i + PHOTO_DB_PURGE_CHUNK)", TEMPLATE)
        self.assertIn("runPhotoDbPurge(ids, '/api/photos/missing/purge'", TEMPLATE)
        self.assertIn("runPhotoDbPurge(fids, '/api/photos/absent/purge'", TEMPLATE)
        self.assertIn("useAdminSend: true", TEMPLATE)

    def test_purge_failure_shows_remaining_count(self):
        self.assertIn("정리 중단 · ", TEMPLATE)
        self.assertIn("완료, 남은 " + "${partial.remaining.toLocaleString()}건", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
