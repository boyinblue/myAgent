#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""열람(GET) 외 모든 작업은 관리자만 — 전수 잠금 회귀 테스트

원칙: 열람(GET)은 로그인한 사람 누구나, 열람 외의 변경·쓰기·삭제·등록·실행(POST/PUT/PATCH/DELETE)은
서버가 관리자(is_admin)만 허용하고, 비관리자에게는 어느 API든 같은 403 본문
{"error": "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.", "code": "admin_required"} 를 돌려줍니다.

예외(일부러 잠그지 않은 것):
  - POST /api/auth/login, POST /api/auth/logout, POST /api/admin/login, POST /api/admin/logout : 로그인 자체
  - POST /api/auth/quick-login, POST /api/auth/quick-login/forget : 비관리자 기기 토큰 1클릭 로그인·잊기 (비밀번호 로그인과 같은 공개 인증 경로, CSRF 보호)
  - POST /api/photos/impressions, POST /api/photos/<id>/click : 열람하며 자동으로 쌓는 노출·클릭 수
  - /api/phone/... : 아이폰 앱 전용 기기 토큰 인증 체계
  - POST /api/voice/upload : 아이폰 앱 음성 업로드 — 기기 토큰(PHONE_UPLOAD_TOKEN) 또는 로그인 사용자 허용 (삭제는 관리자 전용)
  (POST /api/admin/restart · /api/admin/restart-service · /api/admin/sensitive/unlock 모두 관리자 전용으로 잠금)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

# 로그인 자체 — 관리자가 아니어도 불러야 합니다
LOGIN_ENDPOINTS = {"/api/auth/login", "/api/auth/logout", "/api/admin/login", "/api/admin/logout",
                   "/api/auth/quick-login", "/api/auth/quick-login/forget"}
# 열람하면 자동으로 쌓이는 읽기 부수효과(노출·클릭 수) — 사용자가 누르는 '작업'이 아니므로 유지
READ_SIDE_EFFECT_ENDPOINTS = {"/api/photos/impressions", "/api/photos/<int:photo_id>/click"}
# 사진 다운로드(ZIP) — 서버 상태를 바꾸지 않고 볼 수 있는 사진 원본을 내려받는 읽기 작업입니다.
# GET /api/photos/<photo_id>/download 와 같은 사진 가시성 검사(_get_visible_photo: 민감·숨김·allowed_tags)를
# 그대로 거치므로 로그인한 사용자 누구나 쓸 수 있습니다 (비로그인은 로그인 관문이 401).
PHOTO_DOWNLOAD_ENDPOINTS = {"/api/photos/download-zip"}
# 로그인한 사용자 누구나 등록할 수 있는 사용자 의견(2026-12-20 VOC → GitHub 이슈 자동 생성 요청)
# — 설정 변경(PUT /api/voc/config)·재등록(POST /api/voc/<voc_id>/retry)은 관리자 전용으로 남습니다.
USER_ALLOWED_ENDPOINTS = {"/api/voc"}
# 아이폰 앱 음성 업로드 — /api/phone/... 처럼 기기 토큰(Bearer PHONE_UPLOAD_TOKEN) 또는 로그인 사용자 허용.
# 같은 경로의 DELETE /api/voice/<voice_id> 는 관리자 전용으로 그대로 잠깁니다.
VOICE_UPLOAD_ENDPOINTS = {"/api/voice/upload"}
# 🔐 URL 초대장 게스트 경로 — 로그인 계정이 아니라 초대 전용 쿠키(myagent_guest)로 인증하는 별도 체계입니다.
#   · POST /api/guest/redeem  초대 토큰+필수 PIN 교환 (공개 — 로그인 전 게스트가 부릅니다)
#   · POST /api/guest/logout  게스트 세션 나가기 (게스트 쿠키 전용)
#   초대 관리(POST /api/admin/invites · PATCH/DELETE /api/admin/invites/<id> · revoke)는 기존처럼 관리자 전용(403)입니다.
GUEST_ENDPOINTS = {"/api/guest/redeem", "/api/guest/logout"}


def _concrete(path):
    """URL 규칙을 실제 경로로 (photo_id·file_id·event_id 등은 1, day 는 DAY)."""
    path = re.sub(r"<(?:int:)?photo_id>", "1", path)
    path = re.sub(r"<int:(?:file_id|event_id|post_id|user_id|person_id|face_id|rule_id|cluster_id|log_id|weight_id|workout_id|album_id|invite_id)>", "1", path)
    path = re.sub(r"<(?:int:)?voice_id>", "1", path)
    path = re.sub(r"<day>", DAY, path)
    return path


