#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📝 날짜별 블로그 글: 키워드 검색 + 수동 링크 추가(post_day_links.source='manual') 테스트.

1) search_archive_posts
   - 제목·키워드·태그·URL·본문(post_bodies) 안에서 공백 토큰 모두 일치(AND), 최신순, 최대 25건
   - 숨김(is_hidden=1)·제목 없는 글 제외, LIKE 와일드카드(%, _)는 글자 그대로 검색
   - 이미 그 날짜에 연결된 글 already_linked=true, dismissed=1 링크는 false(다시 추가 가능)
2) add_manual_day_link
   - source='manual'·dismissed=0 upsert, 중복 추가에도 행 1개(dismissed=0 복구)
   - 숨김/없는 글 None, 자동 링크를 수동으로 덮어쓰면 source='manual'
   - 구 DB(source 컬럼 없음) 자동 마이그레이션
   - run_matching(--force 포함) 재스캔이 manual 행을 지우거나 덮어쓰지 않음
3) API
   - GET /api/day-links/search · POST /api/day-links/manual 은 관리자 전용(비로그인 401 · 비관리자 403)
   - 검색 결과 already_linked, 수동 추가 → GET /api/day-links/<day>·dates 에 반영,
     dismiss 후 재추가 시 복구, 잘못된 입력 400, 없는/숨김 글 404
4) dashboard.html
   - 관리자 HTML 에만 "+ 글 링크 추가"·검색 패널(비관리자 HTML 격리), JS 배선·동작(quickjs)·esprima 구문

