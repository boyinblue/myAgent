#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""관리자 5분 무활동 타임아웃 · 민감 사진 회전 버그 · 민감→숨김 일회성 전환 제거 회귀 테스트

- 관리자 변경 API(회전·투표·좋아요·메모·촬영일·AI 분석)는 관리자이면 민감 사진도
  show_sensitive=1 없이 다룹니다 (회전 not found 버그 수정). 비관리자는 그대로 403.
  보기(상세·이미지)는 예전처럼 관리자도 show_sensitive=1 이 있어야 열립니다.
- 관리자 세션은 ADMIN_TIMEOUT_SECONDS(기본 5분) 무활동이면 풀립니다.
  · 활동 중이면 유지되고 마지막 활동 시각이 갱신됩니다.
  · 5분이 지나면 관리자 권한이 풀리고(role=admin 세션은 통째로 비움) 403 admin_required.
  · /api/admin/status · /api/health 같은 저절로 되풀이되는 폴링은 시간을 늘리지 않습니다.
  · 관리자 로그인은 admin_last_active 를 기록합니다.
- 일회성 '민감 사진 전부 숨김으로 전환' 기능은 없어졌습니다:
  · POST /api/photos/sensitive-to-hidden 없음 (404/405), photo_ai.convert_sensitive_to_hidden·CLI 없음,
    dashboard.html 의 #photoSensitiveToHiddenBtn·applySensitiveToHidden() 없음.
  · 이미 남아 있는 photo_auto_log 기록(sensitive_to_hidden)을 읽을 수 있게 AUTO_LOG_LABELS 와
    자동 처리 히스토리 필터·배지는 그대로 둡니다.
- dashboard.html: 👍 → 👎 → 🔒 → 🙈 순서, 관리자만 🙈/🔒, 회전 시 show_sensitive=1.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class _PhotoDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, taken_at="2026-12-18T09:00:00", *, sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"admin-timeout-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def make_admin(self, on=True, *, last_active=None, full_session=False):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                if full_session:
                    sess["authenticated"] = True
                    sess["username"] = "boss"
                    sess["role"] = "admin"
                    sess["auth_source"] = "db"
                if last_active is not None:
                    sess["admin_last_active"] = last_active
            else:
                for key in ("admin_authenticated", "admin_last_active"):
                    sess.pop(key, None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def flags(self, sha):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            return (int(row["sensitive"] or 0), int(row["hidden"] or 0)) if row else (0, 0)
        finally:
            conn.close()

    def rotation(self, sha):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT rotation FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def auto_log(self, action):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM photo_auto_log WHERE action = ? ORDER BY id", (action,)).fetchall()
        finally:
            conn.close()


class SensitiveRotateBugTest(_PhotoDbCase):
    """민감 사진 회전 not found 버그 — 관리자는 show_sensitive=1 없이도 변경 API 가 됩니다."""

    def test_admin_rotates_sensitive_photo_without_show_sensitive(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["rotation"], 90)
        self.assertEqual(self.rotation(p["sha256"]), 90)
        # 한 번 더 돌리면 180
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.get_json()["rotation"], 180)

    def test_admin_other_single_photo_mutations_work_on_sensitive_photo(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/vote", json={"vote": 1})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["liked"])
        resp = self.call("post", f"/api/photos/{p['id']}/like", json={"liked": True})
        self.assertEqual(resp.status_code, 200)
        resp = self.call("put", f"/api/photos/{p['id']}/notes",
                         json={"note": "민감 사진 메모", "tags": ["가족"], "links": []})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["note"], "민감 사진 메모")
        resp = self.call("post", f"/api/photos/{p['id']}/taken-at", json={"taken_at": "2026-12-18 10:30"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["taken_at"], "2026-12-18T10:30:00")
        # AI 분석: 권한은 통과하고 원본 매체가 연결돼 있지 않아 409 (not found 404 아님)
        resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "local"})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:200])
        # 제미나이는 민감 사진을 외부로 보내지 않음 (권한 통과 뒤 403)
        resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "gemini"})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("제미나이", resp.get_json()["error"])

    def test_viewing_sensitive_photo_still_needs_show_sensitive_for_admin(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(True)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}?show_sensitive=1").status_code, 200)

    def test_non_admin_is_blocked_from_rotating_sensitive_photo(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(False)
        self.assertEqual(self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90}).status_code, 403)
        # role=user 에 admin_authenticated 가 붙어도 관리자가 아닙니다
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = True
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

    def test_admin_bulk_vote_on_sensitive_photo_works_without_show_sensitive(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(True)
        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [p["id"]], "vote": -1})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["photos"], 1)


