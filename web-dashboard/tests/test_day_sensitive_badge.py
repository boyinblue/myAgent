#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 그날보기(#tab-day) 민감사진 있음 배지 회귀 테스트

- 관리자 GET /api/photos/day-hidden-count?day=DAY
  · sensitive_count = 숨김이 아닌 민감 사진 수 (🔒 를 켰을 때 새로 나타나는 사진)
  · hidden_count = 숨김 사진 전체 (숨김+민감 포함 — 이중 집계 방지)
  · visible_count = 실제 🔒·🙈 모두 끈 화면 장수 (민감·숨김 제외)
- 비관리자 응답에는 sensitive 문자열 자체가 전혀 없습니다 ({date, visible_count, admin:false} 만).
- 템플릿: #daySensitiveInfo 배지가 {% if is_admin_user %} 안, #daySensitiveBtn 앞에 있고
  클릭하면 togglePhotoSensitive() 로 🔒 를 켭니다. 비관리자 렌더에는 🔒·daySensitiveInfo 없음.
- 배지 표시 규칙: 관리자 && sensitive_count > 0 && !photoSensitiveOn() 일 때만 (켜면 숨김).
- 빈 상태 카드(dayPhotoEmptyHtml): 민감만 있는 날 / 숨김+민감 둘 다 있는 날 / 🔒 켜짐 상태.
  썸네일·파일명·경로·미리보기는 절대 넣지 않습니다.
