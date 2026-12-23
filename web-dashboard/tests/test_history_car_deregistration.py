#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""History 탭 '자동차 말소일' — 회귀 테스트

- history_people 에 end_date 열(자동차는 말소일, 아직 운행 중이면 NULL)이 생기고,
  end_date 가 없던 예전 DB 에는 자동으로 열을 더합니다. 기존 인물 행·자동차 기본 시드는 그대로입니다.
- POST /api/history/people 은 end_date 를 받고(YYYY-MM-DD, 잘못된 날짜·출고일보다 앞선 날짜는 400),
  PUT 은 end_date 를 보내면 저장·null 로 비우기, 생략하면 지금 값을 지킵니다.
- GET /api/history 의 people 응답에 end_date 가 들어가고, 열람은 누구나 200, 수정은 관리자만 403.
- history.js 는 말소일이 있는 자동차 선을 그날 끝내고 마름모 마커와 '말소 · YYYY-MM-DD' 이름표를 붙이며,
  자동차 설정 폼에 말소일 입력칸이 있습니다. esprima 로 구문을 검사합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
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

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

HISTORY_JS = (WEB_DASHBOARD_DIR / "static" / "history.js").read_text(encoding="utf-8")
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
# 말소일(end_date) 열이 없던 직전 DB (가족 4 + 자동차 1, kind 는 이미 있음)
PREV_NO_END_SCHEMA = """
CREATE TABLE history_people (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, birth TEXT, color TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'person');
CREATE TABLE history_events (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL, title TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    photo_sha256 TEXT, updated_at TEXT NOT NULL);
CREATE TABLE history_event_people (
    event_id INTEGER NOT NULL, person_id INTEGER NOT NULL, PRIMARY KEY (event_id, person_id));
CREATE TABLE history_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO history_people (id, name, birth, color, kind) VALUES
    (1, '박세진', '1983-04-09', '#2563eb', 'person'),
    (2, '와이프', '1986-12-14', '#db2777', 'person'),
    (3, '선우', '2017-09-07', '#16a34a', 'person'),
    (4, '서준', '2021-07-07', '#ea580c', 'person'),
    (5, '아반떼', '2019-04', '#0891b2', 'car');
INSERT INTO history_meta (key, value) VALUES ('car_lane_seeded', '1');
INSERT INTO history_events (id, date, title, note, updated_at) VALUES
    (1, '2017-09-07', '선우 태어남', '', '2026-01-01T00:00:00');
INSERT INTO history_event_people (event_id, person_id) VALUES (1, 3);
"""


