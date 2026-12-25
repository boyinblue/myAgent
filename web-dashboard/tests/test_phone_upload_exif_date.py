#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📷 /api/phone/upload 저장 폴더는 앱이 보낸 X-Created-At 보다 파일의 EXIF 촬영일을 우선합니다.

구버전 PC 업로더가 9시간 밀린 파일 수정시각을 보내 2018-04-30 사진이 201805 에 저장됐던 문제의 회귀 테스트.

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_upload_exif_date.py -v
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
SHIFTED = "2018-05-01T05:23:08+09:00"   # 실제 촬영(4/30 20:23)보다 9시간 밀린 값


def jpeg_bytes(taken=None, offset=None) -> bytes:
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8769)
    if taken:
        ifd[0x9003] = taken
    if offset:
        ifd[0x9011] = offset
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (220, 120, 40)).save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


class PhoneUploadExifDateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
            "phone_upload": {"dir": "Pictures", "medium": "TestMedia"},
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1", "model": "", "skip_sensitive": False},
            "photo_stt": {"model": "whisper-large-v3-turbo", "language": "ko"},
        }), encoding="utf-8")
        self.patches = [
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def upload(self, data, asset_id, file_name, created=SHIFTED):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": "device-1",
            "X-Device-Name": "iPhone",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Content-Sha256": hashlib.sha256(data).hexdigest(),
        }
        if created:
            headers["X-Created-At"] = created
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def saved(self, data, name="a.jpg", created=SHIFTED):
        resp = self.upload(data, "asset-1", name, created)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        conn = pix.connect(self.db_path)
        try:
            when = conn.execute("SELECT created_at FROM phone_uploads WHERE asset_id = 'asset-1'").fetchone()[0]
        finally:
            conn.close()
        return body["path"], when

    def test_exif_wins_over_shifted_header(self):
        path, when = self.saved(jpeg_bytes("2018:04:30 20:23:05"))
        self.assertEqual(path, "Pictures/18년도/201804/a.jpg")
        self.assertTrue(when.startswith("2018-04-30T20:23:05"), when)

    def test_exif_offset_is_same_instant(self):
        _, when = self.saved(jpeg_bytes("2018:04:15 12:00:00", "+09:00"))
        self.assertEqual(datetime.fromisoformat(when), datetime.fromisoformat("2018-04-15T12:00:00+09:00"))

    def test_header_used_without_exif(self):
        path, _ = self.saved(jpeg_bytes(), created="2018-05-15T12:00:00+09:00")
        self.assertEqual(path, "Pictures/18년도/201805/a.jpg")

    def test_header_used_for_invalid_exif_dates(self):
        for raw in ("0000:00:00 00:00:00", "2099:01:01 00:00:00", "1800:01:01 00:00:00"):
            tmp = self.root / "bad.jpg"
            tmp.write_bytes(jpeg_bytes(raw))
            self.assertIsNone(phone_upload._upload_created_time(tmp), raw)
        path, _ = self.saved(jpeg_bytes("2099:01:01 00:00:00"), created="2018-05-15T12:00:00+09:00")
        self.assertEqual(path, "Pictures/18년도/201805/a.jpg")

    def test_header_used_for_unreadable_file(self):
        path, _ = self.saved(b"not an image", "a.mov", "2018-05-15T12:00:00+09:00")
        self.assertEqual(path, "Pictures/18년도/201805/a.mov")


if __name__ == "__main__":
    unittest.main()
