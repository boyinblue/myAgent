#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 주차별(하루씩) 보기 — 기본 이번 달 · 📆 오늘 버튼 · 3개씩/4개씩 보기 열 수 테스트.

1) 하루씩(주차별) 보기 기본 이번 달
   - 📅 주차별 보기를 열면 클라이언트 로컬 기준 이번 달(YYYY-MM)만 불러옵니다
     (/api/photos/days?year=YYYY&month=YYYY-MM).
   - 상단 연도·월 필터에서 사용자가 이미 다른 연도/월을 골랐으면 그 선택을 존중합니다.
   - ◀ 이전 달 · 다음 달 ▶(미래 달은 비활성) · 전체(월 필터 해제)로 달을 옮깁니다.
   - 그 달에 사진이 0장이어도 빈 화면 대신 안내 카드(.photo-days-empty)를 보여 줍니다.
   - /api/photos/days 가 month=YYYY-MM 과 month=MM(그리드 형식)을 사진 날짜 기준으로 거릅니다.
2) 📆 오늘 버튼 — 오늘 날짜(로컬 YYYY-MM-DD)의 하루 보기(openDayPage)를 엽니다.
3) 사진 보기 열 수 — 자동(기본)은 최대 폭에서도 7열이 나오지 않게 최소 180px,
   '3개씩 보기'/'4개씩 보기'는 화면 폭과 무관하게 3/4열로 고정합니다.
   60장(12의 배수)씩 불러와 3·4·5·6열 모두 마지막 줄이 딱 맞게 떨어집니다.
