#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CSRF 방어 테스트 — 상태 변경 요청 출처 검증 · 로그인 CSRF 토큰 · 세션 쿠키 속성

- 모든 POST/PUT/PATCH/DELETE 는 브라우저 출처 신호(Sec-Fetch-Site · Origin · Referer)가
  이 사이트가 아니면 403 csrf_failed 로 거절됩니다.
- 로그인 화면(`/`)과 대시보드(`/dashboard`)는 세션에 묶인 CSRF 토큰을 <meta name="csrf-token"> 로
  내려보내고, 로그인·로그아웃 POST 는 X-CSRF-Token 헤더가 세션 토큰과 일치해야 통과합니다.
- Origin/Referer/Sec-Fetch-Site 가 없는 비브라우저 요청(curl · 테스트 · 스크립트)과
  Bearer 기기 토큰을 쓰는 아이폰 앱 업로드 경로가 깨지지 않는지도 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import re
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


def extract_meta_token(html: str):
    m = META_RE.search(html or "")
    return m.group(1) if m else None


class CsrfProtectionTest(unittest.TestCase):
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
        users.create_user("sejin", "pw-123456", role="user", db_path=self.db_path)
        users.create_user("boss", "boss-pw-123", role="admin", db_path=self.db_path)

    # ---- 도우미 ----

    def request(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login_page_token(self):
        resp = self.request("get", "/")
        self.assertEqual(resp.status_code, 200)
        token = extract_meta_token(resp.get_data(as_text=True))
        self.assertTrue(token, "로그인 화면에 meta csrf-token 이 없습니다")
        return token

    def login(self, token=None, headers=None, username="sejin", password="pw-123456"):
        hdrs = dict(SAME_ORIGIN) if headers is None else dict(headers)
        if token is not None:
            hdrs["X-CSRF-Token"] = token
        return self.request("post", "/api/auth/login",
                            json={"username": username, "password": password}, headers=hdrs)

    def make_admin_session(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()
        return self.client

    # ---- 1. 로그인 화면의 CSRF 토큰 ----

    def test_login_page_embeds_session_bound_csrf_token(self):
        token = self.login_page_token()
        self.assertGreaterEqual(len(token), 32)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get(csrf.CSRF_SESSION_KEY), token)

    def test_login_page_script_sends_csrf_header(self):
        html = self.request("get", "/").get_data(as_text=True)
        self.assertIn('name="csrf-token"', html)
        self.assertIn("X-CSRF-Token", html)

    def test_dashboard_embeds_csrf_token_for_admin_login_and_logout(self):
        token = self.login_page_token()
        self.assertEqual(self.login(token).status_code, 200)
        resp = self.request("get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertEqual(extract_meta_token(html), token)
        self.assertIn("X-CSRF-Token", html)

    # ---- 2. 로그인: 같은 출처 + 유효한 토큰만 통과 ----

    def test_browser_login_with_valid_token_succeeds(self):
        token = self.login_page_token()
        resp = self.login(token)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["success"])

    def test_browser_login_from_public_host_succeeds(self):
        public = {"Host": "boyinblue.duckdns.org"}
        page = self.client.get("/", headers={**public, "X-Forwarded-Proto": "https"},
                               environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(page.status_code, 200)
        token = extract_meta_token(page.get_data(as_text=True))
        self.assertTrue(token)
        resp = self.client.post(
            "/api/auth/login",
            json={"username": "sejin", "password": "pw-123456"},
            headers={**public, "Origin": "https://boyinblue.duckdns.org",
                     "Sec-Fetch-Site": "same-origin",
                     "X-Forwarded-Proto": "https",
                     "X-CSRF-Token": token},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def test_browser_login_without_token_is_rejected(self):
        self.login_page_token()
        resp = self.login(token=None)
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "csrf_failed")
        self.assertEqual(data.get("reason"), "token_missing")
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("authenticated"))

    def test_browser_login_with_wrong_token_is_rejected(self):
        token = self.login_page_token()
        resp = self.login(token=token + "x")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "token_mismatch")
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("authenticated"))

    def test_cross_site_login_is_rejected_even_with_valid_token(self):
        token = self.login_page_token()
        resp = self.login(token=token, headers={**EVIL_ORIGIN, "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "csrf_failed")
        self.assertEqual(resp.get_json().get("reason"), "cross_site_fetch")
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("authenticated"))

    def test_foreign_origin_is_rejected_without_sec_fetch_site(self):
        token = self.login_page_token()
        resp = self.login(token=token, headers={"Origin": "https://evil.example", "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "origin_mismatch")

    def test_null_origin_is_rejected(self):
        token = self.login_page_token()
        resp = self.login(token=token, headers={"Origin": "null", "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "origin_mismatch")

    def test_same_site_subdomain_is_rejected(self):
        # boyinblue.duckdns.org 는 duckdns.org 의 서브도메인 — 다른 *.duckdns.org 는 same-site 로 계산됨
        token = self.login_page_token()
        resp = self.login(token=token, headers={"Sec-Fetch-Site": "same-site",
                                                "Origin": "https://attacker.duckdns.org",
                                                "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "cross_site_fetch")

        # Origin 이 요청 Host 와 같아도 Sec-Fetch-Site 가 same-site 면 거절
        resp = self.login(token=token, headers={"Sec-Fetch-Site": "same-site",
                                                "Origin": "http://localhost",
                                                "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "cross_site_fetch")

    def test_foreign_referer_is_rejected_and_same_referer_passes(self):
        token = self.login_page_token()
        bad = self.login(token=token, headers={"Referer": "https://evil.example/page",
                                               "X-CSRF-Token": token})
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(bad.get_json().get("reason"), "referer_mismatch")

        good = self.login(token=token, headers={"Referer": "http://localhost/",
                                                "X-CSRF-Token": token})
        self.assertEqual(good.status_code, 200, good.get_data(as_text=True)[:200])

    # ---- 3. 로그인 요청 형식·비브라우저 호환 ----

    def test_form_encoded_login_is_rejected(self):
        token = self.login_page_token()
        resp = self.request("post", "/api/auth/login",
                            data={"username": "sejin", "password": "pw-123456"},
                            headers={**SAME_ORIGIN, "X-CSRF-Token": token})
        self.assertEqual(resp.status_code, 415)
        self.assertEqual(resp.get_json().get("code"), "json_required")

    def test_non_browser_login_without_token_still_works(self):
        # curl · 테스트 · 스크립트처럼 브라우저 신호가 없는 요청은 예전처럼 동작합니다
        resp = self.login(token=None, headers={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["success"])

    # ---- 4. 세션 쿠키 속성 ----

    def test_session_cookie_is_httponly_and_samesite_lax(self):
        token = self.login_page_token()
        resp = self.login(token)
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("pw-123456", cookie)
        self.assertTrue(dashboard_app.app.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(dashboard_app.app.config["SESSION_COOKIE_SAMESITE"], "Lax")

    def test_https_vhost_marks_cookie_secure(self):
        # 운영 HTTPS(Apache 443)는 모든 Set-Cookie 에 Secure 를 붙입니다 (로컬 HTTP 개발은 그대로).
        conf = (WEB_DASHBOARD_DIR / "https" / "apache.conf").read_text(encoding="utf-8")
        self.assertIn('Header edit Set-Cookie "^(.*)$" "$1; Secure"', conf)

    # ---- 5. 로그인 후 토큰 유지 · 관리자 로그인 · 로그아웃 ----

    def test_token_survives_login_and_admin_relogin(self):
        token = self.login_page_token()
        self.assertEqual(self.login(token).status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get(csrf.CSRF_SESSION_KEY), token)

        # 대시보드의 관리자 로그인 모달 — 브라우저 신호 + 같은 토큰이면 통과
        ok = self.request("post", "/api/admin/login",
                          json={"username": "boss", "password": "boss-pw-123"},
                          headers={**SAME_ORIGIN, "X-CSRF-Token": token})
        self.assertEqual(ok.status_code, 200, ok.get_data(as_text=True)[:200])
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.get("admin_authenticated"))
            self.assertEqual(sess.get(csrf.CSRF_SESSION_KEY), token)

    def test_admin_login_without_token_is_rejected_in_browser(self):
        token = self.login_page_token()
        self.assertEqual(self.login(token).status_code, 200)
        resp = self.request("post", "/api/admin/login",
                            json={"username": "boss", "password": "boss-pw-123"},
                            headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "csrf_failed")
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("admin_authenticated"))

    def test_logout_requires_token_in_browser(self):
        token = self.login_page_token()
        self.assertEqual(self.login(token).status_code, 200)

        denied = self.request("post", "/api/auth/logout", headers=SAME_ORIGIN)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json().get("code"), "csrf_failed")
        self.assertTrue(self.request("get", "/api/auth/me").get_json()["authenticated"])

        ok = self.request("post", "/api/auth/logout", headers={**SAME_ORIGIN, "X-CSRF-Token": token})
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(self.request("get", "/api/auth/me").get_json()["authenticated"])

    def test_expired_admin_session_keeps_csrf_token(self):
        # 관리자 무활동 만료로 role=admin 세션을 통째로 비워도 CSRF 토큰은 남아야,
        # 로그인 창으로 돌아갔을 때 토큰이 새로 바뀌지 않고 그대로 로그인할 수 있습니다.
        token = self.login_page_token()
        self.assertEqual(self.login(token, username="boss", password="boss-pw-123").status_code, 200)
        with self.client.session_transaction() as sess:
            sess["admin_last_active"] = time.time() - (dashboard_app.ADMIN_TIMEOUT_SECONDS + 60)
        # 다음 요청에서 관리자 무활동 만료가 적용돼 세션이 비워집니다
        self.assertFalse(self.request("get", "/api/auth/me").get_json()["authenticated"])
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("authenticated"))
            self.assertEqual(sess.get(csrf.CSRF_SESSION_KEY), token)
        # 로그인 화면으로 돌아가 같은 토큰으로 다시 브라우저 로그인
        page = self.request("get", "/")
        self.assertEqual(extract_meta_token(page.get_data(as_text=True)), token)
        again = self.login(token)
        self.assertEqual(again.status_code, 200, again.get_data(as_text=True)[:200])

    # ---- 6. 일반 상태 변경 API 의 출처 검증 (토큰 없이도 Origin 은 검사) ----

    def test_state_changing_api_rejects_cross_origin(self):
        self.make_admin_session()
        resp = self.request("post", "/api/admin/sensitive/unlock", headers=EVIL_ORIGIN)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "csrf_failed")
        self.assertEqual(resp.get_json().get("reason"), "cross_site_fetch")

    def test_state_changing_api_accepts_same_origin(self):
        self.make_admin_session()
        resp = self.request("post", "/api/admin/sensitive/unlock", headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["success"])

    def test_provided_but_invalid_token_header_is_rejected(self):
        self.make_admin_session()
        resp = self.request("post", "/api/admin/sensitive/unlock",
                            headers={**SAME_ORIGIN, "X-CSRF-Token": "forged-token"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("reason"), "token_missing")

    def test_safe_methods_are_not_blocked(self):
        # GET 은 상태를 바꾸지 않으므로 출처 검사를 하지 않습니다 (외부 사이트 링크로 열어도 로그인 화면).
        resp = self.request("get", "/", headers=EVIL_ORIGIN)
        self.assertEqual(resp.status_code, 200)

    # ---- 7. 아이폰 앱(Bearer 기기 토큰)·Pi 내부 경로는 CSRF 검사 제외 ----

    def test_device_token_paths_are_exempt_from_csrf(self):
        # 브라우저가 아닌 아이폰 앱은 출처 신호가 없지만, 혹시 있어도 세션 쿠키를 쓰지 않아 검사하지 않습니다.
        ping = self.request("post", "/api/phone/known", headers=EVIL_ORIGIN, json={})
        self.assertNotEqual(ping.status_code, 403)
        self.assertNotEqual((ping.get_json() or {}).get("code"), "csrf_failed")

        voice = self.request("post", "/api/voice/upload", headers=EVIL_ORIGIN)
        self.assertNotEqual(voice.status_code, 403)
        self.assertNotEqual((voice.get_json() or {}).get("code"), "csrf_failed")

    # ---- 8. 도우미 함수 ----

    def test_origin_and_host_helpers(self):
        self.assertEqual(csrf._hostname("Boyinblue.DuckDNS.org:443"), "boyinblue.duckdns.org")
        self.assertEqual(csrf._hostname("[::1]:5000"), "::1")
        self.assertEqual(csrf._hostname("  "), "")
        self.assertEqual(csrf._origin_hostname("https://Boyinblue.duckdns.org/path"), "boyinblue.duckdns.org")
        self.assertEqual(csrf._origin_hostname("http://192.168.0.2:5000/"), "192.168.0.2")
        self.assertEqual(csrf._origin_hostname("null"), "")
        self.assertEqual(csrf._origin_hostname("javascript:alert(1)"), "")
        self.assertEqual(csrf._origin_hostname("not a url"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
