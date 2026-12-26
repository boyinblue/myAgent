#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📊 Gemini 사용 히스토리(gemini_usage_log) · LOAD_TRUNCATED_IMAGES 회귀 테스트

- photo_index.migrate() 가 예전 DB 에 gemini_usage_log 표와 인덱스를 만든다 (기존 데이터 보존).
- record_gemini_usage(): usageMetadata 추출, 상태 정규화, 키 마스킹, DB 오류에도 예외 없음.
- gemini_usage_summary(): 최근 N일 집계(기능·모델별 호출/토큰/상태)와 recent limit.
- GET /api/admin/gemini-usage: 비관리자·role 'user' 403 admin_required, 관리자 200 JSON.
- ImageFile.LOAD_TRUNCATED_IMAGES: 기본 False 유지(전역으로 켜지 않음). 잘린 JPEG 는 기본 설정에서
  OSError(truncated)로 잡히고, 썸네일 생성(make_thumbnail)만 잠깐 허용(allow_truncated_images)해 복구.
  analyze_image 는 error 를 그대로 기록하고, 이미지가 아닌 파일은 여전히 오류.
- 템플릿: #geminiUsageBox 가 Settings 탭 관리자 블록 안에 배선됨.
- 호출 배선: _ask_gemini_text / photo_dedupe._gemini / autopilot.ask_gemini 가 기록을 남김.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
CHATBOT_DIR = WEB_DASHBOARD_DIR.parent / "chatbot"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR, CHATBOT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import gemini_status  # noqa: E402
import gemini_usage  # noqa: E402
import photo_ai  # noqa: E402
import photo_dedupe  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
COLUMNS = ["id", "created_at", "feature", "model", "status", "prompt_tokens", "output_tokens",
           "total_tokens", "latency_ms", "ref", "error"]


