#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔤 사진 정렬 — 파일명순(오름·내림) 회귀 테스트

- `GET /api/photos?sort=name_asc` : 대표 파일 이름을 대소문자 무시(LOWER) 오름차순, 같으면 id 오름차순
- `GET /api/photos?sort=name_desc`: 내림차순, 같으면 id 내림차순
- 대표 파일 이름은 목록이 보여 주는 이름과 같이 살아 있는 파일 중 id 가 가장 작은 행
- 페이지네이션(offset/limit) 을 해도 중복·누락 없이 같은 순서가 이어지고, 필터·민감/숨김 가시성 조건은 그대로입니다
- 대시보드: #photoSort 에 파일명순·파일명 역순 옵션, 날짜 페이지(#dayPhotoSort)에서도 같은 정렬을 고를 수 있음
- 메인 스크립트 esprima 구문 검사 + 파일명순 선택 도우미 quickjs 동작 검사

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import re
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

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoSortFilenameApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def add_photo(self, taken_at, file_name, *, extra_live_names=(), missing_name=None, tags=(), sensitive=False, hidden=False):
        sha = hashlib.sha256(f"name-sort-{taken_at}-{file_name}-{len(tags)}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/p{pid}/{file_name}", file_name))
            for extra in extra_live_names:
                conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                    (pid, f"2026/12/p{pid}/{extra}", extra))
            if missing_name:
                conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 1)",
                    (pid, f"2026/11/p{pid}/{missing_name}", missing_name))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                conn.execute("INSERT OR IGNORE INTO photo_flags (sha256) VALUES (?)", (sha,))
                conn.execute("UPDATE photo_flags SET hidden = 1 WHERE sha256 = ?", (sha,))
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def get_photos(self, query=""):
        env = {"DASHBOARD_LOCAL_MODE": "1"}
        with mock.patch.dict(os.environ, env):
            resp = self.client.get(f"/api/photos{('?' + query) if query else ''}",
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def names(self, data):
        return [it["file_name"] for it in data["items"]]

    # ---- 기본 오름·내림 (대소문자 무시) ----

    def test_name_asc_is_case_insensitive(self):
        # 일부러 저장 순서·촬영일 순서를 파일 이름 순서와 어긋나게 넣습니다
        self.add_photo("2026-12-01T10:00:00", "z.jpg")
        self.add_photo("2026-12-02T10:00:00", "IMG_001.JPG")
        self.add_photo("2026-12-03T10:00:00", "B.jpg")
        self.add_photo("2026-12-04T10:00:00", "a.jpg")
        data = self.get_photos("sort=name_asc")
        self.assertEqual(data["total"], 4)
        self.assertEqual(self.names(data), ["a.jpg", "B.jpg", "IMG_001.JPG", "z.jpg"])

    def test_name_desc_is_reverse_of_asc(self):
        self.add_photo("2026-12-01T10:00:00", "z.jpg")
        self.add_photo("2026-12-02T10:00:00", "IMG_001.JPG")
        self.add_photo("2026-12-03T10:00:00", "B.jpg")
        self.add_photo("2026-12-04T10:00:00", "a.jpg")
        asc = self.get_photos("sort=name_asc")
        desc = self.get_photos("sort=name_desc")
        self.assertEqual(self.names(desc), ["z.jpg", "IMG_001.JPG", "B.jpg", "a.jpg"])
        self.assertEqual(self.names(desc), list(reversed(self.names(asc))))

    def test_default_sort_is_unchanged(self):
        # sort 를 안 주면 기존 기본(최신 촬영순) 그대로 — 파일명 정렬이 기본을 건드리지 않습니다
        old = self.add_photo("2026-12-01T10:00:00", "a.jpg")
        new = self.add_photo("2026-12-04T10:00:00", "z.jpg")
        data = self.get_photos("")
        self.assertEqual([it["id"] for it in data["items"]], [new, old])

    # ---- 같은 이름이면 id 로 순서 고정 ----

    def test_same_name_tie_breaks_by_id(self):
        p1 = self.add_photo("2026-12-01T10:00:00", "same.jpg")
        p2 = self.add_photo("2026-12-02T10:00:00", "same.jpg")
        p3 = self.add_photo("2026-12-03T10:00:00", "same.jpg")
        asc = self.get_photos("sort=name_asc")
        self.assertEqual([it["id"] for it in asc["items"]], [p1, p2, p3])
        desc = self.get_photos("sort=name_desc")
        self.assertEqual([it["id"] for it in desc["items"]], [p3, p2, p1])

    # ---- 대표 파일 이름: 살아 있는 파일 중 id 가장 작은 행 ----

    def test_representative_file_name_used_for_sorting(self):
        # 두 번째 파일 이름이 더 앞서지만, 목록이 보여 주는 대표(첫 행) 이름으로 정렬해야 합니다
        self.add_photo("2026-12-01T10:00:00", "M.jpg", extra_live_names=["A_alt.jpg"])
        self.add_photo("2026-12-01T11:00:00", "Z.jpg")
        data = self.get_photos("sort=name_asc")
        self.assertEqual(self.names(data), ["M.jpg", "Z.jpg"])

    # ---- 페이지네이션: 중복·누락 없이 같은 순서 ----

    def test_pagination_is_consistent_without_duplicates_or_gaps(self):
        names = ["E.jpg", "b.jpg", "a.jpg", "D.jpg", "c.jpg"]
        for i, n in enumerate(names):
            self.add_photo(f"2026-12-0{i + 1}T10:00:00", n)
        full = self.get_photos("sort=name_asc&per_page=100")
        full_ids = [it["id"] for it in full["items"]]
        self.assertEqual(self.names(full), ["a.jpg", "b.jpg", "c.jpg", "D.jpg", "E.jpg"])

        paged_ids = []
        for page in (1, 2, 3):
            d = self.get_photos(f"sort=name_asc&per_page=2&page={page}")
            self.assertEqual(d["total"], 5)
            paged_ids += [it["id"] for it in d["items"]]
        self.assertEqual(paged_ids, full_ids)
        self.assertEqual(len(set(paged_ids)), 5)

        # 내림차순도 페이지를 이어 붙이면 전체 내림차순과 같습니다
        full_desc = [it["id"] for it in self.get_photos("sort=name_desc&per_page=100")["items"]]
        paged_desc = []
        for page in (1, 2, 3):
            d = self.get_photos(f"sort=name_desc&per_page=2&page={page}")
            paged_desc += [it["id"] for it in d["items"]]
        self.assertEqual(paged_desc, full_desc)

    # ---- 필터·가시성 조건 유지 ----

    def test_name_sort_keeps_filters_and_visibility(self):
        b = self.add_photo("2026-12-01T10:00:00", "B.jpg", tags=["여행"])
        a = self.add_photo("2026-12-02T10:00:00", "A.jpg", tags=["가족"])
        c = self.add_photo("2026-12-03T10:00:00", "C.jpg", tags=["가족"])
        self.add_photo("2026-12-04T10:00:00", "AA.jpg", tags=["가족"], sensitive=True)
        self.add_photo("2026-12-05T10:00:00", "AB.jpg", tags=["가족"], hidden=True)

        # 태그 필터 + 파일명순: '가족' 중 민감·숨김은 빠지고 파일명 오름차순
        data = self.get_photos("sort=name_asc&tag=가족")
        self.assertEqual([it["id"] for it in data["items"]], [a, c])
        self.assertEqual(data["total"], 2)

        # 전체에서도 민감·숨김 사진은 보이지 않습니다
        all_data = self.get_photos("sort=name_asc")
        self.assertEqual(self.names(all_data), ["A.jpg", "B.jpg", "C.jpg"])

        # 관리자 + 숨김 보기: 숨김 사진까지 나오고 파일명순 유지
        self.make_admin(True)
        admin_data = self.get_photos("sort=name_asc&show_hidden=1")
        self.assertEqual(self.names(admin_data), ["A.jpg", "AB.jpg", "B.jpg", "C.jpg"])

    def test_name_desc_total_matches_and_page_meta(self):
        self.add_photo("2026-12-01T10:00:00", "one.jpg")
        self.add_photo("2026-12-02T10:00:00", "two.jpg")
        d = self.get_photos("sort=name_desc&page=1&per_page=1")
        self.assertEqual(d["total"], 2)
        self.assertEqual(d["page"], 1)
        self.assertEqual(d["per_page"], 1)
        self.assertEqual(self.names(d), ["two.jpg"])


class PhotoSortFilenameTemplateTest(unittest.TestCase):
    def test_photo_sort_has_filename_options(self):
        for needle in (
            '<option value="name_asc">파일명순 (ㄱ→ㅎ / A→Z)</option>',
            '<option value="name_desc">파일명 역순 (ㅎ→ㄱ / Z→A)</option>',
            '<select id="photoSort" onchange="reloadPhotos()">',
        ):
            self.assertIn(needle, TEMPLATE, f"dashboard.html 에 {needle!r} 가 없습니다")

    def test_day_page_has_filename_sort_select_and_helper(self):
        for needle in (
            'id="dayPhotoSort" class="day-photo-sort" onchange="onDayPhotoSortChange(this.value)"',
            '<option value="taken_asc">촬영순</option><option value="name_asc">파일명순</option><option value="name_desc">파일명 역순</option>',
            "function syncDayPhotoSortSelect()",
            "function onDayPhotoSortChange(value)",
            "const daySort = (dayState.photoSort === 'name_asc' || dayState.photoSort === 'name_desc') ? dayState.photoSort : 'taken_asc';",
            "sort: daySort",
            "photoSort: 'taken_asc'",
            "if (topSort === 'name_asc' || topSort === 'name_desc') dayState.photoSort = topSort;",
        ):
            self.assertIn(needle, TEMPLATE, f"dashboard.html 에 {needle!r} 가 없습니다")
        # 그날의 사진 요청은 더 이상 taken_asc 를 하드코딩하지 않습니다
        self.assertNotIn("sort: 'taken_asc', page: dayState.photoPage", TEMPLATE)

    def test_render_day_photos_uses_day_sort_value(self):
        body = _fn("renderDayPhotos")
        self.assertIn("const daySort = (dayState.photoSort === 'name_asc' || dayState.photoSort === 'name_desc') ? dayState.photoSort : 'taken_asc';", body)
        self.assertIn("new URLSearchParams({ from: date, to: date, sort: daySort,", body)

    @unittest.skipUnless(esprima is not None, "esprima 없음")
    def test_main_script_passes_esprima(self):
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_day_photo_sort_helpers(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var dayState = { photoSort: 'taken_asc' };
          var __renders = [];
          function renderDayPhotos(reset) { __renders.push(!!reset); }
          var __daySel = { value: 'taken_asc' };
          var document = { getElementById: function (id) { return id === 'dayPhotoSort' ? __daySel : null; } };
        """)
        for name in ("syncDayPhotoSortSelect", "onDayPhotoSortChange"):
            ctx.eval(_fn(name))
        # 바꾸면 상태에 저장하고 첫 페이지부터 다시 불러옵니다
        ctx.eval("__renders = []; onDayPhotoSortChange('name_asc');")
        self.assertEqual(ctx.eval("dayState.photoSort"), "name_asc")
        self.assertEqual(ctx.eval("__renders.length"), 1)
        self.assertTrue(ctx.eval("__renders[0]"))
        ctx.eval("onDayPhotoSortChange('name_desc');")
        self.assertEqual(ctx.eval("dayState.photoSort"), "name_desc")
        ctx.eval("onDayPhotoSortChange('bogus');")
        self.assertEqual(ctx.eval("dayState.photoSort"), "taken_asc")
        # 상태 → 셀렉트 동기화
        ctx.eval("dayState.photoSort = 'name_desc'; syncDayPhotoSortSelect();")
        self.assertEqual(ctx.eval("__daySel.value"), "name_desc")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_render_day_photos_requests_filename_sort(self):
        # renderDayPhotos 가 그날 사진을 불러올 때 고른 파일명순을 sort= 로 보내는지 확인합니다
        body = _fn("renderDayPhotos")
        self.assertIn("sort: daySort", body)
        ctx = quickjs.Context()
        ctx.eval("""
          var __urls = [];
          var els = {
            dayPhotos: { innerHTML: '', insertAdjacentHTML: function () {} },
            dayPhotoMore: { style: {} },
            dayPhotoCount: { textContent: '' },
          };
          var document = { getElementById: function (id) { return els[id] || null; } };
          var dayState = { date: '2026-12-22', photoPage: 1, photoSort: 'name_desc', photoLoading: null, showHidden: false, dayHidden: null };
          var photoState = { admin: false, items: {}, rot: {} };
          function URLSearchParams(o) { this._p = Object.assign({}, o || {}); }
          URLSearchParams.prototype.set = function (k, v) { this._p[k] = String(v); };
          URLSearchParams.prototype.toString = function () {
            return Object.keys(this._p).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(this._p[k]); }, this).join('&');
          };
          function photoSensitiveOn() { return false; }
          function clearPhotoSelection() {}
          function photoCell() { return ''; }
          function observePhotoImpressions() {}
          function placeFirstPhotoCursor() {}
          function updateDayPhotoSelectAllBtn() {}
          function isMoreBtnNear() { return false; }
          function fetch(url) { __urls.push(url); return Promise.resolve({}); }
          async function readApiJson() { return { total: 0, items: [], page: 1, per_page: 120 }; }
        """)
        ctx.eval(body)
        ctx.eval("renderDayPhotos(true);")
        for _ in range(100):
            if not ctx.execute_pending_job():
                break
        url = ctx.eval("__urls[0] || ''")
        self.assertIn("from=2026-12-22", url)
        self.assertIn("sort=name_desc", url)
        # 파일명순이 아니면 촬영순(taken_asc)
        ctx.eval("__urls = []; dayState.photoSort = 'taken_asc'; dayState.photoLoading = null; renderDayPhotos(true);")
        for _ in range(100):
            if not ctx.execute_pending_job():
                break
        self.assertIn("sort=taken_asc", ctx.eval("__urls[0] || ''"))


if __name__ == "__main__":
    unittest.main()
