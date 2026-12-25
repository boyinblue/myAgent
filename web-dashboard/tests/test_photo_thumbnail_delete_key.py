#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 탭·날짜 보기 썸네일 Delete/Backspace 삭제 회귀 테스트

- 사진 탭(#tab-photos) 또는 날짜 보기 사진 섹션(#tab-day · 그날의 사진)이 열려 있고
  상세보기(#photoViewer)·다른 모달이 닫혀 있을 때만 동작
- 관리자(photoState.admin — 선택 삭제 버튼이 보이는 권한)일 때만 동작
- input · textarea · select · contenteditable 에 포커스가 있으면 가로채지 않음
- 선택된 썸네일(photoState.selected.size > 0)이 있으면 그 전체(다중 선택 삭제),
  없으면 사진 탭에서 document.activeElement 가 걸린 썸네일 카드 1장을 삭제 (날짜 보기는 선택된 사진만)
- 실제 삭제는 기존 관리자 삭제 흐름(bulkDeleteSelected → ensurePhotoAdmin · confirm ·
  /api/photos/bulk/delete · 원본 없는 사진 DB 삭제 확인)을 그대로 탑니다

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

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


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class ThumbnailDeleteKeyTemplateTest(unittest.TestCase):
    def test_keydown_deletes_after_viewer_and_modal_guards(self):
        body = _fn("onPhotoKeydown")
        viewer_guard = body.index("if (shown('photoViewer'))")
        delete_branch = body.index("ev.key === 'Delete'")
        self.assertLess(viewer_guard, delete_branch)
        self.assertIn("ev.key === 'Backspace'", body)
        self.assertIn("if (ev.repeat) return;", body)
        self.assertIn("photoThumbnailDeleteIds()", body)
        self.assertIn("bulkDeleteSelected(ids)", body)
        # 입력 중에는 가로채지 않음
        self.assertIn("input, textarea, select, video, [contenteditable]", body)
        self.assertIn("ev.target.isContentEditable", body)

    def test_delete_ids_helper_guards(self):
        helper = _fn("photoThumbnailDeleteIds")
        for needle in (
            "photoState.admin",
            "getElementById('tab-photos')",
            "getElementById('tab-day')",
            "classList.contains('active')",
            "getElementById('photoViewer')",
            "style.display !== 'none'",
            "vocModal",
            "isContentEditable",
            "input, textarea, select, [contenteditable]",
            "photoState.selected",
            "document.activeElement",
            "closest('.photo-cell[data-id]')",
            "visiblePhotoCells()",
            "cells.includes(cell)",
        ):
            self.assertIn(needle, helper, needle)
        # 선택된 사진이 있으면 날짜 보기에서도 그대로 반환합니다 (포커스된 1장은 사진 탭에서만)
        self.assertLess(helper.index("photoState.selected.size > 0"), helper.index("if (!onPhotos) return null"))

    def test_bulk_delete_accepts_ids_and_keeps_admin_guard_and_confirm(self):
        body = _fn("bulkDeleteSelected")
        self.assertRegex(body, r"bulkDeleteSelected\(idsArg\)")
        self.assertLess(body.index("ensurePhotoAdmin()"), body.index("confirm("))
        self.assertIn("Array.isArray(idsArg)", body)
        self.assertIn("/api/photos/bulk/delete", body)
        self.assertIn("promptBulkAbsentPurge", body)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class ThumbnailDeleteKeyBehaviorTest(unittest.TestCase):
    def _ctx(self, selected=None, active=None, visible_ids=None, tab_active=True,
             viewer_open=False, cursor=None, modal_open=False, day_active=False, admin=True):
        ctx = quickjs.Context()
        selected = selected or []
        ctx.eval("var photoState = { selected: new Set(), cursor: null, admin: false };")
        ctx.eval(f"photoState.selected = new Set({selected!r});")
        ctx.eval(f"photoState.admin = {'true' if admin else 'false'};")
        ctx.eval(f"photoState.cursor = {cursor!r};" if cursor is not None else "photoState.cursor = null;")
        ctx.eval(f"var tabActive = {'true' if tab_active else 'false'};")
        ctx.eval(f"var dayActive = {'true' if day_active else 'false'};")
        ctx.eval(f"var viewerDisplay = {('flex' if viewer_open else 'none')!r};")
        ctx.eval(f"var modalDisplay = {('flex' if modal_open else 'none')!r};")
        ctx.eval(
            "var els = {"
            " 'tab-photos': { classList: { contains: function (c) { return c === 'active' && tabActive; } } },"
            " 'tab-day': { classList: { contains: function (c) { return c === 'active' && dayActive; } } },"
            " 'photoViewer': { style: { display: viewerDisplay } },"
            " 'facePreviewModal': { style: { display: 'none' } },"
            " 'photoShare': { style: { display: 'none' } },"
            " 'historyModal': { style: { display: 'none' } },"
            " 'crawlModal': { style: { display: 'none' } },"
            " 'adminLoginModal': { style: { display: 'none' } },"
            " 'vocModal': { style: { display: modalDisplay } }"
            " };"
        )
        ctx.eval("var document = { getElementById: function (id) { return els[id] || null; }, activeElement: null };")
        visible_ids = visible_ids if visible_ids is not None else [12]
        cells_js = ", ".join(
            f"{{ dataset: {{ id: '{i}' }}, closest: function (sel) {{ return sel === '.photo-cell[data-id]' ? this : null; }} }}"
            for i in visible_ids
        )
        ctx.eval(f"var visibleCells = [{cells_js}];")
        ctx.eval("function visiblePhotoCells() { return visibleCells; }")
        if active == "cell":
            # visibleCells[0] 을 포커스된 썸네일로
            ctx.eval("document.activeElement = visibleCells[0];")
        elif active == "outside-cell":
            ctx.eval("document.activeElement = { dataset: { id: '99' }, closest: function (sel) { return sel === '.photo-cell[data-id]' ? this : null; } };")
        elif active == "contenteditable":
            ctx.eval("document.activeElement = { isContentEditable: true, closest: function () { return null; } };")
        elif active == "input":
            ctx.eval("document.activeElement = { closest: function (sel) { return sel.indexOf('input') >= 0 ? this : null; } };")
        ctx.eval(_fn("photoThumbnailDeleteIds"))
        ctx.eval(_fn("onPhotoKeydown"))
        # onPhotoKeydown 이 부리는 나머지 함수들은 기록만 하는 빈 함수로
        ctx.eval(
            "var deletes = [];"
            "function bulkDeleteSelected(ids) { deletes.push(ids); }"
            "function closeFacePreview() {} function stepFacePreview() {}"
            "function closePhotoViewer() {} function stepPhotoViewer() {}"
            "function clearPhotoSelection() {} function trackPhotoClick() {}"
            "function openPhotoViewer() {} function selectOnlyPhoto() {}"
            "function selectPhotoRange() {} function photoCellToward() { return null; }"
        )
        return ctx

    @staticmethod
    def _event(key, target="plain", repeat=False):
        target_js = {
            "plain": "{ closest: function () { return null; }, isContentEditable: false }",
            "input": "{ closest: function (sel) { return sel.indexOf('input') >= 0 ? this : null; }, isContentEditable: false }",
            "contenteditable": "{ closest: function (sel) { return sel.indexOf('[contenteditable]') >= 0 ? this : null; }, isContentEditable: true }",
        }[target]
        return (
            f"var prevented = false; var ev = {{ key: {key!r}, repeat: {'true' if repeat else 'false'}, "
            f"defaultPrevented: false, isComposing: false, ctrlKey: false, metaKey: false, altKey: false, "
            f"shiftKey: false, target: {target_js}, preventDefault: function () {{ prevented = true; }} }};"
            "ev;"
        )

    @staticmethod
    def _json(ctx, expr):
        return json.loads(ctx.eval(f"JSON.stringify({expr})"))

    def test_helper_returns_selected_ids_first(self):
        ctx = self._ctx(selected=[3, 4], active="cell", visible_ids=[12])
        self.assertEqual(self._json(ctx, "photoThumbnailDeleteIds()"), [3, 4])

    def test_helper_returns_focused_cell_single_id(self):
        ctx = self._ctx(selected=[], active="cell", visible_ids=[12])
        self.assertEqual(self._json(ctx, "photoThumbnailDeleteIds()"), [12])

    def test_helper_rejects_when_viewer_open_or_other_tab(self):
        ctx = self._ctx(selected=[3], viewer_open=True)
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[3], active="cell", tab_active=False)
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[], active="contenteditable")
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[], active="outside-cell", visible_ids=[12])
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[3], active="cell", modal_open=True)
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[], active=None)
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))

    def test_delete_key_with_selection_calls_bulk_delete_and_prevents_default(self):
        ctx = self._ctx(selected=[5, 6], active=None)
        ctx.eval(self._event("Delete"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertTrue(ctx.eval("prevented"))
        self.assertEqual(self._json(ctx, "deletes[0]"), [5, 6])
        self.assertEqual(ctx.eval("deletes.length"), 1)

    def test_backspace_with_focused_cell_deletes_only_that_photo(self):
        ctx = self._ctx(selected=[], active="cell", visible_ids=[12])
        ctx.eval(self._event("Backspace"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertTrue(ctx.eval("prevented"))
        self.assertEqual(self._json(ctx, "deletes[0]"), [12])

    def test_input_focus_and_repeat_and_viewer_do_not_delete(self):
        ctx = self._ctx(selected=[7], active=None)
        ctx.eval(self._event("Delete", target="input"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)

        ctx = self._ctx(selected=[7], active=None)
        ctx.eval(self._event("Delete", repeat=True))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)

        ctx = self._ctx(selected=[7], active=None, viewer_open=True)
        ctx.eval(self._event("Delete"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)

    def test_no_selection_no_focused_cell_does_nothing(self):
        ctx = self._ctx(selected=[], active=None)
        ctx.eval(self._event("Delete"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)

    def test_non_admin_does_not_delete(self):
        # 선택 삭제 버튼이 보이지 않는 권한(비관리자)에서는 Delete 키가 삭제 확인 흐름을 부르지 않습니다
        ctx = self._ctx(selected=[5, 6], active=None, admin=False)
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx.eval(self._event("Delete"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)

    def test_day_photo_section_delete_key_with_selection(self):
        # 날짜 보기(#tab-day · 그날의 사진)에서 고른 사진이 있으면 Delete 키로 같은 삭제 흐름을 부릅니다
        ctx = self._ctx(selected=[21, 22], tab_active=False, day_active=True, visible_ids=[21, 22, 23])
        self.assertEqual(self._json(ctx, "photoThumbnailDeleteIds()"), [21, 22])
        ctx.eval(self._event("Delete"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertTrue(ctx.eval("prevented"))
        self.assertEqual(self._json(ctx, "deletes[0]"), [21, 22])
        self.assertEqual(ctx.eval("deletes.length"), 1)

    def test_day_photo_section_needs_selection_and_guards(self):
        # 날짜 보기에서는 선택된 사진이 있을 때만 (포커스된 1장만으로는 지우지 않습니다)
        ctx = self._ctx(selected=[], active="cell", tab_active=False, day_active=True, visible_ids=[21, 22])
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[21], tab_active=False, day_active=True, viewer_open=True, visible_ids=[21, 22])
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[21], tab_active=False, day_active=True, modal_open=True, visible_ids=[21, 22])
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        ctx = self._ctx(selected=[21], tab_active=False, day_active=True, visible_ids=[])
        self.assertIsNone(ctx.eval("photoThumbnailDeleteIds()"))
        # 날짜 보기에서도 입력란에 포커스가 있으면 가로채지 않습니다
        ctx = self._ctx(selected=[21], active="input", tab_active=False, day_active=True, visible_ids=[21])
        ctx.eval(self._event("Delete", target="input"))
        ctx.eval("onPhotoKeydown(ev)")
        self.assertFalse(ctx.eval("prevented"))
        self.assertEqual(ctx.eval("deletes.length"), 0)


if __name__ == "__main__":
    unittest.main()
