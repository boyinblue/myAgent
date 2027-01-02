#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📱 상세 사진을 보고 돌아오면 '1장 선택' 과 하단 선택 막대(#photoSelBar)가 남던 버그 회귀 테스트

원인: iOS Safari 18.2+ 는 click 을 PointerEvent 로 보내면서 손가락으로 탭했을 때의 pointerType 을
      'mouse' 로 잘못 적습니다 (WebKit bug 282988 — 고쳐졌다가 되돌려져 iOS 26 에도 그대로).
      onPhotoClick 이 click.pointerType 만 믿어 모바일 탭을 데스크톱 클릭으로 처리 →
      selectOnlyPhoto 로 썸네일이 '1장 선택' 되고, 두 번째 탭의 dblclick(onPhotoDblClick)이 그 선택을
      그대로 둔 채 상세보기(openPhotoViewer)를 엽니다. closePhotoViewer 는 선택을 풀지 않으므로
      돌아오면 파란 선택 테두리 + '1장 선택' + #photoSelBar 가 그대로 남습니다.

수정:
  1) 바로 앞 pointerdown/touchstart 에서 실제 입력 종류를 기억(photoInput)하고 photoInputIsTouch(ev) 로
     click·contextmenu 가 터치에서 온 것인지 판별 → iOS 의 잘못된 'mouse' 에 속지 않음.
     (onPhotoClick · onPhotoContextMenu · onViewerContextMenu 공통 사용)
  2) 터치 기기에서 상세보기를 닫을 때, 명시적 선택 모드(photo-pick)가 아니면 남아 있는 선택을 풉니다
     (clearStrayPhotoSelectionOnViewerClose → clearPhotoSelection → updatePhotoSelBar → #photoSelBar 숨김).

실행: cd web-dashboard && python3 -m unittest tests.test_photo_viewer_touch_return -v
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

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _extract_fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _extract_selection_block():
    start = TEMPLATE.index("  // ---- 사진 선택 ----")
    end = TEMPLATE.index("  // ---- 사진 메뉴 (오른쪽 클릭) ----")
    return TEMPLATE[start:end]


JS_HARNESS = r"""
var __media = { '(hover: none), (pointer: coarse)': true };
function __setTouchDevice(on) { __media['(hover: none), (pointer: coarse)'] = !!on; }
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
var __opened = [];
var __prevented = 0;
var __listeners = [];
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
  elementFromPoint: function () { return null; }
};
var window = { matchMedia: function (q) { return { matches: __media[q] === true }; } };
var photoInput = { type: '', at: 0 };
var photoState = { selected: new Set(), cursor: null, anchor: null, selBase: new Set(), lastClickTouch: false, dragClickSuppress: 0, admin: false, selecting: false };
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
  photoState.lastClickTouch = false;
  photoInput.type = '';
  photoInput.at = 0;
  __opened.length = 0;
  __prevented = 0;
  document.body.classList = __mkClassList();
  __els.photoPickBtn = __mkButton('선택');
  __els.dayPhotoSelectAllBtn = __mkButton('전체');
  __els.photoSelBar.classList = __mkClassList();
  __els.photoSelCount.textContent = '';
  photoDragState.cell = null; photoDragState.decided = false; photoDragState.dragging = false; photoDragState.visited = null;
}
function __addCells(ids) { ids.forEach(function (id) { __allCells.push(__mkCell(id)); }); }
// 실제 기기에서 pointerdown(정확히 'touch') → click(잘못된 'mouse') 순서를 흉내
function __iosTap(cell, id) {
  photoInput.type = 'touch';
  photoInput.at = Date.now();
  onPhotoClick(id, cell, { pointerType: 'mouse', detail: 1 });
}
"""


class PhotoTouchDetectionJsTest(unittest.TestCase):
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
            _extract_fn("onPhotoDblClick"),
            _extract_fn("clearStrayPhotoSelectionOnViewerClose"),
        ])

    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        self.ctx.eval(JS_HARNESS + "\n" + self.js_functions)

    def ev(self, code):
        return self.ctx.eval(code)

    # ---- 핵심: iOS Safari 의 잘못된 click.pointerType('mouse') ----

    def test_ios_wrong_pointertype_tap_opens_viewer_without_selecting(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(true);")
        self.ev("__iosTap(__allCells[0], 11);")
        # 상세보기가 열리고, 선택은 남지 않으며, 하단 선택 막대도 뜨지 않습니다
        self.assertEqual(self.ev("__opened.length"), 1)
        self.assertEqual(self.ev("__opened[0]"), 11)
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__allCells[0].classList.contains('selected')"), False)
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), False)
        # 모바일로 판별됐으므로 뒤따르는 dblclick 은 무시(선택을 되살리지 않음)
        self.assertEqual(self.ev("photoState.lastClickTouch"), True)

    def test_ios_contextmenu_pointertype_is_treated_as_touch(self):
        self.ev("__reset(); __setTouchDevice(true); photoInput.type = 'touch'; photoInput.at = Date.now();")
        self.assertEqual(self.ev("photoInputIsTouch({ pointerType: 'mouse' })"), True)
        # 같은 값이라도 직전 입력이 마우스였으면 터치가 아닙니다 (데스크톱 우클릭 메뉴)
        self.ev("photoInput.type = 'mouse'; photoInput.at = Date.now();")
        self.assertEqual(self.ev("photoInputIsTouch({ pointerType: 'mouse' })"), False)

    def test_pointerdown_record_wins_over_stale_or_missing_pointertype(self):
        self.ev("__reset(); __setTouchDevice(true);")
        # 기록이 오래됐고 click 에 pointerType 이 없으면(예전 iOS MouseEvent) 기기 특성으로 판단
        self.assertEqual(self.ev("photoInputIsTouch({})"), True)
        self.ev("__setTouchDevice(false);")
        self.assertEqual(self.ev("photoInputIsTouch({})"), False)
        self.ev("photoInput.type = 'touch'; photoInput.at = Date.now();")
        self.assertEqual(self.ev("photoInputIsTouch({})"), True)

    def test_ios_tap_in_pick_mode_still_toggles_selection(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(true);")
        self.ev("togglePhotoPickMode(); __iosTap(__allCells[0], 11);")
        self.assertEqual(self.ev("photoState.selected.has(11)"), True)
        self.assertEqual(self.ev("__opened.length"), 0)
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), True)

    def test_desktop_mouse_click_keeps_select_only_behaviour(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(false);")
        self.ev("photoInput.type = 'mouse'; photoInput.at = Date.now();")
        self.ev("onPhotoClick(11, __allCells[0], { pointerType: 'mouse', detail: 1 });")
        self.assertEqual(self.ev("photoState.selected.has(11)"), True)
        self.assertEqual(self.ev("__opened.length"), 0)
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), True)
        self.assertEqual(self.ev("__els.photoSelCount.textContent"), "1장 선택")

    # ---- 상세보기를 닫고 돌아올 때 잔류 선택 정리 ----

    def test_close_viewer_clears_stray_single_selection_on_touch(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(true);")
        self.ev("photoState.selected = new Set([11]); renderPhotoSelection();")
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), True)
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), True)
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), False)
        self.assertEqual(self.ev("__allCells[0].classList.contains('selected')"), False)

    def test_close_viewer_keeps_explicit_pick_mode_selection(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(true); document.body.classList.add('photo-pick');")
        self.ev("photoState.selected = new Set([11]);")
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), False)
        self.assertEqual(self.ev("photoState.selected.has(11)"), True)

    def test_close_viewer_does_not_clear_desktop_selection(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(false);")
        self.ev("photoState.selected = new Set([11]);")
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), False)
        self.assertEqual(self.ev("photoState.selected.has(11)"), True)

    def _desktop_dblclick(self, idx, pid):
        self.ev("photoInput.type = 'mouse'; photoInput.at = Date.now();")
        self.ev(f"onPhotoClick({pid}, __allCells[{idx}], {{ pointerType: 'mouse', detail: 1 }});")
        self.ev(f"onPhotoClick({pid}, __allCells[{idx}], {{ pointerType: 'mouse', detail: 2 }});")
        self.ev(f"onPhotoDblClick({pid}, __allCells[{idx}], {{ target: {{ closest: function () {{ return null; }} }} }});")

    def test_close_viewer_clears_selection_made_by_desktop_dblclick(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(false);")
        self._desktop_dblclick(0, 11)
        self.assertEqual(self.ev("__opened[0]"), 11)
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), True)
        self.assertEqual(self.ev("photoState.selected.size"), 0)
        self.assertEqual(self.ev("__els.photoSelBar.classList.contains('show')"), False)

    def test_close_viewer_keeps_desktop_multi_selection_after_dblclick(self):
        self.ev("__reset(); __addCells([11, 12]); __setTouchDevice(false);")
        self.ev("photoState.selected = new Set([11, 12]);")
        self._desktop_dblclick(0, 11)
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), False)
        self.assertEqual(self.ev("photoState.selected.size"), 2)

    def test_close_viewer_noop_when_nothing_selected(self):
        self.ev("__reset(); __addCells([11]); __setTouchDevice(true);")
        self.assertEqual(self.ev("clearStrayPhotoSelectionOnViewerClose()"), False)


