#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⚙️ 백업 드라이브 설정 웹 UI — API·검증·config.json 저장·환경변수 우선·자동 백업 스킵 회귀 테스트

1) tools/drive_backup.py: config.json drive_backup 섹션 읽기/원자적 저장, 환경변수 우선,
   remote/정수/실수/bool 검증, enabled=false 일 때 backup --auto 정상 스킵, rclone listremotes 목록
2) web-dashboard: GET/PUT /api/backup/config · GET/PUT /api/disks/config
   — 관리자 전용(비관리자 403 admin_required), rclone 없이도 설정 가능, 검증 실패 400
   — 저장 직후 drive_backup 모듈 전역(REMOTE·KEEP_DAYS 등)에 반영
3) tools/disks.py: 외장 Backup 디스크(photo_index.backup) label·path·fs_uuid 검증·저장 (디스크 작업 없음)
4) dashboard.html: 비관리자 HTML 에서 백업 패널·⚙️ 설정 패널 완전 비노출, 관리자에게만 렌더

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disks  # noqa: E402
import drive_backup as drive  # noqa: E402
import office  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
CONFIG_LABELS = {"remote": "Google Drive 경로", "keep_days": "보관 일수", "keep_safety": "안전 사본",
                 "shrink_limit": "급감 보호 비율", "phone_quiet_min": "대기", "enabled": "자동 백업"}


