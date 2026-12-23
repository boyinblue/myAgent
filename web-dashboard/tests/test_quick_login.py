#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔑 비관리자 기기 토큰 1클릭 로그인 테스트

- 일반 사용자 비밀번호 로그인 성공 시 myagent_device 쿠키(HttpOnly · SameSite=Lax · 30일) 발급,
  DB 에는 SHA-256 해시(token_hash)만 저장됩니다.
- 한 브라우저에서 여러 일반 계정을 기억하고, 각각 비밀번호 없이 1클릭 로그인·로그아웃 뒤 재로그인.
- admin(.env 관리자 · role == 'admin')은 절대 발급·목록 노출·1클릭 로그인 불가.
- 만료 · 비활성 · 삭제 · 비밀번호 변경 · 잠금 계정은 목록에서 빠지고 1클릭 로그인 거부.
- quick-login · quick-login/forget 도 기존 CSRF 규칙(X-CSRF-Token · 출처 검증 · JSON 외 415)을 따릅니다.

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_quick_login.py' -v
"""

import hashlib
import json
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
import csrf  # noqa: E402
from _login_helper import block_real_telegram  # noqa: E402
import users  # noqa: E402

SAME_ORIGIN = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}
EVIL_ORIGIN = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
META_RE = re.compile(r'<meta name="csrf-token" content="([^"]*)">')
COOKIE_NAME = users.DEVICE_COOKIE_NAME


def extract_meta_token(html: str):
    m = META_RE.search(html or "")
    return m.group(1) if m else None


class QuickLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "users.db"
        env = {
            "DASHBOARD_LOCAL_MODE": "0",
            "USERS_DB_PATH": str(self.db_path),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.reset_auth_login_rate_limit()
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
        self.client = dashboard_app.app.test_client()
        self.telegram = block_real_telegram(self)

        self.sejin = users.create_user("sejin", "pw-123456", display_name="세진", role="user", db_path=self.db_path)
        self.mom = users.create_user("mom", "mom-pw-123", display_name="엄마", role="user", db_path=self.db_path)
        self.boss = users.create_user("boss", "boss-pw-123", display_name="관리자", role="admin", db_path=self.db_path)

    # ---- 도우미 ----

    def request(self, method, path, client=None, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(client or self.client, method)(path, **kw)

    def login(self, username, password, client=None):
        return self.request("post", "/api/auth/login", client=client,
                            json={"username": username, "password": password})

    def logout(self, client=None):
        return self.request("post", "/api/auth/logout", client=client)

    def page_token(self, client=None):
        resp = self.request("get", "/", client=client)
        self.assertEqual(resp.status_code, 200)
        token = extract_meta_token(resp.get_data(as_text=True))
        self.assertTrue(token, "로그인 화면에 meta csrf-token 이 없습니다")
        return token

    def device_token(self, client=None):
        cookie = (client or self.client).get_cookie(COOKIE_NAME)
        return cookie.value if cookie is not None else None

    def quick_login(self, username=None, user_id=None, token=None, headers=None, client=None, **extra):
        body = {}
        if username is not None:
            body["username"] = username
        if user_id is not None:
            body["user_id"] = user_id
        body.update(extra)
        hdrs = dict(SAME_ORIGIN) if headers is None else dict(headers)
        if token:
            hdrs["X-CSRF-Token"] = token
        return self.request("post", "/api/auth/quick-login", client=client, json=body, headers=hdrs)

    def forget(self, username=None, user_id=None, token=None, headers=None, client=None):
        body = {}
        if username is not None:
            body["username"] = username
        if user_id is not None:
            body["user_id"] = user_id
        hdrs = dict(SAME_ORIGIN) if headers is None else dict(headers)
        if token:
            hdrs["X-CSRF-Token"] = token
        return self.request("post", "/api/auth/quick-login/forget", client=client, json=body, headers=hdrs)

    def me(self, client=None):
        return self.request("get", "/api/auth/me", client=client).get_json()

    def device_rows(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM device_login_tokens ORDER BY user_id")]
        finally:
            conn.close()

    def exec_sql(self, sql, params=()):
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def login_two_users_same_browser(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        self.assertEqual(self.login("mom", "mom-pw-123").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)

    # ---- 1. 쿠키 발급 · 해시만 저장 ----

    def test_user_login_issues_device_cookie_and_stores_hash_only(self):
        resp = self.login("sejin", "pw-123456")
        self.assertEqual(resp.status_code, 200)
        set_cookies = resp.headers.getlist("Set-Cookie")
        device_cookie = [c for c in set_cookies if c.startswith(COOKIE_NAME + "=")]
        self.assertEqual(len(device_cookie), 1, set_cookies)
        header = device_cookie[0]
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=Lax", header)
        self.assertIn("Max-Age=2592000", header)   # 30일
        self.assertIn("Path=/", header)
        self.assertNotIn("pw-123456", header)

        token = self.device_token()
        self.assertTrue(users.valid_device_token_format(token))
        self.assertGreaterEqual(len(token), 40)

        rows = self.device_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["user_id"], self.sejin["id"])
        self.assertEqual(row["token_hash"], hashlib.sha256(token.encode("utf-8")).hexdigest())
        self.assertNotEqual(row["token_hash"], token)
        self.assertNotIn(token, json.dumps(rows))
        # 만료는 대략 지금 + 30일
        self.assertAlmostEqual(row["expires_at"], time.time() + users.DEVICE_TOKEN_TTL_SECONDS, delta=60)
        # 비밀번호 지문만 저장 — 비밀번호 해시·평문은 DB 에 없음
        self.assertNotIn("pw-123456", json.dumps(rows))
        self.assertNotEqual(row["password_fingerprint"], self.sejin.get("password_hash"))
        self.assertIn("password_fingerprint", row)
        # DB 파일 안에도 원본 토큰이 남지 않습니다
        self.assertNotIn(token.encode("utf-8"), self.db_path.read_bytes())

    def test_same_browser_reuses_one_token_across_users(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        first_token = self.device_token()
        self.assertEqual(self.logout().status_code, 200)
        self.assertEqual(self.login("mom", "mom-pw-123").status_code, 200)
        self.assertEqual(self.device_token(), first_token)
        rows = self.device_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["token_hash"] for r in rows}, {users.hash_device_token(first_token)})
        self.assertEqual({r["user_id"] for r in rows}, {self.sejin["id"], self.mom["id"]})

    # ---- 2. 두 계정 목록 · 각각 1클릭 로그인 ----

    def test_two_users_listed_and_each_quick_login_succeeds(self):
        self.login_two_users_same_browser()
        html = self.request("get", "/").get_data(as_text=True)
        self.assertIn('data-username="sejin"', html)
        self.assertIn('data-username="mom"', html)
        self.assertIn("세진", html)
        self.assertIn("엄마", html)
        self.assertIn("@sejin", html)
        self.assertIn("@mom", html)
        self.assertIn("또는 다른 계정으로 로그인", html)
        self.assertNotIn('data-username="boss"', html)
        self.assertNotIn("관리자", html)

        token = self.page_token()
        resp = self.quick_login("sejin", token=token)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["success"])
        self.assertEqual(self.me()["user"]["username"], "sejin")
        self.assertEqual(self.me()["user"]["role"], "user")
        self.assertFalse(self.me()["user"]["is_admin"])
        self.assertEqual(self.logout().status_code, 200)

        token = self.page_token()
        resp = self.quick_login("mom", token=token)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(self.me()["user"]["username"], "mom")

        # quick-login 응답 어디에도 토큰 해시·비밀번호가 없습니다
        body = resp.get_data(as_text=True)
        self.assertNotIn("token_hash", body)
        self.assertNotIn("password", body)
        self.assertNotIn("mom-pw-123", body)

    def test_quick_login_by_user_id(self):
        self.login_two_users_same_browser()
        token = self.page_token()
        resp = self.quick_login(user_id=self.mom["id"], token=token)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(self.me()["user"]["username"], "mom")

    # ---- 3. admin 절대 제외 ----

    def test_admin_login_never_issues_device_token(self):
        resp = self.login("boss", "boss-pw-123")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.device_token())
        self.assertFalse(any(c.startswith(COOKIE_NAME + "=") for c in resp.headers.getlist("Set-Cookie")))
        self.assertEqual(self.device_rows(), [])

    def test_quick_login_as_admin_is_rejected(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        token = self.page_token()
        for username, user_id in (("boss", None), (None, self.boss["id"]), ("boss", self.boss["id"])):
            with self.subTest(username=username, user_id=user_id):
                resp = self.quick_login(username, user_id=user_id, token=token)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json().get("code"), "admin_not_allowed")
                self.assertFalse(self.me()["authenticated"])

    def test_admin_row_forced_into_db_is_still_excluded(self):
        # 방어 이중화: 실수로 관리자 행이 들어가 있어도 목록·1클릭 로그인에서 빠집니다
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        device_token = self.device_token()
        self.assertEqual(self.logout().status_code, 200)
        token_hash = users.hash_device_token(device_token)
        self.exec_sql(
            "INSERT INTO device_login_tokens (token_hash, user_id, created_at, last_used_at, expires_at, "
            "user_agent, password_fingerprint) VALUES (?, ?, '2026-01-01', '2026-01-01', ?, '', ?)",
            (token_hash, self.boss["id"], time.time() + 86400,
             hashlib.sha256(b"myagent-pw:anything").hexdigest()),
        )
        html = self.request("get", "/").get_data(as_text=True)
        self.assertIn('data-username="sejin"', html)
        self.assertNotIn('data-username="boss"', html)
        token = self.page_token()
        resp = self.quick_login("boss", token=token)
        self.assertEqual(resp.status_code, 403)

    def test_env_admin_login_never_issued_and_quick_login_rejected(self):
        with mock.patch.dict(os.environ, {
            "DASHBOARD_ADMIN_PASSWORD": "env-secret-pw",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }):
            client = dashboard_app.app.test_client()
            resp = self.login("admin", "env-secret-pw", client=client)
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            self.assertIsNone(self.device_token(client))
            self.assertEqual(self.device_rows(), [])
            self.assertEqual(self.logout(client=client).status_code, 200)

            # 일반 계정 토큰이 있는 같은 브라우저에서 admin 을 1클릭 시도해도 403
            self.assertEqual(self.login("sejin", "pw-123456", client=client).status_code, 200)
            self.assertEqual(self.logout(client=client).status_code, 200)
            csrf_token = self.page_token(client=client)
            resp = self.quick_login("admin", token=csrf_token, client=client)
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json().get("code"), "admin_not_allowed")

    # ---- 4. 로그아웃 뒤 1클릭 재로그인 · 30일 연장 ----

    def test_quick_login_works_after_logout_and_extends_expiry(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        self.assertFalse(self.me()["authenticated"])
        self.assertIsNotNone(self.device_token())   # 로그아웃해도 기기 쿠키는 유지

        # 만료를 하루 뒤로 당겨 두고 1클릭 로그인 → 30일로 연장 + last_used_at 갱신
        old_expiry = time.time() + 86400
        self.exec_sql("UPDATE device_login_tokens SET expires_at = ?, last_used_at = '2026-01-01'",
                      (old_expiry,))
        token = self.page_token()
        resp = self.quick_login("sejin", token=token)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(self.me()["user"]["username"], "sejin")
        row = self.device_rows()[0]
        self.assertAlmostEqual(row["expires_at"], time.time() + users.DEVICE_TOKEN_TTL_SECONDS, delta=60)
        self.assertNotEqual(row["last_used_at"], "2026-01-01")

    # ---- 5. 잊기(×) — 한 계정만 제거, 마지막이면 쿠키 삭제 ----

    def test_forget_one_keeps_other_then_forget_all_clears_cookie(self):
        self.login_two_users_same_browser()
        token = self.page_token()
        resp = self.forget("sejin", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True, "remaining": 1})
        self.assertIsNotNone(self.device_token())
        self.assertEqual([r["user_id"] for r in self.device_rows()], [self.mom["id"]])

        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('data-username="sejin"', html)
        self.assertIn('data-username="mom"', html)

        # 잊은 계정은 1클릭 거부, 남은 계정은 여전히 가능
        token = self.page_token()
        self.assertEqual(self.quick_login("sejin", token=token).status_code, 401)
        self.assertEqual(self.quick_login("mom", token=token).status_code, 200)
        self.assertEqual(self.logout().status_code, 200)

        token = self.page_token()
        resp = self.forget("mom", token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True, "remaining": 0})
        self.assertIsNone(self.device_token())
        self.assertEqual(self.device_rows(), [])
        deleted_cookie = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith(COOKIE_NAME + "=")]
        self.assertTrue(deleted_cookie)
        self.assertIn("Max-Age=0", deleted_cookie[0])

        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        self.assertNotIn("또는 다른 계정으로 로그인", html)

    def test_forget_by_user_id_and_without_cookie(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        token = self.page_token()
        resp = self.forget(user_id=self.sejin["id"], token=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["remaining"], 0)
        self.assertIsNone(self.device_token())

        # 쿠키가 없는 브라우저에서도 안전하게 200 · remaining 0
        fresh = dashboard_app.app.test_client()
        resp = self.forget("sejin", client=fresh, headers={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["remaining"], 0)

    # ---- 6. 만료 · 비활성 · 삭제 · 비밀번호 변경 · 잠금 → 거부 ----

    def test_expired_token_is_hidden_and_rejected(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        self.exec_sql("UPDATE device_login_tokens SET expires_at = ?", (time.time() - 60,))
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        resp = self.quick_login("sejin", token=self.page_token())
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "quick_login_denied")
        self.assertFalse(self.me()["authenticated"])

    def test_inactive_user_is_hidden_and_rejected(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        users.update_user(self.sejin["id"], is_active=False, db_path=self.db_path)
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        resp = self.quick_login("sejin", token=self.page_token())
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(self.me()["authenticated"])

    def test_deleted_user_is_hidden_and_rejected(self):
        self.login_two_users_same_browser()
        self.assertTrue(users.delete_user(self.mom["id"], db_path=self.db_path))
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('data-username="mom"', html)
        self.assertIn('data-username="sejin"', html)
        token = self.page_token()
        self.assertEqual(self.quick_login("mom", token=token).status_code, 401)
        self.assertEqual(self.quick_login(user_id=self.mom["id"], token=token).status_code, 401)
        # 삭제된 계정의 토큰 행은 함께 정리됩니다
        self.assertEqual([r["user_id"] for r in self.device_rows()], [self.sejin["id"]])

    def test_password_change_via_update_user_invalidates_token(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        users.update_user(self.sejin["id"], password="new-pw-123", db_path=self.db_path)
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        resp = self.quick_login("sejin", token=self.page_token())
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(self.me()["authenticated"])
        # 새 비밀번호로는 정상 로그인
        self.assertEqual(self.login("sejin", "new-pw-123").status_code, 200)

    def test_password_hash_change_outside_update_user_also_invalidates(self):
        # 지문(password_fingerprint) 대조 — DB 에서 비밀번호 해시가 직접 바뀌어도 기존 토큰은 무효
        from werkzeug.security import generate_password_hash
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        self.assertEqual(len(self.device_rows()), 1)   # 행은 남아 있음
        self.exec_sql("UPDATE users SET password_hash = ? WHERE id = ?",
                      (generate_password_hash("reset-pw-999"), self.sejin["id"]))
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        resp = self.quick_login("sejin", token=self.page_token())
        self.assertEqual(resp.status_code, 401)

    def test_locked_user_is_hidden_and_rejected(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        self.exec_sql("UPDATE users SET failed_login_count = 5, locked_until = ? WHERE id = ?",
                      (time.time() + 900, self.sejin["id"]))
        html = self.request("get", "/").get_data(as_text=True)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        resp = self.quick_login("sejin", token=self.page_token())
        self.assertEqual(resp.status_code, 423)
        self.assertEqual(resp.get_json().get("code"), "account_locked")
        self.assertFalse(self.me()["authenticated"])

    # ---- 7. CSRF · Content-Type ----

    def test_quick_login_csrf_token_required_in_browser(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        csrf_token = self.page_token()

        missing = self.quick_login("sejin", token=None)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.get_json().get("code"), "csrf_failed")
        self.assertEqual(missing.get_json().get("reason"), "token_missing")

        wrong = self.quick_login("sejin", token=csrf_token + "x")
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(wrong.get_json().get("reason"), "token_mismatch")

        cross = self.quick_login("sejin", token=csrf_token, headers={**EVIL_ORIGIN, "X-CSRF-Token": csrf_token})
        self.assertEqual(cross.status_code, 403)
        self.assertEqual(cross.get_json().get("reason"), "cross_site_fetch")
        self.assertFalse(self.me()["authenticated"])

        ok = self.quick_login("sejin", token=csrf_token)
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True)[:200])
        self.assertEqual(self.me()["user"]["username"], "sejin")

    def test_forget_csrf_token_required_in_browser(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        csrf_token = self.page_token()

        missing = self.forget("sejin", token=None)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.get_json().get("code"), "csrf_failed")
        self.assertEqual(len(self.device_rows()), 1)

        cross = self.forget("sejin", token=csrf_token, headers={**EVIL_ORIGIN, "X-CSRF-Token": csrf_token})
        self.assertEqual(cross.status_code, 403)

        ok = self.forget("sejin", token=csrf_token)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.device_rows(), [])

    def test_non_json_content_type_is_rejected_415(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        csrf_token = self.page_token()
        for path in ("/api/auth/quick-login", "/api/auth/quick-login/forget"):
            with self.subTest(path=path):
                resp = self.request("post", path, data={"username": "sejin"},
                                    headers={**SAME_ORIGIN, "X-CSRF-Token": csrf_token,
                                             "Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(resp.status_code, 415)
                self.assertEqual(resp.get_json().get("code"), "json_required")

    def test_missing_account_is_400(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        csrf_token = self.page_token()
        for path in ("/api/auth/quick-login", "/api/auth/quick-login/forget"):
            with self.subTest(path=path):
                resp = self.request("post", path, json={},
                                    headers={**SAME_ORIGIN, "X-CSRF-Token": csrf_token})
                self.assertEqual(resp.status_code, 400)

    def test_csrf_routes_registered(self):
        self.assertIn("/api/auth/quick-login", csrf.TOKEN_REQUIRED_PATHS)
        self.assertIn("/api/auth/quick-login/forget", csrf.TOKEN_REQUIRED_PATHS)
        self.assertIn("/api/auth/quick-login", dashboard_app.LOGIN_PUBLIC_PATHS)
        self.assertIn("/api/auth/quick-login/forget", dashboard_app.LOGIN_PUBLIC_PATHS)

    # ---- 8. login.html 렌더링 ----

    def test_login_page_without_device_cookie_has_no_remembered_section(self):
        html = self.request("get", "/").get_data(as_text=True)
        self.assertIn('id="loginForm"', html)
        self.assertNotIn('id="rememberedSection"', html)
        self.assertNotIn("data-username=", html)
        self.assertNotIn("또는 다른 계정으로 로그인", html)
        self.assertIn("아이디와 비밀번호를 입력해 주세요.", html)

    def test_login_page_hides_admin_and_secrets(self):
        self.login_two_users_same_browser()
        token = self.device_token()
        html = self.request("get", "/").get_data(as_text=True)
        # 칩 표시
        self.assertIn("remembered-item", html)
        self.assertIn("remembered-avatar", html)
        self.assertIn('class="remembered-remove"', html)
        self.assertIn("또는 다른 계정으로 로그인", html)
        # 관리자 · 비밀 · 해시 미노출
        self.assertNotIn("boss", html)
        self.assertNotIn("관리자", html)
        self.assertNotIn(token, html)
        self.assertNotIn(users.hash_device_token(token), html)
        self.assertNotIn("password_fingerprint", html)
        self.assertNotIn("token_hash", html)
        self.assertNotIn("pw-123456", html)
        self.assertNotIn("mom-pw-123", html)

    def test_login_page_script_wires_quick_login_endpoints(self):
        html = self.request("get", "/").get_data(as_text=True)
        self.assertIn("/api/auth/quick-login", html)
        self.assertIn("/api/auth/quick-login/forget", html)
        self.assertIn("X-CSRF-Token", html)
        self.assertIn("stopPropagation", html)

    # ---- 9. next 경로 안전 반환 ----

    def test_quick_login_returns_safe_next_only(self):
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        self.assertEqual(self.logout().status_code, 200)
        csrf_token = self.page_token()
        ok = self.quick_login("sejin", token=csrf_token, next="/dashboard?tab=day")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["next"], "/dashboard?tab=day")
        self.assertEqual(self.logout().status_code, 200)

        csrf_token = self.page_token()
        for bad in ("https://evil.example/", "//evil.example/x", "/\\evil", "javascript:alert(1)"):
            with self.subTest(bad=bad):
                resp = self.quick_login("sejin", token=csrf_token, next=bad)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["next"], "/")
                self.assertEqual(self.logout().status_code, 200)
                csrf_token = self.page_token()

    # ---- 10. 도우미 단위 확인 ----

    def test_token_helpers(self):
        token = users.new_device_token()
        self.assertTrue(users.valid_device_token_format(token))
        self.assertEqual(len(users.hash_device_token(token)), 64)
        self.assertNotEqual(users.hash_device_token(token), token)
        self.assertFalse(users.valid_device_token_format("short"))
        self.assertFalse(users.valid_device_token_format(""))
        self.assertFalse(users.valid_device_token_format(None))
        self.assertFalse(users.valid_device_token_format("has space in the token value"))
        self.assertFalse(users.valid_device_token_format("<script>alert(1)</script>"))

    def test_invalid_cookie_gets_replaced_on_next_login(self):
        # 형식이 깨진 myagent_device 쿠키가 있어도 로그인하면 새 토큰으로 바뀝니다
        self.client.set_cookie(COOKIE_NAME, "not-a-valid-token")
        self.assertEqual(self.login("sejin", "pw-123456").status_code, 200)
        token = self.device_token()
        self.assertNotEqual(token, "not-a-valid-token")
        self.assertTrue(users.valid_device_token_format(token))
        self.assertEqual(len(self.device_rows()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
