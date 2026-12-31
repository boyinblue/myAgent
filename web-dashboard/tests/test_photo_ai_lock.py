#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 photo_ai 수동 교정 잠금(photo_ai.locked) 회귀 테스트

- migrate(): 예전 photo_ai 테이블(locked 컬럼 없음)에 locked INTEGER NOT NULL DEFAULT 0 을 더합니다.
  (이미 있는 DB 를 다시 열어도 그대로 0)
- photo_ai.todo(): locked=1 인 사진은 기본·--redo·--rehint 모두에서 빠집니다.
- photo_ai.save_result(): locked=1 인 행은 설명·모델·위치를 덮어쓰지 않고, AI 태그를 지우거나 다시 넣지 않으며
  실패 결과(error)로도 바꾸지 않습니다. 잠그지 않은 행은 예전처럼 덮어씁니다.
- photo_ai.cmd_retag(): locked=1 인 행의 AI 태그는 다시 만들지 않습니다.
- POST /api/photos/<id>/analyze: locked=1 이면 409 {"error": "locked", "message": "수동 교정으로 잠긴 사진입니다."}.
  잠그지 않은 사진은 예전처럼 분석합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import argparse
import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2024-12-27"
LOCKED_MESSAGE = "수동 교정으로 잠긴 사진입니다."
OLD_PHOTO_AI_DDL = (
    "CREATE TABLE photo_ai ("
    " sha256 TEXT PRIMARY KEY, model TEXT, caption TEXT, text_in_image TEXT, raw TEXT, error TEXT,"
    " analyzed_at TEXT, hints TEXT, comment TEXT, location TEXT)"
)


def _args(redo=False, rehint=False):
    return argparse.Namespace(redo=redo, rehint=rehint, type=None, retry_errors=False)


