#!/usr/bin/env python3
# -*- coding: utf-8 -*-
""".psd 확장자 지원 (v1.1.13) 회귀 테스트 — PC 업로더.

  - scanner.MEDIA_EXTENSIONS · preview.IMAGE_EXTENSIONS 에 `.psd` 포함(대소문자 무시)
  - 최소 유효 PSD 바이너리(RGB·CMYK·LAB·RGBA·L)로 스캔 → sha256 → 분류
  - mock 서버로 `.psd` 업로드(X-File-Name · X-Created-At 은 PSD 에 EXIF 가 없어 mtime fallback)
  - 미리보기: Pillow 로 PSD 합성 이미지를 읽어 썸네일 표시(CMYK·LAB 은 RGB 로 변환)
  - 손상·16비트 등 못 읽는 PSD 는 크래시 없이 KIND_ERROR 안내로 폴백

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_psd_support.py" -v
"""

import hashlib
import json
import struct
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
    from PIL import Image
    PIL_AVAILABLE = True
except Exception:   # noqa: BLE001
    Image = None
    PIL_AVAILABLE = False

PSD_RGB, PSD_CMYK, PSD_LAB, PSD_GRAY = 3, 4, 9, 1


def psd_bytes(img, psd_mode=PSD_RGB, *, depth=8):
    """PIL Image → 최소 유효 PSD 바이트 (압축 없음 raw, 레이어·리소스 없음)."""
    width, height = img.size
    channels = len(img.getbands())
    out = bytearray()
    out += b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
    out += struct.pack(">HIIHH", channels, height, width, depth, psd_mode)
    out += struct.pack(">I", 0)   # 색상 모드 데이터
    out += struct.pack(">I", 0)   # 이미지 리소스
    out += struct.pack(">I", 0)   # 레이어·마스크 정보
    out += struct.pack(">H", 0)   # 압축: raw
    for band in img.split():
        out += band.tobytes()
    return bytes(out)