4) 보기 이름: 사용자에게 보이는 '하루씩' 라벨은 '주차별'로 바뀌었습니다.

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_photo_days_default_month.py' -v
"""

import hashlib
import json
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

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]

_MARK = re.search(r"// ---- 하루씩 보기:.*?// ---- 하루씩 보기 끝 ----", TEMPLATE, re.S)
PHOTO_DAYS_JS = _MARK.group(0) if _MARK else ""
JINJA_IN_JS = re.compile(r"\{\{.*?\}\}", re.S)


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _photo_days_branch():
    m = re.search(r"\} else if \(photoState\.mode === 'days'\) \{.*?appendPhotoDays\(data\.days, !hasMore\);\n      \}",
                  TEMPLATE, re.S)
    return m.group(0) if m else ""


def _media_block(css, header):
    i = css.index(header)
    start = css.index("{", i)
    depth = 0
    for j in range(start, len(css)):
        if css[j] == "{":
            depth += 1
        elif css[j] == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1:j]
    raise AssertionError("media block not closed")


# ---------------------------------------------------------------- 1. 템플릿·CSS


class PhotoDaysDefaultMonthTemplateTest(unittest.TestCase):
    def test_days_toolbar_has_month_nav(self):
        branch = _photo_days_branch()
        self.assertTrue(branch, "하루씩 보기 분기를 찾지 못했습니다")
        self.assertIn("photoDaysMonthNavHtml(dayYear, dayMonth)", branch)
        self.assertIn("photoDaysEmptyHtml(dayYear, dayMonth)", branch)
        nav = _fn("photoDaysMonthNavHtml")
        self.assertIn("◀ 이전 달", nav)
        self.assertIn("다음 달 ▶", nav)
        self.assertIn(">전체</button>", nav)
        self.assertIn('id="photoDaysMonthLabel"', nav)
        self.assertIn("photoDaysShiftYm(dm, 1) <= cur", nav)   # 미래 달은 다음 달 버튼 비활성
        for sel in (".photo-days-monthnav", ".photo-days-monthbtn", ".photo-days-monthbtn:disabled",
                    ".photo-days-monthlabel", ".photo-days-monthall.active", ".photo-days-empty"):
            self.assertIn(sel, STYLE, sel)
        mobile600 = _media_block(STYLE, "@media (max-width: 600px) {")
        self.assertIn(".photo-days-monthbtn, .photo-days-monthall { padding: 3px 5px; font-size: 11px; }", mobile600)
        self.assertIn(".photo-days-monthlabel { font-size: 12px; min-width: 0; }", mobile600)

    def test_days_request_sends_month_when_day_month_set(self):
        branch = _photo_days_branch()
        self.assertIn("const dayMonth = /^\\d{4}-(0[1-9]|1[0-2])$/.test(photoState.dayMonth || '') ? photoState.dayMonth : '';",
                      branch)
        self.assertIn("if (dayMonth) {\n          extra.month = dayMonth;", branch)
        self.assertIn("extra.year = dayMonth.slice(0, 4);", branch)
        # 기존 연도·정렬 계약 유지
        self.assertIn("sort: daySort", branch)
        self.assertIn("photoDaysYearOptionsHtml(data.years, dayYear)", branch)
        self.assertIn('<label class="photo-days-year">연도 <select', branch)

    def test_days_mode_button_label_is_weekly(self):
        self.assertIn(">📅 주차별</button>", TEMPLATE)
        self.assertIn("data-mode=\"days\"", TEMPLATE)
        self.assertNotIn(">📅 하루씩</button>", TEMPLATE)
        # 관리자 안내 문구의 보이는 이름도 주차별
        self.assertIn("랜덤·추천·주차별 보기 대표 사진에서 뒤로 밀며", TEMPLATE)
        self.assertNotIn("랜덤·추천·하루씩 보기 대표 사진", TEMPLATE)
        # 내부 마커/함수명은 그대로 (기존 테스트·코드 호환)
        self.assertIn("// ---- 하루씩 보기 끝 ----", TEMPLATE)
        self.assertIn("function photoDaysSort()", PHOTO_DAYS_JS)


class TodayButtonTemplateTest(unittest.TestCase):
    def test_today_button_sits_next_to_photo_modes(self):
        start = TEMPLATE.index('id="photoMainPanel"')
        modes = TEMPLATE[start:TEMPLATE.index("</div>\n          {% if is_admin_user %}", start)]
        self.assertIn('id="photoTodayBtn"', modes)
        self.assertIn('onclick="openTodayPhotos()"', modes)
        self.assertIn("📆 오늘", modes)
        # 모드 버튼 스크롤 칸 안에 들어가 모바일 390px 에서도 가로 스크롤로 함께 보입니다
        scroll_start = TEMPLATE.index('class="photo-mode-scroll"')
        scroll_end = TEMPLATE.index("</div>", scroll_start)
        self.assertIn('id="photoTodayBtn"', TEMPLATE[scroll_start:scroll_end])
        # 📆 오늘 버튼도 다른 .photo-mode 버튼과 같은 색(#e2e8f0 / #334155) — 전용 하늘색 스타일은 없습니다
        self.assertIn('.photo-mode { background: #e2e8f0; color: #334155; }', STYLE)
        self.assertNotIn('.photo-today-open', STYLE)
        self.assertNotIn('#ecfeff', STYLE)
        self.assertNotIn('photo-today-open', TEMPLATE)

    def test_open_today_photos_opens_local_today_day_page(self):
        fn = _fn("openTodayPhotos")
        self.assertIn("openDayPage(formatYmd(new Date()))", fn)


class PhotoGridColumnsTemplateTest(unittest.TestCase):
    def test_photo_cols_select_has_auto_3_4(self):
        m = re.search(r'<select id="photoCols"[^>]*>(.*?)</select>', TEMPLATE, re.S)
        self.assertIsNotNone(m, "#photoCols 선택상자를 찾지 못했습니다")
        self.assertIn('onchange="onPhotoColsChange()"', m.group(0))
        self.assertIn('<option value="">자동</option>', m.group(1))
        self.assertIn('<option value="3">3개씩 보기</option>', m.group(1))
        self.assertIn('<option value="4">4개씩 보기</option>', m.group(1))
        self.assertIn('<body class="photo-cols-auto">', TEMPLATE)

    def test_grid_css_fixed_3_and_4_columns_and_auto_avoids_7(self):
        # 기존 기본 규칙(150px)은 남아 있고, 그 위에 자동/3/4 규칙이 덮습니다
        self.assertIn(".photo-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }", STYLE)
        self.assertIn("body.photo-cols-auto #tab-photos .photo-grid:not(.home-photos),\n    body.photo-cols-auto #tab-day .photo-grid { grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); }", STYLE)
        self.assertIn("body.photo-cols-3 #tab-photos .photo-grid:not(.home-photos),\n    body.photo-cols-3 #tab-day .photo-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }", STYLE)
        self.assertIn("body.photo-cols-4 #tab-photos .photo-grid:not(.home-photos),\n    body.photo-cols-4 #tab-day .photo-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }", STYLE)
        # 컨테이너 최대 폭(1200px)에서 사진 패널 안쪽 폭(약 1140px)에 7열(180px×7 + gap 8×6)은 들어가지 않습니다
        self.assertGreater(7 * 180 + 6 * 8, 1140)
        # 자동 180px: 최대 폭에서 6열 (6×180 + 5×8 = 1120 <= 1140)
        self.assertLessEqual(6 * 180 + 5 * 8, 1140)
        # 지도에서 고른 사진은 작은 칸 유지
        self.assertIn("body.photo-cols-auto .photo-map-picked .photo-grid,\n    body.photo-cols-3 .photo-map-picked .photo-grid,\n    body.photo-cols-4 .photo-map-picked .photo-grid { grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); }", STYLE)

    def test_mobile_auto_stays_three_columns_and_3_4_still_apply(self):
        mobile768 = _media_block(STYLE, "@media (max-width: 768px) {")
        self.assertIn(".photo-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1px; }", mobile768)
        self.assertIn("body.photo-cols-auto #tab-photos .photo-grid:not(.home-photos),\n      body.photo-cols-auto #tab-day .photo-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }", mobile768)

    def test_page_sizes_divide_by_3_4_5_6(self):
        branch = _photo_days_branch()
        self.assertIn("const per = 70;   // 7 칸 × 10 줄", branch)   # 주차별 달력은 7칸 × 10줄
        self.assertIn("per_page: 60", TEMPLATE)   # 일반 사진 그리드
        self.assertIn("const PER = 120;", TEMPLATE)   # 하루 보기
        for n in (60, 120):
            for cols in (3, 4, 5, 6):
                self.assertEqual(n % cols, 0, f"{n}이 {cols}열로 나누어떨어져야 합니다")


# ---------------------------------------------------------------- 2. JS 동작 (quickjs)

JS_ENV = r"""
function URLSearchParams() { this._p = []; }
URLSearchParams.prototype.set = function (k, v) {
  for (var i = 0; i < this._p.length; i++) {
    if (this._p[i][0] === k) { this._p[i][1] = String(v); return; }
  }
  this._p.push([k, String(v)]);
};
URLSearchParams.prototype.toString = function () {
  return this._p.map(function (e) { return encodeURIComponent(e[0]) + '=' + encodeURIComponent(e[1]); }).join('&');
};
var __els = {
  photoYear: { value: '', options: [{ value: '' }, { value: '2026' }, { value: '2025' }] },
  photoMonth: { value: '', disabled: false, options: [{ value: '' }] },
  photoSort: { value: 'random' },
  photoDaysYear: { value: '', options: [{ value: '' }, { value: '2026' }, { value: '2025' }] },
  photoCols: { value: '' },
};
var photoState = { mode: 'all', dayYear: '', dayMonth: '', page: 1, admin: false, showSensitive: false, seed: 1,
                   dir: null, dayPending: null, dayLastMonth: null, perRow: 0 };
