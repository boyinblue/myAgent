#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖱 사진 커서(.cursor) 이동 · 모바일 커서 링 제거 · 날짜 페이지 '그날 전체 숨김' 버튼 정리 테스트

1) 커서 이동
   - 사진 상세보기를 열거나(openPhotoViewer) 닫을 때(closePhotoViewer), 이전·다음으로 넘어갈 때(stepPhotoViewer),
     손가락으로 다른 사진을 탭할 때(onPhotoClick) 키보드 커서(.cursor)가 지금 보는/누른 사진 칸으로 옮겨 갑니다.
   - 현재 화면 목록에 없는 사진을 열면 남아 있던 커서를 지웁니다 (엉뚱한 칸에 남지 않게).
2) 모바일/터치 커서 링
   - 데스크톱 `.photo-cell.cursor { box-shadow: 0 0 0 6px #0f172a; }` 는 유지.
   - `@media (hover: none)` 과 `@media (max-width: 768px)` 무경계(1px 간격) 그리드에서는 `box-shadow: none`.
   - 모바일 블록에서 커서 규칙이 `.photo-cell.selected` inset 파란 링보다 먼저 와서 선택 표시가 이깁니다.
3) 날짜 페이지 '🙈 그날 전체 숨김' 버튼
   - 옛 보라색 `.day-hidden-primary` / `.day-hidden-bar button` 규칙을 걷어 내고
     다른 날짜 페이지 버튼과 같은 컴팩트 필(`.day-btn`)을 씁니다 (숨김 보기·전체 숨김 해제 포함).

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_photo_cursor_move_and_day_hidden_ui.py' -v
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


def _extract_fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _extract_selection_block():
    start = TEMPLATE.index("  // ---- 사진 선택 ----")
    end = TEMPLATE.index("  // ---- 사진 메뉴 (오른쪽 클릭) ----")
    return TEMPLATE[start:end]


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


# ---------------------------------------------------------------- 1. 커서 CSS


class PhotoCursorShadowCssTest(unittest.TestCase):
    def test_desktop_cursor_ring_kept(self):
        desktop_css = STYLE[:STYLE.index("@media (max-width: 768px) {")]
        rule = ".photo-cell.cursor { box-shadow: 0 0 0 6px #0f172a; }"
        self.assertIn(rule, desktop_css)

    def test_touch_devices_hide_cursor_ring(self):
        self.assertIn("@media (hover: none) { .photo-cell.cursor { box-shadow: none; } }", STYLE)

    def test_mobile_edge_to_edge_grid_hides_cursor_ring_and_selection_wins(self):
        mobile = _media_block(STYLE, "@media (max-width: 768px) {")
        cursor_rule = ".photo-cell.cursor { box-shadow: none; }"
        selected_rule = ".photo-cell.selected { outline: none; box-shadow: inset 0 0 0 3px #2563eb; }"
        self.assertIn(cursor_rule, mobile)
        self.assertIn(selected_rule, mobile)
        # 커서 규칙이 선택 칸의 inset 파란 링보다 먼저 와서, 선택된 칸은 파란 링이 보입니다
        self.assertLess(mobile.index(cursor_rule), mobile.index(selected_rule))


# ---------------------------------------------------------------- 2. 커서 이동 (JS)


