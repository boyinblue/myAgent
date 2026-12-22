#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📁 /mnt 드라이브 탐색(읽기 전용) API 회귀 테스트

- GET /api/disks/browse: 관리자 전용(미로그인 401, 비관리자 403 admin_required)
- /mnt 하위 디렉터리·마운트 정보·라벨·UUID·용량 반환
- path traversal(..)·심볼릭 링크 탈출·/mnt 밖 절대경로 차단
- 존재하지 않는 경로·파일 경로 404
- 읽기 전용 (lsblk 조회 외 어떤 변경 명령도 실행하지 않음)
- dashboard.html: 관리자에게만 /mnt 탐색 UI 렌더, 비관리자 HTML 비노출

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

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
from _login_helper import login_viewer, logout  # noqa: E402
import disks  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
UUID = "1234ABCD-5678-90EF-ABCD"


class DisksBrowseTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "mnt"
        self.root.mkdir()
        (self.root / "alpha").mkdir()
        self.backup = self.root / "backup_drive"
        self.backup.mkdir()
        (self.backup / "sub").mkdir()
        (self.root / "standby").mkdir()
        (self.root / "readme.txt").write_text("hello\n", encoding="utf-8")
        # /mnt 밖을 가리키는 심볼릭 링크(탈출 시도)와 /mnt 안을 가리키는 링크
        self.outside = base / "outside_secret"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("top secret\n", encoding="utf-8")
        try:
            os.symlink(self.outside, self.root / "escape")
            os.symlink(self.root / "alpha", self.root / "link_inside")
            self.symlinks_ok = True
        except (OSError, NotImplementedError):
            self.symlinks_ok = False
        # mountinfo: backup_drive 만 실제 마운트(ext4), standby 는 automount(autofs)만
        self.mountinfo = base / "mountinfo"
        self.mountinfo.write_text(
            "36 35 0:31 / {mp} rw,relatime shared:1 - autofs systemd-1 rw\n".format(mp=self.root / "standby") +
            "37 35 8:1 / {mp} rw,relatime shared:1 - ext4 /dev/sda1 rw\n".format(mp=self.backup),
            encoding="utf-8",
        )
        self.lsblk = {
            str(self.backup): {"label": "Backup HDD", "uuid": UUID, "fstype": "ext4",
                               "size": 500107862016, "device": "/dev/sda1"},
        }
        p = mock.patch.dict(os.environ, {disks.DISK_BROWSE_ROOT_ENV: str(self.root)})
        p.start()
        self.addCleanup(p.stop)
        for target, value in ((disks, "MOUNTINFO_PATH"),):
            p = mock.patch.object(target, value, self.mountinfo)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(disks, "lsblk_table", return_value=self.lsblk)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(disks, "_dev_link_map", return_value={})
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def get(self, path, **kw):
        return self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)


