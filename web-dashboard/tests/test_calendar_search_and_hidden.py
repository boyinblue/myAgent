#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 콘텐츠 달력·검색 + 숨김 글 필터 회귀 테스트

1) `/api/calendar` · `/api/calendar/week` 숨김 필터
   - 검색어가 없으면 숨긴 글을 제외합니다 (달력 개수·제목에 잡히지 않음)
   - 관리자의 `show_hidden=1` 이면 숨긴 글도 포함합니다 (비관리자의 `show_hidden=1` 은 무시)
   - 검색어가 있으면 숨긴 글도 결과에 포함합니다 ("숨길글은 검색에서는 보여져도 된다")
2) `/api/posts` 숨김 필터
   - 검색어가 없으면 기존처럼 숨김 토글(`hidden_only`)을 따릅니다
     (기본: 숨김 제외 · 관리자 `hidden_only=1`: 숨긴 글만)
   - 검색어가 있으면 숨긴 글도 검색 결과에 포함합니다
3) 프론트 JS (dashboard.html, quickjs 로 실행)
   - `searchPosts()`: 달력 보기에서 검색어가 있으면 날짜 선택(`selectedDate`)을 비우고
     리스트 보기로 전환해 전체 기간 검색 결과를 부릅니다 (검색어가 비면 달력에 머뭅니다)
   - `switchView('list')`: 달력 → 리스트로 실제 전환할 때만 `selectedDate` 를 비우고
     `loadPosts(1)` 을 부릅니다 (처음 시작의 `switchView('list'); loadPosts(1)` 은 중복 요청 없음)
   - `loadCalendar()`: 숨김 토글(`hiddenPostsMode`)이 켜져 있으면 `show_hidden=1` 을 같이 보냅니다
   - `toggleHiddenPosts()`: 달력에서 눌러도 `loadPosts(1)` 이 한 번만 나갑니다

실행: cd web-dashboard/tests && python3 -m unittest test_calendar_search_and_hidden -v
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, quote, urlparse

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

try:
    import quickjs
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

POSTS_SCHEMA = """
CREATE TABLE posts (
    id INTEGER PRIMARY KEY,
    title TEXT,
    url TEXT UNIQUE,
    platform TEXT,
    media_name TEXT,
    category TEXT,
    keywords TEXT,
    tags TEXT,
    images TEXT,
    gdrive_id TEXT,
    file_path TEXT,
    file_hash TEXT,
    comment TEXT,
    score INTEGER DEFAULT 0,
    remind_count INTEGER DEFAULT 0,
    crawler_version TEXT,
    is_parsed BOOLEAN DEFAULT 0,
    archived BOOLEAN DEFAULT 0,
    is_hidden BOOLEAN DEFAULT 0,
    created_at TEXT,
    event_dates TEXT,
    published_date TEXT,
    db_updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_sync_at DATETIME
);
"""

# (id, title, published_date, is_hidden)
POSTS = (
    (1, "트레드밀 인터벌 루틴", "2026-12-05T09:00:00+09:00", 0),
    (2, "트레드밀 착장 기록", "2026-12-06T09:00:00+09:00", 1),
    (3, "키즈노트 연말 정리", "2026-12-10T09:00:00+09:00", 0),
    (4, "키즈노트 숨긴 메모", "2026-11-20T09:00:00+09:00", 1),
    (5, "12월 마무리", "2026-12-30T09:00:00+09:00", 0),
)


