#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""아이디·비밀번호 로그인 · 첫 페이지 로그인 창 · 관리자 계정 관리 · 사진 관리 메뉴 제한 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import block_real_telegram  # noqa: E402
import users  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
INVALID_MESSAGE = "아이디 또는 비밀번호가 올바르지 않습니다."


class UsersAuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "users.db"
        self.env = {
            "DASHBOARD_LOCAL_MODE": "0",
            "USERS_DB_PATH": str(self.db_path),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.reset_auth_login_rate_limit()
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        self.client = dashboard_app.app.test_client()
        # 로그인 실패 5회째 잠금 알림이 실제 텔레그램(api.telegram.org)으로 나가지 않게 가로챕니다
        self.telegram = block_real_telegram(self)

    # ---- 도우미 ----

    def request(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password):
        return self.request("post", "/api/auth/login", json={"username": username, "password": password})

    def make_db_user(self, username, password, role="user", display_name="", active=True):
        user = users.create_user(username, password, display_name=display_name, role=role, db_path=self.db_path)
        if not active:
            users.update_user(user["id"], is_active=False, db_path=self.db_path)
        return user

    def make_admin_session(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "admin-tester"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True

    def make_user_session(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = False

    def header_user_badge(self, html):
        """헤더 오른쪽 로그인 사용자 표시(#userBadge) 블록만 잘라냅니다."""
        start = html.index('id="userBadge"')
        start = html.rfind("<", 0, start)
        end = html.index("</span>", start) + len("</span>")
        return html[start:end]

    # ---- 1. 첫 페이지 로그인 창 ----

    def test_first_page_is_login_screen_with_username_and_password(self):
        resp = self.request("get", "/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)
        self.assertIn('type="password"', html)
        self.assertIn('autocomplete="username"', html)
        self.assertIn('autocomplete="off"', html)
        self.assertIn("아이디", html)
        self.assertIn("비밀번호", html)
        self.assertIn("로그인", html)
        self.assertIn("비밀번호는 단방향 해시로만 검증되며, 로컬에 저장하지 않습니다.", html)
        self.assertNotIn("localStorage", html)
        self.assertNotIn("sessionStorage", html)
        # 평문 비밀번호는 페이지 어디에도 없어야 합니다
        self.assertNotIn("env-secret-pw", html)

    # ---- 2. 아이디·비밀번호 로그인 ----

    def test_login_with_db_user_role_user(self):
        self.make_db_user("sejin", "user-pw-123", role="user", display_name="세진")
        resp = self.login("sejin", "user-pw-123")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["user"]["username"], "sejin")
        self.assertEqual(data["user"]["role"], "user")
        self.assertFalse(data["user"]["is_admin"])
        self.assertEqual(data["user"]["source"], "db")
        # 응답 어디에도 비밀번호·해시가 없습니다
        self.assertNotIn("user-pw-123", resp.get_data(as_text=True))
        self.assertNotIn("password_hash", resp.get_data(as_text=True))
        # 마지막 로그인 기록 갱신
        got = users.get_user(data["user"]["id"], db_path=self.db_path)
        self.assertIsNotNone(got["last_login_at"])
        self.assertNotIn("password_hash", got)
        # 세션 쿠키에도 비밀번호가 없습니다
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertNotIn("user-pw-123", cookie)
        # 로그인하면 / 는 대시보드로 보냅니다
        after = self.request("get", "/")
        self.assertEqual(after.status_code, 302)
        self.assertIn("/dashboard", after.headers["Location"])

    def test_login_with_db_admin_grants_admin(self):
        self.make_db_user("boss", "boss-pw-123", role="admin", display_name="관리자")
        resp = self.login("boss", "boss-pw-123")
        self.assertEqual(resp.status_code, 200)
        user = resp.get_json()["user"]
        self.assertEqual(user["role"], "admin")
        self.assertTrue(user["is_admin"])
        status = self.request("get", "/api/admin/status")
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.get_json()["authenticated"])
        self.assertEqual(status.get_json()["username"], "boss")
        self.assertEqual(status.get_json()["role"], "admin")
        me = self.request("get", "/api/auth/me").get_json()
        self.assertTrue(me["authenticated"])
        self.assertEqual(me["user"]["username"], "boss")

    def test_login_username_is_normalized(self):
        self.make_db_user("sejin", "user-pw-123")
        resp = self.login("  SEJIN  ", "user-pw-123")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["user"]["username"], "sejin")

    def test_invalid_password_returns_generic_401(self):
        self.make_db_user("sejin", "user-pw-123")
        resp = self.login("sejin", "wrong-pw")
        self.assertEqual(resp.status_code, 401)
        data = resp.get_json()
        self.assertEqual(data["error"], INVALID_MESSAGE)
        self.assertNotIn("user-pw-123", resp.get_data(as_text=True))
        self.assertNotIn("wrong-pw", resp.get_data(as_text=True))

    def test_unknown_user_returns_same_generic_401(self):
        resp = self.login("nobody", "whatever-pw")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["error"], INVALID_MESSAGE)

    def test_inactive_user_cannot_login(self):
        self.make_db_user("sleepy", "sleepy-pw-123", active=False)
        resp = self.login("sleepy", "sleepy-pw-123")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["error"], INVALID_MESSAGE)

    def test_env_admin_logs_in_without_touching_disk(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_USERNAME": "admin",
                                          "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            resp = self.login("admin", "env-secret-pw-9")
        self.assertEqual(resp.status_code, 200)
        user = resp.get_json()["user"]
        self.assertEqual(user["username"], "admin")
        self.assertEqual(user["role"], "admin")
        self.assertEqual(user["source"], "env")
        self.assertIsNone(user["id"])
        self.assertTrue(user["is_admin"])
        self.assertNotIn("env-secret-pw-9", resp.get_data(as_text=True))
        # 환경변수 관리자는 users.db 에 저장되지 않습니다
        self.assertFalse(self.db_path.exists())
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_USERNAME": "admin",
                                          "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            # 목록에는 가상 행으로 나오고 비밀번호 변경·삭제는 막혀 있습니다
            listing = self.request("get", "/api/admin/users")
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn("env-secret-pw-9", listing.get_data(as_text=True))
        rows = listing.get_json()["users"]
        env_rows = [r for r in rows if r.get("source") == "env"]
        self.assertEqual(len(env_rows), 1)
        self.assertIsNone(env_rows[0]["id"])
        self.assertTrue(env_rows[0]["readonly_password"])
        # 환경변수 관리자는 DB 계정으로 저장되지 않습니다
        self.assertEqual(users.list_users(db_path=self.db_path), [])

    def test_env_admin_with_db_present_never_writes_password(self):
        self.make_db_user("sejin", "user-pw-123")
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            resp = self.login("admin", "env-secret-pw-9")
        self.assertEqual(resp.status_code, 200)
        raw = self.db_path.read_bytes()
        self.assertNotIn(b"env-secret-pw-9", raw)
        self.assertNotIn(b"user-pw-123", raw)

    # ---- 3. 평문 비밀번호는 어디에도 남지 않음 ----

    def test_no_plaintext_password_in_db_db_listing_or_logs(self):
        secret = "VerySecret-Pw-9876"
        self.make_db_user("boss", secret, role="admin")
        # DB 파일 바이트에 평문이 없고 해시만 있습니다
        raw = self.db_path.read_bytes()
        self.assertNotIn(secret.encode("utf-8"), raw)
        self.assertTrue(b"scrypt:" in raw or b"pbkdf2:" in raw)
        # DB 파일 권한 0600
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            resp = self.login("boss", secret)
            listing = self.request("get", "/api/admin/users")
            created = self.request("post", "/api/admin/users",
                                   json={"username": "second", "password": "Second-Pw-555", "role": "user"})
            status = self.request("get", "/api/admin/status")
        for r in (resp, listing, created, status):
            body = r.get_data(as_text=True)
            self.assertNotIn(secret, body)
            self.assertNotIn("Second-Pw-555", body)
            self.assertNotIn("password_hash", body)
        self.assertNotIn(secret, out.getvalue() + err.getvalue())
        self.assertNotIn("Second-Pw-555", out.getvalue() + err.getvalue())
        self.assertNotIn(secret.encode(), self.db_path.read_bytes())
        self.assertNotIn(b"Second-Pw-555", self.db_path.read_bytes())

    def test_root_endpoint_never_renders_login_password(self):
        secret = "NeverInHtml-777"
        self.make_db_user("sejin", secret)
        resp = self.login("sejin", secret)
        self.assertEqual(resp.status_code, 200)
        html = self.request("get", "/dashboard").get_data(as_text=True)
        self.assertNotIn(secret, html)

    # ---- 4. 로그아웃 ----

    def test_logout_clears_session_and_shows_login_screen_again(self):
        self.make_db_user("sejin", "user-pw-123")
        self.assertEqual(self.login("sejin", "user-pw-123").status_code, 200)
        resp = self.request("post", "/api/auth/logout")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True})
        with self.client.session_transaction() as sess:
            for key in ("authenticated", "user_id", "username", "display_name", "role", "auth_source", "admin_authenticated"):
                self.assertNotIn(key, sess)
        me = self.request("get", "/api/auth/me").get_json()
        self.assertFalse(me["authenticated"])
        self.assertIsNone(me["user"])
        page = self.request("get", "/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="username"', page.get_data(as_text=True))
        # 로그아웃 후 데이터 API 는 로그인 관문에 막힘 (401 login_required)
        resp = self.request("get", "/api/stats")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["code"], "login_required")

    def test_auth_me_without_login(self):
        resp = self.request("get", "/api/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"authenticated": False, "user": None})

    # ---- 5. 사진 관리 메뉴·화면은 관리자에게만 ----

    def test_non_admin_dashboard_hides_photo_manage_menu_and_panel(self):
        self.make_db_user("viewer", "viewer-pw-123", role="user", display_name="일반 사용자")
        self.assertEqual(self.login("viewer", "viewer-pw-123").status_code, 200)
        resp = self.request("get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn('id="photoManageOpenBtn"', html)
        self.assertNotIn('id="tab-photo-manage"', html)
        self.assertNotIn('id="settingsPhotoManageGroup"', html)
        self.assertNotIn('id="settingsCardPlugins"', html)
        self.assertNotIn('id="userAdminPanel"', html)
        self.assertNotIn('id="userCreateForm"', html)
        self.assertNotIn('id="newUserPassword"', html)
        # 로그인한 사용자 표시와 로그아웃 버튼은 있습니다
        self.assertIn("로그아웃", html)
        self.assertIn("일반 사용자", html)
        # 헤더 사용자 표시에는 일반·관리자 역할 꼬리표가 없습니다
        badge = self.header_user_badge(html)
        self.assertIn("일반 사용자", badge)
        self.assertNotIn("user-role", badge)
        self.assertNotIn(">일반<", badge)
        self.assertNotIn(">관리자<", badge)

    def body_markup(self, html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_non_admin_dashboard_hides_all_admin_buttons_and_admin_heading(self):
        self.make_db_user("viewer", "viewer-pw-123", role="user", display_name="일반 사용자")
        self.assertEqual(self.login("viewer", "viewer-pw-123").status_code, 200)
        html = self.request("get", "/dashboard").get_data(as_text=True)
        body = self.body_markup(html)
        for needle in ('id="photoAdminLoginBtn"', 'id="hiddenPostsToggleBtn"', 'id="hideCandidatesBtn"',
                       'id="hideCandidatesPanel"', '🔐 관리자 전용', 'id="adminLoginModal"'):
            self.assertNotIn(needle, body)
        self.assertNotIn("관리자", body)   # 일반 사용자 HTML 본문에는 관리자 버튼·제목이 하나도 없습니다

    def test_admin_dashboard_keeps_admin_buttons_and_admin_heading(self):
        self.make_db_user("boss", "boss-pw-123", role="admin", display_name="대표 관리자")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)
        html = self.request("get", "/dashboard").get_data(as_text=True)
        body = self.body_markup(html)
        for needle in ('id="photoAdminLoginBtn"', 'id="hiddenPostsToggleBtn"', 'id="hideCandidatesBtn"',
                       'id="hideCandidatesPanel"', '🔐 관리자 전용', 'id="adminLoginModal"'):
            self.assertIn(needle, body)

    def test_env_admin_header_shows_username_admin_without_display_name(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_USERNAME": "admin",
                                          "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            self.assertEqual(self.login("admin", "env-secret-pw-9").status_code, 200)
            resp = self.request("get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        badge = self.header_user_badge(resp.get_data(as_text=True))
        self.assertIn(">admin<", badge)
        self.assertNotIn("환경변수 관리자", badge)
        self.assertNotIn("user-role", badge)
        self.assertNotIn(">일반<", badge)
        self.assertNotIn(">관리자<", badge)

    def test_admin_dashboard_shows_photo_manage_menu_panel_and_user_admin(self):
        self.make_db_user("boss", "boss-pw-123", role="admin", display_name="대표 관리자")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)
        resp = self.request("get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="photoManageOpenBtn"', html)
        self.assertIn('id="settingsPhotoManageGroup"', html)
        self.assertIn('id="settingsCardPlugins"', html)
        self.assertIn('id="userAdminPanel"', html)
        self.assertIn("👥 사용자 계정 관리", html)
        self.assertIn("로그아웃", html)
        self.assertIn("대표 관리자", html)
        self.assertIn("관리자", html)
        self.assertIn('autocomplete="new-password"', html)

    def test_template_guards_photo_manage_with_is_admin_user(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("{% if is_admin_user %}", template)
        self.assertIn("id=\"photoManageOpenBtn\"", template)
        # 메뉴 버튼과 사진 관리 화면이 Jinja 관리자 조건 안에 있습니다
        btn_idx = template.index('id="photoManageOpenBtn"')
        self.assertGreater(template.rfind("{% if is_admin_user %}", 0, btn_idx),
                           template.rfind("{% endif %}", 0, btn_idx))
        panel_idx = template.index('id="settingsPhotoManageGroup"')
        self.assertGreater(template.rfind("{% if is_admin_user %}", 0, panel_idx),
                           template.rfind("{% endif %}", 0, panel_idx))
        self.assertNotIn("localStorage.setItem('password'", template)

    # ---- 6. 관리자 계정 관리 API 권한 ----

    def test_admin_user_apis_require_admin_for_anonymous(self):
        for method, path in (("get", "/api/admin/users"), ("post", "/api/admin/users"),
                             ("patch", "/api/admin/users/1"), ("delete", "/api/admin/users/1")):
            with self.subTest(method=method, path=path):
                # 로그인하지 않았으면 로그인 관문에서 먼저 막힘
                resp = self.request(method, path, json={})
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(resp.get_json()["code"], "login_required")

    def test_admin_user_apis_require_admin_for_logged_in_viewer(self):
        self.make_user_session()
        for method, path in (("get", "/api/admin/users"), ("post", "/api/admin/users"),
                             ("patch", "/api/admin/users/1"), ("delete", "/api/admin/users/1")):
            with self.subTest(method=method, path=path):
                resp = self.request(method, path, json={})
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})

    def test_admin_user_apis_reject_role_user_even_with_admin_authenticated_flag(self):
        # 세션에 admin_authenticated=True 가 있어도 role 이 'user' 면 관리자가 아닙니다
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = True
        for method, path in (("get", "/api/admin/users"), ("post", "/api/admin/users"),
                             ("patch", "/api/admin/users/1"), ("delete", "/api/admin/users/1")):
            with self.subTest(method=method, path=path):
                resp = self.request(method, path, json={})
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json().get("code"), "admin_required")

    def test_logged_in_role_user_gets_403_admin_required(self):
        self.make_db_user("viewer", "viewer-pw-123", role="user")
        self.assertEqual(self.login("viewer", "viewer-pw-123").status_code, 200)
        for method, path in (("get", "/api/admin/users"), ("post", "/api/admin/users"),
                             ("patch", "/api/admin/users/1"), ("delete", "/api/admin/users/1")):
            with self.subTest(method=method, path=path):
                resp = self.request(method, path, json={})
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json().get("code"), "admin_required")

    # ---- 7. 계정 생성·목록·수정·삭제 ----

    def test_admin_can_create_list_update_password_and_delete_user(self):
        self.make_db_user("boss", "boss-pw-123", role="admin")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)

        created = self.request("post", "/api/admin/users", json={
            "username": "New.User", "password": "new-pw-123", "display_name": "새 사용자", "role": "user"})
        self.assertEqual(created.status_code, 201)
        user = created.get_json()["user"]
        self.assertEqual(user["username"], "new.user")
        self.assertEqual(user["display_name"], "새 사용자")
        self.assertNotIn("password_hash", user)
        user_id = user["id"]

        listing = self.request("get", "/api/admin/users")
        self.assertEqual(listing.status_code, 200)
        rows = listing.get_json()["users"]
        self.assertTrue(any(r["username"] == "new.user" for r in rows))
        for row in rows:
            self.assertNotIn("password_hash", row)

        # 비밀번호 변경 → 새 비밀번호로만 로그인됩니다
        upd = self.request("patch", f"/api/admin/users/{user_id}", json={"password": "changed-pw-456"})
        self.assertEqual(upd.status_code, 200)
        self.assertNotIn("changed-pw-456", upd.get_data(as_text=True))
        self.assertEqual(self.login("new.user", "new-pw-123").status_code, 401)
        # 이전 실패가 남아 있지 않도록 limiter 초기화 후 새 비밀번호로 로그인
        dashboard_app.reset_auth_login_rate_limit()
        self.assertEqual(self.login("new.user", "changed-pw-456").status_code, 200)
        # 로그아웃 후 관리자로 다시 로그인
        self.request("post", "/api/auth/logout")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)

        # 역할·활성 변경
        upd = self.request("patch", f"/api/admin/users/{user_id}", json={"role": "admin"})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["user"]["role"], "admin")
        upd = self.request("patch", f"/api/admin/users/{user_id}", json={"is_active": False})
        self.assertEqual(upd.status_code, 200)
        self.assertFalse(upd.get_json()["user"]["is_active"])
        self.assertEqual(self.login("new.user", "changed-pw-456").status_code, 401)

        # 삭제
        deleted = self.request("delete", f"/api/admin/users/{user_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.get_json()["ok"])
        self.assertIsNone(users.get_user(user_id, db_path=self.db_path))
        self.assertEqual(self.request("delete", f"/api/admin/users/{user_id}").status_code, 404)

    def test_create_user_validation(self):
        self.make_db_user("boss", "boss-pw-123", role="admin")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)
        bad_cases = [
            {"username": "x", "password": "good-pw-1"},                 # 아이디 너무 짧음
            {"username": "has space", "password": "good-pw-1"},         # 허용 문자 아님
            {"username": "goodname", "password": "123"},                # 비밀번호 6자 미만
            {"username": "goodname", "password": "good-pw-1", "role": "superuser"},
        ]
        for payload in bad_cases:
            with self.subTest(payload=payload):
                resp = self.request("post", "/api/admin/users", json=payload)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.get_json())
        self.assertEqual(self.request("post", "/api/admin/users",
                                      json={"username": "boss", "password": "another-pw"}).status_code, 400)
        # 잘못된 요청의 비밀번호도 응답에 되돌아오지 않습니다
        resp = self.request("post", "/api/admin/users", json={"username": "goodname", "password": "123"})
        self.assertNotIn("123", (resp.get_json() or {}).get("error", ""))

    def test_admin_cannot_delete_self_or_last_active_admin(self):
        boss = self.make_db_user("boss", "boss-pw-123", role="admin")
        self.assertEqual(self.login("boss", "boss-pw-123").status_code, 200)
        resp = self.request("delete", f"/api/admin/users/{boss['id']}")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("삭제", resp.get_json()["error"])
        self.assertIsNotNone(users.get_user(boss["id"], db_path=self.db_path))
        # 다른 관리자로 가장해도(acting_username) 마지막 활성 관리자는 지울 수 없습니다 (환경변수 관리자 없음)
        with self.assertRaises(ValueError):
            users.delete_user(boss["id"], acting_username="someone-else", db_path=self.db_path)
        self.assertIsNotNone(users.get_user(boss["id"], db_path=self.db_path))
        # 마지막 관리자는 강등·비활성화도 막힙니다
        with self.assertRaises(ValueError):
            users.update_user(boss["id"], role="user", db_path=self.db_path)
        with self.assertRaises(ValueError):
            users.update_user(boss["id"], is_active=False, db_path=self.db_path)

    def test_last_admin_can_be_deleted_when_env_admin_exists(self):
        boss = self.make_db_user("boss", "boss-pw-123", role="admin")
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            self.assertTrue(users.delete_user(boss["id"], acting_username="admin", db_path=self.db_path))
        self.assertIsNone(users.get_user(boss["id"], db_path=self.db_path))

    # ---- 8. /api/admin/login (관리자 재인증 모달) 호환 ----

    def test_admin_login_accepts_username_and_password(self):
        self.make_db_user("boss", "boss-pw-123", role="admin")
        self.make_db_user("viewer", "viewer-pw-123", role="user")
        # 일반 사용자로 로그인한 뒤 관리자 계정으로 재인증
        self.assertEqual(self.login("viewer", "viewer-pw-123").status_code, 200)
        self.assertFalse(self.request("get", "/api/admin/status").get_json()["authenticated"])
        resp = self.request("post", "/api/admin/login", json={"username": "boss", "password": "boss-pw-123"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        self.assertNotIn("boss-pw-123", resp.get_data(as_text=True))
        status = self.request("get", "/api/admin/status").get_json()
        self.assertTrue(status["authenticated"])
        self.assertEqual(status["username"], "boss")
        self.assertEqual(status["role"], "admin")

    def test_admin_login_rejects_non_admin_account_with_generic_error(self):
        self.make_db_user("boss", "boss-pw-123", role="admin")
        self.make_db_user("viewer", "viewer-pw-123", role="user")
        self.assertEqual(self.login("viewer", "viewer-pw-123").status_code, 200)
        resp = self.request("post", "/api/admin/login", json={"username": "viewer", "password": "viewer-pw-123"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["error"], INVALID_MESSAGE)
        self.assertNotIn("viewer-pw-123", resp.get_data(as_text=True))
        self.assertFalse(self.request("get", "/api/admin/status").get_json()["authenticated"])

    def test_admin_login_password_only_still_works_with_env_admin(self):
        # 비밀번호만 보내는 관리자 로그인은 로그인한 사용자명(여기선 환경변수 관리자)으로 확인합니다
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1",
                                          "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            # 로그인 전에는 로컬 모드여도 관리자 로그인 API 가 로그인 관문에 막힘
            blocked = self.request("post", "/api/admin/login", json={"password": "env-secret-pw-9"})
            self.assertEqual(blocked.status_code, 401)
            self.assertEqual(blocked.get_json()["code"], "login_required")
            self.assertEqual(self.login("admin", "env-secret-pw-9").status_code, 200)
            resp = self.request("post", "/api/admin/login", json={"password": "env-secret-pw-9"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        self.assertEqual(resp.get_json()["user"]["username"], "admin")

    # ---- 9. 헬스체크(/api/auth/me) · 관리자 상태(/api/admin/status) ----

    def test_auth_me_health_check_from_localhost_returns_200_json_without_login(self):
        # 배포 워크플로가 로그인 없이 부르는 헬스체크 주소
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.request("get", "/api/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/json")
        self.assertFalse(resp.get_json()["authenticated"])

    def test_admin_status_health_check_from_localhost_returns_200_json(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            self.assertEqual(self.request("get", "/api/admin/status").status_code, 401)   # 로그인 전
            self.make_user_session()
            resp = self.request("get", "/api/admin/status")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/json")
        data = resp.get_json()
        for key in ("authenticated", "configured", "username", "role"):
            self.assertIn(key, data)
        self.assertFalse(data["authenticated"])        # 관리자 인증은 아직 아님
        self.assertNotIn("password", json.dumps(data).lower())

    def test_admin_status_shows_configured_when_env_admin_set(self):
        self.make_user_session()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            resp = self.request("get", "/api/admin/status")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["configured"])
        self.assertNotIn("env-secret-pw-9", resp.get_data(as_text=True))

    # ---- 10. 로그인 시도 제한 (429) ----

    def test_rate_limit_triggers_429_after_repeated_failures(self):
        self.make_db_user("sejin", "user-pw-123")
        statuses = []
        for i in range(5):
            r = self.login("sejin", f"wrong-{i}")
            statuses.append(r.status_code)
        self.assertEqual(statuses[:4], [401, 401, 401, 401])
        self.assertEqual(statuses[4], 429)
        # 5회째 잠금 알림은 가로채진 mock 으로만 가고 실제 텔레그램으로 나가지 않습니다
        sent = self.telegram.wait(1.0)
        self.assertIsNotNone(sent, "5회째 잠금 알림이 mock 으로 잡히지 않았습니다")
        self.assertIn("계정: sejin", sent[0])
        self.assertIn("연속 실패: 5회", sent[0])
        last = self.login("sejin", "user-pw-123")
        self.assertEqual(last.status_code, 429)
        self.assertIn("Retry-After", last.headers)
        # 다른 아이디는 따로 셉니다
        self.make_db_user("other", "other-pw-123")
        dashboard_app.reset_auth_login_rate_limit()
        self.assertEqual(self.login("other", "other-pw-123").status_code, 200)
        self.assertEqual(self.telegram.sent, [sent])

    def test_rate_limit_does_not_log_passwords(self):
        self.make_db_user("sejin", "user-pw-123")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            for i in range(6):
                self.login("sejin", f"secret-guess-{i}")
        self.assertNotIn("secret-guess", out.getvalue() + err.getvalue())
        sent = self.telegram.wait(1.0)
        self.assertIsNotNone(sent)
        self.assertNotIn("secret-guess", sent[0])

    # ---- 11. users.py 단위 ----

    def test_users_module_never_exposes_password_hash(self):
        u = self.make_db_user("sejin", "user-pw-123", display_name="세진")
        self.assertNotIn("password_hash", u)
        self.assertNotIn("password_hash", users.list_users(db_path=self.db_path)[0])
        self.assertNotIn("password_hash", users.get_user(u["id"], db_path=self.db_path))
        updated = users.update_user(u["id"], display_name="세진2", db_path=self.db_path)
        self.assertNotIn("password_hash", updated)
        self.assertEqual(updated["display_name"], "세진2")
        auth = users.authenticate("sejin", "user-pw-123", db_path=self.db_path)
        self.assertEqual(auth, {"id": u["id"], "username": "sejin", "display_name": "세진2",
                                "role": "user", "source": "db"})
        self.assertIsNone(users.authenticate("sejin", "bad", db_path=self.db_path))

    def test_db_file_created_with_0600_permissions(self):
        users.init_users_db(self.db_path)
        self.assertTrue(self.db_path.exists())
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
