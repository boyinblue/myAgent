#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""History 탭에 '자동차' 선 추가 — 회귀 테스트

- 새 DB 는 가족 4명 + 자동차, 다섯 선으로 시작합니다 (자동차 색 #0891b2).
- 이미 쓰던 DB(가족 4명만 있음)는 처음 열 때 '자동차'를 한 번만 넣고,
  history_meta.car_lane_seeded 로 표시하므로 나중에 이름을 바꿔도 다시 생기지 않습니다.
  기존 인물 행과 시점은 건드리지 않습니다.
- 자동차 선에 시점 등록·수정·삭제는 관리자만 할 수 있습니다.
- POST /api/history/people 로 새 항목을 추가하고, PUT 으로 색도 바꿀 수 있습니다.
- history.js 의 짧은 이름은 '박세진' → '세진' 그대로, '자동차'는 '동차'가 아니라 '차' 입니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import history  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

HISTORY_JS = (WEB_DASHBOARD_DIR / "static" / "history.js").read_text(encoding="utf-8")
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
OLD_SCHEMA = """
CREATE TABLE history_people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, birth TEXT, color TEXT NOT NULL);
CREATE TABLE history_events (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    photo_sha256 TEXT, updated_at TEXT NOT NULL);
CREATE TABLE history_event_people (
    event_id INTEGER NOT NULL, person_id INTEGER NOT NULL, PRIMARY KEY (event_id, person_id));
INSERT INTO history_people (id, name, birth, color) VALUES
    (1, '박세진', '1983-04-09', '#2563eb'),
    (2, '와이프', '1986-12-14', '#db2777'),
    (3, '선우', '2017-09-07', '#16a34a'),
    (4, '서준', '2021-07-07', '#ea580c');
INSERT INTO history_events (id, date, title, note, updated_at) VALUES
    (1, '2017-09-07', '선우 태어남', '', '2026-01-01T00:00:00');
INSERT INTO history_event_people (event_id, person_id) VALUES (1, 3);
"""


class HistoryCarLaneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.archive_path = Path(self.tmp.name) / "archive_index.db"
        pix.connect(self.db_path).close()
        ac = sqlite3.connect(self.archive_path)
        ac.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY, is_hidden INTEGER)")
        ac.commit()
        ac.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        def archive_conn():
            c = sqlite3.connect(self.archive_path)
            c.row_factory = sqlite3.Row
            return c

        self.client = dashboard_app.app.test_client()
        for p in (
            mock.patch.object(photos, "_db", side_effect=fresh_db),
            mock.patch.object(dashboard_app, "get_db_connection", side_effect=archive_conn),
        ):
            p.start()
            self.addCleanup(p.stop)

    # ---- 도우미 ----

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def make_old_db(self):
        """자동차가 생기기 전(가족 4명 + 시점 1개)의 DB."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(OLD_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ---- 1. 새 DB ----

    def test_fresh_db_seeds_five_lanes_including_car(self):
        self.make_admin(False)
        resp = self.call("get", "/api/history")
        self.assertEqual(resp.status_code, 200)
        people = resp.get_json()["people"]
        self.assertEqual([p["name"] for p in people], ["가족 1", "가족 2", "가족 3", "가족 4", "자동차"])
        self.assertEqual([p["id"] for p in people], [1, 2, 3, 4, 5])
        car = people[4]
        self.assertEqual(car["color"], "#0891b2")
        colors = [p["color"] for p in people]
        self.assertEqual(len(set(colors)), 5, "다섯 선의 색이 모두 달라야 합니다")

    def test_fresh_db_seed_is_idempotent(self):
        self.make_admin(True)
        for _ in range(3):
            self.assertEqual(len(self.call("get", "/api/history").get_json()["people"]), 5)
        conn = sqlite3.connect(self.db_path)
        flag = conn.execute("SELECT value FROM history_meta WHERE key = 'car_lane_seeded'").fetchone()
        conn.close()
        self.assertEqual(flag[0], "1")

    # ---- 2. 기존 DB 마이그레이션 ----

    def test_existing_db_gets_car_lane_once_and_preserves_existing_rows(self):
        self.make_old_db()
        self.make_admin(False)
        data = self.call("get", "/api/history").get_json()
        people = data["people"]
        self.assertEqual([p["name"] for p in people], ["박세진", "와이프", "선우", "서준", "자동차"])
        # 기존 행 1~4 는 이름·생일·색이 그대로입니다
        self.assertEqual(people[0], {"id": 1, "name": "박세진", "birth": "1983-04-09", "color": "#2563eb"})
        self.assertEqual(people[1], {"id": 2, "name": "와이프", "birth": "1986-12-14", "color": "#db2777"})
        self.assertEqual(people[2], {"id": 3, "name": "선우", "birth": "2017-09-07", "color": "#16a34a"})
        self.assertEqual(people[3], {"id": 4, "name": "서준", "birth": "2021-07-07", "color": "#ea580c"})
        # 새 자동차 선은 빈 생일, 지정된 색
        self.assertEqual(people[4], {"id": 5, "name": "자동차", "birth": None, "color": "#0891b2"})
        # 기존 시점은 그대로 남습니다
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["title"], "선우 태어남")
        self.assertEqual(data["events"][0]["people"], [3])

        # 다시 열어도 자동차가 두 번 생기지 않습니다
        self.assertEqual(len(self.call("get", "/api/history").get_json()["people"]), 5)
        conn = sqlite3.connect(self.db_path)
        flag = conn.execute("SELECT value FROM history_meta WHERE key = 'car_lane_seeded'").fetchone()
        conn.close()
        self.assertEqual(flag[0], "1")

    def test_renamed_car_lane_does_not_resurrect(self):
        self.make_old_db()
        self.make_admin(True)
        data = self.call("get", "/api/history").get_json()
        car = next(p for p in data["people"] if p["name"] == "자동차")
        people = [dict(p) for p in data["people"]]
        for p in people:
            if p["id"] == car["id"]:
                p["name"] = "우리 차"
        resp = self.call("put", "/api/history/people", json={"people": people})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("자동차", [p["name"] for p in resp.get_json()["people"]])
        self.assertIn("우리 차", [p["name"] for p in resp.get_json()["people"]])

        # 다시 열어도 '자동차'가 되살아나지 않습니다
        names = [p["name"] for p in self.call("get", "/api/history").get_json()["people"]]
        self.assertNotIn("자동차", names)
        self.assertIn("우리 차", names)
        self.assertEqual(len(names), 5)

    # ---- 3. 자동차 선 시점 등록·수정·삭제 (관리자 전용) ----

    def car_id(self):
        people = self.call("get", "/api/history").get_json()["people"]
        return next(p["id"] for p in people if p["name"] == "자동차")

    def test_non_admin_cannot_add_edit_delete_car_event_or_add_lane(self):
        self.make_admin(False)
        car = self.car_id()
        body = {"date": "2025-03-15", "title": "차 출고", "note": "", "people": [car], "photo_id": None}
        for method, path, payload in (
            ("post", "/api/history/events", body),
            ("put", "/api/history/events/1", body),
            ("delete", "/api/history/events/1", None),
            ("post", "/api/history/people", {"name": "집"}),
            ("put", "/api/history/people", {"people": [{"id": car, "name": "자동차", "birth": None}]}),
        ):
            with self.subTest(method=method, path=path):
                resp = self.call(method, path, json=payload) if payload is not None else self.call(method, path)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json().get("code"), "admin_required")
                self.assertEqual(resp.get_json().get("error"), ADMIN_ERROR)

    def test_admin_can_create_edit_delete_event_on_car_lane(self):
        self.make_admin(True)
        car = self.car_id()
        resp = self.call("post", "/api/history/events",
                         json={"date": "2025-03-15", "title": "GLC220d 출고", "note": "첫 세차",
                               "people": [car], "photo_id": None})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        event_id = data["id"]
        self.assertEqual(data["events"][-1]["people"], [car])
        self.assertEqual(data["events"][-1]["title"], "GLC220d 출고")

        # 다른 사람(1번)과 함께 자동차 선에도 걸친 시점으로 고치기
        resp = self.call("put", f"/api/history/events/{event_id}",
                         json={"date": "2025-03-16", "title": "출고 다음 날", "note": "", "people": [1, car]})
        self.assertEqual(resp.status_code, 200)
        edited = next(e for e in resp.get_json()["events"] if e["id"] == event_id)
        self.assertEqual(edited["date"], "2025-03-16")
        self.assertEqual(edited["title"], "출고 다음 날")
        self.assertEqual(edited["people"], [1, car])

        resp = self.call("delete", f"/api/history/events/{event_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["events"], [])

    # ---- 4. 항목 추가·색 변경 ----

    def test_admin_can_add_lane_with_default_palette_color(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/people", json={"name": "집", "birth": "2018-05"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        added = next(p for p in data["people"] if p["name"] == "집")
        self.assertEqual(added["id"], data["id"])
        self.assertEqual(added["birth"], "2018-05")
        self.assertEqual(added["color"], "#7c3aed")   # 이미 쓰는 #0891b2 다음 팔레트 색
        self.assertEqual(len(data["people"]), 6)

    def test_add_lane_rejects_duplicate_name_and_bad_color(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/people", json={"name": "자동차"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("이미 있습니다", resp.get_json()["error"])
        resp = self.call("post", "/api/history/people", json={"name": "집", "color": "red"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/history/people", json={"name": ""})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/history/people", json={"name": "집", "birth": "2018-13"})
        self.assertEqual(resp.status_code, 400)

    def test_put_updates_color_only_when_given(self):
        self.make_admin(True)
        data = self.call("get", "/api/history").get_json()
        car = next(p for p in data["people"] if p["name"] == "자동차")
        # color 를 생략하면 기존 색 유지
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["color"], "#0891b2")
        # color 를 주면 바뀝니다
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None, "color": "#0D9488"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["color"], "#0d9488")
        # 잘못된 색은 거절
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None, "color": "#12"}]})
        self.assertEqual(resp.status_code, 400)

    # ---- 5. history.js 짧은 이름·항목 추가 ----

    def _short_name(self):
        m = re.search(r"const SHORT_NAMES = \{\s*(.*?)\s*\};", HISTORY_JS, flags=re.S)
        self.assertIsNotNone(m, "SHORT_NAMES 를 찾지 못했습니다")
        pairs = dict(re.findall(r"'([^']+)'\s*:\s*'([^']*)'", m.group(1)))
        fn = re.search(r"function shortName\(name\) \{\s*(.*?)\n  \}", HISTORY_JS, flags=re.S)
        self.assertIsNotNone(fn, "shortName 함수를 찾지 못했습니다")
        self.assertIn("SHORT_NAMES[text] || text.slice(-2)", fn.group(1))
        return lambda name: pairs.get(str(name or "")) or str(name or "")[-2:]

    def test_short_name_keeps_person_rule_but_not_car_dongcha(self):
        short = self._short_name()
        self.assertEqual(short("박세진"), "세진")
        self.assertEqual(short("자동차"), "차")
        self.assertNotEqual(short("자동차"), "동차")
        self.assertEqual(short("선우"), "선우")

    def test_history_js_uses_short_name_everywhere_instead_of_raw_slice(self):
        self.assertNotIn("p.name.slice(-2)", HISTORY_JS)
        self.assertEqual(HISTORY_JS.count("shortName(p.name)"), 2)

    def test_people_modal_has_new_lane_row_and_posts_it(self):
        self.assertIn("＋ 항목 추가", HISTORY_JS)
        self.assertIn("api('/people', 'POST', person)", HISTORY_JS)
        self.assertIn(".history-person-row.new", TEMPLATE)
        self.assertRegex(TEMPLATE, r"<script src=\"\{\{ url_for\('static', filename='history\.js'\) \}\}\"></script>")


if __name__ == "__main__":
    unittest.main()
