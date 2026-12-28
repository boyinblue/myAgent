#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📱 아이폰 앱 로그인 · 키워드 검색 · 민감 사진 흐림 회귀 테스트

- 로그인은 기기 토큰과 아이디·비밀번호가 모두 맞아야 하고, 비밀번호 변경·비활성·로그아웃이면 세션이 끊긴다
- 앱 세션으로 웹 대시보드나 관리자 작업이 열리지 않는다
- 검색은 로그인해야 되고, 민감 사진은 관리자에게만 흐린 그림으로 나온다. 숨김 사진은 나오지 않는다

실행: cd web-dashboard/tests && python3 -m unittest test_phone_app_login_search -v
"""

import io
import os
import time
import unittest
from unittest import mock

import test_phone_cleanup as base   # 모듈 경로(sys.path)도 여기서 잡으므로 먼저 부릅니다
import _login_helper as login
import photo_albums
import photo_index as pix
import users
from PIL import Image

LOOPBACK = {"REMOTE_ADDR": "127.0.0.1"}


class PhoneAppTest(base.PhoneCleanupTest):
    def setUp(self):
        super().setUp()
        photo_albums._cache.clear()
        folder = base.tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patch in (
            mock.patch.dict(os.environ, {"USERS_DB_PATH": str(base.Path(folder.name) / "users.db"),
                                         "DASHBOARD_ADMIN_USERNAME": "root", "DASHBOARD_ADMIN_PASSWORD": "env-secret"}),
            mock.patch.object(pix, "THUMB_DIR", base.Path(folder.name) / "thumbs"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        login.block_real_telegram(self)
        base.dashboard_app.reset_auth_login_rate_limit()
        self.addCleanup(base.dashboard_app.reset_auth_login_rate_limit)
        self.boss = users.create_user("boss", "boss-pass", role="admin")
        self.kid = users.create_user("kid", "kid-pass")

    def run_sql(self, sql, params=()):
        conn = self.db()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def sign_in(self, username, password, token=base.TOKEN, **kw):
        kw.setdefault("environ_base", LOOPBACK)
        return self.client.post("/api/phone/login", json={"username": username, "password": password},
                                headers=self.auth(token), **kw)

    def session_for(self, username, password):
        resp = self.sign_in(username, password)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["session"]

    def get(self, path, session=None, method="get", token=base.TOKEN):
        headers = self.auth(token)
        if session:
            headers["X-App-Session"] = session
        return getattr(self.client, method)(path, headers=headers)


for _name in [n for n in dir(base.PhoneCleanupTest) if n.startswith("test_")]:
    setattr(PhoneAppTest, _name, None)


class LoginTest(PhoneAppTest):
    def test_login_and_logout(self):
        for name, password, role in (("boss", "boss-pass", "admin"), ("kid", "kid-pass", "user"), ("root", "env-secret", "admin")):
            session = self.session_for(name, password)
            self.assertEqual(self.get("/api/phone/session", session).get_json()["user"]["role"], role)
            self.assertEqual(self.get("/api/phone/session", session, "delete").status_code, 200)
            login.assert_login_required(self, self.get("/api/phone/session", session))

    def test_rejected(self):
        self.assertEqual(self.sign_in("boss", "wrong").status_code, 401)
        self.assertEqual(self.sign_in("boss", "boss-pass", token="wrong-token-0123456789").status_code, 401)
        self.assertEqual(self.sign_in("boss", "boss-pass", environ_base={"REMOTE_ADDR": "192.168.0.9"}).status_code, 400)
        login.assert_login_required(self, self.get("/api/phone/session"))
        login.assert_login_required(self, self.get("/api/phone/session", "x" * 40))

    def test_lockout_is_shared_with_web_login(self):
        for _ in range(5):
            self.sign_in("kid", "wrong")
        self.assertIn(self.sign_in("kid", "kid-pass").status_code, (423, 429))

    def test_session_ends_when_account_changes(self):
        session = self.session_for("kid", "kid-pass")
        users.update_user(self.kid["id"], password="new-pass")
        login.assert_login_required(self, self.get("/api/phone/session", session))
        session = self.session_for("kid", "new-pass")
        users.update_user(self.kid["id"], is_active=False)
        login.assert_login_required(self, self.get("/api/phone/session", session))
        session = self.session_for("root", "env-secret")
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "changed"}):
            login.assert_login_required(self, self.get("/api/phone/session", session))

    def test_expiry_slides(self):
        session, ttl, now = self.session_for("kid", "kid-pass"), users.APP_SESSION_TTL_SECONDS, time.time()
        self.assertIsNotNone(users.verify_app_session(session, now=now + ttl - 60))
        self.assertIsNotNone(users.verify_app_session(session, now=now + ttl + 60))
        self.assertIsNone(users.verify_app_session(session, now=now + 3 * ttl))

    def test_session_does_not_open_the_dashboard(self):
        session = self.session_for("boss", "boss-pass")
        login.assert_login_required(self, self.get("/api/photos", session))
        login.assert_login_required(self, self.get("/api/admin/users", session))


class SearchTest(PhoneAppTest):
    def setUp(self):
        super().setUp()
        self.beach = self.add_photo("2026-07-01T10:00:00")
        self.city = self.add_photo("2026-07-02T10:00:00")
        self.secret = self.add_photo("2026-07-03T10:00:00", size=(400, 300))
        self.hidden = self.add_photo("2026-07-04T10:00:00")
        self.trashed = self.add_photo("2026-07-05T10:00:00")
        self.run_sql("UPDATE photo_files SET missing = 1 WHERE photo_id = ?", (self.trashed,))
        self.flag(self.secret, "sensitive")
        self.flag(self.hidden, "sensitive")
        self.run_sql("UPDATE photo_flags SET hidden = 1 WHERE sha256 = ?", (self.sha_of(self.hidden),))
        for pid in (self.beach, self.city, self.secret, self.hidden, self.trashed):
            self.tag(pid, "제주")
        for pid in (self.beach, self.secret):
            self.tag(pid, "바다")

    def flag(self, pid, column):
        self.run_sql(f"INSERT INTO photo_flags (sha256, {column}) VALUES (?, 1)", (self.sha_of(pid),))

    def tag(self, pid, tag):
        self.run_sql("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (self.sha_of(pid), tag))

    def search(self, session, q, **kw):
        extra = "".join(f"&{k}={v}" for k, v in kw.items())
        resp = self.get(f"/api/phone/photos/search?q={q}{extra}", session)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return [(i["id"], i["sensitive"]) for i in resp.get_json()["items"]]

    def test_needs_login(self):
        login.assert_login_required(self, self.get("/api/phone/photos/search?q=제주"))
        login.assert_login_required(self, self.get(f"/api/phone/photos/{self.secret}/blurred"))
        self.assertEqual(self.get("/api/phone/photos/search?q=x", token=None).status_code, 401)

    def test_admin_sees_sensitive_marked(self):
        session = self.session_for("boss", "boss-pass")
        self.assertEqual(self.search(session, "제주"), [(self.secret, True), (self.city, False), (self.beach, False)])
        self.assertEqual(self.search(session, "바다 제주"), [(self.secret, True), (self.beach, False)])
        self.assertEqual(self.search(session, "제주", page=2, per_page=2), [(self.beach, False)])
        self.assertEqual(self.search(session, "%20"), [])
        self.assertEqual(self.search(session, "없는말"), [])

    def test_user_never_sees_sensitive(self):
        session = self.session_for("kid", "kid-pass")
        self.assertEqual(self.search(session, "제주"), [(self.city, False), (self.beach, False)])
        self.assertEqual(self.search(session, "제주", show_sensitive=1, show_hidden=1),
                         [(self.city, False), (self.beach, False)])
        self.assertEqual(self.get(f"/api/phone/photos/{self.secret}/blurred", session).status_code, 404)

    def test_allowed_tags_apply(self):
        users.update_user(self.kid["id"], allowed_tags=["바다"])
        session = self.session_for("kid", "kid-pass")
        self.assertEqual(self.search(session, "제주"), [(self.beach, False)])
        self.assertEqual(self.get(f"/api/phone/photos/{self.city}/image", session).status_code, 404)
        self.assertEqual(self.get(f"/api/phone/photos/{self.city}/delete", session, "post").status_code, 404)

    def test_sensitive_only_blurred(self):
        # 세로 줄무늬 원본: 흐린 그림에서는 줄무늬가 사라져야 합니다
        path = self.root / f"Pictures/IMG_{self.secret:04d}.jpg"
        stripes = Image.new("L", (400, 300))
        stripes.putdata([255 if x // 4 % 2 else 0 for _ in range(300) for x in range(400)])
        stripes.convert("RGB").save(path, quality=95)
        session = self.session_for("boss", "boss-pass")
        resp = self.get(f"/api/phone/photos/{self.secret}/blurred", session)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        img = Image.open(io.BytesIO(resp.data)).convert("L")
        self.assertEqual(img.size, (480, 360))
        low, high = img.getextrema()
        self.assertLess(high - low, 60)
        for path in ("image", "image?size=l&show_sensitive=1", "raw", "video"):
            self.assertEqual(self.get(f"/api/phone/photos/{self.secret}/{path}", session).status_code, 404, path)
        self.assertEqual(self.get(f"/api/phone/photos/{self.secret}", session).status_code, 404)
        self.assertEqual(self.get(f"/api/phone/photos/{self.secret}/delete", session, "post").status_code, 404)
        self.assertEqual(self.get(f"/api/phone/photos/{self.beach}/blurred", session).status_code, 404)
        self.assertEqual(self.get(f"/api/phone/photos/{self.hidden}/blurred", session).status_code, 404)


if __name__ == "__main__":
    unittest.main()
