#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💾 디스크 안전 분리 — drain(대기) → 자동 분리 · 취소 · 타임아웃 회귀 테스트

- tools/disk_detach.py: 상태 파일(.runtime/disk_detach.json) 원자적 저장/읽기, active/state/start/
  update/request_cancel/clear, CLI `active`(exit 0/1)·`state`.
- web-dashboard/office.py: POST /api/disks {action: detach} → 202 Accepted + draining, blocker 가 0이면
  unmounting 후 disks.control("detach") 자동 실행 · upload_pause.set_detached(True) · detached.
  blocker 가 남아 있으면 대기(같은 디스크 재요청은 중복 시작 안 함) · 취소 즉시 해제 · 타임아웃 failed ·
  DiskError("사용 중") 재시도 · 시작 시 resume(draining/unmounting) · on 성공 시 clear ·
  /api/office storage.detach · 직원 수동 호출·자동 출근 워처 차단 · blocker 확장.
- 백업 디스크(Backup · MyPassport): 같은 API 로 켜기·분리. 백업 디스크 분리는 upload_pause.detached 를 켜지 않고
  사진 업로드도 막지 않음(disk_detach.blocks_uploads) · blocker 는 SD카드 백업만 · SIGTERM 정지 요청은 disk_backup 만.
- disks.usage: 절전 디스크(MyPassport)는 새 마운트(mount_id 변경) 때만 한 번 재고, 켜져 있는 동안 다시 재지 않음.
- upload_pause: drain 중 blocked() True, status()["detaching"], 수동 paused 와 분리 유지.
- 백그라운드 직원 drain: photo_ai·photo_stt·photo_index(scan_medium 중단 시 missing 미기록,
  transcode/thumbs/codes), faces, disk_backup, drive_backup, storage_overflow, mail_collector, 셸 스크립트.
