#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎙️ 대시보드 음성 메모 목록 화면(재생·전사·삭제) UI 배선 회귀 테스트

- 설정 홈 🔐 관리자 전용 그룹에 🎙️ 음성 메모 타일 → 상세 카드 settingsCardVoiceNotes 를 엽니다.
- 상세 카드: 새로고침 버튼·목록 컨테이너(#voiceNoteList)·상태 줄(#voiceNoteStatus).
- admin 렌더 HTML 에만 타일·카드·voice_notes.js·voice_notes.css 가 있고, 비관리자 HTML 에는 0건입니다.
- voice_notes.js: SERVER_IS_ADMIN 가드, /api/voice/list, <audio controls preload="metadata" src=/api/voice/<id>/audio>,
  전사 상태 배지(완료·대기·실패), 펼쳐 보기·복사·재전사(POST)·삭제(DELETE + confirm), 자동 새로 고침.
- 상세 카드를 열면 로드, 관리자에서 내려오면 clear(목록·재생기 제거).
- voice_notes.css 는 테마 토큰(var(--...))만 씁니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_voice_notes_ui.py' -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
VOICE_JS = (WEB_DASHBOARD_DIR / "static" / "voice_notes.js").read_text(encoding="utf-8")
VOICE_CSS = (WEB_DASHBOARD_DIR / "static" / "voice_notes.css").read_text(encoding="utf-8")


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
            is_admin_user=is_admin)


class VoiceNotesUiTest(unittest.TestCase):
    def test_settings_home_has_voice_notes_tile_in_admin_group(self):
        home_start = TEMPLATE.index('id="settingsHome"')
        home = TEMPLATE[home_start:TEMPLATE.index('id="settingsDetail"', home_start)]
        admin_group = home[home.index('id="settingsHomeAdminTitle"'):]
        self.assertIn('data-settings-target="settingsCardVoiceNotes"', admin_group)
        self.assertIn("onclick=\"openSettingsDetail('settingsCardVoiceNotes')\"", admin_group)
        self.assertIn('<span class="settings-tile-icon" aria-hidden="true">🎙️</span>', admin_group)
        self.assertIn('<span class="settings-tile-label">음성 메모</span>', admin_group)

    def test_detail_card_is_inside_settings_detail_with_list_and_refresh(self):
        detail = TEMPLATE[TEMPLATE.index('id="settingsDetail"'):]
        idx = detail.index('id="settingsCardVoiceNotes"')
        card_start = detail.rindex("<article", 0, idx)
        card_end = detail.index("</article>", idx) + len("</article>")
        card = detail[card_start:card_end]
        for marker in ('id="voiceNotesPanel"', 'id="voiceCount"', 'id="voiceRefreshBtn"',
                       'id="voiceNoteList"', 'id="voiceNoteStatus"', "🔄 새로고침", "🎙️ 음성 메모"):
            self.assertIn(marker, card, marker)
        self.assertIn('class="settings-card settings-card-wide"', card)

    def test_admin_markup_only_has_tile_card_css_and_js(self):
        admin_page = _render(True)
        for marker in ('data-settings-target="settingsCardVoiceNotes"', 'id="settingsCardVoiceNotes"',
                       'id="voiceNoteList"', 'voice_notes.css', 'voice_notes.js'):
            self.assertIn(marker, admin_page, marker)
        user_page = _render(False)
        for marker in ('data-settings-target="settingsCardVoiceNotes"', 'id="settingsCardVoiceNotes"',
                       'id="voiceNoteList"', 'id="voiceRefreshBtn"', 'voice_notes.css', 'voice_notes.js'):
            self.assertNotIn(marker, user_page, marker)

    def test_settings_hooks_load_on_open_and_clear_on_admin_loss(self):
        open_fn = TEMPLATE[TEMPLATE.index("function openSettingsDetail"):]
        open_fn = open_fn[:open_fn.index("\n  }\n")]
        self.assertIn("cardId === 'settingsCardVoiceNotes'", open_fn)
        self.assertIn("window.voiceNotesPanel.load()", open_fn)
        lost = TEMPLATE[TEMPLATE.index("function onPhotoAdminLost"):]
        lost = lost[:lost.index("\n  }\n")]
        self.assertIn("window.voiceNotesPanel.clear()", lost)

    def test_js_guard_and_api_wiring(self):
        self.assertIn("if (!SERVER_IS_ADMIN) return;", VOICE_JS)
        self.assertIn("/api/voice/list?limit=200", VOICE_JS)
        self.assertIn("/api/voice/${encodeURIComponent(id)}/audio", VOICE_JS)
        self.assertIn("/api/voice/${encodeURIComponent(id)}/transcribe", VOICE_JS)
        self.assertIn("method: 'POST'", VOICE_JS)
        self.assertIn("method: 'DELETE'", VOICE_JS)
        self.assertIn("/api/voice/${encodeURIComponent(id)}`", VOICE_JS)
        self.assertIn("confirm(", VOICE_JS)
        self.assertIn("adminSend(", VOICE_JS)
        # 목록 항목 구성: 재생기·상태 배지·전사 글·복사·재전사·삭제
        self.assertIn("document.createElement('audio')", VOICE_JS)
        self.assertIn("audio.controls = true;", VOICE_JS)
        self.assertIn("audio.preload = 'metadata';", VOICE_JS)
        for label in ("전사 완료", "전사 대기", "전사 실패", "펼쳐 보기", "📋 복사", "🔄 재전사", "🗑️ 삭제"):
            self.assertIn(label, VOICE_JS, label)
        # 전사 글은 textContent 로만 넣습니다 (서버 문자열을 HTML 로 해석하지 않음)
        self.assertIn("p.textContent = text;", VOICE_JS)
        self.assertNotIn("innerHTML", VOICE_JS)

    def test_js_does_not_interrupt_audio_when_updating_in_place(self):
        # 목록을 다시 읽어도 이미 만든 카드는 audio 를 새로 만들지 않고 바뀐 부분만 고칩니다
        self.assertIn("if (card) updateCard(card, item);", VOICE_JS)
        self.assertIn("else card = buildCard(item);", VOICE_JS)
        self.assertNotIn(".innerHTML", VOICE_JS)

    def test_css_uses_theme_tokens_for_light_and_dark(self):
        for token in ("var(--bg-surface)", "var(--bg-subtle)", "var(--border)", "var(--text)",
                      "var(--text-muted)", "var(--danger", "var(--success", "var(--accent"):
            self.assertIn(token, VOICE_CSS, token)
        for cls in (".voice-item", ".voice-badge.is-done", ".voice-badge.is-pending",
                    ".voice-badge.is-failed", ".voice-audio", ".voice-transcript-text",
                    ".voice-item-actions", ".voice-btn-danger"):
            self.assertIn(cls, VOICE_CSS, cls)
        # 하드코딩된 라이트 전용 색이 없습니다
        self.assertNotRegex(VOICE_CSS, r"#[0-9a-fA-F]{3,6}\b")

    def test_js_passes_esprima(self):
        try:
            import esprima
        except Exception:   # pragma: no cover
            self.skipTest("esprima 없음")
        esprima.parseScript(VOICE_JS)


if __name__ == "__main__":
    unittest.main()
