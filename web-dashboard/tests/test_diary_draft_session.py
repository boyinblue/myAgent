#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📝 일기 임시저장·세션 보호 회귀 테스트

- 세션 서명 키 영속(credentials/flask_secret_key) + 영속 세션 쿠키(30일) — 브라우저 종료·재시작에도 로그인 유지.
  (관리자 5분 무활동 타임아웃은 test_admin_timeout_and_conversion.py 가 그대로 지킵니다 — 보안 정책 유지)
- dashboard.html 일기 편집기: 입력할 때마다 localStorage `diary_draft:<date>` 에 자동 임시저장(debounce 400ms),
  저장 성공 시 삭제, 서버 내용과 다른 초안이 있으면 "임시저장된 초안이 있어요" 복원·버리기 배너.
- 일기 저장/조회 API 가 401 을 돌려줄 때 바로 화면을 밀어내지 않고 임시저장 + 안내 메시지.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_diary_draft_session.py' -v
"""

import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import users  # noqa: E402
from _login_helper import block_real_telegram, login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class DiaryDraftTemplateTest(unittest.TestCase):
    """dashboard.html 에 일기 임시저장·401 안내 코드가 들어 있는지."""

    def test_localstorage_draft_key_and_debounce(self):
        for needle in (
            "diary_draft:",
            "DIARY_DRAFT_PREFIX",
            "DIARY_DRAFT_DEBOUNCE_MS = 400",
            "readDiaryDraft",
            "writeDiaryDraft",
            "clearDiaryDraft",
            "localStorage.setItem(diaryDraftKey(date)",
            "localStorage.removeItem(diaryDraftKey(date))",
            "addEventListener('input'",
        ):
            self.assertIn(needle, TEMPLATE)
        self.assertIn("DIARY_DRAFT_USER", TEMPLATE)   # 다른 계정 초안과 섞이지 않게 username 구분

    def test_restore_banner_has_restore_and_discard_buttons(self):
        for needle in ("임시저장된 초안이 있어요", "restoreDiaryDraft", "discardDiaryDraft",
                       ">복원</button>", ">버리기</button>", "diary-draft-banner"):
            self.assertIn(needle, TEMPLATE)

    def test_successful_save_clears_draft(self):
        save_fn = TEMPLATE.split("async function saveDayNote()", 1)[1].split("window.addEventListener('beforeunload'", 1)[0]
        self.assertIn("clearDiaryDraft(date)", save_fn)
        self.assertIn("resp.status === 401", save_fn)
        self.assertIn("writeDiaryDraft(date, note)", save_fn)

    def test_401_does_not_redirect_immediately_but_saves_draft_first(self):
        # 일기 조회는 authResync:false 로 불러 401 이어도 화면을 밀지 않습니다
        load_fn = TEMPLATE.split("async function loadDayNote()", 1)[1].split("// ---- 📝 일기", 1)[0]
        self.assertIn("readApiJson(resp, { authResync: false })", load_fn)
        self.assertIn("resp.status === 401", load_fn)
        self.assertNotIn("location.href", load_fn.split("if (resp.status === 401)")[1].split("return;")[0])
        # 전역 401 처리(다른 폴링 요청)에서도 화면을 넘기기 전에 편집 중인 초안부터 저장합니다
        expired_fn = TEMPLATE.split("function noteApiAuthExpired(response)", 1)[1].split("function syncTabUrl", 1)[0]
        self.assertIn("persistOpenDiaryDraft()", expired_fn)
        self.assertLess(expired_fn.index("persistOpenDiaryDraft()"), expired_fn.index("location.href = '/'"))


class DiarySessionTest(unittest.TestCase):
    """세션 키 영속 · 영속 세션 쿠키 · 일기 API 401 응답."""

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
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        self.telegram = block_real_telegram(self)
        self.client = dashboard_app.app.test_client()

    def request(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def test_permanent_session_lifetime_is_generous(self):
        self.assertEqual(dashboard_app.SESSION_LIFETIME_DAYS, 30)
        self.assertEqual(dashboard_app.app.config["PERMANENT_SESSION_LIFETIME"], timedelta(days=30))
        self.assertTrue(dashboard_app.app.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(dashboard_app.app.config["SESSION_COOKIE_SAMESITE"], "Lax")

    def test_login_sets_permanent_session_cookie(self):
        users.create_user("sejin", "pw-123456", role="user", db_path=self.db_path)
        resp = self.request("post", "/api/auth/login", json={"username": "sejin", "password": "pw-123456"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("Expires=", cookie)   # 영속 쿠키 (브라우저를 닫아도 유지)
        with self.client.session_transaction() as sess:
            self.assertTrue(sess.permanent)
            self.assertTrue(sess.get("authenticated"))

    def test_secret_key_is_persisted_across_restarts(self):
        # 앱이 읽은 키가 파일에 저장돼 있어 서비스가 재시작돼도 세션 서명이 그대로 통합니다
        self.assertTrue(dashboard_app.app.secret_key)
        if not os.getenv("FLASK_SECRET_KEY", "").strip():
            self.assertEqual(dashboard_app.app.secret_key,
                             dashboard_app.FLASK_SECRET_FILE.read_text(encoding="utf-8").strip())
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"FLASK_SECRET_KEY": ""}):
            path = Path(tmp) / "flask_secret_key"
            self.assertEqual(dashboard_app.load_flask_secret_key(path), dashboard_app.load_flask_secret_key(path))

    def test_day_notes_api_requires_login(self):
        # 로그인 세션이 사라졌을 때(관리자 무활동 만료 등) 조회·저장 모두 401 login_required
        resp = self.request("get", "/api/day-notes/2026-12-22")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")
        resp = self.request("put", "/api/day-notes/2026-12-22", json={"note": "초안"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

    def test_day_notes_get_works_for_logged_in_viewer_and_put_admin_only(self):
        import sqlite3

        def conn_factory():
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE IF NOT EXISTS day_notes (date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT, author TEXT NOT NULL DEFAULT 'user')")
            conn.execute("CREATE TABLE IF NOT EXISTS day_note_history (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, author TEXT NOT NULL, action TEXT NOT NULL, old_note TEXT, new_note TEXT, created_at TEXT NOT NULL)")
            return conn

        with mock.patch.object(dashboard_app, "_day_notes_conn", side_effect=conn_factory):
            login_viewer(self.client)
            resp = self.request("get", "/api/day-notes/2026-12-22")
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            resp = self.request("put", "/api/day-notes/2026-12-22", json={"note": "일기"})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json().get("code"), "admin_required")
            with self.client.session_transaction() as sess:
                sess["admin_authenticated"] = True
                sess["role"] = "admin"
                sess["admin_last_active"] = __import__("time").time()
            resp = self.request("put", "/api/day-notes/2026-12-22", json={"note": "일기"})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            self.assertEqual(resp.get_json().get("note"), "일기")

    def test_dashboard_has_diary_draft_user_hook(self):
        # 로그인한 사용자의 username 이 템플릿으로 들어가 초안 소유자 구분에 쓰입니다
        users.create_user("sejin", "pw-123456", role="user", db_path=self.db_path)
        self.request("post", "/api/auth/login", json={"username": "sejin", "password": "pw-123456"})
        resp = self.request("get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("DIARY_DRAFT_USER = \"sejin\"", html)
        self.assertIn("diary_draft:", html)


if __name__ == "__main__":
    unittest.main()