class HistoryCarDeregistrationTest(unittest.TestCase):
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

    def make_prev_db(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(PREV_NO_END_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def people(self):
        return self.call("get", "/api/history").get_json()["people"]

    def car(self, name="자동차"):
        return next(p for p in self.people() if p["name"] == name)

    # ---- 1. 스키마·마이그레이션 ----

    def test_fresh_db_has_end_date_column_and_unset_for_seed(self):
        self.make_admin(False)
        resp = self.call("get", "/api/history")
        self.assertEqual(resp.status_code, 200)
        people = resp.get_json()["people"]
        self.assertEqual(len(people), 5)
        for p in people:
            self.assertIn("end_date", p)
            self.assertIsNone(p["end_date"], "기본 시드는 모두 운행 중/종료일 없음")
        conn = sqlite3.connect(self.db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(history_people)")}
        conn.close()
        self.assertIn("end_date", cols)

    def test_prev_db_without_end_date_gets_column_and_keeps_rows(self):
        self.make_prev_db()
        self.make_admin(False)
        data = self.call("get", "/api/history").get_json()
        people = data["people"]
        self.assertEqual([p["name"] for p in people], ["박세진", "와이프", "선우", "서준", "아반떼"])
        self.assertEqual([p["kind"] for p in people], ["person", "person", "person", "person", "car"])
        self.assertEqual(people[0], {"id": 1, "name": "박세진", "birth": "1983-04-09", "end_date": None,
                                     "color": "#2563eb", "kind": "person"})
        self.assertEqual(people[4], {"id": 5, "name": "아반떼", "birth": "2019-04", "end_date": None,
                                     "color": "#0891b2", "kind": "car"})
        self.assertEqual([e["title"] for e in data["events"]], ["선우 태어남"])
        conn = sqlite3.connect(self.db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(history_people)")}
        conn.close()
        self.assertIn("end_date", cols)
        # 다시 열어도 그대로이고 열 추가가 반복되지 않습니다
        self.assertEqual(len(self.people()), 5)

    # ---- 2. 말소일 저장·수정·비우기 ----

    def test_admin_can_set_edit_and_clear_deregistration_date(self):
        self.make_admin(True)
        car = self.car()
        # 출고일과 함께 말소일 저장
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05", "end_date": "2025-08-31", "kind": "car"}]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        edited = next(p for p in resp.get_json()["people"] if p["id"] == car["id"])
        self.assertEqual(edited["birth"], "2019-04-05")
        self.assertEqual(edited["end_date"], "2025-08-31")
        self.assertEqual(edited["kind"], "car")
        # GET 에도 그대로
        self.assertEqual(self.car("아반떼")["end_date"], "2025-08-31")

        # 다른 날짜로 수정
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05", "end_date": "2025-09-01"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["end_date"], "2025-09-01")

        # end_date 를 보내지 않으면 지금 값 유지
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["end_date"], "2025-09-01")

        # null 로 비우기 → 운행 중
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05", "end_date": None}]})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["end_date"])
        self.assertIsNone(self.car("아반떼")["end_date"])

        # 빈 문자열도 비우기로 받습니다
        self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05", "end_date": "2025-09-01"}]})
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "아반떼", "birth": "2019-04-05", "end_date": ""}]})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.car("아반떼")["end_date"])

    def test_post_car_with_deregistration_date(self):
        self.make_admin(True)
        resp = self.call("post", "/api/history/people", json={
            "name": "아반떼", "birth": "2019-04-05", "end_date": "2025-08-31", "kind": "car"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        added = next(p for p in resp.get_json()["people"] if p["name"] == "아반떼")
        self.assertEqual(added["kind"], "car")
        self.assertEqual(added["end_date"], "2025-08-31")
        self.assertEqual(added["id"], resp.get_json()["id"])
        # 말소일을 안 보내면 비어 있습니다
        resp = self.call("post", "/api/history/people", json={"name": "GLC220d", "birth": "2023-05-01", "kind": "car"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(next(p for p in resp.get_json()["people"] if p["name"] == "GLC220d")["end_date"])

    def test_invalid_deregistration_date_rejected_400(self):
        self.make_admin(True)
        car = self.car()
        for bad in ("2025-13-40", "2025-02-30", "2025-8", "2025", "abc", 12345, True, ["2025-08-31"]):
            with self.subTest(bad=bad):
                resp = self.call("put", "/api/history/people", json={"people": [{
                    "id": car["id"], "name": "자동차", "birth": None, "end_date": bad}]})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("말소일", resp.get_json()["error"])
        for bad in ("2025-13-40", "2025-8", "not-a-date"):
            with self.subTest(post_bad=bad):
                resp = self.call("post", "/api/history/people", json={
                    "name": "아반떼", "birth": "2019-04-05", "end_date": bad, "kind": "car"})
                self.assertEqual(resp.status_code, 400)
                self.assertIn("말소일", resp.get_json()["error"])
        self.assertNotIn("아반떼", [p["name"] for p in self.people()])
        # 잘못된 요청은 기존 값을 바꾸지 않습니다
        self.assertIsNone(self.car()["end_date"])

    def test_deregistration_cannot_precede_delivery_date(self):
        self.make_admin(True)
        car = self.car()
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "자동차", "birth": "2023-05-01", "end_date": "2023-04-30"}]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("출고일", resp.get_json()["error"])
        self.assertIsNone(self.car()["end_date"])
        # 같은 날은 허용
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "자동차", "birth": "2023-05-01", "end_date": "2023-05-01"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.car()["end_date"], "2023-05-01")
        # 연도까지만 적은 출고일과 비교
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "자동차", "birth": "2023", "end_date": "2022-12-31"}]})
        self.assertEqual(resp.status_code, 400)
        # POST 도 같은 규칙
        resp = self.call("post", "/api/history/people", json={
            "name": "아반떼", "birth": "2019-04-05", "end_date": "2019-04-04", "kind": "car"})
        self.assertEqual(resp.status_code, 400)

    def test_person_rows_have_no_end_date_and_are_untouched(self):
        self.make_admin(True)
        people = self.people()
        resp = self.call("put", "/api/history/people", json={"people": [
            {"id": p["id"], "name": p["name"], "birth": p["birth"], "kind": "person"}
            for p in people if p["kind"] == "person"]})
        self.assertEqual(resp.status_code, 200)
        for p in resp.get_json()["people"]:
            if p["kind"] == "person":
                self.assertIsNone(p["end_date"])
        # 인물에게 말소일(기일)을 넣으면 '기일' 로 안내합니다
        p = next(x for x in self.people() if x["kind"] == "person")
        resp = self.call("put", "/api/history/people", json={"people": [{
            "id": p["id"], "name": p["name"], "birth": p["birth"], "end_date": "2025-8"}]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("기일", resp.get_json()["error"])

    # ---- 3. 권한 ----

    def test_viewer_can_read_but_cannot_change_deregistration_date(self):
        self.make_admin(True)
        car = self.car()
        self.call("put", "/api/history/people", json={"people": [{
            "id": car["id"], "name": "자동차", "birth": "2023-05-01", "end_date": "2025-08-31"}]})
        self.make_admin(False)
        resp = self.call("get", "/api/history")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(next(p for p in resp.get_json()["people"] if p["id"] == car["id"])["end_date"], "2025-08-31")
        for method, payload in (
            ("put", {"people": [{"id": car["id"], "name": "자동차", "birth": None, "end_date": None}]}),
            ("post", {"name": "아반떼", "kind": "car", "end_date": "2025-08-31"}),
        ):
            with self.subTest(method=method):
                resp = self.call(method, "/api/history/people", json=payload)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.get_json().get("code"), "admin_required")
                self.assertEqual(resp.get_json().get("error"), ADMIN_ERROR)
        # 그대로 남아 있습니다
        self.make_admin(True)
        self.assertEqual(self.car()["end_date"], "2025-08-31")

    # ---- 4. 프런트엔드 ----

    def test_history_js_parses_with_esprima(self):
        import esprima
        # esprima 는 선택적 체이닝(?.)·널 병합(??)을 모르므로 다른 테스트처럼 바꿔 넣습니다
        js = HISTORY_JS.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    def test_car_settings_modal_has_deregistration_input(self):
        self.assertIn("<label>말소일 <input name=\"end_date\"", HISTORY_JS)
        self.assertIn("placeholder=\"비워 두면 운행 중\"", HISTORY_JS)
        self.assertIn("비워도 됩니다", HISTORY_JS)
        self.assertIn("말소일을 넣으면 그날 선이 끝나고, 비워 두면 운행 중으로 표시합니다.", HISTORY_JS)
        self.assertIn("history-person-row car", HISTORY_JS)
        # 저장할 때 자동차 줄의 말소일을 함께 보내고, 비우면 null
        self.assertIn("if (end) item.end_date = end.value.trim() || null;", HISTORY_JS)
        self.assertIn("r.querySelector('[name=end_date]')", HISTORY_JS)

    def test_timeline_ends_lane_and_shows_deregistration_label(self):
        self.assertIn("function render() {", HISTORY_JS)
        # 말소일이 있는 자동차를 앵커로 넣고 선 끝을 그날로 자릅니다
        self.assertIn("lanes.filter(HAD_END).map((p) => ({ t: yearOf(p.end_date), end: p.id }))", HISTORY_JS)
        self.assertIn("const stop = anchors.find((a) => a.end === p.id);", HISTORY_JS)
        self.assertIn("const bottom = stop ? stop.y : end.y;", HISTORY_JS)
        self.assertIn("y2=\"${bottom}\"", HISTORY_JS)
        # 끝 지점 마름모 마커와 '말소 · YYYY-MM-DD' 이름표
        self.assertIn("class=\"lane-end\"", HISTORY_JS)
        self.assertIn("rotate(45 ${x} ${stop.y})", HISTORY_JS)
        self.assertIn("말소 · ${escapeHtml(p.end_date)}", HISTORY_JS)
        self.assertIn("class=\"history-end-label\"", HISTORY_JS)
        self.assertIn("${endLabels.join('')}", HISTORY_JS)
        # 말소일이 없으면 기존처럼 오늘까지 선과 점
        self.assertIn("stop ? '' : `\\n        <circle cx=\"${x}\" cy=\"${end.y}\" r=\"3\" fill=\"${p.color}\"/>`", HISTORY_JS)
        # 이름표가 카드와 겹치지 않게 자리를 비워 둡니다
        self.assertIn("const END_LABEL_H = 24;", HISTORY_JS)
        self.assertIn("y = Math.max(y, floor + 14 + cardH / 2);", HISTORY_JS)
        self.assertIn("y = Math.max(y, floor + 10 + END_LABEL_H / 2);", HISTORY_JS)

    def test_styles_use_theme_tokens_for_end_label(self):
        self.assertIn(".history-canvas .lane-end { stroke: var(--bg-surface); stroke-width: 2; }", TEMPLATE)
        m = re.search(r"\.history-end-label \{([^}]*)\}", TEMPLATE)
        self.assertIsNotNone(m, ".history-end-label 스타일을 찾지 못했습니다")
        rule = m.group(1)
        self.assertIn("background: var(--bg-surface)", rule)
        self.assertIn("position: absolute", rule)
        self.assertIn("pointer-events: none", rule)
        self.assertIn(".history-person-row.car { grid-template-columns: 1.1fr 1fr 1fr; }", TEMPLATE)
        self.assertIn(".history-person-row.car { grid-template-columns: 1fr 1fr; }", TEMPLATE)
    def test_timeline_renders_ended_lane_via_quickjs(self):
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        snapshot = {
            "people": [
                {"id": 1, "name": "가족 1", "birth": "1983-04-09", "end_date": None, "color": "#2563eb", "kind": "person"},
                {"id": 5, "name": "아반떼", "birth": "2019-04-05", "end_date": "2025-08-31", "color": "#0891b2", "kind": "car"},
                {"id": 6, "name": "GLC220d", "birth": "2023-05-01", "end_date": None, "color": "#7c3aed", "kind": "car"},
            ],
            "events": [
                {"id": 1, "date": "2025-03-15", "title": "세차", "note": "", "people": [5], "photo": None},
                {"id": 2, "date": "2025-08-25", "title": "마지막 주행", "note": "", "people": [5, 6], "photo": None},
            ],
        }
        stub = """
        var elements = {};
        function mkEl(){ return { innerHTML:'', style:{}, dataset:{}, addEventListener(){},
          querySelector(){ return null; }, querySelectorAll(){ return []; },
          classList:{ add(){}, remove(){}, toggle(){} }, scrollIntoView(){} }; }
        var document = { getElementById(id){ return elements[id] || (elements[id] = mkEl()); }, querySelector(){ return null; } };
        var window = { matchMedia(){ return { matches:false, addEventListener(){} }; } };
        function escapeHtml(s){ return String(s).replace(/[&<>"']/g, function(c){ return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]; }); }
        function photoImgUrl(id){ return '/img/' + id; }
        function readApiJson(resp){ return resp.json(); }
        function adminLogin(){ return Promise.resolve(true); }
        function ensureAdmin(){ return Promise.resolve(true); }
        function switchTab(){}
        function openPhotoViewer(){}
        var SNAPSHOT = %s;
        function fetch(){ return Promise.resolve({ ok:true, status:200, json:function(){ return Promise.resolve(SNAPSHOT); } }); }
        """ % json.dumps(snapshot)
        ctx = quickjs.Context()
        ctx.eval(stub + HISTORY_JS + "\nwindow.historyTab.open();")
        for _ in range(30):
            try:
                ctx.execute_pending_job()
            except Exception:
                break
        html = ctx.eval("elements['historyGraph'].innerHTML")
        self.assertIn('말소 · 2025-08-31', html)
        self.assertEqual(html.count('class="lane-end"'), 1)
        self.assertIn('rotate(45 110 ', html)   # 두 번째 선(아반떼) x=70+40
        m = re.search(r'history-end-label" style="left:[0-9.]+px;top:([0-9.]+)px;color:#0891b2">말소 · 2025-08-31', html)
        self.assertIsNotNone(m, "말소 이름표를 찾지 못했습니다")
        stop_y = m.group(1)
        # 말소한 차의 선은 그날 멈추고, 운행 중인 차의 선은 오늘까지 이어집니다
        self.assertIn(f'x1="110" x2="110" y1="318" y2="{stop_y}" stroke="#0891b2"', html)
        y_end_glc = re.search(r'x1="150" x2="150" y1="[0-9.]+" y2="([0-9.]+)"', html).group(1)
        self.assertNotEqual(y_end_glc, stop_y)
        # 운행 중인 두 선에만 오늘 점이 붙습니다
        self.assertEqual(html.count('r="3"'), 2)
        # 이름표는 카드와 겹치지 않는 자리에 놓입니다
        for top, height in re.findall(r'history-card"[^>]*top:([0-9.]+)px;height:([0-9]+)px', html):
            self.assertFalse(float(top) < float(stop_y) < float(top) + float(height), "이름표가 카드와 겹칩니다")


if __name__ == "__main__":
    unittest.main()