class AdminTimeoutTest(_PhotoDbCase):
    """관리자 5분 무활동 타임아웃."""

    def test_default_timeout_constant_is_five_minutes(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_TIMEOUT_MINUTES": ""}, clear=False):
            self.assertEqual(dashboard_app._admin_timeout_seconds_from_env(), 300)
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_TIMEOUT_MINUTES": "10"}):
            self.assertEqual(dashboard_app._admin_timeout_seconds_from_env(), 600)
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_TIMEOUT_MINUTES": "abc"}):
            self.assertEqual(dashboard_app._admin_timeout_seconds_from_env(), 300)

    def test_active_admin_within_timeout_stays_admin_and_refreshes_timer(self):
        p = self.add_photo()
        old = time.time() - 200
        self.make_admin(True, last_active=old, full_session=True)
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.get("admin_authenticated"))
            self.assertGreater(float(sess.get("admin_last_active")), old + 100)

    def test_idle_admin_over_timeout_loses_session_and_gets_login_required(self):
        p = self.add_photo()
        self.make_admin(True, last_active=time.time() - (dashboard_app.ADMIN_TIMEOUT_SECONDS + 5), full_session=True)
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        # role=admin 세션은 통째로 비워지므로 로그인 관문이 막습니다 (화면은 로그인 창으로 돌아감)
        self.assertEqual(resp.status_code, 401)
        data = resp.get_json() or {}
        self.assertEqual(data.get("code"), "login_required")
        self.assertEqual(self.rotation(p["sha256"]), 0)   # 아무것도 바뀌지 않음
        with self.client.session_transaction() as sess:
            self.assertNotIn("admin_authenticated", sess)
            self.assertNotIn("admin_last_active", sess)
            self.assertNotIn("authenticated", sess)      # role=admin 세션은 통째로 비워 다시 로그인
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.call("get", "/api/auth/me")
        self.assertFalse(resp.get_json()["authenticated"])

    def test_passive_status_polling_does_not_extend_timeout(self):
        old = time.time() - dashboard_app.ADMIN_TIMEOUT_SECONDS + 40
        self.make_admin(True, last_active=old, full_session=True)
        resp = self.call("get", "/api/admin/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["authenticated"])
        self.assertGreater(data["admin_seconds_left"], 0)
        self.assertLessEqual(data["admin_seconds_left"], int(dashboard_app.ADMIN_TIMEOUT_SECONDS))
        self.assertEqual(int(data["admin_timeout_seconds"]), int(dashboard_app.ADMIN_TIMEOUT_SECONDS))
        with self.client.session_transaction() as sess:
            self.assertEqual(float(sess["admin_last_active"]), old)   # 폴링은 시간을 늘리지 않음

        # 5분이 지난 뒤의 상태 확인은 세션을 풀고, 로그인 관문이 로그인 필요(401)를 알립니다
        self.make_admin(True, last_active=time.time() - (dashboard_app.ADMIN_TIMEOUT_SECONDS + 1), full_session=True)
        resp = self.call("get", "/api/admin/status")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["code"], "login_required")
        with self.client.session_transaction() as sess:
            self.assertNotIn("admin_authenticated", sess)

    def test_passive_health_polling_does_not_extend_timeout(self):
        old = time.time() - 120
        self.make_admin(True, last_active=old, full_session=True)
        fake = {"services": [], "checked_at": "2026-12-19T23:00:00", "git": {}, "git_head": {}}
        dashboard_app._health_cache["data"] = fake
        dashboard_app._health_cache["at"] = time.time()
        self.addCleanup(lambda: dashboard_app._health_cache.update({"data": None, "at": 0.0}))
        resp = self.call("get", "/api/health")
        self.assertEqual(resp.status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertEqual(float(sess["admin_last_active"]), old)

    def test_office_polling_path_is_passive(self):
        self.assertIn("/api/office", dashboard_app.ADMIN_TIMEOUT_PASSIVE_PATHS)
        self.assertIn("/api/admin/status", dashboard_app.ADMIN_TIMEOUT_PASSIVE_PATHS)
        self.assertIn("/api/health", dashboard_app.ADMIN_TIMEOUT_PASSIVE_PATHS)

    def test_admin_login_sets_admin_last_active(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "DASHBOARD_ADMIN_PASSWORD": "secret-pw"}):
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
            # 로그인한 사용자(tester)와 다른 관리자 계정이므로 아이디를 함께 보냅니다
            resp = self.call("post", "/api/admin/login", json={"username": "admin", "password": "secret-pw"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.get("admin_authenticated"))
            self.assertIsInstance(sess.get("admin_last_active"), float)
            self.assertLessEqual(time.time() - float(sess["admin_last_active"]), 5)

    def test_custom_timeout_constant_is_respected(self):
        p = self.add_photo()
        self.make_admin(True, last_active=time.time() - 61, full_session=True)
        with mock.patch.object(dashboard_app, "ADMIN_TIMEOUT_SECONDS", 60):
            resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 401)   # 만료된 role=admin 세션은 통째로 비워짐
        self.assertEqual(resp.get_json().get("code"), "login_required")
        self.assertEqual(self.rotation(p["sha256"]), 0)

    def test_admin_logout_clears_last_active(self):
        self.make_admin(True, last_active=time.time(), full_session=True)
        resp = self.call("post", "/api/admin/logout")
        self.assertEqual(resp.status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertNotIn("admin_authenticated", sess)
            self.assertNotIn("admin_last_active", sess)


class SensitiveToHiddenRemovedTest(_PhotoDbCase):
    """일회성 '민감 사진 전부 숨김으로 전환' 기능은 없어졌습니다 — 다시 생기지 않게 막는 회귀 테스트."""

    def test_api_endpoint_is_gone(self):
        self.add_photo(sensitive=True)
        self.make_admin(True)
        for method in ("post", "get", "put", "delete"):
            with self.subTest(method=method):
                resp = self.call(method, "/api/photos/sensitive-to-hidden", json={})
                self.assertIn(resp.status_code, (404, 405))
                self.assertNotEqual(resp.status_code, 200)

    def test_photo_ai_helper_and_cli_are_gone(self):
        self.assertFalse(hasattr(photo_ai, "convert_sensitive_to_hidden"))
        self.assertFalse(hasattr(photo_ai, "cmd_sensitive_to_hidden"))
        self.assertFalse(hasattr(photo_ai, "SENSITIVE_TO_HIDDEN_ACTION"))
        source = Path(photo_ai.__file__).read_text(encoding="utf-8")
        self.assertNotIn("sensitive-to-hidden", source)
        self.assertNotIn("convert_sensitive_to_hidden", source)

    def test_historical_auto_log_label_stays_readable(self):
        # 이미 남아 있는 예전 기록(photo_auto_log.action = 'sensitive_to_hidden')을 읽을 수 있게 라벨·필터·배지는 남깁니다
        self.assertIn("sensitive_to_hidden", photos.AUTO_LOG_LABELS)
        self.assertIn("숨김", photos.AUTO_LOG_LABELS["sensitive_to_hidden"])
        self.assertIn('id="photoAutoLogAction"', TEMPLATE)
        self.assertIn('<option value="sensitive_to_hidden">', TEMPLATE)
        self.assertIn("sensitive_to_hidden: { label:", TEMPLATE)

    def test_template_has_no_conversion_button_or_function(self):
        self.assertNotIn('id="photoSensitiveToHiddenBtn"', TEMPLATE)
        self.assertNotIn("applySensitiveToHidden", TEMPLATE)
        self.assertNotIn("🙈 민감 사진 전부 숨김으로 전환", TEMPLATE)
        self.assertNotIn("/api/photos/sensitive-to-hidden", TEMPLATE)
        self.assertIn("photoSensitiveReviewBox", TEMPLATE)


class DashboardTemplateOrderTest(unittest.TestCase):
    """dashboard.html: 👍 → 👎 → 🔒 → 🙈 순서 · 관리자 전용 · 회전 show_sensitive."""

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_thumbnail_icon_order_like_dislike_sensitive_hidden(self):
        body = self._fn("photoCell")
        pos = [body.find(k) for k in ("photo-like-btn", "photo-dislike-btn", "photo-sensitive-btn", "photo-hidden-btn")]
        self.assertTrue(all(i >= 0 for i in pos), pos)
        self.assertEqual(pos, sorted(pos), "썸네일 아이콘 순서가 👍 → 👎 → 🔒 → 🙈 가 아닙니다")
        # 버튼 글자 순서도 👍 → 👎, 🔒 → 🙈
        vote = body[body.find("const voteBtns"):body.find("const adminPhotoBtns")]
        self.assertLess(vote.find("👍"), vote.find("👎"))
        admin = body[body.find("const adminPhotoBtns"):body.find("return `")]
        self.assertLess(admin.find("🔒"), admin.find("🙈"))
        self.assertIn("toggleHidden(${item.id})", admin)
        self.assertIn("toggleSensitive(${item.id})", admin)

    def test_hidden_and_sensitive_thumb_buttons_are_admin_only(self):
        body = self._fn("photoCell")
        admin = body[body.find("const adminPhotoBtns"):body.find("return `")]
        self.assertIn("photoState.admin", admin)
        # 비관리자에게는 두 버튼 모두 붙지 않습니다 (삼항 연산자의 빈 문자열 가지)
        self.assertRegex(admin, r"\n\s*:\s*'';")
        # 숨김 버튼은 2차 비밀번호(unlockSensitive) 없이 toggleHidden → /api/photos/hidden
        hidden_fn = self._fn("toggleHidden")
        self.assertNotIn("unlockSensitive", hidden_fn)
        self.assertIn("/api/photos/hidden", hidden_fn)

    def test_viewer_icon_order_like_dislike_sensitive_hidden(self):
        body = self._fn("openPhotoViewer")
        # 화면에 그려지는 순서: 👍 → 👎 → ${adminVoteBtns}(🔒 → 🙈) → 나머지 버튼
        actions = body[body.find("const actions"):body.find("photoState.liked =")]
        self.assertLess(actions.find("id=\"photoViewerLike\""), actions.find("id=\"photoViewerDislike\""))
        self.assertLess(actions.find("id=\"photoViewerDislike\""), actions.find("${adminVoteBtns}"))
        self.assertLess(actions.find("${adminVoteBtns}"), actions.find("${copyBtn}"))
        admin_vote = body[body.find("const adminVoteBtns"):body.find("const adminBtns")]
        self.assertTrue(all(k in admin_vote for k in ("photo-sensitive-toggle", "photo-hidden-toggle")))
        self.assertLess(admin_vote.find("photo-sensitive-toggle"), admin_vote.find("photo-hidden-toggle"))
        self.assertLess(admin_vote.find("🔒"), admin_vote.find("🙈"))
        self.assertIn("photoState.admin", admin_vote)
        self.assertIn("toggleHidden(${d.id})", admin_vote)
        # 🔒·🙈 버튼은 회전·이름 변경 버튼(adminBtns)에서 빠졌습니다
        admin_btns = body[body.find("const adminBtns"):body.find("const actions")]
        self.assertNotIn("photo-sensitive-toggle", admin_btns)
        self.assertNotIn("photo-hidden-toggle", admin_btns)

    def test_rotate_photo_passes_show_sensitive_when_sensitive_mode_on(self):
        body = self._fn("rotatePhoto")
        self.assertIn("photoSensitiveOn()", body)
        self.assertIn("show_sensitive=1", body)
        self.assertIn("/rotate${sens}", body)

    def test_one_time_conversion_ui_is_removed_but_history_filter_remains(self):
        # 버튼·함수는 없어졌고, 예전 기록을 읽는 자동 처리 히스토리 필터·배지만 남습니다
        self.assertNotIn('id="photoSensitiveToHiddenBtn"', TEMPLATE)
        self.assertNotIn("applySensitiveToHidden", TEMPLATE)
        self.assertIn("sensitive_to_hidden", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
