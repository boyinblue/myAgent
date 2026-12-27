#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""✨ GIF 회전 즉시 반영 · 멀티 선택 자동 보정 일괄 · GIF 마법사 보정본 사용 회귀 테스트

- rotatePhoto() 가 photoState.groups(비슷한 사진 묶음)의 photos/allPhotos rotation 을 즉시 갱신하고,
  openBurstWizard() 가 photoState.rot 의 최신 회전을 반영합니다.
- 멀티 선택 ✨ 자동 보정: 관리자 전용 · 동영상/움직이는 GIF 자동 제외 · 확인 창 · 동시 1건 순차 큐 · 취소 · 완료 요약.
- GIF 마법사 ✨ 보정본이 있는 사진은 보정본으로 만들기(use_enhanced, 기본 true):
  - 보정본 캐시(.runtime/enhanced_cache)가 있는 프레임은 회전이 이미 반영된 보정본으로(중복 회전 금지),
    없는 프레임은 원본+보기 회전으로 들어갑니다. use_enhanced=false 면 캐시를 무시합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_gif_rotate_enhance_batch.py' -v
"""

import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import enhance as enhance_api  # noqa: E402
import photo_burst  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from PIL import Image  # noqa: E402
from test_photo_burst_gif import BLUE, GREEN, RED, BurstGifApiTest  # noqa: E402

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


def _jinja_block(start_marker):
    """start_marker 위치를 감싸는 가장 가까운 `{% if is_admin_user %}` … `{% endif %}` 블록."""
    at = TEMPLATE.index(start_marker)
    open_at = TEMPLATE.rindex("{% if is_admin_user %}", 0, at)
    close_at = TEMPLATE.index("{% endif %}", at)
    return TEMPLATE[open_at:close_at]


class RotateSyncTemplateTest(unittest.TestCase):
    def test_rotate_photo_updates_photo_state_groups_immediately(self):
        fn = _fn("rotatePhoto")
        self.assertIn("photoState.groups.forEach", fn)
        self.assertIn("...(g.photos || []), ...(g.allPhotos || [])", fn)
        self.assertIn("p.rotation = data.rotation;", fn)
        self.assertIn("p.edit_sig = data.edit_sig;", fn)
        self.assertIn("burstWizard.photos.forEach", fn)
        # 그룹 갱신은 photoState.rot·items 갱신 뒤, 화면(뷰어) 갱신 전에 합니다
        self.assertLess(fn.index("photoState.items[id].rotation = data.rotation"), fn.index("photoState.groups.forEach"))
        self.assertLess(fn.index("photoState.groups.forEach"), fn.index("const viewed ="))

    def test_burst_wizard_reads_latest_rotation_from_photo_state_rot(self):
        helper = _fn("bwApplyLatestRotation")
        self.assertIn("photoState.rot && photoState.rot[p.id]", helper)
        self.assertIn("{ ...p, rotation: rot }", helper)
        open_group = _fn("openBurstWizard")
        self.assertIn("const photos = g.photos.map(bwApplyLatestRotation);", open_group)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_bw_apply_latest_rotation_uses_photo_state_rot(self):
        ctx = quickjs.Context()
        ctx.eval("var photoState = { rot: { 7: 90 } };")
        ctx.eval(_fn("bwApplyLatestRotation"))
        got = ctx.eval("JSON.stringify(bwApplyLatestRotation({ id: 7, rotation: 0, file_name: 'a.jpg' }))")
        self.assertIn('"rotation":90', got)
        self.assertIn('"file_name":"a.jpg"', got)
        same = ctx.eval("JSON.stringify(bwApplyLatestRotation({ id: 8, rotation: 0 }))")
        self.assertEqual(same, '{"id":8,"rotation":0}')


class BulkEnhanceTemplateTest(unittest.TestCase):
    def test_admin_selection_bar_and_context_menu_have_bulk_enhance(self):
        block = _jinja_block('id="photoSelEnhance"')
        self.assertIn('onclick="bulkEnhanceSelected()"', block)
        self.assertIn("✨ 자동 보정", block)
        block = _jinja_block('id="enhanceBatchBar"')
        for needle in ('id="enhanceBatchText"', 'id="enhanceBatchFill"', 'id="enhanceBatchCancel"',
                       'onclick="cancelEnhanceBatch()"'):
            self.assertIn(needle, block, needle)
        menu = _fn("onPhotoContextMenu")
        self.assertGreater(menu.index("bulkEnhanceSelected"), menu.index("if (admin) {"))
        self.assertIn("자동 보정", menu)

    def test_bulk_enhance_is_admin_only_sequential_and_reports_summary(self):
        fn = _fn("bulkEnhanceSelected")
        for needle in ("ensurePhotoAdmin('사진 자동 보정은 관리자만 할 수 있습니다.')", "enhanceTargetIds(ids)",
                       "confirm(lines.join('\\n'))", "모드 ${mode}(자동)", "강도 0.85",
                       "for (const pid of targets)", "/api/photos/${pid}/enhance${sens}",
                       "method: 'POST'", "force: false", "enhanceBatch.cancelled", "enhanceBatch.running = false;",
                       "성공 ${enhanceBatch.ok} · 실패 ${enhanceBatch.failed} · 건너뜀 ${enhanceBatch.skipped + remain}",
                       "showPhotoToast(summary", "setTimeout(r, 120)"):
            self.assertIn(needle, fn, needle)
        # 동시 요청 금지: Promise.all·병렬 forEach 없음
        self.assertNotIn("Promise.all", fn)
        self.assertNotIn("forEach(async", fn)
        # 진행률 막대: N / M + 취소 버튼
        bar = _fn("renderEnhanceBatchBar")
        self.assertIn("✨ 자동 보정 ${done} / ${total}", bar)
        self.assertIn("enhanceBatchFill", bar)
        self.assertIn("취소 중…", bar)
        cancel = _fn("cancelEnhanceBatch")
        self.assertIn("enhanceBatch.cancelled = true;", cancel)
        self.assertIn("renderEnhanceBatchBar();", cancel)

    def test_target_filter_skips_video_and_animated_gif(self):
        fn = _fn("enhanceTargetIds")
        self.assertIn("photoIsVideoItem(pid)", fn)
        self.assertIn("photoIsAnimatedImageItem(pid)", fn)
        self.assertIn("return { targets, videos, animated };", fn)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_enhance_target_ids_filters_items(self):
        ctx = quickjs.Context()
        ctx.eval("""var photoState = { items: {
          1: { id: 1, media_type: 'image', format: 'JPEG', is_animated: 0 },
          2: { id: 2, media_type: 'video', format: 'MP4', is_animated: 0 },
          3: { id: 3, media_type: 'image', format: 'GIF', is_animated: 1 },
          4: { id: 4, media_type: 'image', format: 'MPO', is_animated: 1 },
          5: { id: 5, media_type: 'image', format: 'HEIC', is_animated: 0 },
        } };
        var document = { querySelector: function () { return null; } };""")
        ctx.eval(_fn("photoIsVideoItem"))
        ctx.eval(_fn("photoIsAnimatedImageItem"))
        ctx.eval(_fn("enhanceTargetIds"))
        got = ctx.eval("JSON.stringify(enhanceTargetIds([1, 2, 3, 4, 5]))")
        self.assertEqual(got, '{"targets":[1,4,5],"videos":[2],"animated":[3]}')


class BurstWizardEnhancedTemplateTest(unittest.TestCase):
    def test_wizard_has_use_enhanced_checkbox_default_true(self):
        self.assertIn("useEnhanced: true", _fn("openBurstWizard"))
        self.assertIn("useEnhanced: true", _fn("openBurstWizardForPhotos"))
        self.assertIn("useEnhanced: true", TEMPLATE[TEMPLATE.index("const burstWizard = {"):TEMPLATE.index("const burstWizard = {") + 500])
        step3 = _fn("burstWizardStep3Html")
        for needle in ('id="bwUseEnhanced"', "${w.useEnhanced ? 'checked' : ''}",
                       'onchange="bwSetUseEnhanced(this.checked)"', "✨ 보정본이 있는 사진은 보정본으로 만들기",
                       "보정본이 없는 사진은 원본 그대로 만듭니다"):
            self.assertIn(needle, step3, needle)
        setter = _fn("bwSetUseEnhanced")
        self.assertIn("burstWizard.useEnhanced = !!on;", setter)
        self.assertIn("renderBurstWizard();", setter)
        step4 = _fn("burstWizardStep4Html")
        self.assertIn("w.useEnhanced", step4)
        self.assertIn("보정본", step4)
        run = _fn("runBurstWizard")
        self.assertIn("body.use_enhanced = !!w.useEnhanced;", run)
        self.assertIn("d.enhanced_frames", _fn("burstWizardResultHtml"))


class EnhancedGifTest(BurstGifApiTest):
    """GIF 마법사 use_enhanced — 보정본 캐시가 있는 프레임만 보정본으로(회전 중복 금지), 없으면 원본+회전."""

    def setUp(self):
        super().setUp()
        self.cache_dir = Path(self.tmp.name) / "enhanced_cache"
        p = mock.patch.object(enhance_api, "CACHE_DIR", self.cache_dir)
        p.start()
        self.addCleanup(p.stop)

    def sha_of(self, pid):
        return self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]

    def set_rotation(self, pid, deg):
        self.conn.execute("INSERT INTO photo_flags (sha256, rotation, updated_at) VALUES (?, ?, ?) "
                          "ON CONFLICT(sha256) DO UPDATE SET rotation = excluded.rotation",
                          (self.sha_of(pid), deg, pix.now_iso()))
        self.conn.commit()

    def cache_enhanced(self, pid, rotation, color, size=(240, 320), mode="auto", strength=0.85, mtime=None):
        path = enhance_api.cache_path_for(self.sha_of(pid), rotation, mode, strength)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(path, format="JPEG", quality=95)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def gif_frames(self, path):
        with Image.open(path) as gif:
            out = []
            for i in range(gif.n_frames):
                gif.seek(i)
                out.append(gif.convert("RGB"))
        return out

    def close(self, got, want, tol=20):
        return all(abs(a - b) < tol for a, b in zip(got, want))

    def test_cached_enhanced_frame_is_used_without_double_rotation(self):
        self.admin()
        red = self.add("2026-12-19T10:00:00", RED, camera="A", size=(240, 320))
        green = self.add("2026-12-19T10:00:02", GREEN, camera="A", size=(240, 320))
        self.set_rotation(green, 90)
        yellow = (250, 220, 0)
        cache = self.cache_enhanced(green, 90, yellow, size=(240, 320))
        self.assertTrue(cache.exists())
        resp = self.post(photo_ids=[red, green], keep_id=red, frame_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["enhanced_frames"], data["use_enhanced"]), (1, True))
        self.assertIn("보정본: 1장 사용", data["note"])
        self.assertIn("보정본: 1장 사용", self.note_of(data["gif_id"]))
        frames = self.gif_frames(self.root / data["path"])
        self.assertEqual(len(frames), 2)
        # 대표(빨강)는 원본 그대로
        self.assertTrue(self.close(frames[0].getpixel((120, 160)), RED))
        # 보정본 프레임: 240×320 그대로 (이미 회전 반영) — 두 번 돌렸다면 320×240 이 되어 위아래 검은 여백이 생깁니다
        self.assertEqual(frames[1].size, (240, 320))
        self.assertTrue(self.close(frames[1].getpixel((2, 2)), yellow), frames[1].getpixel((2, 2)))
        self.assertTrue(self.close(frames[1].getpixel((120, 160)), yellow))
        # 원본 파일은 그대로 (보정본은 캐시에만)
        with Image.open(self.path_of(green)) as orig:
            self.assertTrue(self.close(orig.convert("RGB").getpixel((120, 160)), GREEN))

    def test_frame_without_cache_uses_original_with_view_rotation(self):
        self.admin()
        red = self.add("2026-12-19T10:00:00", RED, camera="A", size=(320, 240))
        green = self.add("2026-12-19T10:00:02", GREEN, camera="A", size=(320, 240))
        self.set_rotation(red, 90)
        self.set_rotation(green, 90)
        data = self.post(photo_ids=[red, green], keep_id=red, frame_ms=150).get_json()
        self.assertEqual((data["enhanced_frames"], data["use_enhanced"]), (0, True))
        self.assertNotIn("보정본: ", data["note"])
        with Image.open(self.root / data["path"]) as gif:
            self.assertEqual(gif.size, (240, 320))   # 원본 320×240 을 시계 방향 90° 돌린 크기
            self.assertEqual(gif.n_frames, 2)

    def test_use_enhanced_false_ignores_cache(self):
        self.admin()
        red = self.add("2026-12-19T10:00:00", RED, camera="A", size=(240, 320))
        green = self.add("2026-12-19T10:00:02", GREEN, camera="A", size=(240, 320))
        self.set_rotation(green, 90)
        self.cache_enhanced(green, 90, (250, 220, 0), size=(240, 320))
        data = self.post(photo_ids=[red, green], keep_id=red, frame_ms=150, use_enhanced=False).get_json()
        self.assertEqual((data["enhanced_frames"], data["use_enhanced"]), (0, False))
        self.assertNotIn("보정본: ", data["note"])
        frames = self.gif_frames(self.root / data["path"])
        # 원본 초록을 90° 돌려 240×320 안에 검은 여백과 함께 넣습니다 (보정본 노랑이 아님)
        center = frames[1].getpixel((120, 160))
        self.assertFalse(self.close(center, (250, 220, 0)))

    def test_cache_for_different_rotation_is_not_used(self):
        self.admin()
        red = self.add("2026-12-19T10:00:00", RED, camera="A", size=(240, 320))
        green = self.add("2026-12-19T10:00:02", GREEN, camera="A", size=(240, 320))
        self.set_rotation(green, 90)
        self.cache_enhanced(green, 0, (250, 220, 0), size=(240, 320))   # 회전 0 기준 캐시만 있음
        data = self.post(photo_ids=[red, green], keep_id=red, frame_ms=150).get_json()
        self.assertEqual(data["enhanced_frames"], 0)
        self.assertNotIn("보정본: ", data["note"])

    def test_use_enhanced_string_false_is_respected(self):
        self.admin()
        red = self.add("2026-12-19T10:00:00", RED, camera="A", size=(240, 320))
        green = self.add("2026-12-19T10:00:02", GREEN, camera="A", size=(240, 320))
        self.cache_enhanced(green, 0, (250, 220, 0), size=(240, 320))
        data = self.post(photo_ids=[red, green], keep_id=red, frame_ms=150, use_enhanced="0").get_json()
        self.assertEqual((data["enhanced_frames"], data["use_enhanced"]), (0, False))
        self.assertEqual(photos._burst_use_enhanced({}), True)
        self.assertEqual(photos._burst_use_enhanced({"use_enhanced": "yes"}), True)
        self.assertEqual(photos._burst_use_enhanced({"use_enhanced": "false"}), False)

    def test_burst_group_api_default_uses_enhanced_too(self):
        self.admin()
        ids = self.burst()   # red, green, blue (320x240) 연속 묶음
        self.set_rotation(ids[1], 0)
        self.cache_enhanced(ids[1], 0, (250, 220, 0), size=(320, 240))
        data = self.post(ids=ids, keep_id=ids[0]).get_json()
        self.assertEqual(data["enhanced_frames"], 1)
        self.assertIn("보정본: 1장 사용", data["note"])


class FindCachedEnhancedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = Path(self.tmp.name) / "enhanced_cache"
        self.cache_dir.mkdir()
        p = mock.patch.object(enhance_api, "CACHE_DIR", self.cache_dir)
        p.start()
        self.addCleanup(p.stop)
        self.sha = "a" * 64

    def write(self, rotation, mode, strength, mtime):
        path = enhance_api.cache_path_for(self.sha, rotation, mode, strength)
        path.write_bytes(b"jpg")
        os.utime(path, (mtime, mtime))
        return path

    def test_returns_most_recent_and_prefers_auto_on_tie(self):
        self.assertIsNone(enhance_api.find_cached_enhanced(self.sha, 0))
        old = self.write(0, "auto", 0.85, 1000)
        new = self.write(0, "lowlight", 0.85, 2000)
        self.assertEqual(enhance_api.find_cached_enhanced(self.sha, 0), new)
        auto_new = self.write(0, "auto", 0.85, 3000)
        self.assertEqual(enhance_api.find_cached_enhanced(self.sha, 0), auto_new)
        # 같은 시각이면 기본 auto
        tie_auto = self.write(0, "auto", 0.6, 5000)
        tie_other = self.write(0, "portrait", 0.85, 5000)
        self.assertTrue(tie_auto.exists() and tie_other.exists())
        self.assertEqual(enhance_api.find_cached_enhanced(self.sha, 0), tie_auto)
        # 다른 회전의 캐시는 고르지 않습니다
        self.assertIsNone(enhance_api.find_cached_enhanced(self.sha, 90))
        self.assertIsNone(enhance_api.find_cached_enhanced("short", 0))
        self.assertTrue(old.exists())

    def test_missing_cache_dir_returns_none(self):
        with mock.patch.object(enhance_api, "CACHE_DIR", self.cache_dir / "nope"):
            self.assertIsNone(enhance_api.find_cached_enhanced(self.sha, 0))


class MakeGifAlreadyRotatedTest(unittest.TestCase):
    """"make_gif 3번째 값(already_rotated=True) — 보정본 프레임은 회전을 다시 돌리지 않습니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def scene(self, shift=0):
        img = Image.new("RGB", (400, 300), (40, 40, 40))
        img.paste((230, 230, 230), (0, 0, 400, 90))          # 위쪽이 밝음
        img.paste((230, 30, 30), (30 + shift, 180, 110 + shift, 260))
        return img

    def out(self, frames, name="o.gif", keep=0):
        photo_burst.make_gif(frames, self.dir / name, keep=keep)
        with Image.open(self.dir / name) as gif:
            return [gif.convert("RGB") for _ in range(gif.n_frames)]

    def assert_upright(self, frames, size=(400, 300)):
        for i, f in enumerate(frames):
            self.assertEqual(f.size, size, i)
            self.assertGreater(min(f.getpixel((200, 30))), 200, i)
            self.assertLess(max(f.getpixel((200, 285))), 70, i)

    def test_already_rotated_frame_is_not_rotated_again(self):
        p0, p1 = self.dir / "0.png", self.dir / "1.png"
        self.scene(0).save(p0)
        self.scene(10).save(p1)
        frames = self.out([(p0, 90, True), (p1, 0)], "a.gif")
        self.assertEqual(len(frames), 2)
        self.assert_upright(frames)
        # 세 번째 값이 없으면 예전처럼 보기 회전을 적용합니다
        rotated = self.out([(p0, 90), (p1, 0)], "b.gif")
        self.assertEqual(rotated[0].size, (300, 400))
        self.assertGreater(min(rotated[0].getpixel((285, 200))), 200)


if __name__ == "__main__":
    unittest.main()
