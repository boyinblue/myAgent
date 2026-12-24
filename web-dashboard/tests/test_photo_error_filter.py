#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⚠️ 미리보기 없음 · 손상 사진 필터(has=error) 회귀 테스트

- 조건 필터(has)에 error 를 넣으면 photos.error(파일을 읽지 못한 사유)가 있는 사진만 걸러 냅니다.
  · NULL · 빈 문자열 · 공백만 있는 값은 제외
  · 이미지(UnidentifiedImageError·OSError)와 동영상 오류 행 모두 포함
  · 다른 조건(has=no_tags 등)과 쉼표로 함께 쓸 수 있음
- 민감·숨김·allowed_tags 가시성 규칙을 그대로 따릅니다 (비관리자에게 숨김·민감이 새지 않음).
- facets 응답의 error_count 가 지금 보이는 범위의 손상 사진 수와 일치합니다.
- 상세 응답은 photos.error 를 photo_error 로 내려 주고 API 오류 키 \"error\" 와 겹치지 않습니다.
- 템플릿 #photoHas 에 <option value=\"error\">⚠️ 미리보기 없음 · 손상</option> 이 있고
  일반 사용자도 고를 수 있으며, facets 로 건수를 붙이고, 뷰어에 안내줄을 보여 줍니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_error_filter.py' -v
