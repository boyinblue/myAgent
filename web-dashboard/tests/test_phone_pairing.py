#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📱 1회용 QR 페어링 · 🗑 삭제된 사진(photo_trash) 재업로드 차단 회귀 테스트

QR 페어링
  - POST /api/phone/pairing/create  : 관리자 전용(비로그인 401 · 비관리자 403 admin_required), CSRF 검사 대상
    · 5분 만료 1회용 코드, 응답·QR·DB 어디에도 PHONE_UPLOAD_TOKEN 원문이 없음 (DB 에는 SHA-256 해시만)
    · QR SVG 로컬 생성, 만료 코드 정리
  - POST /api/phone/pairing/exchange : 앱용 비인증(CSRF 예외), 1회만 소비(재사용·만료 410, 미존재 404),
    잘못된 코드 브루트포스 rate limit(429), 서버 토큰 미설정 503(코드는 소비하지 않음)
  - 관리자 HTML 에만 QR 연결 버튼·모달·스크립트가 내려가고 일반 사용자 HTML 에는 없음

삭제된 사진 재업로드 차단
  - photo_trash 에 restored_at IS NULL 인 sha256 은 파일을 저장하지 않고 duplicate + deleted/reason 으로 답함
    (iOS Uploader.swift 는 saved·duplicate·already 만 성공으로 보므로 기존 앱과도 호환)
  - 복원(restored_at IS NOT NULL)된 사진은 정상 저장
  - 영구 삭제(purged_at IS NOT NULL, restored_at IS NULL)된 기록은 계속 차단

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_pairing.py -v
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
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
LAN_URL = "https://192.168.0.21"
EXT_URL = "https://boyinblue.duckdns.org"


class PhonePairingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path),
                            "media": [{"name": "SSD", "path": str(self.media), "allow_root_filesystem": True}]},
            "phone_upload": {"dir": "iPhone", "medium": "SSD"},
        }), encoding="utf-8")
        phone_upload.reset_pairing_rate_limit()
        self.addCleanup(phone_upload.reset_pairing_rate_limit)
        phone_upload._pairing_schema_done.clear()
        self.addCleanup(phone_upload._pairing_schema_done.clear)
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN,
                                         "MYAGENT_LAN_URL": LAN_URL,
                                         "MYAGENT_EXTERNAL_URL": EXT_URL}),
            mock.patch.object(phone_upload, "_after_upload_saved"),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(iphone_usb, "_is_running", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.admin(True)
        self._n = 0

    def admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess["role"] = "admin"
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)
                sess["role"] = "user"

    def create(self, **kw):
        return self.client.post("/api/phone/pairing/create", json={}, **kw)

    def exchange(self, code, **kw):
        return self.client.post("/api/phone/pairing/exchange", json={"code": code}, **kw)

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- 1. 발급 권한 · CSRF ----

    def test_create_requires_login_401(self):
        anonymous = dashboard_app.app.test_client()
        resp = anonymous.post("/api/phone/pairing/create", json={})
        self.assertEqual(resp.status_code, 401)

    def test_create_requires_admin_403(self):
        self.admin(False)
        resp = self.create()
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data["code"], "admin_required")
        self.assertEqual(data["error"], ADMIN_ERROR)

    def test_create_rejects_cross_site_request_csrf(self):
        resp = self.create(headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        # 같은 출처 브라우저 요청은 통과
        ok = self.create(headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(ok.status_code, 200)

    def test_exchange_stays_csrf_exempt_for_app(self):
        resp = self.exchange("x" * 32, headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertNotEqual(resp.status_code, 403)   # csrf_failed 가 아니라 코드 검증 결과(404)

    # ---- 2. 발급 응답 · QR ----

    def test_create_returns_qr_without_token_plaintext(self):
        resp = self.create()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["expires_in"], 300)
        self.assertEqual(data["lan_url"], LAN_URL)
        self.assertEqual(data["external_url"], EXT_URL)
        self.assertRegex(data["code"], r"^[A-Za-z0-9_\-]{20,}$")
        self.assertIn("expires_at", data)
        self.assertAlmostEqual(data["expires_at_epoch"], time.time() + 300, delta=10)
        # 응답 전체·QR 어디에도 토큰 원문이 없다
        self.assertNotIn(TOKEN, json.dumps(data))
        self.assertNotIn(TOKEN, data["qr_svg"])
        self.assertNotIn(TOKEN, data["qr_payload"])
        payload = json.loads(data["qr_payload"])
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["type"], "myagent-pair")
        self.assertEqual(payload["code"], data["code"])
        self.assertEqual(payload["lan"], LAN_URL)
        self.assertEqual(payload["ext"], EXT_URL)
        self.assertNotIn("token", payload)
        self.assertTrue(data["qr_svg"].startswith("<svg"))
        self.assertIn("<path d=\"M", data["qr_svg"])
        self.assertNotIn("<text", data["qr_svg"])

    def test_db_stores_only_sha256_hash_of_code(self):
        data = self.create().get_json()
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM phone_pairing_codes").fetchall()
        self.assertEqual(len(rows), 1)
        expected = hashlib.sha256(data["code"].encode()).hexdigest()
        self.assertEqual(rows[0]["code_hash"], expected)
        self.assertNotEqual(rows[0]["code_hash"], data["code"])
        self.assertIsNone(rows[0]["used_at"])
        self.assertEqual(rows[0]["lan_url"], LAN_URL)
        self.assertEqual(rows[0]["external_url"], EXT_URL)

    def test_create_cleans_expired_and_used_codes(self):
        first = self.create().get_json()["code"]
        self.assertEqual(self.exchange(first).status_code, 200)   # 사용 완료
        with self.db() as conn:
            conn.execute("INSERT INTO phone_pairing_codes (code_hash, created_at, expires_at, lan_url, external_url) "
                         "VALUES (?, ?, ?, ?, ?)", ("0" * 64, 1.0, time.time() - 10, LAN_URL, EXT_URL))
            conn.commit()
        second = self.create().get_json()["code"]
        with self.db() as conn:
            hashes = [r["code_hash"] for r in conn.execute("SELECT code_hash FROM phone_pairing_codes").fetchall()]
        self.assertEqual(hashes, [hashlib.sha256(second.encode()).hexdigest()])
        self.assertNotIn(hashlib.sha256(first.encode()).hexdigest(), hashes)

    # ---- 3. 코드 교환 ----

    def test_exchange_once_returns_token_and_urls(self):
        created = self.create().get_json()
        resp = self.exchange(created["code"])
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["token"], TOKEN)
        self.assertEqual(data["lan_url"], LAN_URL)
        self.assertEqual(data["external_url"], EXT_URL)
        with self.db() as conn:
            row = conn.execute("SELECT used_at FROM phone_pairing_codes").fetchone()
        self.assertIsNotNone(row["used_at"])
        # 같은 코드 재사용은 410
        again = self.exchange(created["code"])
        self.assertEqual(again.status_code, 410)
        self.assertNotIn(TOKEN, again.get_data(as_text=True))

    def test_exchange_expired_code_410(self):
        code = self.create().get_json()["code"]
        with self.db() as conn:
            conn.execute("UPDATE phone_pairing_codes SET expires_at = ?", (time.time() - 1,))
            conn.commit()
        resp = self.exchange(code)
        self.assertEqual(resp.status_code, 410)
        self.assertNotIn(TOKEN, resp.get_data(as_text=True))

    def test_exchange_unknown_or_malformed_code_404(self):
        self.assertEqual(self.exchange("A" * 32).status_code, 404)
        self.assertEqual(self.exchange("").status_code, 404)
        self.assertEqual(self.exchange("short").status_code, 404)
        self.assertEqual(self.client.post("/api/phone/pairing/exchange", json={}).status_code, 404)

    def test_exchange_503_when_server_token_missing_and_code_survives(self):
        code = self.create().get_json()["code"]
        with mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": ""}):
            resp = self.exchange(code)
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn(TOKEN, resp.get_data(as_text=True))
        # 토큰을 채운 뒤에는 같은 코드로 교환할 수 있다 (소비되지 않았음)
        self.assertEqual(self.exchange(code).status_code, 200)

    def test_exchange_bruteforce_rate_limited_429(self):
        for i in range(phone_upload.PAIRING_MAX_FAILURES):
            resp = self.exchange(f"wrongcode{i:02d}abcdefghij")
            self.assertEqual(resp.status_code, 404, i)
        blocked = self.exchange("wrongcode99abcdefghij")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)
        # 정상 코드도 차단 시간에는 거부
        code = self.create().get_json()["code"]
        self.assertEqual(self.exchange(code).status_code, 429)

    def test_qr_svg_encodes_payload_in_scannable_matrix(self):
        data = self.create().get_json()
        svg = data["qr_svg"]
        m = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), m.group(2))
        # finder pattern(왼쪽 위 7x7 검은 테두리)이 실제로 그려져 있는지: 첫 path 조각이 7칸(=7*scale)로 시작
        scale = 8
        self.assertIn(f'M{4 * scale},{4 * scale}h{7 * scale}v{scale}', svg)

    def test_ui_visible_to_admin_only(self):
        from flask import render_template, session

        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template("dashboard.html", server_git={}, current_user={"username": "boss"},
                                       is_admin_user=is_admin)

        admin_html = render(True)
        user_html = render(False)
        for needle in ('id="phonePairingOpenBtn"', '아이폰 앱 QR 연결', '앱 연결 (QR · PC 코드)', 'PC 앱 코드',
                       'id="phonePairingModal"', 'phone_pairing.js'):
            self.assertIn(needle, admin_html, needle)
            self.assertNotIn(needle, user_html, needle)
        self.assertIn("/api/phone/pairing/create", (WEB_DASHBOARD_DIR / "static" / "phone_pairing.js").read_text("utf-8"))
        self.assertNotIn("PHONE_UPLOAD_TOKEN", admin_html)

    def test_settings_home_has_phone_pairing_tile_linking_to_detail_card(self):
        """설정 홈 타일 그리드(🔐 관리자 전용)에 앱 연결 타일이 있어야 상세 카드로 들어갈 수 있습니다."""
        from flask import render_template, session

        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template("dashboard.html", server_git={}, current_user={"username": "boss"},
                                       is_admin_user=is_admin)

        admin_html = render(True)
        home_start = admin_html.index('id="settingsHome"')
        detail_start = admin_html.index('id="settingsDetail"', home_start)
        home = admin_html[home_start:detail_start]
        # 관리자 전용 그룹 안의 타일 버튼이 상세 카드 settingsCardPhonePairing 를 엽니다
        admin_group = home[home.index('id="settingsHomeAdminTitle"'):]
        self.assertIn('data-settings-target="settingsCardPhonePairing"', admin_group)
        self.assertIn("onclick=\"openSettingsDetail('settingsCardPhonePairing')\"", admin_group)
        self.assertIn('<span class="settings-tile-icon" aria-hidden="true">📱</span>', admin_group)
        self.assertIn('<span class="settings-tile-label">앱 연결 (QR · PC 코드)</span>', admin_group)
        # 짝이 되는 상세 카드가 설정 상세 뷰 안에 있습니다
        detail = admin_html[detail_start:]
        self.assertIn('id="settingsCardPhonePairing"', detail)
        # 타일·카드는 비관리자에게 내려가지 않습니다
        user_html = render(False)
        self.assertNotIn('data-settings-target="settingsCardPhonePairing"', user_html)
        self.assertNotIn('id="settingsCardPhonePairing"', user_html)

    # ---- 4. 삭제된 사진(photo_trash) 재업로드 차단 ----

    def upload(self, data, asset):
        return self.client.put("/api/phone/upload", data=data, content_type="application/octet-stream", headers={
            "Authorization": f"Bearer {TOKEN}", "X-Device-Id": "d1", "X-Device-Name": "iPhone",
            "X-Asset-Id": asset, "X-File-Name": f"{asset}.jpg",
            "X-Content-Sha256": hashlib.sha256(data).hexdigest()})

    def files(self):
        return [p for p in self.media.rglob("*") if p.is_file()]

    def make_trash(self, digest, *, restored_at=None, purged_at=None):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS photo_trash (sha256 TEXT, restored_at TEXT, purged_at TEXT)")
            conn.execute("INSERT INTO photo_trash (sha256, restored_at, purged_at) VALUES (?, ?, ?)",
                         (digest, restored_at, purged_at))
            conn.commit()

    def test_trashed_photo_reupload_is_blocked_and_not_saved(self):
        data = b"deleted-photo-bytes-001"
        digest = hashlib.sha256(data).hexdigest()
        self.make_trash(digest)
        resp = self.upload(data, "asset-1")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        # iOS Uploader.swift 는 saved·duplicate·already 만 성공으로 봅니다 → duplicate 로 답해야 재시도 루프에 안 빠짐
        self.assertEqual(body["status"], "duplicate")
        self.assertTrue(body["deleted"])
        self.assertEqual(body["reason"], "photo_trash")
        self.assertIsNone(body["path"])
        self.assertEqual(self.files(), [])   # 파일을 저장하지 않음
        # phone_uploads 에 rel_path NULL 로 기록 → 다음부터는 /api/phone/known·already 로 건너뜀
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT sha256, rel_path FROM phone_uploads WHERE device_id='d1' AND asset_id='asset-1'").fetchone()
        self.assertEqual(row, (digest, None))
        known = self.client.post("/api/phone/known", json={"device_id": "d1", "asset_ids": ["asset-1"]},
                                 headers={"Authorization": f"Bearer {TOKEN}"}).get_json()
        self.assertEqual(known["known"], ["asset-1"])
        again = self.upload(data, "asset-1").get_json()
        self.assertEqual(again["status"], "already")
        # 다른 사진 ID(다른 폰·재설치)로 같은 내용이 또 와도 차단
        other = self.upload(data, "asset-2")
        self.assertEqual(other.status_code, 200)
        self.assertEqual(other.get_json()["status"], "duplicate")
        self.assertTrue(other.get_json().get("deleted"))
        self.assertEqual(self.files(), [])

    def test_restored_photo_is_allowed_again(self):
        data = b"restored-photo-bytes-002"
        digest = hashlib.sha256(data).hexdigest()
        self.make_trash(digest, restored_at="2026-12-24T10:00:00")
        resp = self.upload(data, "asset-r")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertNotIn("deleted", body)
        self.assertEqual(len(self.files()), 1)

    def test_purged_photo_record_still_blocked(self):
        data = b"purged-photo-bytes-003"
        digest = hashlib.sha256(data).hexdigest()
        self.make_trash(digest, restored_at=None, purged_at="2026-12-24T09:00:00")
        resp = self.upload(data, "asset-p")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")
        self.assertTrue(body["deleted"])
        self.assertEqual(body["reason"], "photo_trash")
        self.assertEqual(self.files(), [])

    def test_normal_photo_still_saves(self):
        data = b"brand-new-photo-bytes-004"
        resp = self.upload(data, "asset-n")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        self.assertEqual(len(self.files()), 1)


if __name__ == "__main__":
    unittest.main()
