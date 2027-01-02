#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👀 안 열어본 사진 필터(has=unviewed) + 개수 배지 회귀 테스트

- 조건 필터(has)에 unviewed 를 넣으면 목록 노출(view_count)·상세 열기(click_count) 기록이
  모두 없는 사진만 걸러 냅니다.
  · photo_flags 행 자체가 없는 사진 (한 번도 집계된 적 없음) → 포함
  · photo_flags 행이 있지만 view_count=0 · click_count=0 → 포함
  · view_count>0 (목록에 노출만 됨) → 제외
  · click_count>0 (상세를 열어 봄) → 제외
- 민감·숨김 사진은 기존 가시성 가드(_visibility_clause)가 그대로 빼 줍니다 (비관리자에게 새지 않음).
- facets 응답의 unviewed_count 가 지금 보이는 범위의 안 열어본 사진 수와 일치합니다.
- 템플릿 #photoHas 에 <option value="unviewed">👀 안 열어본 사진</option> 이 missing 옵션 뒤·
  관리자 전용 블록 밖에 있고, fetchPhotoFacets 가 updatePhotoUnviewedOptionCount(data.unviewed_count) 로
  건수를 붙입니다 (0/null 이면 숫자 생략, 양수는 천 단위 콤마).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_unviewed_filter.py' -v