def gradient_rgb(size=(400, 200)):
    width, height = size
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = ((x * 255) // max(1, width - 1), (y * 255) // max(1, height - 1), (x + y) % 256)
    return img


def make_psd(path, mode="RGB", size=(400, 200), *, depth=8):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rgb = gradient_rgb(size)
    table = {
        "RGB": (rgb, PSD_RGB),
        "RGBA": (rgb.convert("RGBA"), PSD_RGB),
        "CMYK": (rgb.convert("CMYK"), PSD_CMYK),
        "LAB": (rgb.convert("LAB"), PSD_LAB),
        "L": (rgb.convert("L"), PSD_GRAY),
    }
    img, psd_mode = table[mode]
    path.write_bytes(psd_bytes(img, psd_mode, depth=depth))
    return path


class PsdConstantsTest(unittest.TestCase):
    def test_extensions_include_psd(self):
        self.assertIn(".psd", scanner.MEDIA_EXTENSIONS)
        self.assertIn(".psd", preview.IMAGE_EXTENSIONS)
        self.assertTrue(scanner.is_media_file("photo.psd"))
        self.assertTrue(scanner.is_media_file("PHOTO.PSD"))
        self.assertTrue(scanner.is_media_file("photo.Psd"))

    def test_preview_classifies_psd_as_image(self):
        self.assertEqual(preview.classify_file("a.psd"), "image")
        self.assertEqual(preview.classify_file("A.PSD"), "image")
        self.assertEqual(preview.classify_file("sub/b.Psd"), "image")


@unittest.skipUnless(PIL_AVAILABLE, "Pillow 가 없어 .psd 테스트를 건너뜁니다")
class PsdScanUploadPreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.scan_root = self.root / "hdd"
        self.scan_root.mkdir()

    def test_scan_hash_and_classify_psd(self):
        a = make_psd(self.scan_root / "a.psd")
        b = make_psd(self.scan_root / "sub" / "B.PSD", mode="CMYK", size=(200, 100))
        (self.scan_root / "notes.txt").write_text("not media", encoding="utf-8")

        files = scanner.scan_folder(self.scan_root)
        self.assertEqual(sorted(f.name for f in files), ["B.PSD", "a.psd"])
        by_name = {f.name: f for f in files}
        self.assertEqual(by_name["a.psd"].extension, ".psd")
        self.assertEqual(by_name["B.PSD"].extension, ".psd")

        scanner.hash_files(files)
        self.assertEqual(by_name["a.psd"].sha256, hashlib.sha256(a.read_bytes()).hexdigest())
        self.assertEqual(by_name["B.PSD"].sha256, hashlib.sha256(b.read_bytes()).hexdigest())
        self.assertNotEqual(by_name["a.psd"].sha256, by_name["B.PSD"].sha256)

        scanner.classify_files(files, uploaded_hashes={by_name["B.PSD"].sha256}, deleted_hashes=set())
        self.assertEqual(by_name["a.psd"].category, scanner.CATEGORY_UPLOAD)
        self.assertEqual(by_name["B.PSD"].category, scanner.CATEGORY_DELETE)

    def test_preview_renders_rgb_psd_thumbnail(self):
        path = make_psd(self.scan_root / "shot.psd", size=(400, 200))
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_IMAGE, result.message)
        self.assertEqual((result.width, result.height), (400, 200))
        self.assertEqual(max(result.image.size), 260)
        self.assertEqual(result.image.size, (260, 130))
        self.assertEqual(result.image.mode, "RGB")

    def test_preview_converts_cmyk_and_lab_psd_to_rgb(self):
        # LAB 은 Pillow 가 LAB→L/LAB→RGBA 변환을 지원하지 않아 RGB 로 먼저 바꾸지 않으면 실패합니다
        for mode in ("CMYK", "LAB", "RGBA", "L"):
            with self.subTest(mode=mode):
                path = make_psd(self.scan_root / f"m_{mode}.PSD", mode=mode, size=(300, 150))
                result = preview.build_preview(path)
                self.assertEqual(result.kind, preview.KIND_IMAGE, result.message)
                self.assertEqual((result.width, result.height), (300, 150))
                self.assertEqual(max(result.image.size), 260)
                self.assertIn(result.image.mode, ("RGB", "RGBA"))

    def test_unreadable_psd_falls_back_without_crash(self):
        cases = {
            "garbage.psd": b"not a psd at all",
            "16bit.psd": (b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
                          + struct.pack(">HIIHH", 3, 10, 10, 16, PSD_RGB)
                          + struct.pack(">I", 0) * 3 + struct.pack(">H", 0) + b"\x00" * 600),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                path = self.scan_root / name
                path.write_bytes(data)
                result = preview.build_preview(path)
                self.assertEqual(result.kind, preview.KIND_ERROR)
                self.assertEqual(result.message, preview.MSG_ERROR)
                self.assertEqual(path.read_bytes(), data)

    def test_exif_time_has_no_psd_container_and_falls_back_to_mtime(self):
        path = make_psd(self.scan_root / "dated.psd")
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertIsNone(exif_time.exif_datetime_from_bytes(path.read_bytes()))
        got = exif_time.created_at_iso(path, mtime=1700000000.0)
        # mtime fallback (로컬 타임존 ISO) — 2023-11-14 UTC 부근
        self.assertTrue(got and got.startswith("2023-11-1"), got)

    def test_upload_psd_via_api_client(self):
        path = make_psd(self.scan_root / "포스터 1.psd", size=(320, 200))
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        created = exif_time.created_at_iso(path, mtime=1700000000.0)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.received = []
        server.responder = lambda m, p, h, b: (
            200, {"status": "saved", "sha256": digest, "path": "PC/23년도/202311/포스터 1.psd"})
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
        self.assertEqual(headers["x-file-name"], quote("포스터 1.psd"))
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
