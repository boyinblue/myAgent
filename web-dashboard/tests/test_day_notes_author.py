#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📝 그날의 기록 작성자 구분(author) · 이력(day_note_history) 회귀 테스트

- day_notes.author 자동 마이그레이션 (옛 테이블에 author 컬럼 추가, 기본 'user').
- PUT 저장은 언제나 author='user' — AI 정리 글이어도 사용자가 고쳐 저장하면 'user' 로 바뀝니다.
- GET 응답에 author 포함.
- day_note_history: 작성(created)·수정(updated)·삭제(deleted)마다 한 행, 같은 내용 재저장은 중복 기록 생략.
- GET /api/day-notes/<day>/history: 로그인 사용자 누구나, 최신 순, 비로그인 401.
- 백필 도구(tools/day_notes_backfill.py): AI 시간대는 'ai', 나머지는 'user', 기존 기록마다 초기 'created' 1행, 멱등.
- dashboard.html: 🤖 AI 정리 배지 · 🕒 이력 토글 UI.

실행: cd web-dashboard && python3 -m unittest tests.test_day_notes_author -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import day_notes_backfill  # noqa: E402
from _login_helper import block_real_telegram, login_viewer, logout  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class DayNotesAuthorApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "archive").mkdir()
        self.db_path = self.root / "archive" / "archive_index.db"
        # 옛 스키마(author·이력 테이블 없음)로 시작합니다
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE day_notes (date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT)")
        conn.execute("INSERT INTO day_notes (date, note, updated_at) VALUES ('2026-12-15', 'AI가 정리한 글', '2026-12-15T09:00:00')")
        conn.execute("INSERT INTO day_notes (date, note, updated_at) VALUES ('2026-12-20', '내가 쓴 글', '2026-12-20T22:00:00')")
        conn.commit()
        conn.close()
        self.env = {
            "DASHBOARD_LOCAL_MODE": "0",
            "USERS_DB_PATH": str(self.root / "users.db"),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        self._root_patch = mock.patch.object(dashboard_app, "project_root", self.root)
        self._root_patch.start()
        self.addCleanup(self._root_patch.stop)
        self.telegram = block_real_telegram(self)
        self.client = dashboard_app.app.test_client()

    def request(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def make_admin(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["role"] = "admin"
            sess["admin_last_active"] = __import__("time").time()

    def db_rows(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    # ---- 마이그레이션·조회 ----

    def test_old_table_gets_author_column_and_history_table(self):
        login_viewer(self.client)
        resp = self.request("get", "/api/day-notes/2026-12-20")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["note"], "내가 쓴 글")
        self.assertEqual(data["author"], "user")   # 기존 행은 기본 'user'
        cols = {r["name"] for r in self.db_rows("PRAGMA table_info(day_notes)")}
        self.assertIn("author", cols)
        tables = {r["name"] for r in self.db_rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("day_note_history", tables)
        indexes = {r["name"] for r in self.db_rows("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_day_note_history_date", indexes)

    def test_ai_author_is_returned(self):
        login_viewer(self.client)
        conn = sqlite3.connect(self.db_path)
        conn.execute("ALTER TABLE day_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'user'")
        conn.execute("UPDATE day_notes SET author = 'ai' WHERE date = '2026-12-15'")
        conn.commit()
        conn.close()
        resp = self.request("get", "/api/day-notes/2026-12-15")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["author"], "ai")

    def test_empty_day_returns_no_author(self):
        login_viewer(self.client)
        resp = self.request("get", "/api/day-notes/2026-01-01")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["note"], "")
        self.assertIsNone(data["author"])

    # ---- 작성·수정·삭제 이력 ----

    def test_put_created_then_same_content_skips_duplicate_then_updated(self):
        login_viewer(self.client)
        self.make_admin()
        resp = self.request("put", "/api/day-notes/2026-12-21", json={"note": "첫 기록"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["author"], "user")
        rows = self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-21'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "created")
        self.assertEqual(rows[0]["author"], "user")
        self.assertIsNone(rows[0]["old_note"])
        self.assertEqual(rows[0]["new_note"], "첫 기록")

        # 같은 내용을 그대로 다시 저장 → 이력 중복 없음
        resp = self.request("put", "/api/day-notes/2026-12-21", json={"note": "첫 기록"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-21'")), 1)

        # 내용 수정 → updated 한 행 (이전/새 내용)
        resp = self.request("put", "/api/day-notes/2026-12-21", json={"note": "고친 기록"})
        self.assertEqual(resp.status_code, 200)
        rows = self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-21' ORDER BY id DESC")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["action"], "updated")
        self.assertEqual(rows[0]["old_note"], "첫 기록")
        self.assertEqual(rows[0]["new_note"], "고친 기록")

        # 빈 내용으로 저장 → 삭제 + deleted 이력
        resp = self.request("put", "/api/day-notes/2026-12-21", json={"note": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["note"], "")
        self.assertIsNone(resp.get_json()["author"])
        rows = self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-21' ORDER BY id DESC")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["action"], "deleted")
        self.assertEqual(rows[0]["old_note"], "고친 기록")
        self.assertIsNone(rows[0]["new_note"])
        # 없는 날짜를 빈 내용으로 저장 → 이력 없음
        self.request("put", "/api/day-notes/2026-01-02", json={"note": "  "})
        self.assertEqual(self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-01-02'"), [])

    def test_editing_ai_note_flips_author_to_user_and_logs_updated(self):
        login_viewer(self.client)
        self.make_admin()
        conn = sqlite3.connect(self.db_path)
        conn.execute("ALTER TABLE day_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'user'")
        conn.execute("UPDATE day_notes SET author = 'ai' WHERE date = '2026-12-15'")
        conn.commit()
        conn.close()
        resp = self.request("put", "/api/day-notes/2026-12-15", json={"note": "내가 고쳐 쓴 글"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["author"], "user")
        stored = self.db_rows("SELECT author, note FROM day_notes WHERE date = '2026-12-15'")[0]
        self.assertEqual(stored["author"], "user")
        self.assertEqual(stored["note"], "내가 고쳐 쓴 글")
        rows = self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-15'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "updated")
        self.assertEqual(rows[0]["author"], "user")
        self.assertEqual(rows[0]["old_note"], "AI가 정리한 글")
        self.assertEqual(rows[0]["new_note"], "내가 고쳐 쓴 글")

        # AI 글이지만 같은 내용 그대로 저장 → 작성자만 'user' 로 바뀐 것을 updated 한 행으로 남깁니다
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE day_notes SET author = 'ai' WHERE date = '2026-12-15'")
        conn.commit()
        conn.close()
        resp = self.request("put", "/api/day-notes/2026-12-15", json={"note": "내가 고쳐 쓴 글"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.db_rows("SELECT author FROM day_notes WHERE date = '2026-12-15'")[0]["author"], "user")
        self.assertEqual(len(self.db_rows("SELECT * FROM day_note_history WHERE date = '2026-12-15'")), 2)

    def test_history_get_permissions_and_order(self):
        logout(self.client)
        resp = self.request("get", "/api/day-notes/2026-12-21/history")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

        login_viewer(self.client)
        resp = self.request("get", "/api/day-notes/2026-12-21/history")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["items"], [])

        # 일반 사용자는 PUT 불가(관리자 전용), 이력 조회는 가능
        resp = self.request("put", "/api/day-notes/2026-12-21", json={"note": "막힘"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

        self.make_admin()
        self.request("put", "/api/day-notes/2026-12-21", json={"note": "v1"})
        self.request("put", "/api/day-notes/2026-12-21", json={"note": "v2"})
        logout(self.client)
        login_viewer(self.client, username="viewer2")
        resp = self.request("get", "/api/day-notes/2026-12-21/history")
        self.assertEqual(resp.status_code, 200)
        items = resp.get_json()["items"]
        self.assertEqual([it["action"] for it in items], ["updated", "created"])   # 최신 순
        self.assertEqual(items[0]["new_note"], "v2")
        self.assertEqual(items[0]["old_note"], "v1")
        self.assertEqual(items[1]["new_note"], "v1")
        for it in items:
            for key in ("id", "date", "author", "action", "old_note", "new_note", "created_at"):
                self.assertIn(key, it)

    def test_history_invalid_day_and_limit(self):
        login_viewer(self.client)
        self.make_admin()
        self.assertEqual(self.request("get", "/api/day-notes/not-a-day/history").status_code, 400)
        for i in range(5):
            self.request("put", "/api/day-notes/2026-12-22", json={"note": f"v{i}"})
        resp = self.request("get", "/api/day-notes/2026-12-22/history?limit=2")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["items"]), 2)


class DayNotesBackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "archive_index.db"
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE day_notes (date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT)")
        rows = [
            ("2026-12-14", "사용자 글 1", "2026-12-14T18:00:00"),
            ("2026-12-15", "AI 글 1", "2026-12-15T08:53:00"),
            ("2026-12-16", "AI 글 2", "2026-12-15T09:05:00"),
            ("2026-12-17", "AI 시간대 밖", "2026-12-15T09:05:01"),
            ("2026-12-18", "사용자 글 2", "2026-12-18T21:00:00"),
        ]
        conn.executemany("INSERT INTO day_notes (date, note, updated_at) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

    def test_backfill_sets_author_and_creates_initial_history(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            dry = day_notes_backfill.backfill(conn, dry_run=True)
            self.assertEqual(dry["total"], 5)
            self.assertEqual(dry["author_ai"], 2)
            self.assertEqual(dry["author_user"], 3)
            self.assertEqual(dry["history_added"], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM day_note_history").fetchone()[0], 0)

            stats = day_notes_backfill.backfill(conn)
            self.assertEqual(stats["total"], 5)
            self.assertEqual(stats["author_ai"], 2)
            self.assertEqual(stats["author_user"], 3)
            self.assertEqual(stats["history_added"], 5)
            authors = {r["date"]: r["author"] for r in conn.execute("SELECT date, author FROM day_notes")}
            self.assertEqual(authors["2026-12-15"], "ai")
            self.assertEqual(authors["2026-12-16"], "ai")
            self.assertEqual(authors["2026-12-17"], "user")
            self.assertEqual(authors["2026-12-14"], "user")
            self.assertEqual(authors["2026-12-18"], "user")
            hist = [dict(r) for r in conn.execute("SELECT * FROM day_note_history ORDER BY date")]
            self.assertEqual(len(hist), 5)
            for h in hist:
                self.assertEqual(h["action"], "created")
                self.assertIsNone(h["old_note"])
            h15 = next(h for h in hist if h["date"] == "2026-12-15")
            self.assertEqual(h15["author"], "ai")
            self.assertEqual(h15["new_note"], "AI 글 1")
            self.assertEqual(h15["created_at"], "2026-12-15T08:53:00")
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")

            # 멱등 — 다시 돌려도 이력이 늘지 않습니다
            again = day_notes_backfill.backfill(conn)
            self.assertEqual(again["history_added"], 0)
            self.assertEqual(again["author_changed"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM day_note_history").fetchone()[0], 5)
        finally:
            conn.close()

    def test_cli_dry_run_outputs_json(self):
        import subprocess
        out = subprocess.run([sys.executable, str(TOOLS_DIR / "day_notes_backfill.py"),
                              "--db", str(self.db_path), "--dry-run"],
                             capture_output=True, text=True, timeout=30, check=True)
        data = json.loads(out.stdout)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["author_ai"], 2)


class DayNotesUiTemplateTest(unittest.TestCase):
    def test_ai_badge_rendered_only_for_ai_author(self):
        body = TEMPLATE.split("function renderDayNote()", 1)[1].split("async function editDayNote", 1)[0]
        self.assertIn("dayState.noteAuthor === 'ai'", body)
        self.assertIn("🤖 AI 정리", body)
        self.assertIn("day-note-ai-badge", body)
        self.assertIn("dayState.noteAuthor = data.author", TEMPLATE)
        self.assertIn(".day-note-ai-badge", TEMPLATE)

    def test_history_toggle_button_and_render_code(self):
        body = TEMPLATE.split("function renderDayNote()", 1)[1].split("async function editDayNote", 1)[0]
        self.assertIn("id=\"dayNoteHistoryBtn\"", body)
        self.assertIn("toggleDayNoteHistory()", body)
        self.assertIn("🕒 이력", body)
        self.assertIn("id=\"dayNoteHistory\"", body)
        hist_fn = TEMPLATE.split("async function toggleDayNoteHistory()", 1)[1].split("async function editDayNote", 1)[0]
        self.assertIn("/api/day-notes/${date}/history", hist_fn)
        for needle in ("dayNoteHistoryActionLabel", "dayNoteHistoryAuthorHtml", "🤖 AI 정리", ">나</span>",
                       "created: '작성'", "updated: '수정'", "deleted: '삭제'", "<details"):
            self.assertIn(needle, TEMPLATE, needle)


if __name__ == "__main__":
    unittest.main()