class AdminLockTest(unittest.TestCase):
    """실제 Flask test client 로 모든 변경 API 를 비관리자·관리자로 불러 봅니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.archive_path = Path(self.tmp.name) / "archive_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        self._n = 0
        self.photo_id = self.add_photo("공원에서 찍은 가족 사진", ["가족"], taken=f"{DAY}T09:12:00")
        conn.close()
        # 아카이브 DB(그날의 기록 day_notes 가 들어감)
        ac = sqlite3.connect(self.archive_path)
        ac.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY, is_hidden INTEGER)")
        ac.commit()
        ac.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        def archive_conn():
            c = sqlite3.connect(self.archive_path)
            c.row_factory = sqlite3.Row
            return c

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        for p in (
            mock.patch.object(photos, "_db", side_effect=fresh_db),
            mock.patch.object(dashboard_app, "get_db_connection", side_effect=archive_conn),
        ):
            p.start()
            self.addCleanup(p.stop)

    # ---- 도우미 ----

    def add_photo(self, caption, tags, *, sensitive=False, taken=None):
        self._n += 1
        sha = hashlib.sha256(f"admin-lock-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken or f"{DAY}T12:00:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"{DAY}/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if caption:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'm', ?, ?)",
                             (sha, caption, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def mutating_rules(self):
        """app 에 등록된 모든 POST/PUT/PATCH/DELETE 라우트 규칙."""
        rules = []
        for rule in dashboard_app.app.url_map.iter_rules():
            methods = rule.methods - {"GET", "HEAD", "OPTIONS"}
            if not methods or not str(rule).startswith("/api/"):
                continue
            rules.append((rule.rule, methods))
        return rules

    def body_for(self, path):
        """각 API 가 본문을 읽기 전에 권한부터 보므로 빈/최소 본문이면 충분합니다."""
        return {}

    # ---- 1. 전수: 비관리자 호출은 모두 403 admin_required ----

    def test_every_mutating_endpoint_rejects_non_admin_with_consistent_403(self):
        self.make_admin(False)
        checked = 0
        for rule, methods in self.mutating_rules():
            if rule in LOGIN_ENDPOINTS or rule in READ_SIDE_EFFECT_ENDPOINTS:
                continue
            if rule in USER_ALLOWED_ENDPOINTS:
                continue   # /api/voc 의 POST 만 로그인 사용자 허용 (PUT·retry 는 아래에서 계속 검사)
            if rule in PHOTO_DOWNLOAD_ENDPOINTS:
                continue   # 사진 ZIP 다운로드 — 볼 수 있는 사진 원본을 내려받는 읽기 작업 (GET download 와 같은 권한)
            if rule.startswith("/api/phone/"):
                continue   # 아이폰 앱 전용 기기 토큰 인증 체계
            if rule in VOICE_UPLOAD_ENDPOINTS:
                continue   # 아이폰 앱 음성 업로드 — 기기 토큰/로그인 사용자 허용 (DELETE 는 아래에서 계속 검사)
            if rule in GUEST_ENDPOINTS:
                continue   # 🔐 URL 초대장 게스트 경로 — 게스트 쿠키 인증 체계 (초대 관리는 아래에서 계속 403 검사)
            path = _concrete(rule)
            for method in sorted(methods):
                with self.subTest(method=method, rule=rule):
                    resp = self.call(method.lower(), path, json=self.body_for(path))
                    self.assertEqual(resp.status_code, 403, f"{method} {rule} → {resp.status_code} {resp.get_data(as_text=True)[:200]}")
                    data = resp.get_json() or {}
                    self.assertEqual(data.get("code"), "admin_required", f"{method} {rule} → {data}")
                    self.assertEqual(data.get("error"), ADMIN_ERROR, f"{method} {rule} → {data}")
                    checked += 1
        self.assertGreaterEqual(checked, 30)   # 잠근 변경 API 가 실제로 이만큼 있는지

    def test_locked_rules_include_day_notes_day_tags_like_notes_taken_at_history_office_crawl(self):
        """요청에서 특히 꼽은 대상들이 빠짐없이 잠겼는지 이름으로 한 번 더 확인합니다."""
        locked = {rule for rule, _ in self.mutating_rules() if rule not in LOGIN_ENDPOINTS
                  and rule not in READ_SIDE_EFFECT_ENDPOINTS and rule not in USER_ALLOWED_ENDPOINTS
                  and rule not in VOICE_UPLOAD_ENDPOINTS and rule not in PHOTO_DOWNLOAD_ENDPOINTS
                  and rule not in GUEST_ENDPOINTS
                  and not rule.startswith("/api/phone/")}
        for must in (
            "/api/day-notes/<day>",
            "/api/life-logs/daily",
            "/api/life-logs/daily/<int:log_id>",
            "/api/life-logs/weight",
            "/api/life-logs/weight/<int:weight_id>",
            "/api/life-logs/workout",
            "/api/life-logs/workout/<int:workout_id>",
            "/api/life-logs/chat/<day>",
            "/api/photos/day-tags/<day>",
            "/api/photos/day-summary/<day>",
            "/api/photos/<int:photo_id>/like",
            "/api/photos/<int:photo_id>/notes",
            "/api/photos/<int:photo_id>/taken-at",
            "/api/photos/<int:photo_id>/rotate",
            "/api/photos/<int:photo_id>/analyze",
            "/api/photos/files/<int:file_id>/rename",
            "/api/photos/files/<int:file_id>/move",
            "/api/photos/files/<int:file_id>/delete",
            "/api/photos/sensitive",
            "/api/photos/sensitive/restore",
            "/api/photos/sensitive/auto-unmarked-dismiss",
            "/api/photos/sensitive/unmark-approve",
            "/api/photos/sensitive/unmark-dismiss",
            "/api/photos/hidden",
            "/api/photos/hidden-rules",
            "/api/photos/hidden-rules/<int:rule_id>",
            "/api/photos/hidden-rules/apply",
            "/api/faces/scan",
            "/api/faces/cluster",
            "/api/faces/assign",
            "/api/faces/people/<int:person_id>",
            "/api/photos/fill-exif-dates",
            "/api/photos/share",
            "/api/photos/bulk/tags",
            "/api/photos/bulk/like",
            "/api/photos/bulk/delete",
            "/api/history/events",
            "/api/history/events/<int:event_id>",
            "/api/history/people",
            "/api/office/call",
            "/api/office/hold",
            "/api/voice/<voice_id>",
            "/api/disks",
            "/api/uploads/pause",
            "/api/trigger-crawl",
            "/api/toggle-hide",
            "/api/backup/run",
            "/api/admin/users",
            "/api/admin/users/<int:user_id>",
            "/api/admin/restart",
            "/api/admin/restart-service",
            "/api/admin/sensitive/unlock",
        ):
            self.assertIn(must, locked, f"{must} 가 잠금 목록에 없습니다")

    # ---- 2. 예외로 둔 것 ----

    def test_login_logout_allowed_without_admin(self):
        self.make_admin(False)
        resp = self.call("post", "/api/admin/logout")
        self.assertEqual(resp.status_code, 200)
        # 로그인은 실패해도 admin_required(403) 가 아니라 비밀번호 오류로 답해야 합니다
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "secret-pw"}):
            resp = self.call("post", "/api/admin/login", json={"password": "wrong"})
        self.assertNotEqual(resp.status_code, 403)
        self.assertNotEqual((resp.get_json() or {}).get("code"), "admin_required")

    def test_login_with_correct_password_grants_admin(self):
        self.make_admin(False)
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "secret-pw"}):
            resp = self.call("post", "/api/admin/login", json={"username": "admin", "password": "secret-pw"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json().get("success"))
        # 로그인 직후에는 관리자 전용 쓰기가 통과해야 합니다
        resp = self.call("put", f"/api/day-notes/{DAY}", json={"note": "로그인 뒤 저장"})
        self.assertEqual(resp.status_code, 200)

    def test_impressions_and_click_stay_open_as_read_side_effects(self):
        self.make_admin(False)
        resp = self.call("post", "/api/photos/impressions", json={"ids": [self.photo_id]})
        self.assertNotEqual(resp.status_code, 403)
        resp = self.call("post", f"/api/photos/{self.photo_id}/click")
        self.assertNotEqual(resp.status_code, 403)

    def test_photo_download_zip_is_a_read_available_to_logged_in_non_admin(self):
        """POST /api/photos/download-zip 은 변경이 아니라 읽기(사진 원본 내려받기) — 로그인한 비관리자도 쓸 수 있습니다."""
        self.make_admin(False)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [self.photo_id]})
        self.assertNotEqual(resp.status_code, 403)
        self.assertNotEqual((resp.get_json(silent=True) or {}).get("code"), "admin_required")
        # 로그인하지 않으면 로그인 관문이 401 login_required 로 막습니다
        with self.client.session_transaction() as sess:
            sess.clear()
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [self.photo_id]})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_photo_download_zip_is_listed_as_download_exception(self):
        self.assertIn("/api/photos/download-zip", {rule for rule, _ in self.mutating_rules()})
        self.assertIn("/api/photos/download-zip", PHOTO_DOWNLOAD_ENDPOINTS)

        self.make_admin(False)
        with mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": "0123456789abcdef-token"}):
            resp = self.call("post", "/api/phone/known", json={})
            self.assertEqual(resp.status_code, 401)   # 관리자 403 이 아니라 기기 토큰 401
            resp = self.call("get", "/api/phone/ping", headers={"Authorization": "Bearer wrong"})
            self.assertEqual(resp.status_code, 401)

    def test_voice_upload_uses_device_token_or_login_but_delete_stays_admin_only(self):
        self.make_admin(False)
        # 로컬 모드가 아닌 상태(기기 토큰 없음)에서는 관리자 403 이 아니라 401 기기 토큰 오류
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0", "PHONE_UPLOAD_TOKEN": "0123456789abcdef-token"}):
            with self.client.session_transaction() as sess:
                sess.clear()   # 로그인하지 않은 기기
            resp = self.client.post("/api/voice/upload", environ_base={"REMOTE_ADDR": "203.0.113.10"})
        self.assertEqual(resp.status_code, 401)
        self.assertNotEqual((resp.get_json() or {}).get("code"), "admin_required")
        # 삭제는 (로그인한) 비관리자에게 403 admin_required
        login_viewer(self.client)
        resp = self.call("delete", "/api/voice/1")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

    # ---- 3. 열람(GET)은 비관리자도 그대로 ----

    def test_get_views_still_work_for_non_admin(self):
        self.make_admin(False)
        for path in (
            "/api/photos",
            "/api/photos/facets",
            f"/api/photos/{self.photo_id}",
            f"/api/photos/day-summary/{DAY}",
            f"/api/photos/day-tags/{DAY}",
            "/api/photos/days",
            "/api/photos/tags",
            f"/api/photos/day-hidden-count?day={DAY}",
            "/api/history",
            f"/api/day-notes/{DAY}",
            f"/api/day-notes?from={DAY}&to={DAY}",
        ):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 200, f"GET {path} → {resp.status_code} {resp.get_data(as_text=True)[:200]}")
                data = resp.get_json() or {}
                self.assertNotEqual(data.get("code"), "admin_required")

    # ---- 4. 관리자 호출은 정상 동작 ----

    def test_admin_can_edit_day_note_and_day_tags(self):
        self.make_admin(True)
        resp = self.call("put", f"/api/day-notes/{DAY}", json={"note": "관리자가 쓴 그날의 기록"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["note"], "관리자가 쓴 그날의 기록")

        resp = self.call("put", f"/api/photos/day-tags/{DAY}", json={"tags": ["가족", "공원"]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["tags"], ["가족", "공원"])

    def test_admin_can_like_and_edit_photo_notes_and_taken_at(self):
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{self.photo_id}/like", json={"liked": True})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["liked"])

        resp = self.call("put", f"/api/photos/{self.photo_id}/notes",
                         json={"note": "내가 쓴 설명", "tags": ["가족"], "links": []})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["note"], "내가 쓴 설명")

        resp = self.call("post", f"/api/photos/{self.photo_id}/taken-at", json={"taken_at": f"{DAY} 10:30"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["taken_at"], f"{DAY}T10:30:00")

    def test_admin_can_register_history_event_and_people(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/events",
                         json={"date": "2020-05-05", "title": "가족 여행", "note": "", "people": [1], "photo_id": None})
        self.assertEqual(resp.status_code, 200)
        event_id = resp.get_json()["id"]
        resp = self.call("put", f"/api/history/events/{event_id}",
                         json={"date": "2020-05-05", "title": "가족 여행 고침", "note": "", "people": [1]})
        self.assertEqual(resp.status_code, 200)
        resp = self.call("delete", f"/api/history/events/{event_id}")
        self.assertEqual(resp.status_code, 200)
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": 1, "name": "가족 1", "birth": "1980-01-01"}]})
        self.assertEqual(resp.status_code, 200)

    def test_admin_can_call_office_staff_and_crawler_is_admin_only(self):
        self.make_admin(False)
        resp = self.call("post", "/api/office/call", json={"key": "crawler"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.make_admin(True)
        # porter 는 실제 작업을 시작하지 않고 안내만 돌려주므로 부작용 없이 '통과'를 확인할 수 있습니다
        resp = self.call("post", "/api/office/call", json={"key": "porter"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotEqual(resp.get_json().get("code"), "admin_required")

    def test_admin_can_toggle_post_hide_and_crawl_needs_admin(self):
        self.make_admin(True)
        # 글이 없는 DB 라도 권한 검사는 통과하고 404 로 답해야 합니다 (403 admin_required 아님)
        resp = self.call("post", "/api/toggle-hide", json={"id": 999999})
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