def write_config(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def base_config():
    return {
        "photo_ai": {"base_url": "http://192.168.0.52:8770/v1", "model": ""},
        "photo_index": {
            "db": "./archive/photo_index.db",
            "media": [{"name": "SSD", "label": "Data", "path": "/mnt/ssd", "fs_uuid": "SSD-UUID"}],
            "backup": {"label": "Backup", "path": "", "fs_uuid": ""},
        },
        "log_level": "INFO",
    }


class BackupConfigTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        write_config(self.cfg_path, base_config())
        self.addCleanup(drive.apply_settings)
        p = mock.patch.object(drive, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(disks, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        # 시험 환경에 남아 있을 수 있는 백업 관련 환경변수를 비워 둡니다
        env = mock.patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        for name in drive.ENV_NAMES.values():
            os.environ.pop(name, None)
        drive.apply_settings()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def raw_config(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))

    def tmp_leftovers(self):
        return [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")]

    def valid_drive_payload(self, **over):
        payload = {
            "remote": "gdrive:[Projects]/myAgent_archive",
            "keep_days": 30,
            "keep_safety": 5,
            "shrink_limit": 0.5,
            "phone_quiet_min": 10,
            "enabled": False,
        }
        payload.update(over)
        return payload


class DriveBackupConfigApiTest(BackupConfigTestBase):
    def test_get_defaults_without_section_and_without_rclone(self):
        self.make_admin(True)
        with mock.patch.object(drive.shutil, "which", return_value=None):
            resp = self.call("get", "/api/backup/config")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["config"], drive.DEFAULTS)
        self.assertEqual(data["defaults"], drive.DEFAULTS)
        self.assertEqual(data["env_overrides"], {})
        self.assertEqual(data["remotes"], [])
        self.assertFalse(data["rclone_available"])

    def test_get_lists_rclone_remotes_when_available(self):
        self.make_admin(True)
        with mock.patch.object(drive.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(drive, "list_remotes", return_value=["gdrive", "backup"]):
            resp = self.call("get", "/api/backup/config")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["remotes"], ["gdrive", "backup"])
        self.assertTrue(data["rclone_available"])

    def test_list_remotes_parses_rclone_output_and_fails_safe(self):
        done = mock.Mock(returncode=0, stdout="gdrive:\nmyremote: \n\n")
        with mock.patch.object(drive.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(drive.subprocess, "run", return_value=done) as run:
            self.assertEqual(drive.list_remotes(), ["gdrive", "myremote"])
        self.assertEqual(run.call_args.args[0], ["rclone", "listremotes"])
        with mock.patch.object(drive.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(drive.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="err")):
            self.assertEqual(drive.list_remotes(), [])
        with mock.patch.object(drive.shutil, "which", return_value=None):
            self.assertEqual(drive.list_remotes(), [])
        with mock.patch.object(drive.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(drive.subprocess, "run", side_effect=OSError("no rclone")):
            self.assertEqual(drive.list_remotes(), [])

    def test_non_admin_gets_403_for_config_and_disks_endpoints(self):
        self.make_admin(False)
        for method, path, body in (
            ("get", "/api/backup/config", None),
            ("put", "/api/backup/config", self.valid_drive_payload()),
            ("get", "/api/disks/config", None),
            ("put", "/api/disks/config", {"label": "Backup", "path": "/mnt/backup", "fs_uuid": ""}),
        ):
            with self.subTest(method=method, path=path):
                kw = {} if body is None else {"json": body}
                resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 403)
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertNotIn("drive_backup", self.raw_config())

    def test_admin_put_saves_atomically_keeps_other_sections_and_applies_immediately(self):
        self.make_admin(True)
        payload = self.valid_drive_payload()
        resp = self.call("put", "/api/backup/config", json=payload)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["config"], payload)
        # 저장 직후 drive_backup 모듈 전역에 반영 (다른 함수들이 바로 새 값 사용)
        self.assertEqual(drive.REMOTE, payload["remote"])
        self.assertEqual(drive.KEEP_DAYS, 30)
        self.assertEqual(drive.KEEP_SAFETY, 5)
        self.assertAlmostEqual(drive.SHRINK_LIMIT, 0.5)
        self.assertEqual(drive.PHONE_QUIET_MIN, 10)
        self.assertFalse(drive.AUTO_ENABLED)
        # 파일: drive_backup 섹션만 추가되고 기존 섹션은 그대로, 임시 파일 없음
        raw = self.raw_config()
        self.assertEqual(raw["drive_backup"], payload)
        self.assertEqual(raw["photo_ai"], base_config()["photo_ai"])
        self.assertEqual(raw["photo_index"], base_config()["photo_index"])
        self.assertEqual(raw["log_level"], "INFO")
        self.assertEqual(self.tmp_leftovers(), [])
        # GET 도 같은 값
        self.assertEqual(self.call("get", "/api/backup/config").get_json()["config"], payload)

    def test_partial_put_keeps_other_saved_values(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json=self.valid_drive_payload())
        resp = self.call("put", "/api/backup/config", json={"keep_days": 7})
        self.assertEqual(resp.status_code, 200)
        cfg = resp.get_json()["config"]
        self.assertEqual(cfg["keep_days"], 7)
        self.assertEqual(cfg["keep_safety"], 5)
        self.assertEqual(cfg["remote"], "gdrive:[Projects]/myAgent_archive")
        self.assertFalse(cfg["enabled"])
        self.assertEqual(drive.KEEP_DAYS, 7)

    def test_numeric_strings_are_accepted_and_normalized(self):
        self.make_admin(True)
        resp = self.call("put", "/api/backup/config", json={"keep_days": "12", "shrink_limit": "0.85",
                                                           "phone_quiet_min": "0", "enabled": "true"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        cfg = resp.get_json()["config"]
        self.assertEqual(cfg["keep_days"], 12)
        self.assertEqual(cfg["shrink_limit"], 0.85)
        self.assertEqual(cfg["phone_quiet_min"], 0)
        self.assertIs(cfg["enabled"], True)

    def test_validation_failures_return_400_and_do_not_touch_config(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json=self.valid_drive_payload())
        before = self.cfg_path.read_text(encoding="utf-8")
        bad_payloads = [
            {"remote": ""}, {"remote": "   "}, {"remote": "gdrive"}, {"remote": "gdrive:"},
            {"remote": "gdrive:bad path"}, {"remote": "gdrive:../escape"}, {"remote": "gdrive:a;rm -rf /"},
            {"remote": "gdrive:a|b"}, {"remote": "gdrive:a&b"}, {"remote": "gdrive:a$(id)"},
            {"remote": "gdrive:a`id`"}, {"remote": "gdrive:a>b"}, {"remote": "gdrive:a<b"},
            {"remote": 'gdrive:a"b'}, {"remote": "gdrive:a'b"}, {"remote": "gdrive:a*b"},
            {"remote": "gdrive:a?b"}, {"remote": "gdrive:a(b)"}, {"remote": "gdrive:a\\b"},
            {"remote": "gdrive:line\nbreak"}, {"remote": 123}, {"remote": None},
            {"keep_days": 0}, {"keep_days": 366}, {"keep_days": "soon"}, {"keep_days": 14.5},
            {"keep_days": True}, {"keep_days": None},
            {"keep_safety": 0}, {"keep_safety": 21}, {"keep_safety": True},
            {"shrink_limit": 0.05}, {"shrink_limit": 1.01}, {"shrink_limit": 0}, {"shrink_limit": "x"},
            {"shrink_limit": True}, {"shrink_limit": None},
            {"phone_quiet_min": -1}, {"phone_quiet_min": 121}, {"phone_quiet_min": "x"},
            {"enabled": "maybe"}, {"enabled": 2}, {"enabled": None},
            {"unknown_key": 1}, {"remote": "gdrive:ok", "keep_days": 999},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                resp = self.call("put", "/api/backup/config", json=bad)
                self.assertEqual(resp.status_code, 400, f"{bad} → {resp.status_code} {resp.get_data(as_text=True)[:160]}")
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "invalid_config")
                self.assertTrue(data.get("error"))
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.tmp_leftovers(), [])
        # 비객체 본문
        for body in ([], "text", 5):
            resp = self.call("put", "/api/backup/config", json=body)
            self.assertEqual(resp.status_code, 400)

    def test_remote_accepts_real_world_paths(self):
        self.make_admin(True)
        for remote in ("gdrive:[Projects]/myAgent_archive", "gdrive:myAgent_archive",
                       "gdrive:/Projects/myAgent_archive", "my-remote_1.2:[백업]/myAgent_archive"):
            with self.subTest(remote=remote):
                resp = self.call("put", "/api/backup/config", json={"remote": remote})
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:160])
                self.assertEqual(drive.REMOTE, remote)

    def test_environment_variable_takes_precedence_over_saved_config(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json=self.valid_drive_payload())
        with mock.patch.dict(os.environ, {
            "MYAGENT_BACKUP_REMOTE": "gdrive:from_env",
            "MYAGENT_BACKUP_KEEP_DAYS": "99",
            "MYAGENT_BACKUP_ENABLED": "false",
        }):
            resp = self.call("get", "/api/backup/config")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data["config"]["remote"], "gdrive:from_env")
            self.assertEqual(data["config"]["keep_days"], 99)
            self.assertIs(data["config"]["enabled"], False)
            self.assertEqual(data["config"]["keep_safety"], 5)   # 환경변수 없는 항목은 저장값
            self.assertEqual(data["env_overrides"], {
                "remote": "MYAGENT_BACKUP_REMOTE",
                "keep_days": "MYAGENT_BACKUP_KEEP_DAYS",
                "enabled": "MYAGENT_BACKUP_ENABLED",
            })
            cfg = drive.apply_settings()
            self.assertEqual(cfg["remote"], "gdrive:from_env")
            self.assertEqual(drive.REMOTE, "gdrive:from_env")
            self.assertEqual(drive.KEEP_DAYS, 99)
            self.assertFalse(drive.AUTO_ENABLED)
            # 환경변수가 있는 상태에서 저장해도 파일에는 저장값이 남고, 유효값은 그대로 적용
            resp = self.call("put", "/api/backup/config", json={"remote": "gdrive:from_config"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["config"]["remote"], "gdrive:from_env")
            self.assertEqual(self.raw_config()["drive_backup"]["remote"], "gdrive:from_config")

    def test_invalid_environment_variable_is_ignored(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json=self.valid_drive_payload())
        with mock.patch.dict(os.environ, {"MYAGENT_BACKUP_KEEP_DAYS": "not-a-number"}):
            cfg = drive.current_settings()
            self.assertEqual(cfg["keep_days"], 30)
            data = self.call("get", "/api/backup/config").get_json()
            self.assertEqual(data["env_overrides"], {})

    def test_api_backup_exposes_effective_keep_days_and_auto_enabled(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json=self.valid_drive_payload())
        with mock.patch.object(drive.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(drive, "current_status", return_value={"state": "idle"}), \
                mock.patch.object(drive, "last_restore", return_value=(None, None)), \
                mock.patch.object(drive, "points", return_value=[]):
            resp = self.call("get", "/api/backup")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["keep_days"], 30)
        self.assertIs(data["auto_enabled"], False)

    def test_enabled_false_auto_backup_skips_with_message_and_manual_still_runs(self):
        self.make_admin(True)
        self.call("put", "/api/backup/config", json={"enabled": False})
        drive.apply_settings()
        buf = io.StringIO()
        with mock.patch.object(drive, "refresh_points", side_effect=AssertionError("자동 백업이 꺼져 있으면 Drive 를 건드리지 않습니다")), \
                redirect_stdout(buf):
            drive.cmd_backup(auto=True)
        self.assertIn("건너뜁니다", buf.getvalue())

        # CLI `backup --auto` 도 정상 종료(0)하며 cmd_backup(force=False, auto=True) 을 부릅니다
        with mock.patch.object(sys, "argv", ["drive_backup.py", "backup", "--auto"]), \
                mock.patch.object(drive, "cmd_backup") as cmd:
            code = drive.main()
        self.assertEqual(code, 0)
        cmd.assert_called_once_with(False, True)

        # enabled=false 라도 사람이 누른 수동 백업(auto=False)은 진행합니다
        class Started(Exception):
            pass
        with mock.patch.object(drive, "job", side_effect=Started()):
            with self.assertRaises(Started):
                drive.cmd_backup(auto=False)

    def test_cli_auto_skip_when_disabled_end_to_end(self):
        write_config(self.cfg_path, {**base_config(), "drive_backup": {
            "remote": "gdrive:test", "keep_days": 14, "keep_safety": 3, "shrink_limit": 0.7,
            "phone_quiet_min": 5, "enabled": False}})
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["drive_backup.py", "backup", "--auto"]), \
                mock.patch.object(drive, "refresh_points", side_effect=AssertionError("must not run")), \
                redirect_stdout(buf):
            code = drive.main()
        self.assertEqual(code, 0)
        self.assertIn("자동 백업이 꺼져 있어 건너뜁니다", buf.getvalue())


