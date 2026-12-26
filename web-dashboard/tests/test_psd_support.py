#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎨 `.psd` 확장자 지원 (서버: 인덱서 · 인덱싱 · 썸네일 · MIME · 업로드 화이트리스트 · EXIF 미기록) 회귀 테스트.

  - photo_index.DEFAULT_EXTENSIONS 에 `.psd` · EXIF_DATE_EXTENSIONS 에는 넣지 않음(파일 손상 방지)
  - phone_upload.WEB_UPLOAD_EXTENSIONS (DEFAULT_EXTENSIONS 파생) · post_day_linker.IMAGE_EXTENSIONS
  - photos._download_mimetype(.psd → image/vnd.adobe.photoshop) · 대시보드 업로드 accept 속성
  - 최소 유효 PSD 바이너리(RGB·CMYK·LAB·RGBA)로 iter_files → analyze_image → make_thumbnail
  - 못 읽는 PSD(손상·16비트 등)는 예외 없이 error 만 기록 · 파일은 그대로 보존
  - write_datetime_original(.psd) 은 거부하고, index_file 은 PSD 원본에 EXIF를 쓰지 않음

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_psd_support.py" -v
"""

import struct
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = WEB_DASHBOARD_DIR.parent
for _p in (WEB_DASHBOARD_DIR, REPO_DIR / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import post_day_linker  # noqa: E402

# PSD color mode 번호: 1=Gray, 3=RGB, 4=CMYK, 9=LAB
PSD_RGB, PSD_CMYK, PSD_LAB, PSD_GRAY = 3, 4, 9, 1


def psd_bytes(img, psd_mode=PSD_RGB, *, depth=8):
    """PIL Image → 최소 유효 PSD 바이트 (압축 없음 raw, 레이어·리소스 없음).

    헤더 26B + 색상 모드 데이터 0 + 이미지 리소스 0 + 레이어/마스크 0 + 압축(0) + 채널별 평면 데이터.
    """
    width, height = img.size
    channels = len(img.getbands())
    out = bytearray()
    out += b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
    out += struct.pack(">HIIHH", channels, height, width, depth, psd_mode)
    out += struct.pack(">I", 0)   # 색상 모드 데이터
    out += struct.pack(">I", 0)   # 이미지 리소스
    out += struct.pack(">I", 0)   # 레이어·마스크 정보
    out += struct.pack(">H", 0)   # 압축: raw (0)
    for band in img.split():
        out += band.tobytes()
    return bytes(out)


def gradient_rgb(size=(320, 180)):
    width, height = size
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = ((x * 255) // max(1, width - 1), (y * 255) // max(1, height - 1), (x + y) % 256)
    return img


def make_psd(path, *, mode="RGB", size=(320, 180), psd_mode=None, depth=8):
    """Pillow 로 만든 그림을 PSD 바이트로 저장합니다 (RGB·CMYK·LAB·RGBA 등)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rgb = gradient_rgb(size)
    if mode == "RGB":
        img, pm = rgb, PSD_RGB
    elif mode == "RGBA":
        img, pm = rgb.convert("RGBA"), PSD_RGB
    elif mode == "CMYK":
        img, pm = rgb.convert("CMYK"), PSD_CMYK
    elif mode == "LAB":
        img, pm = rgb.convert("LAB"), PSD_LAB
    elif mode == "L":
        img, pm = rgb.convert("L"), PSD_GRAY
    else:
        raise ValueError(mode)
    data = psd_bytes(img, psd_mode if psd_mode is not None else pm, depth=depth)
    path.write_bytes(data)
    return path


def broken_psd_bytes(size=(320, 180)):
    """헤더만 있고 픽셀 데이터가 없는 잘린 PSD."""
    width, height = size
    return (b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
            + struct.pack(">HIIHH", 3, height, width, 8, PSD_RGB)
            + struct.pack(">I", 0) * 3 + struct.pack(">H", 0))


