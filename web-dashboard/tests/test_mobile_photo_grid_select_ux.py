#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📱 모바일 무경계(edge-to-edge) 사진 그리드 · 다중 선택 UX 테스트.

1) 모바일 CSS (@media max-width:768px)
   - 사진 셀 테두리·둥근 모서리·그림자 제거, 3열 gap 1px 풀블리드 그리드
   - 사진 탭 패널 좌우 여백 제거 + '그날의 사진' 섹션(.photo-day-section) 풀블리드
   - 선택된 사진: 안쪽 파란 링(inset box-shadow) + 반투명 오버레이 + 살짝 축소 + ✓ 배지
   - 데스크톱 스타일(150px auto-fill, gap 8px, radius 6px)은 그대로 유지
2) 선택 모드 토글('선택' ↔ '취소'), 선택 모드에서 탭 = 선택/해제, 드래그 스와이프(첫 칸 상태의 반대로 연속 선택/해제,
   가로 드래그만 가로채고 세로 이동은 스크롤에 맡김), 날짜별 전체/해제 버튼
3) 비관리자 HTML 격리(새 관리자 링크 검색 UI 는 관리자에게만) + esprima JS 구문 검사
4) Playwright 모바일 뷰포트(390×844)에서 실제 계산 스타일·탭·터치 드래그 선택 확인 (브라우저가 없으면 건너뜀)

실행: cd web-dashboard && python3 -m unittest tests.test_mobile_photo_grid_select_ux -v
"""

import os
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
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]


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


def _walk_css_rules(css, media_stack=()):
    """스타일시트를 재귀 순회해 (미디어 조건 튜플, 선택자, 선언부) 목록을 돌려줍니다.
    주석을 걷어내고 @media 블록은 안쪽으로 들어가며, 그 밖의 @ 규칙은 건너뜁니다."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules = []
    i, n, buf = 0, len(css), ""
    while i < n:
        ch = css[i]
        if ch == "{":
            prelude = buf.strip()
            buf = ""
            depth, j = 1, i + 1
            while j < n and depth:
                if css[j] == "{":
                    depth += 1
                elif css[j] == "}":
                    depth -= 1
                j += 1
            body = css[i + 1:j - 1]
            if prelude.startswith("@media"):
                rules.extend(_walk_css_rules(body, media_stack + (prelude,)))
            elif not prelude.startswith("@"):
                rules.append((media_stack, prelude, body))
            i = j
        elif ch == "}":
            i += 1
        else:
            buf += ch
            i += 1
    return rules


def _extract_fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _extract_selection_block():
    start = TEMPLATE.index("  // ---- 사진 선택 ----")
    end = TEMPLATE.index("  // ---- 사진 메뉴 (오른쪽 클릭) ----")
    return TEMPLATE[start:end]


# ---------------------------------------------------------------- 1. CSS


class MobilePhotoGridCssTest(unittest.TestCase):
    def setUp(self):
        self.mobile = _media_block(STYLE, "@media (max-width: 768px) {")

    def test_edge_to_edge_grid_rules_in_mobile_media(self):
        m = self.mobile
        # 사진 탭 패널 좌우 여백 제거(그리드가 컨테이너 끝까지 붙음)
        self.assertIn("#tab-photos .photo-panel { padding: 8px 0 24px; }", m)
        # 3열 · 셀 간격 1px
        self.assertIn(".photo-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1px; }", m)
        # 테두리·둥근 모서리·그림자 제거
        self.assertIn(".photo-cell { border: none; border-radius: 0; box-shadow: none; }", m)
        # 홈 대시보드 'N년 전 오늘' 카드 그리드는 기존 간격 유지
        self.assertIn(".photo-grid.home-photos { gap: 4px; }", m)
        # 날짜 페이지 그날의 사진 섹션 풀블리드
        self.assertIn(".photo-day-section { margin-left: -10px; margin-right: -10px; padding-left: 0; padding-right: 0; border-left: 0; border-right: 0; border-radius: 0; }", m)
        # 선택 시각 피드백(테두리 없는 그리드에서도 선명)：inset 링 + 오버레이 + 축소
        self.assertIn(".photo-cell.selected { outline: none; box-shadow: inset 0 0 0 3px #2563eb; }", m)
        self.assertIn(".photo-cell.selected::after { content: ''; position: absolute; inset: 0; background: rgba(37, 99, 235, 0.18); pointer-events: none; z-index: 1; border-radius: inherit; }", m)
        self.assertIn(".photo-cell.selected img { transform: scale(0.9); border-radius: 0; transition: transform 0.1s; opacity: 0.86; }", m)
        # 예전 4px 간격 규칙은 사라짐
        self.assertNotIn("gap: 4px; }\n      #tab-photos #photoResults", m)

    def test_desktop_styles_unchanged(self):
        desktop_css = STYLE[:STYLE.index("@media (max-width: 768px) {")]
        self.assertIn(".photo-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }", desktop_css)
        self.assertIn(".photo-cell { position: relative; aspect-ratio: 1; background: #f1f5f9; border-radius: 6px; overflow: hidden; cursor: pointer; }", desktop_css)
        self.assertIn(".photo-cell.selected { outline: 3px solid #2563eb; }", desktop_css)

    def test_day_photo_select_all_button_styles(self):
        self.assertIn(".day-photo-head-actions { margin-left: auto; display: inline-flex; align-items: center; gap: 6px; flex: none; }", STYLE)
        self.assertIn('.day-photo-select-all[aria-pressed="true"] { background: #2563eb; border-color: #2563eb; color: #fff; }', STYLE)
        self.assertIn(".photo-day-section", TEMPLATE)
        self.assertIn('id="dayPhotoSelectAllBtn"', TEMPLATE)
        self.assertIn('onclick="toggleDayPhotosSelection()"', TEMPLATE)
        self.assertIn(">전체</button>", TEMPLATE)


