#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""비추억 글 판별(post_hide_ai) — 소형 배치·짧은 프롬프트 + Gemini → 로컬 LLM 자동 대체 테스트

- 기본값: DEFAULT_BATCH_SIZE=8, MAX_EXAMPLES=6, BODY_EXCERPT=160, TITLE_MAX=120
- Gemini 가 LLMError 로 실패하면 그 배치를 engine="local" 로 다시 시도
- 한도·인증 오류(429/quota/exhausted/rate limit/too many requests/api_key/403/한도)이면
  이번 실행의 남은 배치도 모두 local 로 전환
- 로컬도 실패하면 errors 에 기록하고 다음 배치로 계속 (모든 배치가 실패했을 때만 LLMError)
- fallback_local=False 면 local 을 절대 부르지 않음
- 네이버 블로그 글은 대체 경로에서도 100% 제외

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _path in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import photo_ai  # noqa: E402
import post_hide_ai  # noqa: E402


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


def add_post(conn, title, *, platform="Tistory", category="", keywords="", body="",
             hidden=0, published="2024-05-05T09:00:00", url=None, created=None):
    own = not isinstance(conn, sqlite3.Connection)
    if own:
        conn = sqlite3.connect(conn)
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


def ids_in_prompt(prompt):
    """프롬프트의 '판단할 글들' 에서 id=숫자 를 읽습니다 (예시 블록에는 id= 가 없습니다)."""
    return [int(x) for x in re.findall(r"id=(\d+)", prompt)]


def hide_json(ids, confidence=0.9, reason="테스트 사유"):
    return json.dumps({"hide": [{"id": i, "confidence": confidence, "reason": reason} for i in ids]},
                      ensure_ascii=False)


CFG_WITH_LOCAL = {"gemini_models": ["gemini-test"], "base_url": "http://llm/v1", "token": "t"}


class CompactDefaultsAndPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "archive_index.db"
        create_archive_db(self.db_path)
        conn = post_hide_ai.connect(self.db_path)
        try:
            for i in range(16):
                add_post(conn, f"숨김 예시 {i} " + "가" * 200, platform="Tistory", category="패션",
                         keywords="키워드" * 50, body=("예시 본문 " + "나" * 2000),
                         hidden=1, published=f"2024-07-{i + 1:02d}T09:00:00")
            for i in range(8):
                add_post(conn, f"판단 글 {i} " + "다" * 200, platform="Tistory", category="정보",
                         keywords="키워드" * 50, body=(f"긴 본문 {i} " + "라" * 2000),
                         published=f"2024-12-{i + 1:02d}T09:00:00")
        finally:
            conn.close()

    def test_compact_defaults(self):
        self.assertEqual(post_hide_ai.DEFAULT_BATCH_SIZE, 8)
        self.assertEqual(post_hide_ai.MAX_EXAMPLES, 6)
        self.assertEqual(post_hide_ai.BODY_EXCERPT, 160)
        self.assertEqual(post_hide_ai.TITLE_MAX, 120)

    def test_prompt_is_much_smaller_and_truncates_material(self):
        conn = post_hide_ai.connect(self.db_path)
        try:
            new_examples = post_hide_ai.load_examples(conn)
            new_posts = post_hide_ai.list_candidates(conn, limit=8)
            new_prompt = post_hide_ai.build_prompt(new_examples, new_posts)
            # 예전 설정(예시 16개, 제목 160자, 본문 360자)으로 같은 데이터의 프롬프트를 만들어 비교
            with mock.patch.multiple(post_hide_ai, TITLE_MAX=160, BODY_EXCERPT=360):
                old_examples = post_hide_ai.load_examples(conn, limit=16)
                old_posts = post_hide_ai.list_candidates(conn, limit=8)
            old_prompt = post_hide_ai.build_prompt(old_examples, old_posts)
        finally:
            conn.close()
        self.assertEqual(len(new_examples), post_hide_ai.MAX_EXAMPLES)
        self.assertEqual(len(old_examples), 16)
        for p in new_examples + new_posts:
            self.assertLessEqual(len(p["title"]), post_hide_ai.TITLE_MAX)
            self.assertLessEqual(len(p["excerpt"]), post_hide_ai.BODY_EXCERPT)
        self.assertNotIn("라" * 300, new_prompt)       # 2000자 본문은 잘려 들어갑니다
        self.assertIn("라" * 300, old_prompt)
        self.assertLess(len(new_prompt), len(old_prompt) * 0.45)   # 절반도 안 됨 (~70% 절감)

    def test_guide_keeps_all_hide_and_keep_rules(self):
        guide = post_hide_ai.HIDE_GUIDE
        for keyword in ("착장", "쇼핑", "리뷰", "정보성", "업무", "뉴스", "링크",
                        "가족", "음식", "운동", "생각", "일기", "추억", "confidence", "reason"):
            self.assertIn(keyword, guide)
        self.assertIn("추억과 무관한 글", guide)


class FallbackDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "archive_index.db"
        create_archive_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        self.example1 = add_post(conn, "오늘의 착장 — 가을 데일리룩", category="패션",
                                 body="가디건에 청바지.", hidden=1, published="2024-09-01T08:00:00")
        self.example2 = add_post(conn, "무선청소기 솔직 후기", category="리뷰",
                                 body="구매처와 할인 쿠폰.", hidden=1, published="2024-09-02T08:00:00")
        self.posts = [
            add_post(conn, "겨울 코디 3종 추천", category="패션", body="패딩과 니트.", published="2024-12-06T10:00:00"),
            add_post(conn, "환율 계산기 링크 모음", platform="GitHubPages", category="정보",
                     body="환율 사이트 링크.", published="2024-12-05T10:00:00"),
            add_post(conn, "선우 생일 파티", platform="Blogger", category="일상",
                     body="가족이 케이크를 들고 축하했다.", published="2024-12-04T10:00:00"),
            add_post(conn, "제주 바다와 가족 여행", category="여행",
                     body="제주 바다를 보며 산책했다.", published="2024-12-03T10:00:00"),
            add_post(conn, "아침 산책과 커피", platform="Blogger", category="일상",
                     body="동네를 산책하고 커피를 마셨다.", published="2024-12-02T10:00:00"),
            add_post(conn, "노트북 사용기 리뷰", category="리뷰", body="한 달 써 본 후기.", published="2024-12-01T10:00:00"),
        ]
        self.naver_outfit = add_post(conn, "네이버 블로그 겨울 착장", platform="NaverBlog", category="패션",
                                     body="네이버 블로그 겨울 코디.",
                                     url="https://blog.naver.com/boyinblue/223456701",
                                     published="2024-12-09T10:00:00")
        self.naver_url = add_post(conn, "URL만 네이버 블로그", platform="기타", category="정보",
                                  body="주소가 네이버 블로그.",
                                  url="https://m.blog.naver.com/boyinblue/223456703",
                                  published="2024-12-08T10:00:00")
        conn.commit()
        conn.close()
        self.conn = post_hide_ai.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def call(self, **kw):
        kw.setdefault("batch_size", 2)
        kw.setdefault("min_confidence", 0.6)
        kw.setdefault("cfg", dict(CFG_WITH_LOCAL))
        return post_hide_ai.find_hide_candidates(self.conn, **kw)

    def assert_base_keys(self, res):
        for key in ("engine", "model", "examples", "considered", "scanned",
                    "candidates", "errors", "fallback_used", "fallback_batches", "notices"):
            self.assertIn(key, res)