class PhotoViewerTouchWiringTest(unittest.TestCase):
    """dashboard.html 배선 확인."""

    def test_input_tracking_listeners_registered(self):
        self.assertIn("const photoInput = { type: '', at: 0 };", TEMPLATE)
        self.assertRegex(TEMPLATE, r"document\.addEventListener\('pointerdown',\s*\(ev\) => \{\s*photoInput\.type = ev\.pointerType \|\| '';")
        self.assertRegex(TEMPLATE, r"document\.addEventListener\('touchstart',\s*\(\) => \{\s*photoInput\.type = 'touch';")

    def test_on_photo_click_uses_touch_helper_not_raw_pointertype(self):
        body = _extract_fn("onPhotoClick")
        self.assertIn("const touch = photoInputIsTouch(ev);", body)
        self.assertNotIn("ev.pointerType ? ev.pointerType === 'touch'", body)

    def test_context_menus_use_touch_helper(self):
        self.assertIn("photoInputIsTouch(ev)", _extract_fn("onPhotoContextMenu"))
        self.assertIn("photoInputIsTouch(ev)", _extract_fn("onViewerContextMenu"))
        menu = _extract_fn("onPhotoContextMenu")
        # 사진 칸이 아니면 아무것도 하지 않습니다 (상세보기·다른 영역은 다른 처리/브라우저 기본)
        self.assertIn("if (!cell) return;", menu)
        # 터치 롱프레스에서는 Safari 기본 메뉴를 막고(preventDefault) 롱프레스 멀티선택에 맡깁니다
        self.assertIn("if (photoInputIsTouch(ev)) { ev.preventDefault(); return; }", menu)
        # 데스크톱 우클릭 메뉴는 터치 분기 뒤에서 그대로 이어집니다
        self.assertLess(menu.index("if (photoInputIsTouch(ev)) { ev.preventDefault(); return; }"), menu.index("openPhotoMenu("))

    def test_close_photo_viewer_calls_cleanup(self):
        body = _extract_fn("closePhotoViewer")
        self.assertIn("clearStrayPhotoSelectionOnViewerClose();", body)
        helper = _extract_fn("clearStrayPhotoSelectionOnViewerClose")
        self.assertIn("if (!photoState.selected.size) return false;", helper)
        self.assertIn("document.body.classList.contains('photo-pick')", helper)
        self.assertIn("photoTouchCapable()", helper)
        self.assertIn("clearPhotoSelection();", helper)

    def test_main_script_still_parses(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