class GeminiUsageDbTest(unittest.TestCase):
    """표 생성·기록·집계 (HTTP 없이)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.close()

    def rows(self):
        conn = pix.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM gemini_usage_log ORDER BY id")]
        finally:
            conn.close()

    def test_migrate_creates_gemini_usage_log_on_old_db(self):
        old_db = Path(self.tmp.name) / "old.db"
        old_schema = pix.SCHEMA
        old_schema = re.sub(r"CREATE TABLE IF NOT EXISTS gemini_usage_log\s*\(.*?\);", "", old_schema, flags=re.S)
        old_schema = re.sub(r"CREATE INDEX IF NOT EXISTS idx_gemini_usage_\w+ ON gemini_usage_log\([^)]*\);", "",
                            old_schema)
        conn = sqlite3.connect(old_db)
        try:
            conn.executescript(old_schema)
            self.assertNotIn("gemini_usage_log",
                             {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")})
            conn.execute("INSERT INTO media (name, fs_uuid, fs_type, label) VALUES ('SSD', 'u', 'ext4', 'SSD')")
            conn.commit()
            pix.migrate(conn)
            pix.migrate(conn)   # 두 번 돌려도 안전
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("gemini_usage_log", tables)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(gemini_usage_log)")]
            self.assertEqual(cols, COLUMNS)
            indexes = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='gemini_usage_log'")}
            self.assertIn("idx_gemini_usage_created", indexes)
            self.assertIn("idx_gemini_usage_feature", indexes)
            # 기존 데이터 보존
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 1)
            conn.execute("INSERT INTO gemini_usage_log (created_at, feature, model, status) "
                         "VALUES ('2026-12-20T00:00:00+00:00', 'chatbot', 'm', 'ok')")
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gemini_usage_log").fetchone()[0], 1)
        finally:
            conn.close()

    def test_record_extracts_usage_metadata_and_statuses(self):
        ok = gemini_usage.record_gemini_usage(
            "photo_analyze", "gemini-3.8-flash", "ok",
            usage_metadata={"promptTokenCount": 123, "candidatesTokenCount": 45, "totalTokenCount": 168},
            latency_ms=1234, ref="photo:7", db_path=self.db_path)
        self.assertTrue(ok)
        # 응답 JSON 전체({"usageMetadata": {...}})도 받고, totalTokenCount 가 없으면 합으로 채웁니다
        self.assertTrue(gemini_usage.record_gemini_usage(
            "chatbot", "gemini-flash-lite-latest", "ok",
            usage_metadata={"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20}},
            latency_ms=50, db_path=self.db_path))
        self.assertTrue(gemini_usage.record_gemini_usage(
            "post_hide", "gemini-3.8-flash", "error", latency_ms=80, error="HTTP 500", db_path=self.db_path))
        self.assertTrue(gemini_usage.record_gemini_usage(
            "photo_dedupe", "gemini-flash-lite-latest", "rate_limit", error="HTTP 429", db_path=self.db_path))
        self.assertTrue(gemini_usage.record_gemini_usage(
            "day_summary", "gemini-3.8-flash", "auth_error", error="HTTP 401", db_path=self.db_path))
        # 모르는 상태는 error 로 정규화
        self.assertTrue(gemini_usage.record_gemini_usage(
            "other", "m", "weird", db_path=self.db_path))

        rows = self.rows()
        self.assertEqual(len(rows), 6)
        self.assertEqual((rows[0]["feature"], rows[0]["model"], rows[0]["status"]), ("photo_analyze", "gemini-3.8-flash", "ok"))
        self.assertEqual((rows[0]["prompt_tokens"], rows[0]["output_tokens"], rows[0]["total_tokens"]), (123, 45, 168))
        self.assertEqual((rows[0]["latency_ms"], rows[0]["ref"]), (1234, "photo:7"))
        self.assertEqual((rows[1]["prompt_tokens"], rows[1]["output_tokens"], rows[1]["total_tokens"]), (10, 20, 30))
        self.assertEqual(rows[2]["status"], "error")
        self.assertEqual(rows[2]["error"], "HTTP 500")
        self.assertEqual(rows[3]["status"], "rate_limit")
        self.assertEqual(rows[4]["status"], "auth_error")
        self.assertEqual(rows[5]["status"], "error")
        # 토큰·프롬프트·키 컬럼은 없습니다
        self.assertNotIn("prompt", [c.lower() for c in COLUMNS])
        self.assertNotIn("api_key", [c.lower() for c in COLUMNS])

    def test_record_redacts_secrets_and_truncates_error(self):
        raw_key = "AIzaSyDummyKeyForTesting1234567890abcdef"
        gemini_usage.record_gemini_usage(
            "chatbot", "m", "auth_error",
            error=f"failed https://example.test/?key={raw_key} api_key={raw_key} " + ("x" * 400),
            db_path=self.db_path)
        row = self.rows()[0]
        self.assertNotIn(raw_key, row["error"])
        self.assertIn("[redacted]", row["error"])
        self.assertLessEqual(len(row["error"]), 300)

    def test_record_never_raises_on_bad_db_path_or_input(self):
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        # 부모가 파일인 경로 · 디렉터리 경로 · 값이 이상한 토큰/지연 모두 예외 없이 False 또는 True
        self.assertFalse(gemini_usage.record_gemini_usage("chatbot", "m", "ok", db_path=blocker / "x.db"))
        self.assertFalse(gemini_usage.record_gemini_usage("chatbot", "m", "ok", db_path=Path(self.tmp.name)))
        self.assertTrue(gemini_usage.record_gemini_usage(
            "chatbot", "m", "ok", usage_metadata="not-a-dict", latency_ms="bad", db_path=self.db_path))
        self.assertEqual((self.rows()[0]["prompt_tokens"], self.rows()[0]["latency_ms"]), (0, 0))
        # 기본 경로에 photo_index.db 가 없으면 새로 만들지 않고 건너뜁니다
        missing = Path(self.tmp.name) / "missing" / "photo_index.db"
        with mock.patch.object(gemini_usage, "_default_db_path", return_value=missing):
            self.assertFalse(gemini_usage.record_gemini_usage("chatbot", "m", "ok"))
        self.assertFalse(missing.exists())

    def test_summary_aggregates_by_feature_and_model_with_days_and_limit(self):
        base = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)

        def ts(delta):
            return (base - delta).isoformat(timespec="seconds")

        gemini_usage.record_gemini_usage("photo_analyze", "m1", "ok",
                                         usage_metadata={"promptTokenCount": 100, "candidatesTokenCount": 50,
                                                         "totalTokenCount": 150},
                                         latency_ms=1000, created_at=ts(timedelta(hours=5)), db_path=self.db_path)
        gemini_usage.record_gemini_usage("photo_analyze", "m1", "error", latency_ms=500,
                                         error="HTTP 500", created_at=ts(timedelta(hours=4)), db_path=self.db_path)
        gemini_usage.record_gemini_usage("photo_analyze", "m2", "rate_limit",
                                         created_at=ts(timedelta(hours=3)), db_path=self.db_path)
        gemini_usage.record_gemini_usage("chatbot", "m2", "ok",
                                         usage_metadata={"promptTokenCount": 10, "candidatesTokenCount": 20,
                                                         "totalTokenCount": 30},
                                         latency_ms=300, created_at=ts(timedelta(hours=2)), db_path=self.db_path)
        gemini_usage.record_gemini_usage("post_hide", "m1", "auth_error",
                                         created_at=ts(timedelta(hours=1)), db_path=self.db_path)
        gemini_usage.record_gemini_usage("chatbot", "m1", "ok",
                                         usage_metadata={"promptTokenCount": 999, "candidatesTokenCount": 999,
                                                         "totalTokenCount": 1998},
                                         created_at=ts(timedelta(days=40)), db_path=self.db_path)   # 기간 밖

        conn = pix.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            s = gemini_usage.gemini_usage_summary(conn, days=30, limit=50, now=base)
            self.assertEqual(s["total_calls"], 5)
            self.assertEqual((s["ok"], s["error"], s["rate_limit"], s["auth_error"]), (2, 1, 1, 1))
            self.assertEqual((s["prompt_tokens"], s["output_tokens"], s["total_tokens"]), (110, 70, 180))
            feat = {f["feature"]: f for f in s["by_feature"]}
            self.assertEqual(feat["photo_analyze"]["calls"], 3)
            self.assertEqual((feat["photo_analyze"]["ok"], feat["photo_analyze"]["error"],
                              feat["photo_analyze"]["rate_limit"]), (1, 1, 1))
            self.assertEqual(feat["photo_analyze"]["total_tokens"], 150)
            self.assertEqual(feat["chatbot"]["total_tokens"], 30)
            self.assertEqual(feat["post_hide"]["auth_error"], 1)
            model = {m["model"]: m for m in s["by_model"]}
            self.assertEqual(model["m1"]["calls"], 3)   # 기간 밖 chatbot(m1) 제외
            self.assertEqual(model["m2"]["calls"], 2)
            self.assertEqual(model["m2"]["total_tokens"], 30)
            # recent: 최신순, limit 적용
            self.assertEqual(len(s["recent"]), 5)
            self.assertEqual(s["recent"][0]["feature"], "post_hide")
            self.assertEqual(s["recent"][-1]["feature"], "photo_analyze")
            limited = gemini_usage.gemini_usage_summary(conn, days=30, limit=2, now=base)
            self.assertEqual([r["feature"] for r in limited["recent"]], ["post_hide", "chatbot"])
            # 기간 더 길게 보면 오래된 chatbot 도 포함
            wide = gemini_usage.gemini_usage_summary(conn, days=60, limit=50, now=base)
            self.assertEqual(wide["total_calls"], 6)
            self.assertEqual(wide["total_tokens"], 180 + 1998)
        finally:
            conn.close()

    def test_summary_without_table_returns_empty(self):
        empty_db = Path(self.tmp.name) / "empty.db"
        conn = sqlite3.connect(empty_db)
        try:
            s = gemini_usage.gemini_usage_summary(conn, days=30)
            self.assertEqual(s["total_calls"], 0)
            self.assertEqual((s["by_feature"], s["by_model"], s["recent"]), ([], [], []))
        finally:
            conn.close()


class GeminiUsageApiTest(unittest.TestCase):
    """GET /api/admin/gemini-usage — 관리자 전용 + JSON 모양."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        for feature, model, status, tokens, latency in (
            ("photo_analyze", "gemini-3.8-flash", "ok", 150, 1200),
            ("photo_analyze", "gemini-3.8-flash", "rate_limit", 0, 90),
            ("chatbot", "gemini-flash-lite-latest", "ok", 30, 200),
        ):
            conn.execute(
                "INSERT INTO gemini_usage_log (created_at, feature, model, status, prompt_tokens, output_tokens, "
                "total_tokens, latency_ms, ref, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '')",
                (pix.now_iso(), feature, model, status, tokens // 3, tokens - tokens // 3, tokens, latency))
        conn.commit()
        conn.close()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        db_path = self.db_path

        def fresh_db():
            return pix.connect(db_path), {"media": [], "db_path": db_path}

        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def make_user(self):
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def test_non_admin_and_role_user_get_403_admin_required(self):
        for who in ("anonymous", "user"):
            if who == "user":
                self.make_user()
            else:
                self.make_admin(False)
            with self.subTest(who=who):
                resp = self.call("get", "/api/admin/gemini-usage")
                self.assertEqual(resp.status_code, 403)
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_admin_gets_summary_json(self):
        self.make_admin(True)
        resp = self.call("get", "/api/admin/gemini-usage?days=30&limit=2")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("days"), 30)
        summary = data.get("summary") or {}
        self.assertEqual(summary.get("total_calls"), 3)
        self.assertEqual((summary.get("ok"), summary.get("rate_limit")), (2, 1))
        self.assertEqual(summary.get("total_tokens"), 180)
        self.assertEqual(summary.get("days"), 30)
        self.assertEqual({f["feature"] for f in data.get("by_feature", [])}, {"photo_analyze", "chatbot"})
        self.assertEqual({m["model"] for m in data.get("by_model", [])},
                         {"gemini-3.8-flash", "gemini-flash-lite-latest"})
        self.assertEqual(len(data.get("recent", [])), 2)
        self.assertEqual(set(data["recent"][0]), {
            "id", "created_at", "feature", "model", "status", "prompt_tokens", "output_tokens",
            "total_tokens", "latency_ms", "ref", "error"})

    def test_admin_bad_params_and_missing_db_are_safe(self):
        self.make_admin(True)
        resp = self.call("get", "/api/admin/gemini-usage?days=abc&limit=xyz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json().get("days"), 30)
        with mock.patch.object(photos, "_db", return_value=(None, {})):
            resp = self.call("get", "/api/admin/gemini-usage")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data["summary"]["total_calls"], 0)
        self.assertEqual((data["by_feature"], data["by_model"], data["recent"]), ([], [], []))


class LoadTruncatedImagesTest(unittest.TestCase):
    """ImageFile.LOAD_TRUNCATED_IMAGES — 기본 False 유지 + 썸네일 생성 때만 잘린 이미지 폴백 복구."""

    @staticmethod
    def noisy_jpeg(size=300):
        from PIL import Image
        rng = random.Random(1)
        img = Image.new("RGB", (size, size))
        px = img.load()
        for y in range(size):
            for x in range(size):
                px[x, y] = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        return buf.getvalue()

    def setUp(self):
        from PIL import ImageFile
        self._prev_flag = ImageFile.LOAD_TRUNCATED_IMAGES

    def tearDown(self):
        from PIL import ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = self._prev_flag

    def test_modules_keep_default_false(self):
        from PIL import ImageFile
        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)
        for mod in (pix, photo_ai, photos, faces_api):
            self.assertIsNotNone(mod)
        for rel in ("tools/photo_ai.py", "web-dashboard/photos.py", "web-dashboard/faces.py",
                    "tools/post_day_linker.py"):
            source = (WEB_DASHBOARD_DIR.parent / rel).read_text(encoding="utf-8")
            self.assertNotIn("LOAD_TRUNCATED_IMAGES = True", source,
                             f"{rel} 이 전역 LOAD_TRUNCATED_IMAGES 를 True 로 바꾸면 안 됩니다")

    def test_truncated_jpeg_raises_by_default_and_context_restores_flag(self):
        from PIL import Image, ImageFile
        data = self.noisy_jpeg()
        truncated = data[: int(len(data) * 0.6)]

        # 기본(Pillow 설정 꺼짐)에서는 OSError: image file is truncated
        with self.assertRaises(OSError) as ctx:
            with Image.open(io.BytesIO(truncated)) as im:
                im.load()
        self.assertIn("truncated", str(ctx.exception).lower())

        # allow_truncated_images() 안에서만 열리고, 나오면 원래 값(False)으로 복원
        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)
        with pix.allow_truncated_images():
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, True)
            with Image.open(io.BytesIO(truncated)) as im:
                im.load()
                self.assertEqual(im.size, (300, 300))
        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

        # 안에서 예외가 나도 finally 로 복원
        with self.assertRaises(RuntimeError):
            with pix.allow_truncated_images():
                raise RuntimeError("boom")
        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

    def test_allow_truncated_images_serializes_threads_and_restores_flag(self):
        import threading
        from PIL import ImageFile
        guard = threading.Lock()
        state = {"active": 0, "max": 0}
        errors = []

        def worker():
            try:
                with pix.allow_truncated_images():
                    with guard:
                        state["active"] += 1
                        state["max"] = max(state["max"], state["active"])
                    time.sleep(0.02)
                    if ImageFile.LOAD_TRUNCATED_IMAGES is not True:
                        errors.append("flag off inside context")
                    with guard:
                        state["active"] -= 1
            except Exception as exc:   # pragma: no cover
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(state["max"], 1)   # Lock 으로 한 번에 하나만 켭니다
        self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

    def test_make_thumbnail_recovers_truncated_jpeg_and_restores_flag(self):
        from PIL import Image, ImageFile
        data = self.noisy_jpeg()
        truncated = data[: int(len(data) * 0.6)]
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "truncated.jpg"
            src.write_bytes(truncated)
            dest = Path(tmp) / "thumb.jpg"
            out = pix.make_thumbnail(str(src), str(dest), "s", 0)
            self.assertEqual(Path(out), dest)
            self.assertTrue(dest.is_file())
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)
            with Image.open(dest) as thumb:
                self.assertEqual(thumb.format, "JPEG")
                self.assertLessEqual(max(thumb.size), pix.THUMB_SIZES["s"])

    def test_analyze_image_keeps_truncated_error(self):
        from PIL import ImageFile
        data = self.noisy_jpeg()
        truncated = data[: int(len(data) * 0.6)]
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "truncated.jpg"
            src.write_bytes(truncated)
            meta = pix.analyze_image(str(src), ".jpg")
            self.assertIn("error", meta)
            self.assertIn("truncated", meta["error"].lower())
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

    def test_corrupt_files_still_fail_in_make_thumbnail(self):
        from PIL import ImageFile
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "thumb.jpg"
            garbage = Path(tmp) / "garbage.jpg"
            garbage.write_bytes(b"this is definitely not an image\n" * 20)
            with self.assertRaises(Exception):
                pix.make_thumbnail(str(garbage), str(dest), "s", 0)
            self.assertFalse(dest.exists())
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

            # True 로도 못 여는 파일(그림 데이터가 거의 없는 머리만 남은 파일)은 기존처럼 실패
            header_only = Path(tmp) / "header_only.jpg"
            header_only.write_bytes(self.noisy_jpeg()[:30])
            with self.assertRaises(Exception):
                pix.make_thumbnail(str(header_only), str(dest), "s", 0)
            self.assertFalse(dest.exists())
            self.assertIs(ImageFile.LOAD_TRUNCATED_IMAGES, False)

    def test_non_image_garbage_still_errors_in_prepare_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "garbage.jpg"
            src.write_bytes(b"this is definitely not an image\n" * 20)
            with self.assertRaises(Exception):
                photo_ai.prepare_image(str(src), 100)


