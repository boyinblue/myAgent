#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖱 우클릭 사진 메뉴 '🎞️ GIF 만들기' · 빈 곳 클릭으로 사진 선택 해제 회귀 테스트

- #photoMenu 의 '🎞️ GIF 만들기' 는 관리자이고 고른 사진 중 이미지가 2장 이상일 때만 뜨고,
  기존 4단계 GIF 마법사(openBurstWizardForPhotos)를 photo_ids 로 엽니다.
  동영상이 섞이면 빼고 안내, 우클릭한 사진을 대표(keep_id) 기본값으로, 아니면 첫 이미지로.
- 선택된 사진이 있을 때 사진 칸·컨트롤이 아닌 빈 곳을 왼쪽 클릭하면 clearPhotoSelection() 으로 해제합니다.
  사진 칸(.photo-cell)·#photoSelBar·#photoMenu·#photoViewer·열린 모달·각종 컨트롤, Ctrl/Shift/Meta 클릭,
  텍스트 드래그 선택 직후, 모바일 스와이프 선택 직후는 보호합니다. 우클릭(contextmenu)은 해제하지 않습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_context_gif_and_empty_click.py' -v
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


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _empty_click_block():
    start = TEMPLATE.index("const PHOTO_SELECTION_KEEP_SELECTOR = [")
    end = TEMPLATE.index("document.addEventListener('click', onEmptyAreaClickClearPhotoSelection);", start)
    return TEMPLATE[start:end + len("document.addEventListener('click', onEmptyAreaClickClearPhotoSelection);")]


class PhotoContextGifMenuTemplateTest(unittest.TestCase):
    def test_menu_shows_gif_item_only_for_admin_with_two_or_more_images(self):
        menu = _fn("onPhotoContextMenu")
        self.assertIn("photoIsVideoItem", menu)
        self.assertIn("GIF 만들기", menu)
        self.assertIn("openBurstWizardForPhotos", menu)
        # 관리자 블록 안에서 이미지 2장 이상일 때만 항목을 넣습니다
        admin_at = menu.index("if (admin) {")
        gif_at = menu.index("openBurstWizardForPhotos")
        self.assertGreater(gif_at, admin_at)
        self.assertIn("const imageIds = ids.filter((pid) => !photoIsVideoItem(pid) && !photoIsAnimatedImageItem(pid));", menu)
        self.assertIn("if (imageIds.length >= 2) {", menu)
        # 우클릭한 사진이 선택 목록 안의 이미지면 그 사진을 대표로, 아니면 첫 이미지로
        self.assertIn("const keepId = imageIds.includes(id) ? id : imageIds[0];", menu)
        self.assertIn("openBurstWizardForPhotos(imageIds, keepId, videoCount, animatedCount)", menu)
        self.assertIn("동영상 ${videoCount}장", menu)
        self.assertIn("움직이는 GIF ${animatedCount}장", menu)
        # 우클릭(contextmenu)은 선택을 해제하지 않습니다
        self.assertNotIn("clearPhotoSelection", menu)

    def test_selection_wizard_reuses_four_step_wizard_with_photo_ids(self):
        opener = _fn("openBurstWizardForPhotos")
        self.assertIn("selection: true", opener)
        self.assertIn("gi: null", opener)
        # 대표 기본값: 우클릭한 사진이 목록에 있으면 그 사진, 아니면 첫 사진(촬영 시각 순 정렬 후)
        self.assertIn("const keep = photos.some((p) => p.id === Number(keepId)) ? Number(keepId) : photos[0].id;", opener)
        self.assertIn("BURST_WIZARD_MAX_FRAMES", opener)
        self.assertIn("setBurstWizardTitle(true)", opener)
        self.assertIn("alert('GIF 를 만들려면 사진을 두 장 이상 골라야 합니다.')", opener)
        # 기존 4단계 렌더러·폴더 불러오기를 그대로 씁니다
        self.assertIn("renderBurstWizard()", opener)
        self.assertIn("loadBurstWizardFolders()", opener)
        step1 = _fn("burstWizardStep1Html")
        self.assertIn("excludedVideos", step1)
        self.assertIn("excludedAnimated", step1)
        self.assertIn("trimmedCount", step1)
        # 움직이는 GIF(WEBP·PNG 애니메이션 포함)는 서버(photo_burst.can_be_gif_material)와 같은 기준으로 고릅니다
        self.assertIn("function photoIsAnimatedImageItem(pid)", TEMPLATE)
        self.assertIn("fmt === 'GIF' || fmt === 'WEBP' || fmt === 'PNG'", _fn("photoIsAnimatedImageItem"))
        run = _fn("runBurstWizard")
        self.assertIn("burstWizard.selection", run)
        self.assertIn("photo_ids: ids", run)
        self.assertIn("keep_id: w.keep", run)
        self.assertIn("size: val('photoBurstSize')", run)
        self.assertIn("frame_ms: w.frameMs", run)
        # 묶음 마법사는 기존 ids 경로를 그대로 씁니다
        self.assertIn("max_distance: val('photoDistance')", run)
        self.assertIn("selection: false", _fn("openBurstWizard"))


