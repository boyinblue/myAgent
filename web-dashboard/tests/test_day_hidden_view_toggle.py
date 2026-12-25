#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 그날보기(#tab-day) 숨김 사진 보기 토글 회귀 테스트

- 관리자 화면: #tab-day 헤더의 민감 사진 보기(🔒 .photo-lock) 옆에 #dayHiddenBtn(🙈 숨김 사진 보기) 토글이 있습니다.
- 비관리자 화면: #dayHiddenBtn · 🙈 숨김 사진 보기 · toggleDayHiddenView( 가 전혀 내려가지 않습니다.
- 토글은 관리자만: ensurePhotoAdmin(민감 unlockSensitive 아님) → dayState.showHidden 반전 →
  renderDayHiddenBtn/renderDayHiddenControls/renderDayPhotos(true).
- renderDayPhotos 는 관리자 && dayState.showHidden 일 때만 show_hidden=1 을 붙입니다 (기존 사진 탭 photoParams 와 같은 규칙).
- 서버: GET /api/photos?from=DAY&to=DAY 는 show_hidden=1 일 때만(관리자) 그날의 숨김 사진을 포함하고,
  비관리자의 show_hidden=1 은 그냥 무시합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_day_hidden_view_toggle.py -v
"""

import hashlib
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    match = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if match is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return match.group(0)


def _render(is_admin):
    with dashboard_app.app.test_request_context("/dashboard"):
        from flask import render_template, session
        session["authenticated"] = True
        session["username"] = "boss" if is_admin else "viewer"
        session["display_name"] = "관리자" if is_admin else "일반 사용자"
        session["role"] = "admin" if is_admin else "user"
        session["admin_authenticated"] = bool(is_admin)
        return render_template(
            "dashboard.html", server_git={},
            current_user={"username": session["username"], "display_name": session["display_name"],
                          "role": session["role"]},
            is_admin_user=is_admin)


def _body_markup(html):
    script_at = html.index("<script>\n")
    style_end = html[:script_at].index("</style>")
    return html[style_end:script_at]


class DayHiddenViewMarkupTest(unittest.TestCase):
    def test_admin_markup_has_day_hidden_toggle_next_to_sensitive_lock(self):
        body = _body_markup(_render(True))
        day_at = body.index('id="tab-day"')
        day_section = body[day_at:]
        self.assertIn('id="dayHiddenBtn"', day_section)
        self.assertIn('onclick="toggleDayHiddenView()"', day_section)
        self.assertIn('id="daySensitiveBtn"', day_section)
        lock_at = day_section.index('class="photo-lock" id="daySensitiveBtn"')
        hidden_at = day_section.index('id="dayHiddenBtn"')
        self.assertLess(lock_at, hidden_at)                     # 민감 사진 보기(🔒) 바로 다음
        between = day_section[lock_at:hidden_at]
        self.assertNotIn("<div", between)
        self.assertIn('aria-pressed="false"', day_section[hidden_at:hidden_at + 300])
        self.assertIn('class="photo-hidden-view" id="dayHiddenBtn"', day_section)
        # 🙈 버튼은 🔒 버튼처럼 아이콘만 보이고, 문구(숨김 사진 보기)는 aria-label·title 로 유지합니다
        hidden_html = day_section[hidden_at:day_section.index("</button>", hidden_at)]
        self.assertIn('aria-label="숨김 사진 보기"', hidden_html)
        self.assertIn("title=\"그날의 숨김 사진도 함께 보기 (관리자)\"", hidden_html)
        self.assertTrue(hidden_html.rstrip().endswith(">🙈"), hidden_html)
        lock_html = day_section[lock_at:day_section.index("</button>", lock_at)]
        self.assertIn('aria-label="민감 사진 보기"', lock_html)
        self.assertIn('title="민감 사진은 숨겨져 있습니다 — 누르면 함께 봅니다 (관리자)"', lock_html)
        self.assertTrue(lock_html.rstrip().endswith(">🔒"), lock_html)

    def test_day_header_lock_and_hidden_buttons_share_identical_icon_style(self):
        # 두 버튼이 같은 크기·모양(고정 너비/높이·패딩 0·같은 글자 크기·모서리·정렬)을 쓰는지 확인
        start = TEMPLATE.index('.day-photo-head-actions .photo-lock,')
        rule = TEMPLATE[start:TEMPLATE.index('}', start)]
        self.assertIn('.day-photo-head-actions .photo-hidden-view {', rule)
        for needle in ('display: inline-flex', 'align-items: center', 'justify-content: center',
                       'width: 32px', 'height: 30px', 'padding: 0', 'font-size: 16px',
                       'line-height: 1', 'border-radius: 6px', 'box-sizing: border-box'):
            self.assertIn(needle, rule, f"공통 아이콘 버튼 규칙에 {needle} 가 없습니다")
        # hover · active · on 상태도 두 버튼에 똑같이 정의합니다
        self.assertIn('.day-photo-head-actions .photo-lock:hover,\n    .day-photo-head-actions .photo-hidden-view:hover', TEMPLATE)
        self.assertIn('.day-photo-head-actions .photo-lock:active,\n    .day-photo-head-actions .photo-hidden-view:active', TEMPLATE)
        self.assertIn('.day-photo-head-actions .photo-lock.on {', TEMPLATE)
        self.assertIn('.day-photo-head-actions .photo-hidden-view.on {', TEMPLATE)

    def test_non_admin_markup_has_no_day_hidden_toggle(self):
        body = _body_markup(_render(False))
        day_section = body[body.index('id="tab-day"'):]
        for needle in ('id="dayHiddenBtn"', 'id="daySensitiveBtn"', "🙈", "🔒", "숨김 사진 보기",
                       "민감 사진 보기", "toggleDayHiddenView()"):
            self.assertNotIn(needle, day_section, f"비관리자 그날보기 화면에 {needle} 가 남아 있습니다")

    def test_template_admin_guard_wraps_day_hidden_button(self):
        idx = TEMPLATE.index('id="dayHiddenBtn"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if, "dayHiddenBtn 이 관리자 블록 안에 없습니다")


class DayHiddenViewScriptTest(unittest.TestCase):
    def test_toggle_requires_admin_and_flips_day_state(self):
        toggle = _fn("toggleDayHiddenView")
        self.assertIn("ensurePhotoAdmin", toggle)
        self.assertIn("dayState.showHidden = !dayState.showHidden", toggle)
        self.assertIn("renderDayHiddenBtn()", toggle)
        self.assertIn("renderDayHiddenControls()", toggle)
        self.assertIn("renderDayPhotos(true)", toggle)
        self.assertNotIn("unlockSensitive", toggle)
        self.assertNotIn("sensitive_locked", toggle)

    def test_render_button_state_and_controls_sync(self):
        btn = _fn("renderDayHiddenBtn")
        self.assertIn("classList.toggle('on', on)", btn)
        self.assertIn("aria-pressed", btn)
        self.assertIn("btn.textContent = '🙈'", btn)          # 아이콘 전용 (🔒 버튼과 같은 크기)
        self.assertIn("btn.setAttribute('aria-label', on ? '숨김 사진 보는 중' : '숨김 사진 보기')", btn)
        self.assertIn("photoState.admin && !!dayState.showHidden", btn)
        self.assertIn("renderDayHiddenBtn", _fn("renderDayHiddenControls"))

    def test_render_day_photos_adds_show_hidden_only_for_admin_toggle(self):
        render = _fn("renderDayPhotos")
        self.assertIn("if (photoSensitiveOn()) q.set('show_sensitive', '1');", render)
        self.assertIn("if (photoState.admin && dayState.showHidden) q.set('show_hidden', '1');", render)
        # 상세보기 이전·다음 이웃도 그날보기에서 같은 가시성을 따라갑니다
        scope = _fn("viewerTimelineScope")
        day_block = scope[scope.index("if (on('day')) {"):scope.index("} else if (on('photos')) {")]
        self.assertIn("if (photoSensitiveOn()) params.set('show_sensitive', '1');", day_block)
        self.assertIn("if (photoState.admin && dayState.showHidden) params.set('show_hidden', '1');", day_block)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_render_day_hidden_btn_quickjs_behavior(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function mkBtn() {
            var s = new Set();
            return { textContent: '', title: '', attrs: {}, style: {},
              classList: { toggle: function (c, f) { if (f) s.add(c); else s.delete(c); return !!f; },
                           contains: function (c) { return s.has(c); } },
              setAttribute: function (k, v) { this.attrs[k] = String(v); } };
          }
          var dayHiddenBtn = mkBtn();
          var document = { getElementById: function (id) { return id === 'dayHiddenBtn' ? dayHiddenBtn : null; } };
          var photoState = { admin: true };
          var dayState = { showHidden: false };
        """)
        ctx.eval(_fn("renderDayHiddenBtn"))
        ctx.eval("renderDayHiddenBtn();")
        self.assertEqual(ctx.eval("dayHiddenBtn.textContent"), "🙈")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-label']"), "숨김 사진 보기")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-pressed']"), "false")
        self.assertEqual(ctx.eval("dayHiddenBtn.classList.contains('on')"), False)
        ctx.eval("dayState.showHidden = true; renderDayHiddenBtn();")
        self.assertEqual(ctx.eval("dayHiddenBtn.textContent"), "🙈")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-label']"), "숨김 사진 보는 중")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-pressed']"), "true")
        self.assertEqual(ctx.eval("dayHiddenBtn.classList.contains('on')"), True)
        # 비관리자 상태에서는 켜져 있던 showHidden 도 버튼이 꺼진 모습으로 그려지지 않습니다
        ctx.eval("photoState.admin = false; renderDayHiddenBtn();")
        self.assertEqual(ctx.eval("dayHiddenBtn.textContent"), "🙈")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-label']"), "숨김 사진 보기")
        self.assertEqual(ctx.eval("dayHiddenBtn.attrs['aria-pressed']"), "false")