class PhotoAiLockDbTest(unittest.TestCase):
    """photo_index.migrate · photo_ai.todo · photo_ai.save_result · photo_ai.cmd_retag 단위 확인."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def add_photo(self, *, caption="AI 설명", locked=False, location=None, analyzed_at=None,
                  ai_tags=(), user_tags=(), hint_note=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-ai-lock-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"Pictures/202412/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if caption is not None:
                conn.execute(
                    "INSERT INTO photo_ai (sha256, model, caption, text_in_image, raw, analyzed_at, location, locked) "
                    "VALUES (?, 'old-model', ?, 'old text', ?, ?, ?, ?)",
                    (sha, caption, '{"caption":"old","tags":["타이베이"]}',
                     analyzed_at or "2020-01-01T00:00:00+00:00", location, 1 if locked else 0))
            for t in ai_tags:
                conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", (sha, t))
            for t in user_tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user') "
                             "ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'", (sha, t))
            if hint_note:
                conn.execute("INSERT OR REPLACE INTO photo_flags (sha256, note) VALUES (?, ?)", (sha, hint_note))
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    # ---- migrate ----

    def test_migrate_adds_locked_column_to_old_photo_ai_table(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE photo_ai")
        conn.execute(OLD_PHOTO_AI_DDL)
        conn.execute("INSERT INTO photo_ai (sha256, model, caption) VALUES ('old-sha', 'm', '예전 설명')")
        conn.commit()
        conn.close()

        conn = pix.connect(self.db_path)   # migrate() 가 locked 컬럼을 더합니다
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_ai)")}
            self.assertIn("locked", cols)
            row = conn.execute("SELECT caption, locked FROM photo_ai WHERE sha256 = 'old-sha'").fetchone()
            self.assertEqual(row["caption"], "예전 설명")
            self.assertEqual(row["locked"], 0)
        finally:
            conn.close()

        # 이미 locked 컬럼이 있는 DB 를 다시 열어도 값·스키마가 그대로입니다
        conn = pix.connect(self.db_path)
        try:
            conn.execute("UPDATE photo_ai SET locked = 1 WHERE sha256 = 'old-sha'")
            conn.commit()
        finally:
            conn.close()
        conn = pix.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT locked FROM photo_ai WHERE sha256 = 'old-sha'").fetchone()[0], 1)
        finally:
            conn.close()

    # ---- todo ----

    def test_todo_skips_locked_photo_even_with_redo_and_rehint(self):
        locked = self.add_photo(caption="수동 교정 설명", locked=True, ai_tags=("가오슝",), user_tags=("가족여행",))
        unlocked = self.add_photo(caption="AI 설명", locked=False, ai_tags=("가족여행",), user_tags=("가족여행",))
        # 설명이 없는 잠긴 행도 기본(todo)에서 빠집니다
        locked_no_caption = self.add_photo(caption=None, user_tags=("가족여행",))
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photo_ai (sha256, model, error, analyzed_at, locked) VALUES (?, 'm', NULL, ?, 1)",
                         (locked_no_caption["sha256"], "2020-01-01T00:00:00+00:00"))
            conn.commit()
            cfg = {"skip_sensitive": False}
            ids = [r["id"] for r in photo_ai.todo(conn, cfg, _args())]
            self.assertNotIn(locked_no_caption["id"], ids)
            self.assertNotIn(locked["id"], ids)

            ids = [r["id"] for r in photo_ai.todo(conn, cfg, _args(redo=True))]
            self.assertNotIn(locked["id"], ids)
            self.assertNotIn(locked_no_caption["id"], ids)
            self.assertIn(unlocked["id"], ids)

            ids = [r["id"] for r in photo_ai.todo(conn, cfg, _args(rehint=True))]
            self.assertNotIn(locked["id"], ids)
            self.assertIn(unlocked["id"], ids)
        finally:
            conn.close()

    # ---- save_result ----

    def test_save_result_does_not_overwrite_locked_row(self):
        p = self.add_photo(caption="수동 교정 설명", locked=True, location="가오슝",
                           ai_tags=("가오슝", "쫫잉역"), user_tags=("가족여행",))
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "new-model", result={
                "caption": "AI 새 설명 (타이베이)", "text": "새 글자", "raw": '{"caption":"새"}',
                "tags": ["타이베이", "101"], "location": "타이베이", "sensitive": False})
            row = conn.execute("SELECT model, caption, text_in_image, location, locked, analyzed_at "
                               "FROM photo_ai WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertEqual(row["caption"], "수동 교정 설명")
            self.assertEqual(row["text_in_image"], "old text")
            self.assertEqual(row["model"], "old-model")
            self.assertEqual(row["location"], "가오슝")
            self.assertEqual(row["locked"], 1)
            self.assertEqual(row["analyzed_at"], "2020-01-01T00:00:00+00:00")

            # AI 태그 삭제·재삽입도 일어나지 않습니다 (잘못된 AI 태그도 되살아나지 않음)
            tags = [(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ? ORDER BY tag", (p["sha256"],))]
            self.assertIn(("가오슝", "ai"), tags)
            self.assertIn(("쫫잉역", "ai"), tags)
            self.assertIn(("가족여행", "user"), tags)
            self.assertNotIn(("타이베이", "ai"), tags)
            self.assertNotIn(("101", "ai"), tags)

            # 실패 기록으로도 잠긴 행을 바꾸지 않습니다
            photo_ai.save_result(conn, p["sha256"], "new-model", error="timeout")
            row = conn.execute("SELECT caption, error, model FROM photo_ai WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertEqual(row["caption"], "수동 교정 설명")
            self.assertIsNone(row["error"])
            self.assertEqual(row["model"], "old-model")

            # 잠긴 사진은 AI 분석 이력도 새로 남기지 않습니다
            hist = conn.execute("SELECT COUNT(*) FROM photo_history WHERE sha256 = ? AND event_type = 'ai_analyzed'",
                                (p["sha256"],)).fetchone()[0]
            self.assertEqual(hist, 0)
        finally:
            conn.close()

    def test_save_result_still_overwrites_unlocked_row(self):
        p = self.add_photo(caption="AI 옛 설명", locked=False, ai_tags=("옛태그",))
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "new-model", result={
                "caption": "새 설명", "text": "새 글자", "raw": '{"caption":"새"}',
                "tags": ["새태그", "가족"], "location": "켄팅", "sensitive": False})
            row = conn.execute("SELECT model, caption, text_in_image, location, locked FROM photo_ai "
                               "WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertEqual(row["caption"], "새 설명")
            self.assertEqual(row["model"], "new-model")
            self.assertEqual(row["location"], "켄팅")
            self.assertEqual(row["locked"], 0)
            tags = [r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'ai' ORDER BY tag", (p["sha256"],))]
            self.assertNotIn("옛태그", tags)
            self.assertIn("새태그", tags)
        finally:
            conn.close()

    def test_save_result_inserts_new_row_with_locked_zero(self):
        p = self.add_photo(caption=None)
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "m", result={
                "caption": "처음 설명", "text": "", "raw": '{}', "tags": ["공원"], "location": None})
            row = conn.execute("SELECT caption, locked FROM photo_ai WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertEqual(row["caption"], "처음 설명")
            self.assertEqual(row["locked"], 0)
        finally:
            conn.close()

    # ---- cmd_retag ----

    def test_cmd_retag_skips_locked_rows(self):
        locked = self.add_photo(caption="수동 교정 설명", locked=True, ai_tags=("가오슝",))
        conn = pix.connect(self.db_path)
        try:
            photo_ai.cmd_retag(conn, {"max_tags": 10})
            tags = [r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'ai' ORDER BY tag", (locked["sha256"],))]
            self.assertEqual(tags, ["가오슝"])
        finally:
            conn.close()


class PhotoAiLockApiTest(unittest.TestCase):
    """실제 Flask test client 로 POST /api/photos/<id>/analyze 의 잠금 409 를 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        return conn, {"media": []}

    def add_photo(self, *, locked=False):
        self._n += 1
        sha = hashlib.sha256(f"photo-ai-lock-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"Pictures/202412/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            conn.execute(
                "INSERT INTO photo_ai (sha256, model, caption, analyzed_at, locked) VALUES (?, 'm', '설명', ?, ?)",
                (sha, pix.now_iso(), 1 if locked else 0))
            conn.commit()
            return {"id": pid, "sha256": sha}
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

    def test_analyze_locked_photo_returns_409_and_does_not_call_ai(self):
        self.make_admin()
        p = self.add_photo(locked=True)
        fake_analyze = mock.Mock()
        with mock.patch.object(photos, "_source_path", return_value=Path("/tmp/does-not-matter.jpg")), \
                mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://llm/v1"}), \
                mock.patch.object(photo_ai, "pick_model", return_value="vision-model"), \
                mock.patch.object(photo_ai, "analyze_photo", fake_analyze):
            resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "local"})
            self.assertEqual(resp.status_code, 409)
            data = resp.get_json()
            self.assertEqual(data["error"], "locked")
            self.assertEqual(data["message"], LOCKED_MESSAGE)
            fake_analyze.assert_not_called()
            resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "gemini"})
            self.assertEqual(resp.status_code, 409)
            fake_analyze.assert_not_called()

    def test_analyze_unlocked_photo_still_works(self):
        self.make_admin()
        p = self.add_photo(locked=False)
        fake_analyze = mock.Mock()
        with mock.patch.object(photos, "_source_path", return_value=Path("/tmp/does-not-matter.jpg")), \
                mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://llm/v1"}), \
                mock.patch.object(photo_ai, "pick_model", return_value="vision-model"), \
                mock.patch.object(photo_ai, "analyze_photo", fake_analyze), \
                mock.patch.object(photo_ai, "photo_ai_info", return_value={"caption": "새 설명", "tags": []}):
            resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "local"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ai"]["caption"], "새 설명")
        fake_analyze.assert_called_once()

    def test_analyze_locked_photo_non_admin_still_requires_admin(self):
        p = self.add_photo(locked=True)
        resp = self.call("post", f"/api/photos/{p['id']}/analyze", json={"engine": "local"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")


if __name__ == "__main__":
    unittest.main()