class _PostsApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "archive").mkdir(parents=True)
        self.db_path = self.root / "archive" / "archive_index.db"
        conn = sqlite3.connect(self.db_path)
        conn.executescript(POSTS_SCHEMA)
        for post_id, title, published, hidden in POSTS:
            conn.execute(
                "INSERT INTO posts (id, title, url, platform, media_name, published_date, created_at, is_hidden) "
                "VALUES (?, ?, ?, 'Tistory', 'frankler', ?, ?, ?)",
                (post_id, title, f"https://frankler.tistory.com/{post_id}", published, published, hidden),
            )
        conn.commit()
        conn.close()
        patch = mock.patch.object(dashboard_app, "project_root", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def get(self, path):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def get_json(self, path):
        resp = self.get(path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()


class CalendarHiddenFilterTest(_PostsApiBase):
    # ---- 월간 달력 ----

    def test_month_calendar_without_search_excludes_hidden_posts(self):
        data = self.get_json("/api/calendar?year=2026&month=12")
        days = data["days"]
        self.assertEqual(sorted(days), ["2026-12-05", "2026-12-10", "2026-12-30"])
        self.assertNotIn("2026-12-06", days)   # 숨긴 글 제외
        self.assertEqual(days["2026-12-05"]["count"], 1)
        titles = [t["title"] for t in days["2026-12-05"]["titles"]]
        self.assertEqual(titles, ["트레드밀 인터벌 루틴"])

    def test_month_calendar_search_includes_hidden_posts(self):
        data = self.get_json(f"/api/calendar?year=2026&month=12&search={quote('트레드밀')}")
        days = data["days"]
        self.assertEqual(sorted(days), ["2026-12-05", "2026-12-06"])
        self.assertEqual(days["2026-12-05"]["count"], 1)
        self.assertEqual(days["2026-12-06"]["count"], 1)
        titles = [t["title"] for t in days["2026-12-06"]["titles"]]
        self.assertEqual(titles, ["트레드밀 착장 기록"])

    def test_month_calendar_show_hidden_admin_includes_hidden_posts(self):
        self.make_admin()
        data = self.get_json("/api/calendar?year=2026&month=12&show_hidden=1")
        self.assertIn("2026-12-06", data["days"])
        self.assertEqual(data["days"]["2026-12-06"]["count"], 1)

    def test_month_calendar_show_hidden_ignored_for_non_admin(self):
        self.make_admin(False)
        data = self.get_json("/api/calendar?year=2026&month=12&show_hidden=1")
        self.assertNotIn("2026-12-06", data["days"])

    # ---- 주간 달력 ----

    def test_week_calendar_without_search_excludes_hidden_posts(self):
        # 2026-12-03(목)이 속한 주: 2026-11-30(월) ~ 2026-12-06(일)
        data = self.get_json("/api/calendar/week?date=2026-12-03")
        self.assertEqual(data["week_start"], "2026-11-30")
        self.assertEqual(data["week_end"], "2026-12-06")
        by_date = {d["date"]: d for d in data["days"]}
        self.assertEqual(by_date["2026-12-05"]["count"], 1)
        self.assertEqual(by_date["2026-12-06"]["count"], 0)   # 숨긴 글 제외

    def test_week_calendar_search_includes_hidden_posts(self):
        data = self.get_json(f"/api/calendar/week?date=2026-12-03&search={quote('트레드밀')}")
        by_date = {d["date"]: d for d in data["days"]}
        self.assertEqual(by_date["2026-12-05"]["count"], 1)
        self.assertEqual(by_date["2026-12-06"]["count"], 1)
        self.assertEqual(by_date["2026-12-06"]["titles"][0]["title"], "트레드밀 착장 기록")

    def test_week_calendar_show_hidden_admin_includes_hidden_posts(self):
        self.make_admin()
        data = self.get_json("/api/calendar/week?date=2026-12-03&show_hidden=1")
        by_date = {d["date"]: d for d in data["days"]}
        self.assertEqual(by_date["2026-12-06"]["count"], 1)

    def test_week_calendar_show_hidden_ignored_for_non_admin(self):
        self.make_admin(False)
        data = self.get_json("/api/calendar/week?date=2026-12-03&show_hidden=1")
        by_date = {d["date"]: d for d in data["days"]}
        self.assertEqual(by_date["2026-12-06"]["count"], 0)


class PostsHiddenFilterTest(_PostsApiBase):
    def test_posts_without_search_excludes_hidden_posts(self):
        data = self.get_json("/api/posts?per_page=50")
        self.assertEqual(data["total"], 3)
        self.assertEqual(sorted(p["id"] for p in data["posts"]), [1, 3, 5])

    def test_posts_search_includes_hidden_posts(self):
        data = self.get_json(f"/api/posts?per_page=50&search={quote('트레드밀')}")
        self.assertEqual(data["total"], 2)
        self.assertEqual(sorted(p["id"] for p in data["posts"]), [1, 2])
        self.assertIn("트레드밀 착장 기록", [p["title"] for p in data["posts"]])

    def test_posts_search_includes_hidden_posts_for_non_admin_viewer(self):
        # 숨길글은 검색에서는 보여져도 된다 — 보기 권한(top-level)이 아니라 검색어 유무로만 갈립니다
        self.make_admin(False)
        data = self.get_json(f"/api/posts?per_page=50&search={quote('트레드밀')}")
        self.assertEqual(sorted(p["id"] for p in data["posts"]), [1, 2])

    def test_posts_search_with_hidden_only_also_skips_hidden_filter(self):
        self.make_admin()
        data = self.get_json(f"/api/posts?per_page=50&hidden_only=1&search={quote('트레드밀')}")
        self.assertEqual(sorted(p["id"] for p in data["posts"]), [1, 2])

    def test_posts_hidden_only_without_search_lists_only_hidden(self):
        self.make_admin()
        data = self.get_json("/api/posts?per_page=50&hidden_only=1")
        self.assertEqual(data["total"], 2)
        self.assertEqual(sorted(p["id"] for p in data["posts"]), [2, 4])

    def test_posts_hidden_only_requires_admin(self):
        self.make_admin(False)
        resp = self.get("/api/posts?hidden_only=1")
        self.assertEqual(resp.status_code, 403)


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class CalendarSearchScriptTest(unittest.TestCase):
    HARNESS_PRE = r"""
var __els = {};
function __el(id) {
  if (!__els[id]) {
    __els[id] = {
      id: id, value: '', innerHTML: '', textContent: '', style: {}, dataset: {},
      classList: { add: function () {}, remove: function () {}, toggle: function () {}, contains: function () { return false; } },
      addEventListener: function () {}, setAttribute: function () {}, scrollIntoView: function () {}
    };
  }
  return __els[id];
}
var document = { getElementById: function (id) { return __el(id); }, querySelector: function () { return __el('q'); } };
var window = { dashboardAdminAuthenticated: true, scrollTo: function () {}, addEventListener: function () {} };
var today = new Date('2026-12-31T10:00:00');
let currentPage = 1, currentView = 'list', hiddenPostsMode = false, selectedDate = '';
let calendarYear = 2026, calendarMonth = 12, calendarRange = 'month', weekReferenceDate = '2026-12-31';
let calendarExtras = { photos: {}, notes: new Set(), links: new Set(), covers: {} };
var keywordState = { loaded: true, token: 0 };
var __calls = { posts: [], calendar: [], keywords: 0 };
function loadKeywords() { __calls.keywords += 1; }
function renderPosts(posts) {}
function renderPagination(a, b) {}
function renderMonthCalendar(y, m, days) {}
function renderWeekCalendar(s, e, days) {}
function loadCalendarExtras() { return Promise.resolve(); }
function escapeHtml(s) { return s; }
async function readApiJson(resp) { return await resp.json(); }
function URLSearchParams(obj) {
  this.obj = {};
  var self = this;
  if (obj) { Object.keys(obj).forEach(function (k) { self.obj[k] = String(obj[k]); }); }
}
URLSearchParams.prototype.set = function (k, v) { this.obj[k] = String(v); };
URLSearchParams.prototype.get = function (k) { return this.obj[k]; };
URLSearchParams.prototype.toString = function () {
  var o = this.obj;
  return Object.keys(o).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(o[k]); }).join('&');
};
function fetch(url) {
  url = String(url);
  if (url.indexOf('/api/posts') === 0) __calls.posts.push(url);
  if (url.indexOf('/api/calendar') === 0) __calls.calendar.push(url);
  return Promise.resolve({ json: function () { return Promise.resolve({ posts: [], total: 0, page: 1, per_page: 20, days: {}, year: 2026, month: 12 }); } });
}
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval("\n".join([
            self.HARNESS_PRE,
            _fn("loadPosts"),
            _fn("switchView"),
            _fn("searchPosts"),
            _fn("toggleHiddenPosts"),
            _fn("loadCalendar"),
        ]))

    def run_js(self, code):
        result = self.ctx.eval(code)
        for _ in range(200):
            if not self.ctx.execute_pending_job():
                break
        return result

    def calls(self, kind):
        return json.loads(self.run_js(f"JSON.stringify(__calls.{kind})"))

    def query(self, url):
        return parse_qs(urlparse(url).query, keep_blank_values=True)

    # ---- 원인 A: 달력 보기에서 검색하면 전체 기간 리스트 검색 ----

    def test_search_in_calendar_view_switches_to_full_period_list(self):
        self.run_js("switchView('calendar'); selectedDate = '2026-12-10';")
        self.run_js("__calls.posts = []; __calls.calendar = [];")
        self.run_js("__el('searchInput').value = '생일'; searchPosts();")
        self.assertEqual(self.run_js("currentView"), "list")
        self.assertEqual(self.run_js("selectedDate"), "")
        posts = self.calls("posts")
        self.assertEqual(len(posts), 1)
        qs = self.query(posts[0])
        self.assertEqual(qs["search"], ["생일"])
        self.assertEqual(qs["published_on"], [""])   # 날짜 필터 없이 전체 기간 검색
        self.assertEqual(self.calls("calendar"), [])

    def test_search_in_calendar_view_with_blank_query_stays_in_calendar(self):
        self.run_js("switchView('calendar'); __calls.posts = []; __calls.calendar = [];")
        self.run_js("__el('searchInput').value = '   '; searchPosts();")
        self.assertEqual(self.run_js("currentView"), "calendar")
        self.assertEqual(self.calls("posts"), [])
        self.assertEqual(len(self.calls("calendar")), 1)

    def test_search_in_list_view_keeps_date_filter_behavior(self):
        self.run_js("currentView = 'list'; selectedDate = ''; __calls.posts = [];")
        self.run_js("__el('searchInput').value = '트레드밀'; searchPosts();")
        posts = self.calls("posts")
        self.assertEqual(len(posts), 1)
        qs = self.query(posts[0])
        self.assertEqual(qs["search"], ["트레드밀"])
        self.assertEqual(qs["published_on"], [""])

    # ---- 원인 B: 달력 → 리스트 전환 시 selectedDate 초기화 ----

    def test_initial_switch_view_list_does_not_duplicate_load(self):
        self.run_js("__calls.posts = []; switchView('list');")
        self.assertEqual(self.calls("posts"), [])

    def test_switch_from_calendar_to_list_clears_selected_date_and_reloads(self):
        self.run_js("switchView('calendar'); selectedDate = '2026-12-10'; __calls.posts = [];")
        self.run_js("switchView('list');")
        self.assertEqual(self.run_js("currentView"), "list")
        self.assertEqual(self.run_js("selectedDate"), "")
        posts = self.calls("posts")
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.query(posts[0])["published_on"], [""])

    # ---- 달력의 숨김 토글(show_hidden) ----

    def test_load_calendar_sends_show_hidden_only_when_toggle_is_on(self):
        self.run_js("hiddenPostsMode = false; calendarRange = 'month'; __calls.calendar = []; loadCalendar();")
        month_url = self.calls("calendar")[-1]
        self.assertTrue(month_url.startswith("/api/calendar?"))
        self.assertNotIn("show_hidden", self.query(month_url))

        self.run_js("hiddenPostsMode = true; __calls.calendar = []; loadCalendar();")
        month_url = self.calls("calendar")[-1]
        self.assertEqual(self.query(month_url)["show_hidden"], ["1"])

        self.run_js("calendarRange = 'week'; __calls.calendar = []; loadCalendar();")
        week_url = self.calls("calendar")[-1]
        self.assertTrue(week_url.startswith("/api/calendar/week?"))
        self.assertEqual(self.query(week_url)["show_hidden"], ["1"])

        self.run_js("hiddenPostsMode = false; __calls.calendar = []; loadCalendar();")
        week_url = self.calls("calendar")[-1]
        self.assertNotIn("show_hidden", self.query(week_url))

    def test_toggle_hidden_posts_from_calendar_loads_once(self):
        self.run_js("switchView('calendar'); selectedDate = '2026-12-10'; __calls.posts = [];")
        self.run_js("toggleHiddenPosts();")
        self.assertEqual(self.run_js("currentView"), "list")
        self.assertEqual(self.run_js("hiddenPostsMode"), True)
        self.assertEqual(self.run_js("selectedDate"), "")
        posts = self.calls("posts")
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.query(posts[0])["hidden_only"], ["1"])


if __name__ == "__main__":
    unittest.main()