class PhotoCellHoverMediaGuardTest(unittest.TestCase):
    """📱 아이폰(터치 기기)에서 탭 뒤 :hover 가 눌린 채 남아 👍·👎·🔒·🙈·✓ 버튼이 떠 보이지 않도록,
    .photo-cell:hover 로 display: block 을 주는 규칙은 모두 @media (hover: hover) and (pointer: fine) 안에 있어야 합니다."""

    @classmethod
    def setUpClass(cls):
        cls.rules = _walk_css_rules(STYLE)

    @staticmethod
    def _norm(text):
        return re.sub(r"\s+", " ", text).strip()

    def test_hover_display_block_rules_are_inside_hover_media(self):
        hover_block_rules = [
            (media, self._norm(sel), self._norm(body))
            for media, sel, body in self.rules
            if ".photo-cell:hover" in sel and re.search(r"display\s*:\s*block", body)
        ]
        self.assertEqual(len(hover_block_rules), 5, hover_block_rules)
        for media, sel, body in hover_block_rules:
            self.assertTrue(media, f"{sel} 규칙이 @media 밖에 있습니다")
            self.assertTrue(
                any("(hover: hover)" in m and "(pointer: fine)" in m for m in media),
                f"{sel} 규칙의 미디어 조건이 (hover: hover) and (pointer: fine) 가 아닙니다: {media}",
            )
        # :hover 선택자가 비-hover 선택자와 한 규칙에 묶여 있으면 가드 밖에서도 함께 적용되므로 금지
        for media, sel, body in self.rules:
            if ".photo-cell:hover" in sel:
                parts = [p.strip() for p in sel.split(",")]
                self.assertTrue(
                    all(".photo-cell:hover" in p for p in parts),
                    f"hover 와 다른 선택자가 한 규칙에 섞여 있습니다: {sel}",
                )

    def test_non_hover_and_touch_rules_preserved(self):
        top_level = {
            (self._norm(sel), self._norm(body))
            for media, sel, body in self.rules
            if not media
        }
        for sel, body in (
            (".photo-cell.keep .photo-keep-btn", "display: block;"),
            (".photo-cell .photo-like-btn.on, .photo-cell .photo-dislike-btn.on", "display: block;"),
            (".photo-cell .photo-sensitive-btn.on", "display: block;"),
            (".photo-cell .photo-hidden-btn.on", "display: block;"),
            (".selecting .photo-cell .photo-check, .photo-cell.selected .photo-check", "display: block;"),
            ("body.selecting-one .photo-cell .photo-check", "display: none;"),
        ):
            self.assertIn((sel, body), top_level, f"{sel} {{ {body} }} 규칙이 최상위에 없습니다")

        hover_none_pairs = {
            (self._norm(sel), self._norm(body))
            for media, sel, body in self.rules
            if any("(hover: none)" in m for m in media)
        }
        for sel in (
            ".photo-cell .photo-like-btn, .photo-cell .photo-dislike-btn",
            ".photo-cell .photo-sensitive-btn",
            ".photo-cell .photo-hidden-btn",
            ".photo-cell .photo-check",
        ):
            self.assertIn((sel, "display: block;"), hover_none_pairs, f"@media (hover: none) 규칙 누락: {sel}")

        # 모바일(768px 이하) 숨김/선택 규칙은 그대로 유지
        mobile_pairs = {
            (self._norm(sel), self._norm(body))
            for media, sel, body in self.rules
            if any("max-width: 768px" in m for m in media)
        }
        self.assertIn(
            (
                "body.selecting .photo-cell .photo-check, body.photo-pick .photo-cell .photo-check, .photo-cell.selected .photo-check",
                "display: block;",
            ),
            mobile_pairs,
        )
        self.assertIn((".photo-cell .photo-like-btn.on, .photo-cell .photo-dislike-btn.on", "display: block;"), mobile_pairs)
        self.assertIn((".photo-cell .photo-sensitive-btn.on", "display: block;"), mobile_pairs)
        self.assertIn((".photo-cell .photo-hidden-btn.on", "display: block;"), mobile_pairs)


# ---------------------------------------------------------------- 2. 선택 모드·드래그·날짜별 전체 (quickjs)


