#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 상세보기 촬영일 줄(<dt>촬영일</dt> + <dd id="photoTakenAtRow">) 중복 회귀 테스트

예전에는 취소 버튼과 applyPhotoTakenAt 이 #photoTakenAtRow(<dd>)의 outerHTML 을
takenAtRowHtml(id) 로 바꾸면서 <dt>촬영일</dt> 까지 새로 끼워 넣어, 기존 <dt>촬영일</dt>
가 그대로 남아 상세보기에 '촬영일' 이 두 개가 됐습니다.

- takenAtRowHtml(id) 는 처음 상세 화면을 그릴 때만 <dt>촬영일</dt> + <dd> 를 함께 반환
- takenAtDdHtml(id) 는 <dd> 부분만 반환
- 수정 취소·저장·삭제 뒤에는 <dd> 만 바꿔 끼워 <dt>촬영일</dt> 가 항상 1개

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import re
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class _RowParser(HTMLParser):
    """상세보기 촬영일 줄 조각에서 <dt> 텍스트와 #photoTakenAtRow <dd> 개수를 셉니다."""

    def __init__(self):
        super().__init__()
        self.dt_texts = []
        self.taken_at_dd_count = 0
        self._in_dt = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "dt":
            self._in_dt = True
            self.dt_texts.append("")
        if tag == "dd" and attrs.get("id") == "photoTakenAtRow":
            self.taken_at_dd_count += 1

    def handle_endtag(self, tag):
        if tag == "dt":
            self._in_dt = False

    def handle_data(self, data):
        if self._in_dt and self.dt_texts:
            self.dt_texts[-1] += data

    @property
    def taken_date_dt_count(self):
        return sum(1 for t in self.dt_texts if t.strip() == "촬영일")


def _parse(fragment):
    p = _RowParser()
    p.feed(fragment)
    p.close()
    return p


def _replace_taken_at_dd(row_html, replacement_html):
    """브라우저가 #photoTakenAtRow(<dd>)의 outerHTML 을 replacement_html 로 바꾸는 것과 같은 텍스트 치환."""
    m = re.search(r'<dd class="photo-taken-at" id="photoTakenAtRow">.*?</dd>', row_html, flags=re.S)
    if m is None:
        raise AssertionError("#photoTakenAtRow <dd> 를 찾지 못했습니다")
    return row_html[:m.start()] + replacement_html + row_html[m.end():]


