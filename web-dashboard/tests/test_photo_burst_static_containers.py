#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 MPO·ARW 정지 사진의 is_animated 오탐 — GIF 재료 검사 회귀 테스트

Pillow 는 MPO(여러 장면을 담는 JPEG 컨테이너)·ARW(RAW) 도 n_frames > 1 로 보고 is_animated = True 가 됩니다.
그래서 DB 에는 일반 정지 사진인데 is_animated = 1 로 찍혀 있고, is_animated 만 보고 막으면 카메라 사진 대부분이
연속 촬영 묶음·GIF 재료에서 빠집니다 (파이 DB 실측: MPO 6,832장 · ARW 26장 · GIF 44장).

photo_burst.is_animated_image / can_be_gif_material 은 실제로 움직이는 포맷(GIF·WEBP·PNG)일 때만
'움직이는 이미지'로 보고, MPO·ARW 는 첫 번째 대표 장면만 꺼내 정지 사진으로 씁니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_photo_burst_static_containers.py -v
"""

import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_burst  # noqa: E402
import photo_index as pix  # noqa: E402
from PIL import Image  # noqa: E402
from test_photo_burst_gif import BLUE, GREEN, RED, BurstTestCase  # noqa: E402


class AnimatedFormatRuleTest(unittest.TestCase):
    def test_only_real_animation_formats_count_as_animated(self):
        for fmt in ("GIF", "WEBP", "PNG", "gif", " webp "):
            with self.subTest(fmt=fmt):
                self.assertTrue(photo_burst.is_animated_image(fmt, 1))
                self.assertTrue(photo_burst.is_animated_image(fmt, True))
        for fmt in ("MPO", "ARW", "TIFF", "JPEG", "HEIF", None, ""):
            with self.subTest(fmt=fmt):
                self.assertFalse(photo_burst.is_animated_image(fmt, 1))
        self.assertFalse(photo_burst.is_animated_image("GIF", 0))
        self.assertFalse(photo_burst.is_animated_image("GIF", None))

    def test_gif_material_rule(self):
        self.assertTrue(photo_burst.can_be_gif_material("image", "MPO", 1))
        self.assertTrue(photo_burst.can_be_gif_material("image", "ARW", 1))
        self.assertTrue(photo_burst.can_be_gif_material("image", "JPEG", 0))
        self.assertTrue(photo_burst.can_be_gif_material(None, "JPEG", 0))
        self.assertTrue(photo_burst.can_be_gif_material("image", "GIF", 0))   # 정지 GIF 는 재료로 쓸 수 있음
        self.assertFalse(photo_burst.can_be_gif_material("image", "GIF", 1))
        self.assertFalse(photo_burst.can_be_gif_material("image", "WEBP", 1))
        self.assertFalse(photo_burst.can_be_gif_material("image", "PNG", 1))
        self.assertFalse(photo_burst.can_be_gif_material("video", "MP4", 0))


class StaticContainerTestCase(BurstTestCase):
    """MPO·ARW 정지 사진(is_animated=1)을 실제 파일과 함께 색인하는 도우미."""

    def _insert(self, rel, fmt, taken_at, camera, is_animated):
        path = self.root / rel
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                   phash, dhash, brightness, sharpness, clipped_ratio, exif_json, is_animated)
               VALUES (?, ?, ?, 'image', ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)""",
            (pix.sha256_file(path), path.stat().st_size, fmt, taken_at, camera, 320, 240,
             "0" * 16, "0" * 16, 120, 900, is_animated)).lastrowid
        self.conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
                             VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, path.name, path.stat().st_size))
        self.conn.commit()
        return pid

    def add_mpo(self, taken_at, first=GREEN, second=BLUE, *, camera="SAM", is_animated=1):
        """여러 장면을 담은 JPEG 컨테이너(MPO) — 일반 카메라 정지 사진인데 Pillow 는 n_frames=2, is_animated=True 로 봅니다."""
        self._n += 1
        rel = f"Pictures/SAM_{self._n:04d}.JPG"
        Image.new("RGB", (320, 240), first).save(self.root / rel, format="MPO", save_all=True,
                                                 append_images=[Image.new("RGB", (320, 240), second)],
                                                 comment=str(self._n).encode())
        with Image.open(self.root / rel) as probe:
            self.assertEqual((probe.format, probe.n_frames), ("MPO", 2))
        return self._insert(rel, "MPO", taken_at, camera, is_animated)

    def add_raw(self, taken_at, color=BLUE, *, camera="SONY", is_animated=1):
        """RAW(ARW) 원본 — Pillow 가 열지 못하므로 같은 이름의 짝 JPG 미리보기를 함께 둡니다(인덱서와 같은 방식)."""
        self._n += 1
        rel = f"Pictures/DSC_{self._n:04d}.ARW"
        (self.root / rel).write_bytes(b"II*\x00" + self._n.to_bytes(4, "little") + b"\x00" * 60)
        Image.new("RGB", (320, 240), color).save(self.root / rel.replace(".ARW", ".jpg"), format="JPEG", quality=95,
                                                 comment=str(self._n).encode())
        return self._insert(rel, "ARW", taken_at, camera, is_animated)

    def close_color(self, got, want, tol=14):
        return all(abs(x - y) <= tol for x, y in zip(got, want))


