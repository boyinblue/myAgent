#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🤖 AI 미분석 사진 필터(has=no_ai) 회귀 테스트

- 조건 필터(has)에 no_ai 를 넣으면 AI 이미지 분석 결과(photo_ai.caption)가 없는 사진만 걸러 냅니다.
  · photo_ai.caption 이 있는 사진은 제외
  · photo_ai 행이 아예 없는 사진·분석 오류로 caption 이 NULL 인 미완료 사진은 포함
  · 사람이 쓴 설명(photo_flags.note)만 있는 사진도 포함 (no_caption 과의 차이)
- 민감·숨김 사진은 기존 가시성 가드(_visibility_clause)가 그대로 빼 줍니다.
- _filters() 를 함께 쓰는 하루씩 보기(api_photo_days)·지도(api_photo_geo)에서도 같은 조건이 동작합니다.
- 템플릿 #photoHas 에 <option value="no_ai">🤖 AI 미분석 사진</option> 이 있고 관리자 전용이 아닙니다.

실행: cd web-dashboard && python3 -m unittest tests.test_photo_no_ai_filter -v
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
import photos  # noqa: E402

DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoNoAiFilterTest(unittest.TestCase):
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

    def add_photo(self, taken_at=f"{DAY}T09:00:00", *, caption=None, ai_error=False,
                  note=None, sensitive=False, hidden=False, gps=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-no-ai-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "gps_latitude, gps_longitude) VALUES (?, 100, 'JPEG', 'image', ?, ?, ?, ?)",
                (sha, taken_at, pix.now_iso(), gps[0] if gps else None, gps[1] if gps else None)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if caption is not None:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'm', ?, ?)",
                             (sha, caption, pix.now_iso()))
            if ai_error:
                # 분석 실패: caption 은 NULL 이고 error 만 있음
                conn.execute("INSERT INTO photo_ai (sha256, model, error, analyzed_at) VALUES (?, 'm', 'timeout', ?)",
                             (sha, pix.now_iso()))
            if note is not None:
                conn.execute("INSERT OR IGNORE INTO photo_flags (sha256, note) VALUES (?, ?)", (sha, note))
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

    # ---- 1. has=no_ai 선별 규칙 ----

    def test_has_no_ai_excludes_analyzed_includes_unanalyzed_error_and_note_only(self):
        analyzed = self.add_photo(caption="고양이가 창가에 앉아 있다")
        none = self.add_photo()                          # photo_ai 행 없음
        error = self.add_photo(ai_error=True)            # caption NULL + error
        note_only = self.add_photo(note="사람이 직접 쓴 메모")   # 사람 메모만 있음

        got = self.ids_in_list(has="no_ai", per_page=100)
        self.assertEqual(got, {none["id"], error["id"], note_only["id"]})
        self.assertNotIn(analyzed["id"], got)

        # 참고: no_caption 은 사람이 쓴 메모만 있는 사진을 뺀다 (no_ai 와 차이)
        no_caption = self.ids_in_list(has="no_caption", per_page=100)
        self.assertEqual(no_caption, {none["id"], error["id"]})
        self.assertNotIn(note_only["id"], no_caption)

    def test_has_no_ai_can_combine_with_other_has_conditions(self):
        tagged_unanalyzed = self.add_photo()
        untagged_unanalyzed = self.add_photo()
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, 'tag', 'ai')",
                         (tagged_unanalyzed["sha256"],))
            conn.commit()
        finally:
            conn.close()
        got = self.ids_in_list(has="no_ai,no_tags", per_page=100)
        self.assertEqual(got, {untagged_unanalyzed["id"]})

    # ---- 2. 민감·숨김 가드 유지 ----

    def test_has_no_ai_keeps_sensitive_and_hidden_guards(self):
        normal = self.add_photo()
        sens = self.add_photo(sensitive=True)
        hid = self.add_photo(hidden=True)

        # 일반 사용자: 민감·숨김 모두 빠짐
        self.assertEqual(self.ids_in_list(has="no_ai", per_page=100), {normal["id"]})

        # 관리자도 명시 요청 전에는 민감·숨김을 함께 보지 않음
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="no_ai", per_page=100), {normal["id"]})
        # show_sensitive=1 이면 민감 사진 포함, show_hidden=1 이면 숨김 사진 포함
        self.assertEqual(self.ids_in_list(has="no_ai", show_sensitive=1, per_page=100), {normal["id"], sens["id"]})
        self.assertEqual(self.ids_in_list(has="no_ai", show_hidden=1, per_page=100), {normal["id"], hid["id"]})

    # ---- 3. _filters() 를 공유하는 하루씩 보기·지도 ----

    def test_has_no_ai_works_in_photo_days_and_geo(self):
        analyzed1 = self.add_photo(taken_at=f"{DAY}T09:00:00", caption="설명", gps=(37.38, 126.96))
        analyzed2 = self.add_photo(taken_at=f"{DAY}T10:00:00", caption="설명2", gps=(37.38, 126.96))
        unanalyzed = self.add_photo(taken_at=f"{OTHER_DAY}T09:00:00", gps=(37.39, 126.97))
        self.assertIsNotNone(analyzed1["id"])
        self.assertIsNotNone(analyzed2["id"])

        resp = self.call("get", "/api/photos/days?has=no_ai&per_page=120")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual([d["date"] for d in data["days"]], [OTHER_DAY])
        self.assertEqual(data["days"][0]["count"], 1)
        self.assertEqual(data["days"][0]["cover"], unanalyzed["id"])

        resp = self.call("get", "/api/photos/geo?has=no_ai")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        geo = resp.get_json()
        self.assertEqual(geo["total"], 1)
        self.assertEqual([p[0] for p in geo["points"]], [unanalyzed["id"]])

    # ---- 4. 템플릿 옵션 ----

    def test_photo_has_select_has_no_ai_option_next_to_no_caption(self):
        self.assertIn('<option value="no_caption">📝 설명 없는 사진</option><option value="no_ai">🤖 AI 미분석 사진</option>',
                      TEMPLATE)
        start = TEMPLATE.index('<select id="photoHas"')
        end = TEMPLATE.index('</select>', start)
        select_html = TEMPLATE[start:end]
        # 일반 사용자도 고를 수 있는 위치(관리자 전용 if 블록 이전)에 있음
        admin_block = select_html.index("{% if is_admin_user %}")
        self.assertLess(select_html.index('value="no_ai"'), admin_block)
        # onPhotoHasChange 에 no_ai 를 막는 관리자 관문이 없음
        fn_start = TEMPLATE.index("async function onPhotoHasChange()")
        fn_end = TEMPLATE.index("\n  }", fn_start)
        self.assertNotIn("no_ai", TEMPLATE[fn_start:fn_end])


if __name__ == "__main__":
    unittest.main()