JS_HARNESS = r"""
var __touchDevice = false;
var __media = { '(hover: none), (pointer: coarse)': false };
function __mkClassList(init) {
  var s = new Set(init || []);
  return {
    add: function (c) { s.add(c); },
    remove: function (c) { s.delete(c); },
    contains: function (c) { return s.has(c); },
    toggle: function (c, force) {
      if (force === undefined) { if (s.has(c)) { s.delete(c); return false; } s.add(c); return true; }
      if (force) s.add(c); else s.delete(c);
      return !!force;
    }
  };
}
var __cells = [];
function __mkCell(id) {
  return {
    dataset: { id: String(id) },
    classList: __mkClassList(),
    closest: function (sel) {
      if (sel === '.photo-cell[data-id]' || sel === '.photo-cell') return this;
      return null;
    }
  };
}
var __activePanel = { querySelectorAll: function () { return __cells; } };
var __opened = [];
var __els = {
  photoSelBar: { classList: __mkClassList() },
  photoSelCount: { textContent: '' },
  photoSelAdmin: { style: { display: 'none' } },
  photoPickBtn: { textContent: '', classList: __mkClassList(), setAttribute: function () {}, title: '', style: {} },
  dayPhotoSelectAllBtn: { textContent: '', disabled: false, attrs: {}, setAttribute: function (k, v) { this.attrs[k] = String(v); } }
};
var document = {
  activeElement: null,
  body: { classList: __mkClassList() },
  querySelectorAll: function (sel) {
    if (sel === '.photo-cell[data-id]') return __cells;
    if (sel === '#dayPhotos .photo-cell[data-id]') return __cells;
    if (sel === '.photo-cell.cursor') return __cells.filter(function (c) { return c.classList.contains('cursor'); });
    return [];
  },
  querySelector: function (sel) {
    if (sel === '.tab-panel.active') return __activePanel;
    var m = sel.match(/^\.tab-panel\.active \.photo-cell\[data-id="(\d+)"\]$/);
    if (!m) return null;
    var found = null;
    __cells.forEach(function (c) { if (!found && c.dataset.id === m[1]) found = c; });
    return found;
  },
  getElementById: function (id) { return __els[id] || null; },
  addEventListener: function () {},
  elementFromPoint: function () { return null; }
};
var window = { matchMedia: function (q) { return { matches: __media[q] === true }; } };
var photoInput = { type: '', at: 0 };
var photoState = { selected: new Set(), cursor: null, anchor: null, selBase: new Set(), lastClickTouch: false, dragClickSuppress: 0, admin: false };
function trackPhotoClick(id) {}
function openPhotoViewer(id) { __opened.push(id); }

function __reset(ids) {
  __cells.length = 0;
  (ids || []).forEach(function (id) { __cells.push(__mkCell(id)); });
  photoState.selected = new Set();
  photoState.cursor = null;
  photoState.anchor = null;
  photoState.selBase = new Set();
  photoState.lastClickTouch = false;
  photoState.dragClickSuppress = 0;
  photoInput.type = '';
  photoInput.at = 0;
  __opened.length = 0;
  document.body.classList = __mkClassList();
  document.activeElement = null;
}
function __cursorIds() {
  return __cells.filter(function (c) { return c.classList.contains('cursor'); }).map(function (c) { return c.dataset.id; });
}
"""


class PhotoCursorMoveJsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js_functions = "\n".join([
            _extract_fn("photoNow"),
            _extract_fn("photoTouchCapable"),
            _extract_fn("photoInputIsTouch"),
            _extract_selection_block(),
            _extract_fn("updatePhotoSelBar"),
            _extract_fn("updateDayPhotoSelectAllBtn"),
            _extract_fn("toggleDayPhotosSelection"),
            _extract_fn("visiblePhotoCells"),
            _extract_fn("onPhotoClick"),
        ])

    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        self.ctx.eval(JS_HARNESS + "\n" + self.js_functions)

    def ev(self, code):
        return self.ctx.eval(code)

    def test_move_cursor_to_opened_photo(self):
        self.ev("__reset([11, 12, 13]); setPhotoCursor(__cells[0]);")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["11"]')
        self.ev("movePhotoCursorToId(12);")
        # 첫 번째 칸에 남아 있던 커서가 열어 본 12번 칸으로 옮겨 가고, 다른 칸에는 없습니다
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["12"]')
        self.assertEqual(self.ev("photoState.cursor === __cells[1]"), True)
        self.ev("movePhotoCursorToId(13);")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["13"]')

    def test_move_cursor_accepts_string_id(self):
        self.ev("__reset([11, 12]); movePhotoCursorToId('12');")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["12"]')

    def test_move_cursor_clears_when_photo_not_in_current_list(self):
        self.ev("__reset([11, 12]); setPhotoCursor(__cells[0]); movePhotoCursorToId(999);")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '[]')
        self.assertEqual(self.ev("photoState.cursor"), None)
        self.ev("setPhotoCursor(__cells[1]); movePhotoCursorToId(null);")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '[]')

    def test_touch_tap_moves_cursor_to_tapped_photo(self):
        self.ev("__reset([11, 12]); __media['(hover: none), (pointer: coarse)'] = true;")
        self.ev("setPhotoCursor(__cells[0]);")   # 목록을 열면 첫 사진에 커서가 있습니다
        self.ev("photoInput.type = 'touch'; photoInput.at = photoNow();")
        self.ev("onPhotoClick(12, __cells[1], { pointerType: 'touch', detail: 1 });")
        self.assertEqual(self.ev("__opened[0]"), 12)
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["12"]')
        # 탭은 선택(1장 선택 막대)을 만들지 않습니다
        self.assertEqual(self.ev("photoState.selected.size"), 0)

    def test_desktop_click_on_other_photo_moves_cursor(self):
        self.ev("__reset([11, 12]); __media['(hover: none), (pointer: coarse)'] = false;")
        self.ev("setPhotoCursor(__cells[0]);")
        self.ev("photoInput.type = 'mouse'; photoInput.at = photoNow();")
        self.ev("onPhotoClick(12, __cells[1], { pointerType: 'mouse', detail: 1 });")
        self.assertEqual(self.ev("JSON.stringify(__cursorIds())"), '["12"]')
        self.assertEqual(self.ev("photoState.selected.has(12)"), True)