class DiskBackupConfigApiTest(BackupConfigTestBase):
    def test_get_defaults(self):
        self.make_admin(True)
        resp = self.call("get", "/api/disks/config")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"config": {"label": "Backup", "path": "", "fs_uuid": ""},
                                           "defaults": {"label": "Backup", "path": "", "fs_uuid": ""},
                                           "configured": False})

    def test_admin_put_saves_disk_config_and_preserves_photo_index(self):
        self.make_admin(True)
        payload = {"label": "Backup HDD", "path": "/mnt/backup/", "fs_uuid": "1234ABCD-5678"}
        resp = self.call("put", "/api/disks/config", json=payload)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["config"], {"label": "Backup HDD", "path": "/mnt/backup", "fs_uuid": "1234ABCD-5678"})
        self.assertTrue(data["configured"])
        raw = self.raw_config()
        self.assertEqual(raw["photo_index"]["backup"],
                         {"label": "Backup HDD", "path": "/mnt/backup", "fs_uuid": "1234ABCD-5678"})
        self.assertEqual(raw["photo_index"]["media"], base_config()["photo_index"]["media"])
        self.assertEqual(raw["photo_index"]["db"], "./archive/photo_index.db")
        self.assertEqual(raw["photo_ai"], base_config()["photo_ai"])
        self.assertEqual(self.tmp_leftovers(), [])
        # 일부만 보내도 나머지 유지, 빈 경로는 해제
        resp = self.call("put", "/api/disks/config", json={"path": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["config"], {"label": "Backup HDD", "path": "", "fs_uuid": "1234ABCD-5678"})
        self.assertFalse(resp.get_json()["configured"])

    def test_label_empty_falls_back_to_default(self):
        self.make_admin(True)
        resp = self.call("put", "/api/disks/config", json={"label": "   "})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["config"]["label"], "Backup")

    def test_invalid_disk_config_returns_400_and_keeps_file(self):
        self.make_admin(True)
        before = self.cfg_path.read_text(encoding="utf-8")
        bad_payloads = [
            {"path": "mnt/backup"}, {"path": "/"}, {"path": "/mnt/../etc"}, {"path": "/mnt//backup"},
            {"path": "/mnt/a;b"}, {"path": "/mnt/a$b"}, {"path": "/mnt/a`b`"}, {"path": "/mnt/a|b"},
            {"path": "/mnt/a\nb"}, {"path": "/" + "x" * 300}, {"path": 123},
            {"fs_uuid": "abc"}, {"fs_uuid": "bad uuid"}, {"fs_uuid": "a/b"}, {"fs_uuid": "../x"},
            {"fs_uuid": "x" * 70}, {"fs_uuid": 123},
            {"label": "x" * 41}, {"label": "<script>"}, {"label": "a\nb"},
            {"unknown": 1}, {"label": "Backup", "path": "relative"},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                resp = self.call("put", "/api/disks/config", json=bad)
                self.assertEqual(resp.status_code, 400, f"{bad} → {resp.status_code} {resp.get_data(as_text=True)[:160]}")
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "invalid_config")
                self.assertTrue(data.get("error"))
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)
        for body in ([], "text", 7):
            resp = self.call("put", "/api/disks/config", json=body)
            self.assertEqual(resp.status_code, 400)

    def test_invalid_stored_values_fall_back_to_defaults_in_view(self):
        write_config(self.cfg_path, {**base_config(), "photo_index": {
            **base_config()["photo_index"],
            "backup": {"label": "", "path": "relative", "fs_uuid": "bad uuid"}}})
        self.make_admin(True)
        resp = self.call("get", "/api/disks/config")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["config"], {"label": "Backup", "path": "", "fs_uuid": ""})
        self.assertFalse(resp.get_json()["configured"])


