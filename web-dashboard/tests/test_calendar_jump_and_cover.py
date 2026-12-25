#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 달력 연·월 바로 이동(연도·월 드롭다운) + 달력 칸 대표 사진 세로 길이 확대 회귀 테스트

1) 달력 헤더의 연·월 바로 이동
   - '2026년 12월' 제목 자리에 연도 <select id="calendarYearSelect">(2000년 ~ 올해+1년)와
     월 <select id="calendarMonthSelect">(1~12월)가 있고, 바꾸면 jumpCalendarFromSelects() 가 그 달로 이동합니다.
   - 월간 보기: 고른 달을 바로 열고, 주간 보기: 고른 달 1일이 속한 주(그 달 첫 주)를 엽니다.
   - ← 이전 / 오늘 / 다음 → · 주간 보기 모두 드롭다운 선택값이 현재 연·월과 동기화됩니다.
   - 월간에서 주간으로 바꿀 때 보던 달과 기준일의 달이 다르면 그 달 1일이 속한 주로 맞춥니다.
2) 달력 칸 대표 사진(.calendar-day-cover) 세로 길이
   - 데스크톱: aspect-ratio 4/3 + min-height 100px (기존 56px 납작한 띠 → 넉넉하게), object-fit: cover,
     object-position: center 20% 로 얼굴 상단이 덜 잘리게.
   - 모바일(768px 이하): height 64px 로 과도하게 길어지지 않게 조정(기존 38px 보다는 큼).
   - 주간 보기도 같은 renderCalendarDayCell/클래스를 그대로 씁니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_calendar_jump_and_cover.py' -v
"""

import datetime
import json
import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>"):TEMPLATE.index("</style>")]


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _rule(css, selector, start=0):
    i = css.index(selector, start)
    start = css.index("{", i)
    end = css.index("}", start)
    return css[start + 1:end]


class CalendarJumpMarkupTest(unittest.TestCase):
    def header(self):
        return TEMPLATE[TEMPLATE.index('<div class="calendar-header">'):TEMPLATE.index('<div class="calendar-grid" id="calendarGrid">')]

    def test_header_has_year_and_month_selects_with_existing_nav(self):
        header = self.header()
        self.assertIn('id="calendarYearSelect"', header)
        self.assertIn('id="calendarMonthSelect"', header)
        self.assertIn('class="calendar-jump-select"', header)
        self.assertIn('onchange="jumpCalendarFromSelects()"', header)
        self.assertIn('role="group" aria-label="연·월 바로 이동"', header)
        self.assertIn('id="calendarTitle"', header)
        # 기존 이동 버튼은 그대로 남아 있습니다
        for label in ("← 이전", "오늘", "다음 →", "월간", "주간"):
            self.assertIn(label, header)

    def test_init_fills_year_and_month_options_on_startup(self):
        # 페이지 시작 시 initCalendarJumpSelects() 가 드롭다운 옵션을 채웁니다
        self.assertIn("initCalendarJumpSelects();", TEMPLATE)
        fn = _fn("initCalendarJumpSelects")
        self.assertIn("today.getFullYear() + 1", fn)
        self.assertIn("for (let m = 1; m <= 12; m++)", fn)
        self.assertIn("CALENDAR_MIN_YEAR", fn)
        self.assertIn("const CALENDAR_MIN_YEAR = 2000", TEMPLATE)

    def test_week_load_keeps_reference_anchor_date(self):
        # 주간 API 가 돌려준 week_start 로 기준일을 덮어쓰지 않아야 드롭다운이 고른 달에 머무릅니다
        load = _fn("loadCalendar")
        self.assertNotIn("weekReferenceDate = data.week_start", load)
        self.assertIn("renderMonthCalendar(data.year, data.month", load)
        self.assertIn("renderWeekCalendar(data.week_start, data.week_end", load)


class CalendarCoverSizeTest(unittest.TestCase):
    def test_desktop_cover_is_tall_with_face_friendly_crop(self):
        rule = _rule(STYLE, ".calendar-day-cover")
        m = re.search(r"min-height:\s*(\d+)px", rule)
        self.assertIsNotNone(m, rule)
        self.assertGreaterEqual(int(m.group(1)), 100)   # 최소 100px 이상
        self.assertIn("aspect-ratio: 4 / 3", rule)
        self.assertIn("object-fit: cover", rule)
        self.assertIn("object-position: center 20%", rule)
        self.assertNotIn("height: 56px", rule)          # 기존 56px 고정 높이에서 늘어났습니다

    def test_mobile_cover_stays_moderate(self):
        start = STYLE.index("@media (max-width: 768px)")
        rule = _rule(STYLE, ".calendar-day-cover", start)
        m = re.search(r"height:\s*(\d+)px", rule)
        self.assertIsNotNone(m, rule)
        height = int(m.group(1))
        self.assertGreater(height, 38)      # 기존 38px 보다 키웠습니다
        self.assertLessEqual(height, 80)    # 좁은 화면에서 과도하게 길어지지 않게
        # 데스크톱 min-height(100px) 가 모바일 높이를 덮지 않도록 함께 낮춥니다
        self.assertIn(f"min-height: {height}px", rule)

    def test_week_view_uses_same_cover_cell(self):
        week = TEMPLATE[TEMPLATE.index("function renderWeekCalendar(weekStart"):]
        week = week[:week.index("function renderCalendarDayCell(")]
        self.assertIn("renderCalendarDayCell", week)
        cell = TEMPLATE[TEMPLATE.index("function renderCalendarDayCell("):]
        cell = cell[:cell.index("// ---------------- 날짜 페이지 ----------------")]
        self.assertIn('class="calendar-day-cover"', cell)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class CalendarJumpScriptTest(unittest.TestCase):
    HARNESS_PRE = r"""