- office.js: draining/unmounting 표시 + 취소 버튼 · failed 안내 · 빠른 폴링.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_disk_detach.py' -v
"""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
CRAWLER_DIR = WEB_DASHBOARD_DIR.parent / "content-crawler"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR, CRAWLER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from PIL import Image  # noqa: E402

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout, assert_login_required  # noqa: E402
import disk_backup  # noqa: E402
import disk_detach  # noqa: E402
import disks  # noqa: E402
import drive_backup  # noqa: E402
import faces  # noqa: E402
import mail_collector  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

REPO_DIR = WEB_DASHBOARD_DIR.parent


class DiskDetachStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json")
        p.start()
        self.addCleanup(p.stop)
        disk_detach.clear()
        self.addCleanup(disk_detach.clear)

    def test_state_cycle_and_active_semantics(self):
        self.assertEqual(disk_detach.state()["state"], "idle")
        self.assertFalse(disk_detach.active())
        self.assertFalse(disk_detach.should_stop())
        st = disk_detach.start("SSD", timeout_seconds=30)
        self.assertEqual((st["state"], st["disk"], st["timeout_seconds"]), ("draining", "SSD", 30))
        self.assertTrue(st["started_at"] and st["updated_at"])
        self.assertTrue(disk_detach.active())
        self.assertTrue(disk_detach.should_stop())
        disk_detach.update(blockers=["사진 스캔", "WSL Toshiba 백업"])
        self.assertEqual(disk_detach.state()["blockers"], ["사진 스캔", "WSL Toshiba 백업"])
        self.assertTrue(disk_detach.request_cancel())
        self.assertTrue(disk_detach.cancel_requested())
        disk_detach.update(state="unmounting", blockers=[])
        self.assertTrue(disk_detach.active())
        disk_detach.update(state="detached")
        self.assertFalse(disk_detach.active())   # detached 는 drain 활성이 아닙니다
        disk_detach.clear()
        self.assertEqual(disk_detach.state()["state"], "idle")
        self.assertFalse(disk_detach.active())
        # 활성이 아닐 때 cancel 요청은 False
        self.assertFalse(disk_detach.request_cancel())

    def test_broken_or_unknown_file_is_idle(self):
        disk_detach.STORE_FILE.write_text("{", encoding="utf-8")
        self.assertEqual(disk_detach.state()["state"], "idle")
        disk_detach.STORE_FILE.write_text('{"state": "weird"}', encoding="utf-8")
        self.assertFalse(disk_detach.active())

    def test_default_timeout_env(self):
        with mock.patch.dict(os.environ, {"MYAGENT_DETACH_TIMEOUT_SECONDS": "45"}):
            self.assertEqual(disk_detach.default_timeout_seconds(), 45)
        with mock.patch.dict(os.environ, {"MYAGENT_DETACH_TIMEOUT_SECONDS": "bad"}):
            self.assertEqual(disk_detach.default_timeout_seconds(), disk_detach.DEFAULT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MYAGENT_DETACH_TIMEOUT_SECONDS", None)
            self.assertEqual(disk_detach.default_timeout_seconds(), 120)

    def test_cli_active_exit_codes_and_state_json(self):
        env = {**os.environ, "MYAGENT_DISK_DETACH_FILE": str(disk_detach.STORE_FILE)}
        cmd = [sys.executable, str(TOOLS_DIR / "disk_detach.py"), "active"]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        disk_detach.start("SSD", timeout_seconds=60)
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        r = subprocess.run([sys.executable, str(TOOLS_DIR / "disk_detach.py"), "state"],
                           env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["state"], "draining")


class DiskDetachApiBase(unittest.TestCase):
    EXTRA_PHOTO_INDEX = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {"db": str(self.root / "photo_index.db"),
                            "media": [{"name": "SSD", "path": str(self.media), "allow_root_filesystem": True}],
                            **self.EXTRA_PHOTO_INDEX},
        }), encoding="utf-8")
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(disks, "CONFIG_PATH", config),
            mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json"),
            mock.patch.object(office, "DETACH_POLL_SECONDS", 0.01),
            mock.patch.dict(os.environ, {"MYAGENT_DETACH_TIMEOUT_SECONDS": "5", "DASHBOARD_LOCAL_MODE": "1"}),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(office.faces, "get_scan_state", return_value={"running": False}),
            mock.patch.object(office.storage_overflow, "is_running", return_value=False),
            mock.patch.object(office.iphone_usb, "_is_running", return_value=False),
            mock.patch.object(office, "_unit_active", return_value=False),
            mock.patch.object(phone_upload, "upload_activity", return_value={"in_flight": 0, "current": None}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(disk_detach.clear)
        self.addCleanup(office.wait_detach_idle, 3.0)
        self.addCleanup(upload_pause.set_detached, False)
        disk_detach.clear()
        upload_pause.set_detached(False)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.admin(True)

    def admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def patch_disks(self, control_side_effect=None, state=("on", {"auto": False})):
        p_ctl = mock.patch.object(disks, "control",
                                  side_effect=control_side_effect if control_side_effect else (lambda *a, **k: None))
        ctl = p_ctl.start()
        self.addCleanup(p_ctl.stop)
        p_st = mock.patch.object(disks, "state", return_value=state)
        p_st.start()
        self.addCleanup(p_st.stop)
        self.addCleanup(office.wait_detach_idle, 3.0)
        return ctl

    def wait_state(self, wanted, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline and disk_detach.state()["state"] not in wanted:
            time.sleep(0.01)
        return disk_detach.state()


class DiskDetachApiTest(DiskDetachApiBase):
    def test_detach_202_drain_then_auto_detach(self):
        blockers = {"value": ["사진 스캔"]}
        ctl = self.patch_disks()
        with mock.patch.object(office, "_disk_blockers", side_effect=lambda m, a: list(blockers["value"])):
            resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:300])
            data = resp.get_json()
            self.assertTrue(data["accepted"])
            self.assertEqual(data["detach"]["state"], "draining")
            self.assertIn("사진 스캔", data["detach"]["blockers"])
            self.assertTrue(disk_detach.active())
            self.assertTrue(upload_pause.blocked())
            ctl.assert_not_called()
            blockers["value"] = []
            st = self.wait_state({"detached"})
        self.assertEqual(st["state"], "detached")
        ctl.assert_called_once()
        self.assertTrue(upload_pause.is_detached())
        self.assertFalse(upload_pause.blocked())

    def test_duplicate_detach_returns_current_state_without_restart(self):
        blockers = {"value": ["사진 스캔"]}
        ctl = self.patch_disks()
        with mock.patch.object(office, "_disk_blockers", side_effect=lambda m, a: list(blockers["value"])):
            first = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            self.assertEqual(first.status_code, 202)
            started = disk_detach.state()["started_at"]
            time.sleep(0.03)
            second = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            self.assertEqual(second.status_code, 202)
            self.assertEqual(disk_detach.state()["started_at"], started)
            self.assertEqual(second.get_json()["detach"]["state"], "draining")
            ctl.assert_not_called()
            blockers["value"] = []
            self.assertEqual(self.wait_state({"detached"})["state"], "detached")
        self.assertEqual(ctl.call_count, 1)

    def test_cancel_route_auth_and_immediate_release(self):
        logout(self.client)
        assert_login_required(self, self.call("post", "/api/disks/detach/cancel", json={}))
        login_viewer(self.client)
        self.admin(False)
        resp = self.call("post", "/api/disks/detach/cancel", json={})
        self.assertEqual((resp.status_code, resp.get_json().get("code")), (403, "admin_required"))
        self.admin(True)
        blockers = {"value": ["사진 스캔"]}
        ctl = self.patch_disks()
        with mock.patch.object(office, "_disk_blockers", side_effect=lambda m, a: list(blockers["value"])):
            self.assertEqual(self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"}).status_code, 202)
            self.assertTrue(disk_detach.active())
            cancel = self.call("post", "/api/disks/detach/cancel", json={})
            self.assertEqual(cancel.status_code, 200)
            self.assertTrue(cancel.get_json()["cancelled"])
            self.assertFalse(disk_detach.active())
            self.assertEqual(disk_detach.state()["state"], "idle")
            self.assertFalse(upload_pause.blocked())
            ctl.assert_not_called()

    def test_timeout_marks_failed_and_releases_drain(self):
        blockers = {"value": ["WSL Toshiba 백업"]}
        ctl = self.patch_disks()
        with mock.patch.dict(os.environ, {"MYAGENT_DETACH_TIMEOUT_SECONDS": "0.15"}), \
                mock.patch.object(office, "_disk_blockers", side_effect=lambda m, a: list(blockers["value"])):
            resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            self.assertEqual(resp.status_code, 202)
            st = self.wait_state({"failed"})
        self.assertEqual(st["state"], "failed")
        self.assertFalse(disk_detach.active())
        self.assertFalse(upload_pause.blocked())
        self.assertIn("WSL Toshiba 백업", st["blockers"])
        self.assertIn("초 안에 분리하지 못했습니다", st["error"])
        ctl.assert_not_called()

    def test_disk_error_retries_until_success(self):
        calls = []

        def control(*args, **kw):
            calls.append(args)
            if len(calls) == 1:
                raise disks.DiskError("사용 중이라 끌 수 없습니다: python")

        self.patch_disks(control_side_effect=control)
        resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
        self.assertEqual(resp.status_code, 202)
        st = self.wait_state({"detached"})
        self.assertEqual(st["state"], "detached")
        self.assertEqual(len(calls), 2)
        self.assertTrue(upload_pause.is_detached())

    def test_on_and_sleep_blocked_while_draining_and_on_clears_state(self):
        blockers = {"value": ["사진 스캔"]}
        ctl = self.patch_disks()
        with mock.patch.object(office, "_disk_blockers", side_effect=lambda m, a: list(blockers["value"])):
            self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "on"})
            self.assertEqual(resp.status_code, 409)
            self.call("post", "/api/disks/detach/cancel", json={})
            blockers["value"] = []
            # detached 상태로 만들어 둔 뒤 on 이 상태를 지우는지 확인
            disk_detach.start("SSD", timeout_seconds=60)
            disk_detach.update(state="detached")
            upload_pause.set_detached(True)
            ctl.reset_mock()
            resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "on"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        ctl.assert_called_once()
        self.assertEqual(disk_detach.state()["state"], "idle")
        self.assertFalse(upload_pause.is_detached())

    def test_resume_marks_detached_when_disk_already_off(self):
        disk_detach.start("SSD", timeout_seconds=60)
        with mock.patch.object(office.disks, "state", return_value=("off", {"auto": False})):
            self.assertEqual(office.resume_disk_detach(), "detached")
        self.assertEqual(disk_detach.state()["state"], "detached")
        self.assertFalse(disk_detach.active())
        self.assertTrue(upload_pause.is_detached())

    def test_resume_restarts_coordinator_when_on(self):
        disk_detach.start("SSD", timeout_seconds=60)
        disk_detach.update(state="unmounting")
        ctl = self.patch_disks()
        with mock.patch.object(office, "_disk_blockers", return_value=[]):
            office.resume_disk_detach()
            st = self.wait_state({"detached"})
        self.assertEqual(st["state"], "detached")
        ctl.assert_called_once()

    def test_office_storage_attaches_detach_view(self):
        disk_detach.start("SSD", timeout_seconds=60)
        disk_detach.update(blockers=["사진 스캔"])
        storage = [
            {"name": "SSD", "label": "Data", "role": "data", "path": str(self.media), "connected": True,
             "state": "on", "total": 100, "used": 10, "free": 90},
            {"name": "MyPassport", "label": "MyPassport", "role": "backup", "path": "/mnt/mypassport",
             "configured": False, "connected": False, "state": "unset"},
        ]
        with mock.patch.object(office, "_storage", return_value=storage):
            resp = self.call("get", "/api/office?fresh=1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()["storage"]
        self.assertEqual(data[0]["detach"]["state"], "draining")
        self.assertEqual(data[0]["detach"]["blockers"], ["사진 스캔"])
        self.assertIn("remaining_seconds", data[0]["detach"])
        # 다른 디스크(백업 디스크 포함)의 분리 상태는 idle 로 붙어 화면에 취소 버튼이 뜨지 않습니다
        self.assertEqual(data[1]["detach"]["state"], "idle")
        self.assertEqual(data[1]["detach"]["disk"], "SSD")

    def test_office_call_and_auto_dispatch_blocked_while_draining(self):
        disk_detach.start("SSD", timeout_seconds=60)
        resp = self.call("post", "/api/office/call", json={"key": "pixel"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "disk_detaching")
        tick = office.run_auto_dispatch_tick()
        self.assertIsNone(tick["dispatched"])
        for key in ("face", "scribe", "pixel"):
            self.assertEqual(tick[key]["reason"], "disk_detaching")
        with mock.patch.object(office, "pixel_auto_enabled", return_value=True), \
                mock.patch.object(office, "scribe_auto_enabled", return_value=True), \
                mock.patch.object(office.faces, "auto_scan_enabled", return_value=True):
            for fn in (office._auto_dispatch_face, office._auto_dispatch_scribe, office._auto_dispatch_pixel):
                self.assertEqual(fn()["reason"], "disk_detaching")

    def test_draining_stops_running_backups_with_systemctl_sigterm(self):
        ctl = self.patch_disks()
        commands = []
        locks = {disk_backup.LOCK, drive_backup.LOCK, office.WSL_TOSHIBA_LOCK}

        def fake_run(cmd, **kw):
            commands.append(list(cmd))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(office, "_disk_blockers",
                               return_value=["SD카드 백업", "Drive 백업", "WSL Toshiba 백업"]), \
                mock.patch.object(office, "_is_locked", side_effect=lambda path, fallback=None: path in locks), \
                mock.patch.object(office, "_wsl_toshiba_running", return_value=True), \
                mock.patch.object(office, "subprocess") as sp:
            sp.run.side_effect = fake_run
            resp = self.call("post", "/api/disks", json={"name": "SSD", "action": "detach"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:300])
            deadline = time.time() + 3.0
            while time.time() < deadline and len([c for c in commands if "stop" in c]) < 5:
                time.sleep(0.01)
            self.call("post", "/api/disks/detach/cancel", json={})
        stops = [c for c in commands if "stop" in c]
        for unit in ("myagent-disk-backup.service", "myagent-drive-backup.service", "wsl-toshiba-backup.service"):
            self.assertIn(["systemctl", "--user", "stop", "--no-block", unit], stops)
        for c in stops:
            self.assertIn("--no-block", c)
            self.assertNotIn("-9", c)
            self.assertNotIn("kill", c)
        ctl.assert_not_called()

    def test_disk_blockers_include_new_workers(self):
        m = pix.load_config()["media"][0]
        with mock.patch.object(office, "_is_locked", return_value=True), \
                mock.patch.object(office, "_face_scan_running", return_value=True), \
                mock.patch.object(office, "_storage_overflow_running", return_value=True):
            names = office._disk_blockers(m, "detach")
        for wanted in ("사진 스캔", "AI 사진 분석", "동영상 음성 인식", "동영상 변환", "SD카드 백업",
                       "Drive 백업", "크롤러", "WSL Toshiba 백업", "얼굴 스캔", "저장공간 정리"):
            self.assertIn(wanted, names)
        self.assertEqual(office._disk_blockers(m, "on"), [])

    def test_cloud_staff_includes_wsl_toshiba_pc_backup(self):
        # ☁️ Cloud 담당 업무 — PC 외장하드(Toshiba) 백업(wsl_toshiba_backup)이 잠금으로 잡혀 있으면 Cloud 가 작업 중
        def only_wsl(path, *a, **k):
            return path == office.WSL_TOSHIBA_LOCK

        with mock.patch.object(office, "_is_locked", side_effect=only_wsl), \
                mock.patch.object(office.drive_backup, "read_json", return_value={}), \
                mock.patch.object(office.disk_backup, "read_status", return_value={}), \
                mock.patch.object(office.disks, "load_backup_config", return_value={"path": ""}), \
                mock.patch.object(office.disks, "load_backup2_config", return_value={"path": ""}):
            busy, last, detail = office._cloud(None)
            view = office._disk_backup_view()
        self.assertTrue(busy)
        self.assertIn("PC 외장하드 백업 중", detail)
        self.assertEqual(view["pc_backup"]["label"], "PC 외장하드 백업")
        self.assertEqual(view["pc_backup"]["service"], "wsl_toshiba_backup")
        self.assertTrue(view["pc_backup"]["running"])


class BackupDiskDetachApiTest(DiskDetachApiBase):
    """Backup(/mnt/data) · MyPassport(/mnt/mypassport) 백업 디스크의 켜기·분리 (Data 사진 매체와 같은 API)."""

    EXTRA_PHOTO_INDEX = {
        "backup": {"label": "Backup", "path": "/mnt/data", "fs_uuid": "backup-uuid"},
        "backup2": {"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "mypassport-uuid"},
    }

    def test_disk_by_name_resolves_data_and_backup_disks(self):
        self.assertEqual(office._disk_by_name("SSD")["path"], str(self.media))
        self.assertFalse(office._is_backup_disk(office._disk_by_name("SSD")))
        for name, path in (("Backup", "/mnt/data"), ("MyPassport", "/mnt/mypassport")):
            m = office._disk_by_name(name)
            self.assertEqual((m["name"], m["path"]), (name, path))
            self.assertTrue(office._is_backup_disk(m))
        self.assertIsNone(office._disk_by_name("없는디스크"))
        self.assertIsNone(office._disk_by_name(""))

    def test_backup_disk_blockers_only_include_disk_backup(self):
        m = office._disk_by_name("MyPassport")
        with mock.patch.object(office, "_is_locked", return_value=True):
            self.assertEqual(office._disk_blockers(m, "detach"), ["SD카드 백업"])
        self.assertEqual(office._disk_blockers(m, "on"), [])

    def test_backup_detach_does_not_pause_uploads_or_set_detached(self):
        ctl = self.patch_disks(state=("on", {"auto": True}))
        with mock.patch.object(office, "_disk_blockers", return_value=[]):
            resp = self.call("post", "/api/disks", json={"name": "Backup", "action": "detach"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:300])
            data = resp.get_json()
            self.assertTrue(data["accepted"])
            self.assertEqual(data["detach"]["state"], "draining")
            self.assertEqual(data["detach"]["kind"], "backup")
            self.assertFalse(upload_pause.blocked())      # 백업 디스크 분리 중에도 사진 업로드는 막지 않습니다
            st = self.wait_state({"detached"})
        self.assertEqual((st["state"], st["disk"], st["kind"]), ("detached", "Backup", "backup"))
        ctl.assert_called_once()
        self.assertEqual((ctl.call_args.args[0]["name"], ctl.call_args.args[1]), ("Backup", "detach"))
        self.assertFalse(upload_pause.is_detached())   # Data 디스크 분리 표시를 켜면 안 됩니다
        self.assertFalse(upload_pause.blocked())

    def test_mypassport_detach_waits_for_disk_backup_and_stops_only_it(self):
        locked = {disk_backup.LOCK}
        ctl = self.patch_disks(state=("on", {"auto": True}))
        commands = []

        def fake_run(cmd, **kw):
            commands.append(list(cmd))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(office, "_is_locked", side_effect=lambda path, fallback=None: path in locked), \
                mock.patch.object(office, "subprocess") as sp:
            sp.run.side_effect = fake_run
            resp = self.call("post", "/api/disks", json={"name": "MyPassport", "action": "detach"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:300])
            data = resp.get_json()
            self.assertEqual(data["detach"]["state"], "draining")
            self.assertIn("SD카드 백업", data["detach"]["blockers"])
            self.assertTrue(disk_detach.active())
            self.assertFalse(upload_pause.blocked())       # 사진 업로드는 막지 않습니다
            deadline = time.time() + 3.0
            while time.time() < deadline and not [c for c in commands if "stop" in c]:
                time.sleep(0.01)
            stops = [c for c in commands if "stop" in c]
            self.assertIn(["systemctl", "--user", "stop", "--no-block", "myagent-disk-backup.service"], stops)
            self.assertNotIn(["systemctl", "--user", "stop", "--no-block", "myagent-drive-backup.service"], stops)
            for c in stops:
                self.assertNotIn("-9", c)
                self.assertNotIn("kill", c)
            ctl.assert_not_called()
            locked.clear()
            st = self.wait_state({"detached"})
        self.assertEqual((st["state"], st["disk"], st["kind"]), ("detached", "MyPassport", "backup"))
        ctl.assert_called_once()
        self.assertEqual((ctl.call_args.args[0]["name"], ctl.call_args.args[1]), ("MyPassport", "detach"))
        self.assertFalse(upload_pause.is_detached())

    def test_backup_and_mypassport_on_calls_helper(self):
        for name in ("Backup", "MyPassport"):
            ctl = self.patch_disks(state=("off", {"auto": True}))
            resp = self.call("post", "/api/disks", json={"name": name, "action": "on"})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            ctl.assert_called_once()
            self.assertEqual((ctl.call_args.args[0]["name"], ctl.call_args.args[1]), (name, "on"))

    def test_on_backup_disk_keeps_data_detached_flag_and_other_detach_state(self):
        upload_pause.set_detached(True)            # Data(SSD) 디스크가 분리된 상태
        disk_detach.start("SSD", kind="data", timeout_seconds=60)
        disk_detach.update(state="detached")
        self.patch_disks(state=("on", {"auto": True}))
        resp = self.call("post", "/api/disks", json={"name": "Backup", "action": "on"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertTrue(upload_pause.is_detached())   # 백업 디스크 켜기는 Data 분리 표시를 건드리지 않습니다
        self.assertEqual(disk_detach.state()["state"], "detached")
        self.assertEqual(disk_detach.state()["disk"], "SSD")

    def test_on_same_backup_disk_clears_its_detach_state(self):
        disk_detach.start("MyPassport", kind="backup", timeout_seconds=60)
        disk_detach.update(state="detached")
        upload_pause.set_detached(False)
        self.patch_disks(state=("off", {"auto": True}))
        resp = self.call("post", "/api/disks", json={"name": "MyPassport", "action": "on"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(disk_detach.state()["state"], "idle")

    def test_resume_finds_backup_disk_by_name(self):
        disk_detach.start("Backup", kind="backup", timeout_seconds=60)
        with mock.patch.object(office.disks, "state", return_value=("off", {"auto": True})):
            self.assertEqual(office.resume_disk_detach(), "detached")
        self.assertEqual((disk_detach.state()["state"], disk_detach.state()["disk"]), ("detached", "Backup"))
        self.assertFalse(upload_pause.is_detached())
        self.assertEqual(office._detach_view()["state"], "detached")

    def test_sleep_error_from_helper_is_reported(self):
        p = mock.patch.object(disks, "control",
                              side_effect=disks.DiskError("이 디스크는 sleep 을 쓰지 않습니다"))
        p.start()
        self.addCleanup(p.stop)
        resp = self.call("post", "/api/disks", json={"name": "Backup", "action": "sleep"})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("sleep", resp.get_json()["error"])

    def test_office_storage_attaches_detach_view_to_backup_disk_too(self):
        disk_detach.start("MyPassport", kind="backup", timeout_seconds=60)
        disk_detach.update(blockers=["SD카드 백업"])
        storage = [
            {"name": "SSD", "label": "Data", "role": "data", "connected": True, "state": "on"},
            {"name": "MyPassport", "label": "MyPassport", "role": "backup", "configured": True,
             "connected": True, "state": "on"},
        ]
        with mock.patch.object(office, "_storage", return_value=storage):
            data = self.call("get", "/api/office?fresh=1").get_json()["storage"]
        self.assertEqual(data[0]["detach"]["state"], "idle")
        self.assertEqual(data[1]["detach"]["state"], "draining")
        self.assertEqual(data[1]["detach"]["blockers"], ["SD카드 백업"])


class DiskUsageSleepTest(unittest.TestCase):
    """MyPassport(절전 HDD)를 깨우지 않기 — off/standby 에서는 경로를 건드리지 않고, 켜져 있어도 주기적으로 다시 재지 않습니다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = mock.patch.object(disks, "USAGE_CACHE", self.root / "disk_usage.json")
        p.start()
        self.addCleanup(p.stop)
        self.m = {"name": "MyPassport", "path": str(self.root / "mypassport"), "fs_uuid": "mp-uuid"}

    def test_auto_disk_off_and_standby_never_touch_mount_path(self):
        touch = mock.Mock(side_effect=AssertionError("절전 중인 디스크를 깨우면 안 됩니다"))
        with mock.patch.object(disks.shutil, "disk_usage", touch):
            for state, auto in (("standby", True), ("off", False), ("absent", True)):
                with mock.patch.object(disks, "state", return_value=(state, {"auto": auto, "mount_id": None})):
                    self.assertIsNone(disks.usage(self.m), state)
        touch.assert_not_called()

    def test_auto_disk_measures_once_on_new_mount_and_never_refreshes_while_mounted(self):
        from collections import namedtuple
        Usage = namedtuple("Usage", "total used free")
        measure = mock.Mock(return_value=Usage(100, 40, 60))
        with mock.patch.object(disks.shutil, "disk_usage", measure), \
                mock.patch.object(disks, "state", return_value=("on", {"auto": True, "mount_id": "101"})):
            first = disks.usage(self.m)
            self.assertEqual(first, {"total": 100, "used": 40, "free": 60})
            # 저장 시각을 아무리 오래 전으로 돌려도 켜져 있는 동안에는 다시 재지 않습니다 (유휴 시간을 건드리지 않음)
            data = json.loads(disks.USAGE_CACHE.read_text(encoding="utf-8"))
            data["MyPassport"]["at"] = 0
            disks.USAGE_CACHE.write_text(json.dumps(data), encoding="utf-8")
            for _ in range(3):
                self.assertEqual(disks.usage(self.m), first)
            self.assertEqual(measure.call_count, 1)
        # 새로 마운트되면(mount_id 변경) 그때 한 번 다시 잽니다
        with mock.patch.object(disks.shutil, "disk_usage", mock.Mock(return_value=Usage(100, 50, 50))), \
                mock.patch.object(disks, "state", return_value=("on", {"auto": True, "mount_id": "102"})):
            self.assertEqual(disks.usage(self.m), {"total": 100, "used": 50, "free": 50})
        # 절전에 들어가 마운트가 풀리면 저장해 둔 값을 돌려주고 경로는 건드리지 않습니다
        with mock.patch.object(disks.shutil, "disk_usage", mock.Mock(side_effect=AssertionError("no touch"))), \
                mock.patch.object(disks, "state", return_value=("standby", {"auto": True, "mount_id": None})):
            self.assertEqual(disks.usage(self.m), {"total": 100, "used": 50, "free": 50})

    def test_non_auto_data_disk_still_reads_directly(self):
        from collections import namedtuple
        Usage = namedtuple("Usage", "total used free")
        ssd = {"name": "SSD", "path": str(self.root), "fs_uuid": "ssd-uuid"}
        with mock.patch.object(disks.shutil, "disk_usage", return_value=Usage(500, 100, 400)) as touch, \
                mock.patch.object(disks, "state", return_value=("on", {"auto": False, "mount_id": "7"})):
            self.assertEqual(disks.usage(ssd), {"total": 500, "used": 100, "free": 400})
            touch.assert_called_once()

    def test_backup_usage_standby_mypassport_does_not_wake_disk(self):
        b = {"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "mp-uuid"}
        touch = mock.Mock(side_effect=AssertionError("절전 중인 MyPassport 를 깨우면 안 됩니다"))
        with mock.patch.object(disks, "state", return_value=("standby", {"auto": True, "mount_id": None})), \
                mock.patch.object(disks, "usb_link", return_value=None), \
                mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                mock.patch.object(disks.shutil, "disk_usage", touch):
            info = office._backup_usage(b, "MyPassport")
        self.assertEqual((info["state"], info["connected"], info["sleepable"]), ("standby", True, True))
        touch.assert_not_called()

    def test_backup_usage_off_backup_disk_reports_not_sleepable_ssd(self):
        b = {"label": "Backup", "path": "/mnt/data", "fs_uuid": "bk-uuid"}
        touch = mock.Mock(side_effect=AssertionError("분리된 디스크를 건드리면 안 됩니다"))
        with mock.patch.object(disks, "state", return_value=("off", {"auto": False, "mount_id": None})), \
                mock.patch.object(disks, "usb_link", return_value=None), \
                mock.patch.object(disks, "device_for", return_value="/dev/sdc1"), \
                mock.patch.object(disks, "media_info", return_value={"media_type": "SSD", "media_label": "SSD"}), \
                mock.patch.object(disks.shutil, "disk_usage", touch):
            info = office._backup_usage(b, "Backup")
        self.assertEqual((info["state"], info["connected"], info["sleepable"]), ("off", False, False))
        touch.assert_not_called()


class DiskHelperScriptTest(unittest.TestCase):
    def test_disk_helper_supports_backup_and_mypassport_detach(self):
        text = (REPO_DIR / "scripts" / "linux" / "disk-power" / "myagent-disk").read_text(encoding="utf-8")
        for token in ("backup)", "backup2)", "mypassport)", "ssd)", "videos)",
                      "MP=/mnt/data1", "UNIT=mnt-data1", "MP=/mnt/backup1", "UNIT=mnt-backup1",
                      "MP=/mnt/backup2", "UNIT=mnt-backup2", "MP=/mnt/data2", "UNIT=mnt-data2",
                      "BACKUP_UUID", "BACKUP2_UUID", "MYPASSPORT_UUID", "SSD_UUID",
                      '[ "$AUTO" = 1 ] && systemctl stop "$UNIT.automount"'):
            self.assertIn(token, text)
        # backup·backup2 은 SSD/SD(HDD=0) 지만 자동 마운트(automount)가 있어 detach 때 automount 를 멈춥니다
        self.assertIn("backup)     MP=/mnt/backup1;    UNIT=mnt-backup1;    UUID=$BACKUP_UUID; HDD=0; AUTO=1 ;;", text)
        self.assertIn("backup2)    MP=/mnt/backup2;    UNIT=mnt-backup2;    UUID=$BACKUP2_UUID; HDD=0; AUTO=1 ;;", text)
        self.assertIn("mypassport) MP=/mnt/mypassport; UNIT=mnt-mypassport; UUID=$MYPASSPORT_UUID; HDD=1; AUTO=1 ;;", text)


class WorkerStopOnDetachTest(unittest.TestCase):
    ROWS = [{"id": i, "sha256": f"s{i}", "rotation": 0, "duration": 1.0} for i in range(1, 6)]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json")
        p.start()
        self.addCleanup(p.stop)
        disk_detach.clear()
        self.addCleanup(disk_detach.clear)
        disk_detach.start("SSD", timeout_seconds=60)

    def test_pixel_scribe_reel_skip_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        with mock.patch.object(photo_ai, "pick_model") as pick, \
                mock.patch.object(photo_stt, "check_model") as check, \
                mock.patch.object(pix, "transcode_todo") as todo:
            photo_ai.cmd_analyze(None, {}, {}, argparse.Namespace(model=None, limit=0))
            photo_stt.cmd_run(None, {}, {}, argparse.Namespace(redo=False, limit=0))
            self.assertEqual(pix.cmd_transcode(None, {}), 0)
        for m in (pick, check, todo):
            m.assert_not_called()

    def test_pixel_rows_stop_between_photos(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        with mock.patch.object(photo_ai, "_analyze_with_reconnect") as serial, \
                mock.patch.object(photo_ai, "_analyze_job_remote") as remote, \
                mock.patch.object(photo_ai, "_prepare_analyze_job") as prep:
            args = argparse.Namespace(verbose=False)
            self.assertFalse(photo_ai._analyze_rows_serial(None, {"base_url": ""}, {"media": []}, args, "m", self.ROWS))
            self.assertFalse(photo_ai._analyze_rows_parallel(None, {"base_url": ""}, {"media": []}, args, "m", self.ROWS, concurrency=2))
        serial.assert_not_called()
        remote.assert_not_called()
        prep.assert_not_called()

    def test_face_execute_scan_should_stop_includes_detach(self):
        captured = {}

        def fake_scan(*a, **kw):
            captured["should_stop"] = kw.get("should_stop")
            return {"scanned": 0}

        class _Conn:
            def execute(self, *a, **k):
                return self

            def close(self):
                pass

        with mock.patch.object(faces, "_db", return_value=(_Conn(), {})), \
                mock.patch.object(faces.photo_ai, "load_ai_config", return_value={}), \
                mock.patch.object(faces.pf, "scan_faces", side_effect=fake_scan):
            faces._execute_scan(10, True, False, lambda p: None, lambda m: None)
        self.assertTrue(callable(captured.get("should_stop")))
        self.assertTrue(captured["should_stop"]())

    def test_face_auto_trigger_skips_when_active(self):
        with mock.patch.object(faces, "auto_scan_enabled", return_value=True):
            res = faces.auto_trigger_face_scan()
        self.assertEqual((res["started"], res["reason"]), (False, "disk_detaching"))

    def test_storage_overflow_tick_skips_when_active(self):
        with mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"):
            res = so.run_migrate_tick(force=True)
        self.assertEqual(res["reason"], "disk_detaching")
        self.assertEqual(res["checked"], 0)

    def test_mail_collector_skips_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        res = mail_collector.collect_mail({"mail_sync": {"enabled": True}})
        self.assertEqual((res.get("saved"), res.get("skipped")), (0, True))

    def test_disk_backup_main_skips_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        with mock.patch.object(sys, "argv", ["disk_backup.py"]), \
                mock.patch.object(disk_backup, "load_disks") as load, \
                mock.patch.object(disk_backup, "run") as run:
            self.assertEqual(disk_backup.main(), 0)
        load.assert_not_called()
        run.assert_not_called()

    def test_drive_backup_skips_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        with mock.patch.object(drive_backup, "apply_settings", return_value={"enabled": True}), \
                mock.patch.object(drive_backup, "job") as job:
            self.assertIsNone(drive_backup.cmd_backup(force=False, auto=True))
        job.assert_not_called()

    def test_iphone_usb_sync_script_checks_disk_detach(self):
        text = (REPO_DIR / "scripts" / "linux" / "iphone-usb-sync" / "iphone-usb-sync.sh").read_text(encoding="utf-8")
        self.assertIn("tools/disk_detach.py", text)
        self.assertIn("disk_detach.py\" active", text)

    def test_thumbs_skip_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        with mock.patch.object(pix, "_connected_roots") as roots:
            self.assertEqual(pix.cmd_thumbs(None, {}, quiet=True), 0)
        roots.assert_not_called()

    def test_scan_codes_skips_when_active(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        stats = pix.scan_codes(None, {}, quiet=True)
        self.assertEqual((stats.get("scanned"), stats.get("aborted")), (0, 0))


class ScanAbortTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "SSD", "path": str(self.media), "allow_root_filesystem": True}],
            }
        }), encoding="utf-8")
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
            mock.patch.object(pix, "SCAN_LOCK", self.root / "photo_scan.lock"),
            mock.patch.object(pix, "SCAN_LOG", self.root / "photo_scan.log"),
            mock.patch.object(pix, "THUMB_DIR", self.root / "photo_thumbs"),
            mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json"),
        ):
            p.start()
            self.addCleanup(p.stop)
        disk_detach.clear()
        self.addCleanup(disk_detach.clear)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.cfg = pix.load_config()
        self.m = self.cfg["media"][0]

    def write_photo(self, name, color):
        Image.new("RGB", (64, 48), color).save(self.media / name, "JPEG", quality=90)

    def test_scan_medium_abort_does_not_mark_missing_or_finish(self):
        self.write_photo("a.jpg", (200, 10, 10))
        self.write_photo("b.jpg", (10, 200, 10))
        with contextlib.redirect_stdout(io.StringIO()):
            pix.scan_medium(self.conn, self.m, self.cfg)
        self.conn.commit()
        rels = {r["rel_path"]: r["missing"] for r in self.conn.execute("SELECT rel_path, missing FROM photo_files")}
        self.assertEqual(set(rels), {"a.jpg", "b.jpg"})
        self.conn.execute("UPDATE media SET last_scan_finished_at = '2020-01-01T00:00:00+00:00' WHERE name = 'SSD'")
        self.conn.commit()

        # b.jpg 가 사라지고 c.jpg 가 새로 생긴 상태에서, 첫 파일 처리 직후 분리 준비(drain) 시작
        (self.media / "b.jpg").unlink()
        self.write_photo("c.jpg", (10, 10, 200))
        orig = pix.index_file_retry
        calls = {"n": 0}

        def wrapped(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                disk_detach.start("SSD", timeout_seconds=60)
            return orig(*a, **kw)

        with mock.patch.object(pix, "index_file_retry", side_effect=wrapped), \
                contextlib.redirect_stdout(io.StringIO()):
            changed = pix.scan_medium(self.conn, self.m, self.cfg)
        self.assertFalse(changed)
        self.assertTrue(disk_detach.active())
        after = {r["rel_path"]: r["missing"] for r in self.conn.execute("SELECT rel_path, missing FROM photo_files")}
        self.assertEqual(after.get("b.jpg"), 0)     # 아직 훑지 않은 파일을 사라짐으로 표시하면 안 됩니다
        self.assertIn("c.jpg", after)
        last = self.conn.execute("SELECT last_scan_finished_at FROM media WHERE name = 'SSD'").fetchone()[0]
        self.assertEqual(last, "2020-01-01T00:00:00+00:00")   # 완료 시각을 갱신하지 않습니다

    def test_scan_medium_skips_entirely_when_active(self):
        self.write_photo("a.jpg", (200, 10, 10))
        disk_detach.start("SSD", timeout_seconds=60)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(pix.scan_medium(self.conn, self.m, self.cfg))
        n = self.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        self.assertEqual(n, 0)


class DiskDetachUiTest(unittest.TestCase):
    @staticmethod
    def _extract(js, start_marker, end_marker):
        start = js.index(start_marker)
        end = js.index(end_marker, start)
        return js[start:end]

    def test_office_js_renders_detach_waiting_cancel_and_failed(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        helpers = self._extract(js, "function diskDetachOf(s) {", "function diskMediaBadge")
        buttons = self._extract(js, "function diskButtons(s) {", "// 디스크 목록 아래의")
        render = self._extract(js, "function renderStorage(storage) {", "\n// 디스크 줄에 붙는 속성")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const DISK_STATES = { on: '켜짐', standby: '꺼짐 · 쓰면 켜짐', off: '분리됨', absent: '꽂혀 있지 않음', unset: '준비 안 됨' };
const DETACH_ACTIVE_STATES = new Set(['draining', 'unmounting']);
const DISK_ACTIONS = { on: ['켜기', ''], sleep: ['끄기', ''], detach: ['분리', '분리할까요?'] };
const gb = (n) => `${(n / 1e9).toFixed(1)}GB`;
let lastStorage = [];
let diskBusy = null;
var window = { dashboardAdminAuthenticated: true };
let storageList = { innerHTML: '', insertAdjacentHTML(pos, html) { this.innerHTML += html; } };
function diskMediaBadge(kind, label) { return kind ? `<span class="disk-media-badge ${String(kind).toLowerCase()}">${kind}</span>` : ''; }
function uploadsRow() { return ''; }
function diskLineAttrs(s) { return ' class="storage-line"'; }
"""
        out = json.loads(ctx.eval(prelude + "\n" + helpers + "\n" + buttons + "\n" + render + "\n" + r"""
const base = { name: 'SSD', label: 'Data', role: 'data', path: '/mnt/ssd', connected: true, state: 'on', auto: false,
  total: 500e9, used: 100e9, free: 400e9, media_type: 'SSD', media_label: 'SSD', usb: null };
const draining = { ...base, detach: { state: 'draining', disk: 'SSD', blockers: ['사진 스캔', 'WSL Toshiba 백업'], remaining_seconds: 98, error: null } };
const unmounting = { ...base, detach: { state: 'unmounting', disk: 'SSD', blockers: [], remaining_seconds: 40, error: null } };
const failed = { ...base, detach: { state: 'failed', disk: 'SSD', blockers: ['WSL Toshiba 백업'], remaining_seconds: 0,
  error: '120초 안에 분리하지 못했습니다: WSL Toshiba 백업' } };
const idle = { ...base, detach: { state: 'idle', disk: null, blockers: [], remaining_seconds: 0, error: null } };
renderStorage([draining]); const drainingHtml = storageList.innerHTML; const drainingBtn = diskButtons(draining);
const pending = hasPendingDetach();
renderStorage([unmounting]); const unmountingHtml = storageList.innerHTML;
renderStorage([failed]); const failedHtml = storageList.innerHTML;
renderStorage([idle]); const idleBtn = diskButtons(idle);
const pendingIdle = hasPendingDetach();
JSON.stringify({ drainingHtml, drainingBtn, unmountingHtml, failedHtml, idleBtn, pending, pendingIdle });
"""))
        self.assertIn("분리 준비 중 · 사진 스캔, WSL Toshiba 백업 끝나는 중", out["drainingHtml"])
        self.assertIn("98초 남음", out["drainingHtml"])
        self.assertIn("data-disk-detach-cancel", out["drainingBtn"])
        self.assertIn(">취소</button>", out["drainingBtn"])
        self.assertNotIn('data-action="detach"', out["drainingBtn"])
        self.assertIn("분리 준비 중 · 마운트 해제 중", out["unmountingHtml"])
        self.assertIn("40초 남음", out["unmountingHtml"])
        self.assertIn("disk-detach-msg failed", out["failedHtml"])
        self.assertIn("120초 안에 분리하지 못했습니다", out["failedHtml"])
        self.assertIn("남은 작업: WSL Toshiba 백업", out["failedHtml"])
        self.assertIn('data-action="detach"', out["idleBtn"])
        self.assertTrue(out["pending"])
        self.assertFalse(out["pendingIdle"])
        # 템플릿 CSS 및 폴링 배선
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn(".disk-detach-msg", html)
        self.assertIn(".disk-detach-cancel", html)
        self.assertIn("hasPendingDetach()", js)
        self.assertIn("/api/disks/detach/cancel", js)

    def test_office_js_shows_buttons_for_backup_disks_and_uses_backup_detach_question(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        helpers = self._extract(js, "function diskDetachOf(s) {", "function diskMediaBadge")
        buttons = self._extract(js, "function diskButtons(s) {", "// 디스크 목록 아래의")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const DISK_STATES = { on: '켜짐', standby: '꺼짐 · 쓰면 켜짐', off: '분리됨', absent: '꽂혀 있지 않음', unset: '준비 안 됨' };
const DETACH_ACTIVE_STATES = new Set(['draining', 'unmounting']);
const DISK_ACTIONS = { on: ['켜기', ''], sleep: ['끄기', ''], detach: ['분리', '사진 업로드도 멈춥니다. 분리할까요?'] };
let lastStorage = [];
let diskBusy = null;
var window = { dashboardAdminAuthenticated: true };
"""
        out = json.loads(ctx.eval(prelude + "\n" + helpers + "\n" + buttons + "\n" + r"""
const backupOn = { name: 'Backup', label: 'Backup', role: 'backup', state: 'on', auto: true, sleepable: false };
const backupOff = { ...backupOn, state: 'off' };
const backupStandby = { ...backupOn, state: 'standby' };
const backupDraining = { ...backupOn, detach: { state: 'draining', disk: 'Backup', blockers: ['SD카드 백업'], remaining_seconds: 30, error: null } };
const mpOn = { name: 'MyPassport', label: 'MyPassport', role: 'backup', state: 'on', auto: true, sleepable: true };
const mpOff = { ...mpOn, state: 'off' };
const dataOn = { name: 'SSD', label: 'Data', role: 'data', state: 'on', auto: false, sleepable: false };
JSON.stringify({
  backupOn: diskButtons(backupOn), backupOff: diskButtons(backupOff), backupStandby: diskButtons(backupStandby),
  backupDraining: diskButtons(backupDraining), mpOn: diskButtons(mpOn), mpOff: diskButtons(mpOff),
  dataOn: diskButtons(dataOn), qBackup: diskQuestion('detach', backupOn), qData: diskQuestion('detach', dataOn),
  qOn: diskQuestion('on', backupOn),
});
"""))
        # Backup(SSD) 디스크: 켜져 있으면 분리만(sleep 없음), 꺼져 있으면 켜기
        self.assertIn('data-action="detach"', out["backupOn"])
        self.assertIn('data-disk="Backup"', out["backupOn"])
        self.assertNotIn('data-action="sleep"', out["backupOn"])
        self.assertIn('data-action="on"', out["backupOff"])
        self.assertIn('data-action="on"', out["backupStandby"])
        self.assertIn('data-action="detach"', out["backupStandby"])
        self.assertIn('data-disk-detach-cancel', out["backupDraining"])
        self.assertNotIn('data-action="detach"', out["backupDraining"])
        # MyPassport(HDD): 켜져 있으면 끄기·분리, 꺼져 있으면 켜기
        self.assertIn('data-action="sleep"', out["mpOn"])
        self.assertIn('data-action="detach"', out["mpOn"])
        self.assertIn('data-action="on"', out["mpOff"])
        # Data(SSD): 예전처럼 분리만
        self.assertIn('data-action="detach"', out["dataOn"])
        self.assertNotIn('data-action="sleep"', out["dataOn"])
        # 백업 디스크 분리 확인 문구는 사진 업로드가 멈추지 않는다고 안내합니다
        self.assertIn("사진 업로드는 멈추지 않습니다", out["qBackup"])
        self.assertIn("사진 업로드도 멈춥니다", out["qData"])
        self.assertEqual(out["qOn"], "")
        # 분리 요청은 디스크 이름 그대로 /api/disks 로 가고, 확인 문구는 diskQuestion 을 씁니다
        self.assertIn("diskQuestion(action, target)", js)
        self.assertNotIn("s.role === 'backup') return ''", js)

    def test_office_js_cloud_popup_shows_pc_external_backup(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        region = self._extract(js, "function cloudWorkHtml(s) {", "function diskBackupHtml(title, b, stopTarget) {")
        ctx = quickjs.Context()
        out = json.loads(ctx.eval(r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const whenText = (iso) => '12/29 15:30';
function diskBackupHtml(title, b) { return `<section>${title}</section>`; }
""" + region + r"""
JSON.stringify(cloudWorkHtml({ disk_backup: { configured: true, state: 'done',
  pc_backup: { label: 'PC 외장하드 백업', service: 'wsl_toshiba_backup', running: true, last_at: '2026-12-29T15:30:00+09:00' } } }));
"""))
        self.assertIn("PC 외장하드 백업", out)
        self.assertIn("🔄 백업 중", out)
        self.assertIn("12/29 15:30", out)


if __name__ == "__main__":
    unittest.main()