class DisksBrowseApiTest(DisksBrowseTestBase):
    def test_anonymous_gets_401_and_non_admin_gets_403(self):
        self.make_admin(True)
        logout(self.client)
        resp = self.get("/api/disks/browse")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        resp = self.get("/api/disks/browse")
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json() or {}
        self.assertEqual(data.get("code"), "admin_required")
        self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_admin_lists_root_with_mount_metadata(self):
        self.make_admin(True)
        resp = self.get("/api/disks/browse")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["root"], str(self.root.resolve()))
        self.assertEqual(data["path"], str(self.root.resolve()))
        self.assertIsNone(data["parent"])
        by_name = {e["name"]: e for e in data["entries"]}

        backup = by_name["backup_drive"]
        self.assertTrue(backup["is_dir"])
        self.assertTrue(backup["mounted"])
        self.assertEqual(backup["fs_uuid"], UUID)
        self.assertEqual(backup["label"], "Backup HDD")
        self.assertEqual(backup["fstype"], "ext4")
        self.assertEqual(backup["size_bytes"], 500107862016)
        self.assertIsInstance(backup["free_bytes"], int)
        self.assertGreaterEqual(backup["free_bytes"], 0)
        self.assertEqual(backup["path"], str(self.backup.resolve()))

        alpha = by_name["alpha"]
        self.assertTrue(alpha["is_dir"])
        self.assertFalse(alpha["mounted"])
        self.assertIsNone(alpha["fs_uuid"])
        self.assertIsNone(alpha["label"])
        self.assertIsNone(alpha["size_bytes"])
        self.assertIsNone(alpha["free_bytes"])
        self.assertIsNone(alpha["fstype"])

        # autofs(automount 대기)만 있는 standby 는 아직 마운트된 것이 아님
        self.assertFalse(by_name["standby"]["mounted"])
        self.assertIsNone(by_name["standby"]["fstype"])

        # 파일도 is_dir=False 로 내려오고, 디렉터리가 먼저 정렬됩니다
        self.assertFalse(by_name["readme.txt"]["is_dir"])
        names = [e["name"] for e in data["entries"]]
        self.assertLess(names.index("alpha"), names.index("readme.txt"))

        # /mnt 밖을 가리키는 심볼릭 링크는 목록에 나오지 않습니다
        if self.symlinks_ok:
            self.assertNotIn("escape", by_name)
            self.assertIn("link_inside", by_name)

    def test_subdirectory_and_relative_path_return_parent(self):
        self.make_admin(True)
        sub = self.backup / "sub"
        resp = self.get(f"/api/disks/browse?path={sub}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["path"], str(sub.resolve()))
        self.assertEqual(data["parent"], str(self.backup.resolve()))
        self.assertEqual(data["entries"], [])

        resp = self.get("/api/disks/browse?path=alpha")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["path"], str((self.root / "alpha").resolve()))

    def test_mounted_entry_falls_back_to_lsblk_without_mountinfo(self):
        # mountinfo 를 읽을 수 없어도 lsblk 가 마운트 위치를 알려 주면 mounted 로 표시
        with mock.patch.object(disks, "MOUNTINFO_PATH", Path(self.tmp.name) / "no-such-mountinfo"):
            data = disks.browse_dir("", root=self.root, mountinfo=Path(self.tmp.name) / "missing")
        by_name = {e["name"]: e for e in data["entries"]}
        self.assertTrue(by_name["backup_drive"]["mounted"])
        self.assertEqual(by_name["backup_drive"]["fs_uuid"], UUID)
        self.assertEqual(by_name["backup_drive"]["label"], "Backup HDD")
        self.assertFalse(by_name["alpha"]["mounted"])

    def test_traversal_and_symlink_escape_are_blocked(self):
        self.make_admin(True)
        outside_name = str(self.outside.resolve())
        bad = [
            ("../outside_secret", 400, "invalid_path"),
            ("alpha/../../outside_secret", 400, "invalid_path"),
            (f"{self.root}/../outside_secret", 400, "invalid_path"),
            ("/etc", 403, "outside_root"),
            ("/etc/passwd", 403, "outside_root"),
            (f"{self.root}/../etc", 400, "invalid_path"),
            ("/mnt", 403, "outside_root"),
            ("alpha/..\\..", 400, "invalid_path"),
        ]
        for path, status, code in bad:
            with self.subTest(path=path):
                resp = self.get("/api/disks/browse", query_string={"path": path})
                self.assertEqual(resp.status_code, status, resp.get_data(as_text=True)[:200])
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), code)
                self.assertNotIn("secret.txt", resp.get_data(as_text=True))
                self.assertNotIn("passwd", resp.get_data(as_text=True))
                self.assertNotIn(outside_name, resp.get_data(as_text=True))

        # URL 인코딩된 .. 도 Flask 가 디코딩한 뒤 막힙니다
        resp = self.client.get("/api/disks/browse?path=..%2F..%2Fetc")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual((resp.get_json() or {}).get("code"), "invalid_path")
        # NUL 문자가 들어간 경로는 함수에서 거절합니다
        with self.assertRaises(disks.DiskBrowseError) as ctx:
            disks.browse_dir("alpha\x00beta", root=self.root)
        self.assertEqual(ctx.exception.status, 400)

        if self.symlinks_ok:
            resp = self.get("/api/disks/browse", query_string={"path": str(self.root / "escape")})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual((resp.get_json() or {}).get("code"), "outside_root")
            self.assertNotIn("secret.txt", resp.get_data(as_text=True))
            # 심볼릭 링크를 거쳐 하위 경로를 요청해도 막힙니다
            resp = self.get("/api/disks/browse", query_string={"path": str(self.root / "escape" / "secret.txt")})
            self.assertIn(resp.status_code, (403, 404))
            self.assertNotIn("top secret", resp.get_data(as_text=True))

    def test_browse_dir_function_rejects_traversal_directly(self):
        with self.assertRaises(disks.DiskBrowseError) as ctx:
            disks.browse_dir("../etc", root=self.root)
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(disks.DiskBrowseError) as ctx:
            disks.browse_dir("/etc", root=self.root)
        self.assertEqual(ctx.exception.status, 403)

    def test_nonexistent_or_file_path_returns_404(self):
        self.make_admin(True)
        for path in (str(self.root / "no_such_dir"), str(self.root / "readme.txt")):
            with self.subTest(path=path):
                resp = self.get("/api/disks/browse", query_string={"path": path})
                self.assertEqual(resp.status_code, 404)
                self.assertEqual((resp.get_json() or {}).get("code"), "not_found")

    def test_missing_root_returns_404(self):
        self.make_admin(True)
        with mock.patch.dict(os.environ, {disks.DISK_BROWSE_ROOT_ENV: str(Path(self.tmp.name) / "absent")}):
            resp = self.get("/api/disks/browse")
        self.assertEqual(resp.status_code, 404)

    def test_env_root_and_explicit_root_argument(self):
        self.assertEqual(disks.browse_root(), self.root)
        data = disks.browse_dir("", root=self.root, mountinfo=self.mountinfo, lsblk={})
        names = [e["name"] for e in data["entries"]]
        self.assertIn("alpha", names)
        # 마운트 정보는 mountinfo 에서 오고 lsblk 가 없으면 label/UUID 는 None
        backup = next(e for e in data["entries"] if e["name"] == "backup_drive")
        self.assertTrue(backup["mounted"])
        self.assertEqual(backup["fstype"], "ext4")
        self.assertIsNone(backup["fs_uuid"])


