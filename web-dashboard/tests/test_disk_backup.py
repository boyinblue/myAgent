"""tools/disk_backup.py: 임시 폴더로 복사·삭제 보관·안전장치를 확인합니다 (실제 디스크는 건드리지 않음)."""

import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import disk_backup as db  # noqa: E402


@unittest.skipUnless(shutil.which("rsync"), "rsync 필요")
class DiskBackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dst = Path(tmp.name, "src"), Path(tmp.name, "dst")
        self.src.mkdir()
        self.dst.mkdir()
        (self.src / "사진 1.jpg").write_text("a")
        p = mock.patch.object(db.disks, "load_backup2_config", return_value=dict(db.disks.BACKUP2_DEFAULTS))
        p.start()
        self.addCleanup(p.stop)

    def test_copy_then_keep_deleted(self):
        db.backup(self.src, self.dst)
        self.assertEqual((self.dst / "사진 1.jpg").read_text(), "a")
        (self.src / "사진 1.jpg").unlink()
        now = datetime.now()
        db.backup(self.src, self.dst, now=now)
        self.assertFalse((self.dst / "사진 1.jpg").exists())
        kept = self.dst / db.DELETED_DIR / now.strftime(db.STAMP_FORMAT) / "사진 1.jpg"
        self.assertEqual(kept.read_text(), "a")
        db.backup(self.src, self.dst)   # 보관함 자체는 삭제 대상이 아님
        self.assertTrue(kept.exists())

    def test_dry_run_changes_nothing(self):
        self.assertEqual(len(db.backup(self.src, self.dst, dry_run=True)["copied"]), 1)
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_mass_delete_stops(self):
        db.backup(self.src, self.dst)
        (self.src / "사진 1.jpg").unlink()
        with mock.patch.object(db, "MAX_DELETE", 0):
            with self.assertRaises(db.BackupError):
                db.backup(self.src, self.dst)
            self.assertTrue((self.dst / "사진 1.jpg").exists())
            db.backup(self.src, self.dst, force=True)
        self.assertFalse((self.dst / "사진 1.jpg").exists())

    def test_no_space_stops(self):
        with mock.patch.object(db, "RESERVE", 10 ** 18), self.assertRaises(db.BackupError):
            db.backup(self.src, self.dst)
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_unreadable_folder_is_skipped(self):
        locked = self.src / "잠긴 [폴더]"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        db.backup(self.src, self.dst)
        self.assertTrue((self.dst / "사진 1.jpg").exists())

    def test_prune_only_old_stamps(self):
        for name in ("20260101-053000", "20260301-053000", "메모"):
            (self.dst / db.DELETED_DIR / name).mkdir(parents=True)
        db.prune(self.dst, datetime(2026, 3, 10))
        self.assertEqual({p.name for p in (self.dst / db.DELETED_DIR).iterdir()}, {"20260301-053000", "메모"})

    def test_unmounted_disk_stops(self):
        cfg = {"photo_index": {"media": [{"path": "/mnt/a", "fs_uuid": "aaaa-1"}]}}
        with mock.patch.object(db.disks, "_read_config_file", return_value=cfg), \
             mock.patch.object(db.disks, "load_backup_config", return_value={"path": "/mnt/b", "fs_uuid": "bbbb-2"}), \
             mock.patch.object(db.disks, "state", side_effect=[("on", {}), ("absent", {})]), \
             self.assertRaises(db.BackupError):
            db.load_disks()

    def test_status_keeps_last_ok_and_hides_detail(self):
        with mock.patch.object(db, "STATUS", self.dst.parent / "status.json"), \
             mock.patch.object(db, "load_disks", return_value=(self.src, self.dst)):
            db.run()
            ok = db.read_status()
            self.assertEqual((ok["state"], ok["copied"], ok["deleted"]), ("done", 1, 0))
            with mock.patch.object(db, "backup", side_effect=db.BackupError("rsync 실패 (코드 23)", "비밀.jpg")), \
                 self.assertRaises(db.BackupError):
                db.run()
            failed = db.read_status()
            self.assertEqual((failed["state"], failed["last_ok"]), ("failed", ok["last_ok"]))
            self.assertNotIn("비밀", str(failed))

    def _second(self, state="on", dst_uuid="cccc-3"):
        """1차 대상(dst)을 원본으로, 새 폴더를 2차 디스크로 쓰게 합니다."""
        disk = self.dst.parent / "second"
        disk.mkdir(exist_ok=True)
        states = {str(self.dst): "on", str(disk): state}
        first = {"path": str(self.dst), "fs_uuid": "bbbb-2"}
        second = {"label": "MyPassport", "path": str(disk), "fs_uuid": dst_uuid}
        for p in (mock.patch.object(db, "STATUS", self.dst.parent / "status.json"),
                  mock.patch.object(db, "load_disks", return_value=(self.src, self.dst)),
                  mock.patch.object(db.disks, "load_backup_config", return_value=first),
                  mock.patch.object(db.disks, "load_backup2_config", return_value=second),
                  mock.patch.object(db.disks, "state", side_effect=lambda m: (states[m["path"]], {}))):
            p.start()
            self.addCleanup(p.stop)
        return disk

    def test_second_backup_only_touches_its_folder(self):
        disk = self._second()
        (disk / "Documents").mkdir()
        (disk / "내 파일.txt").write_text("그대로")
        (self.dst / db.DELETED_DIR / "20260101-000000").mkdir(parents=True)
        db.run()
        self.assertEqual((disk / db.SECOND_DIR / "사진 1.jpg").read_text(), "a")
        self.assertTrue((disk / "Documents").is_dir())
        self.assertEqual((disk / "내 파일.txt").read_text(), "그대로")
        self.assertFalse((disk / db.SECOND_DIR / db.DELETED_DIR).exists())
        status = db.read_status()
        self.assertEqual((status["state"], status["second"]["state"]), ("done", "done"))

    def test_second_failure_keeps_first_result(self):
        disk = self._second(state="absent")
        with self.assertRaisesRegex(db.BackupError, "2차 백업"):
            db.run()
        status = db.read_status()
        self.assertEqual((status["state"], status["second"]["state"]), ("done", "failed"))
        self.assertEqual(list(disk.iterdir()), [])

    def test_second_skipped_when_first_fails(self):
        disk = self._second()
        with mock.patch.object(db, "load_disks", side_effect=db.BackupError("없음")), self.assertRaises(db.BackupError):
            db.run()
        self.assertEqual(list(disk.iterdir()), [])

    def test_second_same_disk_stops(self):
        self._second(dst_uuid="bbbb-2")
        with self.assertRaises(db.BackupError):
            db.load_second()

    def test_usb_link_reads_negotiated_speed(self):
        root = self.dst.parent
        for name, speed, version in (("sda1", "5000", "3.0"), ("sdc1", "480", "2.0")):
            port = root / f"port-{name}"
            (port / "block" / name).mkdir(parents=True)
            (port / "speed").write_text(speed + "\n")
            (port / "busnum").write_text("4\n")
            for folder in ("uuid", "sys", "dev"):
                (root / folder).mkdir(exist_ok=True)
            (root / "dev" / name).touch()
            (root / "uuid" / f"id-{name}").symlink_to(root / "dev" / name)
            (root / "sys" / name).symlink_to(port / "block" / name)
            got = db.disks.usb_link({"fs_uuid": f"id-{name}"}, root / "uuid", root / "sys")
            self.assertEqual(got, {"version": version, "mbps": int(speed)})
        self.assertIsNone(db.disks.usb_link({"fs_uuid": "none"}, root / "uuid", root / "sys"))

    def test_second_not_configured(self):
        self._second()
        with mock.patch.object(db.disks, "load_backup2_config", return_value=dict(db.disks.BACKUP2_DEFAULTS)):
            db.run()
        self.assertNotIn("second", db.read_status())


