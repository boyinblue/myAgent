#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📱 /api/phone/upload 고아 파일 흡수 (재시도 시 _1 방지)

앞선 업로드가 os.replace 로 파일을 확정한 직후 DB 기록 전에 서버가 재시작(502)되는 등으로
같은 자리에 고아 파일이 남았을 때, 재시도가 같은 내용이면 _1 사본을 만들지 않고 그 파일을
그대로 채택(흡수)하고 정상적으로 phone_uploads·photos·photo_files 인덱싱으로 이어지는지 봅니다.

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_upload_orphan.py -v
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
CREATED = "2026-12-26T10:00:00+09:00"
FOLDER = "Pictures/26년도/202612"


def jpeg_bytes(color=(220, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="JPEG")
    return buf.getvalue()


class PhoneUploadOrphanTest(unittest.TestCase):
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
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def upload(self, data, asset_id="asset-1", file_name="IMG_0868.JPG", created=CREATED):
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

    def folder_files(self):
        return sorted(p.name for p in (self.media / FOLDER).iterdir() if p.is_file())

    def parts(self):
        return sorted(p.name for p in (self.media / FOLDER / ".incoming").glob("*.part"))

    def db(self):
        conn = pix.connect(self.db_path)
        conn.row_factory = None
        try:
            return {
                "uploads": conn.execute("SELECT sha256, rel_path FROM phone_uploads WHERE asset_id = 'asset-1'").fetchall(),
                "photos": conn.execute("SELECT id, sha256 FROM photos").fetchall(),
                "files": conn.execute("SELECT rel_path FROM photo_files WHERE missing = 0").fetchall(),
            }
        finally:
            conn.close()

    def test_orphan_with_same_content_is_absorbed_without_suffix(self):
        data = jpeg_bytes()
        orphan = self.media / FOLDER / "IMG_0868.JPG"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(data)                       # DB 기록 없이 남은 고아 파일
        orphan_mtime = orphan.stat().st_mtime

        resp = self.upload(data)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(body["path"], f"{FOLDER}/IMG_0868.JPG")
        self.assertEqual(self.folder_files(), ["IMG_0868.JPG"])   # _1 사본을 만들지 않음
        self.assertEqual(self.parts(), [])                         # 임시 .part 정리
        self.assertEqual(orphan.stat().st_mtime, orphan_mtime)     # 기존 파일을 다시 쓰지 않음

        digest = hashlib.sha256(data).hexdigest()
        rows = self.db()
        self.assertEqual(rows["uploads"], [(digest, f"{FOLDER}/IMG_0868.JPG")])
        self.assertEqual([r[1] for r in rows["photos"]], [digest])
        self.assertEqual([r[0] for r in rows["files"]], [f"{FOLDER}/IMG_0868.JPG"])

    def test_retry_after_crash_also_absorbs_when_record_is_missing(self):
        """사진·파일 인덱스는 있으나 phone_uploads 기록만 없는 경우 — duplicate 로 받고 새 파일 없음."""
        data = jpeg_bytes((10, 120, 220))
        orphan = self.media / FOLDER / "IMG_0868.JPG"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(data)
        conn = pix.connect(self.db_path)
        conn.executescript(pix.SCHEMA)
        conn.execute("INSERT INTO media (name, last_mount_path) VALUES ('TestMedia', ?)", (str(self.media),))
        conn.execute("INSERT INTO photos (sha256, size_bytes, format) VALUES (?, ?, 'JPEG')",
                     (hashlib.sha256(data).hexdigest(), len(data)))
        conn.commit()
        conn.close()

        resp = self.upload(data)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(self.folder_files(), ["IMG_0868.JPG"])

    def test_same_name_with_different_content_still_gets_suffix(self):
        other = jpeg_bytes((30, 200, 30))
        orphan = self.media / FOLDER / "IMG_0868.JPG"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(other)

        data = jpeg_bytes()
        resp = self.upload(data)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(body["path"], f"{FOLDER}/IMG_0868_1.JPG")
        self.assertEqual(self.folder_files(), ["IMG_0868.JPG", "IMG_0868_1.JPG"])
        self.assertEqual(orphan.read_bytes(), other)               # 기존 파일은 그대로


if __name__ == "__main__":
    unittest.main()