"""

import hashlib
import os
import re
import sys
import tempfile
import time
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
ERR_IMG = "UnidentifiedImageError: cannot identify image file '/mnt/ssd/Pictures/IMG_1.JPG'"
ERR_TRUNC = "OSError: image file is truncated (41 bytes not processed)"
ERR_VIDEO = "동영상을 읽을 수 없습니다 (손상되었거나 지원하지 않는 형식)"


def _fn(name):
    match = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if match is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return match.group(0)


class PhotoErrorFilterTest(unittest.TestCase):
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

    def add_photo(self, error=None, *, taken_at=f"{DAY}T09:00:00", media_type="image", tags=(),
                  sensitive=False, hidden=False, gps=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-error-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            lat, lon = gps if gps else (None, None)
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "gps_latitude, gps_longitude, error) VALUES (?, 100, 'JPEG', ?, ?, ?, ?, ?, ?)",
                (sha, media_type, taken_at, pix.now_iso(), lat, lon, error)).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.{'MOV' if media_type == 'video' else 'JPG'}"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1]))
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

    # ---- 1. has=error 선별 규칙 ----

    def test_has_error_selects_only_photos_with_error_text(self):
        ok = self.add_photo()
        empty = self.add_photo(error="")
        blank = self.add_photo(error="   \n  ")
        img = self.add_photo(error=ERR_IMG)
        trunc = self.add_photo(error=ERR_TRUNC)
        video = self.add_photo(error=ERR_VIDEO, media_type="video")

        got = self.ids_in_list(has="error", per_page=100)
        self.assertEqual(got, {img["id"], trunc["id"], video["id"]})
        for excluded in (ok, empty, blank):
            self.assertNotIn(excluded["id"], got)

    def test_has_error_combines_with_other_has_conditions(self):
        tagged_err = self.add_photo(error=ERR_TRUNC, tags=("고양이",))
        untagged_err = self.add_photo(error=ERR_TRUNC, taken_at=f"{DAY}T10:00:00")
        self.add_photo(taken_at=f"{DAY}T11:00:00")   # 정상 사진 (태그 없음)

        got = self.ids_in_list(has="error,no_tags", per_page=100)
        self.assertEqual(got, {untagged_err["id"]})
        self.assertNotIn(tagged_err["id"], got)

    # ---- 2. 민감·숨김·allowed_tags 가시성 유지 ----

    def test_has_error_keeps_sensitive_hidden_and_nonadmin_guards(self):
        normal = self.add_photo(error=ERR_IMG)
        sens = self.add_photo(error=ERR_TRUNC, sensitive=True)
        hid = self.add_photo(error=ERR_VIDEO, media_type="video", hidden=True)

        # 비관리자: 민감·숨김 모두 빠짐. show_hidden=1 · show_sensitive=1 을 붙여도 무시됩니다
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {normal["id"]})
        self.assertEqual(self.ids_in_list(has="error", show_hidden=1, show_sensitive=1, per_page=100),
                         {normal["id"]})
        # 비관리자는 has=error,hidden 조건 자체가 403
        resp = self.call("get", "/api/photos?has=error,hidden")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

        # 관리자도 명시 요청 전에는 민감·숨김을 함께 보지 않음
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {normal["id"]})
        self.assertEqual(self.ids_in_list(has="error", show_sensitive=1, per_page=100), {normal["id"], sens["id"]})
        self.assertEqual(self.ids_in_list(has="error", show_hidden=1, per_page=100), {normal["id"], hid["id"]})
        self.assertEqual(self.ids_in_list(has="error", show_hidden=1, show_sensitive=1, per_page=100),
                         {normal["id"], sens["id"], hid["id"]})
        # 🙈 숨김 사진 조건과 조합: 숨김 + 손상 사진만
        self.assertEqual(self.ids_in_list(has="error,hidden", per_page=100), {hid["id"]})

    def test_has_error_respects_allowed_tags_for_restricted_user(self):
        allowed = self.add_photo(error=ERR_IMG, tags=("선우",))
        other = self.add_photo(error=ERR_TRUNC, taken_at=f"{DAY}T10:00:00", tags=("다른사람",))
        untagged = self.add_photo(error=ERR_TRUNC, taken_at=f"{DAY}T11:00:00")

        self.login_as_user(["선우"])
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {allowed["id"]})
        self.assertEqual(self.facets(has="error", show_hidden=1, show_sensitive=1)["error_count"], 1)

        # 관리자는 allowed_tags 와 무관하게 전체
        self.make_admin(True)
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {allowed["id"], other["id"], untagged["id"]})

    # ---- 3. facets.error_count ----

    def test_facets_error_count_matches_visibility_scope(self):
        normal = self.add_photo(error=ERR_IMG)
        hidden = self.add_photo(error=ERR_TRUNC, hidden=True)
        sens = self.add_photo(error=ERR_VIDEO, media_type="video", sensitive=True)
        self.add_photo()                          # 정상
        self.add_photo(error="")                  # 빈 문자열 — 오류 아님
        self.add_photo(error="   ")               # 공백만 — 오류 아님
        self.assertIsNotNone(normal["id"])

        # 비관리자: 비민감·비숨김 중 오류 1장
        self.assertEqual(self.facets()["error_count"], 1)
        self.assertEqual(self.facets(show_hidden=1, show_sensitive=1)["error_count"], 1)

        # 관리자 기본(명시 전)도 같은 범위
        self.make_admin(True)
        self.assertEqual(self.facets()["error_count"], 1)
        self.assertEqual(self.facets(show_hidden=1)["error_count"], 2)
        self.assertEqual(self.facets(show_sensitive=1)["error_count"], 2)
        self.assertEqual(self.facets(show_hidden=1, show_sensitive=1)["error_count"], 3)
        # 목록 건수와 facets.error_count 가 같은 범위에서 일치합니다
        resp = self.call("get", "/api/photos?has=error&show_hidden=1&show_sensitive=1")
        self.assertEqual(resp.get_json()["total"], self.facets(show_hidden=1, show_sensitive=1)["error_count"])
        self.assertEqual(self.facets(show_hidden=1)["error_count"], 2)
        self.assertIsNotNone(hidden["id"])
        self.assertIsNotNone(sens["id"])

    # ---- 4. _filters() 를 공유하는 하루씩 보기·지도 ----

    def test_has_error_works_in_photo_days_and_geo(self):
        self.add_photo(taken_at=f"{DAY}T09:00:00", gps=(37.38, 126.96))       # 정상
        err_day = self.add_photo(error=ERR_IMG, taken_at=f"{DAY}T10:00:00", gps=(37.38, 126.96))
        err_other = self.add_photo(error=ERR_TRUNC, taken_at=f"{OTHER_DAY}T09:00:00", gps=(37.39, 126.97))

        resp = self.call("get", "/api/photos/days?has=error&per_page=120")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual({d["date"]: d["count"] for d in data["days"]}, {DAY: 1, OTHER_DAY: 1})

        resp = self.call("get", "/api/photos/geo?has=error")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        geo = resp.get_json()
        self.assertEqual(geo["total"], 2)
        self.assertEqual({p[0] for p in geo["points"]}, {err_day["id"], err_other["id"]})

    # ---- 5. 상세 응답: photos.error 는 photo_error 로, API \"error\" 키와 겹치지 않음 ----

    def test_detail_exposes_photo_error_without_error_key_collision(self):
        bad = self.add_photo(error=ERR_IMG)
        ok = self.add_photo()

        resp = self.call("get", f"/api/photos/{bad['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["photo_error"], ERR_IMG)
        self.assertNotIn("error", data)   # 있으면 뷰어가 API 오류로 오인해 안내만 남기고 멈춥니다

        resp = self.call("get", f"/api/photos/{ok['id']}")
        data = resp.get_json()
        self.assertIsNone(data["photo_error"])
        self.assertNotIn("error", data)

    # ---- 6. 템플릿 옵션·뷰어 안내 ----

    def test_photo_has_select_has_error_option_before_admin_block(self):
        self.assertIn('<option value="no_date">📅 날짜 없는 사진</option><option value="error">⚠️ 미리보기 없음 · 손상</option>',
                      TEMPLATE)
        start = TEMPLATE.index('<select id="photoHas"')
        end = TEMPLATE.index("</select>", start)
        select_html = TEMPLATE[start:end]
        admin_block = select_html.index("{% if is_admin_user %}")
        self.assertLess(select_html.index('value="error"'), admin_block)
        fn_start = TEMPLATE.index("async function onPhotoHasChange()")
        fn_end = TEMPLATE.index("\n  }", fn_start)
        self.assertNotIn("'error'", TEMPLATE[fn_start:fn_end])

    def test_facets_count_is_wired_and_viewer_shows_photo_error_notice(self):
        self.assertIn("updatePhotoErrorOptionCount(data.error_count);", _fn("fetchPhotoFacets"))
        self.assertIn("photoErrorNoticeHtml(d)", TEMPLATE)
        self.assertIn("row('해석 오류', d.photo_error)", TEMPLATE)
        self.assertNotIn("row('해석 오류', d.error)", TEMPLATE)
        self.assertIn('id="photoViewerNoImg"', TEMPLATE)
        self.assertIn("img.onerror = () => {", _fn("showViewerImage"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_error_option_count_and_notice_behavior(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function escapeHtml(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
          var opt = { textContent: '' };
          var document = { querySelector: function (sel) {
            return sel === '#photoHas option[value="error"]' ? opt : null; } };
        """)
        ctx.eval(_fn("updatePhotoErrorOptionCount"))
        ctx.eval("updatePhotoErrorOptionCount(63);")
        self.assertEqual(ctx.eval("opt.textContent"), "⚠️ 미리보기 없음 · 손상 (63)")
        ctx.eval("updatePhotoErrorOptionCount(0);")
        self.assertEqual(ctx.eval("opt.textContent"), "⚠️ 미리보기 없음 · 손상 (0)")
        ctx.eval("updatePhotoErrorOptionCount(null);")
        self.assertEqual(ctx.eval("opt.textContent"), "⚠️ 미리보기 없음 · 손상")

        ctx.eval(_fn("photoErrorNoticeHtml"))
        self.assertEqual(ctx.eval("photoErrorNoticeHtml({ id: 1 })"), "")           # 오류 없음 → 안내 없음
        self.assertEqual(ctx.eval("photoErrorNoticeHtml({ photo_error: '  ' })"), "")
        html = ctx.eval("photoErrorNoticeHtml({ id: 1, photo_error: 'OSError: <truncated>' })")
        self.assertIn("photoViewerErrorNotice", html)
        self.assertIn("미리보기 없음 · 손상된 사진", html)
        self.assertIn("&lt;truncated&gt;", html)   # 이스케이프


if __name__ == "__main__":
    unittest.main()
