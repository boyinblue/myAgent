#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🛠 사진 관리 설정 탭 카드 이전 + 🧩 플러그인 · 엔진 설치 허브 회귀 테스트

- 예전 `사진 → 🛠 사진 관리` 페이지(#tab-photo-manage)의 관리·설정 항목이 설정 탭(#tab-settings)의
  관리자 전용 카드 그리드(#settingsPhotoManageGroup, desktop 2열 / mobile 1열)로 옮겨졌는지 확인합니다.
  - 옮긴 기존 id 전부가 그대로 1개씩 유지되고, 예전 #tab-photo-manage 는 남아 있지 않습니다.
  - 기존 ontoggle 패널은 설정 탭 진입(switchTab('settings')) 시 정상 로드되도록 연결됐습니다.
  - 사진 탭에는 작은 바로가기 `⚙️ 설정에서 관리 →` 하나만 남았습니다.
- `👥 얼굴 인식 로컬 엔진 (Pi · buffalo_l)` 카드는 `🧩 플러그인 · 엔진 설치` 허브 카드의 첫 `.plugin-item`
  으로 개편됐고, 기존 #settingsFaceLocal* id·API 를 그대로 재사용합니다.
- ffmpeg · rclone 은 시스템 패키지라 실제 상태·버전 배지를 보여 주는 읽기 전용 항목(설치 버튼 없음)이고,
  whisper(faster-whisper)만 Pi .venv 에 일반 권한으로 설치하는 버튼과 상태·로그 표시를 가집니다.
- 비관리자 HTML 에는 어느 것도 노출되지 않습니다 ({% if is_admin_user %} 격리 유지).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_settings_photo_cards_and_plugin_hub.py' -v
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

# 예전 사진 관리 페이지(#tab-photo-manage) 안에 있던 id 전부 (tab-photo-manage 자체만 사라졌습니다)
MOVED_PHOTO_MANAGE_IDS = [
    "photoScanBtn", "photoScanStatus", "photoExifFillBtn", "photoExifFillStatus",
    "photoManageSensitiveBtn", "photoManageAdminBtn", "photoManageTrashBtn",
    "photoManageSensitiveModeBtn", "photoManageMissingNote", "photoManageMissingCount",
    "photoSimilarFilters", "photoDistance", "photoDbProgress", "photoDbProgressTitle",
    "photoDbProgressElapsed", "photoDbProgressFill", "photoDbProgressText",
    "photoMissingBox", "photoMissingCount", "photoMissingPurgeAll", "photoMissingStatus",
    "photoMissingList", "photoHiddenRulesBox", "photoHiddenRulesCount", "photoHiddenRulesInput",
    "photoHiddenRulesTag", "photoHiddenRulesAction", "photoHiddenRulesStatus", "photoHiddenRulesList",
    "photoSensitiveReviewBox", "photoSensitiveReviewCount", "photoRestoreMeta", "photoRestoreApply",
    "photoRestoreDismiss", "photoRestoreList", "photoRestorePager", "photoUnmarkCandidatesMeta",
    "photoUnmarkApprove", "photoUnmarkDismiss", "photoUnmarkMoreBtn", "photoUnmarkCandidatesList",
    "photoFacesBox", "photoFacesCount", "photoFacesStatus", "photoFacesEngine",
    "photoFacesLocalEngine", "photoFacesLocalBadge", "photoFacesLocalInstallBtn",
    "photoFacesLocalNote", "photoFacesLocalLog", "photoFacesScanBtn", "photoFacesScanLimit",
    "photoFacesScanOnlyPeople", "photoFacesClusterBtn", "photoFacesScanLine", "photoFacesScanText",
    "photoFacesScanBar", "photoFacesScanFill", "photoFaceClustersMeta", "photoFaceClusters",
    "photoFacePeopleMeta", "photoFacePeople", "photoAutoLogBox", "photoAutoLogCount",
    "photoAutoLogAction", "photoAutoLogQuery", "photoAutoLogStatus", "photoAutoLogList",
    "photoDayLinksBox", "dayLinksSummary", "dayLinksMaxDistance", "dayLinksForce",
    "dayLinksRunBtn", "dayLinksRefreshBtn", "dayLinksStatus", "photoManageResults",
    "photoManageMoreBtn",
]

PHOTO_MANAGE_CARD_IDS = [
    "settingsCardPhotoScan", "settingsCardPhotoCleanup", "settingsCardPhotoMissing",
    "settingsCardPhotoHiddenRules", "settingsCardPhotoSensitiveReview", "settingsCardPhotoFaces",
    "settingsCardPhotoAutoLog", "settingsCardPhotoDayLinks", "settingsCardPhotoTagWeights",
]


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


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


class SettingsPhotoManageCardsTest(unittest.TestCase):
    def test_photo_manage_page_is_gone_and_lives_in_settings_admin_cards(self):
        self.assertNotIn('id="tab-photo-manage"', TEMPLATE)
        settings_idx = TEMPLATE.index('id="tab-settings"')
        group_idx = TEMPLATE.index('id="settingsPhotoManageGroup"')
        self.assertLess(settings_idx, group_idx, "🛠 사진 관리 그룹이 설정 탭 안에 없습니다")
        # 관리자 전용 블록 안 (여는 if 와 첫 endif 사이)
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, group_idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, group_idx)
        self.assertLess(group_idx, close_if)
        group_html = TEMPLATE[group_idx:close_if]
        for card_id in PHOTO_MANAGE_CARD_IDS:
            self.assertEqual(TEMPLATE.count(f'id="{card_id}"'), 1, card_id)
            self.assertIn(f'id="{card_id}"', group_html, card_id)
        # 그리드는 설정 탭의 반응형 카드 그리드(desktop 2열 / mobile 1열)를 그대로 씁니다
        self.assertIn('<div class="settings-grid">', group_html)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", TEMPLATE)
        self.assertIn("#tab-settings .settings-grid { grid-template-columns: minmax(0, 1fr); gap: 12px; }", TEMPLATE)

    def test_every_moved_id_is_preserved_exactly_once(self):
        for element_id in MOVED_PHOTO_MANAGE_IDS:
            self.assertEqual(TEMPLATE.count(f'id="{element_id}"'), 1,
                             f"옮긴 기존 id {element_id!r} 가 1개가 아닙니다")

    def test_panels_are_connected_to_settings_tab_entry(self):
        body = _fn("switchTab")
        self.assertNotIn("photo-manage", body)
        settings_branch = re.search(r"else if \(tabName === 'settings'\) \{(.*?)\n    \}", body, flags=re.S)
        self.assertIsNotNone(settings_branch)
        branch = settings_branch.group(1)
        for needle in ("settingsPhotoManageGroup", "setPhotoMode(manageMode)", "initPhotos();",
                       "loadPhotoAutoLog();", "loadHiddenRules();", "loadPhotoMissing();",
                       "loadDayLinkStatus();", "placeFirstPhotoCursor(photoResultsEl().id);"):
            self.assertIn(needle, branch, needle)
        # 결과 컨테이너/더보기 버튼은 설정 탭의 사진 관리 모드일 때만 photoManageResults 를 씁니다
        on_manage = re.search(r"function onPhotoManagePage\(\)[^\n]*", TEMPLATE).group(0)
        self.assertIn("onPhotoSettingsTab()", on_manage)
        self.assertIn("PHOTO_MANAGE_MODES.includes(photoState.mode)", on_manage)
        self.assertNotIn("tab-photo-manage", on_manage)
        on_settings = re.search(r"function onPhotoSettingsTab\(\)[^\n]*", TEMPLATE).group(0)
        self.assertIn("tab-settings", on_settings)
        self.assertNotIn("tab-photo-manage", TEMPLATE)
        # 목록 열기 함수는 설정 탭으로 전환하고 사진 관리 그룹으로 스크롤합니다
        open_fn = _fn("openPhotoManagePage")
        self.assertIn("settingsPhotoManageGroup", open_fn)
        self.assertIn("switchTab('settings')", open_fn)
        self.assertIn("scrollToPhotoManageGroup", open_fn)
        # 예전 사진 관리 페이지에서 오던 헬스체크·사무실 링크도 그대로 동작합니다
        self.assertIn("openPhotoManagePage();", _fn("openPhotoDateManage"))
        self.assertIn("openPhotoManagePage();", _fn("openFaceLabelingPage"))
        self.assertIn("openFaceLabelingPage()", TEMPLATE)
        # 예전 해시(#photo-manage) 북마크는 설정 탭 사진 관리 그룹으로 이어 줍니다
        self.assertIn("name === 'photo-manage'", _fn("showTabFromUrl"))
        self.assertIn("scrollToPhotoManageGroup();", _fn("showTabFromUrl"))
        # ontoggle 로 열 때만 불러오던 패널들의 훅은 그대로 살아 있습니다
        for needle in ('id="photoMissingBox" ontoggle="if(this.open) loadPhotoMissing()"',
                       'id="photoSensitiveReviewBox" ontoggle="if(this.open) loadSensitiveReview()"',
                       'id="photoFacesBox" ontoggle="if(this.open) loadFacesPanel()"',
                       'id="photoAutoLogBox" ontoggle="if(this.open) loadPhotoAutoLog()"',
                       'id="photoDayLinksBox" ontoggle="if(this.open) loadDayLinkStatus()"'):
            self.assertIn(needle, TEMPLATE)

    def test_photos_tab_keeps_only_small_shortcut_link(self):
        photos_idx = TEMPLATE.index('id="tab-photos"')
        settings_idx = TEMPLATE.index('id="tab-settings"')
        photos_html = TEMPLATE[photos_idx:settings_idx]
        self.assertIn('id="photoManageOpenBtn"', photos_html)
        self.assertIn("⚙️ 설정에서 관리 →", photos_html)
        self.assertIn("openPhotoManagePage()", photos_html)
        # 사진 탭 안에는 예전 관리자 패널이 하나도 남아 있지 않습니다
        for moved in ("photoHiddenRulesBox", "photoSensitiveReviewBox", "photoFacesBox",
                      "photoMissingBox", "photoAutoLogBox", "photoDayLinksBox", "photoScanBtn"):
            self.assertNotIn(f'id="{moved}"', photos_html, moved)

    def test_admin_rendered_html_has_cards_but_non_admin_has_none(self):
        admin_body = _render_body(True)
        self.assertIn('id="settingsPhotoManageGroup"', admin_body)
        for card_id in PHOTO_MANAGE_CARD_IDS:
            self.assertIn(f'id="{card_id}"', admin_body, card_id)
        non_admin_body = _render_body(False)
        for needle in ('id="settingsPhotoManageGroup"', 'id="settingsCardPhotoCleanup"',
                       'id="settingsCardPhotoMissing"', 'id="settingsCardPhotoFaces"',
                       'id="settingsCardPlugins"', "plugin-item"):
            self.assertNotIn(needle, non_admin_body, needle)
        self.assertNotIn("관리자", non_admin_body)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


class PluginInstallHubCardTest(unittest.TestCase):
    def _plugin_card(self):
        start = TEMPLATE.index('id="settingsCardPlugins"')
        # 카드 시작(<article)부터 끝까지
        start = TEMPLATE.rfind("<article", 0, start)
        end = TEMPLATE.index("</article>", start) + len("</article>")
        return TEMPLATE[start:end]

    def test_plugin_hub_card_replaces_face_local_card(self):
        card = self._plugin_card()
        self.assertIn("🧩 플러그인 · 엔진 설치", card)
        self.assertIn('id="pluginInstallList"', card)
        self.assertNotIn("settingsCardFaceLocal", TEMPLATE)
        # 관리자 전용 블록 안
        start = TEMPLATE.index('id="settingsCardPlugins"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, start)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, start)
        self.assertLess(start, close_if)
        # settings-card 그리드 카드 (wide)
        self.assertIn('class="settings-card settings-card-wide" id="settingsCardPlugins"', TEMPLATE)

    def test_first_plugin_item_reuses_settings_face_local_ids_and_api(self):
        card = self._plugin_card()
        self.assertEqual(card.count('class="plugin-item"'), 4)   # 허브 항목 4개 모두 실제 상태를 표시합니다
        li_start = card.rfind('<li', 0, card.index('id="pluginItemFaceLocal"'))
        first = card[li_start:card.index('id="pluginItemFfmpeg"')]
        self.assertIn('class="plugin-item"', first)
        for needle in ("👤 얼굴 인식 로컬 엔진 (Pi · buffalo_l)", 'id="settingsFaceLocalBadge"',
                       'id="settingsFaceLocalNote"', 'id="settingsFaceLocalLog"',
                       'id="settingsFaceLocalInstallBtn"', "installFaceLocalEngine()", "📦 설치",
                       'id="settingsFaceLocalCard"', "openFaceLabelingPage()"):
            self.assertIn(needle, first, needle)
        # 기존 API · 동기화 로직 재사용
        self.assertIn("/api/faces/local-engine/status", TEMPLATE)
        self.assertIn("/api/faces/local-engine/install", TEMPLATE)
        targets = TEMPLATE[TEMPLATE.index("const FACE_LOCAL_TARGETS = ["):]
        targets = targets[:targets.index("];")]
        for element_id in ("photoFacesLocalBadge", "photoFacesLocalInstallBtn",
                           "settingsFaceLocalBadge", "settingsFaceLocalInstallBtn"):
            self.assertIn(element_id, targets, element_id)

    def test_ffmpeg_and_rclone_items_show_real_status_without_install_button(self):
        card = self._plugin_card()
        for item_id, label, badge_id, note_id in (
            ("pluginItemFfmpeg", "ffmpeg", "pluginFfmpegBadge", "pluginFfmpegNote"),
            ("pluginItemRclone", "rclone", "pluginRcloneBadge", "pluginRcloneNote"),
        ):
            self.assertEqual(card.count(f'id="{item_id}"'), 1, item_id)
            i = card.rfind('<li', 0, card.index(f'id="{item_id}"'))
            j = card.index("</li>", i)
            item_html = card[i:j]
            self.assertIn('class="plugin-item"', item_html)
            self.assertNotIn("plugin-item-soon", item_html)
            self.assertNotIn("준비 중", item_html)
            self.assertIn(label, item_html)
            self.assertIn(f'id="{badge_id}"', item_html, badge_id)
            self.assertIn(f'id="{note_id}"', item_html, note_id)
            self.assertIn("확인 중…", item_html)
            self.assertNotIn("<button", item_html, f"{item_id} 는 시스템 패키지라 설치 버튼이 없어야 합니다")
            self.assertNotIn("onclick=", item_html, item_id)

    def test_whisper_item_has_install_button_status_and_log(self):
        card = self._plugin_card()
        i = card.rfind('<li', 0, card.index('id="pluginItemWhisper"'))
        item_html = card[i:card.index("</li>", i)]
        self.assertIn('class="plugin-item"', item_html)
        self.assertNotIn("plugin-item-soon", item_html)
        for needle in ('id="pluginWhisperBadge"', 'id="pluginWhisperNote"', 'id="pluginWhisperLog"',
                       'id="pluginWhisperInstallBtn"', "installWhisperEngine()", "📦 설치"):
            self.assertIn(needle, item_html, needle)
        # 상태·설치 API 와 폴링·실패 로그 표시 로직
        for token in ("/api/plugins/status", "/api/plugins/whisper/install", "loadPluginHubStatus()",
                      "installWhisperEngine()", "renderPluginHubStatus()", "schedulePluginHubPoll(3000)",
                      "'미설치'", "'설치 중…'", "'사용 가능", "'설치 실패'", "'확인 실패'", "confirm(", "log_tail"):
            self.assertIn(token, TEMPLATE, f"스크립트에 {token!r} 가 없습니다")
        # 설정 탭에 들어가거나 카드를 열 때 상태를 불러옵니다
        switch_fn = _fn("switchTab")
        settings_branch = re.search(r"else if \(tabName === 'settings'\) \{(.*?)\n    \}", switch_fn, flags=re.S)
        self.assertIsNotNone(settings_branch)
        self.assertIn("loadPluginHubStatus();", settings_branch.group(1))
        self.assertIn("if (cardId === 'settingsCardPlugins') loadPluginHubStatus();", _fn("openSettingsDetail"))

    def test_plugin_hub_hint_describes_real_behavior(self):
        card = self._plugin_card()
        self.assertIn("ffmpeg · rclone 은 시스템 패키지라 설치 상태·버전만 표시", card)
        self.assertIn("일반 권한으로 설치", card)
        self.assertIn("sudo · apt 미사용", card)
        # 준비 중 자리표시 전용 스타일은 더 이상 남아 있지 않습니다
        self.assertNotIn("plugin-item-soon", TEMPLATE)

    def test_plugin_hub_is_admin_only_in_rendered_html(self):
        admin_body = _render_body(True)
        for needle in ('id="settingsCardPlugins"', "🧩 플러그인 · 엔진 설치", 'id="settingsFaceLocalBadge"',
                       'id="settingsFaceLocalInstallBtn"',
                       'id="pluginItemFfmpeg"', 'id="pluginItemRclone"', 'id="pluginItemWhisper"',
                       'id="pluginFfmpegBadge"', 'id="pluginRcloneBadge"', 'id="pluginWhisperBadge"',
                       'id="pluginWhisperInstallBtn"', 'id="pluginWhisperLog"'):
            self.assertIn(needle, admin_body, needle)
        non_admin_body = _render_body(False)
        for needle in ('id="settingsCardPlugins"', "🧩 플러그인", 'id="settingsFaceLocalBadge"',
                       'id="settingsFaceLocalInstallBtn"', "plugin-item", "pluginItemFfmpeg",
                       'id="pluginWhisperInstallBtn"', 'id="pluginFfmpegBadge"'):
            self.assertNotIn(needle, non_admin_body, needle)


if __name__ == "__main__":
    unittest.main()
