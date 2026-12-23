#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""로그인 관문 테스트 — 로그인하지 않으면 어떤 페이지·사진·API 도 열리지 않아야 합니다.

- 집 LAN(로컬 모드)·?token= 접속 링크만으로는 열리지 않습니다.
- 예외: 로그인 화면·로그인 API, 스스로 인증하는 기기 업로드 경로, 아이폰 위젯의 기기 토큰 읽기 3가지.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402

DEVICE_TOKEN = "device-token-abcdefghijklmnop"
LAN = {"REMOTE_ADDR": "127.0.0.1"}

PROTECTED_PATHS = [
    "/dashboard",
    "/static/office.js",
    "/api/stats",
    "/api/posts",
    "/api/photos",
    "/api/photos/1",
    "/api/photos/1/image",
    "/api/photos/1/image?size=l",
    "/api/photos/1/video",
    "/api/photos/1/download",
    "/api/faces/crop/1",
    "/api/office",
    "/api/voice/list",
    "/api/health",
    "/api/does-not-exist",
]


class LoginGateTest(unittest.TestCase):
    def setUp(self):
        # 로컬 모드를 켜 둔 채로도 막히는지 봅니다 (start.py 가 실제로 켜 둡니다).
        env = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "PHONE_UPLOAD_TOKEN": DEVICE_TOKEN})
        env.start()
        self.addCleanup(env.stop)
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()

    def get(self, path, **kw):
        kw.setdefault("environ_base", LAN)
        return self.client.get(path, **kw)

    def bearer(self, token=DEVICE_TOKEN):
        return {"Authorization": f"Bearer {token}"}

    def login_as_user(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = False

    # ---- 로그인하지 않았을 때 ----

    def test_first_page_shows_login_form(self):
        resp = self.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'id="loginForm"', resp.data)

    def test_local_mode_without_login_blocks_everything(self):
        for path in PROTECTED_PATHS:
            with self.subTest(path=path):
                resp = self.get(path)
                if path.startswith("/api/"):
                    self.assertEqual(resp.status_code, 401)
                    self.assertEqual(resp.get_json()["code"], "login_required")
                else:
                    self.assertEqual(resp.status_code, 302)
                    self.assertTrue(resp.headers["Location"].endswith("/"))

    def test_proxied_lan_request_without_login_is_blocked(self):
        resp = self.get("/api/photos", headers={"X-Forwarded-For": "192.168.0.10", "Host": "raspberrypi.local"})
        self.assertEqual(resp.status_code, 401)

    def test_post_requests_without_login_are_blocked(self):
        for path in ("/api/photos/1/like", "/api/photos/download-zip", "/api/trigger-crawl", "/api/chat", "/api/office/call"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, json={}, environ_base=LAN).status_code, 401)

    def test_valid_access_token_link_does_not_log_in(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tokens_file = Path(tmp.name) / ".access_tokens.json"
        tokens_file.write_text(json.dumps({"good": {
            "expires_at": (datetime.now() + timedelta(hours=1)).isoformat(),
            "used_count": 0, "max_uses": 5,
        }}), encoding="utf-8")
        with mock.patch.object(dashboard_app, "_TOKENS_FILE", tokens_file):
            resp = self.get("/?token=good")
            self.assertEqual(resp.status_code, 200)       # 로그인 창
            self.assertEqual(self.get("/dashboard").status_code, 302)
            self.assertEqual(self.get("/api/photos").status_code, 401)
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("authenticated"))

    def test_token_only_session_without_user_is_not_logged_in(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["token"] = "old"
        self.assertEqual(self.get("/api/stats").status_code, 401)
        self.assertEqual(self.get("/dashboard").status_code, 302)

    def test_login_api_stays_open(self):
        resp = self.client.post("/api/auth/login", json={"username": "", "password": ""}, environ_base=LAN)
        self.assertEqual(resp.status_code, 401)
        self.assertNotEqual(resp.get_json().get("code"), "login_required")
        me = self.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertFalse(me.get_json()["authenticated"])

    # ---- 로그인한 뒤 ----

    def test_logged_in_user_passes_the_gate(self):
        self.login_as_user()
        resp = self.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/dashboard", resp.headers["Location"])
        self.assertNotEqual(self.get("/api/does-not-exist").status_code, 401)   # 404 — 관문은 통과
        self.assertEqual(self.get("/api/auth/me").get_json()["authenticated"], True)

    # ---- 아이폰 위젯 기기 토큰 ----

    def test_device_token_opens_only_widget_reads(self):
        allowed = ["/api/office", "/api/photos?sort=weight&per_page=12", "/api/photos/5/image?size=s"]
        for path in allowed:
            with self.subTest(path=path):
                self.assertTrue(self._passes_gate(path, headers=self.bearer()))

        denied = [
            "/api/photos?sort=weight&per_page=13",          # 위젯보다 많이
            "/api/photos?sort=weight&per_page=12&page=2",   # 다음 쪽
            "/api/photos?per_page=12&show_sensitive=1",
            "/api/photos?sort=weight&per_page=12&hidden_only=1",
            "/api/photos/5/image?size=l",                   # 큰 사진
            "/api/photos/5",
            "/api/photos/5/video",
            "/api/photos/5/download",
            "/api/stats",
            "/dashboard",
        ]
        for path in denied:
            with self.subTest(path=path):
                self.assertFalse(self._passes_gate(path, headers=self.bearer()))

    def test_wrong_or_missing_device_token_is_blocked(self):
        for headers in ({}, self.bearer("wrong-token-abcdefghijk"), {"Authorization": DEVICE_TOKEN}):
            with self.subTest(headers=headers):
                self.assertFalse(self._passes_gate("/api/photos?sort=weight&per_page=12", headers=headers))

    def test_device_token_cannot_write(self):
        resp = self.client.post("/api/photos/5/like", json={}, headers=self.bearer(), environ_base=LAN)
        self.assertEqual(resp.status_code, 401)

    def test_device_token_widget_request_is_authenticated_but_not_admin(self):
        with dashboard_app.app.test_request_context("/api/photos?sort=weight&per_page=12",
                                                    headers=self.bearer(), environ_base=LAN):
            self.assertIsNone(dashboard_app._require_login())
            self.assertTrue(dashboard_app.is_authenticated())
            self.assertFalse(dashboard_app.is_admin())

    def test_phone_upload_routes_keep_their_own_bearer_check(self):
        self.assertEqual(self.get("/api/phone/ping").status_code, 401)           # phone_upload 자체 응답
        self.assertNotEqual(self.get("/api/phone/ping").get_json().get("code"), "login_required")
        self.assertEqual(self.get("/api/phone/ping", headers=self.bearer()).status_code, 200)

    def _passes_gate(self, path, headers=None):
        with dashboard_app.app.test_request_context(path, headers=headers or {}, environ_base=LAN):
            return dashboard_app._require_login() is None


if __name__ == "__main__":
    unittest.main()
