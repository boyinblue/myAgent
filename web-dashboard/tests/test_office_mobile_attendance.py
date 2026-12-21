#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""모바일 가상 사무실 — 말풍선 슬림화 + 출근 현황 칩 바 테스트

- dashboard.html: 사무실 캔버스 바로 아래 `officeAttendance` 출근 현황 바, 모바일용 `.office-tag.compact` 상태 점 CSS
- office.js: 캔버스 폭(MOBILE_STAGE_WIDTH) 기준 말풍선 간소화, 출근 현황 칩(작업 중 N명 + 직원별 이름·상태 점) 렌더링,
  칩을 누르면 업무 보고 팝업(openStaffReport) 열기
- esprima · quickjs 구문 검사

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_office_mobile*" -v
"""

import re
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
OFFICE_JS = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")


class OfficeMobileAttendanceTest(unittest.TestCase):
    def _fn(self, source, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n\}}\n", source, flags=re.S)
        if m is None:
            m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}\n", source, flags=re.S)
        if m is None:   # 클래스 메서드(4칸 들여쓰기)
            m = re.search(rf"^    {name}\s*\(.*?\n    \}}\n", source, flags=re.S | re.M)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_attendance_bar_sits_right_between_office_canvas_and_staff_list(self):
        self.assertIn('id="officeAttendance"', TEMPLATE)
        self.assertIn('aria-label="직원 출근 현황', TEMPLATE)
        self.assertLess(TEMPLATE.index('id="officeStage"'), TEMPLATE.index('id="officeAttendance"'))
        self.assertLess(TEMPLATE.index('id="officeAttendance"'), TEMPLATE.index('id="officeStaff"'))
        self.assertIn('<div class="office-attendance" id="officeAttendance"', TEMPLATE)

    def test_mobile_compact_tag_css_and_attendance_chip_css_exist(self):
        for token in (
            ".office-tag.compact { width: 9px; height: 9px;",
            ".office-tag.compact.working { background: #22c55e;",
            ".office-tag.compact.sleeping { background: #f59e0b;",
            ".office-tag.compact.off {",
            ".office-attendance { display: flex; flex-wrap: wrap;",
            ".office-att-summary {",
            ".office-att-summary.idle {",
            ".office-att-live {",
            ".office-att-chip {",
            ".office-att-chip.working { border-color: #86efac;",
            ".office-att-chip.sleeping { border-color: #fcd34d;",
            "@media (prefers-reduced-motion: reduce) { .office-att-live, .office-tag.compact.working { animation: none; } }",
        ):
            self.assertIn(token, TEMPLATE, token)

    def test_office_js_renders_attendance_chips_and_opens_report_popup(self):
        self.assertIn("const attendance = document.getElementById('officeAttendance');", OFFICE_JS)
        self.assertIn("const MOBILE_STAGE_WIDTH = 480;", OFFICE_JS)
        render = self._fn(OFFICE_JS, "renderAttendance")
        self.assertIn("작업 중 ${working}명", render)
        self.assertIn("data-report=\"${escapeHtml(s.key)}\"", render)
        self.assertIn("office-att-chip", render)
        self.assertIn("office-dot ${escapeHtml(s.state)}", render)
        self.assertIn("${escapeHtml(s.name)}</button>", render)
        self.assertIn("REPORT_LABELS[s.state]", render)
        self.assertIn("attendance.contains(focusedEl)", render)
        # 직원 목록 렌더링 때마다 출근 현황 바도 갱신
        render_staff = self._fn(OFFICE_JS, "renderStaff")
        self.assertIn("renderAttendance(staff);", render_staff)
        # 칩을 누르면 업무 보고 팝업이 열립니다 (칩에는 부르기 버튼이 없어 오탈로 부르지 않습니다)
        self.assertIn("const chip = ev.target.closest('[data-report]');", OFFICE_JS)
        self.assertIn("if (chip) openStaffReport(chip.dataset.report);", OFFICE_JS)

    def test_office_js_slims_bubbles_on_narrow_canvas(self):
        update_tag = self._fn(OFFICE_JS, "updateTag")
        self.assertIn("const compact = width > 0 && width <= MOBILE_STAGE_WIDTH;", update_tag)
        self.assertIn("office-tag compact ${cls}", update_tag)
        self.assertIn("this.place === 'away' ? 'off' : (this.state === 'working' ? 'working' : 'sleeping')", update_tag)
        self.assertIn("this.bubble.sprite.scale.setScalar(compact ? 1.0 : 1.5);", update_tag)
        self.assertIn("const anchor = compact ? '-50%' : '-100%';", update_tag)
        # 좁은 화면에서는 이름·상태 글자를 비웁니다 (상세는 칩·탭 팝업에서)
        self.assertIn("if (this.tag.textContent !== '') this.tag.textContent = '';", update_tag)
        # 데스크톱(넓은 캔버스)은 기존 이름 + 상태 말풍선을 그대로 보여 줍니다
        self.assertIn("if (this.tag.textContent !== this.name + note) this.tag.textContent = this.name + note;", update_tag)

    def test_office_js_passes_esprima_and_quickjs(self):
        import esprima
        check = OFFICE_JS.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(check)
        try:
            import quickjs
        except ImportError:
            quickjs = None
        if quickjs is not None:
            ctx = quickjs.Context()
            ctx.eval("function __officeSyntaxCheck() {\n" + OFFICE_JS + "\n}")


if __name__ == "__main__":
    unittest.main()
