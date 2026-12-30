#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔐 URL 초대장(PIN 필수 + 원본 다운로드 허용) 회귀 테스트

- PIN 필수(4~6자리) · 5회 실패 15분 잠금 · IP 시도 제한
- 256비트 토큰은 URL # 뒤에만, DB 엔 저장 안 함(SHA-256 해시만)
- 만료·폐기·1회용 링크 · 로그아웃 세션 폐기
- 범위(all | tags | album | date | photos, 조합) + 항상 민감·숨김·사라진 파일 제외
- IDOR: 범위 밖·민감·숨김·없는 사진은 detail/image/video/compat/download 전부 404
- 상세 응답 화이트리스트(경로·EXIF/GPS·AI·메모·플래그 없음)
- 다운로드 허용 ON/OFF(기본 ON)
- 게스트 쿠키로 기존 대시보드 라우트 전부 404 (guest 화이트리스트만 허용)
- 로그인 세션과 분리된 쿠키(myagent_guest) · /guest → /i 리다이렉트
- external_access 알림 오탐 방지(g.guest)
- Cache-Control: no-store

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_guest_invite.py' -v
"""

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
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
import external_access as ea  # noqa: E402
import guest_share  # noqa: E402
import photo_albums  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

EXTERNAL_IP = "203.0.113.10"


def _make_jpeg(path, size=(64, 48)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (120, 160, 200)).save(path, "JPEG")


class GuestTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.media_root = self.root / "SSD"
        (self.media_root / "2026-12").mkdir(parents=True)
        self.guest_db = self.root / "guest_shares.db"
        self.users_db = self.root / "users.db"
        self.thumbs_root = self.root / "thumbs"
        self.thumbs_root.mkdir()
        self.compat_root = self.root / "compat"
        self.compat_root.mkdir()
        self.ea_cfg = self.root / "config.json"
        self.ea_cfg.write_text(json.dumps({
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1"}, "log_level": "INFO",
        }), encoding="utf-8")

        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='photo_albums'").fetchone() is None:
            conn.executescript(photo_albums.SCHEMA)
        conn.commit()
        conn.close()

        self.cfg = {
            "db_path": self.db_path,
            "media": [{"name": "SSD", "path": str(self.media_root), "allow_root_filesystem": True}],
            "extensions": set(),
        }
        p = mock.patch.object(pix, "load_config", side_effect=lambda: dict(self.cfg))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "THUMB_DIR", self.thumbs_root)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "VIDEO_COMPAT_DIR", self.compat_root)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(ea, "CONFIG_PATH", self.ea_cfg)
        p.start()
        self.addCleanup(p.stop)

        env = mock.patch.dict(os.environ, {
            "GUEST_SHARES_DB_PATH": str(self.guest_db),
            "USERS_DB_PATH": str(self.users_db),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
            "DASHBOARD_LOCAL_MODE": "0",
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
        })
        env.start()
        self.addCleanup(env.stop)

        guest_share.reset_schema_cache()
        guest_share.reset_redeem_rate_limit()
        with guest_share._compat_lock:
            guest_share._compat_triggers.clear()
        photos._mount_cache.clear()
        photos._compat_jobs.clear()
        ea.clear_pending()
        self.addCleanup(ea.clear_pending)
        self.addCleanup(guest_share.reset_schema_cache)
        self.addCleanup(guest_share.reset_redeem_rate_limit)

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self._n = 0

    # ---- helpers

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["role"] = "admin"
            else:
                sess.pop("admin_authenticated", None)
                sess["role"] = "user"

    def add_photo(self, *, taken_at="2026-12-10T09:00:00", tags=(), sensitive=False, hidden=False,
                  media_type="image", missing=False, make_file=True, user_title=None, note=None,
                  system_tags=()):
        self._n += 1
        sha = hashlib.sha256(f"guest-photo-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, mime_type, taken_at, width, height, "
                "first_indexed_at) VALUES (?, 1000, 'JPEG', ?, ?, ?, 1200, 800, ?)",
                (sha, media_type, "video/mp4" if media_type == "video" else "image/jpeg",
                 taken_at, pix.now_iso())).lastrowid
            ext = "mp4" if media_type == "video" else "jpg"
            rel = f"2026-12/{'VID' if media_type == 'video' else 'IMG'}_{pid}.{ext}"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel, rel.rsplit("/", 1)[-1], 1 if missing else 0))
            for t in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, t))
            for t in system_tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'system')", (sha, t))
            if make_file and not missing:
                target = self.media_root / rel
                if media_type == "video":
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
                else:
                    _make_jpeg(target)
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            if user_title is not None or note is not None:
                conn.execute("INSERT INTO photo_flags (sha256, user_title, note) VALUES (?, ?, ?) "
                             "ON CONFLICT(sha256) DO UPDATE SET user_title=excluded.user_title, note=excluded.note",
                             (sha, user_title, note))
            conn.commit()
            return pid, sha
        finally:
            conn.close()

    def add_album(self, title, tags):
        conn = pix.connect(self.db_path)
        try:
            cur = conn.execute("INSERT INTO photo_albums (title, tags_json, created_at) VALUES (?, ?, ?)",
                               (title, json.dumps(tags, ensure_ascii=False), pix.now_iso()))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def create_invite(self, client=None, **overrides):
        body = {"label": "세진 가족 초대", "scope": {"type": "all"}, "expires_days": 7,
                "pin": "1234", "allow_download": True}
        body.update(overrides)
        resp = (client or self.client).post("/api/admin/invites", json=body)
        return resp, (resp.get_json(silent=True) or {})

    def new_guest_client(self):
        return dashboard_app.app.test_client()

    def redeem(self, gclient, token, pin="1234", **kw):
        return gclient.post("/api/guest/redeem", json={"token": token, "pin": pin}, **kw)

    def invite_and_redeem(self, **overrides):
        resp, data = self.create_invite(**overrides)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        token = data["url"].split("#", 1)[1]
        gclient = self.new_guest_client()
        r = self.redeem(gclient, token, pin=str(overrides.get("pin", "1234")))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:300])
        return gclient, data

    def db(self):
        conn = sqlite3.connect(str(self.guest_db))
        conn.row_factory = sqlite3.Row
        return conn


class GuestAdminValidationTest(GuestTestBase):
    def setUp(self):
        super().setUp()
        self.make_admin(True)

    def test_pin_is_required_and_must_be_4_to_6_digits(self):
        for bad in (None, "", "   ", "123", "1234567", "abcd", "12ab", 12):
            with self.subTest(pin=bad):
                body = {"label": "x", "scope": {"type": "all"}, "expires_days": 7}
                if bad is not None:
                    body["pin"] = bad
                resp = self.client.post("/api/admin/invites", json=body)
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
        for good in ("1234", "12345", "123456"):
            with self.subTest(pin=good):
                resp, data = self.create_invite(pin=good)
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
                self.assertTrue(data["success"])
                self.assertTrue(data["invite"]["pin_set"])

    def test_url_returned_once_and_only_hash_stored(self):
        resp, data = self.create_invite()
        self.assertEqual(resp.status_code, 200)
        url = data["url"]
        self.assertIn("/i#", url)
        token = url.split("#", 1)[1]
        self.assertGreaterEqual(len(token), 40)
        # DB 에는 해시만 — 토큰 원문·PIN 원문이 저장되지 않습니다
        raw_db = self.guest_db.read_bytes()
        self.assertNotIn(token.encode(), raw_db)
        conn = self.db()
        try:
            inv = conn.execute("SELECT * FROM guest_invites WHERE id = ?", (data["id"],)).fetchone()
            self.assertEqual(inv["token_hash"], hashlib.sha256(token.encode()).hexdigest())
            self.assertNotEqual(inv["pin_hash"], "1234")
            self.assertTrue(inv["pin_hash"])
        finally:
            conn.close()
        # 목록 응답에는 URL·토큰이 없습니다
        lst = self.client.get("/api/admin/invites").get_json()
        blob = json.dumps(lst, ensure_ascii=False)
        self.assertNotIn(token, blob)
        self.assertNotIn("url", lst["invites"][0])

    def test_defaults_allow_download_on_and_7_days(self):
        before = time.time()
        resp = self.client.post("/api/admin/invites", json={"label": "기본값", "scope": {"type": "all"}, "pin": "4321"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        inv = resp.get_json()["invite"]
        self.assertTrue(inv["allow_download"])
        self.assertAlmostEqual(inv["expires_at"], before + 7 * 86400, delta=60)

    def test_expires_days_bounds(self):
        for bad in (0, 31, -1, "abc", None):
            if bad is None:
                continue
            resp, _ = self.create_invite(expires_days=bad)
            self.assertEqual(resp.status_code, 400, f"days={bad}")
        resp, _ = self.create_invite(expires_days=30)
        self.assertEqual(resp.status_code, 200)

    def test_scope_validation_and_combination(self):
        bad_cases = [
            {"type": "tags", "tags": []},
            {"type": "tags"},
            {"type": "date", "from": "2026-13-01"},
            {"type": "date", "from": "2026-12-31", "to": "2026-12-01"},
            {"type": "date"},
            {"type": "album", "album_id": 99999},
            {"type": "album"},
            {"type": "photos", "ids": [999999]},
            {"type": "photos", "ids": []},
            {"type": "bogus"},
        ]
        for scope in bad_cases:
            with self.subTest(scope=scope):
                resp, _ = self.create_invite(scope=scope)
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
        p1, _ = self.add_photo(tags=["가족"])
        p_sens, _ = self.add_photo(tags=["가족"], sensitive=True)
        album_id = self.add_album("제주", ["제주"])
        good = [
            {"type": "all"},
            {"type": "tags", "tags": ["가족", "제주"]},
            {"type": "album", "album_id": album_id},
            {"type": "date", "from": "2026-12-01", "to": "2026-12-31"},
            {"type": "photos", "ids": [p1]},
            {"type": "tags", "tags": ["가족"], "from": "2026-12-01", "to": "2026-12-31"},   # 조합
        ]
        for scope in good:
            with self.subTest(scope=scope):
                resp, data = self.create_invite(scope=scope)
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        resp, data = self.create_invite(scope=good[-1])
        self.assertEqual(data["invite"]["scope_type"], "tags+date")
        self.assertEqual(data["invite"]["photo_count"], 1)

    def test_admin_api_requires_admin(self):
        self.make_admin(False)
        resp, _ = self.create_invite()
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(self.client.get("/api/admin/invites").status_code, 403)
        # 로그인 안 한 요청 → 로그인 필요(401)
        anon = self.new_guest_client()
        self.assertEqual(anon.get("/api/admin/invites").status_code, 401)
        # 게스트 쿠키 → 404 (관리자 API 존재도 노출하지 않음)
        self.make_admin(True)
        gclient, _ = self.invite_and_redeem()
        self.assertEqual(gclient.get("/api/admin/invites").status_code, 404)
        self.assertEqual(gclient.post("/api/admin/invites", json={"pin": "1234"}).status_code, 404)


class GuestRedeemTest(GuestTestBase):
    def setUp(self):
        super().setUp()
        self.make_admin(True)
        resp, data = self.create_invite()
        self.assertEqual(resp.status_code, 200)
        self.invite_id = data["id"]
        self.token = data["url"].split("#", 1)[1]
        self.make_admin(False)

    def test_redeem_pin_required_and_sets_cookie(self):
        gclient = self.new_guest_client()
        # PIN 없음
        resp = gclient.post("/api/guest/redeem", json={"token": self.token})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["code"], "pin_required")
        # 틀린 PIN
        resp = self.redeem(gclient, self.token, pin="0000")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()["code"], "pin_invalid")
        self.assertEqual(resp.get_json()["remaining_attempts"], 4)
        # 맞는 PIN
        resp = self.redeem(gclient, self.token, pin="1234")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(resp.get_json()["success"])
        set_cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("myagent_guest=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        sess = gclient.get("/api/guest/session")
        self.assertEqual(sess.status_code, 200)
        data = sess.get_json()
        self.assertEqual(data["label"], "세진 가족 초대")
        self.assertTrue(data["allow_download"])
        self.assertEqual(sess.headers.get("Cache-Control"), "no-store")
        page = gclient.get("/guest")
        self.assertEqual(page.status_code, 200)
        self.assertIn("guest.js", page.get_data(as_text=True))

    def test_pin_lockout_after_5_failures_for_15_minutes(self):
        gclient = self.new_guest_client()
        for i in range(4):
            resp = self.redeem(gclient, self.token, pin="0000")
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.get_json()["remaining_attempts"], 4 - i)
        resp = self.redeem(gclient, self.token, pin="0000")
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.get_json()["code"], "pin_locked")
        self.assertGreater(resp.get_json()["retry_after"], 800)
        # 잠긴 동안에는 맞는 PIN 도 거부
        resp = self.redeem(gclient, self.token, pin="1234")
        self.assertEqual(resp.status_code, 429)
        conn = self.db()
        try:
            inv = conn.execute("SELECT pin_locked_until FROM guest_invites WHERE id = ?", (self.invite_id,)).fetchone()
            self.assertGreater(inv["pin_locked_until"], time.time() + 600)
            # 잠금이 풀린 뒤에는 다시 열립니다
            conn.execute("UPDATE guest_invites SET pin_locked_until = ? WHERE id = ?", (time.time() - 1, self.invite_id))
            conn.commit()
        finally:
            conn.close()
        guest_share.reset_redeem_rate_limit()
        resp = self.redeem(gclient, self.token, pin="1234")
        self.assertEqual(resp.status_code, 200)

    def test_bad_token_is_generic_404(self):
        gclient = self.new_guest_client()
        resp = self.redeem(gclient, "x" * 43, pin="1234")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["code"], "invite_invalid")
        resp2 = self.redeem(gclient, "y" * 43, pin="1234")
        self.assertEqual(resp2.get_json(), resp.get_json())
        self.assertEqual(gclient.get("/api/guest/session").status_code, 401)

    def test_expired_and_revoked_invites_reject_redeem(self):
        conn = self.db()
        try:
            conn.execute("UPDATE guest_invites SET expires_at = ? WHERE id = ?", (time.time() - 5, self.invite_id))
            conn.commit()
        finally:
            conn.close()
        g1 = self.new_guest_client()
        self.assertEqual(self.redeem(g1, self.token).status_code, 404)
        # 새 초대 → 폐기
        self.make_admin(True)
        _, d2 = self.create_invite(label="폐기용")
        tok2 = d2["url"].split("#", 1)[1]
        r = self.client.post(f"/api/admin/invites/{d2['id']}/revoke")
        self.assertEqual(r.status_code, 200)
        self.make_admin(False)
        g2 = self.new_guest_client()
        self.assertEqual(self.redeem(g2, tok2).status_code, 404)

    def test_redeem_rate_limit_by_ip(self):
        gclient = self.new_guest_client()
        last = None
        for i in range(10):
            last = self.redeem(gclient, f"bad-token-{i:0>34}", pin="1234")
        self.assertEqual(last.status_code, 429)
        # 이후엔 맞는 토큰·PIN 도 잠시 막힘
        resp = self.redeem(gclient, self.token, pin="1234")
        self.assertEqual(resp.status_code, 429)

    def test_one_time_link(self):
        self.make_admin(True)
        _, d = self.create_invite(max_sessions=1)
        tok = d["url"].split("#", 1)[1]
        self.make_admin(False)
        g1 = self.new_guest_client()
        self.assertEqual(self.redeem(g1, tok).status_code, 200)
        g2 = self.new_guest_client()
        self.assertEqual(self.redeem(g2, tok).status_code, 404)
        # 세션을 폐기해도 1회용 슬롯은 돌아오지 않습니다 (session_count 누적)
        g1.post("/api/guest/logout")
        g3 = self.new_guest_client()
        self.assertEqual(self.redeem(g3, tok).status_code, 404)

    def test_logout_revokes_session_and_deletes_cookie(self):
        gclient = self.new_guest_client()
        self.assertEqual(self.redeem(gclient, self.token).status_code, 200)
        cookie_value = gclient.get_cookie("myagent_guest").value
        resp = gclient.post("/api/guest/logout")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(gclient.get("/api/guest/session").status_code, 401)
        # 쿠키 값을 다시 들고 와도 세션은 폐기됨
        replay = self.new_guest_client()
        replay.set_cookie("myagent_guest", cookie_value)
        self.assertEqual(replay.get("/api/guest/session").status_code, 401)
        self.assertEqual(replay.get("/api/guest/photos").status_code, 401)

    def test_revoke_kills_active_session_immediately(self):
        gclient = self.new_guest_client()
        self.assertEqual(self.redeem(gclient, self.token).status_code, 200)
        self.assertEqual(gclient.get("/api/guest/session").status_code, 200)
        self.make_admin(True)
        r = self.client.post(f"/api/admin/invites/{self.invite_id}/revoke")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["invite"]["status"], "revoked")
        self.make_admin(False)
        self.assertEqual(gclient.get("/api/guest/session").status_code, 401)
        self.assertEqual(gclient.get("/api/guest/photos").status_code, 401)
        page = gclient.get("/guest")
        self.assertEqual(page.status_code, 302)
        self.assertTrue(page.headers["Location"].endswith("/i"))

    def test_patch_extend_download_pin_label(self):
        self.make_admin(True)
        gclient = self.new_guest_client()
        self.assertEqual(self.redeem(gclient, self.token).status_code, 200)
        before = self.db().execute("SELECT expires_at FROM guest_invites WHERE id = ?", (self.invite_id,)).fetchone()[0]
        r = self.client.patch(f"/api/admin/invites/{self.invite_id}", json={"expires_days": 5})
        self.assertEqual(r.status_code, 200)
        after = r.get_json()["invite"]["expires_at"]
        self.assertAlmostEqual(after, before + 5 * 86400, delta=60)
        r = self.client.patch(f"/api/admin/invites/{self.invite_id}", json={"allow_download": False, "label": "새 제목"})
        inv = r.get_json()["invite"]
        self.assertFalse(inv["allow_download"])
        self.assertEqual(inv["label"], "새 제목")
        r = self.client.patch(f"/api/admin/invites/{self.invite_id}", json={"pin": "567890"})
        self.assertEqual(r.status_code, 200)
        g2 = self.new_guest_client()
        self.assertEqual(self.redeem(g2, self.token, pin="1234").status_code, 401)
        self.assertEqual(self.redeem(g2, self.token, pin="567890").status_code, 200)
        # 폐기 뒤에는 연장 불가
        self.client.post(f"/api/admin/invites/{self.invite_id}/revoke")
        r = self.client.patch(f"/api/admin/invites/{self.invite_id}", json={"expires_days": 3})
        self.assertEqual(r.status_code, 409)

    def test_delete_keeps_access_log(self):
        gclient = self.new_guest_client()
        self.assertEqual(self.redeem(gclient, self.token).status_code, 200)
        self.make_admin(True)
        r = self.client.delete(f"/api/admin/invites/{self.invite_id}")
        self.assertEqual(r.status_code, 200)
        conn = self.db()
        try:
            self.assertIsNone(conn.execute("SELECT 1 FROM guest_invites WHERE id = ?", (self.invite_id,)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM guest_access_log WHERE invite_id = ?",
                                              (self.invite_id,)).fetchone())
        finally:
            conn.close()
        self.assertEqual(gclient.get("/api/guest/session").status_code, 401)

    def test_logs_endpoint_and_url_https(self):
        self.make_admin(True)
        r = self.client.post("/api/admin/invites",
                             json={"label": "https 확인", "scope": {"type": "all"}, "pin": "1234"})
        self.assertEqual(r.status_code, 200)
        url = r.get_json()["url"]
        self.assertTrue(url.endswith("/i#" + url.split("#", 1)[1]), url)
        # Apache(HTTPS) 뒤에서는 X-Forwarded-Proto·Host 로 https URL 을 만듭니다
        with dashboard_app.app.test_request_context(
                "/api/admin/invites", headers={"X-Forwarded-Proto": "https", "Host": "boyinblue.duckdns.org"}):
            self.assertEqual(guest_share._invite_url("tok123"), "https://boyinblue.duckdns.org/i#tok123")
        gclient = self.new_guest_client()
        tok = url.split("#", 1)[1]
        self.assertEqual(self.redeem(gclient, tok).status_code, 200)
        gclient.get("/api/guest/photos")
        invite_id = r.get_json()["id"]
        logs = self.client.get(f"/api/admin/invites/{invite_id}/logs").get_json()["logs"]
        actions = [row["action"] for row in logs]
        self.assertIn("redeem", actions)
        self.assertIn("list", actions)


class GuestScopeAndIdorTest(GuestTestBase):
    def setUp(self):
        super().setUp()
        self.p_fam, self.sha_fam = self.add_photo(taken_at="2026-12-01T09:00:00", tags=["가족"])
        self.p_fam_jeju, _ = self.add_photo(taken_at="2026-12-15T09:00:00", tags=["가족", "제주"])
        self.p_jeju, _ = self.add_photo(taken_at="2027-01-05T09:00:00", tags=["제주"])
        self.p_none, _ = self.add_photo(taken_at="2026-12-20T09:00:00")
        self.p_sens, _ = self.add_photo(taken_at="2026-12-05T09:00:00", tags=["가족"], sensitive=True)
        self.p_hidden, _ = self.add_photo(taken_at="2026-12-06T09:00:00", tags=["가족"], hidden=True)
        self.p_missing, _ = self.add_photo(taken_at="2026-12-07T09:00:00", tags=["가족"], missing=True)
        self.p_video, self.sha_video = self.add_photo(taken_at="2026-12-02T09:00:00", tags=["가족"],
                                                      media_type="video")
        self.p_case, _ = self.add_photo(taken_at="2026-12-03T09:00:00", tags=["Family"])
        self.album_id = self.add_album("제주 여행", ["제주"])
        self.make_admin(True)

    def list_ids(self, gclient, query=""):
        resp = gclient.get("/api/guest/photos?per_page=100" + query)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return {it["id"] for it in resp.get_json()["items"]}, resp.get_json()

    def test_all_scope_excludes_sensitive_hidden_missing(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        ids, data = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam, self.p_fam_jeju, self.p_jeju, self.p_none, self.p_video, self.p_case})
        self.assertEqual(data["total"], 6)
        item = data["items"][0]
        self.assertEqual(set(item.keys()),
                         {"id", "taken_at", "width", "height", "media_type", "duration", "rotation"})
        # 민감·숨김 사진은 단건도 404
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_sens}").status_code, 404)
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_hidden}").status_code, 404)
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_missing}").status_code, 404)

    def test_tags_scope(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "tags", "tags": ["가족"]})
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam, self.p_fam_jeju, self.p_video})

    def test_tags_scope_case_insensitive(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "tags", "tags": ["family"]})
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_case})

    def test_date_scope(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "date", "from": "2026-12-01", "to": "2026-12-31"})
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam, self.p_fam_jeju, self.p_none, self.p_video, self.p_case})

    def test_album_scope(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "album", "album_id": self.album_id})
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam_jeju, self.p_jeju})

    def test_photos_scope_is_snapshot(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "photos", "ids": [self.p_fam, self.p_jeju]})
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam, self.p_jeju})
        # 나중에 같은 태그로 들어온 사진은 스냅샷에 없습니다
        self.add_photo(taken_at="2026-12-11T09:00:00", tags=["가족"])
        ids2, _ = self.list_ids(gclient)
        self.assertEqual(ids2, {self.p_fam, self.p_jeju})

    def test_combination_tags_and_date(self):
        gclient, _ = self.invite_and_redeem(scope=[{"type": "tags", "tags": ["가족"]},
                                                    {"type": "date", "from": "2026-12-10", "to": "2026-12-31"}])
        ids, _ = self.list_ids(gclient)
        self.assertEqual(ids, {self.p_fam_jeju})

    def test_idor_out_of_scope_and_sensitive_every_endpoint_404(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "photos", "ids": [self.p_fam, self.p_video]})
        targets = [self.p_none, self.p_jeju, self.p_sens, self.p_hidden, self.p_missing, 999999]
        suffixes = ["", "/image?size=s", "/image?size=l", "/video", "/video/compat/status", "/video/compat",
                    "/download"]
        for pid in targets:
            for suffix in suffixes:
                with self.subTest(pid=pid, suffix=suffix):
                    resp = gclient.get(f"/api/guest/photos/{pid}{suffix}")
                    self.assertEqual(resp.status_code, 404, f"{pid}{suffix} -> {resp.status_code}")
        # 범위 안 사진은 열립니다
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_fam}").status_code, 200)
        # 범위 밖 동영상(같은 태그라도 이 초대엔 없음)은 404
        other_video, _ = self.add_photo(taken_at="2026-12-02T09:00:00", tags=["가족"], media_type="video")
        self.assertEqual(gclient.get(f"/api/guest/photos/{other_video}/video").status_code, 404)
        # 거부는 guest_access_log 에 denied 로 남습니다
        conn = self.db()
        try:
            denied = conn.execute("SELECT COUNT(*) FROM guest_access_log WHERE action LIKE 'denied:%'").fetchone()[0]
            self.assertGreater(denied, 0)
        finally:
            conn.close()

    def test_negative_and_random_ids_404(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        for url in ("/api/guest/photos/-1", "/api/guest/photos/0", "/api/guest/photos/abc",
                    "/api/guest/photos/999999999/image"):
            with self.subTest(url=url):
                self.assertIn(gclient.get(url).status_code, (404, 400))

    def test_detail_whitelist_removes_private_fields(self):
        self.p_title, _ = self.add_photo(taken_at="2026-12-12T09:00:00", tags=["가족"],
                                         user_title="제주 바다", note="집 주소 메모", system_tags=["파일손상"])
        conn = pix.connect(self.db_path)
        try:
            sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (self.p_title,)).fetchone()[0]
            conn.execute("UPDATE photos SET exif_json = ?, gps_latitude = 37.1, gps_longitude = 127.0, phash = 'x' "
                         "WHERE id = ?", (json.dumps({"GPSLatitude": 37.1}), self.p_title))
            conn.execute("INSERT INTO photo_ai (sha256, caption) VALUES (?, 'AI 설명')", (sha,)) \
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='photo_ai'").fetchone() \
                else None
            conn.commit()
        finally:
            conn.close()
        gclient, _ = self.invite_and_redeem(scope={"type": "tags", "tags": ["가족"]})
        resp = gclient.get(f"/api/guest/photos/{self.p_title}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(set(data.keys()),
                         {"id", "taken_at", "width", "height", "media_type", "duration", "rotation",
                          "title", "tags", "allow_download"})
        self.assertEqual(data["title"], "제주 바다")
        self.assertEqual(data["tags"], ["가족"])     # 시스템 태그(파일손상)는 빠집니다
        blob = resp.get_data(as_text=True)
        for forbidden in ("exif", "GPS", "path", "files", "photo_ai", "집 주소 메모", "sensitive", "hidden",
                          "37.1", "SSD:", "2026-12/"):
            self.assertNotIn(forbidden, blob, forbidden)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    def test_list_ignores_free_filter_parameters(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        base_ids, base = self.list_ids(gclient)
        resp = gclient.get("/api/guest/photos?per_page=100&tag=제주&has=sensitive&show_sensitive=1&hidden_only=1&q=bogus&from=2027-01-01")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual({it["id"] for it in data["items"]}, base_ids)
        self.assertEqual(data["total"], base["total"])

    def test_pagination_and_sort(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        r1 = gclient.get("/api/guest/photos?page=1&per_page=2&sort=taken_desc").get_json()
        self.assertEqual(len(r1["items"]), 2)
        self.assertTrue(r1["has_more"])
        self.assertEqual(r1["items"][0]["id"], self.p_jeju)          # 2027-01-05 가장 최근
        self.assertEqual(r1["items"][1]["id"], self.p_none)          # 2026-12-20
        r_asc = gclient.get("/api/guest/photos?page=1&per_page=100&sort=taken_asc").get_json()
        self.assertEqual(r_asc["items"][0]["id"], self.p_fam)        # 2026-12-01 가장 오래된
        # 잘못된 sort 는 기본값(taken_desc), per_page 는 최대 100 으로 제한
        r_bad = gclient.get("/api/guest/photos?sort=bogus&per_page=999").get_json()
        self.assertEqual(r_bad["sort"], "taken_desc")
        self.assertEqual(r_bad["per_page"], 100)
        self.assertEqual(r_bad["items"][0]["id"], self.p_jeju)
        # 마지막 페이지
        total = r_bad["total"]
        r_last = gclient.get(f"/api/guest/photos?page={total}&per_page=1&sort=taken_desc").get_json()
        self.assertFalse(r_last["has_more"])

    def test_download_toggle(self):
        gclient, data = self.invite_and_redeem(scope={"type": "all"}, allow_download=True)
        resp = gclient.get(f"/api/guest/photos/{self.p_fam}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertEqual(len(resp.data), (self.media_root / f"2026-12/IMG_{self.p_fam}.jpg").stat().st_size)
        resp.close()
        # 범위 밖 사진 다운로드 404
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_sens}/download").status_code, 404)

        self.make_admin(True)
        r = self.client.patch(f"/api/admin/invites/{data['id']}", json={"allow_download": False})
        self.assertEqual(r.status_code, 200)
        self.make_admin(False)
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_fam}/download").status_code, 404)
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_video}/download").status_code, 404)
        det = gclient.get(f"/api/guest/photos/{self.p_fam}").get_json()
        self.assertFalse(det["allow_download"])
        self.assertFalse(gclient.get("/api/guest/session").get_json()["allow_download"])

        self.make_admin(True)
        self.client.patch(f"/api/admin/invites/{data['id']}", json={"allow_download": True})
        self.make_admin(False)
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_fam}/download").status_code, 200)

    def test_image_thumbnail_cache_and_generation(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        # 미리 만들어 둔 작은 썸네일 캐시가 있으면 그대로 보냅니다
        sha = self.sha_fam
        cache = pix.thumb_path(sha, "s", 0, "")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"CACHED-THUMB-BYTES")
        resp = gclient.get(f"/api/guest/photos/{self.p_fam}/image?size=s")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"CACHED-THUMB-BYTES")
        self.assertEqual(resp.mimetype, "image/jpeg")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        # 큰 미리보기(size=l)는 원본에서 새로 만듭니다 (임시 썸네일 디렉터리)
        resp_l = gclient.get(f"/api/guest/photos/{self.p_fam}/image?size=l")
        self.assertEqual(resp_l.status_code, 200)
        self.assertEqual(resp_l.mimetype, "image/jpeg")
        self.assertEqual(resp_l.headers.get("Cache-Control"), "no-store")
        self.assertTrue(pix.thumb_path(sha, "l", 0, "").exists())
        resp_l.close()
        # 허용 크기 밖(size=evil)은 s 로 대체
        resp_bad = gclient.get(f"/api/guest/photos/{self.p_fam}/image?size=evil")
        self.assertEqual(resp_bad.status_code, 200)
        # 범위 밖(민감) 이미지 404
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_sens}/image?size=s").status_code, 404)

    def test_video_range_and_compat_fallback(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        resp = gclient.get(f"/api/guest/photos/{self.p_video}/video", headers={"Range": "bytes=0-9"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(len(resp.data), 10)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertEqual(resp.mimetype, "video/mp4")
        resp.close()
        # 이미지에 /video 요청 → 404
        self.assertEqual(gclient.get(f"/api/guest/photos/{self.p_fam}/video").status_code, 404)
        # compat 변환본이 있으면 재생·상태 ready
        cpath = pix.compat_path(self.sha_video)
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_bytes(b"COMPAT-MP4-BYTES")
        st = gclient.get(f"/api/guest/photos/{self.p_video}/video/compat/status")
        self.assertEqual(st.status_code, 200)
        self.assertTrue(st.get_json()["ready"])
        comp = gclient.get(f"/api/guest/photos/{self.p_video}/video/compat", headers={"Range": "bytes=0-5"})
        self.assertEqual(comp.status_code, 206)
        self.assertEqual(comp.data, b"COMPAT")
        self.assertEqual(comp.headers.get("Cache-Control"), "no-store")
        comp.close()

    def test_video_without_source_media_404(self):
        pid, sha = self.add_photo(taken_at="2026-12-04T09:00:00", tags=["가족"], media_type="video")
        # 파일을 지우면(LIVE_FILE_SQL 은 살아 있지만 원본이 없음) 404
        (self.media_root / f"2026-12/VID_{pid}.mp4").unlink()
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        self.assertEqual(gclient.get(f"/api/guest/photos/{pid}/video").status_code, 404)

    def test_no_store_on_every_guest_response(self):
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        for url in ("/api/guest/session", "/api/guest/photos", f"/api/guest/photos/{self.p_fam}",
                    f"/api/guest/photos/{self.p_fam}/image?size=s"):
            resp = gclient.get(url)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store", url)
            resp.close()
        for url in ("/i", "/guest"):
            resp = gclient.get(url)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store", url)
            resp.close()


class GuestRouteBlockTest(GuestTestBase):
    def _guest_client(self):
        self.make_admin(True)
        gclient, _ = self.invite_and_redeem(scope={"type": "all"})
        self.make_admin(False)
        return gclient

    def test_guest_cookie_gets_404_on_dashboard_routes(self):
        gclient = self._guest_client()
        explicit = [
            "/dashboard", "/", "/api/auth/me", "/api/auth/login", "/api/photos", "/api/photos/1",
            "/api/photos/1/image", "/api/photos/1/download", "/api/photos/albums", "/api/photos/facets",
            "/api/admin/users", "/api/admin/invites", "/api/admin/status", "/api/admin/notifications",
            "/api/posts", "/api/mails", "/api/office", "/api/health", "/api/stats", "/api/chat",
            "/homepage", "/api/phone/session", "/api/faces/groups", "/api/backup", "/api/voc",
            "/static/theme.css", "/static/theme.js", "/static/backup.js",
        ]
        for path in explicit:
            with self.subTest(path=path):
                resp = gclient.get(path)
                self.assertEqual(resp.status_code, 404, f"{path} -> {resp.status_code}")

    def test_every_non_guest_route_is_404_for_guest_cookie(self):
        """기존 라우트(게스트 화이트리스트 밖 GET 전부)가 게스트 쿠키로 404 인지 전수 확인."""
        gclient = self._guest_client()
        adapter = dashboard_app.app.url_map.bind("localhost")
        checked = 0
        for rule in dashboard_app.app.url_map.iter_rules():
            if rule.endpoint == "static" or rule.endpoint.startswith("guest_share."):
                continue
            methods = rule.methods or set()
            if "GET" in methods:
                method = "GET"
            elif "POST" in methods:
                method = "POST"
            else:
                continue
            values = {}
            ok = True
            for arg in rule.arguments:
                arg_obj = None
                try:
                    arg_obj = rule._converters.get(arg)
                except AttributeError:
                    arg_obj = None
                name = type(arg_obj).__name__.lower() if arg_obj is not None else ""
                if "any" in name:
                    items = list(getattr(arg_obj, "items", None) or [])
                    values[arg] = sorted(items)[0] if items else "x"
                elif "int" in name:
                    values[arg] = 1
                elif "float" in name:
                    values[arg] = 1.0
                elif "path" in name:
                    values[arg] = "x"
                elif "uuid" in name:
                    values[arg] = "00000000-0000-0000-0000-000000000000"
                else:
                    values[arg] = "x"
            try:
                url = adapter.build(rule.endpoint, values)
            except Exception:
                ok = False
            if not ok:
                continue
            with self.subTest(url=url, endpoint=rule.endpoint, method=method):
                resp = gclient.open(url, method=method)
                self.assertEqual(resp.status_code, 404, f"{method} {url} ({rule.endpoint}) -> {resp.status_code}")
            checked += 1
        self.assertGreaterEqual(checked, 250, f"검사한 라우트 수가 너무 적습니다: {checked}")

    def test_guest_whitelist_paths_still_work(self):
        gclient = self._guest_client()
        self.assertEqual(gclient.get("/guest").status_code, 200)
        self.assertEqual(gclient.get("/static/guest.css").status_code, 200)
        self.assertEqual(gclient.get("/static/guest.js").status_code, 200)
        self.assertEqual(gclient.get("/i").status_code, 200)
        self.assertEqual(gclient.get("/api/guest/session").status_code, 200)

    def test_guest_routes_without_cookie(self):
        anon = self.new_guest_client()
        r = anon.get("/guest")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/i"))
        for path in ("/api/guest/session", "/api/guest/photos", "/api/guest/photos/1"):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 401, path)
            self.assertEqual(resp.get_json()["code"], "guest_required")
        self.assertEqual(anon.post("/api/guest/logout").status_code, 401)
        # 공개 경로는 그대로
        self.assertEqual(anon.get("/i").status_code, 200)
        self.assertEqual(anon.get("/").status_code, 200)
        self.assertEqual(anon.get("/dashboard").status_code, 302)   # 로그인 화면으로

    def test_invalid_or_expired_guest_cookie(self):
        gclient = self.new_guest_client()
        gclient.set_cookie("myagent_guest", "a" * 43)
        r = gclient.get("/guest")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/i"))
        r = gclient.get("/api/guest/session")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json()["code"], "guest_required")
        # 쿠키가 만료되면(세션 expires_at 경과) 같은 쿠키가 무효가 됩니다
        self.make_admin(True)
        gc, data = self.invite_and_redeem()
        self.make_admin(False)
        token_hash = hashlib.sha256(gc.get_cookie("myagent_guest").value.encode()).hexdigest()
        conn = self.db()
        try:
            conn.execute("UPDATE guest_sessions SET expires_at = ? WHERE token_hash = ?",
                         (time.time() - 5, token_hash))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(gc.get("/api/guest/session").status_code, 401)
        self.assertEqual(gc.get("/guest").status_code, 302)

    def test_admin_session_survives_and_is_separate_from_guest_cookie(self):
        # 같은 브라우저(클라이언트)에서 관리자 로그인 + 게스트 쿠키: 게스트 쿠키가 있으면 대시보드는 404(게스트 격리)
        self.make_admin(True)
        gclient, data = self.invite_and_redeem()   # self.client 로 관리자 세션 유지한 채 게스트로도 로그인
        token = data["url"].split("#", 1)[1]
        r = self.redeem(self.client, token)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get("/dashboard").status_code, 404)
        self.assertEqual(self.client.get("/api/admin/invites").status_code, 404)
        # 게스트 '나가기'로 게스트 쿠키만 지우면 관리자 로그인 세션은 그대로 살아 있습니다
        self.assertEqual(self.client.post("/api/guest/logout").status_code, 200)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/invites").status_code, 200)
        # 다른 클라이언트의 게스트 활동은 관리자 세션과 무관
        other = self.new_guest_client()
        self.assertEqual(self.redeem(other, token).status_code, 200)
        self.assertEqual(self.client.get("/api/admin/invites").status_code, 200)


class GuestExternalAccessTest(GuestTestBase):
    def setUp(self):
        super().setUp()
        self.ea_cfg.write_text(json.dumps({
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1"}, "log_level": "INFO",
            ea.SECTION: {"enabled": True, "interval_seconds": 3600, "mode": "unauth_only",
                         "trust_tailscale": False},
        }, ensure_ascii=False), encoding="utf-8")
        self.make_admin(True)
        self.p1, _ = self.add_photo(tags=["가족"])
        _, data = self.create_invite(scope={"type": "all"})
        self.invite_id = data["id"]
        self.token = data["url"].split("#", 1)[1]
        self.make_admin(False)

    def _ext(self, client, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": EXTERNAL_IP})
        return getattr(client, method)(path, **kw)

    def test_unauth_external_request_is_recorded_for_control(self):
        anon = self.new_guest_client()
        self._ext(anon, "get", "/api/photos")
        self.assertEqual(ea.pending_count(), 1)

    def test_guest_requests_are_not_counted_as_unauth_external(self):
        ea.clear_pending()
        gclient = self.new_guest_client()
        # 랜딩(/i)은 흔한 방문으로 알림에서 빠짐
        self._ext(gclient, "get", "/i")
        self.assertEqual(ea.pending_count(), 0)
        # redeem 성공 → g.guest 로 인증 판정
        r = self._ext(gclient, "post", "/api/guest/redeem", json={"token": self.token, "pin": "1234"})
        self.assertEqual(r.status_code, 200)
        # 게스트 열람 요청들(외부 IP)도 미인증 알림에 쌓이지 않습니다
        for path in ("/guest", "/api/guest/session", "/api/guest/photos",
                     f"/api/guest/photos/{self.p1}", f"/api/guest/photos/{self.p1}/image?size=s"):
            self._ext(gclient, "get", path)
        self.assertEqual(ea.pending_count(), 0)
        # 로그아웃 뒤에는 다시 미인증 요청으로 잡힘 (게스트 쿠키 삭제)
        self._ext(gclient, "post", "/api/guest/logout")
        self._ext(gclient, "get", "/api/guest/session")
        self.assertEqual(ea.pending_count(), 1)


if __name__ == "__main__":
    unittest.main()
