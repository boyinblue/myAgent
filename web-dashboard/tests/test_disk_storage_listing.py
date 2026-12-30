#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💽 대시보드 저장장치 전체 리스트업 — 6종(data1·data2·backup1·backup2·MyPassport·Toshiba 3TB) 회귀 테스트

- config.json photo_index.videos / backup_sd / toshiba 섹션 로더 (기본값·검증)
- /api/office storage 가 data1·data2·backup1·backup2·MyPassport·Toshiba 3TB 순서로 6개를 모두 내려줌
  (역할 · 경로 · 매체 종류(SD/SSD/HDD) · 상태 라벨(켜짐·절전·미연결) · note)
- 절전 HDD 보호: HDD 는 automount 설정 여부와 무관하게 새 마운트(mount_id) 때만 한 번 재고,
  절전·미연결 상태나 켜져 있는 동안에는 경로를 전혀 건드리지 않음
- disk_targets · _disk_by_name · /api/disks 제어(Videos·Toshiba) · 차단 작업 · 백업 정지 대상
- office.js renderStorage/diskButtons/diskQuestion 와 myagent-disk 헬퍼 스크립트

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_disk_storage_listing.py' -v
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disk_detach  # noqa: E402
import disks  # noqa: E402
import office  # noqa: E402
import photo_index as pix  # noqa: E402
import upload_pause  # noqa: E402

REPO_DIR = WEB_DASHBOARD_DIR.parent
Usage = namedtuple("Usage", "total used free")


def write_config(path, photo_index):
    path.write_text(json.dumps({"photo_index": photo_index}), encoding="utf-8")


class ExtraDiskConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "config.json"
        p = mock.patch.object(disks, "CONFIG_PATH", self.config)
        p.start()
        self.addCleanup(p.stop)

    def test_defaults_when_sections_missing(self):
        write_config(self.config, {"media": []})
        self.assertEqual(disks.load_videos_config(), {"label": "Videos", "path": "", "fs_uuid": ""})
        self.assertEqual(disks.load_backup_sd_config(), {"label": "backup2", "path": "", "fs_uuid": ""})
        self.assertEqual(disks.load_toshiba_config(), {"label": "Toshiba 3TB", "path": "", "fs_uuid": ""})

    def test_reads_videos_backup_sd_and_toshiba_sections(self):
        write_config(self.config, {
            "videos": {"label": "data2", "path": "/mnt/data2", "fs_uuid": "vid-uuid"},
            "backup_sd": {"label": "backup2", "path": "/mnt/backup2", "fs_uuid": "sd2-uuid"},
            "toshiba": {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"},
        })
        self.assertEqual(disks.load_videos_config(),
                         {"label": "data2", "path": "/mnt/data2", "fs_uuid": "vid-uuid"})
        self.assertEqual(disks.load_backup_sd_config(),
                         {"label": "backup2", "path": "/mnt/backup2", "fs_uuid": "sd2-uuid"})
        self.assertEqual(disks.load_toshiba_config(),
                         {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"})

    def test_invalid_path_falls_back_to_default(self):
        write_config(self.config, {"videos": {"label": "Videos", "path": "relative/path", "fs_uuid": "x"}})
        self.assertEqual(disks.load_videos_config()["path"], "")


class StorageListingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        write_config(self.config, {
            "db": str(self.root / "photo_index.db"),
            "media": [{"name": "SSD", "label": "data1", "path": str(self.root / "ssd"), "fs_uuid": "ssd-uuid"}],
            "backup": {"label": "backup1", "path": "/mnt/backup1", "fs_uuid": "bk-uuid"},
            "videos": {"label": "data2", "path": "/mnt/data2", "fs_uuid": "vid-uuid"},
            "backup_sd": {"label": "backup2", "path": "/mnt/backup2", "fs_uuid": "sd2-uuid"},
            "toshiba": {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"},
            "backup2": {"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "mp-uuid"},
        })
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
            mock.patch.object(disks, "CONFIG_PATH", self.config),
        ):
            p.start()
            self.addCleanup(p.stop)
        office._medium.update({"at": 0.0, "ok": True, "storage": []})
        self.addCleanup(lambda: office._medium.update({"at": 0.0, "ok": True, "storage": []}))

    def _states(self):
        return {
            "/mnt/ssd": ("on", {"auto": False, "source": "/dev/sdc1", "mount_id": "1"}),
            "/mnt/backup1": ("standby", {"auto": True, "source": None, "mount_id": None}),
            "/mnt/data2": ("on", {"auto": False, "source": "/dev/sda1", "mount_id": "2"}),
            "/mnt/backup2": ("standby", {"auto": True, "source": None, "mount_id": None}),
            "/mnt/toshiba": ("standby", {"auto": True, "source": None, "mount_id": None}),
            "/mnt/mypassport": ("absent", {"auto": True, "source": None, "mount_id": None}),
        }

    def _media(self, device):
        return {
            "/dev/sda1": {"media_type": "SSD", "media_label": "SSD"},
            "/dev/sdc1": {"media_type": "SSD", "media_label": "SSD"},
            "/dev/sdf1": {"media_type": "SD", "media_label": "SD 카드"},
            "/dev/sdg1": {"media_type": "SD", "media_label": "SD 카드"},
            "/dev/sdb1": {"media_type": "HDD", "media_label": "HDD"},
            "/dev/sde1": {"media_type": "HDD", "media_label": "HDD"},
        }.get(device, {"media_type": None, "media_label": None})

    def test_office_storage_lists_all_six_disks_in_order(self):
        states = self._states()
        devices = {"/mnt/ssd": "/dev/sdc1", "/mnt/data2": "/dev/sda1", "/mnt/backup1": "/dev/sdg1",
                   "/mnt/backup2": "/dev/sdf1", "/mnt/toshiba": "/dev/sdb1"}
        usage_map = {
            "/mnt/ssd": {"total": 500, "used": 100, "free": 400},
            "/mnt/data2": {"total": 500, "used": 80, "free": 420},
            "/mnt/backup1": {"total": 469, "used": 449, "free": 20},
            "/mnt/backup2": {"total": 469, "used": 2, "free": 467},
            "/mnt/toshiba": {"total": 3000, "used": 900, "free": 2100},
        }

        media_path = str(self.root / "ssd")

        def key_of(m):
            path = office._clean_mount_path(m.get("path"))
            return "/mnt/ssd" if path == media_path else path

        def fake_state(m):
            return states[key_of(m)]

        def fake_device(m, mount):
            return devices.get(key_of(m))

        def fake_usage(m):
            return usage_map.get(key_of(m))

        with mock.patch.object(pix, "check_medium", return_value=(True, "", {})), \
             mock.patch.object(disks, "state", side_effect=fake_state), \
             mock.patch.object(disks, "device_for", side_effect=fake_device), \
             mock.patch.object(disks, "media_info", side_effect=lambda dev: self._media(dev)), \
             mock.patch.object(disks, "usb_link", return_value={"version": "3.0", "mbps": 5000}), \
             mock.patch.object(disks, "usage", side_effect=fake_usage):
            storage = office._storage()

        self.assertEqual([s["name"] for s in storage], ["SSD", "Videos", "Backup", "Backup2", "MyPassport", "Toshiba"])
        self.assertEqual([s["role"] for s in storage], ["data", "videos", "backup", "backup", "backup", "archive"])
        self.assertEqual([s["path"] for s in storage],
                         [str(self.root / "ssd"), "/mnt/data2", "/mnt/backup1", "/mnt/backup2",
                          "/mnt/mypassport", "/mnt/toshiba"])
        self.assertEqual([s["label"] for s in storage],
                         ["data1", "data2", "backup1", "backup2", "MyPassport", "Toshiba 3TB"])
        self.assertEqual([s["media_type"] for s in storage], ["SSD", "SSD", "SD", "SD", None, "HDD"])
        self.assertEqual([s["state_label"] for s in storage],
                         ["켜짐", "켜짐", "꺼짐 · 쓰면 켜짐", "꺼짐 · 쓰면 켜짐", "미연결", "절전"])
        self.assertEqual([s["connected"] for s in storage], [True, True, True, True, False, True])
        toshiba = storage[5]
        self.assertEqual((toshiba["state"], toshiba["auto"], toshiba["sleepable"]), ("standby", True, True))
        self.assertIn("백업 시에만 켜짐", toshiba["note"])
        videos = storage[1]
        self.assertEqual((videos["state"], videos["auto"], videos["sleepable"]), ("on", False, False))
        backup2 = storage[3]
        self.assertEqual((backup2["state"], backup2["auto"], backup2["sleepable"]), ("standby", True, False))
        self.assertEqual((backup2["free"], backup2["total"]), (467, 469))
        self.assertEqual(storage[4]["total"], None)
        self.assertTrue(office._medium["ok"])

    def test_office_view_hides_paths_of_all_disks_from_non_admin(self):
        data = {"staff": [], "storage": [
            {"name": "Videos", "label": "Videos", "path": "/mnt/pi4_videos", "role": "videos"},
            {"name": "Toshiba", "label": "Toshiba 3TB", "path": "/mnt/toshiba", "role": "archive"},
        ]}
        hidden = office._office_view(data, admin=False)["storage"]
        self.assertEqual([("path" in s) for s in hidden], [False, False])
        shown = office._office_view(data, admin=True)["storage"]
        self.assertEqual([s["path"] for s in shown], ["/mnt/pi4_videos", "/mnt/toshiba"])


class DiskMediaUdevTypeTest(unittest.TestCase):
    def test_jmicron_bridge_ssd_uses_udev_ata_rotation_zero(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sys_block = root / "sys" / "block"
        (sys_block / "sdc" / "queue").mkdir(parents=True)
        (sys_block / "sdc" / "queue" / "rotational").write_text("1\n", encoding="utf-8")
        (sys_block / "sdc" / "removable").write_text("0\n", encoding="utf-8")
        (sys_block / "sdc" / "dev").write_text("8:32\n", encoding="utf-8")
        udev = root / "udev"
        udev.mkdir()
        (udev / "b8:32").write_text("E:ID_MODEL=Samsung_SSD_860_EVO_M.2_500GB\nE:ID_ATA_ROTATION_RATE_RPM=0\n", encoding="utf-8")
        (udev / "b8:16").write_text("E:ID_MODEL=TOSHIBA_MQ03UBB300\nE:ID_ATA_ROTATION_RATE_RPM=5400\n", encoding="utf-8")
        (sys_block / "sdb" / "queue").mkdir(parents=True)
        (sys_block / "sdb" / "queue" / "rotational").write_text("1\n", encoding="utf-8")
        (sys_block / "sdb" / "removable").write_text("0\n", encoding="utf-8")
        (sys_block / "sdb" / "dev").write_text("8:16\n", encoding="utf-8")
        self.assertEqual(disks.media_info("/dev/sdc1", sys_block, udev),
                         {"media_type": "SSD", "media_label": "SSD"})
        self.assertEqual(disks.media_info("/dev/sdb1", sys_block, udev),
                         {"media_type": "HDD", "media_label": "HDD"})
        # udev 정보가 없으면 기존 queue/rotational 로 fallback 합니다
        self.assertEqual(disks.media_type("/dev/sdc1", sys_block, root / "no-udev"), "HDD")


class HddPowerSafetyTest(unittest.TestCase):
    """절전 HDD(Toshiba·MyPassport)는 automount 유무와 상관없이 새 마운트 때만 한 번 잰다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = mock.patch.object(disks, "USAGE_CACHE", self.root / "disk_usage.json")
        p.start()
        self.addCleanup(p.stop)
        sys_block = self.root / "sys" / "block"
        (sys_block / "sdb" / "queue").mkdir(parents=True)
        (sys_block / "sdb" / "queue" / "rotational").write_text("1\n", encoding="utf-8")
        (sys_block / "sdb" / "removable").write_text("0\n", encoding="utf-8")
        p = mock.patch.object(disks, "SYS_BLOCK", str(sys_block))
        p.start()
        self.addCleanup(p.stop)
        self.m = {"name": "Toshiba", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"}

    def test_hdd_without_automount_uses_cache_and_never_touches_path_while_unmounted(self):
        touch = mock.Mock(side_effect=AssertionError("절전 중인 HDD 경로를 건드리면 안 됩니다"))
        with mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks.shutil, "disk_usage", touch):
            for state, auto in (("standby", False), ("off", False), ("absent", False)):
                with mock.patch.object(disks, "state", return_value=(state, {"auto": auto, "mount_id": None})):
                    self.assertIsNone(disks.usage(self.m), state)
        touch.assert_not_called()

    def test_hdd_measures_once_per_new_mount_even_when_not_automount(self):
        measure = mock.Mock(return_value=Usage(3000, 900, 2100))
        with mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks.shutil, "disk_usage", measure), \
                mock.patch.object(disks, "state", return_value=("on", {"auto": False, "mount_id": "77"})):
            first = disks.usage(self.m)
            self.assertEqual(first, {"total": 3000, "used": 900, "free": 2100})
            data = json.loads(disks.USAGE_CACHE.read_text(encoding="utf-8"))
            data["Toshiba"]["at"] = 0
            disks.USAGE_CACHE.write_text(json.dumps(data), encoding="utf-8")
            for _ in range(3):
                self.assertEqual(disks.usage(self.m), first)
            self.assertEqual(measure.call_count, 1)
        # 새로 마운트되면(mount_id 변경) 딱 한 번 다시 잰다
        with mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks.shutil, "disk_usage", mock.Mock(return_value=Usage(3000, 950, 2050))), \
                mock.patch.object(disks, "state", return_value=("on", {"auto": False, "mount_id": "78"})):
            self.assertEqual(disks.usage(self.m), {"total": 3000, "used": 950, "free": 2050})
        # 마운트가 풀리면 저장해 둔 값을 조용히 돌려준다
        with mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks.shutil, "disk_usage", mock.Mock(side_effect=AssertionError("no touch"))), \
                mock.patch.object(disks, "state", return_value=("standby", {"auto": True, "mount_id": None})):
            self.assertEqual(disks.usage(self.m), {"total": 3000, "used": 950, "free": 2050})

    def test_toshiba_backup_usage_standby_never_wakes(self):
        b = {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"}
        touch = mock.Mock(side_effect=AssertionError("절전 Toshiba 를 깨우면 안 됩니다"))
        with mock.patch.object(disks, "state", return_value=("standby", {"auto": True, "mount_id": None})), \
                mock.patch.object(disks, "usb_link", return_value=None), \
                mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                mock.patch.object(disks, "usage", return_value=None) as usage, \
                mock.patch.object(disks.shutil, "disk_usage", touch), \
                mock.patch.object(pix, "check_medium", mock.Mock(side_effect=AssertionError("check_medium 금지"))):
            info = office._backup_usage(b, "Toshiba", role="archive", note="백업 시에만 켜짐 (noauto)")
        self.assertEqual((info["state"], info["state_label"], info["connected"], info["sleepable"]),
                         ("standby", "절전", True, True))
        self.assertEqual((info["role"], info["note"]), ("archive", "백업 시에만 켜짐 (noauto)"))
        usage.assert_called_once()
        touch.assert_not_called()

    def test_toshiba_noauto_off_is_quiet_sleep_with_cached_usage(self):
        b = {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"}
        touch = mock.Mock(side_effect=AssertionError("noauto Toshiba 경로를 건드리면 안 됩니다"))
        with mock.patch.object(disks, "state", return_value=("off", {"auto": False, "mount_id": None})), \
                mock.patch.object(disks, "usb_link", return_value=None), \
                mock.patch.object(disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                mock.patch.object(disks, "usage", return_value={"total": 3000, "used": 900, "free": 2100}), \
                mock.patch.object(disks.shutil, "disk_usage", touch):
            info = office._backup_usage(b, "Toshiba", role="archive")
        self.assertEqual((info["state"], info["state_label"], info["connected"], info["sleepable"]),
                         ("off", "절전", True, True))
        self.assertEqual((info["free"], info["total"]), (2100, 3000))
        touch.assert_not_called()

    def test_toshiba_absent_shows_disconnected_badge(self):
        b = {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"}
        with mock.patch.object(disks, "state", return_value=("absent", {"auto": True, "mount_id": None})), \
                mock.patch.object(disks, "usb_link", return_value=None), \
                mock.patch.object(disks, "device_for", return_value=None), \
                mock.patch.object(disks, "usage", mock.Mock(side_effect=AssertionError("미연결이면 사용량 안 읽음"))):
            info = office._backup_usage(b, "Toshiba", role="archive")
        self.assertEqual((info["state"], info["state_label"], info["connected"]), ("absent", "미연결", False))


class DiskTargetsAndControlsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        write_config(self.config, {
            "db": str(self.root / "photo_index.db"),
            "media": [{"name": "SSD", "label": "data1", "path": str(self.root / "ssd"), "fs_uuid": "ssd-uuid"}],
            "backup": {"label": "backup1", "path": "/mnt/backup1", "fs_uuid": "bk-uuid"},
            "videos": {"label": "data2", "path": "/mnt/data2", "fs_uuid": "vid-uuid"},
            "backup_sd": {"label": "backup2", "path": "/mnt/backup2", "fs_uuid": "sd2-uuid"},
            "toshiba": {"label": "Toshiba 3TB", "path": "/mnt/toshiba", "fs_uuid": "toh-uuid"},
            "backup2": {"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "mp-uuid"},
        })
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
            mock.patch.object(disks, "CONFIG_PATH", self.config),
            mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json"),
            mock.patch.object(office, "DETACH_POLL_SECONDS", 0.01),
        ):
            p.start()
            self.addCleanup(p.stop)
        disk_detach.clear()
        self.addCleanup(disk_detach.clear)
        self.addCleanup(office.wait_detach_idle, 3.0)
        self.addCleanup(upload_pause.set_detached, False)
        upload_pause.set_detached(False)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def test_disk_targets_includes_videos_and_toshiba_in_order(self):
        targets = office.disk_targets()
        self.assertEqual([(t["name"], t["role"], t["path"]) for t in targets], [
            ("SSD", "data", str(self.root / "ssd")),
            ("Videos", "videos", "/mnt/data2"),
            ("Backup", "backup", "/mnt/backup1"),
            ("Backup2", "backup", "/mnt/backup2"),
            ("MyPassport", "backup", "/mnt/mypassport"),
            ("Toshiba", "archive", "/mnt/toshiba"),
        ])
        self.assertEqual([t["label"] for t in targets],
                         ["data1", "data2", "backup1", "backup2", "MyPassport", "Toshiba 3TB"])
        self.assertEqual(targets[3]["fs_uuid"], "sd2-uuid")
        self.assertEqual(targets[5]["label"], "Toshiba 3TB")

    def test_disk_by_name_resolves_extra_disks(self):
        self.assertEqual(office._disk_by_name("Videos")["path"], "/mnt/data2")
        self.assertEqual(office._disk_by_name("Backup2")["path"], "/mnt/backup2")
        self.assertEqual(office._disk_by_name("Backup2")["fs_uuid"], "sd2-uuid")
        self.assertEqual(office._disk_by_name("Toshiba")["path"], "/mnt/toshiba")
        self.assertEqual(office._disk_by_name("Toshiba")["fs_uuid"], "toh-uuid")
        self.assertIsNone(office._disk_by_name("없는디스크"))

    def test_toshiba_blockers_and_stop_target(self):
        m = office._disk_by_name("Toshiba")
        with mock.patch.object(office, "_is_locked", return_value=True):
            self.assertEqual(office._disk_blockers(m, "detach"), ["WSL Toshiba 백업"])
        self.assertEqual(office._disk_blockers(m, "on"), [])
        with mock.patch.object(office, "_disk_blockers", return_value=["WSL Toshiba 백업"]), \
                mock.patch.object(office, "stop_cloud_backups", return_value=[{"target": "wsl_toshiba"}]) as stop:
            office._stop_detach_backups(m)
        stop.assert_called_once_with("wsl_toshiba")

    def test_videos_detach_api_uses_helper_and_does_not_block_uploads(self):
        with mock.patch.object(disks, "control") as ctl, \
                mock.patch.object(disks, "state", return_value=("on", {"auto": False})), \
                mock.patch.object(office, "_disk_blockers", return_value=[]):
            resp = self.call("post", "/api/disks", json={"name": "Videos", "action": "detach"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:300])
            data = resp.get_json()
            self.assertEqual(data["detach"]["kind"], "backup")
            self.assertFalse(upload_pause.blocked())
            deadline = time.time() + 3
            while time.time() < deadline and disk_detach.state()["state"] != "detached":
                time.sleep(0.01)
        self.assertEqual(disk_detach.state()["state"], "detached")
        ctl.assert_called_once()
        self.assertEqual((ctl.call_args.args[0]["name"], ctl.call_args.args[1]), ("Videos", "detach"))
        self.assertFalse(upload_pause.is_detached())

    def test_toshiba_on_api_calls_helper(self):
        with mock.patch.object(disks, "control") as ctl, \
                mock.patch.object(disks, "state", return_value=("standby", {"auto": True})):
            resp = self.call("post", "/api/disks", json={"name": "Toshiba", "action": "on"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        ctl.assert_called_once()
        self.assertEqual((ctl.call_args.args[0]["name"], ctl.call_args.args[1]), ("Toshiba", "on"))

    def test_activity_endpoint_accepts_toshiba_path_and_reports_sleep(self):
        with mock.patch.object(office.disks, "state", return_value=("standby", {"auto": True, "source": None})), \
                mock.patch.object(office.disks, "device_for", return_value="/dev/sdb1"), \
                mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                mock.patch.object(office, "scan_open_processes", side_effect=AssertionError("절전이면 안 부름")):
            resp = self.call("get", "/api/disks/activity", query_string={"path": "/mnt/toshiba"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual((data["state"], data["status"], data["status_label"], data["role"]),
                         ("standby", "sleep", "절전", "archive"))


class DiskHelperAndUiTest(unittest.TestCase):
    def test_helper_script_supports_videos_and_toshiba(self):
        text = (REPO_DIR / "scripts" / "linux" / "disk-power" / "myagent-disk").read_text(encoding="utf-8")
        for token in ("ssd)", "videos)", "backup)", "backup2)", "toshiba)",
                      "MP=/mnt/data1", "UNIT=mnt-data1", "MP=/mnt/data2", "UNIT=mnt-data2",
                      "MP=/mnt/backup1", "UNIT=mnt-backup1", "MP=/mnt/backup2", "UNIT=mnt-backup2",
                      "MP=/mnt/toshiba", "UNIT=mnt-toshiba", "BACKUP2_UUID", "VIDEOS_UUID", "TOSHIBA_UUID",
                      "SPIN_ON_UNMOUNT", '[ "$UUID" = "$MYPASSPORT_UUID" ]'):
            self.assertIn(token, text)
        r = subprocess.run(["bash", "-n", str(REPO_DIR / "scripts" / "linux" / "disk-power" / "myagent-disk")],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_install_script_knows_videos_and_toshiba_uuids(self):
        text = (REPO_DIR / "scripts" / "linux" / "disk-power" / "install.sh").read_text(encoding="utf-8")
        for token in ("SSD_UUID", "BACKUP2_UUID", "VIDEOS_UUID", "TOSHIBA_UUID",
                      "fstab_uuid /mnt/data1", "fstab_uuid /mnt/backup1", "fstab_uuid /mnt/data2",
                      "fstab_uuid /mnt/backup2", "fstab_uuid /mnt/toshiba"):
            self.assertIn(token, text)
        r = subprocess.run(["bash", "-n", str(REPO_DIR / "scripts" / "linux" / "disk-power" / "install.sh")],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_office_js_renders_five_storage_items_with_states_and_questions(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        start = js.index("function diskDetachOf(s) {")
        end = js.index("function diskMediaBadge", start)
        helpers = js[start:end]
        start = js.index("function diskButtons(s) {")
        end = js.index("// 디스크 목록 아래의", start)
        buttons_and_questions = js[start:end]
        start = js.index("function renderStorage(storage) {")
        end = js.index("\n// 디스크 줄에 붙는 속성", start)
        render = js[start:end]
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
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
function diskLineAttrs(s) { return s && s.path ? ` class="storage-line disk-activity-trigger" data-disk-path="${escapeHtml(s.path)}"` : ' class="storage-line"'; }
"""
        script = prelude + "\n" + helpers + "\n" + buttons_and_questions + "\n" + render + "\n" + r"""
const base = { path: '', connected: true, auto: false, total: null, used: null, free: null, usb: null, detach: { state: 'idle' } };
const storage = [
  { ...base, name: 'SSD', label: 'Data', role: 'data', path: '/mnt/ssd', state: 'on', state_label: '켜짐',
    total: 500e9, used: 100e9, free: 400e9, media_type: 'SD', media_label: 'SD 카드' },
  { ...base, name: 'Backup', label: 'Backup', role: 'backup', path: '/mnt/data', state: 'standby', state_label: '꺼짐 · 쓰면 켜짐',
    media_type: 'SSD', media_label: 'SSD' },
  { ...base, name: 'Videos', label: 'Videos', role: 'videos', path: '/mnt/pi4_videos', state: 'on', state_label: '켜짐',
    total: 500e9, used: 80e9, free: 420e9, media_type: 'SSD', media_label: 'SSD' },
  { ...base, name: 'Toshiba', label: 'Toshiba 3TB', role: 'archive', path: '/mnt/toshiba', state: 'standby', state_label: '절전',
    auto: true, sleepable: true, note: '백업 시에만 켜짐 (noauto)', media_type: 'HDD', media_label: 'HDD',
    total: 3000e9, used: 900e9, free: 2100e9 },
  { ...base, name: 'MyPassport', label: 'MyPassport', role: 'backup', path: '/mnt/mypassport', state: 'absent',
    state_label: '미연결', connected: false, auto: true, sleepable: true, media_type: 'HDD', media_label: 'HDD' },
];
renderStorage(storage);
const html = storageList.innerHTML;
const toshibaBtn = diskButtons(storage[3]);
const videosBtn = diskButtons(storage[2]);
const mypassportBtn = diskButtons(storage[4]);
const toshibaOnBtn = diskButtons({ ...storage[3], state: 'on', state_label: '켜짐', auto: false });
const qToshiba = diskQuestion('detach', storage[3]);
const qVideos = diskQuestion('detach', storage[2]);
JSON.stringify({ html, toshibaBtn, videosBtn, mypassportBtn, toshibaOnBtn, qToshiba, qVideos });
"""
        ctx = quickjs.Context()
        out = json.loads(ctx.eval(script))
        html = out["html"]
        for token in ("Data", "Backup", "Videos", "Toshiba 3TB", "MyPassport",
                      "절전", "백업 시에만 켜짐 (noauto)", "미연결",
                      'data-disk-path="/mnt/pi4_videos"', 'data-disk-path="/mnt/toshiba"',
                      'disk-media-badge hdd', 'disk-media-badge ssd'):
            self.assertIn(token, html)
        self.assertIn('data-action="on"', out["toshibaBtn"])
        self.assertIn('data-action="detach"', out["toshibaBtn"])
        self.assertIn('data-action="sleep"', out["toshibaOnBtn"])
        self.assertIn('data-action="detach"', out["toshibaOnBtn"])
        self.assertIn('data-action="detach"', out["videosBtn"])
        self.assertNotIn('data-action="sleep"', out["videosBtn"])
        self.assertEqual(out["mypassportBtn"], "")
        self.assertIn("백업 전용 디스크", out["qToshiba"])
        self.assertIn("동영상 보관 디스크", out["qVideos"])


if __name__ == "__main__":
    unittest.main()