class DiskBackupConfigCacheInvalidationTest(BackupConfigTestBase):
    """PUT /api/disks/config 성공 직후 대시보드 사무실의 디스크 줄 캐시(_medium·_cache)를 비워
    저장 즉시 다음 /api/office 응답에 새 Backup 설정이 반영되는지 확인합니다."""

    def setUp(self):
        super().setUp()
        self._saved_medium = dict(office._medium)
        self._saved_cache = dict(office._cache)
        self.addCleanup(self._restore_office_cache)

    def _restore_office_cache(self):
        office._medium.clear()
        office._medium.update(self._saved_medium)
        office._cache.clear()
        office._cache.update(self._saved_cache)

    def test_put_disks_config_clears_office_disk_cache_immediately(self):
        self.make_admin(True)
        office._medium.update({"at": time.time(), "ok": True,
                               "storage": [{"role": "backup", "label": "옛 이름"}]})
        office._cache.update({"at": time.time(), "data": {"stale": True, "storage": [{"role": "backup", "label": "옛 이름"}]}})
        payload = {"label": "Backup HDD", "path": "/mnt/backup", "fs_uuid": ""}

        resp = self.call("put", "/api/disks/config", json=payload)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(office._medium["at"], 0.0)
        self.assertEqual(office._cache["at"], 0.0)

        # 다음 /api/office 는 캐시를 건너뛰고 _collect 로 새 상태를 다시 모읍니다
        fresh = {"staff": [], "storage": [{"role": "backup", "label": "Backup HDD"}], "handoffs": [], "uploads": {}}
        with mock.patch.object(office, "_collect", return_value=fresh) as collect:
            office_resp = self.call("get", "/api/office")
        self.assertEqual(office_resp.status_code, 200)
        collect.assert_called_once()
        self.assertEqual(office_resp.get_json()["storage"][0]["label"], "Backup HDD")

    def test_invalid_put_does_not_clear_office_disk_cache(self):
        self.make_admin(True)
        at = time.time()
        office._medium.update({"at": at, "ok": True, "storage": []})
        office._cache.update({"at": at, "data": {"keep": True}})
        resp = self.call("put", "/api/disks/config", json={"path": "relative/path"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(office._medium["at"], at)
        self.assertEqual(office._cache["at"], at)
        self.assertEqual(office._cache["data"], {"keep": True})

    def test_office_invalidate_helper_exists(self):
        office._medium["at"] = 12.5
        office._cache["at"] = 34.5
        office.invalidate_disk_cache()
        self.assertEqual(office._medium["at"], 0.0)
        self.assertEqual(office._cache["at"], 0.0)


class BackupConfigTemplateTest(unittest.TestCase):
    """비관리자 HTML 에는 백업 패널·⚙️ 백업 드라이브 설정 패널이 전혀 없고, 관리자에게만 렌더됩니다."""

    def _render(self, is_admin):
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

    def test_non_admin_html_has_no_backup_panel_or_config_ui(self):
        body = self._body_markup(self._render(False))
        for needle in ('id="backupPanel"', 'id="backupConfigBox"', 'id="backupConfigSaveBtn"',
                       'id="backupRemote"', 'id="backupDiskPath"', 'id="backupKeepDays"',
                       "백업 드라이브 설정", "Drive 백업", "외장 Backup 디스크"):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 남아 있습니다")

    def test_admin_html_has_backup_panel_and_config_ui_inside_admin_block(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        body = self._body_markup(self._render(True))
        for needle in ('id="backupPanel"', 'id="backupConfigBox"', 'id="backupConfigSaveBtn"',
                       'id="backupRemote"', 'id="backupRemoteList"', 'id="backupKeepDays"',
                       'id="backupKeepSafety"', 'id="backupShrinkLimit"', 'id="backupPhoneQuiet"',
                       'id="backupEnabled"', 'id="backupDiskLabel"', 'id="backupDiskPath"', 'id="backupDiskUuid"',
                       "⚙️ 백업 드라이브 설정", "Drive 백업"):
            self.assertIn(needle, body, f"관리자 화면에 {needle} 가 없습니다")
        # 템플릿에서 백업 패널 전체가 {% if is_admin_user %} 안에 있습니다
        for needle in ('id="backupPanel"', 'id="backupConfigBox"'):
            idx = template.index(needle)
            open_if = template.rfind("{% if is_admin_user %}", 0, idx)
            close_if = template.index("{% endif %}", open_if)
            self.assertLess(open_if, idx)
            self.assertLess(idx, close_if, f"{needle} 가 관리자 블록 안에 없습니다")

    def test_backup_js_exits_early_when_panel_is_absent(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        self.assertIn("const panel = $('backupPanel');\n  if (!panel)", js)
        self.assertIn("/api/backup/config", js)
        self.assertIn("/api/disks/config", js)
        self.assertIn("backupConfigSaveBtn", js)


if __name__ == "__main__":
    unittest.main()