class PsdExtensionListsTest(unittest.TestCase):
    def test_default_extensions_include_psd(self):
        self.assertIn(".psd", pix.DEFAULT_EXTENSIONS)
        self.assertIn(".psd", phone_upload.WEB_UPLOAD_EXTENSIONS)
        self.assertIn(".psd", post_day_linker.IMAGE_EXTENSIONS)

    def test_psd_is_never_an_exif_write_target(self):
        # .psd 는 EXIF DateTimeOriginal 쓰기 대상이 아닙니다 (파일 손상 방지)
        self.assertNotIn(".psd", pix.EXIF_DATE_EXTENSIONS)

    def test_download_mimetype_is_adobe_photoshop(self):
        self.assertEqual(photos._download_mimetype(Path("a.psd"), {"mime_type": None}),
                         "image/vnd.adobe.photoshop")
        self.assertEqual(photos._download_mimetype(Path("A.PSD"), {"mime_type": "image/vnd.adobe.photoshop"}),
                         "image/vnd.adobe.photoshop")
        # 기존 확장자는 그대로
        self.assertEqual(photos._download_mimetype(Path("a.jfif"), {"mime_type": None}), "image/jpeg")
        self.assertEqual(photos._download_mimetype(Path("a.mov"), {"mime_type": None}), "video/mp4")

    def test_upload_accept_attribute_includes_psd(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        line = next(l for l in html.splitlines() if 'id="photoUploadInput"' in l or ("accept=" in l and ".jpg" in l))
        idx = html.splitlines().index(line)
        block = " ".join(html.splitlines()[idx:idx + 2])
        self.assertIn(".psd", block)


class PsdIndexingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_iter_files_finds_psd_only(self):
        make_psd(self.root / "a.psd")
        make_psd(self.root / "sub" / "B.PSD", mode="CMYK")
        (self.root / "notes.txt").write_text("x", encoding="utf-8")
        found = sorted(p.name for p, _ext in pix.iter_files(self.root, [], set(pix.DEFAULT_EXTENSIONS)))
        self.assertEqual(found, ["B.PSD", "a.psd"])

    def test_analyze_image_reads_rgb_psd(self):
        path = make_psd(self.root / "pic.psd", size=(320, 180))
        meta = pix.analyze_image(path, ".psd")
        self.assertIsNone(meta.get("error"), meta.get("error"))
        self.assertEqual(meta["format"], "PSD")
        self.assertEqual(meta["mime_type"], "image/vnd.adobe.photoshop")
        self.assertEqual((meta["width"], meta["height"]), (320, 180))
        self.assertEqual(meta["color_mode"], "RGB")
        self.assertEqual(meta["is_animated"], 0)
        self.assertEqual(meta["frame_count"], 1)
        self.assertTrue(meta.get("phash"))
        self.assertTrue(meta.get("dhash"))
        self.assertIsNotNone(meta.get("sharpness"))

    def test_analyze_image_converts_cmyk_and_lab_psd_to_rgb(self):
        # CMYK·LAB 합성 이미지도 convert("RGB") 로 안전하게 해시·품질을 계산합니다
        for mode in ("CMYK", "LAB", "RGBA", "L"):
            with self.subTest(mode=mode):
                path = make_psd(self.root / f"m_{mode}.psd", mode=mode, size=(160, 120))
                meta = pix.analyze_image(path, ".psd")
                self.assertIsNone(meta.get("error"), meta.get("error"))
                self.assertEqual(meta["format"], "PSD")
                self.assertEqual(meta["color_mode"], mode)
                self.assertTrue(meta.get("phash"), meta)

    def test_unreadable_psd_records_error_and_preserves_file(self):
        cases = {
            "garbage.psd": b"not a psd at all",
            "16bit.psd": (b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
                          + struct.pack(">HIIHH", 3, 10, 10, 16, PSD_RGB)
                          + struct.pack(">I", 0) * 3 + struct.pack(">H", 0) + b"\x00" * 600),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                path = self.root / name
                path.write_bytes(data)
                meta = pix.analyze_image(path, ".psd")   # 예외 없이 dict 반환
                self.assertTrue(meta.get("error"), meta)
                self.assertEqual(path.read_bytes(), data)   # 원본 파일은 그대로 보존

    def test_truncated_psd_never_crashes(self):
        # Pillow 는 잘린 PSD 도 예외 없이 읽거나(0 채움) error 를 돌려줍니다 — 둘 중 하나여야 합니다
        path = self.root / "truncated.psd"
        data = broken_psd_bytes()
        path.write_bytes(data)
        meta = pix.analyze_image(path, ".psd")
        self.assertIsInstance(meta, dict)
        if not meta.get("error"):
            self.assertEqual(meta["format"], "PSD")
        self.assertEqual(path.read_bytes(), data)

    def test_make_thumbnail_from_psd(self):
        for mode in ("RGB", "CMYK", "LAB"):
            with self.subTest(mode=mode):
                src = make_psd(self.root / f"big_{mode}.PSD", mode=mode, size=(1200, 600))
                dest = self.root / "thumbs" / f"{mode}.jpg"
                pix.make_thumbnail(src, dest, "s")
                with Image.open(dest) as img:
                    self.assertEqual(img.format, "JPEG")
                    self.assertEqual(img.mode, "RGB")
                    self.assertEqual(img.size, (pix.THUMB_SIZES["s"], pix.THUMB_SIZES["s"] // 2))

    def test_broken_psd_thumbnail_raises_but_leaves_file(self):
        path = self.root / "garbage.psd"
        data = b"not a psd at all"
        path.write_bytes(data)
        with self.assertRaises(Exception):
            pix.make_thumbnail(path, self.root / "thumbs" / "x.jpg", "s")
        self.assertEqual(path.read_bytes(), data)
        self.assertFalse((self.root / "thumbs" / "x.jpg").exists())

    def test_write_datetime_original_refuses_psd(self):
        path = make_psd(self.root / "name.psd")
        before = path.read_bytes()
        with self.assertRaises(ValueError) as ctx:
            pix.write_datetime_original(path, "2022-03-04T05:06:07")
        self.assertIn(".psd", str(ctx.exception))
        self.assertEqual(path.read_bytes(), before)   # 파일 손상 없음
        self.assertEqual(pix.exif_taken_at(path)["taken_at"], None)
        self.assertIsNone(pix.exif_taken_at(path)["error"])


class PsdIndexFileTest(unittest.TestCase):
    """index_file 전체 흐름 — PSD 는 등록되고, EXIF 는 원본에 쓰지 않습니다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media_root = self.root / "media"
        self.media_root.mkdir()
        self.conn = pix.connect(self.root / "photo_index.db")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)

    def _index(self, path, *, fill=True):
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, {"fill_exif_dates": fill}, {"name": "SSD"},
                             self.media_root.resolve(), 1, path.resolve(), prev=None, stats=stats)
        return pid, stats

    def test_index_file_psd_no_exif_write_and_meta(self):
        path = make_psd(self.media_root / "20190823_212041.psd", size=(320, 180))
        before = path.read_bytes()
        pid, stats = self._index(path, fill=True)
        self.assertTrue(pid)
        self.assertEqual(path.read_bytes(), before)   # 파일 이름 시각이 있어도 PSD 에 EXIF 를 쓰지 않습니다
        self.assertEqual(stats.get("exif_filled", 0), 0)
        row = self.conn.execute("SELECT format, mime_type, width, height, error, taken_at FROM photos WHERE id = ?",
                                (pid,)).fetchone()
        self.assertEqual(row["format"], "PSD")
        self.assertEqual(row["mime_type"], "image/vnd.adobe.photoshop")
        self.assertEqual((row["width"], row["height"]), (320, 180))
        self.assertIsNone(row["error"])
        self.assertTrue((row["taken_at"] or "").startswith("2019-08-23"), row["taken_at"])

    def test_index_file_psd_error_is_recorded_and_file_kept(self):
        path = self.media_root / "broken.psd"
        data = b"not a psd at all"
        path.write_bytes(data)
        pid, stats = self._index(path)
        self.assertTrue(pid)   # 못 읽어도 사진 행은 남습니다 (파일 자체는 그대로 보존)
        self.assertEqual(path.read_bytes(), data)
        row = self.conn.execute("SELECT error, sha256 FROM photos WHERE id = ?", (pid,)).fetchone()
        self.assertTrue(row["error"])
        self.assertTrue(row["sha256"])
        self.assertEqual(stats.get("analyze_errors", 0), 1)


if __name__ == "__main__":
    unittest.main()
