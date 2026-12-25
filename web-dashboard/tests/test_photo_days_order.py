#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 하루씩 보기 — 일·월·화·수·목·금·토 달력 주(週) 정렬 테스트

- 하루씩 보기(/api/photos/days 그리드)는 맨 위에 일→토 7칸 요일 머리글을 두고,
  날짜를 일요일~토요일 주 단위로 묶어 항상 일(0)→토(6) 왼쪽→오른쪽 순서로 놓습니다.
- 기본 정렬은 오래된 날짜부터(taken_asc) — 1월이 맨 위, 아래로 스크롤할수록 최신(12월)입니다.
  정렬에서 '최신 촬영순'(값 '' 또는 taken_desc)을 명시적으로 고른 때만 최신 주가 위(taken_desc)이고,
  어느 쪽이든 한 주 안의 순서는 일→토 그대로입니다.
- 하루씩 보기에 들어가면 정렬 드롭다운을 '오래된 촬영순'(taken_asc)으로 바꾸고,
  나올 때는 원래 정렬로 되돌려 일반 사진 목록의 기본 정렬(최신 촬영순)은 그대로입니다.
- 사진이 없는 요일은 .photo-day-empty 칸에 날짜와 '사진 없음'을 표시해 채우고, 모든 사진이
  요일 머리글 아래 실제 요일 칸에 정확히 놓입니다.
- 페이지가 주 중간에서 끊겨도 열린 주(is-open)를 다음 페이지와 이어 붙여 정렬이 깨지지 않습니다.
- 좁은 화면(max-width: 600px)에서도 7칸(일~토)을 유지합니다.
- JS 구문 검사는 esprima 로, 실제 주 묶음·빈 칸 배치는 quickjs 가 있으면 그 JS 를 그대로 실행해 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import datetime as dt
import hashlib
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

import esprima  # noqa: E402

try:   # 있으면 실제 JS 를 실행해 동작까지 확인합니다 (없으면 건너뜀)
    import quickjs  # noqa: E402
except Exception:   # pragma: no cover - 환경에 따라 없을 수 있음
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"]

_MARK = re.search(r"// ---- 하루씩 보기:.*?// ---- 하루씩 보기 끝 ----", TEMPLATE, re.S)
PHOTO_DAYS_JS = _MARK.group(0) if _MARK else ""

JINJA_IN_JS = re.compile(r"\{\{.*?\}\}", re.S)


def _photo_days_branch():
    m = re.search(r"\} else if \(photoState\.mode === 'days'\) \{.*?appendPhotoDays\(data\.days, !hasMore\);\n      \}",
                  TEMPLATE, re.S)
    return m.group(0) if m else ""


def _main_script():
    m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
    return m.group(1) if m else ""


def _sunday_index(date_str):
    """일=0 … 토=6 (파이썬 weekday() 는 월=0 … 일=6)."""
    return (dt.date.fromisoformat(date_str).weekday() + 1) % 7


def _parse_week_blocks(html):
    """appendPhotoDays 가 만든 HTML 에서 주 블록별 [일..토 7칸] 을 꺼냅니다.
    칸은 날짜 문자열 또는 None(빈 칸)."""
    chunks = html.split('<div class="photo-days-week-block')[1:]
    out = []
    for chunk in chunks:
        week_m = re.search(r'data-week="([^"]+)"', chunk)
        open_m = re.match(r'([^"]*)"', chunk)
        week_body = chunk.split('<div class="photo-days-week">', 1)[-1]
        toks = re.findall(
            r'<div class="photo-day-empty"|<div class="photo-day-cell" onclick="openDayPage\(\'([^\']+)\'\)"',
            week_body)
        month_m = re.search(r'photo-days-month">([^<]+)<', chunk)
        out.append({
            "week": week_m.group(1) if week_m else None,
            "open": bool(open_m and "is-open" in open_m.group(1)),
            "month": month_m.group(1) if month_m else None,
            "slots": [t if t else None for t in toks],
        })
    return out


