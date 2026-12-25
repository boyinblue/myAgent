#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖱 우클릭 사진 메뉴(#photoMenu)와 하단 선택 메뉴 막대(#photoSelBar) 겹침 회귀 테스트

- 우클릭 메뉴가 열려 있는 동안에는 body.photo-menu-open 으로 #photoSelBar 를 숨깁니다.
- closePhotoMenu() 가 메뉴를 지우면서 body.photo-menu-open 도 뺍니다 (선택이 남아 있으면
  .photo-sel-bar.show 가 그대로 다시 보입니다).
- #photoMenu 의 z-index 는 #photoSelBar 보다 높고, max-height 는 calc(100vh - 16px) · overflow-y: auto 로
  작은 화면에서도 맨 아래 '삭제' 줄까지 잘리지 않게 스크롤됩니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_menu_selbar_overlap.py' -v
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


def _css_block(selector):
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{selector} CSS 규칙을 찾지 못했습니다")
    return m.group(1)


class PhotoMenuSelBarOverlapTemplateTest(unittest.TestCase):
    def test_sel_bar_hidden_while_photo_menu_open(self):
        self.assertIn("body.photo-menu-open #photoSelBar { display: none; }", TEMPLATE)
        opener = _fn("openPhotoMenu")
        self.assertIn("document.body.classList.add('photo-menu-open')", opener)
        # 메뉴를 붙인 뒤에(body 에 올린 다음) 클래스를 답니다
        self.assertLess(opener.index("document.body.appendChild(menu);"),
                        opener.index("document.body.classList.add('photo-menu-open')"))
        closer = _fn("closePhotoMenu")
        self.assertIn("document.getElementById('photoMenu')?.remove();", closer)
        self.assertIn("document.body.classList.remove('photo-menu-open')", closer)

    def test_menu_stacks_above_sel_bar_and_scrolls_when_screen_is_short(self):
        menu = _css_block(".photo-menu")
        bar = _css_block(".photo-sel-bar")
        menu_z = int(re.search(r"z-index:\s*(\d+)", menu).group(1))
        bar_z = int(re.search(r"z-index:\s*(\d+)", bar).group(1))
        self.assertGreater(menu_z, bar_z)
        self.assertIn("max-height: calc(100vh - 16px)", menu)
        self.assertIn("overflow-y: auto", menu)
        # 선택 막대는 .show 일 때만 보이고, 우클릭 메뉴 숨김 규칙은 별도 클래스로만 꺼집니다
        self.assertIn(".photo-sel-bar.show { display: flex; }", TEMPLATE)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class PhotoMenuSelBarOverlapBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(
            "var bodyClasses = new Set(); var appended = 0; var removed = 0; var menuEl = null;\n"
            "var document = {\n"
            "  body: {\n"
            "    classList: {\n"
            "      add: function (c) { bodyClasses.add(c); },\n"
            "      remove: function (c) { bodyClasses.delete(c); },\n"
            "      contains: function (c) { return bodyClasses.has(c); }\n"
            "    },\n"
            "    appendChild: function (el) { appended += 1; menuEl = el; }\n"
            "  },\n"
            "  getElementById: function (id) { return id === 'photoMenu' && menuEl ? menuEl : null; },\n"
            "  createElement: function () { return {\n"
            "    id: '', className: '', style: {}, dataset: {}, tabIndex: 0,\n"
            "    setAttribute: function () {}, appendChild: function () {},\n"
            "    addEventListener: function () {}, querySelectorAll: function () { return []; },\n"
            "    getBoundingClientRect: function () { return { width: 200, height: 300 }; },\n"
            "    focus: function () {},\n"
            "    remove: function () { removed += 1; if (menuEl === this) menuEl = null; }\n"
            "  }; },\n"
            "  documentElement: { clientWidth: 1000 },\n"
            "  addEventListener: function () {}\n"
            "};\n"
            "var window = { innerHeight: 800 };\n"
            "function escapeHtml(s) { return String(s); }\n"
            "function copySvg() { return ''; }\n"
        )
        ctx.eval(_fn("openPhotoMenu"))
        ctx.eval(_fn("closePhotoMenu"))
        return ctx

    def test_open_adds_body_class_and_close_removes_it_and_menu(self):
        ctx = self._ctx()
        ctx.eval("openPhotoMenu({ x: 10, y: 10 }, [], '')")
        self.assertTrue(ctx.eval("bodyClasses.has('photo-menu-open')"))
        self.assertEqual(ctx.eval("appended"), 1)
        ctx.eval("closePhotoMenu()")
        self.assertFalse(ctx.eval("bodyClasses.has('photo-menu-open')"))
        self.assertEqual(ctx.eval("removed"), 1)
        # 다시 닫아도 안전하고 클래스는 꺼진 상태 그대로입니다
        ctx.eval("closePhotoMenu()")
        self.assertFalse(ctx.eval("bodyClasses.has('photo-menu-open')"))

    def test_opening_again_keeps_class_and_replaces_old_menu(self):
        ctx = self._ctx()
        ctx.eval("openPhotoMenu({ x: 10, y: 10 }, [], '')")
        ctx.eval("openPhotoMenu({ x: 20, y: 20 }, [], '')")
        self.assertTrue(ctx.eval("bodyClasses.has('photo-menu-open')"))
        self.assertEqual(ctx.eval("removed"), 1)   # 앞 메뉴는 닫힘
        self.assertEqual(ctx.eval("appended"), 2)


if __name__ == "__main__":
    unittest.main()