JS_HARNESS = r"""
var __bodyClasses = new Set();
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
function __mkButton(text) {
  return {
    textContent: text || '', title: '', disabled: false, attrs: {}, style: {},
    classList: __mkClassList(),
    setAttribute: function (k, v) { this.attrs[k] = String(v); },
    getAttribute: function (k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
    focus: function () {}
  };
}
var __allCells = [];
var __dayCells = [];
function __mkCell(id) {
  return {
    dataset: { id: String(id) },
    classList: __mkClassList(),
    closest: function (sel) {
      if (sel === '.photo-cell[data-id]' || sel === '.photo-cell') return this;
      return sel === '.tab-panel.active' ? __activePanel : null;
    }
  };
}
var __activePanel = { querySelectorAll: function (sel) { return __allCells; } };
var __els = {
  photoSelBar: { classList: __mkClassList() },
  photoSelCount: { textContent: '' },
  photoSelAdmin: { style: { display: 'none' } },
  photoPickBtn: __mkButton('선택'),
  dayPhotoSelectAllBtn: __mkButton('전체')
};
var __pointOverride = null;
var __opened = [];
var __prevented = 0;
var __listeners = [];
var __timers = {};
var __timerSeq = 0;
var __vibrated = [];
function setTimeout(fn, ms) { __timerSeq += 1; __timers[__timerSeq] = { fn: fn, ms: ms }; return __timerSeq; }
function clearTimeout(id) { delete __timers[id]; }
function __runTimers() { Object.keys(__timers).forEach(function (k) { var t = __timers[k]; delete __timers[k]; t.fn(); }); }
var navigator = { vibrate: function (ms) { __vibrated.push(ms); return true; } };
var document = {
  activeElement: null,
  body: { classList: __mkClassList() },
  querySelectorAll: function (sel) {
    if (sel === '.photo-cell[data-id]') return __allCells;
    if (sel === '#dayPhotos .photo-cell[data-id]') return __dayCells;
    if (sel === '.photo-cell.cursor') return __allCells.filter(function (c) { return c.classList.contains('cursor'); });
    return [];
  },
  querySelector: function (sel) {
    if (sel === '.tab-panel.active') return __activePanel;
    return null;
  },
  getElementById: function (id) { return __els[id] || null; },
  addEventListener: function (type, fn, opts) { __listeners.push({ type: type, fn: fn, opts: opts }); },
  elementFromPoint: function (x, y) { return __pointOverride; }
};
var window = {};
var photoState = { selected: new Set(), cursor: null, anchor: null, selBase: new Set(), lastClickTouch: false, dragClickSuppress: 0, admin: false };
function trackPhotoClick(id) {}
function openPhotoViewer(id) { __opened.push(id); }

function __reset() {
  __allCells.length = 0;
  __dayCells.length = 0;
  photoState.selected = new Set();
  photoState.cursor = null;
  photoState.anchor = null;
  photoState.selBase = new Set();
  photoState.dragClickSuppress = 0;
  __opened.length = 0;
  __prevented = 0;
  document.body.classList = __mkClassList();
  __els.photoPickBtn = __mkButton('선택');
  __els.dayPhotoSelectAllBtn = __mkButton('전체');
  photoDragState.cell = null; photoDragState.decided = false; photoDragState.dragging = false; photoDragState.visited = null;
  __timers = {}; __timerSeq = 0; __vibrated.length = 0;
  cancelPhotoLongPress();
  photoLongPress.suppressClick = false;
}
function __addCells(ids) { ids.forEach(function (id) { __allCells.push(__mkCell(id)); }); }
function __touch(cell, x, y) { __pointOverride = cell; return { touches: [{ clientX: x, clientY: y }] }; }
"""


class PhotoSelectionJsBehaviorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js_functions = "\n".join([
            "var photoInput = { type: '', at: 0 };",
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

    def test_pick_mode_toggle_label_and_class(self):
        self.ev("__reset(); __addCells([1,2,3]);")
        self.ev("togglePhotoPickMode();")
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), True)
        self.assertEqual(self.ev("__els.photoPickBtn.textContent"), "취소")
        self.assertEqual(self.ev("__els.photoPickBtn.attrs['aria-pressed']"), "true")
        self.assertEqual(self.ev("__els.photoPickBtn.classList.contains('active')"), True)
        # 선택 모드에서 탭 → 뷰어 대신 선택/해제 토글
        self.ev("onPhotoClick(1, __allCells[0], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(1)"), True)
        self.assertEqual(self.ev("__allCells[0].classList.contains('selected')"), True)
        self.assertEqual(self.ev("__opened.length"), 0)
        self.ev("onPhotoClick(1, __allCells[0], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(1)"), False)
        # 다시 누르면 선택 모드 OFF + 문구 '선택' + 고른 것 해제
        self.ev("onPhotoClick(2, __allCells[1], { pointerType: 'touch' }); photoState.selected.add(3); togglePhotoPickMode();")
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), False)
        self.assertEqual(self.ev("__els.photoPickBtn.textContent"), "선택")
        self.assertEqual(self.ev("__els.photoPickBtn.attrs['aria-pressed']"), "false")
        self.assertEqual(self.ev("photoState.selected.size"), 0)

    def test_tap_without_pick_mode_opens_viewer(self):
        self.ev("__reset(); __addCells([1,2]);")
        self.ev("onPhotoClick(1, __allCells[0], { pointerType: 'touch' });")
        self.assertEqual(self.ev("__opened.length"), 1)
        self.assertEqual(self.ev("__opened[0]"), 1)
        self.assertEqual(self.ev("photoState.selected.size"), 0)

    def test_drag_swipe_selects_traversed_cells_opposite_of_first(self):
        self.ev("__reset(); __addCells([1,2,3,4,5,6]); togglePhotoPickMode();")
        # 첫 칸(1)이 안 골라져 있음 → 지나간 칸을 연속 '선택'
        self.ev("onPhotoSelectTouchStart(__touch(__allCells[0], 10, 10));")
        self.ev("__pointOverride = __allCells[1]; onPhotoSelectTouchMove({ touches: [{ clientX: 90, clientY: 12 }], preventDefault: function () { __prevented += 1; } });")
        self.ev("__pointOverride = __allCells[2]; onPhotoSelectTouchMove({ touches: [{ clientX: 170, clientY: 14 }], preventDefault: function () { __prevented += 1; } });")
        self.ev("onPhotoSelectTouchEnd();")
        self.assertEqual(self.ev("Array.from(photoState.selected).sort((a,b)=>a-b).join(',')"), "1,2,3")
        self.assertEqual(self.ev("photoDragState.dragging"), False)
        self.assertGreaterEqual(self.ev("__prevented"), 1)
        self.assertGreater(self.ev("photoState.dragClickSuppress"), 0)
        # 드래그 직후 따라오는 click 은 무시
        self.ev("onPhotoClick(4, __allCells[3], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(4)"), False)

    def test_drag_starting_on_selected_cell_deselects(self):
        self.ev("__reset(); __addCells([1,2,3]); togglePhotoPickMode(); photoState.selected = new Set([1,2,3]);")
        self.ev("onPhotoSelectTouchStart(__touch(__allCells[0], 10, 10));")
        self.ev("__pointOverride = __allCells[1]; onPhotoSelectTouchMove({ touches: [{ clientX: 90, clientY: 10 }], preventDefault: function () {} });")
        self.ev("onPhotoSelectTouchEnd();")
        self.assertEqual(self.ev("Array.from(photoState.selected).join(',')"), "3")

    def test_vertical_move_in_pick_mode_does_not_intercept_scroll(self):
        self.ev("__reset(); __addCells([1,2,3]); togglePhotoPickMode();")
        self.ev("onPhotoSelectTouchStart(__touch(__allCells[0], 10, 10));")
        self.ev("__pointOverride = __allCells[0]; onPhotoSelectTouchMove({ touches: [{ clientX: 11, clientY: 60 }], preventDefault: function () { __prevented += 1; } });")
        self.ev("onPhotoSelectTouchEnd();")
        self.assertEqual(self.ev("photoDragState.dragging"), False)
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__prevented"), 0)

    def test_non_pick_mode_touch_drag_is_not_captured(self):
        self.ev("__reset(); __addCells([1,2,3]);")
        self.ev("onPhotoSelectTouchStart(__touch(__allCells[0], 10, 10));")
        self.ev("__pointOverride = __allCells[1]; onPhotoSelectTouchMove({ touches: [{ clientX: 90, clientY: 10 }], preventDefault: function () { __prevented += 1; } });")
        self.ev("onPhotoSelectTouchEnd();")
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__prevented"), 0)
        self.assertEqual(self.ev("photoDragState.cell"), None)

    def test_day_group_select_all_toggle_label(self):
        self.ev("__reset(); __addCells([1,2,3]); __dayCells.push(__allCells[0], __allCells[1]);")
        self.ev("updateDayPhotoSelectAllBtn();")
        self.assertEqual(self.ev("__els.dayPhotoSelectAllBtn.textContent"), "전체")
        self.ev("toggleDayPhotosSelection();")
        self.assertEqual(self.ev("Array.from(photoState.selected).sort((a,b)=>a-b).join(',')"), "1,2")
        self.assertEqual(self.ev("__els.dayPhotoSelectAllBtn.textContent"), "해제")
        self.assertEqual(self.ev("__els.dayPhotoSelectAllBtn.attrs['aria-pressed']"), "true")
        self.ev("toggleDayPhotosSelection();")
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__els.dayPhotoSelectAllBtn.textContent"), "전체")

    def test_drag_js_wiring(self):
        block = _extract_selection_block()
        for needle in (
            "function onPhotoSelectTouchStart(ev)",
            "document.body.classList.contains('photo-pick')",
            "document.elementFromPoint(x, y)",
            "closest('.photo-cell[data-id]')",
            "photoDragState.select = !photoState.selected.has(firstId)",
            "ev.preventDefault()",
            "addEventListener('touchstart', onPhotoSelectTouchStart, { passive: true })",
            "addEventListener('touchmove', onPhotoSelectTouchMove, { passive: false })",
            "addEventListener('touchend', onPhotoSelectTouchEnd, { passive: true })",
            "btn.textContent = active ? '취소' : '선택'",
            "photoState.dragClickSuppress = 0;",
        ):
            self.assertIn(needle, block, f"선택 JS 에 {needle!r} 가 없습니다")

    def test_long_press_timer_fires_pick_mode_and_selection(self):
        self.ev("__reset(); __addCells([1,2,3]);")
        self.ev("onPhotoLongPressStart(__touch(__allCells[0], 10, 10));")
        # 450ms 타이머가 걸려 있고 아직 선택 모드가 아닙니다
        self.assertEqual(self.ev("Object.values(__timers)[0].ms"), 450)
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), False)
        self.ev("__runTimers();")
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), True)
        self.assertEqual(self.ev("photoState.selected.has(1)"), True)
        self.assertEqual(self.ev("__allCells[0].classList.contains('selected')"), True)
        self.assertEqual(self.ev("photoLongPress.suppressClick"), True)
        self.assertEqual(self.ev("__els.photoPickBtn.textContent"), "취소")
        self.assertEqual(self.ev("__vibrated.join(',')"), "10")
        # 손을 떼며 오는 click 1회는 무시 (선택 해제·뷰어 열림 없음)
        self.ev("onPhotoLongPressEnd({ type: 'touchend' }); onPhotoClick(1, __allCells[0], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(1)"), True)
        self.assertEqual(self.ev("__opened.length"), 0)
        self.assertEqual(self.ev("photoLongPress.suppressClick"), False)
        # 다음 탭은 정상 동작 (선택 모드에서 탭 = 해제)
        self.ev("onPhotoClick(1, __allCells[0], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(1)"), False)
        self.assertEqual(self.ev("__opened.length"), 0)

    def test_long_press_cancelled_by_move_or_end(self):
        self.ev("__reset(); __addCells([1]);")
        # 10px 이상 움직이면 스크롤로 보고 타이머 취소
        self.ev("onPhotoLongPressStart(__touch(__allCells[0], 10, 10));")
        self.ev("onPhotoLongPressMove({ touches: [{ clientX: 22, clientY: 10 }] });")
        self.assertEqual(self.ev("Object.keys(__timers).length"), 0)
        self.ev("__runTimers();")
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), False)
        # 10px 미만의 미세한 흔들림은 유지
        self.ev("onPhotoLongPressStart(__touch(__allCells[0], 10, 10));")
        self.ev("onPhotoLongPressMove({ touches: [{ clientX: 16, clientY: 14 }] });")
        self.assertEqual(self.ev("Object.keys(__timers).length"), 1)
        # 450ms 전에 손을 떼면 발동하지 않음
        self.ev("onPhotoLongPressEnd({ type: 'touchend' }); __runTimers();")
        self.assertEqual(self.ev("document.body.classList.contains('photo-pick')"), False)
        self.assertEqual(self.ev("photoState.selected.size"), 0)

    def test_long_press_ignored_in_pick_mode_and_multitouch(self):
        self.ev("__reset(); __addCells([1]); togglePhotoPickMode();")
        self.ev("onPhotoLongPressStart(__touch(__allCells[0], 10, 10));")
        self.assertEqual(self.ev("Object.keys(__timers).length"), 0)
        self.ev("togglePhotoPickMode();")
        self.ev("onPhotoLongPressStart({ touches: [{ clientX: 10, clientY: 10 }, { clientX: 40, clientY: 10 }] });")
        self.assertEqual(self.ev("Object.keys(__timers).length"), 0)

    def test_new_touchstart_clears_stale_click_suppress(self):
        self.ev("__reset(); __addCells([1,2]); onPhotoLongPressStart(__touch(__allCells[0], 10, 10)); __runTimers();")
        # click 이 오지 않은 채 새 손가락이 닿으면 무시 표시를 지워 그 탭이 씹히지 않습니다
        self.ev("onPhotoLongPressStart(__touch(__allCells[1], 10, 10));")
        self.assertEqual(self.ev("photoLongPress.suppressClick"), False)
        self.ev("onPhotoClick(2, __allCells[1], { pointerType: 'touch' });")
        self.assertEqual(self.ev("photoState.selected.has(2)"), True)
        # 선택 모드 중에는 새 롱프레스 타이머를 걸지 않습니다
        self.assertEqual(self.ev("Object.keys(__timers).length"), 0)

    def test_touchcancel_clears_click_suppress(self):
        self.ev("__reset(); __addCells([1]); onPhotoLongPressStart(__touch(__allCells[0], 10, 10)); __runTimers();")
        self.ev("onPhotoLongPressEnd({ type: 'touchcancel' });")
        self.assertEqual(self.ev("photoLongPress.suppressClick"), False)


