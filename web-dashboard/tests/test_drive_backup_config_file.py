#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""config.json 의 Drive 백업 — rclone 의 로컬 폴더를 Drive 대신 써서 실제로 올려 봅니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[2] / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import drive_backup as drive  # noqa: E402


@unittest.skipUnless(shutil.which("rclone"), "rclone 이 없습니다")
class ConfigFileBackupTest(unittest.TestCase):
    def setUp(self):
        # snap rclone 은 /tmp 를 보지 못할 수 있어 저장소 안의 .runtime 을 씁니다
        base = Path(__file__).resolve().parents[2] / ".runtime"
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work, self.remote = self.root / "work", self.root / "remote"
        self.work.mkdir()
        self.cfg = self.root / "config.json"
        self.cfg.write_text('{"log_level": "INFO"}', encoding="utf-8")
        runtime = self.root / "run"
        for name, value in {"CONFIG_PATH": self.cfg, "REMOTE": str(self.remote), "ROOT": self.root, "RUNTIME": runtime,
                            "LOCK": runtime / "lock", "STATUS": runtime / "status.json", "LAST_OK": runtime / "ok",
                            "MANIFESTS": runtime / "manifests"}.items():
            p = mock.patch.object(drive, name, value)
            p.start()
            self.addCleanup(p.stop)

    def saved(self):
        return json.loads((self.remote / "config" / "config.json").read_text(encoding="utf-8"))

    def test_upload_and_keep_previous_version(self):
        drive.upload_config(self.work, "20260101-000000")
        self.assertEqual(self.saved(), {"log_level": "INFO"})
        drive.upload_config(self.work, "20260102-000000")   # 그대로면 이전 버전을 만들지 않음
        self.assertFalse((self.remote / "_history").exists())
        self.cfg.write_text('{"log_level": "DEBUG", "x": 1}', encoding="utf-8")
        drive.upload_config(self.work, "20260103-000000")
        self.assertEqual(self.saved()["log_level"], "DEBUG")
        old = self.remote / "_history" / "20260103-000000" / "config" / "config.json"
        self.assertEqual(json.loads(old.read_text(encoding="utf-8")), {"log_level": "INFO"})

    def test_broken_config_does_not_replace_backup(self):
        drive.upload_config(self.work, "20260101-000000")
        for bad in ("", "{", "{}", "[]"):
            self.cfg.write_text(bad, encoding="utf-8")
            with self.assertRaises(drive.BackupError):
                drive.upload_config(self.work, "20260102-000000")
        self.cfg.unlink()
        with self.assertRaises(drive.BackupError):
            drive.upload_config(self.work, "20260102-000000")
        self.assertEqual(self.saved(), {"log_level": "INFO"})

    def run_backup(self):
        settings = {**drive.DEFAULTS, "remote": str(self.remote)}
        for name in ("archive/assets", "archive_secret"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
            (self.root / name / "sample.txt").write_text("x", encoding="utf-8")
        with mock.patch.object(drive, "apply_settings", return_value=settings), redirect_stdout(io.StringIO()):
            drive.cmd_backup()

    def test_full_backup_includes_config(self):
        self.run_backup()
        self.assertEqual(self.saved(), {"log_level": "INFO"})
        self.assertEqual(drive.load_manifest(drive.stamps()[-1])["errors"], {})

    def test_config_failure_is_reported_but_others_continue(self):
        self.cfg.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(drive.BackupError, "설정: config.json"):
            self.run_backup()
        manifest = drive.load_manifest(drive.stamps()[-1])
        self.assertEqual(list(manifest["errors"]), ["config"])
        self.assertEqual(set(manifest["sets"]), set(drive.SETS))


if __name__ == "__main__":
    unittest.main()
