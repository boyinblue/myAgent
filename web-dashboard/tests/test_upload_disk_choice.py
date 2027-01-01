#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💾 사진 업로드가 여유 공간이 가장 많은 사진 매체에 저장되는지 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -p test_upload_disk_choice.py -v
"""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import office  # noqa: E402
import pc_inbox  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "disk-choice-secret-token-0123456789"
Usage = namedtuple("Usage", "total used free")
GB = 1 << 30


class UploadDiskChoiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.free = {"data1": 8 * GB, "data2": 300 * GB}
        for name in self.free:
            (self.root / name).mkdir()
        self.config = self.root / "config.json"
        self.configure()
        real = shutil.disk_usage

        def usage(path):
            for name, free in self.free.items():
                if Path(path).resolve().is_relative_to(self.root / name):
                    return Usage(500 * GB, 500 * GB - free, free)
            return real(path)

        for p in (mock.patch.object(pix, "CONFIG_PATH", self.config),
                  mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
                  mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"),
                  mock.patch.object(shutil, "disk_usage", usage),
                  mock.patch.object(photo_ai, "start_background"),
                  mock.patch.object(office, "record_handoff"),
                  mock.patch.object(phone_upload, "_lock_held", return_value=True),
                  mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN})):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()

    def configure(self, **phone):
        self.config.write_text(json.dumps({
            "photo_index": {"db": str(self.root / "p.db"), "media": [
                {"name": n, "path": str(self.root / n), "allow_root_filesystem": True} for n in ("data1", "data2")]},
            "phone_upload": phone}), encoding="utf-8")

    def upload(self, color):
        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color).save(buf, format="JPEG")
        data = buf.getvalue()
        sha = hashlib.sha256(data).hexdigest()
        resp = self.client.put("/api/phone/upload", data=data, headers={
            "Authorization": f"Bearer {TOKEN}", "X-Device-Id": "d", "X-Asset-Id": sha, "X-File-Name": f"{sha[:6]}.jpg",
            "X-Created-At": "2026-12-16T20:06:00+09:00", "X-Content-Sha256": sha})
        self.assertEqual(resp.get_json().get("status"), "saved", resp.get_json())
        return sha

    def indexed(self, sha):
        """사진 DB 에 기록된 매체 이름들"""
        conn = sqlite3.connect(self.root / "p.db")
        try:
            return [r[0] for r in conn.execute(
                "SELECT m.name FROM photos p JOIN photo_files f ON f.photo_id = p.id JOIN media m ON m.id = f.media_id "
                "WHERE p.sha256 = ? AND f.missing = 0", (sha,))]
        finally:
            conn.close()

    def on_disk(self, name):
        return len(list((self.root / name).rglob("*.jpg")))

    def test_follows_free_space_and_indexes_the_same_disk(self):
        self.assertEqual(self.indexed(self.upload((1, 2, 3))), ["data2"])
        self.free["data2"] = 1 * GB
        self.assertEqual(self.indexed(self.upload((200, 2, 3))), ["data1"])
        self.assertEqual((self.on_disk("data1"), self.on_disk("data2")), (1, 1))

    def test_index_uses_saved_disk_even_if_free_space_changes_meanwhile(self):
        real = phone_upload._index_saved

        def flip(conn, root, rel):
            self.free["data2"] = 1 * GB      # 저장과 인덱싱 사이에 순위가 바뀜
            return real(conn, root, rel)

        with mock.patch.object(phone_upload, "_index_saved", flip):
            self.assertEqual(self.indexed(self.upload((9, 90, 9))), ["data2"])

    def test_fixed_medium_wins(self):
        self.configure(medium="data1")
        self.assertEqual(self.indexed(self.upload((1, 2, 200))), ["data1"])
        self.assertEqual(so.primary_media_dir(), self.root / "data1")

    def test_missing_disk_is_skipped_and_detached_mark_kept(self):
        upload_pause.set_detached(True)
        (self.root / "data2").rmdir()
        self.assertEqual(self.indexed(self.upload((50, 50, 9))), ["data1"])
        self.assertTrue(upload_pause.is_detached())
        (self.root / "data2").mkdir()
        self.upload((60, 50, 9))
        self.assertFalse(upload_pause.is_detached())

    def test_no_disk(self):
        for name in self.free:
            (self.root / name).rmdir()
        self.assertIsNone(phone_upload._root()[0])
        self.assertIsNone(pc_inbox._inbox()[0])

    def test_status_and_inbox_show_the_same_choice(self):
        self.assertEqual(so.primary_media_dir(), self.root / "data2")
        self.assertEqual(pc_inbox._inbox()[0], self.root / "data2" / "받은파일")


if __name__ == "__main__":
    unittest.main()
