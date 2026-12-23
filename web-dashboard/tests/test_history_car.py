#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""History 탭 '자동차 설정' 분리 — 회귀 테스트

- history_people 에 kind('person' | 'car') 열이 생기고, 새 DB 는 가족 4명(person) +
  자동차(car) 다섯 선으로 시작합니다 (자동차 색 #0891b2).
- kind 열이 없던 예전 DB 는 열을 더하고, 인물로 들어가 있던 '자동차'(4b815eb)는
  car 로 옮깁니다. history_meta.car_lane_seeded 로 표시하므로 나중에 이름을 바꿔도
  다시 생기지 않으며 기존 인물 행과 시점은 건드리지 않습니다.
- POST /api/history/people 은 kind 를 받고(기본 person, 잘못된 값 400),
  PUT 은 color·kind 를 보내지 않으면 지금 값을 지킵니다.
- 자동차 선에 시점 등록·수정·삭제와 설정 변경은 관리자만 할 수 있습니다.
- dashboard.html 의 '자동차 설정'(data-cars) 버튼, history.js 의 openCars/모달 모드/
  짧은 이름/연식 표시를 확인합니다.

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
from _login_helper import login_viewer  # noqa: E402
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
# 4b815eb 모양: kind 열 없이 '자동차'가 인물 자리에 들어간 DB
PREV_SCHEMA = """
CREATE TABLE history_people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, birth TEXT, color TEXT NOT NULL);
CREATE TABLE history_events (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    photo_sha256 TEXT, updated_at TEXT NOT NULL);
CREATE TABLE history_event_people (
    event_id INTEGER NOT NULL, person_id INTEGER NOT NULL, PRIMARY KEY (event_id, person_id));
CREATE TABLE history_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO history_people (id, name, birth, color) VALUES
    (1, '박세진', '1983-04-09', '#2563eb'),
    (2, '와이프', '1986-12-14', '#db2777'),
    (3, '선우', '2017-09-07', '#16a34a'),
    (4, '서준', '2021-07-07', '#ea580c'),
    (5, '자동차', NULL, '#0891b2');
INSERT INTO history_meta (key, value) VALUES ('car_lane_seeded', '1');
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

        login_viewer(self.client)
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
        """자동차·kind 가 생기기 전(가족 4명 + 시점 1개)의 DB."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(OLD_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def make_prev_db(self):
        """4b815eb 모양(자동차 선이 인물로 들어 있고 kind 열은 없음)의 DB."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(PREV_SCHEMA)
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
        self.assertEqual([p["kind"] for p in people], ["person", "person", "person", "person", "car"])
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
        # 기존 행 1~4 는 이름·생일·색이 그대로이고 kind 는 person 입니다
        self.assertEqual(people[0], {"id": 1, "name": "박세진", "birth": "1983-04-09", "end_date": None, "color": "#2563eb", "kind": "person"})
        self.assertEqual(people[1], {"id": 2, "name": "와이프", "birth": "1986-12-14", "end_date": None, "color": "#db2777", "kind": "person"})
        self.assertEqual(people[2], {"id": 3, "name": "선우", "birth": "2017-09-07", "end_date": None, "color": "#16a34a", "kind": "person"})
        self.assertEqual(people[3], {"id": 4, "name": "서준", "birth": "2021-07-07", "end_date": None, "color": "#ea580c", "kind": "person"})
        # 새 자동차 선은 빈 출고일, 지정된 색, kind car
        self.assertEqual(people[4], {"id": 5, "name": "자동차", "birth": None, "end_date": None, "color": "#0891b2", "kind": "car"})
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

    def test_prev_commit_db_adds_kind_and_moves_car_lane_to_car(self):
        self.make_prev_db()
        self.make_admin(False)
        data = self.call("get", "/api/history").get_json()
        people = data["people"]
        self.assertEqual([p["name"] for p in people], ["박세진", "와이프", "선우", "서준", "자동차"])
        self.assertEqual([p["kind"] for p in people], ["person", "person", "person", "person", "car"])
        self.assertEqual(people[0], {"id": 1, "name": "박세진", "birth": "1983-04-09", "end_date": None, "color": "#2563eb", "kind": "person"})
        # 4b815eb 에서 인물 자리에 들어갔던 '자동차'가 car 로 옮겨집니다
        self.assertEqual(people[4], {"id": 5, "name": "자동차", "birth": None, "end_date": None, "color": "#0891b2", "kind": "car"})
        # 기존 시점은 그대로 남고, 이름이 다시 생기지 않습니다
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["people"], [3])
        self.assertEqual(len(people), 5)
        conn = sqlite3.connect(self.db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(history_people)")}
        conn.close()
        self.assertIn("kind", cols)

    def test_kind_migration_is_idempotent(self):
        self.make_prev_db()
        self.make_admin(True)
        people = None
        for _ in range(3):
            people = self.call("get", "/api/history").get_json()["people"]
        self.assertEqual(len(people), 5)
        self.assertEqual([p["kind"] for p in people], ["person", "person", "person", "person", "car"])
        self.assertEqual([p["name"] for p in people], ["박세진", "와이프", "선우", "서준", "자동차"])

    def test_renamed_car_lane_does_not_resurrect_and_keeps_kind_car(self):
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
        renamed = next(p for p in resp.get_json()["people"] if p["name"] == "우리 차")
        self.assertEqual(renamed["kind"], "car")

        # 다시 열어도 '자동차'가 되살아나지 않고 kind 도 car 그대로입니다
        reopened = self.call("get", "/api/history").get_json()["people"]
        names = [p["name"] for p in reopened]
        self.assertNotIn("자동차", names)
        self.assertIn("우리 차", names)
        self.assertEqual(len(names), 5)
        self.assertEqual(next(p for p in reopened if p["name"] == "우리 차")["kind"], "car")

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
            ("post", "/api/history/people", {"name": "아반떼", "kind": "car"}),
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

    # ---- 4. 항목 추가·kind 분리·색/종류 변경 ----

    def test_admin_can_add_lane_with_default_palette_color(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/people", json={"name": "집", "birth": "2018-05"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        added = next(p for p in data["people"] if p["name"] == "집")
        self.assertEqual(added["id"], data["id"])
        self.assertEqual(added["birth"], "2018-05")
        self.assertEqual(added["color"], "#7c3aed")   # 이미 쓰는 #0891b2 다음 팔레트 색
        self.assertEqual(added["kind"], "person")     # kind 를 안 보내면 인물
        self.assertEqual(len(data["people"]), 6)

    def test_post_accepts_kind_car_and_defaults_to_person(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/people", json={"name": "아반떼", "birth": "2019-04", "kind": "car"})
        self.assertEqual(resp.status_code, 200)
        added = next(p for p in resp.get_json()["people"] if p["name"] == "아반떼")
        self.assertEqual(added["kind"], "car")
        self.assertEqual(added["birth"], "2019-04")
        self.assertEqual(added["id"], resp.get_json()["id"])

        resp = self.call("post", "/api/history/people", json={"name": "부모님"})
        self.assertEqual(resp.status_code, 200)
        added = next(p for p in resp.get_json()["people"] if p["name"] == "부모님")
        self.assertEqual(added["kind"], "person")

    def test_post_rejects_invalid_kind(self):
        self.make_admin(True)
        for bad in ("truck", "Person1", "자동차", 123, ["car"]):
            with self.subTest(kind=bad):
                resp = self.call("post", "/api/history/people", json={"name": "아반떼", "kind": bad})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("person", resp.get_json()["error"])
        # 잘못된 요청은 아무것도 넣지 않습니다
        self.assertNotIn("아반떼", [p["name"] for p in self.call("get", "/api/history").get_json()["people"]])

    def test_people_and_cars_are_separated_by_kind(self):
        self.make_admin(True)
        data = self.call("get", "/api/history").get_json()
        self.assertEqual([p["name"] for p in data["people"] if p["kind"] == "person"],
                         ["가족 1", "가족 2", "가족 3", "가족 4"])
        self.assertEqual([p["name"] for p in data["people"] if p["kind"] == "car"], ["자동차"])

        resp = self.call("post", "/api/history/people", json={"name": "아반떼", "kind": "car"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([p["name"] for p in data["people"] if p["kind"] == "car"], ["자동차", "아반떼"])
        self.assertEqual(len([p for p in data["people"] if p["kind"] == "person"]), 4)

        resp = self.call("post", "/api/history/people", json={"name": "부모님"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([p["name"] for p in data["people"] if p["kind"] == "person"],
                         ["가족 1", "가족 2", "가족 3", "가족 4", "부모님"])
        self.assertNotIn("부모님", [p["name"] for p in data["people"] if p["kind"] == "car"])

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
        # color·kind 를 생략하면 기존 색(car 종류) 유지
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None}]})
        self.assertEqual(resp.status_code, 200)
        kept = next(p for p in resp.get_json()["people"] if p["id"] == car["id"])
        self.assertEqual(kept["color"], "#0891b2")
        self.assertEqual(kept["kind"], "car")
        # color 를 주면 바뀝니다
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None, "color": "#0D9488"}]})
        self.assertEqual(resp.status_code, 200)
        changed = next(p for p in resp.get_json()["people"] if p["id"] == car["id"])
        self.assertEqual(changed["color"], "#0d9488")
        self.assertEqual(changed["kind"], "car")
        # 잘못된 색은 거절
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "자동차", "birth": None, "color": "#12"}]})
        self.assertEqual(resp.status_code, 400)

    def test_put_preserves_kind_unless_explicit_and_valid(self):
        self.make_admin(True)
        car = next(p for p in self.call("get", "/api/history").get_json()["people"] if p["name"] == "자동차")
        # kind 를 보내지 않으면 이름·출고일을 고쳐도 자동차 그대로입니다
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "우리 차", "birth": "2023-05-01"}]})
        self.assertEqual(resp.status_code, 200)
        edited = next(p for p in resp.get_json()["people"] if p["id"] == car["id"])
        self.assertEqual(edited["name"], "우리 차")
        self.assertEqual(edited["birth"], "2023-05-01")
        self.assertEqual(edited["kind"], "car")
        self.assertEqual(edited["color"], "#0891b2")

        # 잘못된 kind 는 거절하고 아무것도 바꾸지 않습니다
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "다른 이름", "birth": None, "kind": "truck"}]})
        self.assertEqual(resp.status_code, 400)
        edited = next(p for p in self.call("get", "/api/history").get_json()["people"] if p["id"] == car["id"])
        self.assertEqual(edited["name"], "우리 차")
        self.assertEqual(edited["kind"], "car")

        # 명시한 유효한 kind 는 받아들입니다 (car → person)
        resp = self.call("put", "/api/history/people",
                         json={"people": [{"id": car["id"], "name": "우리 차", "birth": "2023-05-01", "kind": "person"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["kind"], "person")

    # ---- 5. dashboard.html · history.js ----

    def _short_name(self):
        m = re.search(r"const SHORT_NAMES = \{\s*(.*?)\s*\};", HISTORY_JS, flags=re.S)
        self.assertIsNotNone(m, "SHORT_NAMES 를 찾지 못했습니다")
        pairs = dict(re.findall(r"'([^']+)'\s*:\s*'([^']*)'", m.group(1)))
        fn = re.search(r"function shortName\(name, kind = 'person'\) \{\s*(.*?)\n  \}", HISTORY_JS, flags=re.S)
        self.assertIsNotNone(fn, "shortName 함수를 찾지 못했습니다")
        body = fn.group(1)
        self.assertIn("SHORT_NAMES[text]", body)
        self.assertIn("if (kind === 'car')", body)
        self.assertIn("text.slice(-2)", body)

        def short(name, kind="person"):
            text = str(name or "").strip()
            if text in pairs:
                return pairs[text]
            if kind == "car":
                return re.sub(r"\s+", "", text)[:3] or "차"
            return text[-2:]

        return short

    def test_short_name_keeps_person_rule_but_not_car_dongcha(self):
        short = self._short_name()
        self.assertEqual(short("박세진"), "세진")
        self.assertEqual(short("자동차"), "차")
        self.assertEqual(short("자동차", "person"), "차")
        self.assertEqual(short("자동차", "car"), "차")
        self.assertNotEqual(short("자동차"), "동차")
        self.assertEqual(short("선우"), "선우")
        # 자동차 선은 끝 글자가 아니라 앞쪽 세 글자까지 ('GLC220d' → '0d' 가 아님)
        self.assertEqual(short("GLC220d", "car"), "GLC")
        self.assertEqual(short("아반떼", "car"), "아반떼")
        self.assertEqual(short("우리 차", "car"), "우리차")

    def test_history_js_uses_short_name_everywhere_instead_of_raw_slice(self):
        self.assertNotIn("p.name.slice(-2)", HISTORY_JS)
        self.assertEqual(HISTORY_JS.count("shortName(p.name, p.kind)"), 2)
        self.assertNotIn("shortName(p.name)", HISTORY_JS)

    def test_car_age_label_shows_delivery_elapsed_not_human_age(self):
        self.assertIn("function ageLabel(birth, when, kind = 'person') {", HISTORY_JS)
        self.assertIn("if (kind === 'car') return carAgeLabel(birth, when);", HISTORY_JS)
        self.assertIn("function carAgeLabel(birth, when) {", HISTORY_JS)
        self.assertIn("출고 ${Math.floor(months / 12)}년차", HISTORY_JS)
        self.assertIn("출고 ${months}개월", HISTORY_JS)
        self.assertIn("return ' · 출고';", HISTORY_JS)
        # 카드의 이름·나이 표시는 두 곳 모두 kind 를 넘깁니다 (큰 화면 본문 + 좁은 화면)
        self.assertEqual(HISTORY_JS.count("ageLabel(p.birth, e.date, p.kind)"), 2)
        # 선 시작 점 설명은 자동차면 '출고', 사람이면 '태어남'
        self.assertIn("p.kind === 'car' ? '출고' : '태어남'", HISTORY_JS)

    def test_people_and_cars_modals_split_rows(self):
        self.assertIn("async function openCars() {", HISTORY_JS)
        self.assertIn("<h3>자동차 설정</h3>", HISTORY_JS)
        self.assertIn("출고·구입일을 넣으면 선이 그때부터 시작하고, 시점마다 연식·경과가 나옵니다.", HISTORY_JS)
        self.assertIn("state.data.people.filter((p) => (p.kind || 'person') === 'car')", HISTORY_JS)
        self.assertIn("<label>차종·이름", HISTORY_JS)
        self.assertIn("<label>출고일", HISTORY_JS)
        self.assertIn("placeholder=\"2023-05-01\"", HISTORY_JS)
        self.assertIn("＋ 자동차 추가", HISTORY_JS)
        self.assertIn("placeholder=\"예: GLC220d, 아반떼\"", HISTORY_JS)
        # 인물 설정은 자동차 줄을 뺍니다
        self.assertIn("state.data.people.filter((p) => (p.kind || 'person') !== 'car')", HISTORY_JS)
        self.assertIn("＋ 인물 추가", HISTORY_JS)
        self.assertIn("placeholder=\"예: 부모님, 반려동물\"", HISTORY_JS)
        self.assertNotIn("＋ 항목 추가", HISTORY_JS)

    def test_settings_save_with_kind(self):
        self.assertIn("async function saveLanes(kind) {", HISTORY_JS)
        self.assertIn("api('/people', 'PUT', { people: existing })", HISTORY_JS)
        self.assertIn("api('/people', 'POST', { ...item, kind })", HISTORY_JS)
        self.assertIn("async function savePeople() { await saveLanes('person'); }", HISTORY_JS)
        self.assertIn("async function saveCars() { await saveLanes('car'); }", HISTORY_JS)
        self.assertIn(".history-person-row.new", TEMPLATE)
        self.assertRegex(TEMPLATE, r"<script src=\"\{\{ url_for\('static', filename='history\.js'\) \}\}\"></script>")

    def test_modal_mode_tracks_which_dialog_is_open(self):
        self.assertIn("modalMode: null", HISTORY_JS)
        self.assertEqual(HISTORY_JS.count("state.modalMode = 'event'"), 1)
        self.assertEqual(HISTORY_JS.count("state.modalMode = 'people'"), 1)
        self.assertEqual(HISTORY_JS.count("state.modalMode = 'cars'"), 1)
        self.assertEqual(HISTORY_JS.count("state.modalMode = null"), 1)
        self.assertIn("if (state.modalMode === 'event') await saveEvent(ev.target);", HISTORY_JS)
        self.assertIn("else if (state.modalMode === 'cars') await saveCars();", HISTORY_JS)
        self.assertIn("else await savePeople();", HISTORY_JS)
        self.assertIn("else if ('cars' in b.dataset) openCars();", HISTORY_JS)

    def test_event_form_groups_people_and_cars(self):
        self.assertIn("group('인물', persons)", HISTORY_JS)
        self.assertIn("group('자동차', cars)", HISTORY_JS)
        self.assertIn("history-check-group", HISTORY_JS)
        self.assertIn("history-check-label", HISTORY_JS)
        self.assertIn(".history-form .history-check-group", TEMPLATE)
        self.assertIn(".history-form .history-check-label", TEMPLATE)

    def test_dashboard_has_cars_settings_button_next_to_people(self):
        self.assertRegex(
            TEMPLATE,
            r'<button type="button" data-people>👪 인물 설정</button>\s*'
            r'<button type="button" data-cars>🚗 자동차 설정</button>')


if __name__ == "__main__":
    unittest.main()
