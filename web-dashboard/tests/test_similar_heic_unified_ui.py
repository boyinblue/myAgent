#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🪞 비슷한 사진 정리 · 📎 HEIC·JPG 짝 통합 UI + 좌우 비교 표기 · 대표 배지 단일화 회귀 테스트

- HEIC·JPG 짝은 비슷한 사진 정리 안의 탭(setSimilarView('heic'))으로 통합 — 별도 모드 버튼 제거
- 예전 #heic-pairs / #heic 주소는 설정 탭의 비슷한 사진 정리 → HEIC·JPG 짝 탭으로 열기
- 알림 함수(openHeicPairsCheckView)는 통합 탭으로 이동
- 좌우 비교 문구는 photo_diff 가 같은 형식(판정 · 형식 · 해상도 · 용량)으로 만들고, UI 는 접두 이모지를 덧붙이지 않음
- ⭐ 추천 배지 제거 — 시스템이 고르거나 사용자가 바꾼 대표 모두 📌 대표 하나, 나머지는 '대표로 지정'

실행: cd web-dashboard/tests && python3 -m unittest test_similar_heic_unified_ui -v
"""

import re
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def between(start, end):
    i = TEMPLATE.index(start)
    j = TEMPLATE.index(end, i)
    return TEMPLATE[i:j]


class SimilarHeicUnifiedUiTest(unittest.TestCase):
    def test_heic_pairs_is_a_tab_inside_similar_cleanup_not_a_separate_mode_button(self):
        self.assertNotIn('data-mode="heic"', TEMPLATE)
        head = between("function similarHeadHtml(d)", "function similarGroupHtml(g)")
        self.assertIn("tab('heic', '📎 HEIC·JPG 짝')", head)
        self.assertIn("onclick=\"setSimilarView('${view}')\"", head)

    def test_legacy_heic_mode_redirects_to_similar_heic_tab(self):
        mode = between("function setPhotoMode(mode, keepSort = false)", "const similarFilters")
        self.assertIn("if (mode === 'heic')", mode)
        self.assertIn("similarView.view = 'heic'", mode)
        self.assertIn("mode = 'similar'", mode)

    def test_hash_heic_pairs_opens_heic_tab(self):
        show = between("async function showTabFromUrl()", "// ---------------- Settings 탭")
        self.assertIn("name === 'heic-pairs'", show)
        self.assertIn("similarView.view = 'heic'", show)
        self.assertIn("photoState.manageMode = 'similar'", show)

    def test_notification_opens_integrated_heic_tab(self):
        fn = between("function openHeicPairsCheckView()", "function openHeicPairsView()")
        self.assertIn("similarView.view = 'heic'", fn)
        self.assertIn("setPhotoMode('similar')", fn)
        self.assertNotIn("setPhotoMode('heic')", fn)

    def test_heic_tab_renders_inside_similar_results_and_polls_only_in_that_tab(self):
        load = between("} else if (photoState.mode === 'similar') {", "} else if (photoState.mode === 'sensitive') {")
        self.assertIn("if (similarView.view === 'heic')", load)
        self.assertIn("/api/photos/heic-pairs", load)
        self.assertIn("similarHeadHtml({ counts", load)
        self.assertIn("heicPairsHeadHtml(data)", load)
        self.assertIn("function onSimilarHeicView()", TEMPLATE)
        poll = between("async function pollHeicPairs()", "function heicPairHtml(g)")
        self.assertIn("onSimilarHeicView()", poll)
        self.assertNotIn("photoState.mode !== 'heic'", poll)

    def test_no_recommend_star_badge_and_single_representative_label(self):
        self.assertNotIn("photo-best", TEMPLATE)
        self.assertNotIn("⭐ 추천", TEMPLATE)
        self.assertNotIn("기준 사진", TEMPLATE)
        cell = between("function photoCell(item, bestId = null, extra = '')", "// ---- 사진 노출·클릭 추적")
        self.assertIn("cls.push('keep')", cell)
        mark = between("function markSimilarGroup(gi)", "function setSimilarKeep(gi, id)")
        self.assertIn("keepOn ? '📌 대표' : '대표로 지정'", mark)
        self.assertIn("keepBtn.disabled = keepOn", mark)

    def test_rotate_refreshes_heic_pair_judgments(self):
        """HEIC·JPG 짝 화면에서 HEIC 를 회전하면 'JPG 에만 보기 회전이 있음' 같은 판정 이유·분류가
        서버에서 회전값으로 다시 계산되므로, 회전 뒤 목록을 다시 읽어 화면에 반영합니다."""
        rot = between("async function rotatePhoto(id, degrees)", "// ---- 정리 (관리자)")
        self.assertIn("if (onSimilarHeicView()) reloadPhotos();", rot)
        # 썸네일 갱신(:photo-cell img) 뒤에 다시 읽어야 방금 바꾼 img.src 가 빈 목록에 걸리지 않습니다
        self.assertLess(rot.index(".photo-cell[data-id=\"${id}\"] img"), rot.index("if (onSimilarHeicView()) reloadPhotos();"))

    def test_diff_text_is_printed_as_is_for_identical_left_right_format(self):
        show = between("function showSimilarDiffs(gi)", "function similarSameText(n)")
        self.assertIn("box.textContent = d.text;", show)
        self.assertNotIn("'🟰 ' :", show)
        self.assertNotIn("'📐 ' :", show)


if __name__ == "__main__":
    unittest.main()
