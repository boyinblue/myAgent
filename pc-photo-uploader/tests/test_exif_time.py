#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 — EXIF 촬영일 우선 X-Created-At 회귀 테스트.

  - EXIF DateTimeOriginal(0x9003) → DateTimeDigitized(0x9004) → DateTime(0x0132) 우선순위
  - `0000:00:00 00:00:00` · 빈 값 · 미래/고대 연도 · 깨진 값 무시 → mtime fallback
  - 손상 파일 · EXIF 없는 파일 · 지원하지 않는 형식 → mtime fallback
  - JPEG · TIFF · PNG(eXIf) · WebP(EXIF) 컨테이너, little/big endian TIFF
  - OffsetTimeOriginal(+09:00) 이 있으면 그 오프셋으로 ISO 8601 전송
  - gui._upload_worker → upload_file(created_at=EXIF ISO) → 서버 헤더 X-Created-At 까지

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_exif_time.py" -v
"""

import hashlib
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_client  # noqa: E402
import exif_time  # noqa: E402
import gui  # noqa: E402
from scanner import CATEGORY_UPLOAD, ScannedFile  # noqa: E402

MTIME = 1700000000.0   # 2023-11-14 22:13:20 UTC (한국 2023-11-15 07:13:20) — 옛날 사진에 붙은 '복사한 날짜'


# ------------------------------------------------------------------ EXIF 테스트 데이터 만들기
def _ascii(tag, text):
    payload = text.encode("ascii") + b"\x00"
    return (tag, 2, len(payload), payload)


def build_tiff(*, endian="<", date_time=None, date_original=None, date_digitized=None,
               offset_time=None, offset_original=None, offset_digitized=None):
    """IFD0(+Exif SubIFD)을 가진 최소 TIFF 블록(EXIF 페이로드)을 만듭니다."""
    ifd0 = []
    if date_time is not None:
        ifd0.append(_ascii(0x0132, date_time))
    if offset_time is not None:
        ifd0.append(_ascii(0x9010, offset_time))
    exif = []
    if date_original is not None:
        exif.append(_ascii(0x9003, date_original))
    if offset_original is not None:
        exif.append(_ascii(0x9011, offset_original))
    if date_digitized is not None:
        exif.append(_ascii(0x9004, date_digitized))
    if offset_digitized is not None:
        exif.append(_ascii(0x9012, offset_digitized))
    include_exif = bool(exif)

    n0 = len(ifd0) + (1 if include_exif else 0)
    ifd0_off = 8
    ifd0_size = 2 + n0 * 12 + 4
    exif_off = ifd0_off + ifd0_size
    exif_size = (2 + len(exif) * 12 + 4) if include_exif else 0
    data_off = exif_off + exif_size
    if include_exif:
        ifd0.append((0x8769, 4, 1, struct.pack(endian + "I", exif_off)))

    data = bytearray()
    offsets = {}
    cursor = data_off
    for prefix, entries in (("0", ifd0), ("E", exif)):
        for tag, typ, count, payload in entries:
            if len(payload) > 4:
                offsets[(prefix, tag)] = cursor
                cursor += len(payload)
                data.extend(payload)

    def encode(entries, prefix):
        out = bytearray(struct.pack(endian + "H", len(entries)))
        for tag, typ, count, payload in entries:
            out.extend(struct.pack(endian + "HHI", tag, typ, count))
            if len(payload) <= 4:
                out.extend(payload.ljust(4, b"\x00"))
            else:
                out.extend(struct.pack(endian + "I", offsets[(prefix, tag)]))
        out.extend(struct.pack(endian + "I", 0))
        return bytes(out)

    header = (b"II" if endian == "<" else b"MM") + struct.pack(endian + "HI", 42, ifd0_off)
    parts = [header, encode(ifd0, "0")]
    if include_exif:
        parts.append(encode(exif, "E"))
    return b"".join(parts) + bytes(data)


def build_jpeg(tiff=None):
    """SOI + (APP1 Exif) + SOS(가짜 이미지 데이터) + EOI."""
    parts = [b"\xff\xd8", b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9]
    if tiff is not None:
        payload = b"Exif\x00\x00" + tiff
        parts.append(b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload)
    parts.append(b"\xff\xda" + struct.pack(">H", 8) + b"\x00" * 6)
    parts.append(b"\x00" * 16)
    parts.append(b"\xff\xd9")
    return b"".join(parts)


def build_png(tiff=None, *, prefix=b"Exif\x00\x00"):
    def chunk(ctype, payload):
        return struct.pack(">I", len(payload)) + ctype + payload + b"\x00\x00\x00\x00"

    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", b"\x00" * 13)]
    if tiff is not None:
        parts.append(chunk(b"eXIf", prefix + tiff))
    parts.append(chunk(b"IEND", b""))
    return b"".join(parts)


def build_webp(tiff=None):
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00" * 10
    if tiff is not None:
        chunk = b"EXIF" + struct.pack("<I", len(tiff)) + tiff
        if len(tiff) % 2:
            chunk += b"\x00"
        body += chunk
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


def local_iso(ts):
    return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")


# ------------------------------------------------------------------ 순수 파서 테스트
class ExifTimeParseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, data, mtime=MTIME):
        path = self.dir / name
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    # ---- 1. 우선순위 ----
    def test_datetime_original_wins_over_digitized_and_datetime(self):
        for endian in ("<", ">"):
            with self.subTest(endian=endian):
                tiff = build_tiff(endian=endian, date_time="2023:03:15 12:00:00",
                                  date_digitized="2008:05:05 10:00:00",
                                  date_original="2009:07:04 15:30:12")
                dt = exif_time.exif_datetime_from_bytes(build_jpeg(tiff))
                self.assertEqual(dt, datetime(2009, 7, 4, 15, 30, 12))
                self.assertIsNone(dt.tzinfo)

    def test_digitized_used_when_original_missing(self):
        tiff = build_tiff(date_time="2023:03:15 12:00:00", date_digitized="2008:05:05 10:00:00")
        dt = exif_time.exif_datetime_from_bytes(build_jpeg(tiff))
        self.assertEqual(dt, datetime(2008, 5, 5, 10, 0, 0))

    def test_datetime_used_when_original_and_digitized_missing(self):
        tiff = build_tiff(date_time="2010:01:02 03:04:05")
        dt = exif_time.exif_datetime_from_bytes(build_jpeg(tiff))
        self.assertEqual(dt, datetime(2010, 1, 2, 3, 4, 5))

    def test_offset_time_original_attaches_timezone(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12", offset_original="+09:00")
        dt = exif_time.exif_datetime_from_bytes(build_jpeg(tiff))
        self.assertEqual(dt, datetime(2009, 7, 4, 15, 30, 12, tzinfo=timezone(timedelta(hours=9))))
        path = self.write("offset.jpg", build_jpeg(tiff), mtime=MTIME)
        self.assertEqual(exif_time.created_at_iso(path, MTIME), "2009-07-04T15:30:12+09:00")

    def test_offset_time_without_colon_and_digitized_offset(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12", offset_original="+0900")
        self.assertEqual(exif_time.created_at_iso(self.write("a.jpg", build_jpeg(tiff)), MTIME),
                         "2009-07-04T15:30:12+09:00")
        tiff = build_tiff(date_digitized="2008:05:05 10:00:00", offset_digitized="-04:30")
        self.assertEqual(exif_time.created_at_iso(self.write("b.jpg", build_jpeg(tiff)), MTIME),
                         "2008-05-05T10:00:00-04:30")

    # ---- 2. 비정상 값 무시 → mtime fallback ----
    def test_zero_datetime_is_ignored_and_falls_back_to_mtime(self):
        tiff = build_tiff(date_original="0000:00:00 00:00:00")
        path = self.write("zero.jpg", build_jpeg(tiff), mtime=MTIME)
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_zero_original_falls_through_to_next_valid_tag(self):
        tiff = build_tiff(date_original="0000:00:00 00:00:00", date_digitized="2008:05:05 10:00:00")
        dt = exif_time.exif_datetime_from_bytes(build_jpeg(tiff))
        self.assertEqual(dt, datetime(2008, 5, 5, 10, 0, 0))

    def test_empty_and_garbage_datetimes_rejected(self):
        for bad in ("", "   ", "\x00\x00", "2009:13:40 25:61:61", "not-a-date", "2009-07-04 15:30:12 extra"):
            with self.subTest(bad=bad):
                self.assertIsNone(exif_time.parse_exif_datetime(bad))

    def test_future_and_ancient_years_rejected(self):
        self.assertIsNone(exif_time.parse_exif_datetime("2099:01:01 00:00:00"))
        self.assertIsNone(exif_time.parse_exif_datetime("1899:12:31 23:59:59"))
        tiff = build_tiff(date_original="2099:01:01 00:00:00")
        path = self.write("future.jpg", build_jpeg(tiff), mtime=MTIME)
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_now_parameter_controls_future_check(self):
        now = datetime(2009, 7, 6)
        self.assertEqual(exif_time.parse_exif_datetime("2009:07:04 15:30:12", now=now),
                         datetime(2009, 7, 4, 15, 30, 12))
        self.assertIsNone(exif_time.parse_exif_datetime("2009:07:08 15:30:12", now=now))
        # 하루 이내의 작은 시계 오차는 허용
        self.assertEqual(exif_time.parse_exif_datetime("2009:07:06 12:00:00", now=now),
                         datetime(2009, 7, 6, 12, 0, 0))

    def test_invalid_offset_is_ignored_and_local_time_used(self):
        dt = exif_time.parse_exif_datetime("2009:07:04 15:30:12", "+99:99")
        self.assertIsNone(dt.tzinfo)

    # ---- 3. 손상 파일 · EXIF 없음 · 미지원 형식 → mtime fallback ----
    def test_jpeg_without_exif_falls_back_to_mtime(self):
        path = self.write("noexif.jpg", build_jpeg(None), mtime=MTIME)
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_corrupt_truncated_exif_falls_back_to_mtime(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12")
        good = build_jpeg(tiff)
        cases = {
            "truncated.jpg": good[:30],
            "garbage.jpg": b"\xff\xd8\xff\xe1\x00\x10Exif\x00\x00II*\x00" + b"\xff" * 5,
            "random.bin": b"\x00\x01\x02\x03" * 8,
            "empty.jpg": b"",
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                path = self.write(name, data, mtime=MTIME)
                self.assertIsNone(exif_time.exif_datetime(path))
                self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_unsupported_heic_falls_back_to_mtime(self):
        heic = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32
        path = self.write("IMG_0001.HEIC", heic, mtime=MTIME)
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_missing_file_returns_none_and_uses_mtime(self):
        path = self.dir / "missing.jpg"
        self.assertIsNone(exif_time.exif_datetime(path))
        self.assertEqual(exif_time.created_at_iso(path, MTIME), local_iso(MTIME))

    def test_no_exif_and_no_mtime_returns_none(self):
        path = self.write("x.jpg", build_jpeg(None), mtime=MTIME)
        self.assertIsNone(exif_time.created_at_iso(path, 0))
        self.assertIsNone(exif_time.created_at_iso(path, None))

    # ---- 4. 컨테이너 지원 ----
    def test_tiff_png_webp_exif_supported(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12", offset_original="+09:00")
        self.assertEqual(exif_time.exif_datetime_from_bytes(tiff),
                         datetime(2009, 7, 4, 15, 30, 12, tzinfo=timezone(timedelta(hours=9))))
        self.assertEqual(exif_time.exif_datetime_from_bytes(build_png(tiff)),
                         datetime(2009, 7, 4, 15, 30, 12, tzinfo=timezone(timedelta(hours=9))))
        self.assertEqual(exif_time.exif_datetime_from_bytes(build_webp(tiff)),
                         datetime(2009, 7, 4, 15, 30, 12, tzinfo=timezone(timedelta(hours=9))))
        # PNG eXIf 는 'Exif\0\0' 접두어 없이 TIFF 만 오는 것이 표준
        self.assertEqual(exif_time.exif_datetime_from_bytes(build_png(tiff, prefix=b"")),
                         datetime(2009, 7, 4, 15, 30, 12, tzinfo=timezone(timedelta(hours=9))))

    def test_created_at_iso_prefers_exif_over_old_file_mtime(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12")
        path = self.write("SDC10001.JPG", build_jpeg(tiff), mtime=MTIME)
        dt = exif_time.exif_datetime(path)
        self.assertEqual(dt, datetime(2009, 7, 4, 15, 30, 12))
        self.assertEqual(exif_time.created_at_iso(path, path.stat().st_mtime),
                         datetime(2009, 7, 4, 15, 30, 12).astimezone().isoformat(timespec="seconds"))
        self.assertTrue(exif_time.created_at_iso(path, MTIME).startswith("2009-07-04T15:30:12"))

    def test_jpeg_with_xmp_before_exif_still_found(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12")
        xmp = b"http://ns.adobe.com/xap/1.0/\x00" + b"x" * 2000
        exif_payload = b"Exif\x00\x00" + tiff
        data = (b"\xff\xd8"
                + b"\xff\xe1" + struct.pack(">H", len(xmp) + 2) + xmp
                + b"\xff\xe1" + struct.pack(">H", len(exif_payload) + 2) + exif_payload
                + b"\xff\xda" + struct.pack(">H", 8) + b"\x00" * 6 + b"\x00" * 8 + b"\xff\xd9")
        self.assertEqual(exif_time.exif_datetime_from_bytes(data), datetime(2009, 7, 4, 15, 30, 12))


# ------------------------------------------------------------------ 업로드 경로(X-Created-At) 테스트
class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_PUT(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.received.append({"method": "PUT", "path": self.path, "headers": headers, "body": body})
        raw = json.dumps({"status": "saved", "sha256": hashlib.sha256(body).hexdigest(),
                          "path": "HDD/09년도/200907/SDC10001.JPG"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class UploadCreatedAtTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.received = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()

    def write(self, name, data, mtime=MTIME):
        path = self.dir / name
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    def test_client_sends_exif_datetime_as_x_created_at_header(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12", offset_original="+09:00")
        path = self.write("SDC10001.JPG", build_jpeg(tiff))
        data = path.read_bytes()
        created = exif_time.created_at_iso(path, path.stat().st_mtime)
        client = api_client.UploaderClient(self.base, "token-0123456789", timeout=5)
        result = client.upload_file(path, sha256=hashlib.sha256(data).hexdigest(), size=len(data),
                                    file_name=path.name, created_at=created)
        self.assertEqual(result["status"], "saved")
        req = self.server.received[0]
        self.assertEqual(req["path"], "/api/phone/upload")
        self.assertEqual(req["headers"]["x-created-at"], "2009-07-04T15:30:12+09:00")

    def test_client_sends_mtime_fallback_when_exif_is_zero(self):
        tiff = build_tiff(date_original="0000:00:00 00:00:00")
        path = self.write("zero.jpg", build_jpeg(tiff), mtime=MTIME)
        created = exif_time.created_at_iso(path, path.stat().st_mtime)
        self.assertEqual(created, local_iso(path.stat().st_mtime))
        data = path.read_bytes()
        client = api_client.UploaderClient(self.base, "token-0123456789", timeout=5)
        client.upload_file(path, sha256=hashlib.sha256(data).hexdigest(), size=len(data),
                           file_name=path.name, created_at=created)
        self.assertEqual(self.server.received[0]["headers"]["x-created-at"], local_iso(path.stat().st_mtime))

    def _app(self, calls):
        app = gui.UploaderApp.__new__(gui.UploaderApp)
        app.root = object()
        app.cancel_event = threading.Event()
        app._post = lambda fn, *args, **kwargs: None
        app._update_progress = lambda *args, **kwargs: None

        class FakeClient:
            def upload_file(self, path, **kwargs):
                calls.append({"path": Path(path), **kwargs})
                return {"status": "saved"}

        app._make_client = lambda **kwargs: FakeClient()
        return app

    def _item(self, path):
        data = path.read_bytes()
        return ScannedFile(path=path, size=len(data), mtime=path.stat().st_mtime,
                           extension=path.suffix.lower(), sha256=hashlib.sha256(data).hexdigest(),
                           category=CATEGORY_UPLOAD)

    def test_upload_worker_sends_exif_capture_time_in_created_at(self):
        tiff = build_tiff(date_original="2009:07:04 15:30:12", offset_original="+09:00")
        path = self.write("SDC10001.JPG", build_jpeg(tiff), mtime=MTIME)
        calls = []
        app = self._app(calls)
        app._upload_worker([self._item(path)], path.stat().st_size)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["created_at"], "2009-07-04T15:30:12+09:00")
        self.assertEqual(calls[0]["file_name"], "SDC10001.JPG")

    def test_upload_worker_falls_back_to_mtime_when_no_valid_exif(self):
        path = self.write("noexif.jpg", build_jpeg(None), mtime=MTIME)
        calls = []
        app = self._app(calls)
        app._upload_worker([self._item(path)], path.stat().st_size)
        self.assertEqual(calls[0]["created_at"], local_iso(path.stat().st_mtime))


if __name__ == "__main__":
    unittest.main()
