#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 아이폰 앱이 로컬에서 만든 GIF 의 촬영일(taken_at) 상속 회귀 테스트

- 앱이 로컬에서 만든 GIF(CGImageDestination)는 파일 안에 EXIF 촬영일이 없습니다.
- 앱은 사진 보관함에 GIF 를 저장할 때 대표 원본 사진의 creationDate 를 물려주고, 업로드할 때
  그 값을 X-Created-At 헤더로 보냅니다.
- 서버는 /api/phone/upload 로 받은 .gif 에서 taken_at 이 비어 있으면 그 X-Created-At
  (phone_uploads.created_at)을 GIF 의 촬영일로 기록해야 합니다.
- 이미 촬영일이 있는 GIF(파일명·폴더명 추정 포함)는 덮어쓰지 않고, .gif 가 아닌 파일의
  taken_at 은 바꾸지 않습니다.

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_gif_taken_at.py -v
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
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
KEEPER_DATE = "2026-04-03T17:24:03+09:00"


def gif_bytes() -> bytes:
    """EXIF 촬영일이 없는 움직이는 GIF 두 장면 (아이폰 앱 로컬 GIF 와 같은 점)."""
    frames = [Image.new("RGB", (48, 32), color) for color in ((220, 40, 40), (40, 200, 60))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=300, loop=0)
    return buf.getvalue()


def jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (220, 120, 40)).save(buf, format="JPEG")
    return buf.getvalue()


class PhoneLocalGifTakenAtTest(unittest.TestCase):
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

    def upload(self, data, asset_id, file_name, created=KEEPER_DATE):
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

    def photo_row(self, sha256):
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        try:
            return conn.execute("SELECT id, taken_at, format, is_animated FROM photos WHERE sha256 = ?",
                                (sha256,)).fetchone()
        finally:
            conn.close()

    def test_local_gif_upload_uses_app_created_at_as_taken_at(self):
        data = gif_bytes()
        resp = self.upload(data, "asset-gif-1", "IMG_8362.GIF", KEEPER_DATE)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        # 앱이 물려준 대표 사진 촬영일의 달 폴더로 저장됩니다
        self.assertTrue(body["path"].startswith("Pictures/26년도/202604/"), body["path"])

        row = self.photo_row(hashlib.sha256(data).hexdigest())
        self.assertIsNotNone(row)
        self.assertEqual(row["format"], "GIF")
        self.assertEqual(row["taken_at"], KEEPER_DATE)

        conn = pix.connect(self.db_path)
        try:
            hist = conn.execute("SELECT actor, detail FROM photo_history WHERE photo_id = ? AND event_type = 'date_changed'",
                                (row["id"],)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(hist)
        self.assertEqual(hist["actor"], "iPhone 업로드")
        self.assertIn(KEEPER_DATE, hist["detail"])

    def test_gif_without_created_header_keeps_taken_at_empty(self):
        data = gif_bytes()
        resp = self.upload(data, "asset-gif-2", "IMG_8363.GIF", created=None)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        row = self.photo_row(hashlib.sha256(data).hexdigest())
        self.assertIsNone(row["taken_at"])

    def test_gif_with_filename_date_is_not_overwritten(self):
        data = gif_bytes()
        resp = self.upload(data, "asset-gif-3", "20250301_123456_연속사진_2장.GIF", KEEPER_DATE)
        self.assertEqual(resp.status_code, 200)
        row = self.photo_row(hashlib.sha256(data).hexdigest())
        self.assertEqual(row["taken_at"], "2025-03-01T12:34:56")

    def test_non_gif_upload_keeps_existing_taken_at_behavior(self):
        data = jpeg_bytes()
        resp = self.upload(data, "asset-jpg-1", "IMG_9001.JPG", KEEPER_DATE)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        row = self.photo_row(hashlib.sha256(data).hexdigest())
        self.assertIsNone(row["taken_at"])


if __name__ == "__main__":
    unittest.main()
