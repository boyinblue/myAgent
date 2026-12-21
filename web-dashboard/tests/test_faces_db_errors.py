#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""인물 라벨링 쓰기(assign·unassign·move·ignore 등) DB 잠김 대응 · /api/ 500 JSON 오류 회귀 테스트

- 얼굴 쓰기 엔드포인트는 PRAGMA busy_timeout >= 60000 을 건고,
  sqlite3.OperationalError(database is locked 등)가 나면 잠깐 쉬었다 다시 시도합니다.
- 잠김이 계속되면 HTML 500 이 아니라 JSON 503 {"error": "DB가 사용 중입니다...", "code": "db_busy"} 를 돌려줍니다.
- app.py 의 500 에러 핸들러는 /api/ 요청에 JSON {"error": ..., "code": "internal_error"} 을 돌려줍니다
  (관리자에게는 디버깅용 detail 포함, 비관리자에게는 숨김). /api/ 가 아닌 경로는 기존 HTML 500 그대로.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from werkzeug.exceptions import InternalServerError

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

FACES_SOURCE = (WEB_DASHBOARD_DIR / "faces.py").read_text(encoding="utf-8")


class FacesDbErrorApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self.person_id = None
        self.face_id = None
        self._make_data()
        self.make_admin(True)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def _make_data(self):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            self.person_id = conn.execute(
                "INSERT INTO people (name, note, created_at, updated_at) VALUES ('홍길동', '', ?, ?)",
                (now, now)).lastrowid
            sha = hashlib.sha256(b"faces-db-error").hexdigest()
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, now)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                "VALUES (?, 1, '2026/12/IMG_1.JPG', 'IMG_1.JPG', 0)", (pid,))
            self.face_id = conn.execute(
                "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, person_id, cluster_id, "
                "source, ignored, created_at, updated_at) VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.9, ?, NULL, 'manual', 0, ?, ?)",
                (sha, self.person_id, now, now)).lastrowid
            conn.commit()
        finally:
            conn.close()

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

    def test_busy_timeout_is_applied_on_face_write_connection(self):
        conn, _ = faces_api._db_busy()
        try:
            self.assertGreaterEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 60000)
        finally:
            conn.close()
        # 쓰기 엔드포인트들이 모두 _db_busy() 를 씁니다
        self.assertGreaterEqual(FACES_SOURCE.count("conn, _ = _db_busy()"), 6)

    def test_unassign_locked_retries_then_succeeds(self):
        calls = {"n": 0}
        orig = pf.unassign_face

        def flaky(conn, fid):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig(conn, fid)

        with mock.patch.object(faces_api.pf, "unassign_face", side_effect=flaky), \
                mock.patch.object(faces_api, "DB_LOCK_RETRY_DELAY", 0):
            resp = self.call("post", f"/api/faces/{self.face_id}/unassign", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertTrue(resp.is_json)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(resp.get_json()["person_id"], None)

    def test_unassign_locked_always_returns_json_503(self):
        calls = {"n": 0}

        def always_locked(conn, fid):
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(faces_api.pf, "unassign_face", side_effect=always_locked), \
                mock.patch.object(faces_api, "DB_LOCK_RETRY_DELAY", 0):
            resp = self.call("post", f"/api/faces/{self.face_id}/unassign", json={})
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(resp.is_json, resp.content_type)
        data = resp.get_json()
        self.assertEqual(data["code"], "db_busy")
        self.assertIn("DB가 사용 중입니다", data["error"])
        self.assertEqual(calls["n"], faces_api.DB_LOCK_RETRIES)

    def test_move_ignore_assign_locked_return_json_503(self):
        locked = sqlite3.OperationalError("database is locked")
        cases = [
            ("post", f"/api/faces/{self.face_id}/move", {"json": {"person_id": self.person_id}},
             "move_face_to_person", "pf"),
            ("post", f"/api/faces/{self.face_id}/ignore", {"json": {}}, "ignore_face", "pf"),
            ("post", "/api/faces/assign", {"json": {"face_ids": [self.face_id], "name": "홍길동"}},
             "assign_faces_to_person", "pf"),
            ("post", "/api/faces/assign", {"json": {"cluster_id": 1, "name": "홍길동"}},
             "assign_cluster_to_person", "pf"),
            ("post", "/api/faces/cluster", {"json": {}}, "cluster_unassigned_faces", "pf"),
            ("patch", f"/api/faces/people/{self.person_id}", {"json": {"name": "박길동"}}, "rename_person", "pf"),
            ("delete", f"/api/faces/people/{self.person_id}", {}, "delete_person", "pf"),
        ]
        for method, path, kw, fn_name, _ in cases:
            with self.subTest(path=path, fn=fn_name):
                with mock.patch.object(faces_api.pf, fn_name, side_effect=locked), \
                        mock.patch.object(faces_api, "DB_LOCK_RETRY_DELAY", 0):
                    resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 503, resp.get_data(as_text=True)[:200])
                self.assertTrue(resp.is_json, resp.content_type)
                data = resp.get_json()
                self.assertEqual(data["code"], "db_busy")
                self.assertIn("DB가 사용 중입니다", data["error"])

    def test_non_locked_operational_error_still_returns_json_503_without_retry(self):
        calls = {"n": 0}

        def broken(conn, fid):
            calls["n"] += 1
            raise sqlite3.OperationalError("no such column: updated_at")

        with mock.patch.object(faces_api.pf, "unassign_face", side_effect=broken), \
                mock.patch.object(faces_api, "DB_LOCK_RETRY_DELAY", 0):
            resp = self.call("post", f"/api/faces/{self.face_id}/unassign", json={})
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(resp.is_json)
        self.assertIn("no such column", resp.get_json()["error"])
        self.assertEqual(calls["n"], 1)

    def test_unhandled_api_exception_returns_json_500_end_to_end(self):
        old = dashboard_app.app.config.get("PROPAGATE_EXCEPTIONS")
        dashboard_app.app.config["PROPAGATE_EXCEPTIONS"] = False
        self.addCleanup(dashboard_app.app.config.__setitem__, "PROPAGATE_EXCEPTIONS", old)
        with mock.patch.object(faces_api.pf, "unassign_face", side_effect=RuntimeError("boom")), \
                mock.patch.object(faces_api, "DB_LOCK_RETRY_DELAY", 0):
            resp = self.call("post", f"/api/faces/{self.face_id}/unassign", json={})
        self.assertEqual(resp.status_code, 500)
        self.assertTrue(resp.is_json, resp.content_type)
        data = resp.get_json()
        self.assertEqual(data["code"], "internal_error")
        self.assertIn("서버 내부 오류", data["error"])
        self.assertIn("RuntimeError: boom", data.get("detail", ""))   # 관리자에게는 원인 detail