class GeminiLocalFallbackTest(FallbackDbCase):
    def test_quota_error_on_batch1_retries_local_and_switches_remaining_batches(self):
        calls = []
        notices = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append((engine, prompt))
            if engine == "gemini":
                raise photo_ai.LLMError("Gemini 요청 실패 (gemini-test: 한도 도달)", fatal=True)
            return hide_json(ids_in_prompt(prompt)), "local-model"

        res = None
        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(notice=notices.append)

        # 6개 글 / 배치 2개 = 3배치. 첫 배치는 gemini(실패) → local 재시도, 나머지 두 배치는 곧바로 local
        self.assertEqual([e for e, _ in calls], ["gemini", "local", "local", "local"])
        self.assertEqual(res["engine"], "gemini")
        self.assertEqual(res["model"], "local-model")
        self.assertEqual(res["considered"], 6)
        self.assertEqual(res["scanned"], 6)
        self.assertEqual(len(res["candidates"]), 6)
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 3)
        self.assertEqual(len(notices), 1)
        self.assertIn("로컬 LLM", notices[0])
        self.assertIn("전환", notices[0])
        self.assertEqual(res["notices"], notices)
        self.assert_base_keys(res)

    def test_quota_error_switches_remaining_batches_even_if_local_fails_and_continues(self):
        # 배치 1: gemini 한도 오류 → local 도 실패 (error 기록). 배치 2: gemini 를 다시 부르지 않고 곧바로 local 성공.
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            if engine == "gemini":
                raise photo_ai.LLMError("Gemini 요청 실패 (gemini-test: HTTP 429 Too Many Requests)", fatal=True)
            ids = ids_in_prompt(prompt)
            if ids and ids[0] == self.posts[0]:   # 첫 배치(최신 2개: posts[0], posts[1]) 의 local 은 실패
                raise photo_ai.LLMError("로컬 모델이 응답하지 않습니다", fatal=True)
            return hide_json(ids), "local-model"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call()

        self.assertEqual(calls, ["gemini", "local", "local", "local"])   # gemini 는 첫 배치에서 한 번만
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("배치 1/3", res["errors"][0])
        self.assertIn("로컬 LLM 도 실패", res["errors"][0])
        self.assertEqual(res["scanned"], 6)
        self.assertEqual(len(res["candidates"]), 4)   # 실패한 첫 배치 2개를 뺀 나머지 4개
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 3)

    def test_transient_gemini_error_retries_only_that_batch_on_local(self):
        calls = []
        notices = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            ids = ids_in_prompt(prompt)
            if engine == "gemini":
                if ids and ids[0] == self.posts[0]:   # 첫 배치에만 일시 오류
                    raise photo_ai.LLMError("Gemini 요청 실패 (gemini-test: HTTP 500 서버 오류)", fatal=True)
                return hide_json(ids), "gemini-test"
            return hide_json(ids), "local-model"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(notice=notices.append)

        # 배치 1: gemini 실패 → local 재시도. 배치 2, 3: 여전히 gemini 사용
        self.assertEqual(calls, ["gemini", "local", "gemini", "gemini"])
        self.assertEqual(len(res["candidates"]), 6)
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 1)
        self.assertEqual(res["model"], "local-model, gemini-test")
        self.assertEqual(len(notices), 1)
        self.assertIn("이 배치", notices[0])

    def test_both_gemini_and_local_failing_records_error_and_continues(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            ids = ids_in_prompt(prompt)
            if ids and ids[0] == self.posts[0]:   # 첫 배치만 둘 다 실패
                if engine == "gemini":
                    raise photo_ai.LLMError("Gemini 요청 실패 (m: HTTP 500)", fatal=True)
                raise photo_ai.LLMError("로컬 LLM 오류", fatal=True)
            return hide_json(ids), engine + "-model"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call()

        self.assertEqual(calls, ["gemini", "local", "gemini", "gemini"])
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("배치 1/3", res["errors"][0])
        self.assertIn("로컬 LLM 도 실패", res["errors"][0])
        self.assertEqual(res["scanned"], 6)
        self.assertEqual(len(res["candidates"]), 4)   # 남은 배치 결과는 그대로 반환
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 1)

    def test_all_batches_failed_raises_llm_error(self):
        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            if engine == "gemini":
                raise photo_ai.LLMError("Gemini 요청 실패 (m: HTTP 500)", fatal=True)
            raise photo_ai.LLMError("로컬 LLM 오류", fatal=True)

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            with self.assertRaises(photo_ai.LLMError) as ctx:
                self.call(post_ids=self.posts[:2])
        self.assertIn("모든 배치에서", str(ctx.exception))

    def test_fallback_local_false_never_calls_local(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            ids = ids_in_prompt(prompt)
            if ids and ids[0] == self.posts[0]:
                raise photo_ai.LLMError("Gemini 요청 실패 (m: HTTP 500)", fatal=True)
            return hide_json(ids), "gemini-test"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(fallback_local=False)

        self.assertEqual(calls, ["gemini", "gemini", "gemini"])   # local 은 한 번도 호출 안 됨
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("Gemini 실패", res["errors"][0])
        self.assertEqual(len(res["candidates"]), 4)
        self.assertFalse(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 0)

    def test_fallback_local_false_single_batch_raises_without_local(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            raise photo_ai.LLMError("Gemini 요청 실패 (m: 한도 도달)", fatal=True)

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            with self.assertRaises(photo_ai.LLMError):
                self.call(post_ids=self.posts[:2], fallback_local=False)
        self.assertEqual(calls, ["gemini"])

    def test_local_not_configured_records_error_without_calling_local(self):
        calls = []
        cfg = {"gemini_models": ["m"], "base_url": "http://llm/v1", "token": ""}   # 토큰 없음 → local 미설정

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            ids = ids_in_prompt(prompt)
            if ids and ids[0] == self.posts[0]:
                raise photo_ai.LLMError("Gemini 요청 실패 (m: HTTP 500)", fatal=True)
            return hide_json(ids), "gemini-test"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(cfg=cfg)

        self.assertEqual(calls, ["gemini", "gemini", "gemini"])   # local 미설정이라 engine=local 호출 없음
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("로컬 LLM 설정 없음", res["errors"][0])
        self.assertFalse(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 0)
        self.assertEqual(len(res["candidates"]), 4)

    def test_engine_local_stays_local_and_records_batch_error(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            ids = ids_in_prompt(prompt)
            if ids and ids[0] == self.posts[0]:
                raise photo_ai.LLMError("로컬 모델 오류", fatal=True)
            return hide_json(ids), "local-model"

        with mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(engine="local")

        self.assertEqual(calls, ["local", "local", "local"])
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("local 실패", res["errors"][0])
        self.assertEqual(len(res["candidates"]), 4)
        self.assertFalse(res["fallback_used"])
        self.assertEqual(res["fallback_batches"], 0)

    def test_naver_blog_exclusion_enforced_in_fallback_paths(self):
        leaked_posts = [
            {"id": self.naver_outfit, "title": "네이버 블로그 겨울 착장", "platform": "NaverBlog",
             "url": "https://blog.naver.com/boyinblue/223456701", "media_name": "boyinblue",
             "category": "패션", "keywords": "", "tags": "", "published_date": "2024-12-09",
             "excerpt": "겨울 코디"},
            {"id": self.posts[0], "title": "겨울 코디 3종 추천", "platform": "Tistory",
             "url": "https://example.com/outfit", "media_name": "", "category": "패션",
             "keywords": "코디", "tags": "", "published_date": "2024-12-06", "excerpt": "패딩과 니트"},
        ]
        seen = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            seen.append((engine, prompt))
            if engine == "gemini":
                raise photo_ai.LLMError("Gemini 요청 실패 (m: HTTP 500)", fatal=True)
            return json.dumps({"hide": [
                {"id": self.naver_outfit, "confidence": 0.99, "reason": "네이버 착장"},
                {"id": self.posts[0], "confidence": 0.90, "reason": "착장·코디 소개"},
            ]}, ensure_ascii=False), "local-model"

        with mock.patch.object(post_hide_ai, "list_candidates", return_value=leaked_posts), \
                mock.patch.object(photo_ai, "ask_text", fake_ask_text):
            res = self.call(batch_size=8)

        self.assertEqual([e for e, _ in seen], ["gemini", "local"])
        for _, prompt in seen:
            self.assertNotIn("네이버 블로그 겨울 착장", prompt)
            self.assertNotIn("223456701", prompt)
        self.assertEqual([c["id"] for c in res["candidates"]], [self.posts[0]])
        self.assertEqual(res["considered"], 1)
        self.assertEqual(res["scanned"], 1)

    def test_quota_marker_detection(self):
        quota_messages = [
            "Gemini 요청 실패 (m: HTTP 429)",
            "quota exceeded",
            "RESOURCE_EXHAUSTED",
            "rate limit reached",
            "Too Many Requests",
            "API_KEY_INVALID",
            "Gemini 인증 실패 (403). GEMINI_API_KEY 를 확인하세요",
            "Gemini 요청 실패 (gemini-test: 한도 도달)",
        ]
        for msg in quota_messages:
            with self.subTest(msg=msg):
                self.assertTrue(post_hide_ai.is_quota_or_auth_error(photo_ai.LLMError(msg)))
        for msg in ("Gemini 요청 실패 (m: HTTP 500 서버 오류)", "모델이 빈 답을 돌려줬습니다", "연결 실패"):
            with self.subTest(msg=msg):
                self.assertFalse(post_hide_ai.is_quota_or_auth_error(photo_ai.LLMError(msg)))


class CliFallbackTest(FallbackDbCase):
    def test_cli_batch_size_override_still_works(self):
        seen = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            seen.append(ids_in_prompt(prompt))
            return json.dumps({"hide": []}), "gemini-test"

        buf = io.StringIO()
        with mock.patch.object(photo_ai, "load_ai_config", return_value=dict(CFG_WITH_LOCAL)), \
                mock.patch.object(photo_ai, "ask_text", fake_ask_text), redirect_stdout(buf):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--json", "--batch-size", "2", "--limit", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 3)   # 후보 6개 / 배치 2개
        data = json.loads(buf.getvalue())
        self.assertFalse(data["fallback_used"])
        self.assertEqual(data["fallback_batches"], 0)

    def test_cli_prints_fallback_notice_to_stderr(self):
        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            if engine == "gemini":
                raise photo_ai.LLMError("Gemini 요청 실패 (gemini-test: 한도 도달)", fatal=True)
            return hide_json(ids_in_prompt(prompt)), "local-model"

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(photo_ai, "load_ai_config", return_value=dict(CFG_WITH_LOCAL)), \
                mock.patch.object(photo_ai, "ask_text", fake_ask_text), \
                redirect_stdout(out), redirect_stderr(err):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--json", "--limit", "0"])
        self.assertEqual(rc, 0)
        stderr_text = err.getvalue()
        self.assertIn("[!] Gemini", stderr_text)
        self.assertIn("로컬 LLM", stderr_text)
        data = json.loads(out.getvalue())
        self.assertTrue(data["fallback_used"])
        self.assertEqual(data["fallback_batches"], 1)
        self.assertEqual(len(data["candidates"]), 6)
        self.assertEqual(data["errors"], [])

    def test_cli_no_fallback_disables_local_engine(self):
        calls = []

        def fake_ask_text(cfg, prompt, system=None, engine="gemini", model=None, **kwargs):
            calls.append(engine)
            raise photo_ai.LLMError("Gemini 요청 실패 (gemini-test: 한도 도달)", fatal=True)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(photo_ai, "load_ai_config", return_value=dict(CFG_WITH_LOCAL)), \
                mock.patch.object(photo_ai, "ask_text", fake_ask_text), \
                redirect_stdout(out), redirect_stderr(err):
            rc = post_hide_ai.main(["--db", str(self.db_path), "--json", "--limit", "0", "--no-fallback"])
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["gemini"])
        self.assertIn("[!]", err.getvalue())
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
