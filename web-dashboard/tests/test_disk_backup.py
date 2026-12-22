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


if __name__ == "__main__":
    unittest.main()