class DisksBrowseReadOnlyTest(unittest.TestCase):
    def test_lsblk_table_parses_nested_devices_and_fails_safe(self):
        payload = {
            "blockdevices": [
                {"name": "sda", "label": None, "uuid": None, "fstype": None, "size": "500107862016",
                 "mountpoint": None, "children": [
                     {"name": "sda1", "label": "Backup HDD", "uuid": UUID, "fstype": "ext4",
                      "size": "500105249280", "mountpoint": "/mnt/backup_drive", "children": []},
                 ]},
            ]
        }
        done = mock.Mock(returncode=0, stdout=json.dumps(payload))
        with mock.patch.object(disks.subprocess, "run", return_value=done) as run:
            table = disks.lsblk_table()
        args = run.call_args.args[0]
        self.assertEqual(args[:2], ["lsblk", "-J"])
        self.assertIn("/mnt/backup_drive", table)
        self.assertEqual(table["/mnt/backup_drive"]["uuid"], UUID)
        self.assertEqual(table["/mnt/backup_drive"]["label"], "Backup HDD")
        self.assertEqual(table["/mnt/backup_drive"]["size"], 500105249280)
        self.assertEqual(table["/mnt/backup_drive"]["device"], "/dev/sda1")

        for bad in (mock.Mock(returncode=1, stdout="", stderr="err"),
                    mock.Mock(returncode=0, stdout="not json", stderr=""),
                    OSError("lsblk missing")):
            with self.subTest(bad=bad):
                if isinstance(bad, OSError):
                    with mock.patch.object(disks.subprocess, "run", side_effect=bad):
                        self.assertEqual(disks.lsblk_table(), {})
                else:
                    with mock.patch.object(disks.subprocess, "run", return_value=bad):
                        self.assertEqual(disks.lsblk_table(), {})

    def test_browse_never_runs_mount_or_format_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mnt"
            (root / "a").mkdir(parents=True)
            with mock.patch.object(disks.subprocess, "run") as run:
                data = disks.browse_dir("", root=root, mountinfo=Path(tmp) / "none", lsblk={})
            self.assertEqual([e["name"] for e in data["entries"]], ["a"])
            run.assert_not_called()   # lsblk 를 주입했을 때는 어떤 하위 프로세스도 실행하지 않음
        # 읽기 전용 탐색 함수에 변경 명령 문자열이 없습니다
        source = Path(disks.__file__).read_text(encoding="utf-8")
        section = source[source.index("def browse_root"):]
        for forbidden in ("umount", "mkfs", "mount -", "shutil.rmtree", "os.remove", "unlink("):
            self.assertNotIn(forbidden, section, f"읽기 전용 탐색 코드에 {forbidden} 가 있습니다")


class DisksBrowseTemplateTest(unittest.TestCase):
    @staticmethod
    def _render(is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            return render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)

    @staticmethod
    def _body_markup(html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_admin_html_has_mnt_browse_ui_inside_admin_block(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        body = self._body_markup(self._render(True))
        for needle in ('id="backupDiskBrowseBtn"', "📁 /mnt 탐색", 'id="backupDiskBrowse"',
                       'id="backupDiskBrowseUp"', 'id="backupDiskBrowseList"', 'id="backupDiskPath"',
                       'id="backupDiskLabel"', 'id="backupDiskUuid"'):
            self.assertIn(needle, body, f"관리자 화면에 {needle} 가 없습니다")
        idx = template.index('id="backupDiskBrowseBtn"')
        open_if = template.rfind("{% if is_admin_user %}", 0, idx)
        close_if = template.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if, "/mnt 탐색 UI 가 관리자 블록 안에 없습니다")

    def test_non_admin_html_has_no_mnt_browse_ui(self):
        body = self._body_markup(self._render(False))
        for needle in ('id="backupDiskBrowseBtn"', "/mnt 탐색", 'id="backupDiskBrowse"',
                       'id="backupDiskPath"', 'id="backupDiskLabel"', 'id="backupDiskUuid"'):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 남아 있습니다")

    def test_backup_js_wires_browse_to_inputs(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        for needle in ("/api/disks/browse", "backupDiskBrowseBtn", "backupDiskBrowseUp", "backupDiskBrowseList",
                       "backupDiskPath", "backupDiskLabel", "backupDiskUuid", "data-browse-open",
                       "data-browse-select"):
            self.assertIn(needle, js, f"backup.js 에 {needle} 가 없습니다")


if __name__ == "__main__":
    unittest.main()
