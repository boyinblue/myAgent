#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖼 `.jfif` 확장자 지원 (서버: 인덱서 · 인덱싱 · 썸네일 · EXIF · MIME · 업로드 화이트리스트) 회귀 테스트.

  - photo_index.DEFAULT_EXTENSIONS · EXIF_DATE_EXTENSIONS 에 `.jfif`
  - phone_upload.WEB_UPLOAD_EXTENSIONS (DEFAULT_EXTENSIONS 파생) · post_day_linker.IMAGE_EXTENSIONS
  - raw_preview 짝 JPEG 찾기(.jfif) · homepage IMAGE_TYPES · photos._download_mimetype(.jfif → image/jpeg)
  - Pillow 로 만든 JPEG 을 `.jfif` 로 저장해 iter_files → analyze_image(JPEG · image/jpeg · 촬영일)
  - make_thumbnail · write_datetime_original(.jfif) · 대시보드 업로드 accept 속성

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_jfif_support.py" -v
"""

import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ExifTags

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = WEB_DASHBOARD_DIR.parent
for _p in (WEB_DASHBOARD_DIR, REPO_DIR / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import homepage  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import post_day_linker  # noqa: E402
import raw_preview  # noqa: E402


def make_jfif(path, size=(320, 180), *, taken_at=None, color=(200, 30, 30)):
    """Pillow 로 JPEG 을 만들어 확장자만 .jfif 로 저장합니다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    kwargs = {}
    if taken_at is not None:
        exif = Image.Exif()
        exif.get_ifd(ExifTags.IFD.Exif)[0x9003] = taken_at
        kwargs["exif"] = exif
    img.save(path, "JPEG", **kwargs)
    return path


class JfifExtensionListsTest(unittest.TestCase):
    def test_default_extensions_include_jfif(self):
        self.assertIn(".jfif", pix.DEFAULT_EXTENSIONS)
        self.assertIn(".jfif", pix.EXIF_DATE_EXTENSIONS)
        self.assertIn(".jfif", phone_upload.WEB_UPLOAD_EXTENSIONS)
        self.assertIn(".jfif", post_day_linker.IMAGE_EXTENSIONS)
        self.assertIn(".jfif", raw_preview.JPEG_PAIR_EXTENSIONS)
        self.assertEqual(homepage.IMAGE_TYPES.get(".jfif"), "image/jpeg")

    def test_download_mimetype_is_image_jpeg(self):
        self.assertEqual(photos._download_mimetype(Path("a.jfif"), {"mime_type": None}), "image/jpeg")
        self.assertEqual(photos._download_mimetype(Path("A.JFIF"), {"mime_type": "image/jpeg"}), "image/jpeg")
        self.assertEqual(photos._download_mimetype(Path("a.jpg"), {"mime_type": "image/jpeg"}), "image/jpeg")
        self.assertEqual(photos._download_mimetype(Path("a.mov"), {"mime_type": None}), "video/mp4")

    def test_upload_accept_attribute_includes_jfif(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        line = next(l for l in html.splitlines() if 'id="photoUploadInput"' in l or ("accept=" in l and ".jpg" in l))
        # accept 속성은 id 줄 다음 줄에 이어집니다
        idx = html.splitlines().index(line)
        block = " ".join(html.splitlines()[idx:idx + 2])
        self.assertIn(".jfif", block)


class JfifIndexingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_iter_files_finds_jfif_only(self):
        make_jfif(self.root / "a.jfif")
        make_jfif(self.root / "sub" / "B.JFIF")
        (self.root / "notes.txt").write_text("x", encoding="utf-8")
        found = sorted(p.name for p, _ext in pix.iter_files(self.root, [], set(pix.DEFAULT_EXTENSIONS)))
        self.assertEqual(found, ["B.JFIF", "a.jfif"])

    def test_analyze_image_reads_format_mime_and_taken_at(self):
        path = make_jfif(self.root / "dated.jfif", size=(320, 180), taken_at="2019:08:15 10:20:30")
        meta = pix.analyze_image(path, ".jfif")
        self.assertIsNone(meta.get("error"), meta.get("error"))
        self.assertEqual(meta["format"], "JPEG")
        self.assertEqual(meta["mime_type"], "image/jpeg")
        self.assertEqual((meta["width"], meta["height"]), (320, 180))
        self.assertTrue((meta.get("taken_at") or "").startswith("2019-08-15T10:20:30"), meta.get("taken_at"))

    def test_make_thumbnail_from_jfif(self):
        src = make_jfif(self.root / "big.JFIF", size=(1200, 600))
        dest = self.root / "thumbs" / "t.jpg"
        pix.make_thumbnail(src, dest, "s")
        with Image.open(dest) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertLessEqual(max(img.size), pix.THUMB_SIZES["s"])
            self.assertEqual(img.size, (pix.THUMB_SIZES["s"], pix.THUMB_SIZES["s"] // 2))

    def test_write_datetime_original_on_jfif(self):
        path = make_jfif(self.root / "name.jfif")
        before = path.read_bytes()
        pix.write_datetime_original(path, "2022-03-04T05:06:07")
        info = pix.exif_taken_at(path)
        self.assertTrue((info.get("taken_at") or "").startswith("2022-03-04T05:06:07"), info)
        # 픽셀 데이터는 그대로 — 크기만 커집니다 (EXIF APP1 추가)
        self.assertGreaterEqual(len(path.read_bytes()), len(before))

    def test_find_paired_jpeg_finds_jfif_next_to_raw(self):
        raw = self.root / "IMG_0001.ARW"
        raw.write_bytes(b"raw-bytes")
        jfif = make_jfif(self.root / "IMG_0001.jfif")
        self.assertEqual(raw_preview.find_paired_jpeg(raw), jfif)


if __name__ == "__main__":
    unittest.main()