var __reloaded = 0;
var PHOTO_MANAGE_MODES = [];
function syncPhotoFiltersUI() {}
function clearPhotoSelection() {}
function reloadPhotos() { __reloaded += 1; }
function photoSensitiveOn() { return false; }
function fillSelect(id, items, fmt) {
  if (!__els[id]) __els[id] = { value: '', disabled: false, options: [] };
  __els[id].options = [{ value: '' }].concat(items.map(function (it) { return { value: it.value }; }));
  __els[id].value = '';
}
var document = {
  getElementById: function (id) { return __els[id] || null; },
  querySelectorAll: function () { return []; },
};
"""


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class PhotoDaysDefaultMonthJsTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(JS_ENV)
        ctx.eval(PHOTO_DAYS_JS)
        ctx.eval(_fn("setPhotoMode"))
        ctx.eval(_fn("onPhotoYearChange"))
        ctx.eval(_fn("onPhotoMonthChange"))
        ctx.eval(_fn("photoParams"))
        return ctx

    def _days_url_src(self):
        branch = _photo_days_branch()
        m = re.search(r"const dayYear = .*?const data = await readApiJson\(await fetch\(`/api/photos/days\?\$\{photoParams\(extra\)\}`\)\);",
                      branch, re.S)
        self.assertIsNotNone(m)
        chunk = m.group(0).replace(
            "const data = await readApiJson(await fetch(`/api/photos/days?${photoParams(extra)}`));",
            "return '/api/photos/days?' + photoParams(extra);")
        return "function __daysUrl() { const per = 70; const daySort = 'taken_asc'; " + chunk + " }"

    def test_entering_days_defaults_to_current_month(self):
        ctx = self._ctx()
        ctx.eval(self._days_url_src())
        ctx.eval("setPhotoMode('days')")
        cur = ctx.eval("photoDaysNowYm()")
        self.assertRegex(cur, r"^\d{4}-\d{2}$")
        self.assertEqual(ctx.eval("photoState.dayMonth"), cur)
        self.assertEqual(ctx.eval("photoState.dayYear"), cur[:4])
        url = ctx.eval("__daysUrl()")
        self.assertIn(f"month={cur}", url)
        self.assertIn(f"year={cur[:4]}", url)
        self.assertIn("sort=taken_asc", url)

    def test_entering_days_respects_existing_top_filters(self):
        ctx = self._ctx()
        ctx.eval("__els.photoYear.value = '2025'; __els.photoMonth.value = '03'; setPhotoMode('days')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2025")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "2025-03")
        ctx2 = self._ctx()
        ctx2.eval("__els.photoYear.value = '2025'; __els.photoMonth.value = ''; setPhotoMode('days')")
        self.assertEqual(ctx2.eval("photoState.dayYear"), "2025")
        self.assertEqual(ctx2.eval("photoState.dayMonth"), "")   # 연도만 골랐으면 그 해 전체
        ctx3 = self._ctx()
        ctx3.eval("__els.photoYear.value = ''; __els.photoMonth.value = '11'; setPhotoMode('days')")
        cur = ctx3.eval("photoDaysNowYm()")
        self.assertEqual(ctx3.eval("photoState.dayYear"), cur[:4])
        self.assertEqual(ctx3.eval("photoState.dayMonth"), f"{cur[:4]}-11")

    def test_month_nav_prev_next_and_future_blocked(self):
        ctx = self._ctx()
        cur = ctx.eval("photoDaysNowYm()")
        y, m = int(cur[:4]), int(cur[5:7])
        prev = f"{y - (1 if m == 1 else 0)}-{12 if m == 1 else m - 1:02d}"
        ctx.eval(f"photoState.dayMonth = '{cur}'; photoState.dayYear = '{y}'; __reloaded = 0; shiftPhotoDaysMonth(1)")
        self.assertEqual(ctx.eval("__reloaded"), 0)   # 미래 달은 막힙니다
        self.assertEqual(ctx.eval("photoState.dayMonth"), cur)
        ctx.eval("shiftPhotoDaysMonth(-1)")
        self.assertEqual(ctx.eval("photoState.dayMonth"), prev)
        self.assertEqual(ctx.eval("photoState.dayYear"), prev[:4])
        self.assertEqual(ctx.eval("__reloaded"), 1)
        # 렌더 표시: 이번 달이면 '다음 달 ▶' 비활성, 이전 달은 활성
        html = ctx.eval(f"photoDaysMonthNavHtml('{y}', '{cur}')")
        self.assertIn(f'id="photoDaysNextMonth" onclick="shiftPhotoDaysMonth(1)" disabled', html)
        self.assertIn('id="photoDaysPrevMonth" onclick="shiftPhotoDaysMonth(-1)">◀ 이전 달</button>', html)
        self.assertIn(f'{y}년 {m}월', html)
        prev_html = ctx.eval(f"photoDaysMonthNavHtml('{prev[:4]}', '{prev}')")
        self.assertIn('id="photoDaysNextMonth" onclick="shiftPhotoDaysMonth(1)">다음 달 ▶</button>', prev_html)

    def test_month_all_toggle_and_labels(self):
        ctx = self._ctx()
        cur = ctx.eval("photoDaysNowYm()")
        ctx.eval(f"photoState.dayMonth = '{cur}'; photoState.dayYear = '{cur[:4]}'; __reloaded = 0; togglePhotoDaysMonthAll()")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "")
        self.assertEqual(ctx.eval("__reloaded"), 1)
        html = ctx.eval(f"photoDaysMonthNavHtml('{cur[:4]}', '')")
        self.assertIn(f'{cur[:4]}년 전체', html)
        self.assertIn('aria-pressed="true"', html)
        self.assertIn('id="photoDaysPrevMonth" onclick="shiftPhotoDaysMonth(-1)" disabled', html)
        self.assertIn('id="photoDaysNextMonth" onclick="shiftPhotoDaysMonth(1)" disabled', html)
        # 다시 누르면 이번 달로 돌아옵니다
        ctx.eval("togglePhotoDaysMonthAll()")
        self.assertEqual(ctx.eval("photoState.dayMonth"), cur)
        # 지난 해 전체에서 누르면 그 해 12월
        ctx.eval("photoState.dayYear = '2024'; photoState.dayMonth = ''; togglePhotoDaysMonthAll()")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "2024-12")
        self.assertEqual(ctx.eval("photoDaysMonthLabel('', '')"), "전체 기간")

    def test_year_change_keeps_month_and_all_years_clears_it(self):
        ctx = self._ctx()
        ctx.eval("photoState.dayMonth = '2026-12'; onPhotoDaysYearChange('2025')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2025")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "2025-12")
        ctx.eval("onPhotoDaysYearChange('all')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "")
        # 사진이 없는 해를 골라도 선택값이 드롭다운에 보입니다
        html = ctx.eval("photoDaysYearOptionsHtml([2026, 2025], '2023')")
        self.assertIn('<option value="2023" selected>2023년</option>', html)

    def test_empty_month_html(self):
        html = self.ctx_eval("photoDaysEmptyHtml('2026', '2026-12')")
        self.assertIn('class="photo-days-empty"', html)
        self.assertIn('role="status"', html)
        self.assertIn("2026년 12월에는 사진이 없어요", html)
        self.assertIn("◀ 이전 달", html)

    def ctx_eval(self, js):
        return self._ctx().eval(js)

    def test_top_month_filter_drives_days_month(self):
        ctx = self._ctx()
        ctx.eval("photoState.mode = 'days'; photoState.dayYear = '2025'; photoState.dayMonth = '2025-12'; __els.photoMonth.value = '07'; onPhotoMonthChange()")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "2025-07")
        self.assertEqual(ctx.eval("__reloaded"), 1)
        ctx.eval("photoState.mode = 'days'; __els.photoMonth.value = ''; onPhotoMonthChange()")
        self.assertEqual(ctx.eval("photoState.dayMonth"), "")


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class PhotoGridColsJsTest(unittest.TestCase):
    HARNESS = r"""
