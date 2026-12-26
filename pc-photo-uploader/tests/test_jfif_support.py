#!/usr/bin/env python3
# -*- coding: utf-8 -*-
""".jfif 확장자 지원 (v1.1.12) 회귀 테스트 — PC 업로더.

  - scanner.MEDIA_EXTENSIONS · preview.IMAGE_EXTENSIONS 에 `.jfif` 포함(대소문자 무시)
  - Pillow 로 만든 실제 JPEG 을 `.jfif` 로 저장해 스캔 → sha256 → 분류
  - mock 서버로 `.jfif` 업로드(X-File-Name · X-Created-At EXIF 촬영일)
  - 미리보기 썸네일이 이미지(.jpg 와 같은 경로)로 표시

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_jfif_support.py" -v
"""

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_client  # noqa: E402
import exif_time  # noqa: E402
import preview  # noqa: E402
import scanner  # noqa: E402

try:
    from PIL import Image, ExifTags
    PIL_AVAILABLE = True
except Exception:   # noqa: BLE001
    Image = None
    ExifTags = None
    PIL_AVAILABLE = False


def make_jfif(path, size=(320, 180), *, taken_at=None, orientation=None, color=(200, 30, 30)):
    """Pillow 로 JPEG 을 만들어 확장자만 .jfif 로 저장합니다 (EXIF 촬영일·회전 선택)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    kwargs = {}
    if taken_at is not None or orientation is not None:
        exif = Image.Exif()
        if orientation is not None:
            exif[0x0112] = orientation
        if taken_at is not None:
            exif.get_ifd(ExifTags.IFD.Exif)[0x9003] = taken_at
        kwargs["exif"] = exif
    img.save(path, "JPEG", **kwargs)
    return path


class JfifConstantsTest(unittest.TestCase):
    def test_extensions_include_jfif(self):
        self.assertIn(".jfif", scanner.MEDIA_EXTENSIONS)
        self.assertIn(".jfif", preview.IMAGE_EXTENSIONS)
        self.assertTrue(scanner.is_media_file("photo.jfif"))
        self.assertTrue(scanner.is_media_file("PHOTO.JFIF"))
        self.assertTrue(scanner.is_media_file("photo.Jfif"))

    def test_preview_classifies_jfif_as_image(self):
        self.assertEqual(preview.classify_file("a.jfif"), "image")
        self.assertEqual(preview.classify_file("A.JFIF"), "image")
        self.assertEqual(preview.classify_file("sub/b.Jfif"), "image")


@unittest.skipUnless(PIL_AVAILABLE, "Pillow 가 없어 .jfif 테스트를 건너뜁니다")
class JfifScanUploadPreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.scan_root = self.root / "hdd"
        self.scan_root.mkdir()

    def test_scan_hash_and_classify_jfif(self):
        a = make_jfif(self.scan_root / "a.jfif")
        b = make_jfif(self.scan_root / "sub" / "B.JFIF", color=(10, 90, 200))
        (self.scan_root / "notes.txt").write_text("not media", encoding="utf-8")

        files = scanner.scan_folder(self.scan_root)
        self.assertEqual(sorted(f.name for f in files), ["B.JFIF", "a.jfif"])
        by_name = {f.name: f for f in files}
        self.assertEqual(by_name["a.jfif"].extension, ".jfif")
        self.assertEqual(by_name["B.JFIF"].extension, ".jfif")

        scanner.hash_files(files)
        self.assertEqual(by_name["a.jfif"].sha256, hashlib.sha256(a.read_bytes()).hexdigest())
        self.assertEqual(by_name["B.JFIF"].sha256, hashlib.sha256(b.read_bytes()).hexdigest())
        self.assertNotEqual(by_name["a.jfif"].sha256, by_name["B.JFIF"].sha256)

        scanner.classify_files(files, uploaded_hashes={by_name["B.JFIF"].sha256}, deleted_hashes=set())
        self.assertEqual(by_name["a.jfif"].category, scanner.CATEGORY_UPLOAD)
        self.assertEqual(by_name["B.JFIF"].category, scanner.CATEGORY_DELETE)

    def test_preview_renders_jfif_thumbnail(self):
        path = make_jfif(self.scan_root / "shot.JFIF", size=(400, 200), orientation=6)
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_IMAGE)
        # Orientation=6 → 90° 회전: 400×200 이 200×400 으로 보입니다
        self.assertEqual((result.width, result.height), (200, 400))
        self.assertEqual(max(result.image.size), 260)

    def test_exif_taken_at_read_from_jfif(self):
        path = make_jfif(self.scan_root / "dated.jfif", taken_at="2021:05:04 13:22:33")
        got = exif_time.created_at_iso(path, mtime=1700000000.0)
        self.assertTrue(got.startswith("2021-05-04T13:22:33"), got)

    def test_upload_jfif_via_api_client(self):
        path = make_jfif(self.scan_root / "사진 1.jfif", taken_at="2022:03:04 05:06:07")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        created = exif_time.created_at_iso(path, mtime=1700000000.0)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.received = []
        server.responder = lambda m, p, h, b: (
            200, {"status": "saved", "sha256": digest, "path": "PC/22년도/202203/사진 1.jfif"})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        client = api_client.UploaderClient(f"http://127.0.0.1:{server.server_address[1]}",
                                           "test-token-0123456789", timeout=5)
        result = client.upload_file(path, sha256=digest, size=len(data), file_name=path.name,
                                    created_at=created)
        self.assertEqual(result["status"], "saved")
        req = server.received[0]
        self.assertEqual(req["path"], "/api/phone/upload")
        self.assertEqual(req["body"], data)
        headers = {k.lower(): v for k, v in req["headers"].items()}
        self.assertEqual(headers["x-file-name"], quote("사진 1.jfif"))
        self.assertEqual(headers["x-created-at"], created)
        self.assertEqual(headers["x-content-sha256"], digest)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):   # 테스트 출력 조용히
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k: v for k, v in self.headers.items()}
        self.server.received.append({"method": self.command, "path": self.path, "headers": headers, "body": body})
        status, payload = self.server.responder(self.command, self.path, headers, body)
        raw = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle


if __name__ == "__main__":
    unittest.main()
