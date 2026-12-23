#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📋 날짜별 로그 · 몸무게 · 운동 · 꼬몽(피클)과의 대화 히스토리 회귀 테스트

1) 저장소(tools/life_logs.py): archive_index.db 에 4개 테이블(daily_logs · weight_logs ·
   workout_logs · pickle_chat_logs)을 자동 생성하고 기존 데이터(day_notes 등)를 건드리지 않습니다.
2) API(web-dashboard/life_logs_api.py): 관리자 전용 — 비로그인 401 login_required,
   로그인한 비관리자 403 admin_required (GET 포함 모든 라우트), 관리자 200.
   하루치 조회 · 몸무게 추이 · 로그/몸무게/운동 CRUD · 대화 요약 day 당 1건 upsert.
3) UI(dashboard.html): 관리자 HTML 에만 '📋 오늘의 로그 · 몸무게 · 운동 · 대화' 섹션·
   관리자 CSS·life_logs.js 가 내려가고, 비관리자 HTML 에는 전혀 없습니다.
4) tools/life_logs.py 헬퍼·CLI: 밤마다 대화 기록 스크립트에서 바로 부를 수 있는
   record_chat 등 헬퍼와 chat-put(과거 날짜 포함)·weight-add·show·weight-trend.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import re
import sqlite3
import subprocess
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
import life_logs as store  # noqa: E402  (tools/life_logs.py)
import life_logs_api as ll_api  # noqa: E402
from _login_helper import assert_login_required, login_viewer, logout  # noqa: E402

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
LIFE_LOGS_JS = (WEB_DASHBOARD_DIR / "static" / "life_logs.js").read_text(encoding="utf-8")
DAY = "2026-12-23"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _render_dashboard(is_admin):
    with dashboard_app.app.test_request_context("/dashboard"):
        from flask import render_template, session
        session["authenticated"] = True
        session["username"] = "boss" if is_admin else "viewer"
        session["display_name"] = "관리자" if is_admin else "일반 사용자"
        session["role"] = "admin" if is_admin else "user"
        session["admin_authenticated"] = bool(is_admin)
        return render_template(
            "dashboard.html", server_git={},
            current_user={"username": session["username"], "display_name": session["display_name"],
                          "role": session["role"]},
            is_admin_user=is_admin)