class EmptyAreaClickSelectionTemplateTest(unittest.TestCase):
    def test_empty_click_listener_uses_existing_clear_and_guards(self):
        block = _empty_click_block()
        self.assertIn("document.addEventListener('click', onEmptyAreaClickClearPhotoSelection);", block)
        fn = _fn("onEmptyAreaClickClearPhotoSelection")
        self.assertIn("clearPhotoSelection();", fn)
        self.assertIn("ev.ctrlKey || ev.metaKey || ev.shiftKey", fn)
        self.assertIn("photoHasTextSelection()", fn)
        self.assertIn("photoState.dragClickSuppress", fn)
        self.assertIn("photoState.selected", fn)
        for sel in (".photo-cell", ".photo-card", ".day-photo-tile", "#photoSelBar", "#photoMenu", "#photoViewer",
                    ".modal-overlay", "[role=\"dialog\"]", "[role=\"menu\"]", "[role=\"button\"]",
                    "'button'", "'a'", "'input'", "'select'", "'textarea'", "'label'", "'summary'"):
            with self.subTest(sel=sel):
                self.assertIn(sel, block)
        # 우클릭·키보드 Esc·✕ 버튼 로직은 그대로 있습니다
        self.assertIn("onclick=\"clearPhotoSelection()\"", TEMPLATE)
        self.assertIn("else if (ev.key === 'Escape') {\n      clearPhotoSelection();", TEMPLATE)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class EmptyAreaClickBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(
            "var selectionState = { collapsed: true, text: '' };\n"
            "var docListeners = {};\n"
            "var window = {\n"
            "  getSelection: function () { return { isCollapsed: selectionState.collapsed, toString: function () { return selectionState.text; } }; },\n"
            "  performance: { now: function () { return 1000; } }\n"
            "};\n"
            "var performance = window.performance;\n"
            "var document = { addEventListener: function (t, fn) { docListeners[t] = fn; } };\n"
            "var photoState = { selected: new Set(), dragClickSuppress: 0 };\n"
            "var cleared = 0;\n"
            "function clearPhotoSelection() { cleared += 1; photoState.selected.clear(); }\n"
            "function matchesOne(el, tok) {\n"
            "  for (var i = 0; i < tok.length; i++) {}\n"
            "  var m = /^\\[role=\"([^\"]+)\"\\]$/.exec(tok);\n"
            "  if (m) return el.role === m[1];\n"
            "  if (tok === '[contenteditable]') return !!el.contenteditable;\n"
            "  if (tok.charAt(0) === '.') return (' ' + el.classes + ' ').indexOf(' ' + tok.slice(1) + ' ') >= 0;\n"
            "  if (tok.charAt(0) === '#') return el.id === tok.slice(1);\n"
            "  return el.tag === tok;\n"
            "}\n"
            "function makeEl(spec) {\n"
            "  var el = { tag: spec.tag || 'div', id: spec.id || '', classes: spec.classes || '', role: spec.role || '', contenteditable: !!spec.contenteditable };\n"
            "  el.closest = function (sel) {\n"
            "    var parts = sel.split(',');\n"
            "    for (var i = 0; i < parts.length; i++) { if (matchesOne(el, parts[i].trim())) return el; }\n"
            "    return null;\n"
            "  };\n"
            "  return el;\n"
            "}\n"
            "function click(targetSpec, opts) {\n"
            "  var ev = Object.assign({ button: 0, target: makeEl(targetSpec || {}) }, opts || {});\n"
            "  docListeners.click(ev);\n"
            "}\n"
            "function down() { docListeners.pointerdown({ button: 0 }); }\n"
            "function reset(n) { cleared = 0; photoState.selected = new Set(); for (var i = 0; i < (n || 2); i++) photoState.selected.add(i + 1);\n"
            "  photoState.dragClickSuppress = 0; selectionState.collapsed = true; selectionState.text = ''; }\n"
        )
        ctx.eval(_empty_click_block())
        return ctx

    def test_clicking_empty_area_clears_selection(self):
        ctx = self._ctx()
        ctx.eval("reset(2); click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 1)
        self.assertEqual(ctx.eval("photoState.selected.size"), 0)

    def test_protected_targets_keep_selection(self):
        ctx = self._ctx()
        cases = [
            {"tag": "div", "classes": "photo-cell"},
            {"tag": "div", "classes": "photo-card"},
            {"tag": "div", "classes": "day-photo-tile"},
            {"tag": "div", "id": "photoSelBar", "classes": "photo-sel-bar show"},
            {"tag": "div", "id": "photoMenu", "classes": "photo-menu"},
            {"tag": "div", "id": "photoViewer", "classes": "photo-viewer"},
            {"tag": "div", "classes": "modal-overlay burst-wizard-modal", "role": "dialog"},
            {"tag": "button"},
            {"tag": "a"},
            {"tag": "select"},
            {"tag": "input"},
            {"tag": "label"},
            {"tag": "summary"},
            {"tag": "span", "role": "button"},
        ]
        import json
        for spec in cases:
            with self.subTest(spec=spec):
                ctx.eval(f"reset(2); click({json.dumps(spec)});")
                self.assertEqual(ctx.eval("cleared"), 0, spec)
                self.assertEqual(ctx.eval("photoState.selected.size"), 2)

    def test_modifier_keys_and_other_buttons_keep_selection(self):
        ctx = self._ctx()
        for opts in ({"ctrlKey": True}, {"metaKey": True}, {"shiftKey": True}, {"button": 2}):
            with self.subTest(opts=opts):
                import json
                ctx.eval(f"reset(2); click({{ tag: 'div' }}, {json.dumps(opts)});")
                self.assertEqual(ctx.eval("cleared"), 0)

    def test_text_drag_selection_and_touch_drag_guard_keep_selection(self):
        ctx = self._ctx()
        # 마우스로 텍스트를 긁은 직후의 click: pointerdown 때 이미 선택이 있었음
        ctx.eval("reset(2); selectionState.collapsed = false; selectionState.text = 'hello'; down();"
                 " selectionState.collapsed = true; selectionState.text = ''; click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 0)
        # 아직 텍스트가 선택돼 있으면 해제하지 않음
        ctx.eval("reset(2); selectionState.collapsed = false; selectionState.text = 'abc'; click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 0)
        # 모바일 스와이프 선택 직후의 click(dragClickSuppress)은 한 번 무시하고, 다음 빈 클릭은 해제
        ctx.eval("reset(2); photoState.dragClickSuppress = 5000; click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 0)
        ctx.eval("click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 1)

    def test_no_selection_does_nothing(self):
        ctx = self._ctx()
        ctx.eval("cleared = 0; photoState.selected = new Set(); click({ tag: 'div' });")
        self.assertEqual(ctx.eval("cleared"), 0)


class VideoDoubleClickAutoplayTemplateTest(unittest.TestCase):
    def test_video_double_click_sets_one_shot_autoplay_flag(self):
        dbl = _fn("onPhotoDblClick")
        self.assertIn("photoState.autoplayOnOpen = !!((item && item.media_type === 'video')", dbl)
        self.assertIn("el.querySelector('.photo-video-badge')", dbl)
        self.assertIn("openPhotoViewer(id);", dbl)
        self.assertLess(dbl.index("photoState.autoplayOnOpen"), dbl.index("openPhotoViewer(id);"))
        # 이미지 더블클릭일 때는 false 가 되어 자동재생되지 않습니다
        self.assertIn("function photoIsVideoItem(pid)", TEMPLATE)
        self.assertIn("autoplayOnOpen: false", TEMPLATE)

    def test_open_viewer_consumes_flag_once_and_passes_to_video(self):
        opener = _fn("openPhotoViewer")
        self.assertIn("const autoplay = !!photoState.autoplayOnOpen;", opener)
        self.assertIn("photoState.autoplayOnOpen = false;", opener)
        self.assertIn("showViewerVideo(d, autoplay);", opener)
        self.assertLess(opener.index("const autoplay = !!photoState.autoplayOnOpen;"),
                        opener.index("photoState.autoplayOnOpen = false;"))
        # 이전/다음으로 넘길 때는 플래그를 세우지 않습니다
        step = _fn("stepPhotoViewer")
        self.assertIn("openPhotoViewer(target);", step)
        self.assertNotIn("autoplayOnOpen", step)
        # 다른 열기 경로(단일 클릭·키보드·크게 보기)도 플래그를 세우지 않습니다
        click = _fn("onPhotoClick")
        self.assertNotIn("autoplayOnOpen", click)

    def test_show_viewer_video_plays_quietly_without_forcing_mute(self):
        fn = _fn("showViewerVideo")
        self.assertIn("function showViewerVideo(d, autoplay = false)", fn)
        self.assertIn("v.play()", fn)
        self.assertIn("p.catch(() => {})", fn)
        self.assertNotIn("muted = true", fn)
        self.assertNotIn("v.muted", fn)
        # 호환 변환 재생 경로(playCompatVideo)도 같은 play 클록처를 씁니다
        self.assertIn("const play = (src, isCompat = false) => {", fn)


if __name__ == "__main__":
    unittest.main()