class PhotoCursorWiringTest(unittest.TestCase):
    def test_viewer_open_close_and_step_move_cursor(self):
        open_fn = _extract_fn("openPhotoViewer")
        self.assertIn("movePhotoCursorToId(id);", open_fn)

        close_fn = _extract_fn("closePhotoViewer")
        self.assertIn("const lastViewed = photoState.viewerId;", close_fn)
        self.assertIn("if (lastViewed != null) movePhotoCursorToId(lastViewed);", close_fn)

        step_fn = _extract_fn("stepPhotoViewer")
        self.assertIn("openPhotoViewer(target);", step_fn)   # 이전·다음 이동도 openPhotoViewer 를 거쳐 커서가 따라갑니다

        move_fn = _extract_fn("movePhotoCursorToId")
        self.assertIn(".tab-panel.active .photo-cell[data-id=", move_fn)
        self.assertIn("setPhotoCursor(cell);", move_fn)

    def test_touch_click_branch_sets_cursor_on_tapped_cell(self):
        body = _extract_fn("onPhotoClick")
        self.assertIn("else if (touch) { setPhotoCursor(el); trackPhotoClick(id); openPhotoViewer(id); }", body)

    def test_main_script_still_parses(self):
        if esprima is None:
            self.skipTest("esprima 없음")
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


# ---------------------------------------------------------------- 3. 날짜 페이지 '그날 전체 숨김' 버튼


class DayHiddenBarCssTest(unittest.TestCase):
    def test_old_purple_button_rules_removed(self):
        self.assertNotIn("day-hidden-primary", TEMPLATE)
        self.assertNotIn(".day-hidden-bar button {", STYLE)
        self.assertNotIn(".day-hidden-bar button:hover", STYLE)

    def test_bar_and_shared_day_btn_remain(self):
        self.assertIn(".day-hidden-bar { display: flex;", STYLE)
        self.assertIn("#tab-day .day-btn {", STYLE)
        self.assertIn("border-radius: 999px;", STYLE[STYLE.index("#tab-day .day-btn {"):])


class DayHiddenBarButtonsJsTest(unittest.TestCase):
    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        self.ctx.eval(_extract_fn("renderDayHiddenControls"))
        self.ctx.eval("""
          var bar = { innerHTML: '', style: {} };
          var document = { getElementById: function (id) { return id === 'dayHiddenBar' ? bar : null; } };
          var photoState = { admin: true };
          var dayState = { date: '2026-12-23', showHidden: false };
        """)

    def test_whole_day_hide_button_uses_compact_day_btn(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 3, hidden_count: 0 }; renderDayHiddenControls();")
        html = self.ctx.eval("bar.innerHTML")
        self.assertIn("🙈 그날 전체 숨김", html)
        self.assertIn('class="day-btn" onclick="hideWholeDay()"', html)
        self.assertNotIn("day-hidden-primary", html)

    def test_hidden_count_buttons_also_use_compact_day_btn(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 3, hidden_count: 2 }; renderDayHiddenControls();")
        html = self.ctx.eval("bar.innerHTML")
        self.assertIn('class="day-btn" onclick="toggleDayHiddenView()"', html)
        self.assertIn('class="day-btn" onclick="unhideWholeDay()"', html)
        # 안내줄의 모든 버튼이 day-btn 을 씁니다
        self.assertEqual(html.count("<button"), html.count('class="day-btn"'))

    def test_viewing_only_branch_uses_compact_day_btn(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 0, hidden_count: 0 }; dayState.showHidden = true; renderDayHiddenControls();")
        html = self.ctx.eval("bar.innerHTML")
        self.assertIn('class="day-btn" onclick="toggleDayHiddenView()"', html)
        self.assertEqual(html.count("<button"), html.count('class="day-btn"'))


if __name__ == "__main__":
    unittest.main()
