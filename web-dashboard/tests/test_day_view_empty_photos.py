#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 일별 보기 — 사진이 없는 날의 날짜·빈 상태 안내 테스트.

1) 날짜 페이지(tab-day) '📷 그날의 사진'이 0장일 때
   - 썰렁한 한 줄 문구 대신 날짜(`12월 22일 (화)`)와 `이 날에는 사진이 없어요` 안내를
     담은 컴팩트 카드(.day-photo-empty)를 보여 줍니다.
   - 숨김 사진만 있는 날은 기존처럼 `숨김 사진 N장이 있습니다 — '숨김 보기'로 볼 수 있습니다.`
     안내를 같은 카드에 날짜와 함께 보여 줍니다.
   - 기존 `+ 글 링크 추가`·`전체` 선택 버튼·날짜 이동(전날/다음날) 배선은 그대로입니다.
2) 하루씩 보기(📅 하루씩, 일→토 7칸 그리드)의 사진 없는 요일 칸
   - 빈 회색 칸 대신 실제 날짜(`14일 (월)`)와 `사진 없음`을 표시하고,
     누르면 그 날짜의 하루 보기(openDayPage)로 이동합니다.
   - 7칸 정렬·주(週) 묶음은 그대로 유지되고, 모바일(390px)에서도 7칸에 맞게 글자를 줄입니다.
