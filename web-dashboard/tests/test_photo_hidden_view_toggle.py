#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 숨김 보기 토글(photoHiddenBtn) 회귀 테스트

- 관리자 전용: 비관리자 렌더링 HTML(body)에는 #photoHiddenBtn·🙈 숨김 보기 가 전혀 없습니다 (749b5be 원칙).
- 관리자 렌더링 HTML에는 #photoSensitiveBtn 옆에 #photoHiddenBtn 이 있고 togglePhotoHidden() 이 연결됩니다.
- 🔒 민감 보기 · 🙈 숨김 보기 버튼은 ON/OFF 모두 32×30px 아이콘 전용 모양(문구는 title·aria-label 로만)입니다.
- photoState.showHidden 토글 → photoParams() 가 관리자일 때만 show_hidden=1 을 붙입니다
  (비관리자는 showHidden 이 남아 있어도 절대 붙이지 않음).
- #photoHas 조건 필터의 'hidden' 옵션과 동기화, 끌 때 조건 필터도 해제.
- 모바일 액션 바 배치(layoutPhotoModeExtras)·facets 캐시 키에 포함.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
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

import app as dashboard_app  # noqa: E402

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


class PhotoHiddenViewMarkupTest(unittest.TestCase):
    def test_non_admin_markup_has_no_hidden_view_button(self):
        body = _body_markup(_render(False))
        for needle in ('id="photoHiddenBtn"', "🙈 숨김 보기", "togglePhotoHidden()"):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 남아 있습니다")
        # 기존 관리자 전용 자물쇠 버튼도 그대로 비노출
        self.assertNotIn('id="photoSensitiveBtn"', body)

    def test_admin_markup_has_hidden_view_button_next_to_sensitive_button(self):
        body = _body_markup(_render(True))
        self.assertIn('id="photoSensitiveBtn"', body)
        self.assertIn('id="photoHiddenBtn"', body)
        self.assertIn('onclick="togglePhotoHidden()"', body)
        # #photoSensitiveBtn 바로 옆(다음 요소)에 배치
        sensitive_at = body.index('id="photoSensitiveBtn"')
        hidden_at = body.index('id="photoHiddenBtn"')
        between = body[sensitive_at:hidden_at]
        self.assertLess(sensitive_at, hidden_at)
        self.assertNotIn("<div", between)
        self.assertIn("aria-pressed", body[hidden_at:hidden_at + 220])
        # 🔒·🙈 모두 아이콘 전용 — 문구는 aria-label·title 로만 (길쭉한 라벨이 붙지 않습니다)
        hidden_html = body[hidden_at:body.index("</button>", hidden_at)]
        self.assertIn('aria-label="숨김 사진 보기"', hidden_html)
        self.assertTrue(hidden_html.rstrip().endswith(">🙈"), hidden_html)
        self.assertNotIn("숨김 보기</button>", hidden_html)
        lock_at = body.index('id="photoSensitiveBtn"')
        lock_html = body[lock_at:body.index("</button>", lock_at)]
        self.assertIn('aria-label="민감 사진 보기"', lock_html)
        self.assertTrue(lock_html.rstrip().endswith(">🔒"), lock_html)

    def test_lock_and_hidden_buttons_share_identical_icon_style(self):
        # 사진 탭의 🔒·🙈 토글이 같은 32×30px 아이콘 전용 버튼 규칙을 쓰는지 확인
        start = TEMPLATE.index(".photo-lock, .photo-hidden-view {")
        rule = TEMPLATE[start:TEMPLATE.index('}', start)]
        for needle in ('display: inline-flex', 'align-items: center', 'justify-content: center',
                       'width: 32px', 'height: 30px', 'padding: 0', 'font-size: 16px',
                       'line-height: 1', 'border-radius: 6px', 'box-sizing: border-box'):
            self.assertIn(needle, rule, f"공통 아이콘 버튼 규칙에 {needle} 가 없습니다")
        # hover · active · on 상태도 두 버튼에 똑같이 적용됩니다
        self.assertIn('.photo-lock:hover, .photo-hidden-view:hover', TEMPLATE)
        self.assertIn('.photo-lock:active, .photo-hidden-view:active', TEMPLATE)
        self.assertIn('.photo-lock.on, .photo-hidden-view.on { background: var(--warning-soft); border-color: var(--warning-border); }', TEMPLATE)
        # 모바일 규칙도 두 버튼이 같은 크기를 유지합니다
        self.assertIn('#photoMainPanel .photo-lock,\n      #photoMainPanel .photo-hidden-view { margin-left: 0; flex: none; width: 32px; height: 30px; padding: 0; font-size: 16px; line-height: 1; }', TEMPLATE)

    def test_template_admin_guard_wraps_hidden_view_button(self):
        idx = TEMPLATE.index('id="photoHiddenBtn"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if, "photoHiddenBtn 이 관리자 블록 안에 없습니다")


class PhotoHiddenViewScriptTest(unittest.TestCase):
    def test_photo_params_adds_show_hidden_only_for_admin_toggle(self):
        params = _fn("photoParams")
        self.assertIn("photoState.admin && photoState.showHidden", params)
        self.assertIn("p.set('show_hidden', '1')", params)
        self.assertIn("function photoHiddenOn() { return photoState.admin && !!photoState.showHidden; }", TEMPLATE)
        state_line = re.search(r"const photoState = \{.*?\};", TEMPLATE).group(0)
        self.assertIn("showHidden: false", state_line)

    def test_toggle_requires_admin_and_syncs_has_hidden_filter(self):
        toggle = _fn("togglePhotoHidden")
        self.assertIn("ensurePhotoAdmin", toggle)
        self.assertIn("photoState.showHidden = !photoState.showHidden", toggle)
        self.assertIn("refreshHiddenViews()", toggle)
        self.assertIn("sel.value === 'hidden'", toggle)
        self.assertIn("sel.value = ''", toggle)
        refresh = _fn("refreshHiddenViews")
        self.assertIn("renderPhotoHiddenBtn()", refresh)
        self.assertIn("loadPhotoFacets()", refresh)
        self.assertIn("reloadPhotos()", refresh)
        render_btn = _fn("renderPhotoHiddenBtn")
        self.assertIn("classList.toggle('on', on)", render_btn)
        self.assertIn("aria-pressed", render_btn)
        # ON/OFF 모두 🙈 아이콘만 — 문구는 aria-label·title 로 유지 (🔒 버튼과 같은 모양)
        self.assertIn("btn.textContent = '🙈'", render_btn)
        self.assertNotIn("숨김 보는 중'", render_btn)
        self.assertIn("btn.setAttribute('aria-label', on ? '숨김 사진 보는 중' : '숨김 사진 보기')", render_btn)
        # onPhotoHasChange 에서 'hidden' 조건 선택 시 토글 켜짐 동기화
        has_change = _fn("onPhotoHasChange")
        self.assertIn("photoState.showHidden = true", has_change)
        self.assertIn("renderPhotoHiddenBtn()", has_change)

    def test_lock_rendering_mobile_layout_and_facets_key_include_hidden_toggle(self):
        self.assertIn("renderPhotoHiddenBtn();", _fn("renderPhotoLock"))
        extras = _fn("layoutPhotoModeExtras")
        self.assertIn("'photoHiddenBtn'", extras)
        self.assertIn("photoHiddenOn()", _fn("photoFacetsKey"))
        self.assertIn("photoState.showHidden = false", _fn("onPhotoAdminLost"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_photo_params_quickjs_behavior(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function URLSearchParams(init) { this._p = {}; if (init) Object.keys(init).forEach(function (k) { this._p[k] = String(init[k]); }, this); }
          URLSearchParams.prototype.set = function (k, v) { this._p[k] = String(v); };
          URLSearchParams.prototype.toString = function () {
            var self = this;
            return Object.keys(self._p).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(self._p[k]); }).join('&');
          };
          var elVals = {};
          ['photoYear','photoMonth','photoCamera','photoFolder','photoSort','photoQuery',
           'photoFrom','photoTo','photoType','photoTag','photoHas','photoDistance'].forEach(function (id) {
            elVals[id] = { value: '' };
          });
          elVals.photoSort.value = '';
          var document = {
            getElementById: function (id) {
              if (id === 'photoLiked' || id === 'photoDisliked') return { checked: false };
              return elVals[id] || null;
            }
          };
          var photoState = { mode: 'all', seed: 123, dir: null, admin: true, showSensitive: false, showHidden: true };
          function photoSensitiveOn() { return photoState.admin && !!photoState.showSensitive; }
          function photoHiddenOn() { return photoState.admin && !!photoState.showHidden; }
        """)
        ctx.eval(_fn("photoParams"))

        on = ctx.eval("photoParams()")
        self.assertIn("show_hidden=1", on)
        self.assertNotIn("show_sensitive=1", on)

        self.ctx_off = ctx.eval("photoState.showHidden = false; photoParams();")
        self.assertNotIn("show_hidden=1", self.ctx_off)

        # 비관리자는 showHidden 이 true 여도 절대 show_hidden=1 을 붙이지 않습니다
        not_admin = ctx.eval("photoState.admin = false; photoState.showHidden = true; photoParams();")
        self.assertNotIn("show_hidden=1", not_admin)

        # 민감 보기와 함께 켜면 둘 다 붙습니다
        both = ctx.eval("photoState.admin = true; photoState.showHidden = true; photoState.showSensitive = true; photoParams();")
        self.assertIn("show_hidden=1", both)
        self.assertIn("show_sensitive=1", both)
        self.assertNotIn("hidden_only=1", both)   # 함께 보기(show_hidden)이지 숨김 전용 필터가 아님


if __name__ == "__main__":
    unittest.main()