var __els = {};
function __el(id) {
  if (!__els[id]) {
    __els[id] = {
      id: id, value: '', innerHTML: '', textContent: '', options: [],
      classList: { toggle: function () {} },
      addEventListener: function () {}
    };
  }
  return __els[id];
}
var document = { getElementById: function (id) { return __el(id); } };
var today = new Date();
function __ymd(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
var calendarYear = today.getFullYear();
var calendarMonth = today.getMonth() + 1;
var calendarRange = 'month';
var weekReferenceDate = __ymd(today);
var selectedDate = '';
var calendarExtras = { photos: {}, notes: new Set(), links: new Set(), covers: {} };
var CALENDAR_MIN_YEAR = 2000;
function renderCalendarDayCell(label, dateKey, info) { return ''; }
var __loadCalls = [];
function __weekStart(ymd) {
  var d = new Date(ymd + 'T00:00:00');
  d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
  return __ymd(d);
}
function __addDays(ymd, n) {
  var d = new Date(ymd + 'T00:00:00');
  d.setDate(d.getDate() + n);
  return __ymd(d);
}
function loadCalendar() {
  __loadCalls.push({ year: calendarYear, month: calendarMonth, week: weekReferenceDate, range: calendarRange });
  if (calendarRange === 'month') {
    renderMonthCalendar(calendarYear, calendarMonth, {});
  } else {
    var ws = __weekStart(weekReferenceDate);
    renderWeekCalendar(ws, __addDays(ws, 6), []);
  }
}
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval("\n".join([
            self.HARNESS_PRE,
            _fn("formatYmd"),
            _fn("initCalendarJumpSelects"),
            _fn("syncCalendarJumpSelects"),
            _fn("jumpCalendarFromSelects"),
            _fn("switchCalendarRange"),
            _fn("moveCalendar"),
            _fn("goToCurrentPeriod"),
            _fn("renderMonthCalendar"),
            _fn("renderWeekCalendar"),
        ]))
        self.now = datetime.datetime.now()

    def test_init_fills_year_range_2000_to_next_year_and_months(self):
        self.ctx.eval("initCalendarJumpSelects();")
        years_html = self.ctx.eval("__el('calendarYearSelect').innerHTML")
        this_year = self.now.year
        self.assertIn('<option value="2000">2000년</option>', years_html)
        self.assertIn(f'<option value="{this_year}">{this_year}년</option>', years_html)
        self.assertIn(f'<option value="{this_year + 1}">{this_year + 1}년</option>', years_html)
        self.assertNotIn(f'<option value="{this_year + 2}">', years_html)
        self.assertNotIn('<option value="1999">', years_html)
        months_html = self.ctx.eval("__el('calendarMonthSelect').innerHTML")
        for m in range(1, 13):
            self.assertIn(f'<option value="{m}">{m}월</option>', months_html)
        # 처음 선택값은 오늘 날짜 기준 연·월
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), str(this_year))
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), str(self.now.month))

    def test_month_view_select_jumps_to_chosen_month(self):
        self.ctx.eval(
            "calendarRange = 'month'; __loadCalls = [];"
            "__el('calendarYearSelect').value = '2025'; __el('calendarMonthSelect').value = '2';"
            "jumpCalendarFromSelects();"
        )
        self.assertEqual(self.ctx.eval("calendarYear"), 2025)
        self.assertEqual(self.ctx.eval("calendarMonth"), 2)
        self.assertEqual(self.ctx.eval("weekReferenceDate"), "2025-02-01")
        calls = json.loads(self.ctx.eval("JSON.stringify(__loadCalls)"))
        self.assertEqual(calls[-1], {"year": 2025, "month": 2, "week": "2025-02-01", "range": "month"})
        # 렌더 뒤 선택값도 그 달로 동기화
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2025")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "2")

    def test_week_view_select_jumps_to_first_week_of_chosen_month(self):
        self.ctx.eval(
            "calendarRange = 'week'; __loadCalls = [];"
            "__el('calendarYearSelect').value = '2025'; __el('calendarMonthSelect').value = '2';"
            "jumpCalendarFromSelects();"
        )
        # 2025-02-01(토)이 속한 주: 2025-01-27(월) ~ 2025-02-02(일)
        self.assertEqual(self.ctx.eval("weekReferenceDate"), "2025-02-01")
        self.assertEqual(self.ctx.eval("__el('calendarTitle').textContent"), "2025-01-27 ~ 2025-02-02")
        # 드롭다운은 고른 달(2월)에 그대로 머무릅니다 (1월로 되돌아가지 않음)
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2025")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "2")

    def test_move_calendar_syncs_selects_across_year_boundary(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'month'; calendarYear = 2026; calendarMonth = 1;"
            "syncCalendarJumpSelects(calendarYear, calendarMonth); moveCalendar(-1);"
        )
        self.assertEqual(self.ctx.eval("calendarYear"), 2025)
        self.assertEqual(self.ctx.eval("calendarMonth"), 12)
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2025")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "12")
        self.ctx.eval("moveCalendar(1); moveCalendar(1);")
        self.assertEqual(self.ctx.eval("calendarYear"), 2026)
        self.assertEqual(self.ctx.eval("calendarMonth"), 2)
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "2")

    def test_go_to_current_period_resyncs_selects(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'month'; calendarYear = 2020; calendarMonth = 5;"
            "syncCalendarJumpSelects(calendarYear, calendarMonth); goToCurrentPeriod();"
        )
        self.assertEqual(self.ctx.eval("calendarYear"), self.now.year)
        self.assertEqual(self.ctx.eval("calendarMonth"), self.now.month)
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), str(self.now.year))
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), str(self.now.month))

    def test_move_calendar_week_syncs_month_when_week_crosses_month(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'week'; weekReferenceDate = '2025-02-22';"
            "moveCalendar(1);"
        )
        self.assertEqual(self.ctx.eval("weekReferenceDate"), "2025-03-01")
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2025")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "3")

    def test_switch_to_week_aligns_with_viewed_month_when_different(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'month'; calendarYear = 2025; calendarMonth = 2;"
            "weekReferenceDate = '2026-12-25'; switchCalendarRange('week');"
        )
        self.assertEqual(self.ctx.eval("calendarRange"), "week")
        self.assertEqual(self.ctx.eval("weekReferenceDate"), "2025-02-01")
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2025")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "2")

    def test_switch_to_week_keeps_week_reference_when_same_month(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'month'; calendarYear = 2026; calendarMonth = 12;"
            "weekReferenceDate = '2026-12-25'; switchCalendarRange('week');"
        )
        self.assertEqual(self.ctx.eval("weekReferenceDate"), "2026-12-25")

    def test_week_template_syncs_selects_from_reference_anchor(self):
        self.ctx.eval(
            "initCalendarJumpSelects(); calendarRange = 'week'; weekReferenceDate = '2026-02-01';"
            "__el('calendarYearSelect').value = '1999'; __el('calendarMonthSelect').value = '7';"
            "renderWeekCalendar('2026-01-26', '2026-02-01', []);"
        )
        self.assertEqual(self.ctx.eval("__el('calendarYearSelect').value"), "2026")
        self.assertEqual(self.ctx.eval("__el('calendarMonthSelect').value"), "2")
        self.assertEqual(self.ctx.eval("calendarYear"), 2026)
        self.assertEqual(self.ctx.eval("calendarMonth"), 2)


if __name__ == "__main__":
    unittest.main()