class CloudTest(unittest.TestCase):
    """사무실의 Cloud 가 SD카드 백업을 보여 주고 시작하는지 (작업은 띄우지 않음)"""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import backup
        import office
        cls.backup, cls.office = backup, office

    def test_busy_while_copying(self):
        # 1차를 다시 하는 중: 지난번에 끊긴 2차의 running 기록은 진행 중으로 보지 않습니다
        status = {"state": "running", "second": {"state": "running"}}
        target = {"label": "MyPassport", "path": "/mnt/c", "fs_uuid": "cccc-3"}
        with mock.patch.object(self.office, "_is_locked", side_effect=lambda path, _: path == db.LOCK), \
             mock.patch.object(db, "read_status", return_value=status), \
             mock.patch.object(self.office.disks, "load_backup2_config", return_value=target):
            busy, _, detail = self.office._cloud(None)
            self.assertTrue(busy)
            self.assertIn("SD카드", detail)
            view = self.office._disk_backup_view()
            self.assertEqual((view["state"], view["second"]["state"]), ("running", "failed"))

    def test_second_running_shows_first_done(self):
        status = {"state": "done", "second": {"state": "running"}}
        target = {"label": "MyPassport", "path": "/mnt/c", "fs_uuid": "cccc-3"}
        for locked, expected in ((True, "running"), (False, "failed")):
            with mock.patch.object(self.office, "_is_locked", return_value=locked), \
                 mock.patch.object(db, "read_status", return_value=status), \
                 mock.patch.object(self.office.disks, "load_backup2_config", return_value=target):
                view = self.office._disk_backup_view()
            self.assertEqual((view["state"], view["second"]["state"]), ("done", expected))

    def test_standby_backup_disk_shows_cached_usage(self):
        size = {"total": 100, "used": 40, "free": 60}
        with mock.patch.object(self.office.disks, "state", return_value=("standby", {"auto": True})), \
             mock.patch.object(self.office.disks, "usage", return_value=size) as usage:
            info = self.office._backup_usage({"path": "/mnt/c", "fs_uuid": "cccc-3"}, "MyPassport")
        self.assertEqual((info["connected"], info["free"], info["role"]), (True, 60, "backup"))
        self.assertEqual(usage.call_args.args[0]["name"], "MyPassport")

    def test_interrupted_backup_is_failed(self):
        with mock.patch.object(self.office, "_is_locked", return_value=False), \
             mock.patch.object(db, "read_status", return_value={"state": "running"}):
            self.assertEqual(self.office._disk_backup_view()["state"], "failed")

    def test_data_disk_cannot_be_turned_off(self):
        with mock.patch.object(self.office, "_is_locked", side_effect=lambda path, _: path == db.LOCK), \
             mock.patch.object(self.office.disks, "mount_info", return_value={"auto": False}), \
             mock.patch.object(self.office, "_uploads", return_value={"receiving": 0, "usb_running": False}):
            self.assertEqual(self.office._disk_blockers({"path": "/mnt/a"}, "detach"), ["SD카드 백업"])

    def test_call_runs_disk_then_drive(self):
        target = {"path": "/mnt/b", "fs_uuid": "bbbb-2"}
        for state, both in (("on", True), ("absent", False)):
            with mock.patch.object(self.backup.disks, "load_backup_config", return_value=target), \
                 mock.patch.object(self.backup.disks, "state", return_value=(state, {})), \
                 mock.patch.object(self.backup.pix, "run_background") as run:
                started, _ = self.office._call_cloud(None)
            command = " ".join(run.call_args.args[2])
            self.assertTrue(started)
            self.assertEqual("disk_backup.py" in command, both)
            self.assertTrue(command.endswith("drive_backup.py backup"))


if __name__ == "__main__":
    unittest.main()