class TakenAtRowTemplateWiringTest(unittest.TestCase):
    def test_row_html_splits_dt_and_dd(self):
        dd = _fn("takenAtDdHtml")
        self.assertIn('<dd class="photo-taken-at" id="photoTakenAtRow">', dd)
        self.assertNotIn("<dt>", dd)
        row = _fn("takenAtRowHtml")
        self.assertIn("<dt>촬영일</dt>", row)
        self.assertIn("takenAtDdHtml(id)", row)

    def test_cancel_and_apply_replace_only_dd(self):
        edit = _fn("editPhotoTakenAt")
        cancel_line = [line for line in edit.splitlines() if "outerHTML" in line]
        self.assertEqual(len(cancel_line), 1, cancel_line)
        self.assertIn("takenAtDdHtml(${id})", cancel_line[0])
        self.assertNotIn("takenAtRowHtml", cancel_line[0])

        apply = _fn("applyPhotoTakenAt")
        self.assertIn("dd.outerHTML = takenAtDdHtml(id);", apply)
        self.assertNotIn("takenAtRowHtml", apply)

    def test_initial_render_is_only_remaining_row_html_call(self):
        callers = [m.start() for m in re.finditer(r"takenAtRowHtml\s*\(", TEMPLATE)]
        # 함수 정의 1곳 + openPhotoViewer 초기 렌더 1곳만 남아야 합니다
        self.assertEqual(len(callers), 2, callers)
        self.assertIn("${takenAtRowHtml(d.id)}", TEMPLATE)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class TakenAtRowJsBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(
            "var escapeHtml = function (s) { return String(s == null ? '' : s)"
            ".replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;'); };"
        )
        self.ctx.eval("var photoState = { viewerTakenAt: '2026-12-20T13:05:00' };")
        self.ctx.eval("var lastOuter = null;")
        self.ctx.eval("var elPhotoTakenAtRow = { set outerHTML(v) { lastOuter = v; } };")
        self.ctx.eval("var elPhotoViewerDay = { innerHTML: '' };")
        self.ctx.eval(
            "var document = { getElementById: function (id) {"
            " if (id === 'photoTakenAtRow') return elPhotoTakenAtRow;"
            " if (id === 'photoViewerDay') return elPhotoViewerDay;"
            " return null; } };"
        )
        self.ctx.eval("function refreshAfterBulk() {}")
        self.ctx.eval(_fn("formatTakenAt"))
        self.ctx.eval(_fn("photoViewerDayBtnHtml"))
        self.ctx.eval(_fn("takenAtDdHtml"))
        self.ctx.eval(_fn("takenAtRowHtml"))
        self.ctx.eval(_fn("applyPhotoTakenAt"))

    def test_row_html_has_single_dt(self):
        row = self.ctx.eval("takenAtRowHtml(7)")
        parsed = _parse(row)
        self.assertEqual(parsed.taken_date_dt_count, 1)
        self.assertEqual(parsed.taken_at_dd_count, 1)
        self.assertIn("2026-12-20 13:05:00", row)

        dd = self.ctx.eval("takenAtDdHtml(7)")
        self.assertTrue(dd.lstrip().startswith("<dd"))
        self.assertNotIn("<dt>", dd)

    def test_cancel_after_edit_keeps_single_dt(self):
        row = self.ctx.eval("takenAtRowHtml(7)")
        # editPhotoTakenAt 은 dd.innerHTML(입력 폼)만 바꾸므로 <dt>는 그대로입니다. 취소를 누르면 dd만 교체됩니다.
        dd = self.ctx.eval("takenAtDdHtml(7)")
        after = _replace_taken_at_dd(row, dd)
        parsed = _parse(after)
        self.assertEqual(parsed.taken_date_dt_count, 1)
        self.assertEqual(parsed.taken_at_dd_count, 1)

    def test_save_keeps_single_dt_and_shows_new_time(self):
        row = self.ctx.eval("takenAtRowHtml(7)")
        self.ctx.eval(
            "applyPhotoTakenAt(7, { taken_at: '2026-12-21T09:30:00', day: '2026-12-21' })"
        )
        replacement = self.ctx.eval("lastOuter")
        self.assertTrue(replacement.lstrip().startswith("<dd"))
        self.assertNotIn("<dt>", replacement)
        after = _replace_taken_at_dd(row, replacement)
        parsed = _parse(after)
        self.assertEqual(parsed.taken_date_dt_count, 1)
        self.assertEqual(parsed.taken_at_dd_count, 1)
        self.assertIn("2026-12-21 09:30:00", after)
        self.assertIn("deletePhotoTakenAt(7)", after)
        self.assertIn("openDayPage('2026-12-21')", self.ctx.eval("elPhotoViewerDay.innerHTML"))

    def test_delete_keeps_single_dt_and_shows_none(self):
        row = self.ctx.eval("takenAtRowHtml(7)")
        self.ctx.eval("applyPhotoTakenAt(7, { taken_at: null, day: null })")
        replacement = self.ctx.eval("lastOuter")
        self.assertTrue(replacement.lstrip().startswith("<dd"))
        after = _replace_taken_at_dd(row, replacement)
        parsed = _parse(after)
        self.assertEqual(parsed.taken_date_dt_count, 1)
        self.assertEqual(parsed.taken_at_dd_count, 1)
        self.assertIn("없음", after)
        self.assertNotIn("deletePhotoTakenAt", after)
        # 삭제된 상태에서 다시 수정을 열었다가 취소해도 <dt>는 1개
        again = _replace_taken_at_dd(after, self.ctx.eval("takenAtDdHtml(7)"))
        parsed_again = _parse(again)
        self.assertEqual(parsed_again.taken_date_dt_count, 1)
        self.assertEqual(parsed_again.taken_at_dd_count, 1)


if __name__ == "__main__":
    unittest.main()