class Api500HandlerTest(unittest.TestCase):
    def _error(self):
        err = InternalServerError(description="boom")
        err.original_exception = RuntimeError("boom")
        return err

    def test_500_handler_registered(self):
        self.assertIn(500, dashboard_app.app.error_handler_spec[None])

    def test_api_500_returns_json_and_hides_detail_for_non_admin(self):
        with dashboard_app.app.test_request_context("/api/photos/1", method="GET"):
            with mock.patch.object(dashboard_app, "is_admin", return_value=True):
                resp, status = dashboard_app.handle_internal_server_error(self._error())
                data = resp.get_json()
                self.assertEqual(status, 500)
                self.assertEqual(data["code"], "internal_error")
                self.assertIn("RuntimeError: boom", data["detail"])
            with mock.patch.object(dashboard_app, "is_admin", return_value=False):
                resp, status = dashboard_app.handle_internal_server_error(self._error())
                data = resp.get_json()
                self.assertEqual(status, 500)
                self.assertEqual(data["code"], "internal_error")
                self.assertNotIn("detail", data)
                self.assertIn("서버 내부 오류", data["error"])

    def test_non_api_500_keeps_html_response(self):
        with dashboard_app.app.test_request_context("/dashboard", method="GET"):
            resp = dashboard_app.handle_internal_server_error(self._error())
            self.assertNotEqual(getattr(resp, "mimetype", ""), "application/json")
            # error.get_response() 를 그대로 돌려줍니다 (HTML 500)
            self.assertEqual(resp.status_code, 500)


if __name__ == "__main__":
    unittest.main()