3) esprima 구문 검사 및 quickjs 동작 검증(있으면 실행).

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_day_view_empty_photos.py' -v
"""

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

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]

_MARK = re.search(r"// ---- 하루씩 보기:.*?// ---- 하루씩 보기 끝 ----", TEMPLATE, re.S)
PHOTO_DAYS_JS = _MARK.group(0) if _MARK else ""
JINJA_IN_JS = re.compile(r"\{\{.*?\}\}", re.S)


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


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _main_script():
    m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
    if m is None:
        raise AssertionError("대시보드 스크립트를 찾지 못했습니다")
    return m.group(1)


def _rule(css, selector):
    i = css.index(selector)
    start = css.index("{", i)
    end = css.index("}", start)
    return css[start + 1:end]


# ---------------------------------------------------------------- 1. CSS


class DayViewEmptyPhotosCssTest(unittest.TestCase):
    def setUp(self):
        self.desktop = STYLE[:STYLE.index("@media (max-width: 768px) {")]
        self.mobile768 = _media_block(STYLE, "@media (max-width: 768px) {")
        self.mobile600 = _media_block(STYLE, "@media (max-width: 600px) {")

    def test_day_page_empty_card_is_compact_and_themed(self):
        rule = _rule(self.desktop, ".day-photo-empty {")
        self.assertIn("grid-column: 1 / -1;", rule)
        self.assertIn("display: flex;", rule)
        self.assertIn("align-items: center;", rule)
        self.assertIn("border: 1px dashed #cbd5e1;", rule)
        self.assertIn("border-radius: 10px;", rule)
        self.assertIn("background: #f8fafc;", rule)
        # 날짜가 가장 눈에 띄고, 안내는 보조 색
        date_rule = _rule(self.desktop, ".day-photo-empty-date {")
        self.assertIn("font-weight: 700;", date_rule)
        self.assertIn("color: #1e293b;", date_rule)
        msg_rule = _rule(self.desktop, ".day-photo-empty-msg {")
        self.assertIn("color: #64748b;", msg_rule)
        self.assertIn(".day-photo-empty-icon {", self.desktop)

    def test_day_page_empty_card_is_compact_on_mobile(self):
        self.assertIn(".photo-day-section .day-photo-empty { margin: 0 12px; padding: 10px 12px; gap: 8px; }", self.mobile768)
        self.assertIn(".day-photo-empty-date { font-size: 14px; }", self.mobile768)
        self.assertIn(".day-photo-empty-msg { font-size: 12px; }", self.mobile768)

    def test_days_grid_empty_slot_shows_date_and_no_photo_label(self):
        rule = _rule(self.desktop, ".photo-day-empty {")
        # 기존 첫 속성(aspect-ratio: 1;)은 그대로 — 칸 크기는 다른 날 칸과 같습니다
        self.assertTrue(rule.strip().startswith("aspect-ratio: 1;"))
        self.assertIn("border: 1px dashed #e2e8f0;", rule)
        self.assertIn("cursor: pointer;", rule)
        self.assertIn("display: flex;", rule)
        self.assertIn("align-items: center;", rule)
        self.assertIn("justify-content: center;", rule)
        self.assertIn(".photo-day-empty:hover {", self.desktop)
        date_rule = _rule(self.desktop, ".photo-day-empty-date {")
        self.assertIn("font-weight: 700;", date_rule)
        self.assertIn(".photo-day-empty-date.sun { color: #dc2626; }", self.desktop)
        self.assertIn(".photo-day-empty-date.sat { color: #2563eb; }", self.desktop)
        self.assertIn(".photo-day-empty-msg {", self.desktop)

    def test_days_grid_empty_slot_stays_compact_in_narrow_screen(self):
        self.assertIn(".photo-day-empty { padding: 1px; gap: 1px; }", self.mobile600)
        self.assertIn(".photo-day-empty-date { font-size: 10px; }", self.mobile600)
        self.assertIn(".photo-day-empty-msg { font-size: 8px; letter-spacing: -0.3px; white-space: nowrap; }", self.mobile600)
        self.assertIn(".photo-day-wd { display: none; }", self.mobile600)
        self.assertIn(".photo-day-cell, .photo-day-empty { border-radius: 6px; }", self.mobile600)


# ---------------------------------------------------------------- 2. 템플릿·JS 계약


class DayViewEmptyPhotosTemplateTest(unittest.TestCase):
    def test_day_photo_section_keeps_existing_controls(self):
        start = TEMPLATE.index('id="dayPhotoSection"')
        end = TEMPLATE.index("</section>", start)
        section = TEMPLATE[start:end]
        for needle in ('id="dayPhotoCount"', 'id="dayPhotoSelectAllBtn"', "toggleDayPhotosSelection()",
                       'aria-pressed="false">전체</button>', 'id="dayPhotos"', 'id="dayPhotoMore"'):
            self.assertIn(needle, section)
        tab_start = TEMPLATE.index('id="tab-day"')
        tab = TEMPLATE[tab_start:TEMPLATE.index("</section>", tab_start)]
        for needle in ('id="dayLinkAddToggle"', "+ 글 링크 추가", "onclick=\"moveDay(-1)\"", "onclick=\"moveDay(1)\"",
                       'id="dayTitle"', 'id="dayPicker"', 'id="dayNote"', 'id="daySummary"', 'id="dayPosts"'):
            self.assertIn(needle, tab)

    def test_render_day_photos_uses_empty_card_instead_of_plain_line(self):
        fn = _fn("renderDayPhotos")
        self.assertIn("dayPhotoEmptyHtml(date, hiddenN)", fn)
        self.assertNotIn("이 날 찍은 사진이 없습니다", fn)
        self.assertNotIn('<p class="day-note-empty" style="grid-column:1/-1;">${emptyText}</p>', fn)
        # 사진이 있을 때는 기존처럼 그리드에 붙입니다
        self.assertIn("grid.insertAdjacentHTML('beforeend', data.items.map((it) => photoCell(it)).join(''));", fn)

    def test_day_photo_empty_html_shows_date_and_message(self):
        fn = _fn("dayPhotoEmptyHtml")
        self.assertIn('role="status"', fn)
        self.assertIn("day-photo-empty-date", fn)
        self.assertIn("photoDayLabelKorean(date)", fn)
        self.assertIn("이 날에는 사진이 없어요", fn)
        self.assertIn("숨김 사진 ${hiddenN.toLocaleString()}장이 있습니다 — '숨김 보기'로 볼 수 있습니다.", fn)
        label = _fn("photoDayLabelKorean")
        self.assertIn("${d.getMonth() + 1}월 ${d.getDate()}일 (${WEEKDAYS[d.getDay()]})", label)

    def test_days_grid_empty_slot_renders_date_and_opens_day_page(self):
        block = PHOTO_DAYS_JS
        self.assertTrue(block, "하루씩 보기 JS 블록을 찾지 못했습니다")
        self.assertIn("cells += d ? photoDayCell(d, wd) : photoDayEmptyCell(weekStart, wd);", block)
        self.assertNotIn('aria-hidden="true"></div>\';\n    }', block)
        cell = _fn("photoDayEmptyCell")
        self.assertIn('class="photo-day-empty"', cell)
        self.assertIn("onclick=\"openDayPage('${date}')\"", cell)
        self.assertIn("${date} · 사진 없음", cell)
        self.assertIn("사진 없음</span></div>", cell)
        self.assertIn("photo-day-empty-date", cell)
        self.assertIn("photo-day-wd", cell)
        self.assertIn("photoDayDateAt(weekStart, wd)", cell)
        date_at = _fn("photoDayDateAt")
        self.assertIn("d.setDate(d.getDate() + wd);", date_at)

    def test_main_script_passes_esprima(self):
        if esprima is None:
            self.skipTest("esprima 없음")
        js = JINJA_IN_JS.sub("null", _main_script())
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    @unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
    def test_photo_days_js_passes_esprima(self):
        if esprima is None:
            self.skipTest("esprima 없음")
        esprima.parseScript(PHOTO_DAYS_JS)


# ---------------------------------------------------------------- 3. quickjs 동작


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class DayViewEmptyPhotosJsTest(unittest.TestCase):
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
const photoState = { dayPending: null, dayLastMonth: null, dayYear: '', dayLinkDates: new Set() };
var dayState = { date: '2026-12-22', showHidden: false, dayHidden: null, photoPage: 1, photoLoading: null };
function photoImgUrl(cover) { return `/img/${cover}`; }
function photoIsAnimatedGif() { return false; }
function photoGifPreviewAttrs() { return ''; }
const document = { getElementById(id) { return id === 'photoDays' ? __box : null; } };
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.HARNESS + "\n" + PHOTO_DAYS_JS + "\n" + _fn("photoDayLabelKorean") + "\n" + _fn("dayPhotoEmptyHtml"))

    def test_korean_day_label_matches_day_page_title_format(self):
        self.assertEqual(self.ctx.eval("photoDayLabelKorean('2026-12-22')"), "12월 22일 (화)")
        self.assertEqual(self.ctx.eval("photoDayLabelKorean('2026-12-14')"), "12월 14일 (월)")
        self.assertEqual(self.ctx.eval("photoDayLabelKorean('2026-01-01')"), "1월 1일 (목)")
        self.assertEqual(self.ctx.eval("photoDayLabelKorean('not-a-date')"), "not-a-date")

    def test_empty_day_photo_card_contains_date_and_message(self):
        html = self.ctx.eval("dayPhotoEmptyHtml('2026-12-22', 0)")
        self.assertIn('class="day-photo-empty"', html)
        self.assertIn('role="status"', html)
        self.assertIn('data-date="2026-12-22"', html)
        self.assertIn('<span class="day-photo-empty-date">12월 22일 (화)</span>', html)
        self.assertIn('<span class="day-photo-empty-msg">이 날에는 사진이 없어요</span>', html)
        self.assertIn("📷", html)

    def test_hidden_only_day_keeps_hidden_message_with_date(self):
        html = self.ctx.eval("dayState.showHidden = false; dayPhotoEmptyHtml('2026-12-22', 3)")
        self.assertIn("12월 22일 (화)", html)
        self.assertIn("숨김 사진 3장이 있습니다 — '숨김 보기'로 볼 수 있습니다.", html)
        self.assertNotIn("이 날에는 사진이 없어요", html)
        # 숨김 보기를 켠 상태에서도 0장이면 일반 빈 안내를 보여 줍니다
        shown = self.ctx.eval("dayState.showHidden = true; dayPhotoEmptyHtml('2026-12-22', 3)")
        self.assertIn("이 날에는 사진이 없어요", shown)
        self.ctx.eval("dayState.showHidden = false")

    def test_empty_slot_date_math_and_markup(self):
        self.assertEqual(self.ctx.eval("photoDayDateAt('2026-12-13', 1)"), "2026-12-14")
        self.assertEqual(self.ctx.eval("photoDayDateAt('2026-12-27', 6)"), "2027-01-02")
        html = self.ctx.eval("photoDayEmptyCell('2026-12-13', 1)")
        self.assertIn('class="photo-day-empty" onclick="openDayPage(\'2026-12-14\')"', html)
        self.assertIn('title="2026-12-14 · 사진 없음"', html)
        self.assertIn('data-date="2026-12-14"', html)
        self.assertIn("14일", html)
        self.assertIn("(월)", html)
        self.assertIn("사진 없음", html)
        self.assertNotIn('aria-hidden="true"', html)
        sun = self.ctx.eval("photoDayEmptyCell('2026-12-13', 0)")
        self.assertIn("photo-day-empty-date sun", sun)
        self.assertIn("13일", sun)
        sat = self.ctx.eval("photoDayEmptyCell('2026-12-13', 6)")
        self.assertIn("photo-day-empty-date sat", sat)
        self.assertIn("19일", sat)

    def test_week_block_fills_missing_weekdays_with_dated_empty_cells(self):
        self.ctx.eval("""
          const days = [{ date: '2026-12-16', count: 2, cover: 7, rotation: 0, video: false }];
          appendPhotoDays(days, true);
        """)
        html = self.ctx.eval("__box.html")
        empties = re.findall(r'<div class="photo-day-empty" onclick="openDayPage\(\'([0-9-]+)\'\)"', html)
        self.assertEqual(empties, ["2026-12-13", "2026-12-14", "2026-12-15", "2026-12-17", "2026-12-18", "2026-12-19"])
        self.assertEqual(html.count('<div class="photo-day-empty"'), 6)
        self.assertEqual(html.count('>사진 없음</span>'), 6)
        self.assertEqual(html.count('class="photo-day-cell"'), 1)
        # 실제 사진이 있는 날은 기존 그대로
        self.assertIn("openDayPage('2026-12-16')", html)
        # 빈 칸마다 날짜(일) 표시가 들어갑니다
        for d in ("13일", "14일", "15일", "17일", "18일", "19일"):
            self.assertIn(d, html)


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class RenderDayPhotosEmptyStateJsTest(unittest.TestCase):
    """renderDayPhotos(true) 를 가짜 fetch로 실행해 실제로 빈 상태 카드가 그려지는지 확인."""

    HARNESS = r"""