class StaticContainerSelectionTest(StaticContainerTestCase):
    def post(self, **body):
        return self.call("post", "/api/photos/bursts/gif", json=body)

    def test_photo_ids_accepts_mpo_and_arw_and_uses_first_frame_only(self):
        self.admin()
        early = self.add("2026-12-19T10:00:00", RED, camera="A")
        mpo = self.add_mpo("2026-12-20T10:00:00", first=GREEN, second=BLUE)
        raw = self.add_raw("2026-12-21T10:00:00", color=BLUE)
        resp = self.post(photo_ids=[raw, mpo, early], keep_id=mpo, frame_ms=200)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual(data["frames"], 3)
        gif_path = self.root / data["path"]
        self.assertTrue(gif_path.is_file())
        with Image.open(gif_path) as gif:
            self.assertEqual(gif.n_frames, 3)
            for i, want in enumerate((RED, GREEN, BLUE)):
                gif.seek(i)
                self.assertTrue(self.close_color(gif.convert("RGB").getpixel((160, 120)), want), (i, want))
        # 원본(MPO·ARW)은 건드리지 않습니다
        self.assertTrue(all(self.path_of(i).exists() for i in (early, mpo, raw)))

    def test_photo_ids_still_rejects_animated_gif_and_video(self):
        self.admin()
        early = self.add("2026-12-19T10:00:00", RED, camera="A")
        mid = self.add("2026-12-20T10:00:00", GREEN, camera="B")
        mpo = self.add_mpo("2026-12-21T10:00:00")
        animated_gif = self.add("2026-12-22T10:00:00", RED, camera="D", fmt="GIF", is_animated=1, ext=".gif")
        still_gif = self.add("2026-12-23T10:00:00", RED, camera="E", fmt="GIF", is_animated=0, ext=".gif")
        video = self.add("2026-12-24T10:00:00", BLUE, camera="C", media_type="video", fmt="MP4", ext=".mp4")
        for bad in (animated_gif, video):
            with self.subTest(bad=bad):
                r = self.post(photo_ids=[early, mpo, bad], keep_id=early)
                self.assertEqual((r.status_code, r.get_json().get("error_code")), (400, "not_image"))
        # 정지 GIF(is_animated=0)와 MPO 는 통과합니다
        ok = self.post(photo_ids=[early, mid, mpo, still_gif], keep_id=early)
        self.assertEqual(ok.status_code, 200, ok.get_json())
        self.assertEqual(ok.get_json()["frames"], 4)


class StaticContainerBurstGroupTest(StaticContainerTestCase):
    def post(self, **body):
        return self.call("post", "/api/photos/bursts/gif", json=body)

    def test_mpo_and_arw_bursts_are_grouped_but_animated_gif_is_not(self):
        mpo_a = self.add_mpo("2026-12-19T10:00:00")
        mpo_b = self.add_mpo("2026-12-19T10:00:02")
        raw_a = self.add_raw("2026-12-19T10:01:00")
        raw_b = self.add_raw("2026-12-19T10:01:02")
        gif_a = self.add("2026-12-19T10:02:00", RED, camera="GIFCAM", fmt="GIF", is_animated=1, ext=".gif")
        gif_b = self.add("2026-12-19T10:02:02", GREEN, camera="GIFCAM", fmt="GIF", is_animated=1, ext=".gif")
        still_gif_a = self.add("2026-12-19T10:03:00", RED, camera="STILLGIF", fmt="GIF", is_animated=0, ext=".gif")
        still_gif_b = self.add("2026-12-19T10:03:02", GREEN, camera="STILLGIF", fmt="GIF", is_animated=0, ext=".gif")
        for a, b in ((mpo_a, mpo_b), (raw_a, raw_b), (gif_a, gif_b), (still_gif_a, still_gif_b)):
            self.pair(a, b)
        groups = [g["ids"] for g in photo_burst.burst_groups(self.conn)]
        self.assertIn([mpo_a, mpo_b], groups)
        self.assertIn([raw_a, raw_b], groups)
        self.assertIn([still_gif_a, still_gif_b], groups)
        self.assertNotIn([gif_a, gif_b], groups)

    def test_burst_api_makes_gif_from_mpo_group(self):
        self.admin()
        mpo_a = self.add_mpo("2026-12-19T10:00:00", first=RED, second=BLUE)
        mpo_b = self.add_mpo("2026-12-19T10:00:02", first=GREEN, second=BLUE)
        self.pair(mpo_a, mpo_b)
        resp = self.post(ids=[mpo_a, mpo_b], keep_id=mpo_a, frame_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual(data["frames"], 2)
        with Image.open(self.root / data["path"]) as gif:
            self.assertEqual(gif.n_frames, 2)
            gif.seek(0)
            self.assertTrue(self.close_color(gif.convert("RGB").getpixel((160, 120)), RED))
            gif.seek(1)
            self.assertTrue(self.close_color(gif.convert("RGB").getpixel((160, 120)), GREEN))
        # 진짜 움직이는 GIF 는 연속 촬영 묶음 경로에서도 여전히 차단됩니다
        gif_a = self.add("2026-12-19T10:02:00", RED, camera="GIFCAM", fmt="GIF", is_animated=1, ext=".gif")
        gif_b = self.add("2026-12-19T10:02:02", GREEN, camera="GIFCAM", fmt="GIF", is_animated=1, ext=".gif")
        self.pair(gif_a, gif_b)
        r = self.post(ids=[gif_a, gif_b], keep_id=gif_a)
        self.assertEqual((r.status_code, r.get_json().get("error_code")), (400, "not_burst"))


if __name__ == "__main__":
    unittest.main()
