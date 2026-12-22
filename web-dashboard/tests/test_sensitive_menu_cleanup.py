#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 민감·숨김 사진 설정 후 목록으로 나갈 때 사진 메뉴·선택 메뉴 막대가 남지 않는지 회귀 테스트

- 사진 상세보기(뷰어)에서 민감 사진으로 지정하면(민감 사진 숨김 상태) 사진 칸이 목록에서 빠지고 뷰어가 닫히는데,
  그때 목록 위에 떠 있던 사진 우클릭 메뉴(#photoMenu)·아이콘 툴팁(#photoTip)이 닫히지 않거나,
  목록에서 사라진 사진이 선택 상태(photoState.selected)에 남아 하단 선택 메뉴 막대(#photoSelBar)가 그대로 떠 있었습니다.
- fix: closePhotoOverlays()(closePhotoMenu + hidePhotoTip)와 forgetRemovedPhotoSelection(id)을 두어
  toggleSensitive·toggleHidden 의 목록 제거 경로, removePhotosFromView, markPhotos·markSelectedPhotos·markSelectedHidden,
  bulkDeleteSelected, refreshAfterBulk, closePhotoViewer 에서 항상 메뉴·툴팁·선택 막대 상태를 정리합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_sensitive_menu_cleanup.py' -v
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


def _branch(body, marker, end_marker="\n    }\n"):
    """함수 본문에서 marker 위치부터 다음 end_marker 까지."""
    start = body.index(marker)
    end = body.index(end_marker, start)
    return body[start:end]


class SensitiveMenuCleanupTest(unittest.TestCase):
    def test_close_overlays_helper_closes_menu_and_tip(self):
        helper = _fn("closePhotoOverlays")
        self.assertIn("closePhotoMenu();", helper)
        self.assertIn("hidePhotoTip();", helper)

    def test_forget_removed_photo_selection_clears_selection_bar(self):
        helper = _fn("forgetRemovedPhotoSelection")
        self.assertIn("photoState.selected.delete(Number(id))", helper)
        self.assertIn("photoState.cursor && !photoState.cursor.isConnected", helper)
        self.assertIn("renderPhotoSelection()", helper)
        self.assertIn("updatePhotoSelBar()", helper)
        # 선택이 비면 하단 선택 메뉴 막대가 닫힙니다
        bar = _fn("updatePhotoSelBar")
        self.assertIn("classList.toggle('show', n > 0)", bar)

    def test_toggle_sensitive_closes_overlays_and_selection_when_photo_leaves_list(self):
        body = _fn("toggleSensitive")
        gone = _branch(body, "if (gone) {")
        self.assertIn("closePhotoOverlays();", gone)
        self.assertIn("forgetRemovedPhotoSelection(id);", gone)
        self.assertIn("closePhotoViewer();", gone)
        # 목록에 남는 경우에도 열린 메뉴·툴팁은 닫습니다
        normal = body[body.index("if (gone) {"):]
        after_return = normal[normal.index("return;\n    }"):]
        self.assertIn("closePhotoOverlays();", after_return)

    def test_toggle_hidden_closes_overlays_and_selection_when_photo_leaves_list(self):
        body = _fn("toggleHidden")
        gone = _branch(body, "if (gone) {")
        self.assertIn("closePhotoOverlays();", gone)
        self.assertIn("forgetRemovedPhotoSelection(id);", gone)
        after_return = body[body.index("return;\n    }"):]
        self.assertIn("closePhotoOverlays();", after_return)

    def test_close_photo_viewer_closes_photo_menu_and_tip(self):
        body = _fn("closePhotoViewer")
        self.assertIn("closePhotoOverlays();", body)
        # 결과적으로 #photoMenu 삭제·#photoTip 숨김까지 이어집니다
        self.assertIn("closePhotoMenu()", _fn("closePhotoOverlays"))
        self.assertIn("hidePhotoTip()", _fn("closePhotoOverlays"))

    def test_bulk_mark_hidden_delete_and_refresh_close_overlays(self):
        self.assertIn("closePhotoOverlays();", _fn("markPhotos"))
        self.assertIn("closePhotoOverlays();", _fn("markSelectedPhotos"))
        self.assertIn("closePhotoOverlays();", _fn("markSelectedHidden"))
        self.assertIn("closePhotoOverlays();", _fn("bulkDeleteSelected"))
        self.assertIn("closePhotoOverlays();", _fn("refreshAfterBulk"))
        remove_view = _fn("removePhotosFromView")
        self.assertIn("closePhotoOverlays();", remove_view)
        self.assertIn("photoState.selected.delete(id)", remove_view)
        self.assertIn("updatePhotoSelBar();", remove_view)

    def test_photo_menu_and_tip_are_body_level_overlays_that_are_cleaned(self):
        # 실제 코드 기준 오버레이: #photoMenu(우클릭 메뉴, body 에 붙음), #photoTip(버튼 툴팁, body 에 붙음),
        # #photoSelBar(하단 선택 메뉴 막대, .show 일 때 보임)
        self.assertIn("menu.id = 'photoMenu';", TEMPLATE)
        self.assertIn("document.body.appendChild(menu);", TEMPLATE)
        self.assertIn("tip.id = 'photoTip';", TEMPLATE)
        self.assertIn("document.body.appendChild(tip);", TEMPLATE)
        self.assertIn("id=\"photoSelBar\"", TEMPLATE)

    def test_main_script_still_parses(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
