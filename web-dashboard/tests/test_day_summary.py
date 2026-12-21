#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""'그날의 요약(AI)' 캐시·생성·민감 사진 제외 + 'AI 분석 실패: Unauthorized' 회귀 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import json
import os
import stat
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
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"


class DaySummaryApiTest(unittest.TestCase):
    """실제 Flask test client 로 /api/photos/day-summary/<day> 와 /analyze 를 부릅니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        self._n = 0
        self.sensitive_id = self.add_photo("민감한 사진 설명은 요약에 들어가면 안 됩니다", ["민감태그"],
                                           sensitive=True, file_name="SECRET_0001.JPG", taken=f"{DAY}T07:00:00")
        self.park_id = self.add_photo("가족이 공원 벤치에 앉아 웃고 있다", ["가족", "공원"],
                                      file_name="IMG_0001.JPG", taken=f"{DAY}T09:12:00")
        self.dinner_id = self.add_photo("저녁으로 김치찌개와 계란말이를 차렸다", ["김치찌개"],
                                        file_name="IMG_0002.JPG", taken=f"{DAY}T19:30:00")
        self.no_caption_id = self.add_photo(None, [], file_name="IMG_0003.JPG", taken=f"{DAY}T21:05:00")
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": []}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        for p in (
            mock.patch.object(photos, "_db", side_effect=fresh_db),
            mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://llm/v1"}),
        ):
            p.start()
            self.addCleanup(p.stop)

    # ---- 도우미 ----

    def add_photo(self, caption, tags, *, sensitive=False, file_name="IMG.JPG", taken=None):
        self._n += 1
        sha = hashlib.sha256(f"day-summary-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken or f"{DAY}T12:00:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"{DAY}/{file_name}", file_name))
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

    # ---- 그날의 요약 (AI) ----

    def test_get_without_summary_reports_current_photo_count_without_sensitive(self):
        data = self.call("get", f"/api/photos/day-summary/{DAY}").get_json()
        self.assertIsNone(data["summary"])
        self.assertEqual(data["current_photo_count"], 3)   # 민감 사진 1장은 빠짐
        self.assertFalse(data["stale"])

    def test_post_requires_admin_and_returns_clear_code_not_bare_unauthorized(self):
        resp = self.call("post", f"/api/photos/day-summary/{DAY}", json={})
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data["code"], "admin_required")
        self.assertIn("관리자 로그인", data["error"])
        self.assertNotEqual(data["error"], "Unauthorized")

    def test_generate_uses_non_sensitive_photos_and_caches(self):
        self.make_admin()
        fake = mock.Mock(return_value=("오늘은 가족과 공원에 다녀왔다. 저녁에는 따뜻한 집밥을 먹었다.", "test-model"))
        with mock.patch.object(photo_ai, "summarize_day", fake):
            resp = self.call("post", f"/api/photos/day-summary/{DAY}", json={})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data["summary"], "오늘은 가족과 공원에 다녀왔다. 저녁에는 따뜻한 집밥을 먹었다.")
            self.assertEqual(data["photo_count"], 3)
            self.assertEqual(data["model"], "test-model")
            self.assertFalse(data["stale"])
            fake.assert_called_once()
            cfg, day, material, count = fake.call_args.args
            self.assertEqual(day, DAY)
            self.assertEqual(count, 3)
            self.assertEqual(cfg["base_url"], "http://llm/v1")

        # 민감 사진의 설명·태그·파일 이름은 재료에 들어가지 않습니다
        self.assertIn("가족이 공원 벤치에 앉아 웃고 있다", material)
        self.assertIn("저녁으로 김치찌개와 계란말이를 차렸다", material)
        self.assertIn("태그: 가족, 공원", material)
        self.assertIn("09:12", material)
        self.assertIn("IMG_0003.JPG", material)          # AI 설명이 없는 사진은 파일 이름으로
        self.assertNotIn("민감한 사진 설명", material)
        self.assertNotIn("민감태그", material)
        self.assertNotIn("SECRET_0001.JPG", material)

        # 두 번째에는 AI 를 다시 부르지 않고 저장된 요약을 그대로 돌려줍니다 (관리자가 아니어도 읽힘)
        self.make_admin(False)
        fake.reset_mock()
        with mock.patch.object(photo_ai, "summarize_day", fake):
            got = self.call("get", f"/api/photos/day-summary/{DAY}").get_json()
            self.assertEqual(got["summary"], data["summary"])
            self.assertEqual(got["photo_count"], 3)
            fake.assert_not_called()

    def test_recalculate_updates_cached_summary(self):
        self.make_admin()
        with mock.patch.object(photo_ai, "summarize_day", return_value=("첫 요약.", "m1")):
            self.assertEqual(self.call("post", f"/api/photos/day-summary/{DAY}", json={}).status_code, 200)
        with mock.patch.object(photo_ai, "summarize_day", return_value=("다시 쓴 요약.", "m2")) as fake:
            data = self.call("post", f"/api/photos/day-summary/{DAY}", json={}).get_json()
            self.assertEqual(data["summary"], "다시 쓴 요약.")
            self.assertEqual(data["model"], "m2")
            self.assertEqual(fake.call_count, 1)

    def test_stale_flag_when_photos_change_after_summary(self):
        self.make_admin()
        with mock.patch.object(photo_ai, "summarize_day", return_value=("요약.", "m")):
            self.call("post", f"/api/photos/day-summary/{DAY}", json={})
        self.add_photo("새로 추가된 저녁 산책 사진", ["산책"], file_name="IMG_0004.JPG")
        data = self.call("get", f"/api/photos/day-summary/{DAY}").get_json()
        self.assertTrue(data["stale"])
        self.assertEqual(data["photo_count"], 3)
        self.assertEqual(data["current_photo_count"], 4)
        with mock.patch.object(photo_ai, "summarize_day", return_value=("새 사진까지 넣은 요약.", "m")) as fake:
            data = self.call("post", f"/api/photos/day-summary/{DAY}", json={}).get_json()
            self.assertFalse(data["stale"])
            self.assertEqual(data["photo_count"], 4)
            self.assertIn("새로 추가된 저녁 산책 사진", fake.call_args.args[2])

    def test_post_without_photos_returns_400(self):
        self.make_admin()
        resp = self.call("post", "/api/photos/day-summary/1999-01-01", json={})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("사진이 없습니다", resp.get_json()["error"])

    def test_llm_error_keeps_existing_summary(self):
        self.make_admin()
        with mock.patch.object(photo_ai, "summarize_day", return_value=("처음 요약.", "m")):
            self.call("post", f"/api/photos/day-summary/{DAY}", json={})
        with mock.patch.object(photo_ai, "summarize_day",
                               side_effect=photo_ai.LLMError("토큰이 거부됐습니다 (401): nope", fatal=True)):
            resp = self.call("post", f"/api/photos/day-summary/{DAY}", json={})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("토큰이 거부", resp.get_json()["error"])
        data = self.call("get", f"/api/photos/day-summary/{DAY}").get_json()
        self.assertEqual(data["summary"], "처음 요약.")

    def test_invalid_day_returns_400(self):
        resp = self.call("get", "/api/photos/day-summary/not-a-day")
        self.assertEqual(resp.status_code, 400)

    # ---- AI 분석 Unauthorized 회귀 ----

    def test_analyze_non_admin_returns_admin_required_not_unauthorized(self):
        resp = self.call("post", f"/api/photos/{self.park_id}/analyze", json={"engine": "local"})
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data["code"], "admin_required")
        self.assertIn("관리자 로그인", data["error"])
        self.assertNotEqual(data["error"], "Unauthorized")   # 예전의 'AI 분석 실패: Unauthorized' 재발 방지

    def test_analyze_admin_calls_photo_ai(self):
        self.make_admin()
        fake_analyze = mock.Mock()
        with mock.patch.object(photos, "_source_path", return_value=Path("/tmp/does-not-matter.jpg")), \
                mock.patch.object(photo_ai, "pick_model", return_value="vision-model"), \
                mock.patch.object(photo_ai, "analyze_photo", fake_analyze), \
                mock.patch.object(photo_ai, "photo_ai_info", return_value={"caption": "새 설명", "tags": ["공원"]}):
            resp = self.call("post", f"/api/photos/{self.park_id}/analyze", json={"engine": "local", "comment": "공원이야"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ai"]["caption"], "새 설명")
        fake_analyze.assert_called_once()
        args = fake_analyze.call_args.args
        self.assertEqual(args[2], self.park_id)
        self.assertEqual(args[4], "vision-model")
        self.assertEqual(args[5], "공원이야")


class SummarizeDayTest(unittest.TestCase):
    """photo_ai.summarize_day 가 기존 LLM Dashboard 설정(_request)을 쓰고 응답을 정리하는지."""

    def test_uses_chat_completions_and_cleans_reply(self):
        cfg = {"base_url": "http://192.168.0.52:8770/v1", "token": "t"}
        reply = {"choices": [{"message": {"content": "<think>음…</think>\n```\n“오늘은 가족과 공원에 다녀왔다. 날씨가 좋았다.”\n- 즐거운 하루였다.\n```"}}]}
        with mock.patch.object(photo_ai, "pick_model", return_value="vision-model") as pick, \
                mock.patch.object(photo_ai, "_request", return_value=reply) as req:
            text, model = photo_ai.summarize_day(cfg, DAY, "09:12 · 가족이 공원에 있다", 3)
        pick.assert_called_once_with(cfg)
        args = req.call_args.args
        self.assertEqual(args[:3], (cfg, "POST", "/chat/completions"))
        body = req.call_args.kwargs["json"]
        self.assertEqual(body["model"], "vision-model")
        self.assertEqual(body["messages"][0]["content"], photo_ai.DAY_SUMMARY_SYSTEM_PROMPT)
        self.assertIn("2026-12-18", body["messages"][1]["content"])
        self.assertIn("3장", body["messages"][1]["content"])
        self.assertIn("가족이 공원에 있다", body["messages"][1]["content"])
        self.assertEqual(text, "오늘은 가족과 공원에 다녀왔다. 날씨가 좋았다. 즐거운 하루였다.")
        self.assertEqual(model, "vision-model")

    def test_empty_reply_raises_llm_error(self):
        with mock.patch.object(photo_ai, "pick_model", return_value="m"), \
                mock.patch.object(photo_ai, "_request", return_value={"choices": [{"message": {"content": "  "}}]}):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai.summarize_day({}, DAY, "x", 1)


class FlaskSecretKeyTest(unittest.TestCase):
    """FLASK_SECRET_KEY 가 없어도 재시작마다 세션이 풀리지 않게 만든 키를 다시 씁니다."""

    def test_generated_key_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FLASK_SECRET_KEY": ""}):
            path = Path(tmp) / "credentials" / "flask_secret_key"
            first = dashboard_app.load_flask_secret_key(path)
            second = dashboard_app.load_flask_secret_key(path)
            self.assertEqual(first, second)
            self.assertGreaterEqual(len(first), 32)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), first)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_env_key_wins(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FLASK_SECRET_KEY": "from-env"}):
            path = Path(tmp) / "flask_secret_key"
            self.assertEqual(dashboard_app.load_flask_secret_key(path), "from-env")
            self.assertFalse(path.exists())

    def test_app_secret_key_is_not_random_per_process_when_saved(self):
        # 모듈이 이미 읽은 키가 credentials 파일에 저장돼 다시 시작해도 같은 값이어야 합니다
        self.assertTrue(dashboard_app.app.secret_key)
        if not os.getenv("FLASK_SECRET_KEY", "").strip():
            self.assertEqual(dashboard_app.app.secret_key,
                             dashboard_app.FLASK_SECRET_FILE.read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    unittest.main()