- openDayPage 경합: loadDayHiddenStatus() 완료 시 빈 카드가 이미 떠 있으면 다시 그립니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_day_sensitive_badge.py -v
"""

import hashlib
import os
import re
import sys
import tempfile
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


# ---------------------------------------------------------------- 1. API


class DaySensitiveCountApiTest(unittest.TestCase):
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
        sha = hashlib.sha256(f"day-sensitive-badge-{self._n}".encode()).hexdigest()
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

    def call(self, path):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def _seed_day(self):
        # 그날: 보통 2 · 민감(숨김 아님) 1 · 숨김+민감 1 · 숨김 1  / 다른 날: 민감 1
        self.add_photo(f"{DAY}T09:00:00")
        self.add_photo(f"{DAY}T10:00:00")
        self.add_photo(f"{DAY}T11:00:00", sensitive=True)
        self.add_photo(f"{DAY}T12:00:00", sensitive=True, hidden=True)
        self.add_photo(f"{DAY}T13:00:00", hidden=True)
        self.add_photo(f"{OTHER_DAY}T09:00:00", sensitive=True)

    def test_admin_counts_sensitive_hidden_and_visible_separately(self):
        self._seed_day()
        self.make_admin(True)
        resp = self.call(f"/api/photos/day-hidden-count?day={DAY}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["date"], DAY)
        self.assertTrue(data["admin"])
        # 🔒 를 켰을 때 새로 나타나는 민감 사진은 '숨김이 아닌 민감' 한 장뿐
        self.assertEqual(data["sensitive_count"], 1)
        # 숨김 사진 전체(숨김+민감 포함) — 숨김+민감은 hidden_count 에만 들어가 이중 집계 없음
        self.assertEqual(data["hidden_count"], 2)
        # 실제 화면 장수: 민감·숨김 모두 제외한 보통 사진 2장
        self.assertEqual(data["visible_count"], 2)
        self.assertEqual(data["sensitive_count"] + data["hidden_count"] + data["visible_count"], 5)

    def test_admin_visible_count_excludes_sensitive_only_day(self):
        # 민감 사진만 있는 날: visible_count 0 → 잘못된 '그날 전체 숨김' 버튼이 뜨지 않게
        self.add_photo(f"{DAY}T11:00:00", sensitive=True)
        self.add_photo(f"{DAY}T12:00:00", sensitive=True)
        self.make_admin(True)
        data = self.call(f"/api/photos/day-hidden-count?day={DAY}").get_json()
        self.assertEqual(data["visible_count"], 0)
        self.assertEqual(data["sensitive_count"], 2)
        self.assertEqual(data["hidden_count"], 0)

    def test_non_admin_response_has_no_sensitive_string_at_all(self):
        self._seed_day()
        self.make_admin(False)
        resp = self.call(f"/api/photos/day-hidden-count?day={DAY}")
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True).lower()
        self.assertNotIn("sensitive", text)
        self.assertNotIn("hidden_count", text)
        data = resp.get_json()
        self.assertEqual(set(data.keys()), {"date", "visible_count", "admin"})
        self.assertEqual(data["visible_count"], 2)
        self.assertIs(data["admin"], False)

    def test_admin_wrong_day_is_400(self):
        self.make_admin(True)
        self.assertEqual(self.call("/api/photos/day-hidden-count?day=2026-1-1").status_code, 400)


# ---------------------------------------------------------------- 2. 템플릿


class DaySensitiveBadgeMarkupTest(unittest.TestCase):
    def test_admin_markup_has_clickable_badge_before_lock(self):
        body = _body_markup(_render(True))
        day_section = body[body.index('id="tab-day"'):]
        self.assertIn('id="daySensitiveInfo"', day_section)
        badge_at = day_section.index('id="daySensitiveInfo"')
        lock_at = day_section.index('id="daySensitiveBtn"')
        self.assertLess(badge_at, lock_at)
        badge_start = day_section.rindex('<button', 0, badge_at + 1)
        badge_end = day_section.index("</button>", badge_at) + len("</button>")
        badge_html = day_section[badge_start:badge_end]
        self.assertIn('class="day-sensitive-info"', badge_html)
        self.assertIn('onclick="togglePhotoSensitive()"', badge_html)
        self.assertIn(" hidden>", badge_html)
        self.assertIn('id="daySensitiveCount"', badge_html)
        self.assertIn("🔒 민감 ", badge_html)
        self.assertIn("장</button>", badge_html)
        # 전체 버튼 뒤, 🔒 버튼 앞
        self.assertLess(day_section.index('id="dayPhotoSelectAllBtn"'), badge_at)
        # 🔒 와 🙈 사이 순서 유지 (사이에 <div 없음)
        hidden_at = day_section.index('id="dayHiddenBtn"')
        self.assertLess(lock_at, hidden_at)
        self.assertNotIn("<div", day_section[lock_at:hidden_at])

    def test_badge_is_inside_admin_guard(self):
        idx = TEMPLATE.index('id="daySensitiveInfo"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if, "daySensitiveInfo 가 관리자 블록 안에 없습니다")

    def test_non_admin_markup_has_no_badge_or_lock(self):
        body = _body_markup(_render(False))
        day_section = body[body.index('id="tab-day"'):]
        for needle in ("daySensitiveInfo", "daySensitiveCount", "🔒", "민감"):
            self.assertNotIn(needle, day_section, f"비관리자 그날보기 화면에 {needle!r} 가 남아 있습니다")
        # 공용 스크립트는 관리자 요소가 없어도 null 검사로 안전하게 동작합니다
        self.assertIn("const btn = document.getElementById('daySensitiveInfo');\n    if (!btn) return;", _fn("renderDaySensitiveInfo"))

    def test_badge_css_is_small_warning_pill(self):
        start = TEMPLATE.index(".day-photo-head-actions .day-sensitive-info {")
        rule = TEMPLATE[start:TEMPLATE.index("}", start)]
        for needle in ("font-size: 12px", "border-radius: 999px", "var(--warning-soft)", "var(--warning-border)", "cursor: pointer"):
            self.assertIn(needle, rule)
        self.assertIn(".day-photo-head-actions .day-sensitive-info[hidden] { display: none; }", TEMPLATE)

    def test_no_preview_fields_in_badge_or_empty_card(self):
        for name in ("renderDaySensitiveInfo", "dayPhotoEmptyHtml"):
            fn = _fn(name)
            for forbidden in ("thumbnail", "thumb", "rel_path", "file_name", "<img", "url(", "data-id="):
                self.assertNotIn(forbidden, fn, f"{name} 에 {forbidden!r} 가 들어 있습니다")


# ---------------------------------------------------------------- 3. 스크립트 배선


class DaySensitiveBadgeScriptTest(unittest.TestCase):
    def test_load_and_lock_refresh_badge(self):
        load = _fn("loadDayHiddenStatus")
        self.assertIn("renderDaySensitiveInfo();", load)
        # openDayPage 경합: 빈 카드가 이미 떠 있으면 다시 그린다
        self.assertIn(".day-photo-empty", load)
        self.assertIn("dayPhotoEmptyHtml(date, hiddenN)", load)
        lock = _fn("renderPhotoLock")
        self.assertIn("renderDaySensitiveInfo();", lock)

    def test_badge_clicks_sensitive_toggle(self):
        badge = TEMPLATE[TEMPLATE.index('id="daySensitiveInfo"'):]
        badge = badge[:badge.index(">")]
        self.assertIn('onclick="togglePhotoSensitive()"', badge)
        self.assertIn("togglePhotoSensitive", TEMPLATE)

    def test_render_day_sensitive_info_rules(self):
        fn = _fn("renderDaySensitiveInfo")
        self.assertIn("photoState.admin && n > 0 && !photoSensitiveOn()", fn)
        self.assertIn("btn.hidden = !show", fn)
        self.assertIn("sensitive_count", fn)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_render_day_sensitive_info_quickjs(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var btn = { hidden: true, title: '', attrs: {}, setAttribute: function (k, v) { this.attrs[k] = String(v); } };
          var cnt = { textContent: '' };
          var document = { getElementById: function (id) { return id === 'daySensitiveInfo' ? btn : (id === 'daySensitiveCount' ? cnt : null); } };
          var photoState = { admin: true, showSensitive: false };
          var dayState = { dayHidden: null };
          function photoSensitiveOn() { return photoState.admin && !!photoState.showSensitive; }
        """)
        ctx.eval(_fn("renderDaySensitiveInfo"))
        # 민감 사진 없음 → 숨김
        ctx.eval("dayState.dayHidden = { sensitive_count: 0 }; renderDaySensitiveInfo();")
        self.assertTrue(ctx.eval("btn.hidden"))
        # 민감 사진 3장 · 🔒 꺼짐 → 보이고 개수 표시
        ctx.eval("dayState.dayHidden = { sensitive_count: 3 }; renderDaySensitiveInfo();")
        self.assertFalse(ctx.eval("btn.hidden"))
        self.assertEqual(ctx.eval("cnt.textContent"), "3")
        # 🔒 켜짐 → 배지 숨김
        ctx.eval("photoState.showSensitive = true; renderDaySensitiveInfo();")
        self.assertTrue(ctx.eval("btn.hidden"))
        # 다시 끔 → 보임
        ctx.eval("photoState.showSensitive = false; renderDaySensitiveInfo();")
        self.assertFalse(ctx.eval("btn.hidden"))
        # 비관리자 → 항상 숨김
        ctx.eval("photoState.admin = false; renderDaySensitiveInfo();")
        self.assertTrue(ctx.eval("btn.hidden"))


