"""사진 탭의 👁 보기 / 🔍 필터 접기와 날짜(20260225) 바로 가기."""
import re
import unittest
from pathlib import Path

try:
    import quickjs
except ImportError:
    quickjs = None

TEMPLATE = (Path(__file__).resolve().parent.parent / "templates" / "dashboard.html").read_text(encoding="utf-8")


def js_between(start, end):
    return start + TEMPLATE.split(start, 1)[1].split(end, 1)[0]


@unittest.skipIf(quickjs is None, "quickjs 없음")
class PhotoDateJumpTest(unittest.TestCase):
    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval("""
          var opened = [], toasts = [];
          function openDayPage(d) { opened.push(d); }
          function showPhotoToast(m) { toasts.push(m); }
          function mk(v) { return { value: v, invalid: false, blur: function () {},
            classList: { toggle: function (c, on) { el.invalid = on; }, remove: function () { el.invalid = false; } } }; }
          var el;
        """)
        self.ctx.eval(js_between("function parsePhotoDateInput(", "// 모바일에서는 자물쇠"))

    def parse(self, text):
        return self.ctx.get("parsePhotoDateInput")(text)

    def test_parse(self):
        for text in ("20260225", " 20260225 ", "2026-02-25", "2026.2.25", "2026/2/25"):
            self.assertEqual(self.parse(text), "2026-02-25", text)
        self.assertEqual(self.parse("20240229"), "2024-02-29")
        for text in ("20260230", "20261301", "20260200", "00000101", "202602", "202602251", "abc", ""):
            self.assertEqual(self.parse(text), "", text)

    def test_eight_digits_jump_without_enter(self):
        self.ctx.eval("el = mk('2026022'); onPhotoDateJumpInput(el)")
        self.assertEqual(self.ctx.eval("opened.length"), 0)
        self.ctx.eval("el.value = '20260225'; onPhotoDateJumpInput(el)")
        self.assertEqual(self.ctx.eval("opened.join()"), "2026-02-25")
        self.assertEqual(self.ctx.eval("el.value"), "")

    def test_invalid_date_stays_and_warns(self):
        self.ctx.eval("el = mk('20260230'); onPhotoDateJumpInput(el)")
        self.assertEqual(self.ctx.eval("opened.length"), 0)
        self.assertEqual(self.ctx.eval("toasts.length"), 1)
        self.assertTrue(self.ctx.eval("el.invalid"))
        self.assertEqual(self.ctx.eval("el.value"), "20260230")


class PhotoPanelsTest(unittest.TestCase):
    def test_panels_closed_by_default_and_hold_controls(self):
        view = TEMPLATE.split('id="photoViewPanel" style="display:none;">', 1)[1].split('id="photoFilters"', 1)[0]
        for mode in ("all", "days", "folders", "tags", "map"):
            self.assertIn(f'data-mode="{mode}"', view)
        self.assertIn('id="photoSort"', view)
        self.assertIn('id="photoCols"', view)
        filters = TEMPLATE.split('id="photoFilters" style="display:none;">', 1)[1].split('id="photoFolderFilters"', 1)[0]
        for name in ("photoYear", "photoMonth", "photoType", "photoHas", "photoTag", "photoQuery", "photoFrom"):
            self.assertIn(f'id="{name}"', filters)
        self.assertNotIn("photoTagChip", filters)   # 칩은 접어도 보입니다
        self.assertIsNone(re.search(r"photo(Disl|L)iked", TEMPLATE))

    @unittest.skipIf(quickjs is None, "quickjs 없음")
    def test_toggle_opens_one_at_a_time(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var els = {}, photoState = { mode: 'all' };
          var document = { getElementById: function (id) {
            return els[id] || (els[id] = { style: {}, dataset: {}, attrs: {}, setAttribute: function (k, v) { this.attrs[k] = v; } }); } };
          function updatePhotoFilterBadge() {}
          function shown(id) { return document.getElementById(id).style.display === ''; }
        """)
        ctx.eval(js_between("let photoOpenPanel", "// ---- 📅 날짜로 바로 가기"))
        state = lambda: [ctx.eval(f"shown('{i}')") for i in ("photoViewPanel", "photoFilters", "photoFolderFilters")]
        ctx.eval("syncPhotoFiltersUI()")
        self.assertEqual(state(), [False, False, False])
        ctx.eval("togglePhotoPanel('view')")
        self.assertEqual(state(), [True, False, False])
        ctx.eval("togglePhotoPanel('filter')")
        self.assertEqual(state(), [False, True, False])
        ctx.eval("photoState.mode = 'folders'; syncPhotoFiltersUI()")
        self.assertEqual(state(), [False, False, True])
        ctx.eval("togglePhotoPanel('filter')")
        self.assertEqual(state(), [False, False, False])


if __name__ == "__main__":
    unittest.main()