class GeminiCallerWiringTest(unittest.TestCase):
    """호출 배선: photo_ai 텍스트 · photo_dedupe · autopilot 소스 확인."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.close()

    def _rows(self):
        conn = pix.connect(self.db_path)
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM gemini_usage_log ORDER BY id")]
        finally:
            conn.close()

    @staticmethod
    def _fake_response(status, payload, text=""):
        resp = mock.Mock(status_code=status, text=text)
        resp.json.return_value = payload
        return resp

    def test_photo_ai_text_records_feature_and_tokens(self):
        resp = self._fake_response(200, {
            "candidates": [{"content": {"parts": [{"text": '{"hide": []}'}]}}],
            "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 8, "totalTokenCount": 48},
        })
        cfg = {"gemini_models": ["gemini-3.8-flash"]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}), \
                mock.patch.object(gemini_usage, "_default_db_path", return_value=self.db_path), \
                mock.patch("requests.post", return_value=resp), \
                mock.patch.object(gemini_status, "record"):
            text, model = photo_ai.ask_text(cfg, "프롬프트", engine="gemini", feature="post_hide")
        self.assertEqual((text, model), ('{"hide": []}', "gemini-3.8-flash"))
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["feature"], rows[0]["model"], rows[0]["status"]),
                         ("post_hide", "gemini-3.8-flash", "ok"))
        self.assertEqual((rows[0]["prompt_tokens"], rows[0]["output_tokens"], rows[0]["total_tokens"]), (40, 8, 48))

    def test_photo_ai_rejects_and_records_rate_limit_and_auth_error(self):
        cfg = {"gemini_models": ["gemini-3.8-flash"]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}), \
                mock.patch.object(gemini_usage, "_default_db_path", return_value=self.db_path), \
                mock.patch("requests.post", return_value=self._fake_response(429, {})), \
                mock.patch.object(gemini_status, "record"):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._ask_gemini_text(cfg, "p", "s")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}), \
                mock.patch.object(gemini_usage, "_default_db_path", return_value=self.db_path), \
                mock.patch("requests.post", return_value=self._fake_response(401, {})), \
                mock.patch.object(gemini_status, "record"):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._ask_gemini_text(cfg, "p", "s")
        rows = self._rows()
        self.assertEqual([r["status"] for r in rows], ["rate_limit", "auth_error"])
        self.assertTrue(all(r["feature"] == "text" for r in rows))

    def test_photo_dedupe_records_usage(self):
        resp = self._fake_response(200, {
            "candidates": [{"content": {"parts": [{"text": '{"decisions": []}'}]}}],
            "usageMetadata": {"promptTokenCount": 70, "candidatesTokenCount": 12, "totalTokenCount": 82},
        })
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}), \
                mock.patch.object(gemini_usage, "_default_db_path", return_value=self.db_path), \
                mock.patch("requests.post", return_value=resp), \
                mock.patch.object(gemini_status, "record"):
            data, model = photo_dedupe._gemini("프롬프트", ["gemini-flash-lite-latest"], ref="groups:1")
        self.assertEqual(data, {"decisions": []})
        self.assertEqual(model, "gemini-flash-lite-latest")
        row = self._rows()[0]
        self.assertEqual((row["feature"], row["status"], row["total_tokens"], row["ref"]),
                         ("photo_dedupe", "ok", 82, "groups:1"))

    def test_chatbot_autopilot_sources_wire_gemini_usage(self):
        for name in ("autopilot.py", "autopilot_v2.py"):
            source = (CHATBOT_DIR / name).read_text(encoding="utf-8")
            self.assertIn("import gemini_usage", source, name)
            self.assertIn('record_gemini_usage("chatbot"', source, name)
            self.assertIn("gemini_status.record(target_model, response)", source, name)


class DashboardTemplateGeminiUsageTest(unittest.TestCase):
    """dashboard.html: 📊 Gemini API 사용 히스토리 패널이 Settings 탭 관리자 블록 안에 있습니다."""

    def test_template_wires_gemini_usage_panel_inside_admin_settings(self):
        html = TEMPLATE
        for needle in (
            'id="geminiUsageBox"', "📊 Gemini API 사용 히스토리", 'id="geminiUsageSummary"',
            'id="geminiUsageRefreshBtn"', "🔄 새로고침", 'id="geminiUsageByFeature"',
            'id="geminiUsageTableWrap"', "loadGeminiUsage()", "onGeminiUsageToggle(this)",
            "renderGeminiUsage(", "/api/admin/gemini-usage", "GEMINI_FEATURE_LABELS",
            "시각", "기능", "모델", "상태", "토큰", "지연",
        ):
            self.assertIn(needle, html, f"템플릿에 {needle!r} 가 없습니다")
        self.assertEqual(html.count('id="geminiUsageBox"'), 1)
        box = html.index('id="geminiUsageBox"')
        settings = html.index('id="tab-settings"')
        self.assertLess(settings, box, "#geminiUsageBox 가 Settings 탭 밖에 있습니다")
        open_if = html.rfind("{% if is_admin_user %}", 0, box)
        close_if = html.index("{% endif %}", open_if)
        self.assertLess(open_if, box)
        self.assertLess(box, close_if, "#geminiUsageBox 가 관리자 전용 블록 밖에 있습니다")


if __name__ == "__main__":
    unittest.main()