# ---------------------------------------------------------------- 4. 빈 상태 카드 (quickjs)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class DaySensitiveEmptyCardJsTest(unittest.TestCase):
    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval("""
          const WEEKDAYS = ['일', '월', '화', '수', '목', '금', '토'];
          var photoState = { admin: true, showSensitive: false };
          var dayState = { date: '2026-12-22', showHidden: false, dayHidden: null };
          function photoSensitiveOn() { return photoState.admin && !!photoState.showSensitive; }
        """)
        self.ctx.eval(_fn("photoDayLabelKorean"))
        self.ctx.eval(_fn("dayPhotoEmptyHtml"))

    def _html(self, date, hiddenN):
        return self.ctx.eval(f"dayPhotoEmptyHtml('{date}', {hiddenN})")

    def test_sensitive_only_day_shows_sensitive_notice(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 0, hidden_count: 0, sensitive_count: 2 };")
        html = self._html("2026-12-22", 0)
        self.assertIn('class="day-photo-empty"', html)
        self.assertIn("🔒 민감 사진 2장이 있습니다 — '🔒' 버튼으로 볼 수 있습니다.", html)
        self.assertNotIn("이 날에는 사진이 없어요", html)
        self.assertIn("12월 22일 (화)", html)

    def test_hidden_and_sensitive_day_shows_both_notices(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 0, hidden_count: 3, sensitive_count: 2 };")
        html = self._html("2026-12-22", 3)
        self.assertIn("숨김 사진 3장이 있습니다 — '숨김 보기'로 볼 수 있습니다.", html)
        self.assertIn("🔒 민감 사진 2장이 있습니다 — '🔒' 버튼으로 볼 수 있습니다.", html)
        self.assertNotIn("이 날에는 사진이 없어요", html)
        self.assertEqual(html.count('class="day-photo-empty-msg"'), 2)

    def test_sensitive_toggle_on_hides_sensitive_notice(self):
        self.ctx.eval("dayState.dayHidden = { visible_count: 0, hidden_count: 0, sensitive_count: 2 }; photoState.showSensitive = true;")
        html = self._html("2026-12-22", 0)
        self.assertIn("이 날에는 사진이 없어요", html)
        self.assertNotIn("민감 사진 2장이 있습니다", html)
        self.ctx.eval("photoState.showSensitive = false;")

    def test_non_admin_never_sees_sensitive_notice(self):
        self.ctx.eval("photoState.admin = false; dayState.dayHidden = { sensitive_count: 2 };")
        html = self._html("2026-12-22", 0)
        self.assertNotIn("민감 사진", html)
        self.assertIn("이 날에는 사진이 없어요", html)
        self.ctx.eval("photoState.admin = true;")

    def test_plain_empty_day_unchanged(self):
        self.ctx.eval("dayState.dayHidden = null;")
        html = self._html("2026-12-22", 0)
        self.assertIn('<span class="day-photo-empty-msg">이 날에는 사진이 없어요</span>', html)


if __name__ == "__main__":
    unittest.main()
