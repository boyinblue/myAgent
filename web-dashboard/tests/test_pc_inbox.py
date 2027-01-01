#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📥 받은 파일함(/api/phone/file) 테스트 — 폴더 구조 유지·중복·덮어쓰기 방지·경로 탈출 차단·인증

실행: python3 -m unittest discover -s web-dashboard/tests -p test_pc_inbox.py -v
"""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import pc_inbox  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "pc-inbox-secret-token-0123456789"


class PcInboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        config = self.root / "config.json"
        config.write_text(json.dumps({"photo_index": {
            "db": str(self.root / "photo_index.db"),
            "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
        }}), encoding="utf-8")
        for p in (mock.patch.object(pix, "CONFIG_PATH", config),
                  mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
                  mock.patch.object(pc_inbox, "MIN_FREE_BYTES", 0),
                  mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN})):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        self.inbox = self.media / "받은파일"

    def headers(self, path, data, token=TOKEN, **extra):
        return {"Authorization": f"Bearer {token}", "X-File-Path": quote(path), "X-File-Size": str(len(data)),
                "X-Content-Sha256": hashlib.sha256(data).hexdigest(), **extra}

    def put(self, path, data, **kw):
        return self.client.put("/api/phone/file", data=data, headers=self.headers(path, data, **kw))

    def files(self):
        return sorted(p.relative_to(self.inbox).as_posix() for p in self.inbox.rglob("*") if p.is_file())

    def test_keeps_folder_structure_and_time(self):
        data = "내용".encode()
        resp = self.put("작업/하위 폴더/메모.txt", data, **{"X-Modified-At": "2020-01-02T03:04:05+09:00"})
        self.assertEqual(resp.get_json()["status"], "saved", resp.get_json())
        self.assertEqual(resp.get_json()["path"], "받은파일/작업/하위 폴더/메모.txt")
        saved = self.inbox / "작업" / "하위 폴더" / "메모.txt"
        self.assertEqual(saved.read_bytes(), data)
        self.assertEqual(int(saved.stat().st_mtime), 1577901845)

    def test_same_content_is_duplicate_and_other_content_is_not_overwritten(self):
        self.put("a.tar.gz", b"one")
        self.assertEqual(self.put("a.tar.gz", b"one").get_json()["status"], "duplicate")
        self.assertEqual(self.put("a.tar.gz", b"two").get_json()["status"], "saved")
        self.assertEqual(self.put("a.tar.gz", b"two").get_json()["status"], "duplicate")
        self.assertEqual(self.files(), ["a.tar.gz", "a.tar_1.gz"])
        self.assertEqual((self.inbox / "a.tar.gz").read_bytes(), b"one")

    def test_check_before_sending(self):
        check = lambda data: self.client.get(   # noqa: E731
            "/api/phone/file", headers=self.headers("d/a.txt", data)).get_json()["exists"]
        self.assertFalse(check(b"x"))
        self.put("d/a.txt", b"x")
        self.assertTrue(check(b"x"))
        self.assertFalse(check(b"y"))

    def test_empty_file(self):
        self.assertEqual(self.put("empty.txt", b"").get_json()["status"], "saved")
        self.assertEqual(self.files(), ["empty.txt"])

    def test_rejects_paths_outside_inbox(self):
        for bad in ("../x", "a/../../x", "/etc/x", "a//x", "C:/x", "..\\x", "", ".", "a/. ./x"):
            self.assertEqual(self.put(bad, b"x").status_code, 400, bad)
        self.assertEqual([p for p in self.root.rglob("x")], [])

    def test_symlink_cannot_escape(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.inbox.mkdir()
        try:
            (self.inbox / "link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("심볼릭 링크를 만들 수 없는 환경")
        self.assertEqual(self.put("link/x", b"x").status_code, 400)
        self.assertEqual(list(outside.iterdir()), [])

    def test_long_korean_name_fits_filesystem(self):
        resp = self.put("가" * 200 + ".txt", b"x")
        self.assertEqual(resp.get_json()["status"], "saved", resp.get_json())
        name = self.files()[0]
        self.assertTrue(name.endswith(".txt") and len(name.encode()) <= 240)

    def test_corrupt_upload_leaves_nothing(self):
        resp = self.put("a.txt", b"x", **{"X-Content-Sha256": "0" * 64})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.files(), [])

    def test_auth_pause_and_space(self):
        self.assertEqual(self.put("a.txt", b"x", token="wrong").status_code, 401)
        with mock.patch.object(pc_inbox, "MIN_FREE_BYTES", 1 << 60):
            self.assertEqual(self.put("a.txt", b"x").status_code, 507)
        upload_pause.set_paused(True)
        resp = self.put("a.txt", b"x")
        self.assertEqual((resp.status_code, resp.get_json()["status"]), (503, "paused"))
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

    def test_ping_lists_media_extensions(self):
        data = self.client.get("/api/phone/ping", headers={"Authorization": f"Bearer {TOKEN}"}).get_json()
        self.assertIn(".heic", data["media_extensions"])
        self.assertNotIn(".pdf", data["media_extensions"])


if __name__ == "__main__":
    unittest.main()
