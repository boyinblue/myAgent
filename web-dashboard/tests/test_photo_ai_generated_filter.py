#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🤖 AI 생성 사진·동영상 필터(has=ai_generated) 회귀 테스트

- 조건 필터(has)에 ai_generated 를 넣으면 photo_tags 에 'AI생성' 태그(별칭 'ai생성'·'ai 생성' 포함)가
  붙은 사진만 걸러 냅니다. 태그 출처(source: ai·user·system)는 가리지 않습니다.
  · 'AI생성' 태그가 없는 사진·다른 태그만 있는 사진은 제외
  · 다른 시스템 태그(예: '파일손상')만 있는 사진은 제외
- 민감·숨김 사진은 기존 가시성 가드(_visibility_clause)가 그대로 빼 줍니다.
- _filters() 를 함께 쓰는 하루씩 보기(api_photo_days)·지도(api_photo_geo)에서도 같은 조건이 동작합니다.
- 템플릿 #photoHas 에 <option value="ai_generated">🤖 AI 생성 사진·동영상</option> 이 no_ai 옆에 있고
  관리자 전용이 아닙니다.

실행: cd web-dashboard && python3 -m unittest tests.test_photo_ai_generated_filter -v
"""

import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_system_tags as pst  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoAiGeneratedFilterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, taken_at=f"{DAY}T09:00:00", *, tags=(), sensitive=False, hidden=False, gps=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-ai-gen-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "gps_latitude, gps_longitude) VALUES (?, 100, 'PNG', 'image', ?, ?, ?, ?)",
                (sha, taken_at, pix.now_iso(), gps[0] if gps else None, gps[1] if gps else None)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.PNG", f"IMG_{pid}.PNG"))
            for tag, source in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def make_admin(self, on=True, sensitive=False):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)
            if sensitive:
                sess["sensitive_until"] = time.time() + 600
            else:
                sess.pop("sensitive_until", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def ids_in_list(self, **params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        resp = self.call("get", f"/api/photos?{q}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return {it["id"] for it in resp.get_json()["items"]}

    # ---- 1. has=ai_generated 선별 규칙 ----

    def test_has_ai_generated_matches_all_sources_and_aliases(self):
        by_ai = self.add_photo(tags=[("AI생성", "ai")])
        by_user = self.add_photo(tags=[("AI생성", "user")])
        by_system = self.add_photo(tags=[("AI생성", "system")])
        lowercase_alias = self.add_photo(tags=[("ai생성", "ai")])
        spaced_alias = self.add_photo(tags=[("ai 생성", "ai")])
        plain = self.add_photo()
        other_tag = self.add_photo(tags=[("고양이", "ai")])
        other_system = self.add_photo(tags=[("파일손상", "system")])

        got = self.ids_in_list(has="ai_generated", per_page=100)
        self.assertEqual(got, {by_ai["id"], by_user["id"], by_system["id"],
                               lowercase_alias["id"], spaced_alias["id"]})
        for excl in (plain, other_tag, other_system):
            self.assertNotIn(excl["id"], got)

    def test_has_ai_generated_can_combine_with_other_has_conditions(self):
        dated = self.add_photo(tags=[("AI생성", "system")])
        undated = self.add_photo(taken_at=None, tags=[("AI생성", "system")])
        self.assertIsNotNone(dated["id"])
        got = self.ids_in_list(has="ai_generated,no_date", per_page=100)
        self.assertEqual(got, {undated["id"]})
        self.assertNotIn(dated["id"], got)

    # ---- 2. 민감·숨김 가드 유지 ----

    def test_has_ai_generated_keeps_sensitive_and_hidden_guards(self):
        normal = self.add_photo(tags=[("AI생성", "system")])
        sens = self.add_photo(tags=[("AI생성", "system")], sensitive=True)
        hid = self.add_photo(tags=[("AI생성", "system")], hidden=True)

        # 일반 사용자: 민감·숨김 모두 빠짐
        self.assertEqual(self.ids_in_list(has="ai_generated", per_page=100), {normal["id"]})

        # 관리자도 명시 요청 전에는 민감·숨김을 함께 보지 않음
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="ai_generated", per_page=100), {normal["id"]})
        self.assertEqual(self.ids_in_list(has="ai_generated", show_sensitive=1, per_page=100),
                         {normal["id"], sens["id"]})
        self.assertEqual(self.ids_in_list(has="ai_generated", show_hidden=1, per_page=100),
                         {normal["id"], hid["id"]})

    # ---- 3. _filters() 를 공유하는 하루씩 보기·지도 ----

    def test_has_ai_generated_works_in_photo_days_and_geo(self):
        ai1 = self.add_photo(taken_at=f"{DAY}T09:00:00", tags=[("AI생성", "system")], gps=(37.38, 126.96))
        ai2 = self.add_photo(taken_at=f"{OTHER_DAY}T09:00:00", tags=[("AI생성", "ai")], gps=(37.39, 126.97))
        plain = self.add_photo(taken_at=f"{OTHER_DAY}T10:00:00", gps=(37.39, 126.97))
        self.assertIsNotNone(plain["id"])

        resp = self.call("get", "/api/photos/days?has=ai_generated&per_page=120")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual([d["date"] for d in data["days"]], [DAY, OTHER_DAY])
        self.assertEqual(data["days"][0]["count"], 1)
        self.assertEqual(data["days"][0]["cover"], ai1["id"])
        self.assertEqual(data["days"][1]["cover"], ai2["id"])

        resp = self.call("get", "/api/photos/geo?has=ai_generated")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        geo = resp.get_json()
        self.assertEqual(geo["total"], 2)
        self.assertEqual({p[0] for p in geo["points"]}, {ai1["id"], ai2["id"]})

    # ---- 4. 템플릿 옵션 ----

    def test_photo_has_select_has_ai_generated_option_next_to_no_ai(self):
        self.assertIn('<option value="no_ai">🤖 AI 미분석 사진</option>'
                      '<option value="ai_generated">🤖 AI 생성 사진·동영상</option>', TEMPLATE)
        start = TEMPLATE.index('<select id="photoHas"')
        end = TEMPLATE.index('</select>', start)
        select_html = TEMPLATE[start:end]
        # 일반 사용자도 고를 수 있는 위치(관리자 전용 if 블록 이전)에 있음
        admin_block = select_html.index("{% if is_admin_user %}")
        self.assertLess(select_html.index('value="ai_generated"'), admin_block)
        # onPhotoHasChange 에 ai_generated 를 막는 관리자 관문이 없음
        fn_start = TEMPLATE.index("async function onPhotoHasChange()")
        fn_end = TEMPLATE.index("\n  }", fn_start)
        self.assertNotIn("ai_generated", TEMPLATE[fn_start:fn_end])


if __name__ == "__main__":
    unittest.main()
