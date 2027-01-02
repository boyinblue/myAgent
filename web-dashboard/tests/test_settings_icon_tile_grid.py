#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⚙️ 설정 탭 동일 크기 아이콘 타일 그리드 ↔ 상세 뷰 회귀 테스트

- 설정 홈(#settingsHome)은 카드 목록이 아니라 같은 크기의 정사각형 아이콘 타일 그리드입니다.
  타일마다 큰 이모지 + 짧은 이름만 있고, 기존 설정 카드 26개(일반 6 · 관리자 11 · 사진 관리 9)와
  1:1 로 연결됩니다.
- 타일을 누르면 openSettingsDetail(cardId) 이 상세 뷰(#settingsDetail)에서 그 카드 하나만 전체 폭으로
  열고, 내부 <details> 를 자동으로 펼칩니다. ← 설정(closeSettingsDetail) 또는 설정 탭을 다시 누르면
  아이콘 그리드 홈으로 돌아갑니다.
- 기존 카드의 id·폼·버튼·onclick·ontoggle·데이터 로드 훅은 그대로 보존되고,
  사진 관리·Pi 그래프 등 기존 바로가기도 해당 카드 상세를 바로 엽니다.
- 비관리자 HTML 에는 일반 타일 6개만 있고 관리자/사진 관리 타일·상세 DOM·"관리자" 문자열이 0건입니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_settings_icon_tile_grid.py' -v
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

REGULAR_TILE_IDS = [
    "settingsCardServer", "settingsCardCrawl", "settingsCardWol", "settingsCardVoc",
]
ADMIN_TILE_IDS = [
    "settingsCardHealth", "settingsCardPiMetrics",   # 서버 상태·온도는 관리자 전용
    "settingsCardPhonePairing",
    "settingsCardBackup", "settingsCardExtAlert", "settingsCardPlugins", "settingsCardConfigFile",
    "settingsCardUserAdmin", "settingsCardGuestInvite", "settingsCardGemini", "settingsCardOverflow",
    "settingsCardUsb", "settingsCardVoiceNotes",
]
PHOTO_TILE_IDS = [
    "settingsCardPhotoScan", "settingsCardPhotoCleanup", "settingsCardPhotoMissing",
    "settingsCardPhotoHiddenRules", "settingsCardPhotoSensitiveReview", "settingsCardPhotoFaces",
    "settingsCardPhotoAutoLog", "settingsCardPhotoDayLinks", "settingsCardPhotoTagWeights",
]
ALL_TILE_IDS = REGULAR_TILE_IDS + ADMIN_TILE_IDS + PHOTO_TILE_IDS


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _section():
    start = TEMPLATE.index('id="tab-settings"')
    end = TEMPLATE.index("<!-- 크롤링 모달 -->", start)
    return TEMPLATE[start:end]


def _home_markup():
    start = TEMPLATE.index('id="settingsHome"')
    end = TEMPLATE.index('id="settingsDetail"', start)
    return TEMPLATE[start:end]


def _detail_markup():
    start = TEMPLATE.index('id="settingsDetail"')
    end = TEMPLATE.index("<!-- 크롤링 모달 -->", start)
    return TEMPLATE[start:end]


def _render_body(is_admin):
    """dashboard.html 을 관리자/비관리자로 렌더링해 <style> 끝 ~ <script> 앞 본문만 반환."""
    with dashboard_app.app.test_request_context("/dashboard"):
        from flask import render_template, session
        session["authenticated"] = True
        session["username"] = "boss" if is_admin else "viewer"
        session["display_name"] = "관리자" if is_admin else "일반 사용자"
        session["role"] = "admin" if is_admin else "user"
        session["admin_authenticated"] = bool(is_admin)
        html = render_template(
            "dashboard.html", server_git={},
            current_user={"username": session["username"], "display_name": session["display_name"],
                          "role": session["role"]},
            is_admin_user=is_admin)
    script_at = html.index("<script>\n")
    style_end = html[:script_at].index("</style>")
    return html[style_end:script_at]


class SettingsIconTileGridTest(unittest.TestCase):
    def test_home_has_exactly_one_icon_tile_per_existing_settings_card(self):
        home = _home_markup()
        targets = re.findall(r'data-settings-target="([^"]+)"', home)
        self.assertEqual(len(targets), 26)
        self.assertEqual(len(set(targets)), 26)
        self.assertEqual(set(targets), set(ALL_TILE_IDS))
        for card_id in ALL_TILE_IDS:
            self.assertEqual(TEMPLATE.count(f'id="{card_id}"'), 1, card_id)
            self.assertIn(f'data-settings-target="{card_id}"', home, card_id)
            self.assertIn(f"onclick=\"openSettingsDetail('{card_id}')\"", home, card_id)
        # 그룹 소제목 4개만 가볍게 유지
        for title in ("🩺 상태 · 운영", "💬 개선 요청 (VOC)", "🔐 관리자 전용", "🛠 사진 관리"):
            self.assertIn(title, home, title)

    def test_tiles_show_only_icon_and_short_label_no_card_body_or_forms(self):
        home = _home_markup()
        tiles = re.findall(r'<button type="button" class="settings-tile"[^>]*>(.*?)</button>', home, flags=re.S)
        self.assertEqual(len(tiles), 26)
        for inner in tiles:
            spans = re.findall(r'<span class="settings-tile-(icon|label)"[^>]*>[^<]+</span>', inner)
            self.assertEqual(len(spans), 2, inner)
            self.assertEqual(spans, ["icon", "label"], inner)
            self.assertNotIn("<input", inner)
            self.assertNotIn("<form", inner)
            self.assertNotIn("<details", inner)
        # 홈 화면에는 카드 본문·폼·설명이 전혀 없습니다
        for needle in ("<article", "settings-card-body", "<input", "<select", "<textarea", "<details", "<form"):
            self.assertNotIn(needle, home, needle)

    def test_tile_grid_css_keeps_all_tiles_uniform_on_desktop_and_mobile(self):
        home_css = TEMPLATE[TEMPLATE.index("#tab-settings .settings-tile-grid {"):]
        grid_css = home_css[:home_css.index("}")]
        self.assertIn("display: grid;", grid_css)
        self.assertIn("grid-template-columns: repeat(auto-fill, minmax(120px, 1fr));", grid_css)
        tile_css = TEMPLATE[TEMPLATE.index("#tab-settings .settings-tile {"):]
        tile_css = tile_css[:tile_css.index("}")]
        self.assertIn("aspect-ratio: 1 / 1;", tile_css)
        self.assertIn("width: 100%;", tile_css)
        self.assertIn("box-sizing: border-box;", tile_css)
        self.assertIn("overflow: hidden;", tile_css)
        # 모바일(<=768px): 3열 고정, 아이콘·여백만 줄이고 정사각형 비율은 그대로
        mobile = TEMPLATE[TEMPLATE.index("@media (max-width: 768px)"):TEMPLATE.index("@media (max-width: 360px)")]
        self.assertIn("#tab-settings .settings-tile-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }", mobile)
        self.assertIn("#tab-settings .settings-tile { gap: 5px; padding: 8px 5px; border-radius: 13px; }", mobile)
        self.assertNotIn("aspect-ratio: auto", mobile)
        # 타일별로 크기를 바꾸는 규칙이 없습니다 (모든 타일이 .settings-tile 하나의 규칙을 공유)
        self.assertEqual(TEMPLATE.count('class="settings-tile"'), 26)
        self.assertNotIn("settings-tile-wide", TEMPLATE)
        self.assertNotIn("settings-tile-small", TEMPLATE)

    def test_detail_view_structure_back_button_and_full_width_active_card(self):
        detail = _detail_markup()
        self.assertIn('id="settingsDetail" hidden', detail)
        self.assertIn(">← 설정</button>", detail)
        self.assertIn('onclick="closeSettingsDetail()"', detail)
        self.assertIn('id="settingsDetailTitle"', detail)
        for card_id in ALL_TILE_IDS:
            idx = detail.index(f'id="{card_id}"')
            self.assertLess(detail.index('id="settingsDetail"'), idx, card_id)
        # 상세 뷰는 한 열(전체 폭)이고, 활성 카드·활성 그룹 하나만 보입니다
        self.assertIn("#tab-settings .settings-detail .settings-grid { grid-template-columns: minmax(0, 1fr); gap: 0; }", TEMPLATE)
        self.assertIn("#tab-settings .settings-detail .settings-card { display: none; }", TEMPLATE)
        self.assertIn("#tab-settings .settings-detail .settings-card.is-settings-active { display: flex; }", TEMPLATE)
        self.assertIn("#tab-settings .settings-detail .settings-group { display: none; }", TEMPLATE)
        self.assertIn("#tab-settings .settings-detail .settings-group.is-settings-active { display: block; }", TEMPLATE)
        self.assertIn("#tab-settings .settings-home[hidden],", TEMPLATE)
        self.assertIn("#tab-settings.settings-detail-open > .tab-heading { display: none; }", TEMPLATE)

    def test_open_and_close_settings_detail_js_toggles_views_and_expands_details(self):
        open_fn = _fn("openSettingsDetail")
        self.assertIn("home.hidden = true;", open_fn)
        self.assertIn("detail.hidden = false;", open_fn)
        self.assertIn("card.classList.add('is-settings-active');", open_fn)
        self.assertIn("group.classList.add('is-settings-active');", open_fn)
        self.assertIn("card.querySelectorAll('details')", open_fn)
        self.assertIn("box.open = true", open_fn)
        self.assertIn("settingsDetailTitle", open_fn)
        self.assertIn("cardId === 'settingsCardPiMetrics'", open_fn)
        self.assertIn("drawPiMetricsChartsIfVisible()", open_fn)
        close_fn = _fn("closeSettingsDetail")
        self.assertIn("home.hidden = false;", close_fn)
        self.assertIn("detail.hidden = true;", close_fn)
        self.assertIn("classList.remove('is-settings-active')", close_fn)
        self.assertIn("settingsDetailTitle", close_fn)
        self.assertIn("window.scrollTo(0, 0);", close_fn)
        # switchTab('settings') 는 항상 아이콘 그리드 홈으로 리셋합니다
        switch_fn = _fn("switchTab")
        self.assertIn("if (tabName === 'settings') closeSettingsDetail();", switch_fn)

    def test_existing_shortcuts_open_the_matching_icon_detail(self):
        open_photo = _fn("openPhotoManagePage")
        self.assertIn("settingsPhotoManageGroup", open_photo)
        self.assertIn("switchTab('settings')", open_photo)
        self.assertIn("scrollToPhotoManageGroup", open_photo)
        self.assertIn("openSettingsDetail('settingsCardPhotoCleanup'", _fn("scrollToPhotoManageGroup"))
        self.assertIn("openPhotoManagePage();", _fn("openFaceLabelingPage"))
        self.assertIn("openSettingsDetail('settingsCardPhotoFaces')", _fn("openFaceLabelingPage"))
        self.assertIn("openPhotoManagePage();", _fn("openPhotoDateManage"))
        self.assertIn("openSettingsDetail('settingsCardPhotoScan')", _fn("openPhotoDateManage"))
        self.assertIn("openSettingsDetail('settingsCardPiMetrics'", _fn("openPiMetricsDetails"))
        self.assertIn("switchTab('settings')", _fn("openPiMetricsDetails"))
        show_url = _fn("showTabFromUrl")
        self.assertIn("name === 'photo-manage'", show_url)
        self.assertIn("scrollToPhotoManageGroup();", show_url)
        self.assertIn("openSettingsDetail('settingsCardHealth')", TEMPLATE)

    def test_existing_settings_data_loads_handlers_and_ontoggle_hooks_are_preserved(self):
        switch_fn = _fn("switchTab")
        m = re.search(r"else if \(tabName === 'settings'\) \{(.*?)\n    \}", switch_fn, flags=re.S)
        self.assertIsNotNone(m)
        branch = m.group(1)
        for needle in ("loadHealth();", "loadPiMetrics();", "loadCrawlStatus();", "loadCrawlProgress();",
                       "window.backupPanel.open();", "window.wolPanel.open();", "window.vocPanel.open();",
                       "window.iphoneUsbPanel.open();", "window.storageOverflowPanel.open();",
                       "loadFaceLocalStatus();", "loadUsers();", "loadConfigFile();",
                       "setPhotoMode(manageMode);", "initPhotos();", "loadPhotoAutoLog();",
                       "loadHiddenRules();", "loadPhotoMissing();", "loadDayLinkStatus();",
                       "placeFirstPhotoCursor(photoResultsEl().id);"):
            self.assertIn(needle, branch, needle)
        for needle in ('id="photoMissingBox" ontoggle="if(this.open) loadPhotoMissing()"',
                       'id="photoSensitiveReviewBox" ontoggle="if(this.open) loadSensitiveReview()"',
                       'id="photoFacesBox" ontoggle="if(this.open) loadFacesPanel()"',
                       'id="photoAutoLogBox" ontoggle="if(this.open) loadPhotoAutoLog()"',
                       'id="photoDayLinksBox" ontoggle="if(this.open) loadDayLinkStatus()"',
                       'id="geminiUsageBox" ontoggle="onGeminiUsageToggle(this)"',
                       "photoScanClick()", "photoExifFillClick()", "showCrawlModal()",
                       "restartDashboardServer(this)", "saveConfigFile()", "loadConfigFile(true)"):
            self.assertIn(needle, TEMPLATE, needle)

    def test_admin_rendered_html_has_all_tiles_and_non_admin_isolated(self):
        admin_body = _render_body(True)
        admin_targets = re.findall(r'data-settings-target="([^"]+)"', admin_body)
        self.assertEqual(len(admin_targets), 26)
        for card_id in ALL_TILE_IDS:
            self.assertIn(f'data-settings-target="{card_id}"', admin_body, card_id)
            self.assertIn(f'id="{card_id}"', admin_body, card_id)
        non_body = _render_body(False)
        non_targets = re.findall(r'data-settings-target="([^"]+)"', non_body)
        self.assertEqual(sorted(non_targets), sorted(REGULAR_TILE_IDS))
        for card_id in ADMIN_TILE_IDS + PHOTO_TILE_IDS:
            self.assertNotIn(f'data-settings-target="{card_id}"', non_body, card_id)
            self.assertNotIn(f'id="{card_id}"', non_body, card_id)
        for needle in ('id="settingsPhotoManageGroup"', 'id="settingsCardPlugins"',
                       'id="settingsCardPhotoFaces"', "🔐 관리자 전용", "관리자", "민감"):
            self.assertNotIn(needle, non_body, needle)
        # 비관리자도 자기 타일 6개와 그 상세 카드(일반 카드)는 그대로 쓸 수 있습니다
        self.assertIn('id="settingsDetail" hidden', non_body)
        for card_id in REGULAR_TILE_IDS:
            self.assertIn(f'id="{card_id}"', non_body, card_id)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
