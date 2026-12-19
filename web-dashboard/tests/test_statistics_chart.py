#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Statistics 탭 플랫폼 차트 애니메이션 튐 방지 배선 테스트

- 페이지 첫 로드 때 Statistics 탭은 display: none 이므로 loadStats() 가 바로 차트를 그리면
  캔버스가 0 폭으로 만들어진다. 탭을 열 때 다시 그리며 Chart.js 기본 애니메이션(왼쪽에서
  늘어나고 아래에서 올라오는)이 재생되던 문제를 막은 배선을 확인합니다.
- loadStats(): 받은 platform_stats 를 lastPlatformStats 에 보관하고 탭이 보일 때만 그립니다.
- drawChart(): 숨겨진 탭에서는 그리지 않고, 있는 차트는 destroy 하지 않고 데이터만 바꿔
  update('none') 하며, 첫 생성은 requestAnimationFrame 으로 한 프레임 기다립니다.
- drawChart() 옵션: animation: false · animations colors/x/y false · resize 전환 duration 0.
- switchTab('statistics'): 숨겨진 동안 받아 둔 통계로 바로 그립니다 (drawChartIfVisible).

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import re
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class StatisticsChartTemplateTest(unittest.TestCase):
    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_stats_state_variables_declared(self):
        self.assertIn("let platformChart = null;", TEMPLATE)
        self.assertIn("let lastPlatformStats = null;", TEMPLATE)
        self.assertIn("let platformChartRaf = null;", TEMPLATE)

    def test_load_stats_stores_stats_and_draws_only_when_visible(self):
        body = self._fn("loadStats")
        self.assertIn("lastPlatformStats = data.platform_stats || [];", body)
        self.assertIn("drawChartIfVisible();", body)
        # 숨겨진 탭에서도 무조건 그리던 이전 호출이 남아 있으면 안 됩니다
        self.assertNotIn("drawChart(data.platform_stats", body)

    def test_draw_chart_guards_hidden_tab(self):
        body = self._fn("drawChart")
        self.assertIn("lastPlatformStats = platformStats || [];", body)
        self.assertIn("if (!isStatisticsTabActive()) return;", body)
        self.assertIn("document.getElementById('tab-statistics')?.classList.contains('active')",
                      self._fn("isStatisticsTabActive"))

    def test_draw_chart_disables_all_animations(self):
        body = self._fn("drawChart")
        self.assertIn("animation: false,", body)
        self.assertIn("animations: { colors: false, x: false, y: false },", body)
        self.assertIn("transitions: { resize: { animation: { duration: 0 } } },", body)

    def test_draw_chart_updates_existing_chart_in_place(self):
        body = self._fn("drawChart")
        self.assertIn("platformChart.update('none');", body)
        self.assertIn("platformChart.data.labels = lastPlatformStats.map(s => s.platform);", body)
        self.assertIn("platformChart.data.datasets[0].data = lastPlatformStats.map(s => s.count);", body)
        # 탭 전환마다 destroy 후 new Chart 로 다시 만들지 않습니다
        self.assertNotIn("platformChart.destroy()", body)
        self.assertNotIn("platformChart.destroy()", TEMPLATE)

    def test_draw_chart_first_draw_waits_one_frame(self):
        body = self._fn("drawChart")
        self.assertIn("platformChartRaf = requestAnimationFrame(", body)
        self.assertIn("cancelAnimationFrame(platformChartRaf)", body)
        self.assertIn("if (platformChart || !isStatisticsTabActive()) return;", body)

    def test_draw_chart_if_visible_requires_cached_stats_and_tab(self):
        body = self._fn("drawChartIfVisible")
        self.assertIn("if (!lastPlatformStats || !isStatisticsTabActive()) return;", body)
        self.assertIn("drawChart(lastPlatformStats);", body)

    def test_switch_tab_statistics_draws_cached_chart(self):
        body = self._fn("switchTab")
        m = re.search(r"else if \(tabName === 'statistics'\) \{(.*?)\} else if", body, flags=re.S)
        self.assertIsNotNone(m, "switchTab 의 statistics 분기를 찾지 못했습니다")
        branch = m.group(1)
        self.assertIn("drawChartIfVisible();", branch)
        self.assertIn("loadStats();", branch)


if __name__ == "__main__":
    unittest.main()
