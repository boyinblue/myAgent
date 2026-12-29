#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""☁️ Cloud 백업 정지 — POST /api/office/cloud/stop · systemctl --user stop(--no-block) · office.js UI 배선

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_cloud_stop.py' -v
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import disk_backup  # noqa: E402
import disk_detach  # noqa: E402
import drive_backup  # noqa: E402
import office  # noqa: E402
import staff_hold  # noqa: E402


class CloudStopApiBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.locked = set()
        self.active_units = set()
        self.commands = []

        def fake_run(cmd, **kw):
            self.commands.append(list(cmd))
            if "is-active" in cmd:
                unit = cmd[-1] if cmd else ""
                return mock.Mock(returncode=0 if unit in self.active_units else 3,
                                 stdout="active\n" if unit in self.active_units else "inactive\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        for p in (
            mock.patch.object(staff_hold, "STORE_FILE", self.root / "staff_hold.json"),
            mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json"),
            mock.patch.object(office, "_is_locked", side_effect=lambda path, fallback=None: path in self.locked),
            mock.patch.object(office, "_wsl_toshiba_running",
                              side_effect=lambda: office.WSL_TOSHIBA_LOCK in self.locked),
            mock.patch.object(office, "_unit_active", side_effect=lambda unit: unit in self.active_units),
            mock.patch.object(office.subprocess, "run", side_effect=fake_run),
            mock.patch.object(office, "_cache", {"at": 0.0, "data": None}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.admin(True)

    def admin(self, on):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def stop(self, target):
        return self.client.post("/api/office/cloud/stop", json={"target": target})

    def stop_commands(self):
        return [c for c in self.commands if "stop" in c]


class CloudStopApiTest(CloudStopApiBase):
    def test_requires_login_and_admin(self):
        logout(self.client)
        r = self.stop("all")
        self.assertEqual((r.status_code, r.get_json().get("code")), (401, "login_required"))
        login_viewer(self.client)
        self.admin(False)
        r = self.stop("all")
        self.assertEqual((r.status_code, r.get_json().get("code")), (403, "admin_required"))
        self.assertEqual(self.stop_commands(), [])
        self.admin(True)
        self.assertEqual(self.stop("bogus").status_code, 400)

    def test_stop_drive_backup_requests_systemctl_stop_no_block(self):
        self.locked.add(drive_backup.LOCK)
        r = self.stop("drive_backup")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["success"])
        self.assertEqual([s["target"] for s in data["stopped"]], ["drive_backup"])
        self.assertEqual(data["stopped"][0]["unit"], "myagent-drive-backup.service")
        self.assertIn("myagent-drive-job.service", data["stopped"][0]["units"])
        cmds = self.stop_commands()
        self.assertIn(["systemctl", "--user", "stop", "--no-block", "myagent-drive-backup.service"], cmds)
        self.assertIn(["systemctl", "--user", "stop", "--no-block", "myagent-drive-job.service"], cmds)
        self.assertNotIn(["systemctl", "--user", "stop", "--no-block", "myagent-disk-backup.service"], cmds)
        self.assertNotIn(["systemctl", "--user", "stop", "--no-block", "wsl-toshiba-backup.service"], cmds)
        self.assertIn("Drive", data["message"])

    def test_stop_all_stops_every_running_backup(self):
        self.locked.update({disk_backup.LOCK, drive_backup.LOCK, office.WSL_TOSHIBA_LOCK})
        r = self.stop("all")
        self.assertEqual(r.status_code, 200)
        stopped = r.get_json()["stopped"]
        self.assertEqual({s["target"] for s in stopped}, {"disk_backup", "drive_backup", "wsl_toshiba"})
        cmds = self.stop_commands()
        for unit in ("myagent-disk-backup.service", "myagent-drive-backup.service", "wsl-toshiba-backup.service"):
            self.assertIn(["systemctl", "--user", "stop", "--no-block", unit], cmds)

    def test_stop_wsl_target_only(self):
        self.locked.add(office.WSL_TOSHIBA_LOCK)
        r = self.stop("wsl_toshiba")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([s["unit"] for s in r.get_json()["stopped"]], ["wsl-toshiba-backup.service"])
        self.assertEqual(self.stop_commands(),
                         [["systemctl", "--user", "stop", "--no-block", "wsl-toshiba-backup.service"]])

    def test_unit_active_without_lock_counts_as_running(self):
        self.active_units.add("myagent-disk-backup.service")
        r = self.stop("disk_backup")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([s["target"] for s in r.get_json()["stopped"]], ["disk_backup"])
        cmds = self.stop_commands()
        self.assertIn(["systemctl", "--user", "stop", "--no-block", "myagent-disk-backup.service"], cmds)
        # 잠금 없이 유닛만 돌 때는 임시 유닛(myagent-drive-job)까지 멈추지 않습니다
        self.assertNotIn(["systemctl", "--user", "stop", "--no-block", "myagent-drive-job.service"], cmds)

    def test_nothing_running_returns_empty_200(self):
        r = self.stop("all")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data["stopped"], [])
        self.assertIn("실행 중인 백업이 없습니다", data["message"])
        self.assertEqual(self.stop_commands(), [])

    def test_cloud_view_exposes_hold_and_drive_status(self):
        staff_hold.hold("cloud", "pause")
        with mock.patch.object(drive_backup, "read_json", return_value={
                "state": "running", "step": "글 이미지 올리는 중", "percent": 42}):
            self.locked.add(drive_backup.LOCK)
            view = office._disk_backup_view()
        self.assertEqual(view["hold"]["mode"], "pause")
        self.assertTrue(view["drive"]["running"])
        self.assertEqual((view["drive"]["service"], view["drive"]["state"]), ("myagent-drive-backup", "running"))
        self.assertEqual(view["drive"]["percent"], 42)


