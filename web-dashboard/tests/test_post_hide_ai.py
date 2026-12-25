#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""비추억 글(착장·쇼핑·리뷰 등) 자동 숨김 후보 — CLI 도구 · 관리자 API 회귀 테스트

- tools/post_hide_ai.py: 직접 숨긴 글(is_hidden=1)을 few-shot 예시로 AI 가 비추억 글 후보를 찾습니다.
  기본은 미리보기(--dry-run)이고 --apply 일 때만 posts.is_hidden 을 바꿉니다.
- web-dashboard: POST /api/posts/hide-candidates (관리자 미리보기), POST /api/posts/bulk-hide (관리자 일괄 숨김)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_ai  # noqa: E402
import post_hide_ai  # noqa: E402
import gemini_status  # noqa: E402


def create_archive_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT, url TEXT UNIQUE, platform TEXT, media_name TEXT,
            category TEXT, keywords TEXT, tags TEXT, summary TEXT, comment TEXT,
            is_hidden BOOLEAN DEFAULT 0, published_date TEXT, created_at TEXT
        )
    """)
    conn.execute("CREATE TABLE post_bodies (url TEXT PRIMARY KEY, body TEXT NOT NULL DEFAULT '', updated_at TEXT)")
    conn.commit()
    conn.close()


def add_post(path_or_conn, title, *, platform="NaverBlog", category="", keywords="", body="",
             hidden=0, published="2024-05-05T09:00:00", url=None, created=None):
    own = not isinstance(path_or_conn, sqlite3.Connection)
    conn = sqlite3.connect(path_or_conn) if own else path_or_conn
    conn.row_factory = sqlite3.Row
    cur = conn.execute(
        "INSERT INTO posts (title, url, platform, media_name, category, keywords, tags, published_date, created_at, is_hidden) "
        "VALUES (?, ?, ?, '프랑클러의 기록', ?, ?, ?, ?, ?, ?)",
        (title, url or f"https://example.com/{abs(hash((title, published))) % 10**9}", platform, category,
         keywords, "", published, created or published, hidden))
    pid = cur.lastrowid
    if body:
        conn.execute("INSERT OR REPLACE INTO post_bodies (url, body, updated_at) VALUES "
                     "((SELECT url FROM posts WHERE id = ?), ?, '2024-05-05')", (pid, body))
    conn.commit()
    if own:
        conn.close()
    return pid


class ArchiveDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "archive_index.db"
        create_archive_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        self.example1 = add_post(conn, "오늘의 착장 — 가을 데일리룩", platform="NaverBlog", category="패션",
                                 body="가디건에 청바지 조합. 오늘 입은 옷 정리.", hidden=1, published="2024-09-01T08:00:00")
        self.example2 = add_post(conn, "무선청소기 솔직 후기", platform="Tistory", category="리뷰",
                                 body="구매처와 할인 쿠폰 링크입니다.", hidden=1, published="2024-09-02T08:00:00")
        # 후보가 되는 글들은 네이버 블로그가 아닌 플랫폼 글입니다 (네이버 블로그는 후보에서 항상 제외)
        self.outfit = add_post(conn, "겨울 코디 3종 추천", platform="Tistory", category="패션", keywords="코디,착장",
                               body="패딩과 니트를 매치한 겨울 착장.", published="2024-12-01T10:00:00")
        self.birthday = add_post(conn, "선우 생일 파티", platform="Blogger", category="일상", keywords="가족,생일",
                                 body="가족이 케이크를 들고 생일을 축하했다. 선우가 좋아했다.",
                                 published="2024-12-02T19:00:00")
        self.info = add_post(conn, "환율 계산기 링크 모음", platform="GitHubPages", category="정보", body="자주 쓰는 환율 사이트 링크.",
                             published="2024-12-03T11:00:00")
        self.jeju = add_post(conn, "제주 바다와 가족 여행", platform="Tistory", category="여행", body="제주도 바다를 보며 가족과 산책했다.",
                             published="2024-12-04T15:00:00")
        self.untitled = add_post(conn, "", category="기타", body="제목 없음", published="2024-12-05T15:00:00")
        # 숨기지 않은 네이버 블로그 글들 — 플랫폼 대소문자·표기와 URL 형태가 달라도 모두 후보에서 제외되어야 합니다
        self.naver_outfit = add_post(conn, "네이버 블로그 겨울 착장", platform="NaverBlog", category="패션",
                                     body="네이버 블로그에 올린 겨울 코디.", url="https://blog.naver.com/boyinblue/223456701",
                                     published="2024-12-07T10:00:00")
        self.naver_lower = add_post(conn, "네이버 소문자 플랫폼 글", platform="naver_blog", category="일상",
                                    body="소문자 플랫폼 표기 글.", url="https://example.com/naver-lower",
                                    published="2024-12-06T10:00:00")
        self.naver_url = add_post(conn, "URL만 네이버 블로그", platform="기타", category="정보",
                                  body="플랫폼은 기타지만 주소가 네이버 블로그.", url="https://m.blog.naver.com/boyinblue/223456703",
                                  published="2024-12-06T12:00:00")
        conn.commit()
        conn.close()

    def archive_conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def hidden_flags(self):
        conn = self.archive_conn()
        try:
            return {r["id"]: r["is_hidden"] for r in conn.execute("SELECT id, is_hidden FROM posts")}
        finally:
            conn.close()


class PostHideAiModuleTest(ArchiveDbCase):
    def test_load_examples_only_hidden_posts_newest_first(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            examples = post_hide_ai.load_examples(conn)
        finally:
            conn.close()
        self.assertEqual([e["id"] for e in examples], [self.example2, self.example1])
        self.assertIn("무선청소기", examples[0]["title"])
        self.assertIn("할인 쿠폰", examples[0]["excerpt"])

    def test_list_candidates_excludes_hidden_and_untitled(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            posts = post_hide_ai.list_candidates(conn)
        finally:
            conn.close()
        ids = [p["id"] for p in posts]
        self.assertEqual(ids, [self.jeju, self.info, self.birthday, self.outfit])   # 최신 발행순
        self.assertNotIn(self.example1, ids)
        self.assertNotIn(self.untitled, ids)

    def test_list_candidates_excludes_naver_blog_posts(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            posts = post_hide_ai.list_candidates(conn)
            newest_one = post_hide_ai.list_candidates(conn, limit=1)
            only_naver_ids = post_hide_ai.list_candidates(conn, post_ids=[self.naver_outfit, self.naver_lower, self.naver_url])
        finally:
            conn.close()
        ids = [p["id"] for p in posts]
        for nid in (self.naver_outfit, self.naver_lower, self.naver_url):
            self.assertNotIn(nid, ids)
        # 네이버 블로그 글은 limit 자리도 차지하지 않습니다 (최신 글이어도 제외)
        self.assertEqual([p["id"] for p in newest_one], [self.jeju])
        # --ids 로 직접 지목해도 네이버 블로그 글은 후보가 되지 않습니다
        self.assertEqual(only_naver_ids, [])
        self.assertTrue(post_hide_ai.is_naver_blog("NaverBlog", "https://example.com/x"))
        self.assertTrue(post_hide_ai.is_naver_blog("naver", ""))
        self.assertTrue(post_hide_ai.is_naver_blog("NAVER_BLOG", ""))
        self.assertTrue(post_hide_ai.is_naver_blog("기타", "https://m.blog.naver.com/boyinblue/1"))
        self.assertFalse(post_hide_ai.is_naver_blog("Tistory", "https://frankler.tistory.com/1"))
        self.assertFalse(post_hide_ai.is_naver_blog("Blogger", "https://esregnet0409.blogspot.com/1"))

    def test_hidden_naver_blog_post_stays_as_example(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            examples = post_hide_ai.load_examples(conn)
        finally:
            conn.close()
        by_id = {e["id"]: e for e in examples}
        # 예전에 직접 숨긴 네이버 블로그 글(example1)은 few-shot 예시로 그대로 유지됩니다
        self.assertIn(self.example1, by_id)
        self.assertEqual(by_id[self.example1]["platform"], "NaverBlog")
        self.assertIn(self.example2, by_id)
        # 아직 숨기지 않은 네이버 블로그 글은 예시도 후보도 아닙니다
        for nid in (self.naver_outfit, self.naver_lower, self.naver_url):
            self.assertNotIn(nid, by_id)

    def test_build_prompt_has_guide_examples_posts_and_format(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            examples = post_hide_ai.load_examples(conn)
            posts = post_hide_ai.list_candidates(conn, limit=2)
        finally:
            conn.close()
        prompt = post_hide_ai.build_prompt(examples, posts)
        self.assertIn("추억과 무관한 글", prompt)
        self.assertIn("사용자가 직접 숨김 처리한 글 예시", prompt)
        self.assertIn("오늘의 착장 — 가을 데일리룩", prompt)
        self.assertIn("무선청소기 솔직 후기", prompt)
        self.assertIn("제주 바다와 가족 여행", prompt)
        # 판단할 글 목록에는 네이버 블로그 글이 섞이지 않습니다
        for naver_title in ("네이버 블로그 겨울 착장", "네이버 소문자 플랫폼 글", "URL만 네이버 블로그"):
            self.assertNotIn(naver_title, prompt)
        self.assertIn(f"id={self.jeju}", prompt)
        self.assertIn('"hide"', prompt)
        self.assertIn('"confidence"', prompt)
        self.assertIn("본문 발췌", prompt)

    def test_parse_hide_response_variants(self):
        text = "```json\n" + json.dumps({
            "hide": [
                {"id": self.outfit, "confidence": 0.93, "reason": "착장·코디 소개"},
                {"id": self.info, "confidence": "80%", "reason": "정보성 링크"},
                {"id": 999999, "confidence": 0.99, "reason": "없는 글"},
                {"id": self.outfit, "confidence": 0.40, "reason": "중복은 높은 값 유지"},
                "not-a-dict", {"id": "bad"},
            ]
        }, ensure_ascii=False) + "\n```"
        hits = {h["id"]: h for h in post_hide_ai.parse_hide_response(text, [self.outfit, self.info])}
        self.assertEqual(set(hits), {self.outfit, self.info})
        self.assertEqual(hits[self.outfit]["confidence"], 0.93)
        self.assertEqual(hits[self.outfit]["reason"], "착장·코디 소개")
        self.assertEqual(hits[self.info]["confidence"], 0.8)

        # 응답이 깨져도 {"id":..,"confidence":..,"reason":..} 조각은 건짐
        broken = '{"hide": [{"id": %d, "confidence": 0.88, "reason": "착장"}, {"id": %d, "conf' % (self.outfit, self.info)
        hits = post_hide_ai.parse_hide_response(broken, [self.outfit, self.info])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], self.outfit)
        self.assertEqual(hits[0]["confidence"], 0.88)

    def test_find_hide_candidates_batches_and_filters_by_confidence(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(prompt)
            hide = []
            if "겨울 코디 3종" in prompt:
                hide.append({"id": self.outfit, "confidence": 0.93, "reason": "착장·코디 소개"})
            if "환율 계산기" in prompt:
                hide.append({"id": self.info, "confidence": 0.62, "reason": "정보성 링크 모음"})
            if "선우 생일 파티" in prompt:
                hide.append({"id": self.birthday, "confidence": 0.10, "reason": "가족 생일 추억"})
            return json.dumps({"hide": hide}, ensure_ascii=False), "gemini-test"

        conn = post_hide_ai.connect(self.db_path)
        try:
            with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
                res = post_hide_ai.find_hide_candidates(conn, {"gemini_models": ["gemini-test"]},
                                                        batch_size=2, min_confidence=0.7)
        finally:
            conn.close()
        self.assertEqual(len(calls), 2)   # 후보 4개를 배치 2개씩
        self.assertNotIn("네이버 블로그 겨울 착장", "".join(calls))
        self.assertEqual(res["examples"], 2)
        self.assertEqual(res["considered"], 4)
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["model"], "gemini-test")
        self.assertEqual([c["id"] for c in res["candidates"]], [self.outfit])   # 0.62·0.10 은 기준 미만
        cand = res["candidates"][0]
        self.assertEqual(cand["title"], "겨울 코디 3종 추천")
        self.assertEqual(cand["reason"], "착장·코디 소개")
        self.assertEqual(cand["confidence"], 0.93)
        self.assertEqual(cand["published_date"], "2024-12-01")
        # 미리보기는 DB 를 바꾸지 않습니다
        self.assertEqual(self.hidden_flags()[self.outfit], 0)

    def test_find_hide_candidates_skips_naver_blog_even_if_list_leaks_it(self):
        # list_candidates 가 어떤 이유로든 네이버 글을 돌려줘도 AI 에 보내지 않고 후보에서 거릅니다
        leaked_posts = [
            {"id": self.naver_outfit, "title": "네이버 블로그 겨울 착장", "platform": "NaverBlog",
             "url": "https://blog.naver.com/boyinblue/223456701", "media_name": "boyinblue", "category": "패션",
             "keywords": "", "tags": "", "published_date": "2024-12-07", "excerpt": "겨울 코디"},
            {"id": self.outfit, "title": "겨울 코디 3종 추천", "platform": "Tistory",
             "url": "https://example.com/outfit", "media_name": "", "category": "패션",
             "keywords": "코디,착장", "tags": "", "published_date": "2024-12-01", "excerpt": "패딩과 니트"},
        ]
        seen = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            seen.append(prompt)
            return json.dumps({"hide": [
                {"id": self.naver_outfit, "confidence": 0.99, "reason": "네이버 착장"},
                {"id": self.outfit, "confidence": 0.90, "reason": "착장·코디 소개"},
            ]}, ensure_ascii=False), "m"

        conn = post_hide_ai.connect(self.db_path)
        try:
            with mock.patch.object(post_hide_ai, "list_candidates", return_value=leaked_posts), \
                    mock.patch.object(photo_ai, "ask_text", fake_ask_text):
                res = post_hide_ai.find_hide_candidates(conn, {"gemini_models": ["m"]}, batch_size=10, min_confidence=0.6)
        finally:
            conn.close()
        self.assertEqual([c["id"] for c in res["candidates"]], [self.outfit])
        self.assertEqual(res["considered"], 1)
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("네이버 블로그 겨울 착장", seen[0])

    def test_set_posts_hidden_updates_only_existing(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            done = post_hide_ai.set_posts_hidden(conn, [self.outfit, 999999])
            self.assertEqual(done, [self.outfit])
            self.assertEqual(self.hidden_flags()[self.outfit], 1)
            self.assertEqual(self.hidden_flags()[self.birthday], 0)
            done = post_hide_ai.set_posts_hidden(conn, [self.outfit], hidden=False)
            self.assertEqual(done, [self.outfit])
            self.assertEqual(self.hidden_flags()[self.outfit], 0)
        finally:
            conn.close()

    def test_cli_default_is_dry_run_and_apply_hides(self):
        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            hide = []
            if "겨울 코디 3종" in prompt:
                hide.append({"id": self.outfit, "confidence": 0.91, "reason": "착장·코디 소개"})
            if "환율 계산기" in prompt:
                hide.append({"id": self.info, "confidence": 0.75, "reason": "정보성 링크 모음"})
            return json.dumps({"hide": hide}, ensure_ascii=False), "gemini-test"

        buf = io.StringIO()
        with mock.patch.object(photo_ai, "ask_text", fake_ask_text), redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--min-confidence", "0.7"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("겨울 코디 3종 추천", out)
        self.assertIn("착장·코디 소개", out)
        self.assertIn("환율 계산기 링크 모음", out)
        self.assertIn("미리보기", out)
        self.assertIn("숨김 예시 2개", out)
        self.assertEqual(self.hidden_flags()[self.outfit], 0)   # 기본은 DB 그대로
        self.assertEqual(self.hidden_flags()[self.info], 0)

        buf = io.StringIO()
        with mock.patch.object(photo_ai, "ask_text", fake_ask_text), redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--min-confidence", "0.7", "--apply"])
        self.assertEqual(rc, 0)
        self.assertIn("2개 글을 숨김 처리", buf.getvalue())
        flags = self.hidden_flags()
        self.assertEqual(flags[self.outfit], 1)
        self.assertEqual(flags[self.info], 1)
        self.assertEqual(flags[self.birthday], 0)
        self.assertEqual(flags[self.jeju], 0)

    def test_cli_json_output(self):
        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            return json.dumps({"hide": [{"id": self.outfit, "confidence": 0.9, "reason": "착장"}]}, ensure_ascii=False), "m"

        buf = io.StringIO()
        with mock.patch.object(photo_ai, "ask_text", fake_ask_text), redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--json", "--limit", "10"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual([c["id"] for c in data["candidates"]], [self.outfit])
        self.assertEqual(data["examples"], 2)

    def test_cli_ids_option_checks_only_given_posts(self):
        seen_prompts = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            seen_prompts.append(prompt)
            return json.dumps({"hide": []}), "m"

        buf = io.StringIO()
        with mock.patch.object(photo_ai, "ask_text", fake_ask_text), redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--ids", str(self.outfit), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("겨울 코디 3종 추천", seen_prompts[0])
        self.assertNotIn("제주 바다와 가족 여행", seen_prompts[0])

    def test_cli_missing_db_returns_error(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(Path(self.tmp.name) / "nope.db")])
        self.assertEqual(rc, 1)


class AskTextTest(unittest.TestCase):
    """photo_ai.ask_text: Gemini 는 글만 보내고, local 은 /chat/completions 를 씁니다."""

    def setUp(self):
        # 가짜 호출이 실제 사진 DB 의 Gemini 사용량 기록에 남지 않게 합니다
        p = mock.patch("gemini_usage.record_gemini_usage", return_value=True)
        self.usage = p.start()
        self.addCleanup(p.stop)

    def test_gemini_text_call(self):
        cfg = {"gemini_models": ["gemini-test", "gemini-backup"], "base_url": "http://llm/v1", "token": "t"}
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"hide": []}'}]}}]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}), \
                mock.patch("requests.post", return_value=resp) as post, \
                mock.patch.object(gemini_status, "record") as gs:
            text, model = photo_ai.ask_text(cfg, "프롬프트", system="시스템", engine="gemini")
        self.assertEqual(text, '{"hide": []}')
        self.assertEqual(model, "gemini-test")
        args, kwargs = post.call_args
        self.assertIn("gemini-test", args[0])
        self.assertEqual(kwargs["headers"], {"x-goog-api-key": "k-test"})
        body = kwargs["json"]
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], "시스템")
        self.assertEqual(body["contents"][0]["parts"][0]["text"], "프롬프트")
        self.assertEqual(body["generationConfig"]["responseMimeType"], "application/json")
        self.assertNotIn("inlineData", json.dumps(body))
        self.assertTrue(gs.called)
        self.usage.assert_called_once()

    def test_gemini_missing_key_raises_fatal(self):
        cfg = {"gemini_models": ["gemini-test"]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            with self.assertRaises(photo_ai.LLMError) as ctx:
                photo_ai.ask_text(cfg, "x", engine="gemini")
        self.assertTrue(ctx.exception.fatal)

    def test_local_engine_uses_chat_completions(self):
        cfg = {"base_url": "http://llm/v1", "token": "t"}
        reply = {"choices": [{"message": {"content": "결과 글"}}]}
        with mock.patch.object(photo_ai, "pick_model", return_value="text-model") as pick, \
                mock.patch.object(photo_ai, "_request", return_value=reply) as req:
            text, model = photo_ai.ask_text(cfg, "프롬프트", system="시스템", engine="local")
        self.assertEqual(text, "결과 글")
        self.assertEqual(model, "text-model")
        pick.assert_called_once_with(cfg)
        self.assertEqual(req.call_args.args[:3], (cfg, "POST", "/chat/completions"))
        body = req.call_args.kwargs["json"]
        self.assertEqual(body["messages"][0]["content"], "시스템")
        self.assertEqual(body["messages"][1]["content"], "프롬프트")


class HideCandidatesApiTest(ArchiveDbCase):
    def setUp(self):
        super().setUp()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(dashboard_app, "get_db_connection", side_effect=self.archive_conn)
        p.start()
        self.addCleanup(p.stop)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def fake_ask(self, calls=None):
        def ask(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            if calls is not None:
                calls.append(prompt)
            hide = []
            if "겨울 코디 3종" in prompt:
                hide.append({"id": self.outfit, "confidence": 0.93, "reason": "착장·코디 소개"})
            if "환율 계산기" in prompt:
                hide.append({"id": self.info, "confidence": 0.62, "reason": "정보성 링크 모음"})
            if "선우 생일 파티" in prompt:
                hide.append({"id": self.birthday, "confidence": 0.05, "reason": "가족 생일 추억"})
            return json.dumps({"hide": hide}, ensure_ascii=False), "gemini-test"
        return ask

    # ---- 권한 ----

    def test_hide_candidates_requires_admin(self):
        self.make_admin(False)
        resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 10})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": [self.outfit]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(self.hidden_flags()[self.outfit], 0)

    # ---- 미리보기 ----

    def test_admin_preview_returns_candidates_without_changing_db(self):
        self.make_admin()
        calls = []
        with mock.patch.object(photo_ai, "ask_text", self.fake_ask(calls)):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 0, "min_confidence": 0.7})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["examples"], 2)
        self.assertEqual(data["scanned"], 4)
        self.assertEqual(data["model"], "gemini-test")
        self.assertEqual([c["id"] for c in data["candidates"]], [self.outfit])
        cand = data["candidates"][0]
        self.assertEqual(cand["title"], "겨울 코디 3종 추천")
        self.assertEqual(cand["reason"], "착장·코디 소개")
        self.assertEqual(cand["confidence"], 0.93)
        # 프롬프트에 직접 숨긴 글 예시가 들어갔는지
        self.assertEqual(len(calls), 1)
        self.assertIn("오늘의 착장 — 가을 데일리룩", calls[0])
        self.assertIn("무선청소기 솔직 후기", calls[0])
        self.assertIn("겨울 코디 3종 추천", calls[0])
        # 미리보기는 DB 를 바꾸지 않습니다
        self.assertEqual(self.hidden_flags()[self.outfit], 0)

    def test_preview_threshold_and_batch_size(self):
        self.make_admin()
        calls = []
        with mock.patch.object(photo_ai, "ask_text", self.fake_ask(calls)):
            resp = self.call("post", "/api/posts/hide-candidates",
                             json={"limit": 10, "min_confidence": 0.6, "batch_size": 2})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(calls), 2)
        self.assertEqual({c["id"] for c in data["candidates"]}, {self.outfit, self.info})
        # 신뢰도 높은 순
        self.assertEqual(data["candidates"][0]["id"], self.outfit)

    def test_preview_excludes_naver_blog_but_keeps_hidden_naver_example(self):
        self.make_admin()
        calls = []
        with mock.patch.object(photo_ai, "ask_text", self.fake_ask(calls)):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 0, "min_confidence": 0.6})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["scanned"], 4)          # 네이버 블로그 3개는 살펴보지도 않음
        self.assertEqual(data["examples"], 2)
        ids = {c["id"] for c in data["candidates"]}
        self.assertEqual(ids, {self.outfit, self.info})
        for nid in (self.naver_outfit, self.naver_lower, self.naver_url):
            self.assertNotIn(nid, ids)
        prompt = calls[0]
        for naver_title in ("네이버 블로그 겨울 착장", "네이버 소문자 플랫폼 글", "URL만 네이버 블로그"):
            self.assertNotIn(naver_title, prompt)
        # 직접 숨긴 네이버 블로그 글(example1)은 예시로 그대로 사용됩니다
        self.assertIn("오늘의 착장 — 가을 데일리룩", prompt)
        self.assertNotIn("https://blog.naver.com/boyinblue/223456701", json.dumps(data["candidates"], ensure_ascii=False))

    def test_api_filters_naver_blog_candidates_as_double_guard(self):
        self.make_admin()
        leaked = {
            "engine": "gemini", "model": "m", "examples": 2, "considered": 2, "scanned": 2, "errors": [],
            "candidates": [
                {"id": self.naver_outfit, "title": "네이버 블로그 겨울 착장", "url": "https://blog.naver.com/boyinblue/223456701",
                 "platform": "NaverBlog", "media_name": "boyinblue", "category": "패션",
                 "published_date": "2024-12-07", "confidence": 0.99, "reason": "착장"},
                {"id": self.naver_url, "title": "URL만 네이버 블로그", "url": "https://m.blog.naver.com/boyinblue/223456703",
                 "platform": "기타", "media_name": "", "category": "정보",
                 "published_date": "2024-12-06", "confidence": 0.95, "reason": "정보"},
                {"id": self.outfit, "title": "겨울 코디 3종 추천", "url": "https://example.com/outfit",
                 "platform": "Tistory", "media_name": "", "category": "패션",
                 "published_date": "2024-12-01", "confidence": 0.90, "reason": "착장·코디 소개"},
            ],
        }
        with mock.patch.object(post_hide_ai, "find_hide_candidates", return_value=dict(leaked)):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 0})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([c["id"] for c in data["candidates"]], [self.outfit])

    def test_preview_limit_only_checks_newest_posts(self):
        self.make_admin()
        calls = []
        with mock.patch.object(photo_ai, "ask_text", self.fake_ask(calls)):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 1})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["scanned"], 1)
        self.assertIn("제주 바다와 가족 여행", calls[0])
        self.assertNotIn("겨울 코디 3종 추천", calls[0])

    def test_preview_llm_error_returns_502_and_first_failure_aborts(self):
        self.make_admin()
        with mock.patch.object(photo_ai, "ask_text", side_effect=photo_ai.LLMError("Gemini 인증 실패", fatal=True)):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 0})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("Gemini 인증 실패", resp.get_json()["error"])
        self.assertEqual(self.hidden_flags()[self.outfit], 0)

    def test_preview_validates_body(self):
        self.make_admin()
        resp = self.call("post", "/api/posts/hide-candidates", json={"limit": "abc"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/posts/hide-candidates", json={"engine": "nope"})
        self.assertEqual(resp.status_code, 400)

    # ---- 선택한 글만 숨김 ----

    def test_admin_bulk_hide_updates_only_selected_existing_posts(self):
        self.make_admin()
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": [self.outfit, self.info, 999999]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["updated"], 2)
        self.assertEqual(set(data["ids"]), {self.outfit, self.info})
        flags = self.hidden_flags()
        self.assertEqual(flags[self.outfit], 1)
        self.assertEqual(flags[self.info], 1)
        self.assertEqual(flags[self.birthday], 0)   # 고르지 않은 글은 그대로
        self.assertEqual(flags[self.jeju], 0)

        # 숨긴 글은 이제 후보에서 빠지고, 다시 표시(hidden=false)할 수도 있습니다
        with mock.patch.object(photo_ai, "ask_text", self.fake_ask()):
            resp = self.call("post", "/api/posts/hide-candidates", json={"limit": 0, "min_confidence": 0.6})
        self.assertEqual(resp.get_json()["scanned"], 2)
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": [self.outfit], "hidden": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.hidden_flags()[self.outfit], 0)
        self.assertEqual(self.hidden_flags()[self.info], 1)

    def test_admin_bulk_hide_validation(self):
        self.make_admin()
        resp = self.call("post", "/api/posts/bulk-hide", json={})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": []})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": ["x", None, True]})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/posts/bulk-hide", json={"ids": list(range(1, 600))})
        self.assertEqual(resp.status_code, 400)

    def test_toggle_hide_still_works_unchanged(self):
        self.make_admin()
        resp = self.call("post", "/api/toggle-hide", json={"id": self.outfit})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["is_hidden"], 1)
        resp = self.call("post", "/api/toggle-hide", json={"id": self.outfit})
        self.assertEqual(resp.get_json()["is_hidden"], 0)


if __name__ == "__main__":
    unittest.main()
