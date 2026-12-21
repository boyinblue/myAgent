#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⏸ 사진 업로드 일시 중지 — 아이폰 업로드 · USB 복사 · 디스크 분리 회귀 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -p test_upload_pause.py -v
"""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disks  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "test-token-0123456789"


class UploadPauseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {"db": str(self.root / "photo_index.db"),
                            "media": [{"name": "SSD", "path": str(self.media), "allow_root_filesystem": True}]},
            "phone_upload": {"dir": "iPhone", "medium": "SSD"},
        }), encoding="utf-8")
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(phone_upload, "_after_upload_saved"),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(iphone_usb, "_is_running", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.admin(True)

    def admin(self, on):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = on

    def pause(self, paused):
        return self.client.post("/api/uploads/pause", json={"paused": paused})

    def upload(self, data=b"photo", asset="a1"):
        return self.client.put("/api/phone/upload", data=data, content_type="application/octet-stream", headers={
            "Authorization": f"Bearer {TOKEN}", "X-Device-Id": "d1", "X-Device-Name": "iPhone", "X-Asset-Id": asset,
            "X-File-Name": f"{asset}.jpg", "X-Content-Sha256": hashlib.sha256(data).hexdigest()})

    def files(self):
        return [p for p in self.media.rglob("*") if p.is_file()]

    def assert_retryable(self, resp):
        """앱은 error 없는 503 만 스스로 다시 시도합니다 (Uploader.swift finished)."""
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("error", resp.get_json())
        self.assertEqual(resp.get_json()["status"], "paused")

    def detach(self, **control):
        with mock.patch.object(disks, "control", **control) as ctl, \
                mock.patch.object(disks, "state", return_value=("off", {})):
            return self.client.post("/api/disks", json={"name": "SSD", "action": "detach"}), ctl

    def test_pause_blocks_and_resume_accepts(self):
        self.assertTrue(self.pause(True).get_json()["uploads"]["paused"])
        self.assert_retryable(self.upload())
        self.assertEqual(self.files(), [])
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)
        self.assertFalse(self.pause(False).get_json()["uploads"]["paused"])
        self.assertEqual(self.upload().get_json()["status"], "saved")
        self.assertEqual(len(self.files()), 1)

    def test_ping_tells_paused(self):
        self.pause(True)
        data = self.client.get("/api/phone/ping", headers={"Authorization": f"Bearer {TOKEN}"}).get_json()
        self.assertFalse(data["storage_ready"])
        self.assertIn("일시 중지", data["storage_error"])

    def test_pause_needs_admin_and_boolean(self):
        self.assertEqual(self.client.post("/api/uploads/pause", json={"paused": "yes"}).status_code, 400)
        self.admin(False)
        resp = self.pause(True)
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (403, "admin_required"))
        self.assertFalse(upload_pause.blocked())

    def test_wrong_token_is_still_rejected_while_paused(self):
        self.pause(True)
        self.assertEqual(self.client.put("/api/phone/upload", data=b"x").status_code, 401)

    def test_usb_copy_waits_until_resumed(self):
        probe = {"available": True, "devices": [{"udid": "usb-pause-test"}]}
        reg = {"config": {"enabled": True, "auto_sync_default": True}, "devices": {}}
        self.pause(True)
        self.assertEqual(iphone_usb.start_sync()["code"], "upload_paused")
        with mock.patch.object(iphone_usb, "_missing_tools", return_value=[]), \
                mock.patch.object(iphone_usb, "_probe_connected", return_value=probe), \
                mock.patch.object(iphone_usb, "_registry", return_value=reg), \
                mock.patch.object(iphone_usb, "start_sync", return_value={"started": True}) as start:
            self.addCleanup(iphone_usb._auto_synced_udids.pop, "usb-pause-test", None)
            self.assertEqual(iphone_usb.run_auto_sync_tick()["reason"], "upload_paused")
            start.assert_not_called()
            self.pause(False)
            self.assertEqual(iphone_usb.run_auto_sync_tick()["started"], ["usb-pause-test"])

    def test_detach_refused_while_receiving(self):
        token = phone_upload._begin_upload("big.mov", 10)
        self.addCleanup(phone_upload._end_upload, token)
        resp, ctl = self.detach()
        self.assertEqual(resp.status_code, 409)
        self.assertIn("사진 업로드 1개", resp.get_json()["error"])
        ctl.assert_not_called()
        self.assertFalse(upload_pause.blocked() or upload_pause.is_detached())

    def test_new_uploads_are_blocked_during_detach(self):
        seen = []
        resp, _ = self.detach(side_effect=lambda *a: seen.append(upload_pause.blocked()))
        self.assertEqual((resp.status_code, seen), (200, [True]))
        self.assertFalse(upload_pause.blocked())

    def test_failed_detach_leaves_uploads_on(self):
        resp, _ = self.detach(side_effect=disks.DiskError("사용 중"))
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(upload_pause.blocked() or upload_pause.is_detached())

    def test_detached_disk_is_retryable_and_recovers_by_itself(self):
        self.detach()
        with mock.patch.object(phone_upload, "_root", return_value=(None, "SSD: 없음")):
            self.assert_retryable(self.upload())
        self.assertEqual(self.upload().get_json()["status"], "saved")   # 다시 꽂거나 재부팅한 뒤
        self.assertFalse(upload_pause.is_detached())
        with mock.patch.object(phone_upload, "_root", return_value=(None, "SSD: 없음")):
            self.assertIn("error", self.upload(asset="a2").get_json())   # 일부러 뺀 것이 아니면 오류로 알림

    def test_office_reports_uploads(self):
        self.pause(True)
        with mock.patch.object(office, "_storage", return_value=[]):
            data = self.client.get("/api/office?fresh=1").get_json()["uploads"]
        self.assertEqual((data["paused"], data["receiving"], data["usb_running"]), (True, 0, False))


if __name__ == "__main__":
    unittest.main()
