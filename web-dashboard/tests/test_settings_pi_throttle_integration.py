#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🌡️ 설정 탭 '라즈베리파이 온도' 카드 — 쓰로틀을 CPU 온도 그래프에 통합 표시 회귀 테스트

- 설정 홈 타일 라벨은 '라즈베리파이 온도'로 짧게 정리(라벨에 '쓰로틀'이 따로 강조되지 않음).
- 설정 상세 카드의 제목은 '🌡️ 라즈베리파이 온도', 별도 쓰로틀 그래프(piThrottleChart)와 라벨은 없앴습니다.
- CPU 온도·사용률 그래프에 쓰로틀을 함께 표시(라벨 '· 쓰로틀', 넓은 1열 pi-chart-wide)하고,
  쓰로틀 dataset(주황 배경 띠·마커·yThr 축·툴팁)은 메인 대시보드와 같은 piTempChartConfig 하나를 씁니다.
- drawPiMetricsCharts 는 두 탭(home·settings) 모두 thr 를 piTempChartConfig 에 넘기고 별도 쓰로틀 차트를 만들지 않습니다.
- 기존 id·JS 훅(settingsCardPiMetrics, piTempChart, piTempBadge, piThrottleBadge 등)은 그대로 유일하게 남아 있습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_settings_pi_throttle_integration.py' -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class SettingsPiThrottleIntegrationTest(unittest.TestCase):
    def _settings_card(self):
        start = TEMPLATE.index('id="settingsCardPiMetrics"')
        end = TEMPLATE.index("</article>", start)
        return TEMPLATE[start:end]

    def test_tile_label_and_card_title_are_cleaned(self):
        self.assertIn('<span class="settings-tile-label">라즈베리파이 온도</span>', TEMPLATE)
        self.assertNotIn('<span class="settings-tile-label">라즈베리파이 온도 · 쓰로틀</span>', TEMPLATE)
        card = self._settings_card()
        self.assertIn("<h3>🌡️ 라즈베리파이 온도</h3>", card)
        self.assertNotIn("라즈베리파이 온도 · 쓰로틀", card)

    def test_settings_card_has_no_separate_throttle_graph(self):
        card = self._settings_card()
        self.assertNotIn("piThrottleChart", card)
        self.assertNotIn("쓰로틀 여부 (0 정상 · 1 제한/저전압)", card)
        self.assertNotIn('<canvas id="piThrottleChart"></canvas>', TEMPLATE)
        self.assertNotIn("piThrottleChartConfig", TEMPLATE)

    def test_cpu_graph_label_and_layout_match_home_integrated_chart(self):
        card = self._settings_card()
        m = re.search(r'<div class="pi-chart-block pi-chart-wide">\s*'
                      r'<div class="pi-chart-label">CPU 온도 \([^<]+</div>\s*'
                      r'<canvas id="piTempChart"></canvas>', card)
        self.assertIsNotNone(m, "설정 CPU 온도 그래프가 넓은 1열 통합 그래프여야 합니다")
        self.assertIn("CPU 온도 (°C) · 사용률 (%) · 쓰로틀", m.group(0))
        # 나머지 그래프(네트워크·디스크)는 2열, PMIC 전력은 넓은 1열로 유지
        self.assertIn('<canvas id="piNetChart"></canvas>', card)
        self.assertIn('<canvas id="piDiskChart"></canvas>', card)
        self.assertIn('<div class="pi-chart-block pi-chart-wide" id="piPowerBlock">', card)

    def test_draw_passes_throttle_for_both_tabs(self):
        draw = _fn("drawPiMetricsCharts")
        self.assertIn("piTempChartConfig(labels, temps, cpus, thr, threshold, yMin, yMax, compact)", draw)
        self.assertNotIn("viewKey === 'home' ? thr : null", draw)
        self.assertNotIn("canvasThrottle", draw)
        self.assertNotIn("piThrottleChartConfig", draw)
        # 두 탭 공통으로 쓰로틀 dataset(배경 띠·마커·숨김 y축·툴팁)을 CPU 그래프에 통합
        temp_cfg = _fn("piTempChartConfig")
        self.assertIn("const withThrottle = Array.isArray(thr);", temp_cfg)
        self.assertIn("label: '쓰로틀'", temp_cfg)
        self.assertIn("yAxisID: 'yThr'", temp_cfg)
        self.assertIn("fill: 'origin'", temp_cfg)
        self.assertIn("pointRadius: (ctx) => (ctx.raw === 1 ? 4 : 0)", temp_cfg)
        self.assertIn("scales.yThr = { display: false, min: 0, max: 1 };", temp_cfg)

    def test_existing_ids_and_hooks_preserved(self):
        for element_id in ("settingsCardPiMetrics", "piMetricsCard", "piTempBadge", "piThrottleBadge",
                           "piTempChart", "piNetChart", "piDiskChart", "piPowerChart"):
            self.assertEqual(TEMPLATE.count(f'id="{element_id}"'), 1, element_id)
        views = TEMPLATE[TEMPLATE.index("const PI_METRICS_VIEWS = {"):TEMPLATE.index("const PI_METRICS_VIEW_KEYS")]
        settings_view = views[views.index("settings: {"):views.index("home: {")]
        self.assertNotIn("canvasThrottle", settings_view)
        self.assertIn("canvasPower: 'piPowerChart'", settings_view)
        # 현재 쓰로틀 상태 배지(piThrottleBadge)는 그대로 남아 있습니다
        self.assertIn("throttleBadge: 'piThrottleBadge'", settings_view)

    def test_main_script_still_parses(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