class DayHiddenApiTest(unittest.TestCase):
    """그날보기 사진 목록(GET /api/photos?from=DAY&to=DAY)의 숨김 보기 권한."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, taken_at, *, sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"day-hidden-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def day_ids(self, **extra):
        q = urlencode({"from": DAY, "to": DAY, **extra})
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get(f"/api/photos?{q}", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return [it["id"] for it in resp.get_json()["items"]]

    def test_day_hidden_toggle_only_for_admin(self):
        visible = self.add_photo(f"{DAY}T09:00:00")
        hidden = self.add_photo(f"{DAY}T10:00:00", hidden=True)
        sensitive_hidden = self.add_photo(f"{DAY}T11:00:00", sensitive=True, hidden=True)
        self.add_photo(f"{OTHER_DAY}T09:00:00", hidden=True)

        # 기본(토글 꺼짐): 숨김 사진은 빠집니다
        self.assertEqual(set(self.day_ids()), {visible})
        # 비관리자: show_hidden=1 · show_sensitive=1 을 보내도 숨김·민감 사진은 그대로 빠집니다
        self.assertEqual(set(self.day_ids(show_hidden=1, show_sensitive=1)), {visible})
        self.make_admin(True)
        # 관리자 · 숨김 사진 보기 토글 켬 → 그날의 숨김 사진이 함께 보입니다 (민감은 민감 보기 토글을 켜야 보임)
        self.assertEqual(set(self.day_ids(show_hidden=1)), {visible, hidden})
        self.assertEqual(set(self.day_ids(show_hidden=1, show_sensitive=1)), {visible, hidden, sensitive_hidden})
        # 관리자 · 숨김 보기 끔 → 다시 숨김
        self.assertEqual(set(self.day_ids()), {visible})


if __name__ == "__main__":
    unittest.main()
