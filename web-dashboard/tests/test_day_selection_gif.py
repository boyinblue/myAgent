#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 그날보기·사진 탭 선택 → GIF 마법사 UI 회귀 테스트

- 하단 선택 막대 #photoSelAdmin 안에 '🎞 GIF'(#photoSelGif) 버튼이 다운로드·내보내기 뒤에 있고,
  관리자이고 GIF 재료(동영상·움직이는 GIF·WEBP·PNG 제외)가 2장 이상일 때만 활성화됩니다.
- openGifWizardFromSelection(): 고른 사진에서 동영상·움직이는 이미지를 빼고 세어
  imageIds 가 2장 미만이면 토스트로 안내하고 멈추며, 2장 이상이면 첫 이미지를 대표로
  기존 4단계 마법사 openBurstWizardForPhotos(imageIds, keepId, videoCount, animatedCount) 를 엽니다.
- 모바일 그날보기 사진 헤더에 day-btn '선택' 토글(#dayPhotoPickBtn)이 모든 사용자에게 렌더되고,
  setPhotoPickMode() 가 #photoPickBtn 과 함께 문구(선택↔취소)·aria-pressed·.on 을 동기화합니다.
- 키보드 안전 가드: onPhotoKeydown 은 burstWizardModal 이 열려 있으면 Esc 로만 닫고,
  photoThumbnailDeleteIds 는 burstWizardModal 을 modalOpen 에 넣어 뒤 선택 사진을 지우지 않습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_day_selection_gif.py' -v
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

import app as dashboard_app  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _render(is_admin):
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


def _body_markup(html):
    script_at = html.index("<script>\n")
    style_end = html[:script_at].index("</style>")
    return html[style_end:script_at]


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


# ---------------------------------------------------------------- 1. 마크업·CSS


class DaySelectionGifMarkupTest(unittest.TestCase):
    def test_gif_button_inside_admin_span_after_download_and_export(self):
        bulk = TEMPLATE[TEMPLATE.index('id="photoSelBar"'):TEMPLATE.index('id="photoViewer"')]
        admin_at = bulk.index('id="photoSelAdmin"')
        gif_at = bulk.index('id="photoSelGif"')
        # 다운로드·내보내기는 누구나(관리자 구역보다 앞), GIF 는 관리자 구역(#photoSelAdmin) 안
        self.assertLess(bulk.index('id="photoSelDownload"'), admin_at)
        self.assertLess(bulk.index('id="photoSelExport"'), admin_at)
        self.assertLess(admin_at, gif_at)
        self.assertLess(gif_at, bulk.index("</span>", admin_at), "photoSelGif 가 photoSelAdmin span 밖에 있습니다")
        btn_start = bulk.rindex("<button", 0, gif_at)
        btn_end = bulk.index("</button>", gif_at) + len("</button>")
        btn_html = bulk[btn_start:btn_end]
        self.assertIn('type="button"', btn_html)
        self.assertIn('id="photoSelGif"', btn_html)
        self.assertIn('onclick="openGifWizardFromSelection()"', btn_html)
        self.assertIn('title="선택한 사진으로 GIF 만들기"', btn_html)
        self.assertIn("🎞 GIF", btn_html)
        # 서버 템플릿에서도 관리자 블록 안에 있습니다
        gif_idx = TEMPLATE.index('id="photoSelGif"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, gif_idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, gif_idx)
        self.assertLess(gif_idx, close_if, "photoSelGif 가 관리자 블록 안에 없습니다")

    def test_day_header_pick_toggle_rendered_for_all_users(self):
        for is_admin in (True, False):
            with self.subTest(is_admin=is_admin):
                body = _body_markup(_render(is_admin))
                day = body[body.index('id="tab-day"'):]
                m = re.search(r'<button[^>]*id="dayPhotoPickBtn"[^>]*>([^<]*)</button>', day)
                self.assertIsNotNone(m, "그날보기 헤더에 dayPhotoPickBtn 이 없습니다")
                tag = m.group(0)
                self.assertIn("day-btn", tag)
                self.assertIn("day-pick-toggle", tag)
                self.assertIn('onclick="togglePhotoPickMode()"', tag)
                self.assertIn('aria-pressed="false"', tag)
                self.assertEqual(m.group(1), "선택")
                # 📷 그날의 사진 헤더(day-photo-head-actions) 안, 전체 버튼 앞
                head_at = day.index("day-photo-head-actions")
                pick_at = day.index('id="dayPhotoPickBtn"')
                self.assertLess(head_at, pick_at)
                self.assertLess(pick_at, day.index('id="dayPhotoSelectAllBtn"'))
                self.assertLess(pick_at, day.index("</span></h3>", head_at))

    def test_day_pick_toggle_hidden_on_desktop_and_shown_on_mobile(self):
        self.assertIn("#tab-day .day-btn.day-pick-toggle { display: none; }", STYLE)
        self.assertIn("#tab-day .day-btn.day-pick-toggle.on {", STYLE)
        self.assertIn("background: var(--accent-solid);", STYLE[STYLE.index("#tab-day .day-btn.day-pick-toggle.on {"):])
        mobile = _media_block(STYLE, "@media (max-width: 768px) {")
        self.assertIn("#tab-day .day-btn.day-pick-toggle { display: inline-flex; }", mobile)


# ---------------------------------------------------------------- 2. 스크립트 배선


class DaySelectionGifScriptTest(unittest.TestCase):
    def test_open_gif_wizard_from_selection_wiring(self):
        fn = _fn("openGifWizardFromSelection")
        self.assertIn("[...photoState.selected]", fn)
        self.assertIn("photoIsVideoItem(pid)", fn)
        self.assertIn("photoIsAnimatedImageItem(pid)", fn)
        self.assertIn("const videoCount =", fn)
        self.assertIn("const animatedCount =", fn)
        self.assertIn("const imageIds =", fn)
        self.assertIn("if (imageIds.length < 2)", fn)
        self.assertIn("showPhotoToast(", fn)
        self.assertIn("return;", fn)
        self.assertIn("const keepId = imageIds[0];", fn)
        self.assertIn("openBurstWizardForPhotos(imageIds, keepId, videoCount, animatedCount);", fn)
        # 기존 우클릭 메뉴 경로는 그대로 남아 있습니다
        menu = _fn("onPhotoContextMenu")
        self.assertIn("openBurstWizardForPhotos(imageIds, keepId, videoCount, animatedCount)", menu)
        self.assertIn("const keepId = imageIds.includes(id) ? id : imageIds[0];", menu)

    def test_update_photo_sel_bar_has_gif_enable_condition(self):
        bar = _fn("updatePhotoSelBar")
        self.assertIn("photoSelGif", bar)
        self.assertIn("const gifCount = [...photoState.selected].filter((pid) => !photoIsVideoItem(pid) && !photoIsAnimatedImageItem(pid)).length;", bar)
        self.assertIn("const canGif = !!photoState.admin && gifCount >= 2;", bar)
        self.assertIn("selGif.disabled = !canGif;", bar)
        self.assertIn("selGif.setAttribute('aria-disabled'", bar)
        self.assertIn("selGif.title =", bar)

    def test_set_photo_pick_mode_syncs_day_button(self):
        fn = _fn("setPhotoPickMode")
        self.assertIn("document.getElementById('dayPhotoPickBtn')", fn)
        self.assertIn("dayBtn.classList.toggle('on', active)", fn)
        self.assertIn("dayBtn.setAttribute('aria-pressed', active ? 'true' : 'false')", fn)
        self.assertIn("dayBtn.textContent = active ? '취소' : '선택'", fn)
        self.assertIn("if (dayBtn) {", fn)
        # 기존 툴바 버튼 동작은 그대로
        self.assertIn("btn.classList.toggle('active', active)", fn)
        self.assertIn("btn.textContent = active ? '취소' : '선택'", fn)

    def test_keyboard_guards_include_burst_wizard_modal(self):
        keydown = _fn("onPhotoKeydown")
        self.assertIn("if (shown('burstWizardModal'))", keydown)
        self.assertIn("closeBurstWizard()", keydown)
        guard = keydown[keydown.index("if (shown('burstWizardModal'))"):]
        line = guard[:guard.index("\n")]
        self.assertIn("ev.key === 'Escape'", line)
        self.assertIn("ev.preventDefault()", line)
        self.assertIn("return;", line)
        del_ids = _fn("photoThumbnailDeleteIds")
        m = re.search(r"const modalOpen = \[(.*?)\]\s*\.some", del_ids, flags=re.S)
        self.assertIsNotNone(m)
        self.assertIn("'burstWizardModal'", m.group(1))


# ---------------------------------------------------------------- 3. 동작 (quickjs)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class OpenGifWizardFromSelectionBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(r"""
          var photoState = { admin: true, selected: new Set(), items: {} };
          var document = { querySelector: function () { return null; } };
          var toasts = [];
          var wizCalls = [];
          function showPhotoToast(msg) { toasts.push(String(msg)); }
          function openBurstWizardForPhotos() { wizCalls.push(Array.prototype.slice.call(arguments)); }
        """)
        ctx.eval(_fn("photoIsVideoItem"))
        ctx.eval(_fn("photoIsAnimatedImageItem"))
        ctx.eval(_fn("openGifWizardFromSelection"))
        return ctx

    def test_excludes_videos_and_animated_images_and_opens_wizard(self):
        ctx = self._ctx()
        ctx.eval("""
          photoState.items = {
            1: { id: 1, media_type: 'image', format: 'JPEG', is_animated: 0 },
            2: { id: 2, media_type: 'image', format: 'HEIC', is_animated: 0 },
            3: { id: 3, media_type: 'video', format: 'MP4', is_animated: 0 },
            4: { id: 4, media_type: 'image', format: 'gif', is_animated: 1 },
            5: { id: 5, media_type: 'image', format: 'WEBP', is_animated: 1 },
            6: { id: 6, media_type: 'image', format: 'PNG', is_animated: 1 }
          };
          photoState.selected = new Set([3, 4, 1, 2, 5]);
          toasts = []; wizCalls = [];
          openGifWizardFromSelection();
        """)
        calls = json.loads(ctx.eval("JSON.stringify(wizCalls)"))
        # 동영상 1장·움직이는 GIF 2장 제외 → 이미지 [1,2], 대표 1, videoCount 1, animatedCount 2
        self.assertEqual(calls, [[[1, 2], 1, 1, 2]])
        self.assertEqual(json.loads(ctx.eval("JSON.stringify(toasts)")), [])

    def test_keep_is_first_selected_image(self):
        ctx = self._ctx()
        ctx.eval("""
          photoState.items = {
            2: { id: 2, media_type: 'image', format: 'JPEG', is_animated: 0 },
            3: { id: 3, media_type: 'video', format: 'MP4', is_animated: 0 },
            5: { id: 5, media_type: 'image', format: 'JPEG', is_animated: 0 }
          };
          photoState.selected = new Set([3, 5, 2]);
          toasts = []; wizCalls = [];
          openGifWizardFromSelection();
        """)
        self.assertEqual(json.loads(ctx.eval("JSON.stringify(wizCalls)")), [[[5, 2], 5, 1, 0]])

    def test_blocks_under_two_images_with_toast(self):
        ctx = self._ctx()
        ctx.eval("""
          photoState.items = {
            1: { id: 1, media_type: 'image', format: 'JPEG', is_animated: 0 },
            3: { id: 3, media_type: 'video', format: 'MP4', is_animated: 0 },
            4: { id: 4, media_type: 'image', format: 'GIF', is_animated: 1 }
          };
          photoState.selected = new Set([1, 3, 4]);
          toasts = []; wizCalls = [];
          openGifWizardFromSelection();
        """)
        self.assertEqual(ctx.eval("wizCalls.length"), 0)
        toast = json.loads(ctx.eval("JSON.stringify(toasts)"))[0]
        self.assertIn("두 장 이상", toast)
        self.assertIn("동영상 1장", toast)
        self.assertIn("움직이는 GIF 1장", toast)

    def test_static_format_with_is_animated_flag_is_not_excluded(self):
        # MPO·ARW 처럼 정지 사진인데 is_animated=1 인 사진은 서버와 같게 GIF 재료로 셉니다
        ctx = self._ctx()
        ctx.eval("""
          photoState.items = {
            7: { id: 7, media_type: 'image', format: 'ARW', is_animated: 1 },
            8: { id: 8, media_type: 'image', format: 'JPEG', is_animated: 0 }
          };
          photoState.selected = new Set([7, 8]);
          toasts = []; wizCalls = [];
          openGifWizardFromSelection();
        """)
        self.assertEqual(json.loads(ctx.eval("JSON.stringify(wizCalls)")), [[[7, 8], 7, 0, 0]])

    def test_empty_selection_and_non_admin_are_blocked(self):
        ctx = self._ctx()
        ctx.eval("""
          photoState.items = {
            2: { id: 2, media_type: 'image', format: 'JPEG', is_animated: 0 },
            5: { id: 5, media_type: 'image', format: 'JPEG', is_animated: 0 }
          };
          photoState.selected = new Set();
          toasts = []; wizCalls = [];
          openGifWizardFromSelection();
        """)
        self.assertEqual(ctx.eval("wizCalls.length"), 0)
        self.assertIn("먼저", json.loads(ctx.eval("JSON.stringify(toasts)"))[0])
        ctx.eval("""
          photoState.admin = false; photoState.selected = new Set([5, 2]); wizCalls = []; toasts = [];
          openGifWizardFromSelection();
        """)
        self.assertEqual(ctx.eval("wizCalls.length"), 0)
        self.assertEqual(ctx.eval("toasts.length"), 0)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class UpdatePhotoSelBarGifBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(r"""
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
          function __mkButton() {
            return { textContent: '', title: '', disabled: false, attrs: {}, style: {}, classList: __mkClassList(),
              setAttribute: function (k, v) { this.attrs[k] = String(v); } };
          }
          var __els = {
            photoSelBar: { classList: __mkClassList() },
            photoSelCount: { textContent: '' },
            photoSelAdmin: { style: { display: 'none' } },
            photoSelExport: { style: { display: 'none' } },
            photoSelGif: __mkButton(),
            dayPhotoSelectAllBtn: __mkButton()
          };
          var document = {
            body: { classList: __mkClassList() },
            getElementById: function (id) { return __els[id] || null; },
            querySelector: function () { return null; },
            querySelectorAll: function () { return []; }
          };
          function photoShareFilesSupported() { return false; }
          var photoState = { admin: true, selected: new Set(), items: {} };
          function __items() {
            return {
              1: { id: 1, media_type: 'image', format: 'JPEG', is_animated: 0 },
              2: { id: 2, media_type: 'image', format: 'HEIC', is_animated: 0 },
              3: { id: 3, media_type: 'video', format: 'MP4', is_animated: 0 },
              4: { id: 4, media_type: 'image', format: 'GIF', is_animated: 1 },
              5: { id: 5, media_type: 'image', format: 'PNG', is_animated: 1 }
            };
          }
        """)
        ctx.eval(_fn("photoIsVideoItem"))
        ctx.eval(_fn("photoIsAnimatedImageItem"))
        ctx.eval(_fn("updatePhotoSelBar"))
        ctx.eval(_fn("updateDayPhotoSelectAllBtn"))
        return ctx

    def _bar(self, ctx, admin, selected):
        ctx.eval(
            f"photoState.admin = {'true' if admin else 'false'}; photoState.items = __items(); "
            f"photoState.selected = new Set({json.dumps(selected)}); updatePhotoSelBar();"
        )
        return json.loads(ctx.eval(
            "JSON.stringify({disabled: __els.photoSelGif.disabled, aria: __els.photoSelGif.attrs['aria-disabled'], title: __els.photoSelGif.title})"
        ))

    def test_enabled_only_with_two_or_more_gif_images(self):
        ctx = self._ctx()
        on = self._bar(ctx, True, [1, 2])
        self.assertFalse(on["disabled"])
        self.assertEqual(on["aria"], "false")
        self.assertIn("2장", on["title"])

        # 동영상·움직이는 GIF·WEBP·PNG 애니메이션은 GIF 재료로 세지 않습니다
        mixed = self._bar(ctx, True, [1, 2, 3, 4, 5])
        self.assertFalse(mixed["disabled"])
        self.assertIn("2장", mixed["title"])

        one = self._bar(ctx, True, [1])
        self.assertTrue(one["disabled"])
        self.assertEqual(one["aria"], "true")
        self.assertIn("두 장 이상", one["title"])

        one_with_excluded = self._bar(ctx, True, [1, 3, 4, 5])
        self.assertTrue(one_with_excluded["disabled"])

        only_animated = self._bar(ctx, True, [4, 5])
        self.assertTrue(only_animated["disabled"])

        non_admin = self._bar(ctx, False, [1, 2])
        self.assertTrue(non_admin["disabled"])


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class SetPhotoPickModeSyncBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(r"""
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
            return { textContent: text || '', title: '', attrs: {}, classList: __mkClassList(),
              setAttribute: function (k, v) { this.attrs[k] = String(v); } };
          }
          var __els = { photoPickBtn: __mkButton('선택'), dayPhotoPickBtn: __mkButton('선택') };
          var document = {
            body: { classList: __mkClassList() },
            getElementById: function (id) { return __els[id] || null; }
          };
        """)
        self.ctx.eval(_fn("setPhotoPickMode"))

    def test_on_off_syncs_toolbar_and_day_header_buttons(self):
        c = self.ctx
        c.eval("setPhotoPickMode(true);")
        for bid in ("photoPickBtn", "dayPhotoPickBtn"):
            self.assertEqual(c.eval(f"__els.{bid}.textContent"), "취소")
            self.assertEqual(c.eval(f"__els.{bid}.attrs['aria-pressed']"), "true")
            self.assertEqual(c.eval(f"__els.{bid}.attrs['aria-label']"), "선택 모드 끄기")
        self.assertTrue(c.eval("__els.photoPickBtn.classList.contains('active')"))
        self.assertTrue(c.eval("__els.dayPhotoPickBtn.classList.contains('on')"))
        self.assertTrue(c.eval("document.body.classList.contains('photo-pick')"))

        c.eval("setPhotoPickMode(false);")
        for bid in ("photoPickBtn", "dayPhotoPickBtn"):
            self.assertEqual(c.eval(f"__els.{bid}.textContent"), "선택")
            self.assertEqual(c.eval(f"__els.{bid}.attrs['aria-pressed']"), "false")
            self.assertEqual(c.eval(f"__els.{bid}.attrs['aria-label']"), "여러 장 선택 모드")
        self.assertFalse(c.eval("__els.photoPickBtn.classList.contains('active')"))
        self.assertFalse(c.eval("__els.dayPhotoPickBtn.classList.contains('on')"))
        self.assertFalse(c.eval("document.body.classList.contains('photo-pick')"))


if __name__ == "__main__":
    unittest.main()