const __els = {
  dayPhotos: { innerHTML: '', insertAdjacentHTML(pos, h) { this.innerHTML += h; } },
  dayPhotoMore: { style: {} },
  dayPhotoCount: { textContent: '' },
  dayPhotoError: null
};
const document = { getElementById(id) { return __els[id] || null; } };
var dayState = { date: '2026-12-22', photoPage: 1, showHidden: false, dayHidden: null, photoLoading: null };
var photoState = { admin: true, items: {}, rot: {}, selected: new Set(), cursor: null, anchor: null };
function URLSearchParams(obj) { this._p = Object.assign({}, obj || {}); }
URLSearchParams.prototype.set = function (k, v) { this._p[k] = String(v); };
URLSearchParams.prototype.toString = function () {
  const self = this;
  return Object.keys(self._p).map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(self._p[k])).join('&');
};
function photoSensitiveOn() { return false; }
function clearPhotoSelection() {}
function photoCell(it) { return '<div class="photo-cell" data-id="' + it.id + '"></div>'; }
function observePhotoImpressions() {}
function placeFirstPhotoCursor() {}
function updateDayPhotoSelectAllBtn() {}
function isMoreBtnNear() { return false; }
var __response = { total: 0, items: [], page: 1, per_page: 120 };
async function fetch(url) { return __response; }
async function readApiJson(resp) { return resp; }
var __done = false;
var __error = null;
function __flush() { __done = false; __error = null; }
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        harness = self.HARNESS.replace(
            "var __done = false;",
            "const WEEKDAYS = ['일', '월', '화', '수', '목', '금', '토'];\nvar __done = false;")
        src = "\n".join([
            harness,
            _fn("photoDayLabelKorean"),
            _fn("dayPhotoEmptyHtml"),
            _fn("renderDayPhotos"),
        ])
        self.ctx.eval(src)

    def _run(self, script):
        self.ctx.eval("__flush(); " + script + ".then(function(){ __done = true; }, function(e){ __error = String(e); });")
        for _ in range(100):
            if not self.ctx.execute_pending_job():
                break
        self.assertIsNone(self.ctx.eval("__error"))
        self.assertTrue(self.ctx.eval("__done"))

    def test_zero_photos_renders_date_card(self):
        self._run("renderDayPhotos(true)")
        html = self.ctx.eval("__els.dayPhotos.innerHTML")
        self.assertIn('class="day-photo-empty"', html)
        self.assertIn("12월 22일 (화)", html)
        self.assertIn("이 날에는 사진이 없어요", html)
        self.assertNotIn("day-note-empty", html)
        self.assertEqual(self.ctx.eval("__els.dayPhotoMore.style.display"), "none")
        self.assertEqual(self.ctx.eval("__els.dayPhotoCount.textContent"), "")

    def test_hidden_only_day_renders_hidden_notice_with_date(self):
        self.ctx.eval("dayState.dayHidden = { hidden_count: 4 }; __els.dayPhotos.innerHTML = '';")
        self._run("renderDayPhotos(true)")
        html = self.ctx.eval("__els.dayPhotos.innerHTML")
        self.assertIn("12월 22일 (화)", html)
        self.assertIn("숨김 사진 4장이 있습니다", html)
        self.assertIn("'숨김 보기'로 볼 수 있습니다.", html)

    def test_photos_present_still_renders_grid_cells(self):
        self.ctx.eval("""
          __response = { total: 1, items: [{ id: 5, rotation: 0 }], page: 1, per_page: 120 };
          __els.dayPhotos.innerHTML = '';
        """)
        self._run("renderDayPhotos(true)")
        html = self.ctx.eval("__els.dayPhotos.innerHTML")
        self.assertIn('<div class="photo-cell" data-id="5"></div>', html)
        self.assertNotIn("day-photo-empty", html)
        self.assertEqual(self.ctx.eval("__els.dayPhotoCount.textContent"), "1장")


if __name__ == "__main__":
    unittest.main()
