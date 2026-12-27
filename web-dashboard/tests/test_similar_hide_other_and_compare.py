#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🪞 비슷한 사진 정리 — '그림이 서로 다름'(other)만 있는 묶음 숨김 + 🔍 2장 비교 보기(나란히 · 차이 강조)

- 비교 결과가 모두 'other' 인 묶음은 기본 목록에서 숨기고 hidden_other 로 셉니다 (photo_similar_pairs·캐시는 그대로).
- 그림 같음(same)·줄인 사본(resized)·미비교(pending)·연속 촬영(burst)·섞인 묶음은 그대로 보입니다.
- show_other=1 이면 숨긴 묶음도 다시 보입니다.
- 템플릿: 비교 보기 버튼·모달·차이 강조(흑백+빨강) 캔버스·숨김 토글·기존 정리 버튼 유지.

실행: cd web-dashboard/tests && python3 -m unittest test_similar_hide_other_and_compare -v
"""

import re
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

import test_photo_diff as pd
import test_photo_burst_gif as base
import photo_diff  # noqa: E402  (경로는 위 모듈이 넣습니다)

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

NOON = "2026-10-01T12:00:00"
LATER = "2026-10-03T12:00:00"
LATER2 = "2026-10-05T12:00:00"


def between(start, end):
    i = TEMPLATE.index(start)
    j = TEMPLATE.index(end, i)
    return TEMPLATE[i:j]


class SimilarHideOtherTest(base.BurstTestCase):
    def shot(self, taken_at, size=(640, 480), text=None, turn=0, folder=None, **kw):
        """무늬가 있는 사진. text 를 주면 그림에 글자를 넣은 편집본이 됩니다 (test_photo_diff 와 같은 규칙)."""
        pid = self.add(taken_at, size=size, **kw)
        path = self.path_of(pid)
        img = Image.radial_gradient("L").resize((640, 480)).convert("RGB")
        ImageDraw.Draw(img).rectangle((60, 60, 260, 200), fill=(200, 60, 40))
        if text:
            box = (350, 300, 600, 440) if text == "x" else (350, 100, 600, 240)
            ImageDraw.Draw(img).rectangle(box, fill=(255, 255, 255))
        img.resize(size if not turn else size[::-1], Image.LANCZOS).rotate(turn, expand=True).save(path, "JPEG", quality=95, comment=str(pid).encode())
        rel = path.relative_to(self.root).as_posix()
        if folder:
            rel = f"Pictures/{folder}/{path.name}"
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            path.rename(self.root / rel)
        self.conn.execute("UPDATE photo_files SET rel_path = ?, size_bytes = ? WHERE photo_id = ?",
                          (rel, (self.root / rel).stat().st_size, pid))
        self.conn.execute("UPDATE photos SET sha256 = ?, size_bytes = ? WHERE id = ?",
                          (base.pix.sha256_file(self.root / rel), (self.root / rel).stat().st_size, pid))
        self.conn.commit()
        return pid

    def get(self, query=""):
        return self.call("get", "/api/photos/similar" + query).get_json()

    def compare(self, **body):
        return self.call("post", "/api/photos/similar/compare", json=body)

    def compare_pairs(self, *ids):
        """첫 사진을 기준으로 ids[1:] 와 쌍을 만들고 실제 그림 비교까지 마칩니다."""
        for pid in ids[1:]:
            self.pair(ids[0], pid, 0)
        return self.compare(pairs=[[ids[0], pid] for pid in ids[1:]]).get_json()

    def setUp(self):
        super().setUp()
        base.photos._invalidate_caches()   # 사진·쌍 수가 같은 앞 테스트의 묶음이 남지 않게
        self.admin()

    def test_all_other_group_is_hidden_and_toggle_brings_it_back(self):
        a, b = self.shot(NOON), self.shot(LATER, text="x")   # 날짜가 달라 연속 촬영 묶음이 아닙니다
        for pid in (b,):
            self.pair(a, pid, 0)
        before = self.get()
        self.assertEqual((before["total"], before["hidden_other"]), (1, 0))   # 아직 비교 전(미비교) → 그대로 보입니다
        self.assertFalse(before["groups"][0]["all_other"])
        self.compare(pairs=[[a, b]])
        after = self.get()
        self.assertEqual((after["total"], after["groups"], after["hidden_other"], after["show_other"]), (0, [], 1, False))
        self.assertEqual((after["counts"]["all"], after["counts"]["other"], after["counts"]["burst"]), (0, 0, 0))
        for view in ("all", "other"):
            self.assertEqual(self.get(f"?view={view}")["total"], 0)
            shown = self.get(f"?view={view}&show_other=1")
            self.assertEqual(shown["total"], 1)
            self.assertTrue(shown["groups"][0]["all_other"])
            self.assertTrue(shown["show_other"])
            self.assertEqual(shown["hidden_other"], 1)
        # 숨김은 표시 단계 필터링 — DB 쌍과 비교 기록은 지우지 않습니다
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_similar_pairs").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_pair_checks").fetchone()[0], 1)

    def test_same_picture_across_different_days_stays_visible(self):
        a, b = self.shot(NOON), self.shot(LATER)   # 같은 그림, 다른 날
        got = self.compare_pairs(a, b)["diffs"][str(b)]
        self.assertEqual(got["kind"], "same")
        data = self.get()
        self.assertEqual((data["total"], data["hidden_other"]), (1, 0))
        g = data["groups"][0]
        self.assertFalse(g["all_other"])
        self.assertEqual((g["days"], g["burst"], g["count"]), (2, False, 2))
        self.assertEqual(data["counts"]["other"], 1)

    def test_resized_copy_group_stays_visible(self):
        a, b = self.shot(NOON), self.shot(LATER, size=(480, 360))
        got = self.compare_pairs(a, b)["diffs"][str(b)]
        self.assertEqual(got["kind"], "resized")
        data = self.get()
        self.assertEqual((data["total"], data["hidden_other"], data["groups"][0]["all_other"]), (1, 0, False))

    def test_mixed_same_and_other_group_stays_visible(self):
        a, b, c = self.shot(NOON), self.shot(LATER), self.shot(LATER2, text="x")
        diffs = self.compare_pairs(a, b, c)["diffs"]
        self.assertEqual((diffs[str(b)]["kind"], diffs[str(c)]["kind"]), ("same", "other"))
        data = self.get()
        self.assertEqual((data["total"], data["hidden_other"], data["counts"]["other"]), (1, 0, 1))
        self.assertEqual(data["groups"][0]["count"], 3)
        self.assertFalse(data["groups"][0]["all_other"])

    def test_burst_group_is_never_hidden(self):
        a, b = self.shot(NOON), self.shot("2026-10-01T12:00:02", text="x")   # 2초 뒤 다른 그림 → 연속 촬영 묶음
        diffs = self.compare_pairs(a, b)["diffs"]
        self.assertEqual(diffs[str(b)]["kind"], "other")
        data = self.get()
        self.assertEqual((data["total"], data["counts"]["burst"], data["hidden_other"]), (1, 1, 0))
        self.assertTrue(data["groups"][0]["burst"])
        self.assertFalse(data["groups"][0]["all_other"])

    def test_counts_exclude_hidden_other_only(self):
        # 보이는 묶음 1개(그림 같음) + 숨길 묶음 1개(모두 그림 다름) + 연속 촬영 1개
        same_a, same_b = self.shot(NOON), self.shot(LATER)
        self.pair(same_a, same_b, 0)
        other_a, other_b = self.shot("2026-10-01T13:00:00", text="x"), self.shot("2026-10-03T13:00:00", text="y")
        self.pair(other_a, other_b, 0)
        burst_a, burst_b = self.shot("2026-10-02T09:00:00"), self.shot("2026-10-02T09:00:02", text="x")
        self.pair(burst_a, burst_b, 0)
        self.compare(pairs=[[same_a, same_b], [other_a, other_b], [burst_a, burst_b]])
        data = self.get()
        self.assertEqual((data["counts"]["burst"], data["hidden_other"]), (1, 1))
        self.assertEqual(data["counts"]["all"], 2)          # 연속 1 + 보이는 그 밖 1
        self.assertEqual(data["counts"]["other"], 1)        # 숨긴 1은 빠짐
        self.assertEqual(data["total"], 2)
        shown = self.get("?show_other=1")
        self.assertEqual((shown["total"], shown["hidden_other"]), (3, 1))
        self.assertEqual(shown["counts"]["all"], 2)         # 탭 숫자는 기본(숨김 제외) 기준 그대로

    def test_burst_view_is_sorted_by_photo_count_then_latest(self):
        # 3장 연속(가장 오래됨) · 2장 연속(최신) · 2장 연속(그 이전)
        b3 = [self.shot(f"2026-09-01T10:00:{sec:02d}") for sec in (0, 2, 4)]
        self.pair(b3[0], b3[1], 2), self.pair(b3[1], b3[2], 2), self.pair(b3[0], b3[2], 4)
        b2_old = [self.shot(f"2026-09-10T10:00:{sec:02d}") for sec in (0, 2)]
        self.pair(b2_old[0], b2_old[1], 2)
        b2_new = [self.shot(f"2026-10-01T10:00:{sec:02d}") for sec in (0, 2)]
        self.pair(b2_new[0], b2_new[1], 2)
        data = self.get("?view=burst")
        self.assertEqual([g["count"] for g in data["groups"]], [3, 2, 2])
        self.assertEqual([g["photos"][0]["id"] for g in data["groups"]], [b3[0], b2_new[0], b2_old[0]])   # 장수 내림차순, 동률은 최신순
        self.assertEqual(data["counts"]["burst"], 3)


class SimilarCompareUiTest(unittest.TestCase):
    def test_hidden_other_toggle_and_query_param(self):
        head = between("function similarHeadHtml(d)", "function similarGroupHtml(g)")
        self.assertIn("toggleSimilarShowOther()", head)
        self.assertIn("d.hidden_other", head)
        self.assertIn("그림이 서로 다름 숨김", head)
        self.assertIn("숨기기", head)
        self.assertIn("function toggleSimilarShowOther() { similarView.showOther = !similarView.showOther; reloadPhotos(); }", TEMPLATE)
        load = between("} else if (photoState.mode === 'similar') {", "} else if (photoState.mode === 'sensitive') {")
        self.assertIn("if (similarView.showOther) similarQuery.show_other = 1;", load)
        self.assertIn("photoParams(similarQuery)", load)
        self.assertIn("showOther: false", TEMPLATE)

    def test_burst_view_says_count_first_order(self):
        head = between("function similarHeadHtml(d)", "function similarGroupHtml(g)")
        self.assertIn("similarView.view === 'burst' ? '장수 많은 순(같으면 최신순)부터'", head)
        api = (WEB_DASHBOARD_DIR / "photos.py").read_text(encoding="utf-8")
        self.assertIn('groups.sort(key=lambda g: (len(g["ids"]) + len(g["extra"]), g["latest"], g["ids"][0]), reverse=True)', api)

    def test_compare_button_is_in_group_actions_and_keeps_existing_actions(self):
        group = between("function similarGroupHtml(g)", "// 🔍 묶음 제목과 사진 아래에")
        self.assertIn("openSimilarCompare(${gi})", group)
        self.assertIn("🔍 비교 보기", group)
        self.assertIn("allPhotos: g.photos", group)
        self.assertNotIn('data-act="compare"', TEMPLATE)   # markSimilarGroup 이 [data-act] 버튼 문구·비활성을 덮지 않게
        for act in ('data-act="keep"', 'data-act="delete"', 'data-act="gif"', "toggleSimilarSkip", "setSimilarKeep"):
            self.assertIn(act, group)

    def test_compare_modal_markup_side_by_side_and_close_paths(self):
        self.assertIn('id="similarCompare"', TEMPLATE)
        self.assertIn('onclick="if(event.target===this) closeSimilarCompare()"', TEMPLATE)
        self.assertIn('onclick="closeSimilarCompare()"', TEMPLATE)
        self.assertIn('onclick="openSimilarCompareInViewer(${id})"', TEMPLATE)
        self.assertIn("function openSimilarCompareInViewer(id) {\n    closeSimilarCompare();\n    openPhotoViewer(id);", TEMPLATE)
        css = between("/* 🔍 비슷한 사진 2장 비교 보기", ".photo-subtitle { margin: 10px 0; }")
        self.assertIn("grid-template-columns: 1fr 1fr", css)
        self.assertIn("@media (max-width: 760px)", css)
        self.assertIn("grid-template-columns: 1fr;", css)
        # ESC · ←/→ 키는 비교 모달이 먼저 받고, 썸네일 삭제 단축키는 막습니다
        keys = between("function onPhotoKeydown(ev)", "document.addEventListener('keydown', onPhotoKeydown);")
        self.assertIn("if (shown('similarCompare'))", keys)
        self.assertIn("closeSimilarCompare();", keys)
        self.assertIn("stepSimilarCompare(", keys)
        self.assertIn("'vocModal', 'similarCompare']", TEMPLATE)

    def test_compare_modal_meta_and_three_photo_picker(self):
        meta = between("function similarCompareMetaHtml(id, role)", "function renderSimilarCompare()")
        for key in ("file_name", "data-compare-diff", "format", "width", "height", "size_bytes", "taken_at", "formatTakenAt"):
            self.assertIn(key, meta)
        render = between("function renderSimilarCompare()", "function openSimilarCompare(gi, rightId = null)")
        self.assertIn("similarComparePicker", render)
        self.assertIn("pickSimilarCompare(", render)
        self.assertIn("ids.length > 2", render)
        self.assertIn("stepSimilarCompare(", between("function stepSimilarCompare(step)", "function openSimilarCompareInViewer(id)"))

    def test_diff_highlight_canvas_grayscale_with_red_changes(self):
        fn = between("async function drawSimilarCompareDiff()", "function similarSameText(n)")
        for key in ("getImageData", "createImageData", "putImageData", "od[i] = 255; od[i + 1] = 40; od[i + 2] = 40",
                    "0.299", "delta > level.threshold", "다른 픽셀", "가로세로 비율이 달라", "loadSimilarCompareImage(leftId)", "loadSimilarCompareImage(rightId)"):
            self.assertIn(key, fn)
        self.assertIn("SIMILAR_COMPARE_LEVELS = { low:", TEMPLATE)
        self.assertIn("toggleSimilarCompareDiff()", TEMPLATE)
        self.assertIn("setSimilarCompareLevel('low')", TEMPLATE)
        self.assertIn("setSimilarCompareLevel('normal')", TEMPLATE)
        self.assertIn("setSimilarCompareLevel('high')", TEMPLATE)
        self.assertIn('id="similarCompareCanvas"', TEMPLATE)
        self.assertIn('id="similarCompareDiffBtn"', TEMPLATE)

    def test_poll_hides_group_that_finishes_as_all_other(self):
        self.assertIn("function similarDiffsAllOther(g)", TEMPLATE)
        fn = between("function similarDiffsAllOther(g)", "// 🔍 비슷한 사진 2장 비교 보기")
        self.assertIn("d.pending", fn)
        self.assertIn("d.kind === 'other'", fn)
        poll = between("async function pollSimilarDiffs()", "function similarPicked(g)")
        self.assertIn("similarDiffsAllOther(groups[gi])", poll)
        self.assertIn("reloadPhotos(); return;", poll)
        self.assertIn("similarView.showOther", poll)

    def test_compare_close_when_list_reloads(self):
        fn = between("function reloadPhotos()", "updatePhotoFilterBadge();")
        self.assertIn("closeSimilarCompare();", fn)
        close = between("function closeSimilarCompare()", "function pickSimilarCompare(id)")
        self.assertIn("if (!viewer || viewer.style.display === 'none') setPhotoViewerScrollLock(false);", close)


if __name__ == "__main__":
    unittest.main()
