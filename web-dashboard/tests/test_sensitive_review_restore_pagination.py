#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔄 자동 해제된 민감 사진 복구 목록 페이지네이션(5장씩) 회귀 테스트

- RESTORE_PAGE_SIZE = 5, sensitiveReview.restore.page 상태를 1로 초기화
- 현재 페이지에 5장만 렌더, 전체가 5장을 넘을 때 ‹ 이전 · N / M 페이지 (총 K건) · 다음 › 표시
- 페이지 범위를 벗어나면 마지막 유효 페이지로 자동 보정
- 체크박스 선택(전체 선택 포함)은 현재 페이지에 렌더된 항목만 대상으로 함
- 관리자 영역(photoSensitiveReviewBox · is_admin_user) 격리 유지

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    match = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if match is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return match.group(0)


def _script_blocks():
    return re.findall(r"<script[^>]*>(.*?)</script>", TEMPLATE, flags=re.S)


class RestorePaginationTemplateTest(unittest.TestCase):
    def test_page_size_is_five_and_state_initialized_to_page_one(self):
        self.assertRegex(TEMPLATE, r"const\s+RESTORE_PAGE_SIZE\s*=\s*5\s*;")
        self.assertIn("page: 1", _fn("resetSensitiveReview"))
        # 복구 목록을 새로 불러올 때도 1페이지부터
        load = _fn("loadAutoUnmarked")
        self.assertGreaterEqual(load.count("page: 1"), 2)   # 성공·실패 두 경로 모두
        self.assertIn("resetSensitiveReview()", _fn("clearSensitiveReview"))

    def test_pager_container_is_inside_admin_only_sensitive_review_box(self):
        self.assertIn('id="photoRestorePager"', TEMPLATE)
        box_start = TEMPLATE.index('id="photoSensitiveReviewBox"')
        box_end = TEMPLATE.index("</details>", box_start)
        box = TEMPLATE[box_start:box_end]
        self.assertIn('id="photoRestorePager"', box)
        # 비관리자에게는 이 박스 자체가 렌더되지 않습니다
        self.assertGreater(box_start, TEMPLATE.index("{% if is_admin_user %}"))
        self.assertIn("is_admin_user", TEMPLATE)
        # 페이지 컨트롤 문구·버튼
        pager = _fn("restorePagerHtml")
        for needle in ("‹ 이전", "다음 ›", "페이지 (총", "setSensitiveReviewPage('restore'", "disabled"):
            self.assertIn(needle, pager, needle)

    def test_render_uses_current_page_slice_and_pager_and_selection_is_page_scoped(self):
        render = _fn("renderSensitiveReview")
        self.assertIn("restorePageItems(r)", render)
        self.assertIn("restorePagerHtml(r)", render)
        self.assertIn("clampRestorePage", render)
        self.assertNotIn("r.items.map(", render)
        # 전체 선택은 현재 페이지에 렌더된 목록(photoRestoreList) 안의 체크박스만 다룹니다
        select_all = _fn("selectAllSensitiveReview")
        self.assertIn("photoRestoreList", select_all)
        self.assertIn("querySelectorAll('input[type=checkbox]')", select_all)
        # 처리 후 줄어든 목록에서 페이지 범위를 벗어나면 보정
        remove = _fn("removeSensitiveReviewItems")
        self.assertIn("clampRestorePage(store)", remove)

    def test_new_functions_parse_with_esprima(self):
        if esprima is None:
            self.skipTest("esprima 없음")
        for name in ("resetSensitiveReview", "restorePageCount", "clampRestorePage", "restorePageItems",
                     "setSensitiveReviewPage", "restorePagerHtml", "renderSensitiveReview",
                     "removeSensitiveReviewItems", "selectAllSensitiveReview"):
            with self.subTest(function=name):
                try:
                    esprima.parseScript(_fn(name))
                except Exception as exc:  # pragma: no cover
                    self.fail(f"{name} 구문 오류: {exc}")


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class RestorePaginationBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.ctx = quickjs.Context()
        ctx = self.ctx
        size = re.search(r"const\s+RESTORE_PAGE_SIZE\s*=\s*(\d+)\s*;", TEMPLATE).group(1)
        ctx.eval(f"var RESTORE_PAGE_SIZE = {size};")
        ctx.eval("""
          var escapeHtml = function (s) { return String(s == null ? '' : s); };
          var photoState = { admin: true };
          var document = {
            _els: {},
            getElementById: function (id) { return this._els[id] || null; },
            querySelectorAll: function () { return []; },
          };
          function makeEl(id) {
            return { id: id, innerHTML: '', textContent: '', style: {}, open: true };
          }
          ['photoRestoreList', 'photoRestorePager', 'photoUnmarkCandidatesList', 'photoRestoreMeta',
           'photoUnmarkCandidatesMeta', 'photoSensitiveReviewCount', 'photoUnmarkMoreBtn'].forEach(function (id) {
            document._els[id] = makeEl(id);
          });
          var sensitiveReview = {
            restore: { items: [], loaded: true, loading: false, page: 1 },
            cand: { items: [], total: 0, loaded: true, loading: false },
          };
          function updateSensitiveReviewButtons() {}
        """)
        for name in ("sensitiveReviewUnlocked", "sensitiveReviewImgUrl", "sensitiveReviewItemHtml",
                     "restorePageCount", "clampRestorePage", "restorePageItems", "restorePagerHtml",
                     "setSensitiveReviewPage", "renderSensitiveReview", "removeSensitiveReviewItems",
                     "resetSensitiveReview", "selectAllSensitiveReview"):
            ctx.eval(_fn(name))

    def _fill(self, count):
        self.ctx.eval(f"""
          sensitiveReview.restore = {{
            items: Array.from({{length: {count}}}, function (_, i) {{
              return {{sha256: 'sha' + i, caption: '사진 ' + i, path: '2026/12/P' + i + '.JPG',
                      tags: ['가족'], logged_at: null, photo_id: null}};
            }}),
            loaded: true, loading: false, page: 1,
          }};
        """)

    def test_renders_only_five_items_per_page(self):
        self._fill(12)
        self.ctx.eval("renderSensitiveReview();")
        page1 = self.ctx.eval("document._els.photoRestoreList.innerHTML")
        self.assertEqual(page1.count('data-kind="restore"'), 5)
        self.assertIn("사진 0", page1)
        self.assertIn("사진 4", page1)
        self.assertNotIn("사진 5", page1)
        pager = self.ctx.eval("document._els.photoRestorePager.innerHTML")
        self.assertIn("1 / 3 페이지 (총 12건)", pager)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 0)\" disabled", pager)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 2)\"", pager)
        meta = self.ctx.eval("document._els.photoRestoreMeta.textContent")
        self.assertIn("12장 · 1/3페이지", meta)

        # 다음 페이지(2) → 사진 5~9, 이전·다음 모두 활성
        self.ctx.eval("setSensitiveReviewPage('restore', 2);")
        page2 = self.ctx.eval("document._els.photoRestoreList.innerHTML")
        self.assertEqual(page2.count('data-kind="restore"'), 5)
        self.assertIn("사진 5", page2)
        self.assertIn("사진 9", page2)
        self.assertNotIn("사진 4", page2)
        pager2 = self.ctx.eval("document._els.photoRestorePager.innerHTML")
        self.assertIn("2 / 3 페이지 (총 12건)", pager2)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 1)\"", pager2)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 3)\"", pager2)

        # 마지막 페이지(3) → 2장, 다음은 비활성
        self.ctx.eval("setSensitiveReviewPage('restore', 3);")
        page3 = self.ctx.eval("document._els.photoRestoreList.innerHTML")
        self.assertEqual(page3.count('data-kind="restore"'), 2)
        self.assertIn("사진 10", page3)
        self.assertIn("사진 11", page3)
        pager3 = self.ctx.eval("document._els.photoRestorePager.innerHTML")
        self.assertIn("3 / 3 페이지 (총 12건)", pager3)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 4)\" disabled", pager3)

    def test_no_pager_when_five_or_fewer(self):
        self._fill(5)
        self.ctx.eval("renderSensitiveReview();")
        self.assertEqual(self.ctx.eval("document._els.photoRestoreList.innerHTML").count('data-kind="restore"'), 5)
        self.assertEqual(self.ctx.eval("document._els.photoRestorePager.innerHTML"), "")
        self.assertEqual(self.ctx.eval("document._els.photoRestoreMeta.textContent"), "5장")

    def test_page_clamps_after_removing_last_page_items(self):
        self._fill(12)
        self.ctx.eval("sensitiveReview.restore.page = 3; renderSensitiveReview();")
        # 3페이지의 2장을 처리해 목록에서 빼면 10장(2페이지)만 남음 → 현재 페이지가 2로 보정
        removed = self.ctx.eval("removeSensitiveReviewItems('restore', ['sha10', 'sha11']);")
        self.assertEqual(removed, 2)
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.page"), 2)
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.items.length"), 10)
        html = self.ctx.eval("document._els.photoRestoreList.innerHTML")
        self.assertEqual(html.count('data-kind="restore"'), 5)
        self.assertIn("사진 5", html)
        pager = self.ctx.eval("document._els.photoRestorePager.innerHTML")
        self.assertIn("2 / 2 페이지 (총 10건)", pager)
        self.assertIn("onclick=\"setSensitiveReviewPage('restore', 3)\" disabled", pager)

    def test_removing_only_items_hides_list_and_pager(self):
        self._fill(6)
        self.ctx.eval("sensitiveReview.restore.page = 2; renderSensitiveReview();")
        self.assertEqual(self.ctx.eval("document._els.photoRestoreList.innerHTML").count('data-kind="restore"'), 1)
        self.ctx.eval("removeSensitiveReviewItems('restore', ['sha5']);")
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.page"), 1)
        self.assertEqual(self.ctx.eval("document._els.photoRestoreList.innerHTML").count('data-kind="restore"'), 5)
        self.ctx.eval("removeSensitiveReviewItems('restore', ['sha0', 'sha1', 'sha2', 'sha3', 'sha4']);")
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.items.length"), 0)
        self.assertIn("남은 검토 대상이 없습니다.", self.ctx.eval("document._els.photoRestoreList.innerHTML"))
        self.assertEqual(self.ctx.eval("document._els.photoRestorePager.innerHTML"), "")

    def test_reset_returns_to_page_one_and_non_admin_sees_nothing(self):
        self._fill(12)
        self.ctx.eval("sensitiveReview.restore.page = 3; resetSensitiveReview();")
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.page"), 1)
        self.assertEqual(self.ctx.eval("sensitiveReview.restore.items.length"), 0)
        self.ctx.eval("photoState.admin = false; sensitiveReview.restore = {items: [{sha256:'a'}], loaded: true, loading: false, page: 2}; renderSensitiveReview();")
        self.assertIn("관리자로 로그인하면", self.ctx.eval("document._els.photoRestoreList.innerHTML"))
        self.assertEqual(self.ctx.eval("document._els.photoRestorePager.innerHTML"), "")

    def test_select_all_only_checks_boxes_on_current_page(self):
        self._fill(12)
        self.ctx.eval("renderSensitiveReview();")
        # 이 페이지에 렌더된 체크박스 5개만 선택됩니다
        checked = self.ctx.eval("""
          (function () {
            var boxes = [];
            var el = document._els.photoRestoreList;
            el.querySelectorAll = function () { return boxes; };
            boxes.push({checked: false}, {checked: false}, {checked: false}, {checked: false}, {checked: false});
            selectAllSensitiveReview('restore', true);
            return boxes.filter(function (b) { return b.checked; }).length;
          })()
        """)
        self.assertEqual(checked, 5)


if __name__ == "__main__":
    unittest.main()
