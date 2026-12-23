#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🌙 myAgent 미니멀 라이트 · 다크 모드 테마 UI 회귀 테스트

1) static/theme.css — 라이트(:root) · 다크([data-theme="dark"]) 디자인 토큰과
   테스트 계약 때문에 인라인에 남은 리터럴 규칙의 다크 오버라이드
2) static/theme.js — localStorage 'myagent_theme' 저장, prefers-color-scheme 폴백,
   첫 페인트 전 data-theme 설정(FOUC 방지), 토글 시 meta theme-color·버튼 아이콘/aria-label 동기화
3) dashboard.html · login.html · auth_error.html — 세 화면 모두 새 테마 적용,
   옛 보라 그라데이션(#667eea → #764ba2) 잔재 제거
4) 로그인 전 자산 서빙 — /static/theme.css · /static/theme.js 는 로그인 없이 200,
   다른 /static/* 파일은 기존처럼 로그인 관문 뒤(302)

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_theme_ui.py' -v
"""

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402

TEMPLATES_DIR = WEB_DASHBOARD_DIR / "templates"
STATIC_DIR = WEB_DASHBOARD_DIR / "static"

DASHBOARD = (TEMPLATES_DIR / "dashboard.html").read_text(encoding="utf-8")
LOGIN = (TEMPLATES_DIR / "login.html").read_text(encoding="utf-8")
AUTH_ERROR = (TEMPLATES_DIR / "auth_error.html").read_text(encoding="utf-8")
THEME_CSS = (STATIC_DIR / "theme.css").read_text(encoding="utf-8")
THEME_JS = (STATIC_DIR / "theme.js").read_text(encoding="utf-8")

LAN = {"REMOTE_ADDR": "127.0.0.1"}


def _css_block(css, header):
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
    raise AssertionError("block not closed: " + header)


def _rule(css, selector):
    i = css.index(selector)
    start = css.index("{", i)
    end = css.index("}", start)
    return css[start + 1:end]


class ThemeCssTokensTest(unittest.TestCase):
    """static/theme.css 에 라이트·다크 디자인 토큰이 모두 있습니다."""

    def setUp(self):
        self.light = _css_block(THEME_CSS, ":root {")
        self.dark = _css_block(THEME_CSS, '[data-theme="dark"] {')

    def test_light_palette_tokens(self):
        for token in (
            "--bg-page: #f6f7f9;",
            "--bg-surface: #ffffff;",
            "--bg-subtle:",
            "--bg-elevated:",
            "--bg-inset:",
            "--border: #e5e7eb;",
            "--border-strong:",
            "--text: #111827;",
            "--text-muted: #6b7280;",
            "--text-subtle: #9ca3af;",
            "--accent: #2563eb;",
            "--accent-hover: #1d4ed8;",
            "--accent-soft:",
            "--accent-solid: #2563eb;",
            "--danger:",
            "--success:",
            "--warning:",
        ):
            self.assertIn(token, self.light, token)

    def test_dark_palette_tokens(self):
        for token in (
            "--bg-page: #0d1117;",
            "--bg-surface: #161b22;",
            "--bg-subtle: #1c2128;",
            "--bg-inset: #21262d;",
            "--border: #30363d;",
            "--border-strong: #484f58;",
            "--text: #e6edf3;",
            "--text-muted: #8b949e;",
            "--text-subtle: #6e7681;",
            "--accent: #60a5fa;",
            "--accent-hover: #93c5fd;",
            "--accent-soft:",
        ):
            self.assertIn(token, self.dark, token)

    def test_radius_and_shadow_tokens(self):
        for token in (
            "--radius-sm:", "--radius-md:", "--radius-lg:", "--radius-pill:",
            "--shadow-sm:", "--shadow-md:", "--shadow-pop:",
        ):
            self.assertIn(token, self.light, token)
        self.assertIn("color-scheme: light;", self.light)
        self.assertIn("color-scheme: dark;", self.dark)

    def test_legacy_variable_aliases_are_kept(self):
        for alias in ("--surface:", "--surface-muted:", "--border-subtle:", "--shadow-pop:", "--radius-card:", "--radius-btn:"):
            self.assertIn(alias, self.light, alias)
        # 기존 --bg-gradient 사용처가 있어도 더 이상 보라 그라데이션이 아닙니다
        self.assertIn("--bg-gradient: var(--accent-solid);", self.light)

    def test_dark_overrides_for_test_contract_rules(self):
        for selector in (
            '[data-theme="dark"] #tab-day .day-btn {',
            '[data-theme="dark"] .day-photo-empty {',
            '[data-theme="dark"] .photo-day-empty {',
            '[data-theme="dark"] .photo-cell {',
            '[data-theme="dark"] .photo-cell.cursor {',
            '[data-theme="dark"] .photo-cell.selected {',
            '[data-theme="dark"] .photo-mode {',
            '[data-theme="dark"] .day-kind-written {',
            '[data-theme="dark"] .day-kind-link {',
        ):
            self.assertIn(selector, THEME_CSS, selector)
        # office.js 가 나중에 붙이는 직원 업무 보고 팝업도 다크 대응
        self.assertIn('[data-theme="dark"] .office-report {', THEME_CSS)

    def test_old_purple_gradient_removed(self):
        for name, text in (("theme.css", THEME_CSS), ("dashboard.html", DASHBOARD), ("login.html", LOGIN), ("auth_error.html", AUTH_ERROR)):
            with self.subTest(name=name):
                self.assertNotIn("#667eea", text.lower())
                self.assertNotIn("#764ba2", text.lower())
                self.assertNotIn("linear-gradient(135deg, #667eea", text)


class ThemeMarkupTest(unittest.TestCase):
    """세 화면 모두 새 테마를 불러오고, 대시보드·로그인 화면에 토글 버튼이 있습니다."""

    def test_dashboard_loads_theme_assets_and_toggle(self):
        self.assertIn("filename='theme.js'", DASHBOARD)
        self.assertIn("filename='theme.css'", DASHBOARD)
        self.assertIn('<meta name="theme-color" content="#f6f7f9">', DASHBOARD)
        header_start = DASHBOARD.index('<div class="header-user" id="headerUser">')
        header_end = DASHBOARD.index("</header>", header_start)
        header = DASHBOARD[header_start:header_end]
        self.assertIn('id="themeToggle"', header)
        self.assertIn('onclick="toggleTheme()"', header)
        self.assertIn('aria-label="다크 모드로 전환"', header)
        # 기존 헤더 요소 유지
        for keep in ('id="vocOpenBtn"', 'id="userBadge"', 'id="logoutBtn"'):
            self.assertIn(keep, header)
        # theme.css 가 인라인 <style> 뒤에 와서 토큰·다크 오버라이드가 이깁니다
        self.assertLess(DASHBOARD.index("</style>"), DASHBOARD.index("filename='theme.css'"))
        # theme.js 는 <head> 에서 첫 페인트 전에 실행됩니다
        self.assertLess(DASHBOARD.index("filename='theme.js'"), DASHBOARD.index("<body"))

    def test_dashboard_core_rules_use_new_tokens(self):
        style = DASHBOARD[DASHBOARD.index("<style>") + 7:DASHBOARD.index("</style>")]
        body_rule = _rule(style, "\n    body {")
        self.assertIn("background: var(--bg-page);", body_rule)
        self.assertIn("color: var(--text);", body_rule)
        container = _rule(style, ".container {")
        self.assertIn("background: var(--bg-surface);", container)
        self.assertIn("border: 1px solid var(--border);", container)
        header = _rule(style, "\n    header {")
        self.assertIn("background: var(--header-bg);", header)
        self.assertIn("backdrop-filter: blur(12px);", header)
        self.assertIn("border-bottom: 1px solid var(--border);", header)
        tab_active = _rule(style, ".primary-tab.active {")
        self.assertIn("color: var(--accent);", tab_active)
        self.assertIn("background: var(--accent-soft);", tab_active)
        self.assertIn(".theme-toggle {", style)
        # 인라인 스타일 블록에는 옛 보라 그라데이션이 없습니다
        self.assertNotIn("667eea", style.lower())
        self.assertNotIn("764ba2", style.lower())

    def test_login_loads_theme_assets_and_toggle(self):
        self.assertIn("filename='theme.js'", LOGIN)
        self.assertIn("filename='theme.css'", LOGIN)
        self.assertIn('id="themeToggle"', LOGIN)
        self.assertIn('onclick="toggleTheme()"', LOGIN)
        self.assertIn('<meta name="theme-color" content="#f6f7f9">', LOGIN)
        self.assertIn("var(--bg-page)", LOGIN)
        self.assertIn("var(--bg-surface)", LOGIN)
        self.assertIn("var(--accent-solid)", LOGIN)
        # 기존 로그인 화면 계약 유지
        for keep in ('id="loginForm"', 'id="loginUsername"', 'id="loginPassword"', 'id="loginError"',
                     'id="loginSubmit"', 'name="csrf-token"', '비밀번호는 단방향 해시로만 검증되며, 로컬에 저장하지 않습니다.'):
            self.assertIn(keep, LOGIN)

    def test_auth_error_is_self_contained_and_supports_dark_scheme(self):
        self.assertNotIn('<link rel="stylesheet"', AUTH_ERROR)
        self.assertNotIn("<script", AUTH_ERROR)
        self.assertNotIn("src=", AUTH_ERROR)
        self.assertNotIn("https://", AUTH_ERROR)
        self.assertIn("prefers-color-scheme: dark", AUTH_ERROR)
        self.assertIn("--bg-page: #f6f7f9;", AUTH_ERROR)
        self.assertIn("--bg-page: #0d1117;", AUTH_ERROR)
        self.assertIn("--bg-surface: #161b22;", AUTH_ERROR)
        self.assertIn("border-radius: 20px", AUTH_ERROR)
        self.assertIn("class=\"card\"", AUTH_ERROR)
        self.assertIn("body.reason-missing", AUTH_ERROR)

    def test_auth_error_pages_use_new_accent(self):
        self.assertEqual(dashboard_app.AUTH_ERROR_PAGES["missing"]["accent"], "#2563eb")
        self.assertEqual(dashboard_app.AUTH_ERROR_PAGES["missing"]["accent_soft"], "#eff6ff")


class ThemeJsSourceTest(unittest.TestCase):
    def test_theme_js_contract(self):
        self.assertIn("STORAGE_KEY = 'myagent_theme'", THEME_JS)
        self.assertIn("window.localStorage.getItem(STORAGE_KEY)", THEME_JS)
        self.assertIn("window.localStorage.setItem(STORAGE_KEY, next)", THEME_JS)
        self.assertIn("prefers-color-scheme: dark", THEME_JS)
        self.assertIn("root.dataset.theme = initial;", THEME_JS)
        self.assertIn('meta[name="theme-color"]', THEME_JS)
        self.assertIn("THEME_COLORS = { light: '#f6f7f9', dark: '#0d1117' }", THEME_JS)
        self.assertIn("window.toggleTheme = function", THEME_JS)
        self.assertIn("btn.textContent = theme === 'dark' ? '☀️' : '🌙';", THEME_JS)


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class ThemeToggleJsTest(unittest.TestCase):
    """theme.js 를 가짜 브라우저에서 실행해 동작을 확인합니다."""

    HARNESS = r"""
var __store = {};
var __metaAttrs = {};
var __btn = {
  textContent: '',
  attrs: {},
  setAttribute: function (k, v) { this.attrs[k] = String(v); }
};
var document = {
  readyState: 'complete',
  documentElement: { dataset: {} },
  querySelector: function (sel) {
    if (sel === 'meta[name="theme-color"]') {
      return { setAttribute: function (k, v) { __metaAttrs[k] = String(v); } };
    }
    return null;
  },
  getElementById: function (id) { return id === 'themeToggle' ? __btn : null; },
  addEventListener: function () {}
};
var __systemDark = false;
var __mqListeners = [];
var window = {
  localStorage: {
    getItem: function (k) { return Object.prototype.hasOwnProperty.call(__store, k) ? __store[k] : null; },
    setItem: function (k, v) { __store[k] = String(v); }
  },
  matchMedia: function (q) {
    return {
      matches: __systemDark,
      addEventListener: function (ev, fn) { __mqListeners.push(fn); }
    };
  }
};
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.HARNESS)

    def load_theme_js(self, system_dark=False, stored=None):
        self.ctx.eval(f"__systemDark = {'true' if system_dark else 'false'};")
        if stored is not None:
            self.ctx.eval(f"__store['myagent_theme'] = {stored!r};")
        self.ctx.eval(THEME_JS)

    def test_defaults_to_light_and_syncs_chrome(self):
        self.load_theme_js()
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "light")
        self.assertEqual(self.ctx.eval("__btn.textContent"), "🌙")
        self.assertEqual(self.ctx.eval("__btn.attrs['aria-label']"), "다크 모드로 전환")
        self.assertEqual(self.ctx.eval("__metaAttrs['content']"), "#f6f7f9")
        self.assertEqual(self.ctx.eval("__btn.attrs['aria-pressed']"), "false")

    def test_toggle_persists_and_updates_icon_meta(self):
        self.load_theme_js()
        self.ctx.eval("window.toggleTheme();")
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "dark")
        self.assertEqual(self.ctx.eval("__store['myagent_theme']"), "dark")
        self.assertEqual(self.ctx.eval("__btn.textContent"), "☀️")
        self.assertEqual(self.ctx.eval("__btn.attrs['aria-label']"), "라이트 모드로 전환")
        self.assertEqual(self.ctx.eval("__metaAttrs['content']"), "#0d1117")
        self.assertEqual(self.ctx.eval("__btn.attrs['aria-pressed']"), "true")
        self.ctx.eval("window.toggleTheme();")
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "light")
        self.assertEqual(self.ctx.eval("__store['myagent_theme']"), "light")
        self.assertEqual(self.ctx.eval("__btn.textContent"), "🌙")

    def test_follows_system_dark_when_nothing_stored(self):
        self.load_theme_js(system_dark=True)
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "dark")
        self.assertEqual(self.ctx.eval("__metaAttrs['content']"), "#0d1117")
        # 시스템 설정이 바뀌면 저장값이 없는 동안 따라갑니다
        self.ctx.eval("__mqListeners[0]({ matches: false });")
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "light")
        self.assertEqual(self.ctx.eval("__metaAttrs['content']"), "#f6f7f9")

    def test_stored_value_wins_over_system(self):
        self.ctx.eval("__store['myagent_theme'] = 'light';")
        self.load_theme_js(system_dark=True)
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "light")
        # 저장값이 있으면 시스템 설정 변경에 흔들리지 않습니다
        self.ctx.eval("__mqListeners[0]({ matches: true });")
        self.assertEqual(self.ctx.eval("document.documentElement.dataset.theme"), "light")


class ThemePublicServingTest(unittest.TestCase):
    """/static/theme.css · /static/theme.js 는 로그인 화면에서도 200 으로 열립니다."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()
        logout(self.client)

    def get(self, path, **kw):
        kw.setdefault("environ_base", dict(LAN))
        return self.client.get(path, **kw)

    def test_theme_assets_are_public_before_login(self):
        css = self.get("/static/theme.css")
        try:
            self.assertEqual(css.status_code, 200)
            self.assertIn("text/css", css.headers.get("Content-Type", ""))
            body = css.get_data(as_text=True)
            self.assertIn("--bg-page: #f6f7f9;", body)
            self.assertIn('[data-theme="dark"]', body)
            self.assertEqual(css.headers.get("X-Content-Type-Options"), "nosniff")
        finally:
            css.close()

        js = self.get("/static/theme.js")
        try:
            self.assertEqual(js.status_code, 200)
            self.assertIn("javascript", js.headers.get("Content-Type", ""))
            self.assertIn(b"myagent_theme", js.get_data())
            self.assertEqual(js.headers.get("X-Content-Type-Options"), "nosniff")
        finally:
            js.close()

    def test_other_static_files_stay_behind_login_gate(self):
        for path in ("/static/office.js", "/static/history.js", "/static/backup.js"):
            with self.subTest(path=path):
                resp = self.get(path)
                self.assertEqual(resp.status_code, 302)
                self.assertTrue(resp.headers["Location"].endswith("/"))

    def test_login_page_200_and_references_theme_assets(self):
        resp = self.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("/static/theme.css", html)
        self.assertIn("/static/theme.js", html)
        self.assertIn('id="themeToggle"', html)

    def test_dashboard_page_renders_with_theme_assets(self):
        login_viewer(self.client)
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("/static/theme.css", html)
        self.assertIn("/static/theme.js", html)
        self.assertIn('id="themeToggle"', html)
        self.assertIn("data-theme", THEME_JS)

    def test_auth_error_403_still_self_contained(self):
        resp = self.get("/?token=not-a-real-token")
        self.assertEqual(resp.status_code, 403)
        html = resp.get_data(as_text=True)
        self.assertNotIn("<link rel=\"stylesheet\"", html)
        self.assertNotIn("<script", html)


if __name__ == "__main__":
    unittest.main()