class CloudStopUiTest(unittest.TestCase):
    @staticmethod
    def _extract(js, start_marker, end_marker):
        start = js.index(start_marker)
        end = js.index(end_marker, start)
        return js[start:end]

    def setUp(self):
        self.js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")

    def test_office_js_wires_cloud_hold_and_stop_button(self):
        js = self.js
        self.assertIn("/api/office/cloud/stop", js)
        self.assertIn("data-cloud-stop", js)
        self.assertIn("data-cloud-stop=", js)
        self.assertIn("stopCloud(", js)
        self.assertIn("window.confirm", js)
        # Cloud 일시 멈추기·퇴근은 다른 직원과 같은 공통 hold 배선(버튼)을 씁니다
        self.assertIn("data-report-hold=\"pause\"", js)
        self.assertIn("data-report-hold=\"off\"", js)
        self.assertIn("임시 멈추기", js)
        self.assertIn("다시 일하기", js)
        self.assertIn("fetch('/api/office/hold'", js)
        self.assertIn("const cloudStopBtn = ev.target.closest('[data-cloud-stop]');", js)

    def test_cloud_popup_renders_stop_buttons_only_when_running(self):
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        region = self._extract(self.js, "function cloudWorkHtml(s) {", "function guardWorkHtml(s) {")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const whenText = (iso) => iso ? '12/29 12:40' : '';
const sizeText = (n) => `${Math.round(n / 1e9)}GB`;
"""
        eval_tail = r"""
const running = cloudWorkHtml({ key: 'cloud', disk_backup: { configured: true, state: 'running',
  second: { label: 'MyPassport', configured: true, state: 'running' },
  drive: { label: 'Google Drive 백업', running: true, percent: 42, step: '글 이미지 올리는 중', last_ok: '2026-12-29T12:40:17' },
  pc_backup: { label: 'PC 외장하드 백업', service: 'wsl_toshiba_backup', running: true, last_at: '2026-12-29T15:30:00+09:00' } } });
const idle = cloudWorkHtml({ key: 'cloud', disk_backup: { configured: true, state: 'done',
  drive: { label: 'Google Drive 백업', running: false, last_ok: '2026-12-29T12:40:17' },
  pc_backup: { label: 'PC 외장하드 백업', running: false, last_at: '2026-12-29T15:30:00+09:00' } } });
JSON.stringify({ running, idle });
"""
        out = __import__("json").loads(ctx.eval(prelude + region + eval_tail))
        running, idle = out["running"], out["idle"]
        self.assertIn('data-cloud-stop="disk_backup"', running)
        self.assertIn('data-cloud-stop="drive_backup"', running)
        self.assertIn('data-cloud-stop="wsl_toshiba"', running)
        self.assertIn('data-cloud-stop="all"', running)
        self.assertIn("지금 정지", running)
        self.assertIn("⏹ 정지", running)
        self.assertIn("42%", running)
        self.assertIn("글 이미지 올리는 중", running)
        self.assertNotIn("data-cloud-stop=", idle)


if __name__ == "__main__":
    unittest.main()