실행: cd web-dashboard && python3 -m unittest tests.test_day_links_manual_search -v
"""

import json
import os
import re
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WEB_DASHBOARD_DIR.parent
for _p in (str(WEB_DASHBOARD_DIR), str(PROJECT_ROOT / "tools"), str(PROJECT_ROOT / "content-crawler"),
           str(WEB_DASHBOARD_DIR / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
import day_links  # noqa: E402
import photo_index as pix  # noqa: E402
import post_day_linker as pdl  # noqa: E402
from test_post_day_links import PostDayLinkerFixture, make_pattern  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-20"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class _ManualSearchFixture(PostDayLinkerFixture):
    def setUp(self):
        super().setUp()
        # 본문 검색 테이블 (크롤러가 채우는 post_bodies) + 여러 플랫폼 글
        conn = sqlite3.connect(self.archive_db)
        conn.execute("CREATE TABLE post_bodies (url TEXT PRIMARY KEY, body TEXT NOT NULL DEFAULT '', updated_at TEXT)")
        conn.commit()
        conn.close()

    def add_body(self, url, body):
        conn = sqlite3.connect(self.archive_db)
        conn.execute("INSERT OR REPLACE INTO post_bodies (url, body, updated_at) VALUES (?, ?, '2026-12-20')", (url, body))
        conn.commit()
        conn.close()

    def add_post2(self, post_id, title, url, *, platform="NaverBlog", published="2026-12-20T10:00:00+09:00",
                  media_name="testblog", hidden=False, keywords="", tags="", comment=""):
        conn = sqlite3.connect(self.archive_db)
        conn.execute(
            "INSERT INTO posts (id, title, url, platform, media_name, images, published_date, created_at, is_hidden, keywords, tags, comment) "
            "VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?)",
            (post_id, title, url, platform, media_name, published, published, 1 if hidden else 0, keywords, tags, comment),
        )
        conn.commit()
        conn.close()

    def link_row(self, post_id, day=DAY):
        conn = sqlite3.connect(self.photo_db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM post_day_links WHERE post_id = ? AND day = ?", (post_id, day)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


class ManualSearchCoreTest(_ManualSearchFixture):
    def test_search_matches_title_keywords_tags_url_body_and_latest_first(self):
        self.add_post2(1, "부산 여행 후기", "https://blog.naver.com/t/1", published="2026-11-01T09:00:00+09:00",
                       keywords="해운대", tags='["여행"]')
        self.add_post2(2, "주말 일상", "https://blog.naver.com/t/2", published="2026-12-10T09:00:00+09:00",
                       keywords="부산", comment="")
        self.add_post2(3, "제목에 없는 글", "https://blog.naver.com/t/3", published="2026-12-15T09:00:00+09:00")
        self.add_body("https://blog.naver.com/t/3", "이번 주말에 부산 바다를 다녀왔다")
        self.add_post2(4, "다른 주제", "https://blog.naver.com/t/4", published="2026-12-18T09:00:00+09:00")
        self.add_post2(5, "숨긴 부산 글", "https://blog.naver.com/t/5", published="2026-12-19T09:00:00+09:00", hidden=True)
        self.add_post2(6, "untitled", "https://blog.naver.com/t/6", published="2026-12-19T10:00:00+09:00")
        self.add_post2(7, "유튜브 부산 브이로그", "https://youtu.be/abc", platform="YouTube", published="2026-12-20T09:00:00+09:00")

        got = pdl.search_archive_posts(self.archive_db, self.photo_db, "부산", DAY)
        ids = [it["post_id"] for it in got]
        # 최신순, 숨긴 글(5)·제목 없는 글(6)·무관한 글(4) 제외, 모든 플랫폼 포함
        self.assertEqual(ids, [7, 3, 2, 1])
        by_id = {it["post_id"]: it for it in got}
        self.assertIn("주말에 부산 바다", by_id[3]["snippet"])
        self.assertEqual(by_id[7]["platform"], "YouTube")
        self.assertEqual(by_id[1]["published_at"], "2026-11-01")
        self.assertFalse(any(it["already_linked"] for it in got))

        # 공백 토큰 AND: '부산 바다' 는 본문에 둘 다 있는 3번만
        both = pdl.search_archive_posts(self.archive_db, self.photo_db, "부산 바다", DAY)
        self.assertEqual([it["post_id"] for it in both], [3])
        # 태그·URL 검색
        self.assertEqual([it["post_id"] for it in pdl.search_archive_posts(self.archive_db, self.photo_db, "여행", DAY)], [1])
        self.assertEqual([it["post_id"] for it in pdl.search_archive_posts(self.archive_db, self.photo_db, "youtu.be", DAY)], [7])

    def test_search_wildcards_are_literal_and_limit_25(self):
        self.add_post2(1, "100% 만족한 여행", "https://blog.naver.com/t/1")
        self.add_post2(2, "100점짜리 여행", "https://blog.naver.com/t/2")
        got = pdl.search_archive_posts(self.archive_db, self.photo_db, "100%", DAY)
        self.assertEqual([it["post_id"] for it in got], [1])
        got_u = pdl.search_archive_posts(self.archive_db, self.photo_db, "a_b", DAY)
        self.assertEqual(got_u, [])
        for i in range(10, 40):
            self.add_post2(i, f"많은 글 {i}", f"https://blog.naver.com/t/{i}")
        self.assertEqual(len(pdl.search_archive_posts(self.archive_db, self.photo_db, "많은", DAY)), 25)
        many = pdl.search_archive_posts(self.archive_db, self.photo_db, "많은", DAY, limit=100)
        self.assertEqual(len(many), 30)   # limit 상한 30

    def test_already_linked_flag_and_dismissed(self):
        self.add_post2(1, "연결된 글", "https://blog.naver.com/t/1")
        self.add_post2(2, "해제한 글", "https://blog.naver.com/t/2")
        # 1번은 자동 매칭 링크(dismissed=0)로 연결, 2번은 수동 연결을 해제(dismissed=1)
        self.assertIsNotNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 1))
        self.assertIsNotNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 2))
        conn = sqlite3.connect(self.photo_db)
        try:
            conn.execute("UPDATE post_day_links SET source = 'auto_phash' WHERE post_id = 1 AND day = ?", (DAY,))
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(pdl.dismiss_link(self.photo_db, 2, DAY))
        got = {it["post_id"]: it for it in pdl.search_archive_posts(self.archive_db, self.photo_db, "글", DAY)}
        self.assertTrue(got[1]["already_linked"], "연결된 글은 already_linked=true 여야 합니다")
        self.assertFalse(got[2]["already_linked"], "해제(dismissed=1)한 링크는 이미 연결된 것이 아닙니다")
        # 해제된 2번도 다시 + 추가(수동)로 복구 가능
        restored = pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 2)
        self.assertEqual(restored["source"], "manual")
        got2 = {it["post_id"]: it for it in pdl.search_archive_posts(self.archive_db, self.photo_db, "글", DAY)}
        self.assertTrue(got2[2]["already_linked"])

    def test_manual_add_upsert_dismiss_restore_and_hidden(self):
        self.add_post2(10, "수동 링크 글", "https://blog.naver.com/t/10", platform="Tistory")
        item = pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 10)
        self.assertIsNotNone(item)
        self.assertEqual(item["source"], "manual")
        self.assertEqual(item["day"], DAY)
        self.assertEqual(item["title"], "수동 링크 글")
        self.assertEqual(item["platform"], "Tistory")
        self.assertEqual(item["match_count"], 0)
        row = self.link_row(10)
        self.assertEqual(row["source"], "manual")
        self.assertEqual(row["dismissed"], 0)
        self.assertEqual(pdl.list_day_links(self.photo_db, DAY, admin_view=True)[0]["post_id"], 10)
        # 비관리자에게도 공개됩니다(수동 링크는 사진 상태와 무관)
        pub = pdl.list_day_links(self.photo_db, DAY, admin_view=False)
        self.assertEqual([it["post_id"] for it in pub], [10])
        self.assertEqual(pub[0]["source"], "manual")
        # 중복 upsert → 행은 하나, 같은 링크
        again = pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 10)
        self.assertTrue(again["source"] == "manual")
        conn = sqlite3.connect(self.photo_db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM post_day_links WHERE post_id = 10 AND day = ?", (DAY,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)
        # 해제 → 목록에서 사라짐 → 다시 수동 추가하면 복구(dismissed=0)
        self.assertTrue(pdl.dismiss_link(self.photo_db, 10, DAY))
        self.assertEqual(pdl.list_day_links(self.photo_db, DAY, admin_view=True), [])
        restored = pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 10)
        self.assertEqual(restored["source"], "manual")
        self.assertEqual(self.link_row(10)["dismissed"], 0)
        self.assertEqual([it["post_id"] for it in pdl.list_day_links(self.photo_db, DAY, admin_view=True)], [10])
        # 숨김 글·없는 글·잘못된 날짜는 None
        self.add_post2(11, "숨긴 글", "https://blog.naver.com/t/11", hidden=True)
        self.assertIsNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 11))
        self.assertIsNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 999))
        self.assertIsNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, "2026-13-99", 10))

    def test_manual_add_overrides_auto_link_and_rescan_preserves_manual(self):
        # 사진 자동 매칭으로 2025-05-01 에 붙는 글
        self.add_local_photo(make_pattern(71), "2025-05-01T09:00:00+09:00")
        self.setup_post_with_local_images(51, "자동 매칭 글", [(make_pattern(71), "same")])
        pdl.run_matching(self.photo_db, self.archive_db, self.root, echo=False, use_job_lock=False)
        auto = pdl.list_day_links(self.photo_db, "2025-05-01", include_photo_ids=True, admin_view=True)
        self.assertEqual(auto[0]["source"], "auto_phash")

        # 사람이 다른 날짜(2025-04-30)에 수동 연결 + 자동으로 붙은 날짜에도 수동으로 덮어쓰기
        self.assertIsNotNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, "2025-04-30", 51))
        self.assertIsNotNone(pdl.add_manual_day_link(self.photo_db, self.archive_db, "2025-05-01", 51))
        row = self.link_row(51, "2025-04-30")
        self.assertEqual(row["source"], "manual")
        row_0501 = self.link_row(51, "2025-05-01")
        self.assertEqual(row_0501["source"], "manual")
        self.assertEqual(row_0501["dismissed"], 0)
        manual_updated_at = row["updated_at"]

        # --force 재스캔: 수동 링크(2025-04-30)는 지워지지 않고, 2025-05-01 도 manual 그대로
        pdl.run_matching(self.photo_db, self.archive_db, self.root, force=True, echo=False, use_job_lock=False)
        kept = self.link_row(51, "2025-04-30")
        self.assertIsNotNone(kept, "재스캔이 수동 링크를 지웠습니다")
        self.assertEqual(kept["source"], "manual")
        self.assertEqual(kept["updated_at"], manual_updated_at)
        self.assertEqual(self.link_row(51, "2025-05-01")["source"], "manual")
        # 해제한 수동 링크도 재스캔에 부활하지 않음
        self.assertTrue(pdl.dismiss_link(self.photo_db, 51, "2025-04-30"))
        pdl.run_matching(self.photo_db, self.archive_db, self.root, force=True, echo=False, use_job_lock=False)
        self.assertEqual(self.link_row(51, "2025-04-30")["dismissed"], 1)
        self.assertEqual(self.link_row(51, "2025-04-30")["source"], "manual")

    def test_legacy_db_without_source_column_migrates(self):
        # source 컬럼이 없던 구 DB 를 흉내 냅니다
        conn = sqlite3.connect(self.photo_db)
        conn.executescript("""
            DROP TABLE IF EXISTS post_day_links;
            CREATE TABLE post_day_links (
                post_id INTEGER NOT NULL, day TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'NaverBlog',
                post_title TEXT, post_url TEXT, published_at TEXT, match_count INTEGER NOT NULL DEFAULT 0,
                best_distance INTEGER, matched_photo_ids TEXT NOT NULL DEFAULT '[]',
                all_photo_ids TEXT NOT NULL DEFAULT '[]', dismissed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL, PRIMARY KEY (post_id, day)
            );
            INSERT INTO post_day_links (post_id, day, post_title, updated_at)
            VALUES (7, '2025-01-01', '옛 자동 링크', '2025-01-01T00:00:00+00:00');
        """)
        conn.commit()
        conn.close()
        self.add_post2(8, "새 수동 글", "https://blog.naver.com/t/8")
        item = pdl.add_manual_day_link(self.photo_db, self.archive_db, DAY, 8)
        self.assertEqual(item["source"], "manual")
        conn = sqlite3.connect(self.photo_db)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(post_day_links)").fetchall()}
            self.assertIn("source", cols)
            old_source = conn.execute("SELECT source FROM post_day_links WHERE post_id = 7").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(old_source, "auto_phash")
        self.assertEqual(pdl.list_day_links(self.photo_db, "2025-01-01", admin_view=True)[0]["source"], "auto_phash")


class ManualSearchApiTest(_ManualSearchFixture):
    def setUp(self):
        super().setUp()
        self.paths = {"photo_db": self.photo_db, "archive_db": self.archive_db, "archive_root": self.root}
        p = mock.patch.object(day_links, "_paths", side_effect=lambda: dict(self.paths))
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        self.add_post2(20, "제주도 가족 여행", "https://blog.naver.com/test/20", published="2026-12-01T10:00:00+09:00")
        self.add_post2(21, "제주 숨긴 글", "https://blog.naver.com/test/21", hidden=True)

    def login(self, admin=False):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss" if admin else "viewer"
            sess["display_name"] = "관리자" if admin else "일반 사용자"
            sess["role"] = "admin" if admin else "user"
            sess["auth_source"] = "db"
            if admin:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            return getattr(self.client, method)(path, **kw)

    def test_search_endpoint_permissions_and_validation(self):
        # 비로그인 → 로그인 관문 401
        resp = self.call("get", f"/api/day-links/search?q=제주&day={DAY}")
        self.assertEqual(resp.status_code, 401)
        # 일반 사용자 → 403 admin_required
        self.login(False)
        resp = self.call("get", f"/api/day-links/search?q=제주&day={DAY}")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(resp.get_json()["error"], ADMIN_ERROR)
        # 관리자
        self.login(True)
        resp = self.call("get", f"/api/day-links/search?q=제주&day={DAY}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["day"], DAY)
        item = data["items"][0]
        self.assertEqual(item["post_id"], 20)
        self.assertEqual(item["title"], "제주도 가족 여행")
        self.assertFalse(item["already_linked"])
        self.assertNotIn("숨긴", resp.get_data(as_text=True))   # 숨김 글 제외
        # 빈 검색어·잘못된 날짜는 400
        self.assertEqual(self.call("get", f"/api/day-links/search?q=&day={DAY}").status_code, 400)
        self.assertEqual(self.call("get", "/api/day-links/search?q=제주&day=bad").status_code, 400)

    def test_naver_url_search_and_fetch(self):
        url = "https://blog.naver.com/someone/224532608012"
        # 본문에 그 주소를 인용한 다른 글은 '그 글'로 잡히면 안 됩니다
        self.add_post2(30, "인용한 글", "https://blog.naver.com/someone/224000000001")
        self.add_body("https://blog.naver.com/someone/224000000001", f"지난 글 {url}")
        forms = (url, "m.blog.naver.com/someone/224532608012", url + "?trackingCode=blog_x&a=1",
                 "https://blog.naver.com/PostView.naver?blogId=someone&logNo=224532608012")
        for bad in ("제주", "https://blog.naver.com/someone", "https://evil.com/someone/224532608012",
                    "https://blog.naver.com.evil.com/someone/224532608012", None):
            self.assertEqual(pdl.naver_post_url(bad), "")

        def search(q):
            return self.call("get", "/api/day-links/search", query_string={"q": q, "day": DAY}).get_json()

        with mock.patch.object(day_links.crawl_runner, "start_crawl", return_value=(True, "ok")) as start, \
                mock.patch.object(day_links.crawl_runner, "last_run", return_value={"finished_at": "T0"}):
            self.login(False)
            self.assertEqual(self.call("post", "/api/day-links/fetch", json={"url": url}).status_code, 403)
            self.login(True)
            self.assertEqual(self.call("post", "/api/day-links/fetch", json={"url": "https://evil.com/a/224532608012"}).status_code, 400)
            start.assert_not_called()
            for q in forms:
                data = search(q)
                self.assertEqual((data["items"], data["fetch_url"]), ([], url), q)
            resp = self.call("post", "/api/day-links/fetch", json={"url": forms[1]})
            self.assertEqual(resp.get_json(), {"success": True, "url": url, "last_finished_at": "T0"})
            start.assert_called_once_with(url, ["--no-follow"])
            start.return_value = (False, "이미 크롤링이 실행 중입니다.")
            self.assertEqual(self.call("post", "/api/day-links/fetch", json={"url": url}).status_code, 409)
        self.assertEqual(search("제주")["fetch_url"], "")
        # 수집된 뒤에는 어떤 형태의 주소로도 그 글 하나만 나옵니다
        self.add_post2(31, "새 글", url)
        for q in forms:
            data = search(q)
            self.assertEqual(([it["post_id"] for it in data["items"]], data["fetch_url"]), ([31], ""), q)

    def test_manual_add_endpoint_flow_and_permissions(self):
        # 일반 사용자 POST → 403
        self.login(False)
        resp = self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 20})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")

        self.login(True)
        # 잘못된 입력 400
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": "bad", "post_id": 20}).status_code, 400)
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": "x"}).status_code, 400)
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 0}).status_code, 400)
        # 없는 글·숨김 글 404
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 999}).status_code, 404)
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 21}).status_code, 404)

        # 수동 추가 성공
        resp = self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 20})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["item"]["source"], "manual")
        self.assertEqual(body["item"]["post_id"], 20)

        # 그 날짜 목록에 반영 (관리자·비관리자 모두)
        admin_items = self.call("get", f"/api/day-links/{DAY}").get_json()["items"]
        self.assertEqual([it["post_id"] for it in admin_items], [20])
        self.assertEqual(admin_items[0]["source"], "manual")
        self.login(False)
        viewer_items = self.call("get", f"/api/day-links/{DAY}").get_json()["items"]
        self.assertEqual([it["post_id"] for it in viewer_items], [20])
        self.assertNotIn("matched_photo_ids", viewer_items[0])
        # 날짜 배지 목록에도 포함
        dates = self.call("get", f"/api/day-links/dates?from={DAY}&to={DAY}").get_json()
        self.assertEqual(dates["dates"], [DAY])
        # 검색 결과에 already_linked=true
        self.login(True)
        search = self.call("get", f"/api/day-links/search?q=제주&day={DAY}").get_json()
        self.assertTrue(search["items"][0]["already_linked"])

        # 해제 → 목록·배지에서 사라짐 → 재추가 시 복구
        self.assertEqual(self.call("post", f"/api/day-links/20/{DAY}/dismiss", json={}).status_code, 200)
        self.assertEqual(self.call("get", f"/api/day-links/{DAY}").get_json()["items"], [])
        self.assertEqual(self.call("get", f"/api/day-links/dates?from={DAY}&to={DAY}").get_json()["dates"], [])
        self.assertFalse(self.call("get", f"/api/day-links/search?q=제주&day={DAY}").get_json()["items"][0]["already_linked"])
        self.assertEqual(self.call("post", "/api/day-links/manual", json={"day": DAY, "post_id": 20}).status_code, 200)
        restored = self.call("get", f"/api/day-links/{DAY}").get_json()["items"]
        self.assertEqual([it["post_id"] for it in restored], [20])
        self.assertEqual(restored[0]["source"], "manual")


class ManualSearchTemplateTest(unittest.TestCase):
    @staticmethod
    def render(is_admin):
        from flask import render_template, session
        with dashboard_app.app.test_request_context("/dashboard"):
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            return render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin,
            )

    @staticmethod
    def body_markup(html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_admin_only_markup_isolation(self):
        admin_body = self.body_markup(self.render(True))
        non_admin_body = self.body_markup(self.render(False))
        for needle in ('id="dayLinkAddToggle"', "+ 글 링크 추가", 'id="dayLinkSearchPanel"', 'id="dayLinkQuery"',
                       'onclick="searchDayLinkPosts()"', 'id="dayLinkSearchResults"'):
            self.assertIn(needle, admin_body, f"관리자 HTML 에 {needle!r} 가 없습니다")
            self.assertNotIn(needle, non_admin_body, f"비관리자 HTML 에 {needle!r} 가 샜습니다")

    def test_template_wiring(self):
        for needle in (
            "function resetDayLinkSearch()", "function toggleDayLinkSearch()", "function dayLinkSearchItemHtml(item)",
            "async function searchDayLinkPosts()", "async function addManualDayLink(postId, btn)",
            "async function fetchAndAddDayLink(btn)", "adminSend('/api/day-links/fetch'",
            "function setDayLinkSearchRowLinked(postId, linked)", "function syncDayLinkBadgeState(day, has)",
            "fetch(`/api/day-links/search?${params}`)", "adminSend('/api/day-links/manual'",
            "day-link-search-add", "day-link-search-linked", "연결됨", "결과가 없습니다",
            "syncDayLinkBadgeState(date, true)", "syncDayLinkBadgeState(date, false)",
            "resetDayLinkSearch();",
            "data-date=\"${d.date}\"",
        ):
            self.assertIn(needle, TEMPLATE, f"dashboard.html 에 {needle!r} 가 없습니다")

    def test_js_syntax_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    def test_search_item_html_states_quickjs(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        ctx.eval("""
            function escapeHtml(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
        """ + _fn("dayLinkSafeUrl") + "\n" + _fn("dayLinkSearchItemHtml"))
        html_new = ctx.eval("dayLinkSearchItemHtml({post_id: 7, title: '제주 <여행>', url: 'https://blog.naver.com/t/7', platform: 'NaverBlog', published_at: '2026-12-01T10:00:00+09:00', snippet: '바다 구경', already_linked: false})")
        self.assertIn("+ 추가", html_new)
        self.assertIn("addManualDayLink(7, this)", html_new)
        self.assertIn("제주 &lt;여행&gt;", html_new)
        self.assertIn("발행 2026-12-01", html_new)
        self.assertIn("바다 구경", html_new)
        html_linked = ctx.eval("dayLinkSearchItemHtml({post_id: 7, title: '제주 여행', url: 'https://blog.naver.com/t/7', platform: 'NaverBlog', already_linked: true})")
        self.assertIn("연결됨", html_linked)
        self.assertNotIn("addManualDayLink", html_linked)
        # javascript: URL 은 링크로 그리지 않습니다
        html_bad = ctx.eval("dayLinkSearchItemHtml({post_id: 9, title: '위험', url: 'javascript:alert(1)', already_linked: false})")
        self.assertNotIn("javascript:alert", html_bad)
        self.assertIn("<span>위험</span>", html_bad)


class ManualAddClosesSearchQuickjsTest(unittest.TestCase):
    """addManualDayLink: 추가 성공 시 검색 패널을 닫고 검색어·결과를 비우며, 실패 시에는 그대로 둡니다."""

    HARNESS = r"""
const __els = {
  dayLinkSearchPanel: { style: { display: '' } },
  dayLinkAddToggle: { attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, textContent: '닫기' },
  dayLinkQuery: { value: '제주' },
  dayLinkSearchResults: { innerHTML: '<p class="day-note-empty">검색 결과 1건</p>' }
};
const document = {
  getElementById(id) { return __els[id] || null; },
  querySelectorAll() { return []; }
};
var dayState = { date: '2026-12-20' };
var __loadCount = 0;
var __alerts = [];
var __linkResult = { ok: true, status: 200 };
var __linkData = { success: true, item: { post_id: 7 } };
function alert(msg) { __alerts.push(String(msg)); }
async function ensureAdmin() { return true; }
async function adminSend() { return { resp: __linkResult, data: __linkData }; }
async function loadDayLinks() { __loadCount += 1; }
var __done = false;
var __error = null;
function __flush() { __done = false; __error = null; __loadCount = 0; __alerts = []; }
"""

    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        src = "\n".join([
            self.HARNESS,
            "let dayLinkSearchSeq = 0;",
            _fn("resetDayLinkSearch"),
            _fn("setDayLinkSearchRowLinked"),
            _fn("addManualDayLink"),
        ])
        self.ctx.eval(src)

    def _run(self, script):
        self.ctx.eval("__flush(); " + script + ".then(function(){ __done = true; }, function(e){ __error = String(e); });")
        for _ in range(100):
            if not self.ctx.execute_pending_job():
                break
        self.assertIsNone(self.ctx.eval("__error"))
        self.assertTrue(self.ctx.eval("__done"))

    def test_success_closes_panel_and_clears_query_and_results(self):
        self._run("addManualDayLink(7, { disabled: false, textContent: '+ 추가', isConnected: true })")
        self.assertEqual(self.ctx.eval("__els.dayLinkSearchPanel.style.display"), "none")
        self.assertEqual(self.ctx.eval("__els.dayLinkAddToggle.attrs['aria-expanded']"), "false")
        self.assertEqual(self.ctx.eval("__els.dayLinkAddToggle.textContent"), "+ 글 링크 추가")
        self.assertEqual(self.ctx.eval("__els.dayLinkQuery.value"), "")
        self.assertEqual(self.ctx.eval("__els.dayLinkSearchResults.innerHTML"), "")
        self.assertEqual(self.ctx.eval("__loadCount"), 1)
        self.assertEqual(self.ctx.eval("__alerts.length"), 0)

    def test_failure_keeps_panel_open_and_query(self):
        self.ctx.eval("__linkResult = { ok: false, status: 404 }; __linkData = { error: '글을 찾을 수 없습니다' };")
        btn = "{ disabled: false, textContent: '추가 중…', isConnected: true }"
        self._run(f"addManualDayLink(7, {btn})")
        self.assertEqual(self.ctx.eval("__els.dayLinkSearchPanel.style.display"), "")
        self.assertEqual(self.ctx.eval("__els.dayLinkQuery.value"), "제주")
        self.assertIn("검색 결과 1건", self.ctx.eval("__els.dayLinkSearchResults.innerHTML"))
        self.assertEqual(self.ctx.eval("__loadCount"), 0)
        self.assertEqual(self.ctx.eval("__alerts.length"), 1)
        self.assertIn("글을 찾을 수 없습니다", self.ctx.eval("__alerts[0]"))


if __name__ == "__main__":
    unittest.main()