class LifeLogsApiTest(unittest.TestCase):
    """실제 Flask test client 로 /api/life-logs... 를 부릅니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.archive_path = Path(self.tmp.name) / "archive_index.db"

        # 기존 아카이브 DB 를 흉내: 날짜별 일기(day_notes)·posts 가 이미 있고 데이터가 들어 있음
        conn = sqlite3.connect(self.archive_path)
        conn.execute("CREATE TABLE day_notes (date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT)")
        conn.execute("INSERT INTO day_notes (date, note, updated_at) VALUES ('2026-12-22', '기존 일기', '2026-12-22T23:00:00')")
        conn.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO posts (id, title) VALUES (1, '기존 글')")
        conn.commit()
        conn.close()

        ll_api.set_db_path(str(self.archive_path))
        self.addCleanup(ll_api.set_db_path, None)

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def db(self):
        conn = sqlite3.connect(self.archive_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- 자동 마이그레이션 ----

    def test_tables_auto_created_and_existing_data_kept(self):
        self.make_admin(True)
        resp = self.call("get", f"/api/life-logs?day={DAY}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["day"], DAY)
        self.assertEqual((data["daily"], data["weights"], data["workouts"]), ([], [], []))
        self.assertIsNone(data["chat"])

        conn = self.db()
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name in store.TABLES:
                self.assertIn(name, tables)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            for name in ("idx_daily_logs_day", "idx_weight_logs_day", "idx_workout_logs_day",
                         "idx_pickle_chat_logs_day"):
                self.assertIn(name, indexes)
            # 기존 데이터는 그대로
            self.assertEqual(conn.execute("SELECT note FROM day_notes WHERE date='2026-12-22'").fetchone()[0], "기존 일기")
            self.assertEqual(conn.execute("SELECT title FROM posts WHERE id=1").fetchone()[0], "기존 글")
        finally:
            conn.close()

    # ---- 권한 ----

    def test_requires_login_401_for_every_route(self):
        logout(self.client)
        endpoints = [
            ("get", f"/api/life-logs?day={DAY}", None),
            ("get", "/api/life-logs/weight?days=90", None),
            ("post", "/api/life-logs/daily", {"day": DAY, "content": "x"}),
            ("delete", "/api/life-logs/daily/1", None),
            ("post", "/api/life-logs/weight", {"day": DAY, "weight_kg": 83.6}),
            ("delete", "/api/life-logs/weight/1", None),
            ("post", "/api/life-logs/workout", {"day": DAY, "kind": "트레드밀"}),
            ("delete", "/api/life-logs/workout/1", None),
            ("put", f"/api/life-logs/chat/{DAY}", {"summary": "요약"}),
        ]
        for method, path, body in endpoints:
            with self.subTest(method=method, path=path):
                kw = {"json": body} if body is not None else {}
                resp = self.call(method, path, **kw)
                assert_login_required(self, resp)

    def test_non_admin_gets_403_admin_required_and_no_data_leak(self):
        # 관리자가 미리 개인 기록을 넣어 둠
        self.make_admin(True)
        self.assertEqual(self.call("post", "/api/life-logs/weight",
                                   json={"day": DAY, "weight_kg": 83.6}).status_code, 200)
        self.assertEqual(self.call("put", f"/api/life-logs/chat/{DAY}",
                                   json={"summary": "개인 대화 요약"}).status_code, 200)
        self.make_admin(False)   # 로그인한 일반 사용자
        endpoints = [
            ("get", f"/api/life-logs?day={DAY}", None),
            ("get", "/api/life-logs/weight?days=90", None),
            ("post", "/api/life-logs/daily", {"day": DAY, "content": "x"}),
            ("delete", "/api/life-logs/daily/1", None),
            ("post", "/api/life-logs/weight", {"day": DAY, "weight_kg": 70}),
            ("delete", "/api/life-logs/weight/1", None),
            ("post", "/api/life-logs/workout", {"day": DAY, "kind": "트레드밀"}),
            ("delete", "/api/life-logs/workout/1", None),
            ("put", f"/api/life-logs/chat/{DAY}", {"summary": "요약"}),
        ]
        for method, path, body in endpoints:
            with self.subTest(method=method, path=path):
                kw = {"json": body} if body is not None else {}
                resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)
                self.assertNotIn("83.6", resp.get_data(as_text=True))
                self.assertNotIn("개인 대화 요약", resp.get_data(as_text=True))
        # 비관리자가 아무것도 바꾸지 못했는지 확인
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM weight_logs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_logs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM workout_logs").fetchone()[0], 0)
        finally:
            conn.close()

    # ---- 날짜별 로그 ----

    def test_daily_log_crud(self):
        self.make_admin(True)
        resp = self.call("post", "/api/life-logs/daily",
                         json={"day": DAY, "content": "아침 브리핑·출근", "logged_at": "08:30", "category": "work"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        item = resp.get_json()["item"]
        self.assertEqual(item["day"], DAY)
        self.assertEqual(item["logged_at"], "08:30")
        self.assertEqual(item["category"], "work")
        self.assertEqual(item["source"], "manual")
        self.assertTrue(item["created_at"])

        resp = self.call("post", "/api/life-logs/daily", json={"day": DAY, "content": "점심 트레드밀 32분"})
        self.assertEqual(resp.status_code, 200)
        second = resp.get_json()["item"]
        self.assertEqual(second["category"], "general")
        self.assertIsNone(second["logged_at"])

        data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual([d["content"] for d in data["daily"]], ["아침 브리핑·출근", "점심 트레드밀 32분"])

        resp = self.call("delete", f"/api/life-logs/daily/{item['id']}")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual([d["id"] for d in data["daily"]], [second["id"]])
        # 이미 지운 기록은 404
        self.assertEqual(self.call("delete", f"/api/life-logs/daily/{item['id']}").status_code, 404)

    def test_daily_log_validation(self):
        self.make_admin(True)
        for body in (
            {"day": "2026/12/23", "content": "x"},
            {"day": DAY, "content": "   "},
            {"day": DAY, "content": "x", "logged_at": "25:99"},
        ):
            with self.subTest(body=body):
                resp = self.call("post", "/api/life-logs/daily", json=body)
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
                self.assertIn("error", resp.get_json())
        self.assertEqual(self.call("get", "/api/life-logs?day=2026-13-99").status_code, 400)

    def test_default_day_is_today(self):
        self.make_admin(True)
        resp = self.call("get", "/api/life-logs")
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(resp.get_json()["day"], r"^\d{4}-\d{2}-\d{2}$")

    # ---- 몸무게 ----

    def test_weight_crud_and_trend(self):
        self.make_admin(True)
        resp = self.call("post", "/api/life-logs/weight",
                         json={"day": DAY, "weight_kg": 83.6, "memo": "아침 공복", "measured_at": "07:30"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        first = resp.get_json()["item"]
        self.assertEqual(first["weight_kg"], 83.6)
        self.assertEqual(first["memo"], "아침 공복")
        self.assertEqual(first["measured_at"], "07:30")

        # 추이용: 다른 날짜 기록 2건 (한 건은 30일 범위 밖)
        for day, kg in (("2026-09-01", 85.0), ("2026-12-01", 84.0)):
            self.assertEqual(self.call("post", "/api/life-logs/weight",
                                       json={"day": day, "weight_kg": kg}).status_code, 200)
        # 같은 날 체지방 메모 추가
        resp = self.call("post", "/api/life-logs/weight",
                         json={"day": DAY, "weight_kg": 83.2, "body_fat_pct": 21.5, "measured_at": "07:40"})
        self.assertEqual(resp.status_code, 200)
        second = resp.get_json()["item"]

        day_data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual([w["weight_kg"] for w in day_data["weights"]], [83.6, 83.2])
        self.assertEqual(day_data["weights"][1]["body_fat_pct"], 21.5)

        trend = self.call("get", f"/api/life-logs/weight?days=90&until={DAY}").get_json()
        self.assertTrue(trend["success"])
        self.assertEqual(trend["days"], 90)
        self.assertEqual(trend["to"], DAY)
        self.assertEqual(trend["count"], 3)   # 2026-09-01 은 90일 밖
        self.assertEqual([w["day"] for w in trend["items"]], ["2026-12-01", DAY, DAY])
        self.assertEqual(trend["latest"]["weight_kg"], 83.2)
        self.assertEqual(trend["change_kg"], -0.8)   # 83.2 - 84.0

        narrow = self.call("get", f"/api/life-logs/weight?days=30&until={DAY}").get_json()
        self.assertEqual(narrow["count"], 3)
        self.assertEqual(narrow["from"], "2026-11-24")

        # 삭제
        self.assertEqual(self.call("delete", f"/api/life-logs/weight/{first['id']}").status_code, 200)
        self.assertEqual(self.call("delete", f"/api/life-logs/weight/{first['id']}").status_code, 404)
        self.assertEqual(self.call("delete", f"/api/life-logs/weight/{second['id']}").status_code, 200)

    def test_weight_validation(self):
        self.make_admin(True)
        for body in (
            {"day": DAY, "weight_kg": ""},
            {"day": DAY, "weight_kg": "무거움"},
            {"day": DAY, "weight_kg": 0},
            {"day": DAY, "weight_kg": 999},
            {"day": DAY, "weight_kg": 80, "body_fat_pct": 200},
        ):
            with self.subTest(body=body):
                resp = self.call("post", "/api/life-logs/weight", json=body)
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
        for query in ("days=abc", "days=0", "days=99999"):
            with self.subTest(query=query):
                self.assertEqual(self.call("get", f"/api/life-logs/weight?{query}").status_code, 400)

    def test_weight_trend_empty(self):
        self.make_admin(True)
        trend = self.call("get", f"/api/life-logs/weight?until={DAY}").get_json()
        self.assertEqual(trend["count"], 0)
        self.assertIsNone(trend["latest"])
        self.assertIsNone(trend["change_kg"])
        self.assertEqual(trend["items"], [])

    # ---- 운동 ----

    def test_workout_crud(self):
        self.make_admin(True)
        resp = self.call("post", "/api/life-logs/workout", json={
            "day": DAY, "kind": "트레드밀", "duration_min": 32, "distance_km": 2.67,
            "calories": 310, "detail": "경사 12% · 5km/h", "performed_at": "12:40"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        item = resp.get_json()["item"]
        self.assertEqual(item["kind"], "트레드밀")
        self.assertEqual(item["duration_min"], 32)
        self.assertEqual(item["distance_km"], 2.67)
        self.assertEqual(item["calories"], 310)
        self.assertEqual(item["detail"], "경사 12% · 5km/h")
        self.assertEqual(item["performed_at"], "12:40")

        resp = self.call("post", "/api/life-logs/workout", json={
            "day": DAY, "kind": "하체 5종목", "detail": "스쿼트 5x5 80kg · 레그프레스 4x10"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.get_json()["item"]["duration_min"])

        data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual([w["kind"] for w in data["workouts"]], ["트레드밀", "하체 5종목"])  # 시각 있는 기록 먼저, 없는 기록은 뒤

        for body in (
            {"day": DAY, "kind": ""},
            {"day": DAY, "kind": "러닝", "duration_min": -5},
            {"day": DAY, "kind": "러닝", "distance_km": "많이"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.call("post", "/api/life-logs/workout", json=body).status_code, 400)

        self.assertEqual(self.call("delete", f"/api/life-logs/workout/{item['id']}").status_code, 200)
        self.assertEqual(self.call("delete", f"/api/life-logs/workout/{item['id']}").status_code, 404)

    # ---- 꼬몽과의 대화 upsert ----

    def test_chat_upsert_updates_same_day_and_allows_any_date(self):
        self.make_admin(True)
        resp = self.call("put", f"/api/life-logs/chat/{DAY}", json={
            "summary": "아침 브리핑, 몸무게 기록, myAgent 배포 논의",
            "highlights": ["아침 브리핑", "몸무게 83.6kg", "대화 히스토리 DB"],
            "has_sensitive_omitted": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        first = resp.get_json()["chat"]
        self.assertEqual(first["day"], DAY)
        self.assertEqual(first["highlights"], ["아침 브리핑", "몸무게 83.6kg", "대화 히스토리 DB"])
        self.assertEqual(first["has_sensitive_omitted"], 1)
        self.assertEqual(first["source"], "pickle")

        # 같은 날 다시 저장 → 한 건만 남고 내용·배지가 갱신됨
        resp = self.call("put", f"/api/life-logs/chat/{DAY}", json={
            "summary": "고친 요약", "highlights": '["하나", "둘"]', "has_sensitive_omitted": False})
        self.assertEqual(resp.status_code, 200)
        second = resp.get_json()["chat"]
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["summary"], "고친 요약")
        self.assertEqual(second["highlights"], ["하나", "둘"])
        self.assertEqual(second["has_sensitive_omitted"], 0)
        self.assertEqual(second["created_at"], first["created_at"])

        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pickle_chat_logs WHERE day=?", (DAY,)).fetchone()[0], 1)
        finally:
            conn.close()

        day_data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual(day_data["chat"]["summary"], "고친 요약")

        # 과거 날짜(피클 첫날 2026-11-13)도 그대로 저장할 수 있습니다 (백필 허용)
        resp = self.call("put", "/api/life-logs/chat/2026-11-13", json={"summary": "피클 첫날 대화"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["chat"]["day"], "2026-11-13")
        self.assertIsNone(resp.get_json()["chat"]["highlights"])

        # 하이라이트를 한 줄 문자열로 보내면 목록 한 건으로 정리
        resp = self.call("put", "/api/life-logs/chat/2026-12-24", json={"summary": "요약", "highlights": "한 줄 메모"})
        self.assertEqual(resp.get_json()["chat"]["highlights"], ["한 줄 메모"])

    def test_chat_validation(self):
        self.make_admin(True)
        self.assertEqual(self.call("put", f"/api/life-logs/chat/{DAY}", json={"summary": "  "}).status_code, 400)
        self.assertEqual(self.call("put", "/api/life-logs/chat/2026-13-99", json={"summary": "x"}).status_code, 400)

    # ---- 하루치 묶음 ----

    def test_day_returns_all_four_kinds_together(self):
        self.make_admin(True)
        self.call("post", "/api/life-logs/daily", json={"day": DAY, "content": "메모"})
        self.call("post", "/api/life-logs/weight", json={"day": DAY, "weight_kg": 83.6})
        self.call("post", "/api/life-logs/workout", json={"day": DAY, "kind": "트레드밀"})
        self.call("put", f"/api/life-logs/chat/{DAY}", json={"summary": "대화 요약"})
        data = self.call("get", f"/api/life-logs?day={DAY}").get_json()
        self.assertEqual(len(data["daily"]), 1)
        self.assertEqual(len(data["weights"]), 1)
        self.assertEqual(len(data["workouts"]), 1)
        self.assertEqual(data["chat"]["summary"], "대화 요약")
        # 다른 날짜는 비어 있음
        other = self.call("get", "/api/life-logs?day=2026-12-22").get_json()
        self.assertEqual((other["daily"], other["weights"], other["workouts"], other["chat"]), ([], [], [], None))


class LifeLogsUiTest(unittest.TestCase):
    """관리자 HTML 에만 카드·스타일·스크립트가 내려가는지 · JS 구문 · 배선 확인."""

    ADMIN_NEEDLES = (
        'id="lifeLogsSection"', "📋 오늘의 로그",
        'id="lifeLogsAddBtn"', 'onclick="toggleLifeLogMenu()"', 'id="lifeLogsAddMenu"',
        "chooseLifeLogForm('weight')", "chooseLifeLogForm('workout')", "chooseLifeLogForm('daily')",
        'onclick="closeLifeLogForm()"', 'id="lifeLogError"', 'id="lifeLogsGrid"',
        'id="lifeWeightCard"', 'id="lifeWeightForm"', 'id="lifeWorkoutCard"', 'id="lifeWorkoutForm"',
        'id="lifeDailyCard"', 'id="lifeDailyForm"', 'id="lifeChatCard"',
        'id="lifeWeightKg"', 'id="lifeWeightMemo"', 'onclick="saveLifeWeight()"',
        'id="lifeWorkoutKind"', 'id="lifeWorkoutMin"', 'id="lifeWorkoutKm"', 'id="lifeWorkoutDetail"',
        'onclick="saveLifeWorkout()"',
        'id="lifeDailyTime"', 'id="lifeDailyCategory"', 'id="lifeDailyContent"', 'onclick="saveLifeDaily()"',
        'id="lifeChatBox"', 'id="lifeWeightList"', 'id="lifeWorkoutList"', 'id="lifeDailyList"',
        "loadLifeLogs(date)", "/static/life_logs.js", ".life-log-card", ".life-log-form", ".life-chat-badge",
        ".life-logs-add-btn", ".life-logs-add-menu", ".life-log-add-choice", ".life-log-cancel",
        "@media (max-width: 560px)",
    )

    def test_admin_only_markup_css_and_script_isolation(self):
        admin_html = _render_dashboard(True)
        non_admin_html = _render_dashboard(False)
        for needle in self.ADMIN_NEEDLES:
            self.assertIn(needle, admin_html, f"관리자 HTML 에 {needle!r} 가 없습니다")
            self.assertNotIn(needle, non_admin_html, f"비관리자 HTML 에 {needle!r} 가 샜습니다")
        # 비관리자 HTML 어디에도 API 경로·함수 이름이 없습니다
        for needle in ("/api/life-logs", "loadLifeLogs", "saveLifeWeight", "deleteLifeLog", "life_logs.js"):
            self.assertNotIn(needle, non_admin_html, needle)

    def test_template_wiring(self):
        for needle in (
            "/*{% if is_admin_user %}*/if (typeof loadLifeLogs === 'function') loadLifeLogs(date);/*{% endif %}*/",
            "url_for('static', filename='life_logs.js')",
            "onclick=\"saveLifeWeight()\"", "onclick=\"saveLifeWorkout()\"", "onclick=\"saveLifeDaily()\"",
            "if(event.key==='Enter'){event.preventDefault(); saveLifeDaily();}",
            "<input type=\"number\" id=\"lifeWeightKg\" step=\"0.1\"",
            "<input type=\"time\" id=\"lifeDailyTime\"",
            # 기본은 한 줄 헤더 + ＋ 버튼만: 모든 카드·입력 폼·그리드가 hidden 으로 시작합니다
            'id="lifeLogsGrid" hidden', 'id="lifeWeightCard" data-kind="weight" hidden',
            'id="lifeWeightForm" hidden', 'id="lifeWorkoutForm" hidden', 'id="lifeDailyForm" hidden',
            'id="lifeChatCard" data-kind="chat" hidden', 'id="lifeLogsAddMenu" role="menu" hidden',
            ".life-logs-section.is-empty .life-logs-head { margin-bottom: 0; }",
            ".life-log-card[hidden], .life-log-form[hidden], .life-logs-grid[hidden], .life-logs-add-menu[hidden], .life-log-error[hidden] { display: none !important; }",
        ):
            self.assertIn(needle, TEMPLATE, needle)

    def test_static_js_wiring(self):
        for needle in (
            "fetch('/api/life-logs?day='", "adminSend(url", "'/api/life-logs/weight'",
            "'/api/life-logs/workout'", "'/api/life-logs/daily'", "'/api/life-logs/' + segment",
            "window.loadLifeLogs", "window.saveLifeWeight", "window.saveLifeWorkout",
            "window.saveLifeDaily", "window.deleteLifeLog",
            "window.toggleLifeLogMenu", "window.chooseLifeLogForm", "window.closeLifeLogForm",
            "applyVisibility", "hasRecords", "state.form = null;", "e.key !== 'Escape'",
            "민감 항목 제외됨", "불러오지 못했습니다",
            "authResync: false", "Content-Type", "encodeURIComponent(target)",
        ):
            self.assertIn(needle, LIFE_LOGS_JS, needle)
        # 기록이 없을 때 보여 주던 빈 안내 문구는 더 이상 쓰지 않습니다
        for gone in ("아직 기록된 대화가 없어요.", "아직 기록된 몸무게가 없습니다.", "아직 기록된 운동이 없습니다.",
                     "아직 오늘의 로그가 없습니다.", "불러오는 중..."):
            self.assertNotIn(gone, LIFE_LOGS_JS, gone)

    def test_static_js_syntax_esprima(self):
        import esprima
        esprima.parseScript(LIFE_LOGS_JS)

    def test_main_script_still_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        # 다른 테스트와 같은 방식 그대로: {{ }} 만 바꾸고 원본 템플릿의 Jinja 블록을 그대로 둔 채 검사
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


class LifeLogsToolsTest(unittest.TestCase):
    """tools/life_logs.py 헬퍼 + CLI."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "archive" / "archive_index.db"
        self.script = TOOLS_DIR / "life_logs.py"

    def cli(self, *args, stdin=None):
        return subprocess.run(
            [sys.executable, str(self.script), "--db", str(self.db_path), *args],
            input=stdin, capture_output=True, text=True, encoding="utf-8",
            cwd=str(TOOLS_DIR.parent), timeout=30)

    # ---- 헬퍼 ----

    def test_helpers_create_tables_and_record(self):
        chat = store.record_chat(DAY, "밤 대화 요약", highlights=["아침 브리핑", "몸무게"],
                                 has_sensitive_omitted=True, db_path=self.db_path)
        self.assertEqual(chat["day"], DAY)
        self.assertEqual(chat["highlights"], ["아침 브리핑", "몸무게"])
        self.assertEqual(chat["has_sensitive_omitted"], 1)

        w = store.record_weight(DAY, 83.6, measured_at="07:30", memo="아침 공복", db_path=self.db_path)
        self.assertEqual(w["weight_kg"], 83.6)
        wo = store.record_workout(DAY, "트레드밀", duration_min=32, distance_km=2.67,
                                  detail="경사 12% · 5km/h", db_path=self.db_path)
        self.assertEqual(wo["kind"], "트레드밀")
        d = store.record_daily(DAY, "점심 트레드밀 32분", logged_at="12:40", category="health", db_path=self.db_path)
        self.assertEqual(d["logged_at"], "12:40")

        snap = store.day_snapshot(DAY, db_path=self.db_path)
        self.assertEqual(len(snap["daily"]), 1)
        self.assertEqual(len(snap["weights"]), 1)
        self.assertEqual(len(snap["workouts"]), 1)
        self.assertEqual(snap["chat"]["summary"], "밤 대화 요약")

        # 같은 날 다시 기록하면 대화 요약은 갱신(1건 유지), 나머지는 여러 건 쌓임
        store.record_chat(DAY, "고친 요약", db_path=self.db_path)
        store.record_weight(DAY, 83.2, db_path=self.db_path)
        conn = store.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pickle_chat_logs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM weight_logs").fetchone()[0], 2)
            self.assertEqual(store.get_chat(conn, DAY)["summary"], "고친 요약")
        finally:
            conn.close()

    def test_invalid_inputs_raise_value_error(self):
        conn = store.connect(self.db_path)
        try:
            with self.assertRaises(ValueError):
                store.add_daily(conn, "2026-13-01", "x")
            with self.assertRaises(ValueError):
                store.add_daily(conn, DAY, "  ")
            with self.assertRaises(ValueError):
                store.add_weight(conn, DAY, 0)
            with self.assertRaises(ValueError):
                store.add_workout(conn, DAY, "")
            with self.assertRaises(ValueError):
                store.upsert_chat(conn, DAY, "")
            with self.assertRaises(ValueError):
                store.weight_trend(conn, days=0)
            with self.assertRaises(ValueError):
                store.add_weight(conn, DAY, 80, measured_at="99:99")
            # 시각 정규화: ISO 날짜·시각 → HH:MM
            row = store.add_workout(conn, DAY, "러닝", performed_at="2026-12-23T06:15:00+09:00")
            self.assertEqual(row["performed_at"], "06:15")
        finally:
            conn.close()

    # ---- CLI ----

    def test_cli_full_flow(self):
        r = self.cli("init")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(json.loads(r.stdout)["tables"]), set(store.TABLES))

        r = self.cli("weight-add", "--day", DAY, "--kg", "83.6", "--memo", "아침 공복", "--time", "07:30")
        self.assertEqual(r.returncode, 0, r.stderr)
        weight = json.loads(r.stdout)
        self.assertEqual((weight["day"], weight["weight_kg"], weight["measured_at"], weight["memo"]),
                         (DAY, 83.6, "07:30", "아침 공복"))

        r = self.cli("workout-add", "--day", DAY, "--kind", "트레드밀", "--minutes", "32",
                     "--distance", "2.67", "--calories", "310", "--detail", "경사 12% · 5km/h", "--time", "12:40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["kind"], "트레드밀")

        r = self.cli("daily-add", "--day", DAY, "--time", "12:40", "--category", "health",
                     "--content", "점심 트레드밀 32분")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["category"], "health")

        # 과거 날짜(2026-11-13) 대화도 저장 가능
        r = self.cli("chat-put", "--day", "2026-11-13", "--summary", "피클 첫날 대화 요약",
                     "--highlight", "첫 인사", "--highlight", "생일 알림 등록", "--sensitive-omitted")
        self.assertEqual(r.returncode, 0, r.stderr)
        chat = json.loads(r.stdout)
        self.assertEqual(chat["day"], "2026-11-13")
        self.assertEqual(chat["highlights"], ["첫 인사", "생일 알림 등록"])
        self.assertEqual(chat["has_sensitive_omitted"], 1)

        # 표준입력 JSON 으로 오늘 대화 기록 + 같은 날 다시 보내면 갱신
        payload = {"day": DAY, "summary": "오늘 나눈 대화 요약", "highlights": ["아침 브리핑", "배포"],
                   "has_sensitive_omitted": True}
        r = self.cli("chat-put", "--stdin-json", stdin=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(r.returncode, 0, r.stderr)
        first = json.loads(r.stdout)
        self.assertEqual(first["highlights"], ["아침 브리핑", "배포"])
        payload["summary"] = "고친 요약"
        r = self.cli("chat-put", "--stdin-json", stdin=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(json.loads(r.stdout)["id"], first["id"])
        self.assertEqual(json.loads(r.stdout)["summary"], "고친 요약")

        r = self.cli("chat-get", "--day", DAY)
        self.assertEqual(json.loads(r.stdout)["summary"], "고친 요약")

        r = self.cli("show", "--day", DAY)
        self.assertEqual(r.returncode, 0, r.stderr)
        snap = json.loads(r.stdout)
        self.assertEqual(len(snap["daily"]), 1)
        self.assertEqual(len(snap["weights"]), 1)
        self.assertEqual(len(snap["workouts"]), 1)
        self.assertEqual(snap["chat"]["summary"], "고친 요약")

        r = self.cli("weight-trend", "--days", "90", "--until", DAY)
        trend = json.loads(r.stdout)
        self.assertEqual(trend["count"], 1)
        self.assertEqual(trend["latest"]["weight_kg"], 83.6)

        r = self.cli("delete-weight", "--id", str(weight["id"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)["success"])
        self.assertEqual(json.loads(self.cli("show", "--day", DAY).stdout)["weights"], [])

    def test_cli_errors_exit_nonzero(self):
        r = self.cli("weight-add", "--day", "2026/12/23", "--kg", "83.6")
        self.assertEqual(r.returncode, 1)
        self.assertIn("YYYY-MM-DD", r.stderr)

        r = self.cli("daily-add", "--day", DAY, "--content", "   ")
        self.assertEqual(r.returncode, 1)
        self.assertIn("내용", r.stderr)

        r = self.cli("workout-add", "--day", DAY, "--kind", "러닝", "--minutes", "-3")
        self.assertEqual(r.returncode, 1)

        r = self.cli("chat-put", "--day", DAY, "--summary", "")
        self.assertEqual(r.returncode, 1)


class LifeLogsSlimUiBehaviorTest(unittest.TestCase):
    """한 줄 헤더 + ＋ 버튼으로 추가하는 '그날의 기록' 초슬림 UI 동작 (quickjs)."""

    ELEMENT_IDS = (
        ['lifeLogsSection', 'lifeLogsDate', 'lifeLogsAddBtn', 'lifeLogsAddMenu', 'lifeLogError', 'lifeLogsGrid',
         'lifeWeightCard', 'lifeWeightForm', 'lifeWeightList', 'lifeWeightKg', 'lifeWeightMemo', 'lifeWeightSave',
         'lifeWorkoutCard', 'lifeWorkoutForm', 'lifeWorkoutList', 'lifeWorkoutKind', 'lifeWorkoutMin',
         'lifeWorkoutKm', 'lifeWorkoutKcal', 'lifeWorkoutDetail', 'lifeWorkoutSave',
         'lifeDailyCard', 'lifeDailyForm', 'lifeDailyList', 'lifeDailyTime', 'lifeDailyCategory',
         'lifeDailyContent', 'lifeDailySave', 'lifeChatCard', 'lifeChatBox']
    )

    HARNESS = r"""
function __mkClassList() {
  var s = new Set();
  return {
    add: function (c) { s.add(c); },
    remove: function (c) { s.delete(c); },
    contains: function (c) { return s.has(c); },
    toggle: function (c, force) {
      if (force === undefined) { if (s.has(c)) { s.delete(c); return false; } s.add(c); return true; }
      if (force) s.add(c); else s.delete(c);
      return !!force;
    }
  };
}
var __els = {};
function __mkEl(id) {
  return {
    id: id, hidden: false, innerHTML: '', textContent: '', value: '', disabled: false,
    tagName: (id === 'lifeDailyCategory') ? 'SELECT' : 'INPUT', attrs: {}, style: {},
    classList: __mkClassList(), _listeners: {},
    setAttribute: function (k, v) { this.attrs[k] = String(v); },
    getAttribute: function (k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
    addEventListener: function (t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    focus: function () { __focused = id; },
    scrollIntoView: function () {},
    closest: function () { return null; }
  };
}
var __docListeners = {};
var document = {
  getElementById: function (id) { return __els[id] || null; },
  addEventListener: function (t, fn) { (__docListeners[t] = __docListeners[t] || []).push(fn); }
};
var window = {};
var __focused = null;
var __apiData = { day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null };
var __sent = [];
var __alerts = [];
function alert(m) { __alerts.push(String(m)); }
function confirm() { return true; }
function fetch(url) { __fetched = url; return Promise.resolve({ ok: true, status: 200 }); }
function readApiJson(resp) { return Promise.resolve(__apiData); }
function adminSend(url, opts) {
  __sent.push({ url: url, opts: opts });
  return Promise.resolve({ resp: { ok: true, status: 200 }, data: { success: true, item: { id: 1 } } });
}
function __resetUi() {
  __els = {};
  __els.lifeLogsSection = __mkEl('lifeLogsSection');
  __els.lifeLogsSection.classList.add('is-empty');
  __els.lifeLogsDate = __mkEl('lifeLogsDate');
  __els.lifeLogsAddBtn = __mkEl('lifeLogsAddBtn');
  __els.lifeLogsAddBtn.setAttribute('aria-expanded', 'false');
  __els.lifeLogsAddMenu = __mkEl('lifeLogsAddMenu'); __els.lifeLogsAddMenu.hidden = true;
  __els.lifeLogError = __mkEl('lifeLogError'); __els.lifeLogError.hidden = true;
  __els.lifeLogsGrid = __mkEl('lifeLogsGrid'); __els.lifeLogsGrid.hidden = true;
  ['lifeWeightCard', 'lifeWeightForm', 'lifeWeightList', 'lifeWeightKg', 'lifeWeightMemo', 'lifeWeightSave',
   'lifeWorkoutCard', 'lifeWorkoutForm', 'lifeWorkoutList', 'lifeWorkoutKind', 'lifeWorkoutMin',
   'lifeWorkoutKm', 'lifeWorkoutKcal', 'lifeWorkoutDetail', 'lifeWorkoutSave',
   'lifeDailyCard', 'lifeDailyForm', 'lifeDailyList', 'lifeDailyTime', 'lifeDailyCategory',
   'lifeDailyContent', 'lifeDailySave', 'lifeChatCard', 'lifeChatBox'].forEach(function (id) {
    __els[id] = __mkEl(id);
  });
  ['lifeWeightCard', 'lifeWeightForm', 'lifeWorkoutCard', 'lifeWorkoutForm',
   'lifeDailyCard', 'lifeDailyForm', 'lifeChatCard'].forEach(function (id) { __els[id].hidden = true; });
  __els.lifeDailyTime.value = '08:00';
  __els.lifeDailyCategory.value = 'general';
  __apiData = { day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null };
  __sent = []; __alerts = []; __focused = null;
  __done = false; __error = null;
}
var __done = false;
var __error = null;
"""

    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        self.ctx.eval(self.HARNESS)
        # life_logs.js 는 로드되면서 bindEnter 로 입력칸에 키 이벤트를 붙입니다
        self.ctx.eval("__resetUi();")
        self.ctx.eval(LIFE_LOGS_JS)

    def ev(self, code):
        return self.ctx.eval(code)

    def _run(self, expr):
        self.ctx.eval("__done = false; __error = null; " + expr + ".then(function(){ __done = true; }, function(e){ __error = String(e); });")
        for _ in range(200):
            if not self.ctx.execute_pending_job():
                break
        self.assertIsNone(self.ctx.eval("__error"))
        self.assertTrue(self.ctx.eval("__done"))

    def _load(self, data_js):
        self.ctx.eval(f"__apiData = {data_js};")
        self._run("window.loadLifeLogs('2026-12-23')")

    def _press_escape(self):
        self.ctx.eval("var __prevented = 0; (__docListeners['keydown'] || []).forEach(function (fn) { fn({ key: 'Escape', preventDefault: function () { __prevented += 1; } }); });")

    # ---- 기본 상태: 기록이 없으면 한 줄 헤더 + ＋ 버튼만 ----

    def test_empty_day_shows_only_header_and_plus_button(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        for card in ("lifeWeightCard", "lifeWorkoutCard", "lifeDailyCard", "lifeChatCard"):
            self.assertEqual(self.ev(f"__els.{card}.hidden"), True, card)
        for form in ("lifeWeightForm", "lifeWorkoutForm", "lifeDailyForm"):
            self.assertEqual(self.ev(f"__els.{form}.hidden"), True, form)
        self.assertEqual(self.ev("__els.lifeLogsGrid.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsSection.classList.contains('is-empty')"), True)
        self.assertEqual(self.ev("__els.lifeLogsAddMenu.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogError.hidden"), True)
        # 빈 안내 문구를 그리지 않습니다
        for box in ("lifeWeightList", "lifeWorkoutList", "lifeDailyList", "lifeChatBox"):
            self.assertEqual(self.ev(f"__els.{box}.innerHTML"), "", box)
        self.assertEqual(self.ev("__els.lifeLogsDate.textContent"), "2026-12-23")

    def test_only_recorded_items_are_shown(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [{id: 3, weight_kg: 83.6, measured_at: '07:30'}], workouts: [], chat: null }")
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), False)
        self.assertEqual(self.ev("__els.lifeWorkoutCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeChatCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsGrid.hidden"), False)
        self.assertEqual(self.ev("__els.lifeLogsSection.classList.contains('is-empty')"), False)
        self.assertIn("83.6 kg", self.ev("__els.lifeWeightList.innerHTML"))
        # 기록이 있어도 입력 폼은 기본으로 접혀 있습니다
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), True)

    def test_chat_card_shown_only_when_chat_exists(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: { summary: '오늘 대화 요약', highlights: ['배포'], updated_at: '2026-12-23T22:00:00' } }")
        self.assertEqual(self.ev("__els.lifeChatCard.hidden"), False)
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), True)
        self.assertIn("오늘 대화 요약", self.ev("__els.lifeChatBox.innerHTML"))

    # ---- ＋ 버튼 → 항목 고르기 → 입력 폼 하나만 ----

    def test_plus_button_toggles_menu(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        self.ev("window.toggleLifeLogMenu();")
        self.assertEqual(self.ev("__els.lifeLogsAddMenu.hidden"), False)
        self.assertEqual(self.ev("__els.lifeLogsAddBtn.attrs['aria-expanded']"), "true")
        self.ev("window.toggleLifeLogMenu();")
        self.assertEqual(self.ev("__els.lifeLogsAddMenu.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsAddBtn.attrs['aria-expanded']"), "false")

    def test_choose_form_shows_only_that_form_and_cancel_closes_it(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        self.ev("window.toggleLifeLogMenu(); window.chooseLifeLogForm('workout');")
        self.assertEqual(self.ev("__els.lifeLogsAddMenu.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsAddBtn.attrs['aria-expanded']"), "false")
        self.assertEqual(self.ev("__els.lifeWorkoutCard.hidden"), False)
        self.assertEqual(self.ev("__els.lifeWorkoutForm.hidden"), False)
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsGrid.hidden"), False)
        self.assertEqual(self.ev("__focused"), "lifeWorkoutKind")
        # 다른 항목을 고르면 그 폼만 엽니다
        self.ev("window.chooseLifeLogForm('daily');")
        self.assertEqual(self.ev("__els.lifeWorkoutForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeWorkoutCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyForm.hidden"), False)
        # 취소하면 폼이 접히고, 기록이 없으면 카드도 사라집니다
        self.ev("__els.lifeDailyContent.value = '쓰다 만 내용'; window.closeLifeLogForm();")
        self.assertEqual(self.ev("__els.lifeDailyForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsGrid.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyContent.value"), "")

    def test_closing_form_keeps_card_when_item_has_records(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [{id: 1, weight_kg: 80}], workouts: [], chat: null }")
        self.ev("window.chooseLifeLogForm('weight');")
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), False)
        self.ev("window.closeLifeLogForm();")
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), False)

    def test_escape_closes_menu_then_form(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        self.ev("window.toggleLifeLogMenu();")
        self._press_escape()
        self.assertEqual(self.ev("__els.lifeLogsAddMenu.hidden"), True)
        self.ev("window.chooseLifeLogForm('weight');")
        self._press_escape()
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), True)

    # ---- 저장하면 폼이 자동으로 접히고 방금 저장한 항목이 보입니다 ----

    def test_save_weight_collapses_form_and_reveals_item(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        self.ev("window.chooseLifeLogForm('weight'); __els.lifeWeightKg.value = '83.6'; __els.lifeWeightMemo.value = '아침 공복';")
        # 저장 후 다시 불러온 데이터에는 방금 넣은 몸무게가 있습니다
        self.ev("__apiData = { day: '2026-12-23', daily: [], weights: [{id: 9, weight_kg: 83.6, memo: '아침 공복'}], workouts: [], chat: null };")
        self._run("window.saveLifeWeight()")
        self.assertEqual(self.ev("__sent.length"), 1)
        self.assertEqual(self.ev("__sent[0].url"), "/api/life-logs/weight")
        payload = json.loads(self.ev("__sent[0].opts.body"))
        self.assertEqual((payload["day"], payload["weight_kg"], payload["memo"]), ("2026-12-23", 83.6, "아침 공복"))
        self.assertEqual(self.ev("__els.lifeWeightForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), False)
        self.assertIn("83.6 kg", self.ev("__els.lifeWeightList.innerHTML"))
        self.assertEqual(self.ev("__els.lifeWeightKg.value"), "")

    def test_save_daily_collapses_form_and_reveals_item(self):
        self._load("{ day: '2026-12-23', daily: [], weights: [], workouts: [], chat: null }")
        self.ev("window.chooseLifeLogForm('daily'); __els.lifeDailyContent.value = '점심 트레드밀 32분';")
        self.ev("__apiData = { day: '2026-12-23', daily: [{id: 5, content: '점심 트레드밀 32분', logged_at: '12:40', category: 'health'}], weights: [], workouts: [], chat: null };")
        self._run("window.saveLifeDaily()")
        self.assertEqual(self.ev("__sent[0].url"), "/api/life-logs/daily")
        self.assertEqual(self.ev("__els.lifeDailyForm.hidden"), True)
        self.assertEqual(self.ev("__els.lifeDailyCard.hidden"), False)
        self.assertIn("점심 트레드밀 32분", self.ev("__els.lifeDailyList.innerHTML"))

    def test_failed_load_shows_compact_error_without_empty_cards(self):
        self.ev("__apiData = { error: '서버 오류' }; __els.lifeLogsSection.classList.add('is-empty');")
        self.ev("var __okResp = true;")
        # 응답 ok=false 인 경우
        self.ctx.eval("function fetchBad() { return Promise.resolve({ ok: false, status: 500 }); }")
        self.ctx.eval("fetch = fetchBad;")
        self._run("window.loadLifeLogs('2026-12-23')")
        self.assertEqual(self.ev("__els.lifeLogError.hidden"), False)
        self.assertIn("서버 오류", self.ev("__els.lifeLogError.textContent"))
        self.assertEqual(self.ev("__els.lifeWeightCard.hidden"), True)
        self.assertEqual(self.ev("__els.lifeLogsGrid.hidden"), True)


if __name__ == "__main__":
    unittest.main()