class PhotoDaysTemplateTest(unittest.TestCase):
    """dashboard.html 배선·CSS·구문 계약."""

    def test_weekday_header_is_sunday_to_saturday(self):
        self.assertIn(PHOTO_DAYS_JS, TEMPLATE)
        self.assertIn("const WEEKDAYS = ['일', '월', '화', '수', '목', '금', '토'];", TEMPLATE)
        head_fn = re.search(r"function photoDaysHeadHtml\(\) \{.*?\n  \}", PHOTO_DAYS_JS, re.S)
        self.assertIsNotNone(head_fn, "photoDaysHeadHtml 함수를 찾지 못했습니다")
        body = head_fn.group(0)
        self.assertIn("photo-days-head", body)
        self.assertIn("photo-days-weekday", body)
        self.assertIn("i === 0 ? ' sun' : i === 6 ? ' sat' : ''", body)
        # 그리기 진입점(reset)이 요일 머리글을 먼저 놓고 #photoDays 를 만듭니다
        branch = _photo_days_branch()
        self.assertIn("${photoDaysHeadHtml()}<div class=\"photo-days\" id=\"photoDays\"></div>", branch)
        # 머리글은 위에 고정되고 7칸 그리드입니다
        self.assertRegex(TEMPLATE, r"\.photo-days-head \{ position: sticky; top: 0;.*?grid-template-columns: repeat\(7, minmax\(0, 1fr\)\)")
        self.assertIn(".photo-days-weekday.sun { color: #dc2626; }", TEMPLATE)
        self.assertIn(".photo-days-weekday.sat { color: #2563eb; }", TEMPLATE)
        # 다크 모드에서도 일·토 색이 보이도록 테마 오버라이드가 있습니다
        self.assertIn('[data-theme="dark"] .photo-days-weekday.sun', (WEB_DASHBOARD_DIR / "static" / "theme.css").read_text(encoding="utf-8"))

    def test_mobile_keeps_seven_weekday_columns(self):
        # 예전 모바일 4칸 규칙은 요일 정렬을 깨므로 없어야 합니다
        self.assertNotIn("@media (max-width: 640px) { .photo-days { grid-template-columns: repeat(4", TEMPLATE)
        self.assertNotRegex(TEMPLATE, r"\.photo-days\s*\{[^}]*repeat\(4")
        mobile = re.search(r"@media \(max-width: 600px\) \{\n(.*?)\n    \}", TEMPLATE, re.S)
        self.assertIsNotNone(mobile, "max-width: 600px 모바일 규칙을 찾지 못했습니다")
        self.assertIn(".photo-days-head, .photo-days-week { gap: 3px; }", mobile.group(1))
        self.assertIn(".photo-day-wd { display: none; }", mobile.group(1))
        self.assertNotIn("repeat(4", mobile.group(1))

    def test_week_block_always_sunday_to_saturday_with_empty_slots(self):
        self.assertIn("for (let wd = 0; wd < 7; wd++) {", PHOTO_DAYS_JS)
        self.assertIn("byWeekday.set(photoDayWeekday(d.date), d)", PHOTO_DAYS_JS)
        self.assertIn("byWeekday.get(wd)", PHOTO_DAYS_JS)
        self.assertIn("photoDayEmptyCell(weekStart, wd)", PHOTO_DAYS_JS)
        self.assertIn('class="photo-day-empty" onclick="openDayPage(', PHOTO_DAYS_JS)
        self.assertIn("사진 없음", PHOTO_DAYS_JS)
        self.assertIn(".photo-day-empty { aspect-ratio: 1;", TEMPLATE)
        # 한 주 안에서 날짜 순서를 다시 정렬하지 않고 요일 칸 번호로만 배치합니다
        self.assertNotIn(".sort(", PHOTO_DAYS_JS)

    def test_days_request_honors_sort_and_carries_open_week_across_pages(self):
        branch = _photo_days_branch()
        self.assertIn("function photoDaysSort()", PHOTO_DAYS_JS)
        self.assertIn("const daySort = photoDaysSort();", branch)
        self.assertIn("sort: daySort", branch)
        self.assertIn("photoState.dayPending = null;", branch)
        self.assertIn("photoState.dayLastMonth = null;", branch)
        # hasMore 를 먼저 정한 뒤 마지막 페이지 여부를 넘겨 열린 주를 닫습니다
        self.assertLess(branch.index("hasMore = data.page * data.per_page < data.total;"),
                        branch.index("appendPhotoDays(data.days, !hasMore);"))
        # 페이지 이어 붙이기: 열린 주(is-open)를 빼고 다시 그려 같은 주를 이어 붙입니다
        self.assertIn("box.querySelector('.photo-days-week-block.is-open')", PHOTO_DAYS_JS)
        self.assertIn("openBlock.remove();", PHOTO_DAYS_JS)
        self.assertIn("photoState.dayPending", PHOTO_DAYS_JS)
        self.assertIn("if (isLast) {", PHOTO_DAYS_JS)
        # 주 경계 계산: 일요일 시작(빼기 getDay) · 달 머리글은 토요일(더하기 6) 기준
        self.assertIn("d.setDate(d.getDate() - d.getDay());", PHOTO_DAYS_JS)
        self.assertIn("d.setDate(d.getDate() + 6);", PHOTO_DAYS_JS)

    def test_years_select_is_wired_in_days_toolbar(self):
        branch = _photo_days_branch()
        self.assertIn('id="photoDaysYear"', branch)
        self.assertIn('onchange="onPhotoDaysYearChange(this.value)"', branch)
        self.assertIn("photoDaysYearOptionsHtml(data.years, dayYear)", branch)
        self.assertIn("const dayYear = /^\\d{4}$/.test(photoState.dayYear || '') ? photoState.dayYear : '';", branch)
        self.assertIn("if (dayYear) extra.year = dayYear;", branch)
        self.assertIn("photoDaysYearOptionsHtml", PHOTO_DAYS_JS)
        self.assertIn("photoState.dayYear = /^\\d{4}$/.test(value || '') ? value : '';", PHOTO_DAYS_JS)
        self.assertIn("function onPhotoDaysYearChange(value)", PHOTO_DAYS_JS)
        self.assertIn("reloadPhotos();", PHOTO_DAYS_JS)
        self.assertIn(".photo-days-toolbar", TEMPLATE)
        self.assertIn(".photo-days-year", TEMPLATE)
        # 연도 드롭다운은 하루씩 보기 상단 도구줄(요약 + 연도 선택)에 들어갑니다
        self.assertIn('<div class="photo-days-toolbar">', branch)
        self.assertIn('<label class="photo-days-year">연도 <select', branch)

    def test_days_mode_defaults_to_oldest_first_and_restores_sort_on_leave(self):
        # 하루씩 보기에 들어가면 정렬을 '오래된 촬영순'(taken_asc)으로 바꾸고, 나갈 때 원래대로 되돌립니다
        m = re.search(r"function setPhotoMode\(mode, keepSort = false\) \{.*?\n  \}", TEMPLATE, re.S)
        self.assertIsNotNone(m, "setPhotoMode 함수를 찾지 못했습니다")
        body = m.group(0)
        self.assertIn("photoState.sortBeforeDays = sortSel.value;", body)
        self.assertIn("sortSel.value = 'taken_asc';", body)
        self.assertIn("sortSel.value = photoState.sortBeforeDays;", body)
        self.assertIn("if (mode === 'days')", body)
        # 일반 사진 목록의 정렬 옵션(최신 촬영순 taken_desc · 기본 최근 업로드순)은 그대로 있고,
        # 필터 초기화는 하루씩 보기에서 오래된 촬영순, 일반 목록에서는 최근 업로드순으로 돌립니다
        self.assertIn('<option value="taken_desc">최신 촬영순</option>', TEMPLATE)
        self.assertIn('<option value="uploaded_desc" selected>', TEMPLATE)
        self.assertIn('<option value="taken_asc">오래된 촬영순</option>', TEMPLATE)
        self.assertIn("document.getElementById('photoSort').value = photoState.mode === 'days' ? 'taken_asc' : 'uploaded_desc';", TEMPLATE)

    def test_photo_days_js_syntax_passes_esprima(self):
        self.assertTrue(PHOTO_DAYS_JS, "하루씩 보기 JS 블록을 찾지 못했습니다")
        esprima.parseScript(PHOTO_DAYS_JS)   # 실패하면 예외
        branch = _photo_days_branch()
        self.assertTrue(branch)
        esprima.parseScript("async function _photoDaysBranch() {" + branch.replace("} else if", "if", 1) + "}")
        # 대시보드 본문 스크립트 전체도 구문이 맞는지 확인합니다
        # (esprima 4 는 ?. / ?? 를 몰라 구문 검사용으로만 바꿔 넣습니다)
        js = JINJA_IN_JS.sub("null", _main_script())
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class PhotoDaysWeekLayoutJsTest(unittest.TestCase):
    """실제 대시보드 JS(하루씩 보기 블록)를 실행해 주 묶음·빈 칸·페이지 이어붙이기를 확인합니다."""

    HARNESS = r"""
const __box = {
  html: '',
  insertAdjacentHTML(pos, h) { this.html += h; },
  querySelector(sel) {
    if (sel !== '.photo-days-week-block.is-open') return null;
    const marker = '<div class="photo-days-week-block is-open"';
    const i = this.html.lastIndexOf(marker);
    if (i < 0) return null;
    return { remove: () => { this.html = this.html.slice(0, i); } };
  }
};
const photoState = { dayPending: null, dayLastMonth: null, dayYear: '' };
const __sortEl = { value: '' };
let __reloaded = 0;
function reloadPhotos() { __reloaded += 1; }
function photoImgUrl(cover) { return `/img/${cover}`; }
function photoIsAnimatedGif() { return false; }
function photoGifPreviewAttrs() { return ''; }
const document = { getElementById(id) { return id === 'photoDays' ? __box : id === 'photoSort' ? __sortEl : null; } };
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.HARNESS + "\n" + PHOTO_DAYS_JS)

    def reset(self):
        self.ctx.eval("__box.html = ''; photoState.dayPending = null; photoState.dayLastMonth = null;")

    def append(self, dates, is_last):
        days = [{"date": d, "count": 1, "cover": 1, "rotation": 0, "video": False} for d in dates]
        self.ctx.eval(f"appendPhotoDays({json.dumps(days)}, {'true' if is_last else 'false'})")
        return self.ctx.eval("__box.html")

    def assert_slots_align(self, blocks):
        for b in blocks:
            self.assertEqual(len(b["slots"]), 7, f"{b['week']} 주는 일~토 7칸이어야 합니다: {b['slots']}")
            actual = [d for d in b["slots"] if d]
            self.assertEqual(actual, sorted(actual), f"{b['week']} 주 안 날짜가 일→토 순이 아닙니다: {actual}")
            for wd, d in enumerate(b["slots"]):
                if d:
                    self.assertEqual(wd, _sunday_index(d), f"{d} 는 {WEEKDAYS[_sunday_index(d)]}요일 칸({_sunday_index(d)})에 있어야 합니다")

    def test_header_renders_sunday_to_saturday(self):
        head = self.ctx.eval("photoDaysHeadHtml()")
        self.assertIn('class="photo-days-head"', head)
        labels = re.findall(r'class="photo-days-weekday[^"]*">([^<]+)</div>', head)
        self.assertEqual(labels, WEEKDAYS)
        self.assertIn('class="photo-days-weekday sun">일<', head)
        self.assertIn('class="photo-days-weekday sat">토<', head)

    def test_year_options_and_change_resets_reload(self):
        html = self.ctx.eval("photoDaysYearOptionsHtml([2026, 2025, 2024], '2025')")
        self.assertIn('<option value="">전체</option>', html)
        self.assertIn('<option value="2026">2026년</option>', html)
        self.assertIn('<option value="2025" selected>2025년</option>', html)
        self.assertIn('<option value="2024">2024년</option>', html)
        self.assertEqual(html.count(' selected'), 1)
        # 전체만 고르면 '전체' 하나
        self.assertEqual(self.ctx.eval("photoDaysYearOptionsHtml([], '')"), '<option value="">전체</option>')
        # 연도를 바꾸면 상태에 저장하고 1페이지부터 다시 불러옵니다
        self.ctx.eval("__reloaded = 0; photoState.dayYear = '2024'; onPhotoDaysYearChange('2025')")
        self.assertEqual(self.ctx.eval("photoState.dayYear"), "2025")
        self.assertEqual(self.ctx.eval("__reloaded"), 1)
        self.ctx.eval("onPhotoDaysYearChange('all')")
        self.assertEqual(self.ctx.eval("photoState.dayYear"), "")
        self.assertEqual(self.ctx.eval("__reloaded"), 2)

    def test_week_start_and_weekday_helpers(self):
        self.assertEqual(self.ctx.eval("photoDayWeekday('2026-12-13')"), 0)   # 일
        self.assertEqual(self.ctx.eval("photoDayWeekday('2026-12-16')"), 3)   # 수
        self.assertEqual(self.ctx.eval("photoDayWeekday('2026-12-19')"), 6)   # 토
        self.assertEqual(self.ctx.eval("photoDayWeekStart('2026-12-16')"), "2026-12-13")
        self.assertEqual(self.ctx.eval("photoDayWeekStart('2026-12-13')"), "2026-12-13")
        self.assertEqual(self.ctx.eval("photoDayWeekMonth('2026-11-29')"), "2026-12")   # 토요일(12/5) 기준

    def test_taken_desc_newest_week_first_but_columns_sunday_to_saturday(self):
        self.reset()
        desc = ["2026-12-19", "2026-12-17", "2026-12-15", "2026-12-13",
                "2026-12-12", "2026-12-08", "2026-12-06", "2026-11-29"]
        blocks = _parse_week_blocks(self.append(desc, True))
        self.assertEqual([b["week"] for b in blocks], ["2026-12-13", "2026-12-06", "2026-11-29"])
        self.assert_slots_align(blocks)
        self.assertEqual(blocks[0]["slots"], ["2026-12-13", None, "2026-12-15", None, "2026-12-17", None, "2026-12-19"])
        self.assertEqual(blocks[1]["slots"], ["2026-12-06", None, "2026-12-08", None, None, None, "2026-12-12"])
        self.assertEqual(blocks[2]["slots"], ["2026-11-29", None, None, None, None, None, None])
        # 11/29 주는 토요일이 12/5 이므로 12월 머리글 아래에 옵니다 (12월 머리글은 한 번)
        self.assertEqual([b["month"] for b in blocks], ["2026년 12월", None, None])

    def test_taken_asc_oldest_week_first_but_columns_sunday_to_saturday(self):
        self.reset()
        asc = ["2026-11-29", "2026-12-06", "2026-12-08", "2026-12-12",
               "2026-12-13", "2026-12-15", "2026-12-17", "2026-12-19"]
        blocks = _parse_week_blocks(self.append(asc, True))
        self.assertEqual([b["week"] for b in blocks], ["2026-11-29", "2026-12-06", "2026-12-13"])
        self.assert_slots_align(blocks)
        # 주의 순서만 오래된 주부터이고, 한 주 안은 여전히 일→토 왼쪽→오른쪽입니다
        self.assertEqual(blocks[0]["slots"], ["2026-11-29", None, None, None, None, None, None])
        self.assertEqual(blocks[1]["slots"], ["2026-12-06", None, "2026-12-08", None, None, None, "2026-12-12"])
        self.assertEqual(blocks[2]["slots"], ["2026-12-13", None, "2026-12-15", None, "2026-12-17", None, "2026-12-19"])
        self.assertEqual([b["month"] for b in blocks], ["2026년 12월", None, None])

    def test_days_sort_defaults_to_oldest_first_unless_newest_chosen(self):
        # 하루씩 보기에 들어가면 드롭다운이 taken_asc 로 맞춰집니다
        self.assertEqual(self.ctx.eval("__sortEl.value = 'taken_asc'; photoDaysSort()"), "taken_asc")
        # 정렬에서 '최신 촬영순'(빈 값) 또는 taken_desc 를 고르면 최신 주가 위로
        self.assertEqual(self.ctx.eval("__sortEl.value = ''; photoDaysSort()"), "taken_desc")
        self.assertEqual(self.ctx.eval("__sortEl.value = 'taken_desc'; photoDaysSort()"), "taken_desc")
        # 그 밖의 값(섞어서·선호순 등)은 하루씩 보기의 기본인 오래된 촬영순으로 돌아갑니다
        self.assertEqual(self.ctx.eval("__sortEl.value = 'random'; photoDaysSort()"), "taken_asc")

    def test_taken_asc_year_january_top_december_bottom(self):
        self.reset()
        asc = ["2026-01-05", "2026-02-10", "2026-06-15", "2026-12-19"]
        blocks = _parse_week_blocks(self.append(asc, True))
        self.assertEqual([b["week"] for b in blocks], sorted(b["week"] for b in blocks))
        self.assertEqual([b["month"] for b in blocks], ["2026년 1월", "2026년 2월", "2026년 6월", "2026년 12월"])
        self.assert_slots_align(blocks)

    def test_empty_slots_put_each_day_under_its_real_weekday(self):
        self.reset()
        # 수요일과 일요일만 있는 주
        blocks = _parse_week_blocks(self.append(["2026-12-16", "2026-12-13"], True))
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["slots"], ["2026-12-13", None, None, "2026-12-16", None, None, None])
        self.assert_slots_align(blocks)
        # 토요일 하루만 있는 주: 앞의 6칸은 빈 칸, 사진은 토요일 칸(6)
        self.reset()
        blocks = _parse_week_blocks(self.append(["2026-12-19"], True))
        self.assertEqual(blocks[0]["slots"], [None, None, None, None, None, None, "2026-12-19"])
        self.assert_slots_align(blocks)

    def test_month_header_changes_at_saturday_based_month(self):
        self.reset()
        # 11/29(일) 주는 토요일 12/5 → 12월, 11/22(일) 주는 토요일 11/28 → 11월
        blocks = _parse_week_blocks(self.append(["2026-11-29", "2026-11-22"], True))
        self.assertEqual([b["month"] for b in blocks], ["2026년 12월", "2026년 11월"])

    def test_pagination_across_week_boundary_keeps_alignment(self):
        self.reset()
        p1 = ["2026-12-19", "2026-12-17"]
        p2 = ["2026-12-15", "2026-12-13", "2026-12-12", "2026-12-08"]
        p3 = ["2026-12-06", "2026-11-29"]

        html1 = self.append(p1, False)
        blocks1 = _parse_week_blocks(html1)
        self.assertEqual(len(blocks1), 1)
        self.assertTrue(blocks1[0]["open"])
        self.assertEqual(blocks1[0]["slots"], [None, None, None, None, "2026-12-17", None, "2026-12-19"])
        self.assert_slots_align(blocks1)

        html2 = self.append(p2, False)
        blocks2 = _parse_week_blocks(html2)
        # 열린 주(12/13)가 중복되지 않고 완성되며, 새 열린 주(12/06)가 뒤에 붙습니다
        self.assertEqual([b["week"] for b in blocks2], ["2026-12-13", "2026-12-06"])
        self.assertEqual([b["open"] for b in blocks2], [False, True])
        self.assert_slots_align(blocks2)

        html3 = self.append(p3, True)
        blocks3 = _parse_week_blocks(html3)
        self.assertEqual([b["week"] for b in blocks3], ["2026-12-13", "2026-12-06", "2026-11-29"])
        self.assertEqual([b["open"] for b in blocks3], [False, False, False])
        self.assertEqual(html3.count('data-week="2026-12-13"'), 1)
        self.assertEqual(html3.count('data-week="2026-12-06"'), 1)
        self.assert_slots_align(blocks3)
        self.assertEqual(blocks3[0]["slots"], ["2026-12-13", None, "2026-12-15", None, "2026-12-17", None, "2026-12-19"])
        self.assertEqual(blocks3[1]["slots"], ["2026-12-06", None, "2026-12-08", None, None, None, "2026-12-12"])
        self.assertEqual(blocks3[2]["slots"], ["2026-11-29", None, None, None, None, None, None])

    def test_pagination_asc_across_week_boundary_keeps_alignment(self):
        self.reset()
        p1 = ["2026-11-29", "2026-12-06", "2026-12-08"]
        p2 = ["2026-12-12", "2026-12-13", "2026-12-15", "2026-12-17", "2026-12-19"]
        html1 = self.append(p1, False)
        blocks1 = _parse_week_blocks(html1)
        self.assertEqual([b["week"] for b in blocks1], ["2026-11-29", "2026-12-06"])
        self.assertTrue(blocks1[-1]["open"])
        self.assert_slots_align(blocks1)

        html2 = self.append(p2, True)
        blocks2 = _parse_week_blocks(html2)
        self.assertEqual([b["week"] for b in blocks2], ["2026-11-29", "2026-12-06", "2026-12-13"])
        self.assertFalse(any(b["open"] for b in blocks2))
        self.assertEqual(html2.count('data-week="2026-12-06"'), 1)
        self.assert_slots_align(blocks2)
        self.assertEqual(blocks2[2]["slots"], ["2026-12-13", None, "2026-12-15", None, "2026-12-17", None, "2026-12-19"])


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class PhotoDaysYearSyncJsTest(unittest.TestCase):
    """하루씩 보기 연도 선택과 상단 #photoYear 의 양방향 동기화 (1970년부터 나오던 버그 회귀 방지)."""

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def _days_url_fn_src(self):
        branch = _photo_days_branch()
        m = re.search(r"const dayYear = .*?const data = await readApiJson\(await fetch\(`/api/photos/days\?\$\{photoParams\(extra\)\}`\)\);",
                      branch, re.S)
        self.assertIsNotNone(m, "하루씩 보기 요청 조립 부분을 찾지 못했습니다")
        chunk = m.group(0).replace(
            "const data = await readApiJson(await fetch(`/api/photos/days?${photoParams(extra)}`));",
            "return '/api/photos/days?' + photoParams(extra);")
        return "function __daysUrl() { const per = 70; const daySort = 'taken_asc'; " + chunk + " }"

    def _make_ctx(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function URLSearchParams() { this._p = []; }
          URLSearchParams.prototype.set = function (k, v) {
            for (var i = 0; i < this._p.length; i++) {
              if (this._p[i][0] === k) { this._p[i][1] = String(v); return; }
            }
            this._p.push([k, String(v)]);
          };
          URLSearchParams.prototype.toString = function () {
            return this._p.map(function (e) {
              return encodeURIComponent(e[0]) + '=' + encodeURIComponent(e[1]);
            }).join('&');
          };
          var __els = {
            photoYear: { value: '', options: [{ value: '' }, { value: '2026' }, { value: '2025' }] },
            photoMonth: { value: '', disabled: false },
            photoSort: { value: 'random' },
            photoDaysYear: { value: '', options: [{ value: '' }, { value: '2026' }, { value: '2025' }] },
          };
          var photoState = { mode: 'days', dayYear: '', page: 1, admin: false, showSensitive: false, seed: 1,
                             dir: null, dayPending: null, dayLastMonth: null };
          var __reloaded = 0;
          function reloadPhotos() { __reloaded += 1; }
          function photoSensitiveOn() { return false; }
          function fillSelect(id, items, fmt) {
            if (!__els[id]) __els[id] = { value: '', disabled: false };
            __els[id].value = items.length ? items[0].value : '';
          }
          var document = {
            getElementById: function (id) { return __els[id] || null; },
            querySelectorAll: function () { return []; },
          };
        """)
        return ctx

    def test_top_photo_year_2026_is_sent_as_year_in_days_request(self):
        ctx = self._make_ctx()
        ctx.eval(self._fn("onPhotoYearChange"))
        ctx.eval(self._fn("photoParams"))
        ctx.eval(self._days_url_fn_src())
        # 상단 필터 바의 연도(#photoYear)에서 2026을 고른 뒤 (days 모드)
        ctx.eval("__els.photoYear.value = '2026'; onPhotoYearChange(false);")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2026")
        url = ctx.eval("__daysUrl()")
        self.assertRegex(url, r"(?:^|&)year=2026(?:&|$)", url)
        self.assertIn("sort=taken_asc", url)
        # onPhotoYearChange 를 거치지 않고 photoState.dayYear 가 '' 여도 #photoYear 4자리 값이 fallback 으로 실립니다
        ctx.eval("photoState.dayYear = ''; __els.photoYear.value = '2026';")
        url2 = ctx.eval("__daysUrl()")
        self.assertRegex(url2, r"(?:^|&)year=2026(?:&|$)", url2)
        self.assertEqual(ctx.eval("photoState.dayYear"), "2026")
        # 모든 연도('')를 고르면 year 가 빠집니다
        ctx.eval("__els.photoYear.value = ''; onPhotoYearChange(false);")
        self.assertEqual(ctx.eval("photoState.dayYear"), "")
        url3 = ctx.eval("__daysUrl()")
        self.assertNotRegex(url3, r"(?:^|&)year=")

    def test_on_photo_days_year_change_syncs_top_photo_year(self):
        ctx = self._make_ctx()
        ctx.eval(PHOTO_DAYS_JS)
        ctx.eval("__els.photoYear.value = ''; __reloaded = 0;")
        ctx.eval("onPhotoDaysYearChange('2026')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2026")
        self.assertEqual(ctx.eval("__els.photoYear.value"), "2026")
        self.assertEqual(ctx.eval("__reloaded"), 1)
        ctx.eval("onPhotoDaysYearChange('all')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "")
        self.assertEqual(ctx.eval("__els.photoYear.value"), "")
        # 상단에 그 연도 옵션이 없으면 기존 값을 그대로 둡니다
        ctx.eval("__els.photoYear.value = '2025'; onPhotoDaysYearChange('2019')")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2019")
        self.assertEqual(ctx.eval("__els.photoYear.value"), "2025")

    def test_reset_photo_filter_inputs_clears_day_year(self):
        ctx = self._make_ctx()
        ctx.eval("""
          var __resetIds = ['photoYear', 'photoMonth', 'photoCamera', 'photoFolder', 'photoQuery', 'photoFrom',
                            'photoTo', 'photoType', 'photoTag', 'photoHas', 'photoSort', 'photoLiked', 'photoDisliked',
                            'photoDaysYear'];
          __resetIds.forEach(function (id) {
            if (!__els[id]) __els[id] = { value: '', checked: false };
            if (id === 'photoLiked' || id === 'photoDisliked') __els[id].checked = true;
          });
          function renderDirChip() {}
          function renderTagChip() {}
        """)
        ctx.eval(self._fn("resetPhotoFilterInputs"))
        ctx.eval("photoState.mode = 'days'; photoState.dayYear = '2026'; __els.photoDaysYear.value = '2026'; __els.photoYear.value = '2026';")
        ctx.eval("resetPhotoFilterInputs()")
        self.assertEqual(ctx.eval("photoState.dayYear"), "")
        self.assertEqual(ctx.eval("__els.photoDaysYear.value"), "")
        self.assertEqual(ctx.eval("__els.photoYear.value"), "")
        self.assertEqual(ctx.eval("__els.photoSort.value"), "taken_asc")

    def test_set_photo_mode_days_picks_up_top_year(self):
        ctx = self._make_ctx()
        ctx.eval("""
          var PHOTO_MANAGE_MODES = [];
          function syncPhotoFiltersUI() {}
          function clearPhotoSelection() {}
          photoState.mode = 'all';
          __els.photoYear.value = '2026';
        """)
        ctx.eval(self._fn("setPhotoMode"))
        ctx.eval("setPhotoMode('days')")
        self.assertEqual(ctx.eval("photoState.mode"), "days")
        self.assertEqual(ctx.eval("photoState.dayYear"), "2026")
        self.assertEqual(ctx.eval("__els.photoSort.value"), "taken_asc")
        self.assertEqual(ctx.eval("__reloaded"), 1)


class PhotoDaysApiTest(unittest.TestCase):
    """/api/photos/days 의 정렬·페이지·대표사진 인물 우선·연도 선택을 실제 Flask 클라이언트로 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.skip_schema = False   # True 면 SCHEMA 를 다시 만들지 않은 원래 연결을 돌려줍니다 (없는 테이블 재현용)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _open(self):
        if not self.skip_schema:
            return pix.connect(self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn

    def _fresh_db(self):
        return self._open(), {"media": [], "db_path": self.db_path}

    def add_photo(self, day, **kw):
        """사진 한 장 추가. kw: sharpness, media_type, tags(iterable), tag_source, raw,
        liked, disliked, hidden, face(True 면 photo_faces 행 하나), taken_at."""
        self._n += 1
        sha = hashlib.sha256(f"photo-days-{self._n}".encode()).hexdigest()
        conn = self._open()
        try:
            taken_at = kw.get("taken_at") or f"{day}T09:{self._n:02d}:00"
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, sharpness, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', ?, ?, ?, ?)",
                (sha, kw.get("media_type", "image"), taken_at, kw.get("sharpness"), pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            for tag in kw.get("tags") or ():
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             (sha, tag.lower(), kw.get("tag_source", "ai")))
            if kw.get("raw") is not None:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, raw, analyzed_at) VALUES (?, 'm', '', ?, ?)",
                             (sha, kw["raw"], pix.now_iso()))
            if kw.get("liked") or kw.get("disliked") or kw.get("hidden"):
                conn.execute(
                    "INSERT INTO photo_flags (sha256, liked, disliked, hidden, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(sha256) DO UPDATE SET liked=excluded.liked, disliked=excluded.disliked, hidden=excluded.hidden",
                    (sha, 1 if kw.get("liked") else 0, 1 if kw.get("disliked") else 0,
                     1 if kw.get("hidden") else 0, pix.now_iso()))
            if kw.get("face"):
                now = pix.now_iso()
                conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, source, created_at, updated_at) "
                    "VALUES (?, 0, 0, 0.2, 0.2, 0.9, 'auto', ?, ?)", (sha, now, now))
            conn.commit()
            return pid
        finally:
            conn.close()

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def days(self, query=""):
        resp = self.call("get", f"/api/photos/days{query}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def test_taken_asc_default_and_taken_desc_order(self):
        dates = ["2026-11-29", "2026-12-01", "2026-12-06", "2026-12-13",
                 "2026-12-16", "2026-12-19", "2026-12-20"]
        for d in dates:
            self.add_photo(d)

        # sort 를 빼면 기본은 오래된 날짜부터(taken_asc)
        for query in ("", "?sort=taken_asc"):
            data = self.days(query)
            self.assertEqual([d["date"] for d in data["days"]], sorted(dates))
            self.assertEqual(data["total"], len(dates))

        # ?sort=taken_desc 를 명시하면 최신 날짜부터
        data = self.days("?sort=taken_desc")
        self.assertEqual([d["date"] for d in data["days"]], sorted(dates, reverse=True))

    def test_year_2026_returns_january_before_december(self):
        for d in ("2026-12-19", "2026-01-05", "2026-06-10", "2025-12-31"):
            self.add_photo(d)
        data = self.days("?year=2026")
        self.assertEqual([d["date"] for d in data["days"]], ["2026-01-05", "2026-06-10", "2026-12-19"])
        self.assertEqual(data["years"], [2026, 2025])
        desc = self.days("?year=2026&sort=taken_desc")
        self.assertEqual([d["date"] for d in desc["days"]], ["2026-12-19", "2026-06-10", "2026-01-05"])

    def test_pagination_pages_concatenate_in_order(self):
        dates = sorted({f"2026-12-{n:02d}" for n in (1, 2, 4, 5, 6, 8, 9, 11, 13, 14, 16, 19)})
        for d in dates:
            self.add_photo(d)
        for query, expected in (("", sorted(dates)), ("&sort=taken_asc", sorted(dates)),
                                ("&sort=taken_desc", sorted(dates, reverse=True))):
            page1 = self.days(f"?page=1&per_page=7{query}")
            page2 = self.days(f"?page=2&per_page=7{query}")
            self.assertEqual(page1["page"], 1)
            self.assertEqual(page2["page"], 2)
            combined = [d["date"] for d in page1["days"]] + [d["date"] for d in page2["days"]]
            self.assertEqual(combined, expected)
            self.assertEqual(len(set(combined)), len(dates))

    # ---- 대표 사진: 좋아요 → 인물 사진 → 사진(동영상보다) → 선명한 것 → 먼저 찍은 것 ----

    def test_person_tag_beats_sharper_non_person_as_cover(self):
        day = "2026-12-10"
        sharp_plain = self.add_photo(day, sharpness=900)
        person = self.add_photo(day, sharpness=100, tags=("인물",))
        data = self.days("?from={}&to={}".format(day, day))
        self.assertEqual(data["days"][0]["date"], day)
        self.assertEqual(data["days"][0]["cover"], person)
        self.assertNotEqual(data["days"][0]["cover"], sharp_plain)

    def test_person_ai_category_beats_non_person(self):
        day = "2026-12-11"
        self.add_photo(day, sharpness=900)
        person = self.add_photo(day, sharpness=50,
                                raw='{"caption":"가족이 웃고 있다","category":"풍경·인물","has_person":true}')
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], person)

    def test_photo_faces_row_beats_non_person(self):
        day = "2026-12-12"
        self.add_photo(day, sharpness=900)
        person = self.add_photo(day, sharpness=10, face=True)
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], person)

    def test_liked_non_person_stays_first_over_person(self):
        day = "2026-12-13"
        liked = self.add_photo(day, sharpness=10, liked=1)
        self.add_photo(day, sharpness=900, tags=("인물",))
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], liked)

    def test_disliked_photo_is_deprioritized(self):
        day = "2026-12-14"
        self.add_photo(day, sharpness=900, tags=("인물",), disliked=1)
        plain = self.add_photo(day, sharpness=10)
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], plain)

    def test_without_person_image_beats_video_and_sharper_wins(self):
        day = "2026-12-15"
        self.add_photo(day, sharpness=999, media_type="video")
        blurry = self.add_photo(day, sharpness=100)
        sharp = self.add_photo(day, sharpness=800)
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], sharp)
        self.assertNotEqual(data["days"][0]["cover"], blurry)

    def test_works_when_photo_faces_table_is_absent(self):
        self.skip_schema = True
        conn = self._open()
        conn.execute("DROP TABLE photo_faces")
        conn.commit()
        conn.close()

        day = "2026-12-16"
        self.add_photo(day, sharpness=900)
        person = self.add_photo(day, sharpness=10, tags=("가족",))
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["days"][0]["cover"], person)   # photo_faces 없이도 태그로 인물 사진을 고릅니다
        self.assertEqual(data["years"], [2026])

    def test_works_when_disliked_column_is_absent(self):
        self.skip_schema = True
        conn = self._open()
        conn.execute("ALTER TABLE photo_flags DROP COLUMN disliked")
        conn.commit()
        conn.close()

        day = "2026-12-17"
        a = self.add_photo(day, sharpness=100)
        b = self.add_photo(day, sharpness=500, tags=("인물",))
        data = self.days(f"?from={day}&to={day}")
        self.assertEqual(data["days"][0]["cover"], b)   # disliked 컬럼이 없어도 인물 사진 우선 정렬이 동작합니다
        self.assertNotEqual(data["days"][0]["cover"], a)

    # ---- 연도 선택 ----

    def test_year_filter_and_available_years(self):
        for d in ("2024-03-02", "2025-07-11", "2026-12-13", "2026-12-19"):
            self.add_photo(d)
        self.add_photo("2023-05-05", hidden=True)   # 숨김 사진은 어느 해에도 보이지 않아 연도 목록에서 빠집니다

        all_data = self.days()
        self.assertEqual(all_data["years"], [2026, 2025, 2024])
        self.assertEqual([d["date"] for d in all_data["days"]],
                         ["2024-03-02", "2025-07-11", "2026-12-13", "2026-12-19"])

        y2025 = self.days("?year=2025")
        self.assertEqual(y2025["years"], [2026, 2025, 2024])   # 선택 중에도 다른 해로 바꿀 수 있게 전체 목록
        self.assertEqual([d["date"] for d in y2025["days"]], ["2025-07-11"])
        self.assertEqual(y2025["total"], 1)

        # 빈 값 · all · 잘못된 값은 모든 해
        for q in ("?year=", "?year=all", "?year=abcd", "?year=202"):
            data = self.days(q)
            self.assertEqual([d["date"] for d in data["days"]],
                             ["2024-03-02", "2025-07-11", "2026-12-13", "2026-12-19"], q)
            self.assertEqual(data["years"], [2026, 2025, 2024], q)


if __name__ == "__main__":
    unittest.main()