"""

import hashlib
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402

DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    match = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if match is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return match.group(0)


class PhotoUnviewedFilterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.users_db = Path(self.tmp.name) / "users.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        # current_allowed_tags() 가 임시 users.db 를 보도록 (실제 credentials/users.db 를 건드리지 않음)
        p_env = mock.patch.dict(os.environ, {"USERS_DB_PATH": str(self.users_db)})
        p_env.start()
        self.addCleanup(p_env.stop)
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

    def add_photo(self, taken_at=f"{DAY}T09:00:00", *, view_count=None, click_count=None,
                  tags=(), sensitive=False, hidden=False, gps=None):
        """view_count·click_count 가 둘 다 None 이면 photo_flags 행을 만들지 않습니다."""
        self._n += 1
        sha = hashlib.sha256(f"photo-unviewed-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "gps_latitude, gps_longitude) VALUES (?, 100, 'JPEG', 'image', ?, ?, ?, ?)",
                (sha, taken_at, pix.now_iso(), gps[0] if gps else None, gps[1] if gps else None)).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1]))
            if view_count is not None or click_count is not None:
                conn.execute(
                    "INSERT INTO photo_flags (sha256, view_count, click_count, updated_at) VALUES (?, ?, ?, ?)",
                    (sha, view_count or 0, click_count or 0, pix.now_iso()))
            elif sensitive or hidden:
                conn.execute("INSERT INTO photo_flags (sha256, updated_at) VALUES (?, ?)", (sha, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess.pop("sensitive_until", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("user_id", None)

    def login_as_user(self, allowed_tags):
        user = users.create_user("viewer2", "pw-123456", display_name="뷰어", role="user", db_path=self.users_db)
        if allowed_tags is not None:
            users.update_user(user["id"], allowed_tags=allowed_tags, db_path=self.users_db)
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer2"
            sess["user_id"] = user["id"]
            sess.pop("admin_authenticated", None)
        return user

    def call(self, method, path, **kw):
        return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def ids_in_list(self, **params):
        q = ("?" + urlencode(params)) if params else ""
        resp = self.call("get", f"/api/photos{q}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        return {it["id"] for it in data["items"]}

    def facets(self, **params):
        q = ("?" + urlencode(params)) if params else ""
        resp = self.call("get", f"/api/photos/facets{q}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return resp.get_json()

    # ---- 1. has=unviewed 선별 규칙 (4케이스) ----

    def test_has_unviewed_selects_only_never_viewed_photos(self):
        no_row = self.add_photo()                                    # photo_flags 행 없음 → 포함
        zeros = self.add_photo(view_count=0, click_count=0)          # 둘 다 0 → 포함
        viewed = self.add_photo(view_count=3, click_count=0)         # 목록 노출만 → 제외
        clicked = self.add_photo(view_count=3, click_count=1)        # 상세 열어봄 → 제외
        clicked_only = self.add_photo(view_count=0, click_count=2)   # view_count 가 0 이어도 클릭 있음 → 제외
        nulls = self.add_photo()                                     # 컬럼 NULL 도 0 으로 봄
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photo_flags (sha256, view_count, click_count) VALUES (?, NULL, NULL)",
                         (nulls["sha256"],))
            conn.commit()
        finally:
            conn.close()

        got = self.ids_in_list(has="unviewed", per_page=100)
        self.assertEqual(got, {no_row["id"], zeros["id"], nulls["id"]})
        for excluded in (viewed, clicked, clicked_only):
            self.assertNotIn(excluded["id"], got)

    def test_has_unviewed_combines_with_other_has_conditions(self):
        tagged = self.add_photo(tags=("고양이",))                    # 태그 있음 → no_tags 와 함께면 제외
        untagged = self.add_photo(taken_at=f"{DAY}T10:00:00")
        self.add_photo(view_count=1, click_count=1, taken_at=f"{DAY}T11:00:00")   # 이미 봄 → 제외
        got = self.ids_in_list(has="unviewed,no_tags", per_page=100)
        self.assertEqual(got, {untagged["id"]})
        self.assertNotIn(tagged["id"], got)

    # ---- 2. 민감·숨김·allowed_tags 가시성 유지 ----

    def test_has_unviewed_keeps_sensitive_hidden_and_nonadmin_guards(self):
        normal = self.add_photo()
        sens = self.add_photo(sensitive=True)
        hid = self.add_photo(hidden=True)
        seen_sens = self.add_photo(sensitive=True, view_count=2, click_count=1)   # 이미 봄

        # 비관리자: 민감·숨김 모두 빠짐. show_hidden=1 · show_sensitive=1 을 붙여도 무시됩니다
        self.assertEqual(self.ids_in_list(has="unviewed", per_page=100), {normal["id"]})
        self.assertEqual(self.ids_in_list(has="unviewed", show_hidden=1, show_sensitive=1, per_page=100),
                         {normal["id"]})
        # 비관리자는 has=unviewed,hidden 조건 자체가 403
        resp = self.call("get", "/api/photos?has=unviewed,hidden")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

        # 관리자도 명시 요청 전에는 민감·숨김을 함께 보지 않음
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="unviewed", per_page=100), {normal["id"]})
        self.assertEqual(self.ids_in_list(has="unviewed", show_sensitive=1, per_page=100),
                         {normal["id"], sens["id"]})
        self.assertEqual(self.ids_in_list(has="unviewed", show_hidden=1, per_page=100),
                         {normal["id"], hid["id"]})
        self.assertEqual(self.ids_in_list(has="unviewed", show_hidden=1, show_sensitive=1, per_page=100),
                         {normal["id"], sens["id"], hid["id"]})
        self.assertNotIn(seen_sens["id"], self.ids_in_list(has="unviewed", show_sensitive=1, per_page=100))
        # 🙈 숨김 사진 조건과 조합: 숨김 + 안 열어본 사진만
        self.assertEqual(self.ids_in_list(has="unviewed,hidden", show_hidden=1, per_page=100), {hid["id"]})

    def test_has_unviewed_respects_allowed_tags_for_restricted_user(self):
        allowed = self.add_photo(tags=("선우",))
        other = self.add_photo(taken_at=f"{DAY}T10:00:00", tags=("다른사람",))
        self.add_photo(taken_at=f"{DAY}T11:00:00", view_count=5, click_count=1)   # 이미 봄 → 어느 쪽에도 안 듦
        self.assertIsNotNone(other["id"])

        self.login_as_user(["선우"])
        self.assertEqual(self.ids_in_list(has="unviewed", per_page=100), {allowed["id"]})
        self.assertEqual(self.facets(has="unviewed", show_hidden=1, show_sensitive=1)["unviewed_count"], 1)

        # 관리자는 allowed_tags 와 무관하게 전체
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="unviewed", per_page=100), {allowed["id"], other["id"]})

    # ---- 3. facets.unviewed_count ----

    def test_facets_unviewed_count_matches_visibility_scope(self):
        self.add_photo()                                              # 안 봄
        self.add_photo(view_count=0, click_count=0)                   # 안 봄
        self.add_photo(view_count=2, click_count=0)                   # 노출됨
        self.add_photo(view_count=2, click_count=1)                   # 열어봄
        hidden = self.add_photo(hidden=True)                          # 숨김 · 안 봄
        sens = self.add_photo(sensitive=True)                         # 민감 · 안 봄

        # 비관리자: 비민감·비숨김 중 안 열어본 사진 2장
        self.assertEqual(self.facets()["unviewed_count"], 2)
        self.assertEqual(self.facets(show_hidden=1, show_sensitive=1)["unviewed_count"], 2)

        # 관리자 기본(명시 전)도 같은 범위
        self.make_admin(True)
        self.assertEqual(self.facets()["unviewed_count"], 2)
        self.assertEqual(self.facets(show_hidden=1)["unviewed_count"], 3)
        self.assertEqual(self.facets(show_sensitive=1)["unviewed_count"], 3)
        self.assertEqual(self.facets(show_hidden=1, show_sensitive=1)["unviewed_count"], 4)
        # 목록 건수와 facets.unviewed_count 가 같은 범위에서 일치합니다
        resp = self.call("get", "/api/photos?has=unviewed&show_hidden=1&show_sensitive=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["total"], self.facets(show_hidden=1, show_sensitive=1)["unviewed_count"])
        self.assertIsNotNone(hidden["id"])
        self.assertIsNotNone(sens["id"])

    # ---- 4. _filters() 를 공유하는 하루씩 보기·지도 ----

    def test_has_unviewed_works_in_photo_days_and_geo(self):
        day_new = self.add_photo(taken_at=f"{DAY}T10:00:00", gps=(37.38, 126.96))
        self.add_photo(taken_at=f"{DAY}T09:00:00", gps=(37.38, 126.96), view_count=1, click_count=1)
        other_new = self.add_photo(taken_at=f"{OTHER_DAY}T09:00:00", gps=(37.39, 126.97))

        resp = self.call("get", "/api/photos/days?has=unviewed&per_page=120")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual({d["date"]: d["count"] for d in data["days"]}, {DAY: 1, OTHER_DAY: 1})

        resp = self.call("get", "/api/photos/geo?has=unviewed")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        geo = resp.get_json()
        self.assertEqual(geo["total"], 2)
        self.assertEqual({p[0] for p in geo["points"]}, {day_new["id"], other_new["id"]})

    # ---- 5. 템플릿 옵션·배지 ----

    def test_photo_has_select_has_unviewed_option_after_missing_outside_admin_block(self):
        # 기존 인접성(no_ai/ai_generated, no_date/error)은 그대로
        self.assertIn('<option value="no_ai">🤖 AI 미분석 사진</option>'
                      '<option value="ai_generated">🤖 AI 생성 사진·동영상</option>', TEMPLATE)
        self.assertIn('<option value="no_date">📅 날짜 없는 사진</option>'
                      '<option value="error">⚠️ 미리보기 없음 · 손상</option>', TEMPLATE)
        # unviewed 는 missing 바로 뒤
        self.assertIn('<option value="missing">🔌 로컬에 없는 파일 (Disconnected)</option>\n'
                      '            <option value="unviewed">👀 안 열어본 사진</option>\n          </select>', TEMPLATE)
        start = TEMPLATE.index('<select id="photoHas"')
        end = TEMPLATE.index("</select>", start)
        select_html = TEMPLATE[start:end]
        admin_block = select_html.index("{% if is_admin_user %}")
        admin_end = select_html.index("{% endif %}")
        unviewed_pos = select_html.index('value="unviewed"')
        self.assertGreater(unviewed_pos, select_html.index('value="missing"'))
        # 관리자 전용 if 블록 밖 (일반 사용자도 고를 수 있음)
        self.assertTrue(unviewed_pos > admin_end or unviewed_pos < admin_block)
        # onPhotoHasChange 에 unviewed 를 막는 관리자 관문이 없음
        fn_start = TEMPLATE.index("async function onPhotoHasChange()")
        fn_end = TEMPLATE.index("\n  }", fn_start)
        self.assertNotIn("unviewed", TEMPLATE[fn_start:fn_end])

    def test_facets_count_is_wired_to_unviewed_option(self):
        self.assertIn("updatePhotoUnviewedOptionCount(data.unviewed_count);", _fn("fetchPhotoFacets"))
        self.assertIn('option[value="unviewed"]', _fn("updatePhotoUnviewedOptionCount"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_unviewed_option_count_formatting(self):
        ctx = quickjs.Context()
        ctx.eval("""
          // quickjs 의 toLocaleString 은 천 단위 구분을 넣지 않으므로 브라우저와 같은 구분 동작을 흉내 냅니다
          Number.prototype.toLocaleString = function () {
            return String(this).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
          };
          var opt = { textContent: '' };
          var document = { querySelector: function (sel) {
            return sel === '#photoHas option[value="unviewed"]' ? opt : null; } };
        """)
        ctx.eval(_fn("updatePhotoUnviewedOptionCount"))
        ctx.eval("updatePhotoUnviewedOptionCount(51390);")
        self.assertEqual(ctx.eval("opt.textContent"), "👀 안 열어본 사진 (51,390)")
        ctx.eval("updatePhotoUnviewedOptionCount(7);")
        self.assertEqual(ctx.eval("opt.textContent"), "👀 안 열어본 사진 (7)")
        ctx.eval("updatePhotoUnviewedOptionCount(0);")
        self.assertEqual(ctx.eval("opt.textContent"), "👀 안 열어본 사진")
        ctx.eval("updatePhotoUnviewedOptionCount(null);")
        self.assertEqual(ctx.eval("opt.textContent"), "👀 안 열어본 사진")
        ctx.eval("updatePhotoUnviewedOptionCount(undefined);")
        self.assertEqual(ctx.eval("opt.textContent"), "👀 안 열어본 사진")


if __name__ == "__main__":
    unittest.main()