class PhotoLongPressTouchUiTest(unittest.TestCase):
    """📱 아이폰 롱프레스(0.45초) 멀티선택 진입 · Safari 콜아웃/드래그 차단 정적 검사."""

    @classmethod
    def setUpClass(cls):
        cls.block = _extract_selection_block()

    def test_touch_callout_and_image_drag_disabled(self):
        # .photo-cell 규칙에 Safari 길게 누르기 콜아웃 차단
        cell = re.search(r"\.photo-cell \{[^}]*user-select: none;[^}]*\}", STYLE)
        self.assertIsNotNone(cell)
        self.assertIn("-webkit-touch-callout: none;", cell.group(0))
        # .photo-cell img 규칙에 콜아웃·이미지 드래그 차단
        img = re.search(r"\.photo-cell img \{[^}]*\}", STYLE)
        self.assertIsNotNone(img)
        self.assertIn("-webkit-touch-callout: none;", img.group(0))
        self.assertIn("-webkit-user-drag: none;", img.group(0))

    def test_long_press_timer_and_fire_fn_wiring(self):
        block = self.block
        for needle in (
            "const photoLongPress = {",
            "const PHOTO_LONG_PRESS_MS = 450;",
            "function firePhotoLongPress()",
            "photoLongPress.suppressClick = true;",
            "navigator.vibrate(10)",
            "setPhotoPickMode(true);",
            "togglePhotoSelected(Number(c.dataset.id), c, null);",
            "document.body.classList.contains('photo-pick') || ev.touches.length !== 1",
            "photoCellAtPoint(t.clientX, t.clientY)",
            "setTimeout(firePhotoLongPress, PHOTO_LONG_PRESS_MS)",
            "PHOTO_LONG_PRESS_MOVE_PX = 10;",
            "cancelPhotoLongPress();",
            "addEventListener('touchstart', onPhotoLongPressStart, { passive: true })",
            "addEventListener('touchmove', onPhotoLongPressMove, { passive: true })",
            "addEventListener('touchend', onPhotoLongPressEnd, { passive: true })",
            "addEventListener('touchcancel', onPhotoLongPressEnd, { passive: true })",
        ):
            self.assertIn(needle, block, f"롱프레스 JS 에 {needle!r} 가 없습니다")

    def test_on_photo_click_suppresses_one_click_after_long_press(self):
        body = _extract_fn("onPhotoClick")
        head = body[body.index("function onPhotoClick"):]
        head = head[head.index("{") + 1:]
        first_code_line = next(line.strip() for line in head.splitlines() if line.strip() and not line.strip().startswith("//"))
        self.assertEqual(first_code_line, "if (photoLongPress.suppressClick) { photoLongPress.suppressClick = false; return; }")

    def test_touch_contextmenu_is_blocked_on_photo_cell(self):
        menu = _extract_fn("onPhotoContextMenu")
        self.assertIn("if (!cell) return;", menu)
        self.assertIn("if (photoInputIsTouch(ev)) { ev.preventDefault(); return; }", menu)
        # 상세보기 이미지 메뉴(데스크톱·터치 기본 메뉴 유지)는 손대지 않음
        viewer = _extract_fn("onViewerContextMenu")
        self.assertNotIn("photoLongPress", viewer)


