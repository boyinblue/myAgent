#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎨 대시보드 상단 UI 정리 회귀 테스트

- 상단 탭 바의 `설정` 버튼을 문구 없이 ⚙️ 아이콘만 보이는 컴팩트 버튼으로 변경(aria-label/title="설정" 유지)
- 대시보드 상단 부제 "오늘의 기록과 서버 상태를 한눈에 봅니다." 문구 삭제 및 제목 전용 헤더 여백 정리
- 기존 switchTab('settings') · data-tab="settings" · .active 강조 호환 유지

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_dashboard_ui_cleanup.py' -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class DashboardUiCleanupTest(unittest.TestCase):
    def _nav(self):
        start = TEMPLATE.index('<nav class="primary-tabs"')
        end = TEMPLATE.index("</nav>", start)
        return TEMPLATE[start:end]

    def test_settings_button_is_icon_only_with_accessibility_labels(self):
        nav = self._nav()
        self.assertIn('data-tab="settings"', nav)
        self.assertIn("onclick=\"switchTab('settings')\"", nav)
        self.assertIn('aria-label="설정"', nav)
        self.assertIn('title="설정"', nav)
        self.assertIn("⚙️", nav)
        # 아이콘만 보이도록 문구는 남기지 않습니다
        self.assertNotIn(">설정</button>", nav)
        self.assertNotIn("Settings", nav)
        # 기존 탭 버튼 스타일(.primary-tab)과 활성 강조(.active)를 그대로 씁니다
        settings_btn = re.search(r'<button[^>]*data-tab="settings"[^>]*>.*?</button>', nav, flags=re.S)
        self.assertIsNotNone(settings_btn)
        self.assertIn("primary-tab", settings_btn.group(0))
        self.assertIn(".primary-tab.active", TEMPLATE)

    def test_settings_icon_sits_compact_at_right_on_desktop_and_mobile(self):
        # 🎬 동영상 탭이 더해지고 관리자는 메일 탭까지 있어도 한 줄에서 찌그러지지 않게
        # 고정 5열 그리드 대신 유동 flex 로 나눕니다 (탭은 같은 폭으로 늘어나고 설정은 오른쪽 끝 컴팩트)
        tabs = TEMPLATE[TEMPLATE.index(".primary-tabs {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tabs {"))]
        self.assertIn("display: flex;", tabs)
        self.assertNotIn("grid-template-columns: repeat(5, minmax(0, 1fr)) auto;", TEMPLATE)
        tab = TEMPLATE[TEMPLATE.index(".primary-tab {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tab {"))]
        self.assertIn("flex: 1 1 0;", tab)
        self.assertIn(".primary-tab-settings {", TEMPLATE)
        desktop = TEMPLATE[TEMPLATE.index(".primary-tab-settings {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tab-settings {"))]
        self.assertIn("justify-self: end;", desktop)
        self.assertIn("flex: 0 0 auto;", desktop)
        self.assertIn("min-width: 44px;", desktop)
        mobile = TEMPLATE[TEMPLATE.index("@media (max-width: 768px)"):TEMPLATE.index("@media (max-width: 360px)")]
        self.assertIn(".primary-tab-settings { margin-left: auto;", mobile)

    def test_dashboard_subtitle_paragraph_removed_without_extra_gap(self):
        self.assertNotIn("오늘의 기록과 서버 상태를", TEMPLATE)
        start = TEMPLATE.index('id="tab-dashboard"')
        heading_end = TEMPLATE.index("</div>", TEMPLATE.index('<div class="tab-heading tab-heading-compact tab-heading-title-only">', start))
        heading = TEMPLATE[start:heading_end]
        self.assertIn("<h2>대시보드</h2>", heading)
        self.assertNotIn("<p", heading)
        self.assertIn(".tab-heading-title-only { padding-bottom: 0; }", TEMPLATE)
        self.assertIn(".tab-heading-title-only h2 { margin-bottom: 0; }", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