var __stored = {};
var __classes = new Set(['photo-cols-auto']);
var __body = {
  classList: {
    toggle: function (c, force) { if (force) __classes.add(c); else __classes.delete(c); return !!force; },
    contains: function (c) { return __classes.has(c); }
  }
};
var __sel = { value: '' };
var document = {
  body: __body,
  getElementById: function (id) { return id === 'photoCols' ? __sel : null; }
};
var localStorage = {
  getItem: function (k) { return Object.prototype.hasOwnProperty.call(__stored, k) ? __stored[k] : null; },
  setItem: function (k, v) { __stored[k] = String(v); },
  removeItem: function (k) { delete __stored[k]; }
};
var photoState = { perRow: 0 };
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.HARNESS)
        self.ctx.eval(_fn("applyPhotoCols"))
        self.ctx.eval(_fn("onPhotoColsChange"))

    def test_apply_3_and_4_and_auto(self):
        self.ctx.eval("applyPhotoCols('3')")
        self.assertTrue(self.ctx.eval("__classes.has('photo-cols-3')"))
        self.assertFalse(self.ctx.eval("__classes.has('photo-cols-auto')"))
        self.assertEqual(self.ctx.eval("photoState.perRow"), 3)
        self.assertEqual(self.ctx.eval("__sel.value"), "3")
        self.assertEqual(self.ctx.eval("__stored.photoGridCols"), "3")

        self.ctx.eval("__sel.value = '4'; onPhotoColsChange()")
        self.assertTrue(self.ctx.eval("__classes.has('photo-cols-4')"))
        self.assertFalse(self.ctx.eval("__classes.has('photo-cols-3')"))
        self.assertEqual(self.ctx.eval("photoState.perRow"), 4)
        self.assertEqual(self.ctx.eval("__stored.photoGridCols"), "4")

        self.ctx.eval("__sel.value = ''; onPhotoColsChange()")
        self.assertTrue(self.ctx.eval("__classes.has('photo-cols-auto')"))
        self.assertFalse(self.ctx.eval("__classes.has('photo-cols-4')"))
        self.assertEqual(self.ctx.eval("photoState.perRow"), 0)
        self.assertFalse(self.ctx.eval("Object.prototype.hasOwnProperty.call(__stored, 'photoGridCols')"))

    def test_unknown_value_falls_back_to_auto(self):
        self.ctx.eval("applyPhotoCols('7')")
        self.assertTrue(self.ctx.eval("__classes.has('photo-cols-auto')"))
        self.assertFalse(self.ctx.eval("__classes.has('photo-cols-7')"))
        self.assertEqual(self.ctx.eval("photoState.perRow"), 0)


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class TodayButtonJsTest(unittest.TestCase):
    def test_open_today_photos_passes_local_ymd(self):
        ctx = quickjs.Context()
        ctx.eval(_fn("formatYmd"))
        ctx.eval(_fn("openTodayPhotos"))
        ctx.eval("var __opened = []; function openDayPage(date) { __opened.push(date); }")
        ctx.eval("openTodayPhotos()")
        self.assertEqual(ctx.eval("__opened.length"), 1)
        date = ctx.eval("__opened[0]")
        self.assertRegex(date, r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn(date, ctx.eval("__opened[0]"))
        # 같은 순간의 로컬 날짜와 일치
        self.assertEqual(ctx.eval("__opened[0] === formatYmd(new Date())"), True)


# ---------------------------------------------------------------- 3. 서버 /api/photos/days


class PhotoDaysMonthApiTest(unittest.TestCase):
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
        return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

    def add_photo(self, day, taken_at=None, **kw):
        self._n += 1
        sha = hashlib.sha256(f"photo-month-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            taken = None if taken_at == "" else (taken_at if taken_at is not None else f"{day}T09:{self._n:02d}:00")
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, sharpness, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?, ?)",
                (sha, taken, kw.get("sharpness"), pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, f"{day[:4]}/{day[5:7]}/{day}_IMG_{pid}.JPG", f"{day}_IMG_{pid}.JPG"))
            if kw.get("hidden"):
                conn.execute("INSERT INTO photo_flags (sha256, hidden, updated_at) VALUES (?, 1, ?) "
                             "ON CONFLICT(sha256) DO UPDATE SET hidden=1", (sha, pix.now_iso()))
            conn.commit()
            return pid
        finally:
            conn.close()

    def call(self, path):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def days(self, query=""):
        resp = self.call(f"/api/photos/days{query}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def test_month_yyyy_mm_returns_only_that_month(self):
        for d in ("2026-11-30", "2026-12-01", "2026-12-22", "2027-01-02", "2025-12-25"):
            self.add_photo(d)
        data = self.days("?month=2026-12")
        self.assertEqual([x["date"] for x in data["days"]], ["2026-12-01", "2026-12-22"])
        self.assertEqual(data["total"], 2)
        # 연도 선택지는 달 필터와 무관하게 전체 해 목록 그대로
        self.assertEqual(data["years"], [2027, 2026, 2025])
        # year + month 함께
        both = self.days("?year=2026&month=2026-12")
        self.assertEqual([x["date"] for x in both["days"]], ["2026-12-01", "2026-12-22"])
        # 최신순 정렬도 유지
        desc = self.days("?month=2026-12&sort=taken_desc")
        self.assertEqual([x["date"] for x in desc["days"]], ["2026-12-22", "2026-12-01"])

    def test_month_mm_form_matches_grid_style_filter(self):
        for d in ("2026-11-30", "2026-12-01", "2025-12-25", "2026-01-05"):
            self.add_photo(d)
        data = self.days("?year=2026&month=12")
        self.assertEqual([x["date"] for x in data["days"]], ["2026-12-01"])
        # year 없이 month=MM 이면 모든 해의 그 달
        all_dec = self.days("?month=12")
        self.assertEqual([x["date"] for x in all_dec["days"]], ["2025-12-25", "2026-12-01"])

    def test_invalid_month_is_ignored_and_empty_month_returns_zero(self):
        for d in ("2026-11-30", "2026-12-01"):
            self.add_photo(d)
        for q in ("?month=", "?month=all", "?month=2026-13", "?month=abc"):
            data = self.days(q)
            self.assertEqual([x["date"] for x in data["days"]], ["2026-11-30", "2026-12-01"], q)
        empty = self.days("?month=2026-08")
        self.assertEqual(empty["days"], [])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["years"], [2026])

    def test_month_uses_photo_day_fallback_date(self):
        # 촬영일(taken_at)이 없어 파일 이름 날짜로 짐작한 사진도 그 달에 포함됩니다
        self.add_photo("2026-12-05", taken_at="")
        data = self.days("?month=2026-12")
        self.assertEqual([x["date"] for x in data["days"]], ["2026-12-05"])

    def test_hidden_photo_stays_hidden_in_month_filter(self):
        self.add_photo("2026-12-01")
        self.add_photo("2026-12-02", hidden=True)
        data = self.days("?month=2026-12")
        self.assertEqual([x["date"] for x in data["days"]], ["2026-12-01"])

    def test_grid_api_month_filter_unchanged(self):
        for d in ("2026-11-30", "2026-12-01", "2025-12-25"):
            self.add_photo(d)
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/photos?year=2026&month=12", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(len(data["items"]), 1)


@unittest.skipUnless(esprima is not None, "esprima 가 없어 구문 검사만 남기고 건너뜁니다")
class MainScriptSyntaxTest(unittest.TestCase):
    def test_main_script_passes_esprima(self):
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = JINJA_IN_JS.sub("null", m.group(1))
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