# ---------------------------------------------------------------- 3. 렌더링 격리 + JS 구문


class DashboardRenderIsolationTest(unittest.TestCase):
    def render(self, is_admin):
        import app as dashboard_app
        from flask import render_template, session
        with dashboard_app.app.test_request_context("/dashboard"):
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            return render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin,
            )

    @staticmethod
    def body_markup(html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_selection_ui_rendered_for_all_users(self):
        non_admin = self.body_markup(self.render(False))
        admin = self.body_markup(self.render(True))
        # 선택 모드·날짜별 전체 버튼은 모든 사용자에게
        for shared in ('id="photoPickBtn"', '>선택</button>', 'id="dayPhotoSelectAllBtn"',
                       'class="day-section photo-day-section"', 'onclick="toggleDayPhotosSelection()"'):
            self.assertIn(shared, non_admin, f"비관리자 화면에 {shared!r} 가 없습니다")
            self.assertIn(shared, admin)
        # 일반 사용자 화면에 관리자 전용 🔒 민감 토글이 섞여 나오지 않음
        self.assertNotIn('togglePhotoSensitive()', non_admin)

    def test_script_esprima_syntax(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


# ---------------------------------------------------------------- 4. Playwright 모바일 뷰포트


def _launch_browser():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception:
        return None, None
    from playwright.sync_api import sync_playwright
    root = Path.home() / ".cache" / "ms-playwright"
    exe = None
    for cand in root.glob("chromium-*/chrome-linux*/chrome"):
        exe = str(cand)
        break
    p = sync_playwright().start()
    try:
        browser = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch(args=["--no-sandbox"])
    except Exception:
        p.stop()
        return None, None
    return p, browser


def _harness_html():
    cells = "".join(
        f'<div class="photo-cell" data-id="{i}" onclick="onPhotoClick({i}, this, event)" ondblclick="onPhotoDblClick({i}, this, event)">'
        f'<button type="button" class="photo-check" onclick="event.stopPropagation(); togglePhotoSelected({i}, this.parentElement, event)">✓</button>'
        f'<img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" alt="">'
        f'<div class="photo-cap"><span>2026-12-22 10:0{i}</span></div></div>'
        for i in range(1, 10)
    )
    day_cells = "".join(
        f'<div class="photo-cell" data-id="101" onclick="onPhotoClick(101, this, event)">'
        f'<img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" alt=""></div>'
        for _ in range(2)
    )
    js = "\n".join([
        "var photoState = { selected: new Set(), cursor: null, anchor: null, selBase: new Set(), lastClickTouch: false, dragClickSuppress: 0, admin: false };",
        "var photoInput = { type: '', at: 0 };",
        "function trackPhotoClick(id) {}",
        "function openPhotoViewer(id) { (window.__opened = window.__opened || []).push(id); }",
        "function onPhotoDblClick() {}",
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
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>{STYLE}</style></head><body>
<div class="container">
  <section class="tab-panel active" id="tab-photos">
    <div class="photo-panel" id="photoMainPanel">
      <div class="photo-mobile-bar" id="photoMobileBar">
        <button type="button" class="photo-filter-toggle">🔍 필터</button>
        <button type="button" class="photo-mobile-icon-btn">🔀</button>
        <button type="button" class="photo-mobile-icon-btn">🔎</button>
        <button type="button" class="photo-mobile-icon-btn" id="photoPickBtn" onclick="togglePhotoPickMode()" aria-pressed="false">선택</button>
        <span class="photo-mobile-count">9장</span>
      </div>
      <div id="photoResults"><div class="photo-grid" id="photoGrid">{cells}</div></div>
    </div>
  </section>
  <section class="tab-panel active" id="tab-day">
    <div class="day-section photo-day-section" id="dayPhotoSection">
      <h3>📷 그날의 사진 <span class="count">120장</span>
        <span class="day-photo-head-actions">
          <button type="button" class="day-photo-select-all" id="dayPhotoSelectAllBtn" onclick="toggleDayPhotosSelection()" aria-pressed="false">전체</button>
        </span></h3>
      <div class="photo-grid" id="dayPhotos">{day_cells}</div>
    </div>
  </section>
</div>
<div id="photoSelBar" class="photo-sel-bar"><b id="photoSelCount">0장 선택</b><button type="button" onclick="clearPhotoSelection()">✕</button></div>
<script>{js}</script></body></html>"""


class MobileViewportPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw, cls.browser = _launch_browser()
        if cls.browser is None:
            raise unittest.SkipTest("Playwright 크로미움을 실행할 수 없어 건너뜁니다")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            if cls.pw:
                cls.pw.stop()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.set_content(_harness_html(), wait_until="load")

    def test_mobile_grid_is_edge_to_edge_and_selection_visuals(self):
        pg = self.page
        page_info = pg.evaluate("""() => {
            const grid = document.getElementById('photoGrid');
            const cont = document.querySelector('.container');
            const cell = grid.querySelector('.photo-cell');
            const gs = getComputedStyle(grid), cs = getComputedStyle(cell);
            const gr = grid.getBoundingClientRect(), cr = cont.getBoundingClientRect();
            return { gap: gs.rowGap, colGap: gs.columnGap, cols: gs.gridTemplateColumns.split(' ').length,
                     radius: cs.borderRadius, border: cs.borderTopWidth, shadow: cs.boxShadow,
                     gridLeft: gr.left, gridRight: gr.right, contLeft: cr.left, contRight: cr.right,
                     cellWidth: cell.getBoundingClientRect().width };
        }""")
        self.assertEqual(page_info["gap"], "1px")
        self.assertEqual(page_info["colGap"], "1px")
        self.assertEqual(page_info["cols"], 3)
        self.assertEqual(page_info["radius"], "0px")
        self.assertEqual(page_info["border"], "0px")
        self.assertEqual(page_info["shadow"], "none")
        self.assertAlmostEqual(page_info["gridLeft"], page_info["contLeft"], delta=1.0)
        self.assertAlmostEqual(page_info["gridRight"], page_info["contRight"], delta=1.0)
        # 날짜 섹션도 풀블리드
        day_info = pg.evaluate("""() => {
            const sec = document.getElementById('dayPhotoSection');
            const grid = document.getElementById('dayPhotos');
            const cr = document.querySelector('.container').getBoundingClientRect();
            const gr = grid.getBoundingClientRect();
            const cell = grid.querySelector('.photo-cell');
            return { left: gr.left, right: gr.right, contLeft: cr.left, contRight: cr.right,
                     radius: getComputedStyle(cell).borderRadius };
        }""")
        self.assertAlmostEqual(day_info["left"], day_info["contLeft"], delta=1.5)
        self.assertAlmostEqual(day_info["right"], day_info["contRight"], delta=1.5)
        self.assertEqual(day_info["radius"], "0px")

        # '선택' → '취소' 토글 + 선택 모드에서 탭 = 선택
        pg.evaluate("document.getElementById('dayPhotoSection').classList.remove('active')")
        pg.eval_on_selector("#photoPickBtn", "el => el.click()")
        self.assertEqual(pg.eval_on_selector("#photoPickBtn", "el => el.textContent"), "취소")
        self.assertEqual(pg.evaluate("document.body.classList.contains('photo-pick')"), True)
        pg.tap('#photoGrid .photo-cell[data-id="1"]')
        self.assertEqual(pg.evaluate("document.querySelectorAll('.photo-cell.selected').length"), 1)
        self.assertEqual(pg.eval_on_selector("#photoSelBar", "el => el.classList.contains('show')"), True)
        visual = pg.evaluate("""() => {
            const c = document.querySelector('.photo-cell.selected');
            const img = c.querySelector('img');
            const cs = getComputedStyle(c), after = getComputedStyle(c, '::after');
            return { shadow: cs.boxShadow, outline: cs.outlineStyle, afterBg: after.backgroundColor,
                     transform: getComputedStyle(img).transform, checkShown: getComputedStyle(c.querySelector('.photo-check')).display,
                     count: document.getElementById('photoSelCount').textContent };
        }""")
        self.assertIn("inset", visual["shadow"])
        self.assertEqual(visual["outline"], "none")
        self.assertIn("rgba(37, 99, 235", visual["afterBg"])
        self.assertNotEqual(visual["transform"], "none")
        self.assertEqual(visual["checkShown"], "block")
        self.assertEqual(visual["count"], "1장 선택")

    def test_touch_drag_swipe_select_and_deselect(self):
        pg = self.page
        pg.evaluate("document.getElementById('dayPhotoSection').classList.remove('active')")
        pg.eval_on_selector("#photoPickBtn", "el => el.click()")
        boxes = pg.evaluate("""() => [1,2,3].map(i => {
            const r = document.querySelector(`.photo-cell[data-id="${i}"]`).getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })""")
        cdp = self.context.new_cdp_session(pg)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [boxes[0]]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [boxes[1]]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [boxes[2]]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pg.wait_for_timeout(50)
        selected = pg.evaluate("Array.from(document.querySelectorAll('.photo-cell.selected')).map(c => c.dataset.id)")
        self.assertEqual(sorted(selected), ["1", "2", "3"])
        # 이미 고른 칸에서 시작해 반대로 쓸면 지나간 칸을 연속 해제
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [boxes[0]]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [boxes[1]]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pg.wait_for_timeout(50)
        selected = pg.evaluate("Array.from(document.querySelectorAll('.photo-cell.selected')).map(c => c.dataset.id)")
        self.assertEqual(selected, ["3"])
        # 선택 모드 끄고(취소) 탭하면 뷰어 열림
        pg.eval_on_selector("#photoPickBtn", "el => el.click()")
        self.assertEqual(pg.eval_on_selector("#photoPickBtn", "el => el.textContent"), "선택")
        pg.tap('#photoGrid .photo-cell[data-id="4"]')
        opened = pg.evaluate("window.__opened || []")
        self.assertEqual(opened, [4])

    def test_touch_long_press_enters_pick_mode_and_selects(self):
        pg = self.page
        pg.evaluate("document.getElementById('dayPhotoSection').classList.remove('active')")
        box = pg.evaluate("""() => {
            const r = document.querySelector('.photo-cell[data-id="1"]').getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        }""")
        cdp = self.context.new_cdp_session(pg)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [box]})
        # 450ms 타이머가 끝난 시점(500ms)에 삭제 손을 떼기 전 상태를 실측
        pg.wait_for_timeout(500)
        state = pg.evaluate("""() => ({
            pick: document.body.classList.contains('photo-pick'),
            selected: Array.from(document.querySelectorAll('.photo-cell.selected')).map(c => c.dataset.id),
            bar: document.getElementById('photoSelBar').classList.contains('show'),
            pickBtn: document.getElementById('photoPickBtn').textContent,
            opened: (window.__opened || []).length,
        })""")
        self.assertEqual(state, {"pick": True, "selected": ["1"], "bar": True, "pickBtn": "취소", "opened": 0})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pg.wait_for_timeout(80)
        # 손을 떼며 오는 click 은 한 번 무시되어 선택이 유지되고 뷰어가 열리지 않습니다
        after = pg.evaluate("""() => ({
            selected: Array.from(document.querySelectorAll('.photo-cell.selected')).map(c => c.dataset.id),
            opened: (window.__opened || []).length,
        })""")
        self.assertEqual(after, {"selected": ["1"], "opened": 0})
        # 다음 탭은 정상 동작: 선택 모드에서 탭 = 선택 해제
        pg.tap('#photoGrid .photo-cell[data-id="1"]')
        pg.wait_for_timeout(50)
        self.assertEqual(pg.evaluate("document.querySelectorAll('.photo-cell.selected').length"), 0)
        self.assertEqual(pg.evaluate("(window.__opened || []).length"), 0)

    def test_touch_move_cancels_long_press(self):
        pg = self.page
        pg.evaluate("document.getElementById('dayPhotoSection').classList.remove('active')")
        boxes = pg.evaluate("""() => [1,2].map(i => {
            const r = document.querySelector(`.photo-cell[data-id="${i}"]`).getBoundingClientRect();
            return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })""")
        cdp = self.context.new_cdp_session(pg)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [boxes[0]]})
        pg.wait_for_timeout(100)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [boxes[1]]})
        pg.wait_for_timeout(500)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pg.wait_for_timeout(50)
        self.assertEqual(pg.evaluate("document.body.classList.contains('photo-pick')"), False)
        self.assertEqual(pg.evaluate("document.querySelectorAll('.photo-cell.selected').length"), 0)

    def test_desktop_viewport_keeps_old_grid_style(self):
        page = self.browser.new_page(viewport={"width": 1024, "height": 800})
        try:
            page.set_content(_harness_html(), wait_until="load")
            info = page.evaluate("""() => {
                const grid = document.getElementById('photoGrid');
                const cell = grid.querySelector('.photo-cell');
                const gs = getComputedStyle(grid), cs = getComputedStyle(cell);
                return { gap: gs.columnGap, radius: cs.borderRadius, minmax: gs.gridTemplateColumns.split(' ').length };
            }""")
            self.assertEqual(info["gap"], "8px")
            self.assertEqual(info["radius"], "6px")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
