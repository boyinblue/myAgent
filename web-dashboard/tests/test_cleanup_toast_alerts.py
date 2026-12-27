#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💬 삭제·정리 완료 알림 3초 자동 닫힘 토스트 회귀 테스트

- 삭제·정리 완료 팝업(cleanupSummary 계열)은 기존 alert() 대신 하단 토스트(.photo-toast)로
  띄우고 3초(3000ms) 뒤 스스로 닫힙니다.
- 건너뜀(skipped)·지우지 못해 휴지통에 남음(left_in_trash · total.left)·오류(error) ·
  되돌린 사진이 없음·indexed 안 된 파일(unindexed) 같은 경고/부분 실패는 지금처럼 alert()로
  보여 줍니다.
- showPhotoToast 는 메시지를 textContent 로만 넣고(HTML 해석 없음), 새 토스트가 뜨면 이전
  타이머를 clearTimeout 으로 지워 연달아 떠도 타이머가 겹치지 않습니다.

실행: cd web-dashboard/tests && python3 -m unittest test_cleanup_toast_alerts -v
"""

import re
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _between(start, end):
    i = TEMPLATE.index(start)
    j = TEMPLATE.index(end, i)
    return TEMPLATE[i:j]


class CleanupToastTemplateTest(unittest.TestCase):
    def test_no_success_alert_left_for_cleanup_summary(self):
        self.assertNotIn("alert(cleanupSummary", TEMPLATE)
        # 실패(되돌린 파일 없음) 안내는 경고이므로 alert 를 그대로 둡니다
        self.assertIn("alert(data.skipped.length ? restoreSummary(data) : '이미 되돌렸거나 정리함에 없는 파일입니다.')", TEMPLATE)
        self.assertIn("if (data.unindexed) alert(restoreSummary(data));\n    else showPhotoToast('↩ 원래 위치로 되돌렸습니다');", TEMPLATE)

    def test_helper_shows_toast_3000ms_or_alert_for_warning(self):
        fn = _fn("showCleanupResult")
        self.assertIn("const CLEANUP_TOAST_MS = 3000;", TEMPLATE)
        self.assertIn("if (warn) alert(msg);", fn)
        self.assertIn("else showPhotoToast(msg, CLEANUP_TOAST_MS);", fn)

    def test_eight_completion_sites_use_show_cleanup_result(self):
        calls = TEMPLATE.count("showCleanupResult(") - 1   # 정의 1곳 제외
        self.assertEqual(calls, 8)
        sites = ["cleanupFolderOverlap", "bulkDeletePermanently", "bulkDeleteSelected", "runSimilarAction",
                 "cleanupHeicPairs", "docsTrashSelected", "cleanupDuplicateGroups", "restorePhotoBatch"]
        for name in sites:
            with self.subTest(site=name):
                fn = _fn(name)
                self.assertIn("showCleanupResult(", fn)
                self.assertNotIn("alert(cleanupSummary", fn)

    def test_partial_failure_and_error_still_warn_with_alert(self):
        # 완전 삭제: 지우지 못해 휴지통에 남은 파일·건너뜀·지운 것 없음 → 경고(alert)
        fn = _fn("bulkDeletePermanently")
        self.assertIn("지우지 못해 휴지통에 남았습니다", fn)
        self.assertIn("showCleanupResult(summary, !data.purged || !!data.left_in_trash || (data.skipped || []).length > 0);", fn)
        # HEIC·JPG 짝 정리: 오류·남은 파일·건너뜀 → 경고(alert)
        fn = _fn("cleanupHeicPairs")
        self.assertIn("showCleanupResult(summary, !!error || !total.moved || !!total.left || total.skipped.length > 0);", fn)
        self.assertIn("error = `\\n\\n❌ ${e && e.message ? e.message : e}`;", fn)
        # 비슷한 사진 묶음: 건너뜀 → 경고(alert), 나머지 사이트: 건너뜀·이동 0건 → 경고(alert)
        fn = _fn("runSimilarAction")
        self.assertIn("showCleanupResult(cleanupSummary(data, '휴지통으로 옮겼습니다'), skipped > 0 || !data.moved);", fn)
        for name in ("cleanupFolderOverlap", "bulkDeleteSelected", "docsTrashSelected", "cleanupDuplicateGroups"):
            with self.subTest(site=name):
                self.assertIn("showCleanupResult(cleanupSummary(data), !data.moved || (data.skipped || []).length > 0);", _fn(name))
        # 휴지통 묶음 되돌리기: 되돌린 것 없음·unindexed·건너뜀 → 경고(alert)
        self.assertIn("showCleanupResult(restoreSummary(data), !data.restored || !!data.unindexed || (data.skipped || []).length > 0);",
                      _fn("restorePhotoBatch"))
        # API/네트워크 오류 alert 는 그대로 남아 있습니다
        for name in ("cleanupFolderOverlap", "bulkDeletePermanently", "bulkDeleteSelected", "runSimilarAction",
                     "docsTrashSelected", "cleanupDuplicateGroups"):
            with self.subTest(error_site=name):
                self.assertIn("alert('❌ '", _fn(name))

    def test_show_photo_toast_uses_text_content_and_resets_timer(self):
        fn = _fn("showPhotoToast")
        self.assertIn("el.textContent = msg;", fn)
        self.assertNotIn("innerHTML", fn)
        self.assertIn("clearTimeout(showPhotoToast._t);", fn)
        self.assertIn("showPhotoToast._t = setTimeout(() => el.classList.remove('show'), ms);", fn)
        # 토스트 CSS 는 줄바꿈을 그대로 보여 줄 수 있게 pre-line (메시지는 textContent 로만 들어갑니다)
        css = _between(".photo-toast {", ".photo-toast.show")
        self.assertIn("white-space: pre-line;", css)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class CleanupToastBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval("var alerts = []; var toasts = [];")
        ctx.eval("function alert(m) { alerts.push(String(m)); }")
        ctx.eval("function showPhotoToast(msg, ms) { toasts.push([String(msg), ms]); }")
        ms = re.search(r"const CLEANUP_TOAST_MS = (\d+);", TEMPLATE).group(1)
        ctx.eval(f"const CLEANUP_TOAST_MS = {ms};")
        ctx.eval(_fn("cleanupSummary"))
        ctx.eval(_fn("showCleanupResult"))
        return ctx

    def test_success_goes_to_toast_for_3_seconds(self):
        ctx = self._ctx()
        out = ctx.eval("showCleanupResult(cleanupSummary({ moved: 3, skipped: [] }, '완전히 지웠습니다')); JSON.stringify({ alerts, toasts });")
        self.assertEqual(out, '{"alerts":[],"toasts":[["✅ 3개 파일을 완전히 지웠습니다.",3000]]}')

    def test_warning_goes_to_alert_with_skipped_detail(self):
        ctx = self._ctx()
        out = ctx.eval(
            "showCleanupResult(cleanupSummary({ moved: 2, skipped: [{ path: 'a/X.JPG', reason: '파일이 없음' }] },"
            " '완전히 지웠습니다') + '\\n⚠️ 1개는 지우지 못해 휴지통에 남았습니다.', true); JSON.stringify({ alerts, toasts });"
        )
        self.assertEqual(out.count('"toasts":[]'), 1)
        self.assertIn("건너뜀 1개", out)
        self.assertIn("a/X.JPG: 파일이 없음", out)
        self.assertIn("지우지 못해 휴지통에 남았습니다", out)

    def test_toast_overwrites_text_and_clears_previous_timer(self):
        ctx = quickjs.Context()
        ctx.eval(
            "var created = null; var appended = []; var timers = {}; var nextId = 1;"
            "var document = {"
            "  getElementById: function(id) { return created && created.id === id ? created : null; },"
            "  createElement: function(tag) { created = { tag: tag, id: '', className: '', textContent: '', attrs: {},"
            "    classList: { on: {}, add: function(c) { this.on[c] = true; }, remove: function(c) { delete this.on[c]; },"
            "      contains: function(c) { return !!this.on[c]; } },"
            "    setAttribute: function(k, v) { this.attrs[k] = v; } }; return created; },"
            "  body: { appendChild: function(el) { appended.push(el); } } };"
            "function setTimeout(fn, ms) { var id = nextId++; timers[id] = { fn: fn, ms: ms }; return id; }"
            "function clearTimeout(id) { delete timers[id]; }"
        )
        ctx.eval(_fn("showPhotoToast"))
        # HTML 처럼 보이는 글자도 textContent 로만 들어가고 innerHTML 은 없습니다
        ctx.eval("showPhotoToast('<b>3개</b> 파일을 완전히 지웠습니다.', 3000);")
        self.assertEqual(ctx.eval("created.textContent"), "<b>3개</b> 파일을 완전히 지웠습니다.")
        self.assertEqual(ctx.eval("created.innerHTML === undefined"), True)
        self.assertEqual(ctx.eval("created.classList.contains('show')"), True)
        self.assertEqual(ctx.eval("Object.keys(timers).length"), 1)
        first = ctx.eval("Object.keys(timers)[0]")
        self.assertEqual(ctx.eval(f"timers[{first}].ms"), 3000)
        # 연달아 뜨면 앞선 타이머를 지우고 새 타이머 하나만 남습니다
        ctx.eval("showPhotoToast('두 번째 안내', 3000);")
        self.assertEqual(ctx.eval("Object.keys(timers).length"), 1)
        self.assertNotEqual(ctx.eval("Object.keys(timers)[0]"), first)
        # 타이머가 끝나면 .show 만 떼어 스스로 닫힙니다
        ctx.eval("var only = Object.keys(timers)[0]; timers[only].fn();")
        self.assertEqual(ctx.eval("created.classList.contains('show')"), False)


if __name__ == "__main__":
    unittest.main()
