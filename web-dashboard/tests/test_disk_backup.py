"""tools/disk_backup.py: 임시 폴더로 복사·삭제 보관·안전장치를 확인합니다 (실제 디스크는 건드리지 않음)."""

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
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
        # 서버에서 돌려도 실제 config.json 의 디스크에 쓰지 않도록 대상 설정을 모두 막습니다
        for p in (mock.patch.object(db.disks, "load_backup2_config", return_value=dict(db.disks.BACKUP2_DEFAULTS)),
                  mock.patch.object(db.disks, "load_backup_sd_config", return_value=dict(db.disks.SD_BACKUP_DEFAULTS)),
                  mock.patch.object(db.disks, "CONFIG_PATH", Path(tmp.name, "config.json"))):
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(db, "RESERVE", 0)   # /tmp(tmpfs) 여유가 작아도 시험되게 (기본은 5GiB)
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

    def test_renamed_folder_is_moved_not_copied(self):
        old = self.src / "17년도(일별정리)"
        old.mkdir()
        for i in range(3):
            (old / f"{i}.jpg").write_text(f"내용{i}")
        db.backup(self.src, self.dst)
        inode = (self.dst / "17년도(일별정리)/0.jpg").stat().st_ino
        old.rename(self.src / "17년도")
        self.assertEqual(len(db.backup(self.src, self.dst, dry_run=True)["copied"]), 3)
        self.assertTrue((self.dst / "17년도(일별정리)/0.jpg").exists())   # 확인만 할 때는 옮기지 않음
        with mock.patch.object(db, "MAX_DELETE", 0):   # 이동은 삭제로 세지 않음
            done = db.backup(self.src, self.dst)
        self.assertEqual(done["copied"], [])
        self.assertEqual((self.dst / "17년도/0.jpg").stat().st_ino, inode)
        self.assertFalse((self.dst / "17년도(일별정리)").exists())

    def test_ambiguous_or_changed_files_are_not_treated_as_moves(self):
        import os
        for folder in ("a", "b"):
            (self.src / folder).mkdir()
            (self.src / folder / "x.jpg").write_text(folder)
            os.utime(self.src / folder / "x.jpg", (1e9, 1e9))   # 이름·크기·시각이 같은 서로 다른 사진 둘
        (self.src / "c").mkdir()
        (self.src / "c/y.jpg").write_text("c")
        db.backup(self.src, self.dst)
        (self.src / "a").rename(self.src / "a2")
        (self.src / "b").rename(self.src / "b2")
        (self.src / "c").rename(self.src / "c2")
        (self.src / "c2/y.jpg").write_text("바뀐 내용")
        plan = db.rsync(self.src, self.dst, db.EXCLUDES, "--dry-run")
        self.assertEqual(db.find_moves(self.src, self.dst, plan), [])
        db.backup(self.src, self.dst)
        self.assertEqual([(self.dst / p).read_text() for p in ("a2/x.jpg", "b2/x.jpg", "c2/y.jpg")], ["a", "b", "바뀐 내용"])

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

    def test_external_symlink_is_skipped_and_existing_backup_kept(self):
        pics = self.src / "Pictures"
        pics.mkdir()
        src_file = pics / "big.mp4"
        src_file.write_text("원본")
        db.backup(self.src, self.dst)
        dst_file = self.dst / "Pictures" / "big.mp4"
        self.assertEqual(dst_file.read_text(), "원본")
        archive = self.src.parent / "mypassport" / "Videos" / "big.mp4"
        archive.parent.mkdir(parents=True)
        archive.write_text("원본")
        src_file.unlink()
        src_file.symlink_to(archive)
        self.assertEqual(db.external_symlinks(self.src), ["/Pictures/big.mp4"])
        plan = db.backup(self.src, self.dst, dry_run=True)
        self.assertEqual(plan["copied"], [])
        self.assertEqual(plan["deleted"], [])
        db.backup(self.src, self.dst)
        self.assertFalse(dst_file.is_symlink())          # 링크로 덮어쓰지 않음
        self.assertEqual(dst_file.read_text(), "원본")   # 기존 실사본 유지
        self.assertTrue(src_file.is_symlink())            # 원본 자리의 링크는 그대로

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

    def _second(self, state="on", dst_uuid="cccc-3", videos_state="on", backup_sd_state=None):
        """data1=self.src · backup1=self.dst · data2=tmp/data2(Pictures·Videos) ·
        MyPassport=tmp/second · (backup_sd_state 를 주면) backup2=tmp/backup2."""
        root = self.dst.parent
        disk, data2, sd = root / "second", root / "data2", root / "backup2"
        disk.mkdir(exist_ok=True)
        (data2 / "Videos").mkdir(parents=True, exist_ok=True)
        (data2 / "Videos" / "v.mp4").write_text("영상")
        kids = data2 / db.PICTURES_DIR
        for sub in db.PICTURES_SUBDIRS:
            (kids / sub).mkdir(parents=True, exist_ok=True)
        (kids / db.PICTURES_SUBDIRS[0] / "a.jpg").write_text("키즈")
        states = {str(self.src): "on", str(self.dst): "on", str(data2): videos_state, str(disk): state}
        sd_cfg = dict(db.disks.SD_BACKUP_DEFAULTS)
        if backup_sd_state is not None:
            sd.mkdir(exist_ok=True)
            states[str(sd)] = backup_sd_state
            sd_cfg = {"label": "backup2", "path": str(sd), "fs_uuid": "eeee-5"}
        cfg = {"media": [{"path": str(self.src), "fs_uuid": "aaaa-1"}],
               "linked_roots": [str(data2 / "Videos")]}
        for p in (mock.patch.object(db, "STATUS", root / "status.json"),
                  mock.patch.object(db, "load_disks", return_value=(self.src, self.dst)),
                  mock.patch.object(db, "_photo_index_cfg", return_value=cfg),
                  mock.patch.object(db.disks, "load_backup_config",
                                    return_value={"path": str(self.dst), "fs_uuid": "bbbb-2"}),
                  mock.patch.object(db.disks, "load_backup2_config",
                                    return_value={"label": "MyPassport", "path": str(disk), "fs_uuid": dst_uuid}),
                  mock.patch.object(db.disks, "load_videos_config",
                                    return_value={"label": "data2", "path": str(data2), "fs_uuid": "dddd-4"}),
                  mock.patch.object(db.disks, "load_backup_sd_config", return_value=sd_cfg),
                  mock.patch.object(db.disks, "state",
                                    side_effect=lambda m: (states.get(m.get("path", ""), "absent"), {})),
                  mock.patch.object(db, "PICTURES_MIN_FILES", 1),
                  mock.patch.object(db, "PICTURES_MIN_BYTES", 0),
                  mock.patch.object(db, "VIDEOS_MIN_FILES", 1),
                  mock.patch.object(db, "VIDEOS_MIN_BYTES", 0)):
            p.start()
            self.addCleanup(p.stop)
        return disk

    def test_second_backup_only_touches_its_folder(self):
        disk = self._second()
        (disk / "Documents").mkdir()
        (disk / "내 파일.txt").write_text("그대로")
        (self.dst / db.DELETED_DIR / "20260101-000000").mkdir(parents=True)
        kids = self.src.parent / "data2" / db.PICTURES_DIR / db.PICTURES_SUBDIRS[0] / "a.jpg"
        db.run()
        self.assertEqual((disk / db.SECOND_DIR / "사진 1.jpg").read_text(), "a")
        self.assertEqual((disk / db.SECOND_DIR / db.SECOND_DATA2_DIR / db.PICTURES_DIR / db.PICTURES_SUBDIRS[0] / "a.jpg").read_text(),
                         kids.read_text())
        self.assertTrue((disk / "Documents").is_dir())
        self.assertEqual((disk / "내 파일.txt").read_text(), "그대로")
        self.assertFalse((disk / db.SECOND_DIR / db.DELETED_DIR).exists())
        status = db.read_status()
        self.assertEqual((status["state"], status["second"]["state"]), ("done", "done"))

    def test_deleted_files_move_to_second_disk(self):
        disk = self._second()
        kept = self.dst / db.DELETED_DIR
        stamp = Path((datetime.now() - timedelta(days=2)).strftime(db.STAMP_FORMAT))   # 보관 기간 안
        db.run()
        (self.src / "사진 1.jpg").unlink()
        (kept / stamp / "폴더").mkdir(parents=True)
        (kept / stamp / "폴더/예전.jpg").write_text("예전")
        (kept / "메모").mkdir()
        db.run()
        second = disk / db.SECOND_DIR / db.DELETED_DIR
        self.assertEqual([p.name for p in kept.iterdir()], ["메모"])
        self.assertEqual((second / stamp / "폴더/예전.jpg").read_text(), "예전")
        copies = list(second.glob("*/사진 1.jpg"))   # 2차가 따로 보관한 같은 파일과는 하드 링크
        self.assertTrue(copies and all(p.read_text() == "a" for p in copies))
        self.assertEqual(len({p.stat().st_ino for p in copies}), 1)

    def test_deleted_files_stay_when_second_is_full_or_fails(self):
        self._second()
        kept = self.dst / db.DELETED_DIR / "20260301-053000/예전.jpg"
        kept.parent.mkdir(parents=True)
        kept.write_text("예전")
        with mock.patch.object(db, "RESERVE", 10 ** 18):
            db.offload_deleted(self.dst, self.dst.parent / "second")
        self.assertTrue(kept.exists())
        with mock.patch.object(db.subprocess, "run", return_value=mock.Mock(returncode=23)):
            db.offload_deleted(self.dst, self.dst.parent / "second")
        self.assertTrue(kept.exists())

    def test_second_failure_keeps_first_result(self):
        disk = self._second(state="absent")
        with self.assertRaisesRegex(db.BackupError, "2차 백업"):
            db.run()
        status = db.read_status()
        self.assertEqual((status["state"], status["second"]["state"]), ("done", "failed"))
        self.assertEqual(list(disk.iterdir()), [])

    def test_second_runs_independently_when_first_fails(self):
        disk = self._second()
        with mock.patch.object(db, "load_disks", side_effect=db.BackupError("없음")), self.assertRaises(db.BackupError):
            db.run()
        self.assertEqual((disk / db.SECOND_DIR / "사진 1.jpg").read_text(), "a")
        status = db.read_status()
        self.assertEqual((status["state"], status["second"]["state"]), ("failed", "done"))

    def test_second_same_disk_stops(self):
        self._second(dst_uuid="aaaa-1")
        with self.assertRaises(db.BackupError):
            db.load_second()

    def test_classify_symlinks_allows_only_valid_unique_files_in_allowed_root(self):
        data2 = self.src.parent / "data2"
        videos = data2 / "Videos"
        videos.mkdir(parents=True)
        (videos / "ok.mp4").write_text("영상1")
        (videos / "dup.mp4").write_text("영상2")
        outside = self.src.parent / "elsewhere"
        outside.mkdir()
        (outside / "out.mp4").write_text("밖")
        pics = self.src / "Pictures"
        pics.mkdir(exist_ok=True)
        (pics / "ok.mp4").symlink_to(videos / "ok.mp4")
        (pics / "dup1.mp4").symlink_to(videos / "dup.mp4")
        (pics / "dup2.mp4").symlink_to(videos / "dup.mp4")
        (pics / "out.mp4").symlink_to(outside / "out.mp4")
        (pics / "broken.mp4").symlink_to(videos / "없는파일.mp4")
        (pics / "dirlink").symlink_to(videos)
        follow, blocked = db.classify_symlinks(self.src, [videos])
        dup_followed = [p for p in follow if p in ("/Pictures/dup1.mp4", "/Pictures/dup2.mp4")]
        self.assertIn("/Pictures/ok.mp4", follow)
        self.assertEqual(len(dup_followed), 1)   # 같은 대상은 하나만 추적
        self.assertEqual(set(blocked), {"/Pictures/out.mp4", "/Pictures/broken.mp4", "/Pictures/dirlink/",
                                        *({"/Pictures/dup1.mp4", "/Pictures/dup2.mp4"} - set(dup_followed))})

    def test_copy_links_copies_allowed_file_and_skips_outside_and_broken(self):
        videos = self.src.parent / "data2" / "Videos"
        videos.mkdir(parents=True)
        (videos / "ok.mp4").write_text("영상1")
        outside = self.src.parent / "elsewhere"
        outside.mkdir()
        (outside / "out.mp4").write_text("밖")
        pics = self.src / "Pictures"
        pics.mkdir(exist_ok=True)
        (pics / "ok.mp4").symlink_to(videos / "ok.mp4")
        (pics / "out.mp4").symlink_to(outside / "out.mp4")
        (pics / "broken.mp4").symlink_to(videos / "없는파일.mp4")
        plan = db.backup(self.src, self.dst, dry_run=True, copy_links=True, allowed_link_roots=[videos])
        self.assertIn("Pictures/ok.mp4", plan["copied"])
        db.backup(self.src, self.dst, copy_links=True, allowed_link_roots=[videos])
        copied = self.dst / "Pictures/ok.mp4"
        self.assertEqual(copied.read_text(), "영상1")
        self.assertFalse(copied.is_symlink())                # 링크가 아니라 실제 파일로 복사
        self.assertFalse((self.dst / "Pictures/out.mp4").exists())
        self.assertFalse((self.dst / "Pictures/broken.mp4").exists())

    def test_second_protects_data2_subtree_from_data1(self):
        disk = self._second()
        first, second = db.PICTURES_SUBDIRS[0], db.PICTURES_SUBDIRS[1]
        (self.src / db.SECOND_DATA2_DIR / db.PICTURES_DIR / first).mkdir(parents=True)
        (self.src / db.SECOND_DATA2_DIR / db.PICTURES_DIR / first / "data1.jpg").write_text("data1")
        db.run()
        dst_kids = disk / db.SECOND_DIR / db.SECOND_DATA2_DIR / db.PICTURES_DIR
        self.assertEqual((dst_kids / first / "a.jpg").read_text(), "키즈")
        self.assertFalse((dst_kids / first / "data1.jpg").exists())
        self.assertTrue((dst_kids / second).is_dir())

    def test_old_kidsnote_folder_is_renamed_not_copied_again(self):
        disk = self._second()
        sub = db.PICTURES_SUBDIRS[0]
        src = self.src.parent / "data2" / db.PICTURES_DIR / sub / "a.jpg"
        root = disk / db.SECOND_DIR
        old = root / db.OLD_PICTURES_DIR / sub / "a.jpg"
        old.parent.mkdir(parents=True)
        db.shutil.copy2(src, old)
        inode = old.stat().st_ino
        db.dry_run_all()
        self.assertTrue(old.exists())                     # 확인만 할 때는 옮기지 않음
        self.assertFalse((root / db.SECOND_DATA2_DIR).exists())
        db.run()
        new = root / db.SECOND_DATA2_DIR / db.PICTURES_DIR / sub / "a.jpg"
        self.assertEqual(new.stat().st_ino, inode)
        self.assertFalse((root / db.OLD_PICTURES_DIR).exists())
        self.assertFalse((root / db.DELETED_DIR).exists())
        db.run()                                          # 다시 돌려도 그대로
        self.assertEqual(new.stat().st_ino, inode)

    def test_same_path_on_both_disks_keeps_both_copies(self):
        disk = self._second()
        rel = Path(db.PICTURES_DIR, db.PICTURES_SUBDIRS[0], "a.jpg")
        (self.src / rel).parent.mkdir(parents=True)
        (self.src / rel).write_text("data1 사진")
        for _ in range(2):
            db.run()
            self.assertEqual((disk / db.SECOND_DIR / rel).read_text(), "data1 사진")
            self.assertEqual((disk / db.SECOND_DIR / db.SECOND_DATA2_DIR / rel).read_text(), "키즈")

    def test_partial_uploads_on_data2_are_not_backed_up(self):
        disk = self._second(backup_sd_state="on")
        data2, sd = self.src.parent / "data2", self.dst.parent / "backup2"
        for folder in (db.PICTURES_DIR, "받은파일"):
            (data2 / folder / ".incoming").mkdir(parents=True)
            (data2 / folder / ".incoming" / "x.part").write_text("조각")
        (data2 / "받은파일" / "문서.txt").write_text("문서")
        db.run()
        self.assertEqual(list(disk.rglob("x.part")) + list(sd.rglob("x.part")), [])
        self.assertEqual((sd / "받은파일" / "문서.txt").read_text(), "문서")

    def test_data2_delete_stays_inside_data2(self):
        disk = self._second()
        sub = db.PICTURES_SUBDIRS[0]
        kids_src = self.src.parent / "data2" / db.PICTURES_DIR
        dst_kids = disk / db.SECOND_DIR / db.SECOND_DATA2_DIR / db.PICTURES_DIR
        sentinel = disk / db.SECOND_DIR / "Pictures" / "바깥.jpg"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("보호")
        db.backup(kids_src, dst_kids, deleted_root=disk / db.SECOND_DIR / db.DELETED_DIR, stamp_suffix="data2")
        self.assertTrue((dst_kids / sub / "a.jpg").exists())
        (kids_src / sub / "a.jpg").unlink()
        now = datetime.now()
        db.backup(kids_src, dst_kids, deleted_root=disk / db.SECOND_DIR / db.DELETED_DIR,
                  stamp_suffix="data2", now=now)
        self.assertFalse((dst_kids / sub / "a.jpg").exists())
        self.assertEqual(sentinel.read_text(), "보호")
        kept = (disk / db.SECOND_DIR / db.DELETED_DIR / (now.strftime(db.STAMP_FORMAT) + "-data2")
                / sub / "a.jpg")
        self.assertEqual(kept.read_text(), "키즈")

    def test_pictures2_guard_requires_subdirs_and_minimums(self):
        root = self.dst.parent / "kids_guard"
        first = db.PICTURES_SUBDIRS[0]
        (root / first).mkdir(parents=True)
        (root / first / "x.jpg").write_text("x")
        with self.assertRaises(db.BackupError):   # 나머지 연도 폴더 없음
            db.require_pictures2(root)
        for sub in db.PICTURES_SUBDIRS[1:]:
            (root / sub).mkdir()
        with mock.patch.object(db, "PICTURES_MIN_FILES", 5), self.assertRaises(db.BackupError):
            db.require_pictures2(root)
        with mock.patch.object(db, "PICTURES_MIN_FILES", 1), mock.patch.object(db, "PICTURES_MIN_BYTES", 1):
            self.assertEqual(db.require_pictures2(root), (1, 1))

    def test_backup_sd_mirrors_data2(self):
        disk = self._second(backup_sd_state="on")
        sd, data2 = self.dst.parent / "backup2", self.dst.parent / "data2"
        (sd / "stale.jpg").write_text("옛날")
        (data2 / "lost+found").mkdir()
        (data2 / "lost+found" / "f").write_text("x")
        (data2 / db.DELETED_DIR).mkdir()
        (data2 / db.DELETED_DIR / "y").write_text("y")
        db.run()
        self.assertTrue((sd / "Videos" / "v.mp4").exists())
        self.assertEqual((sd / db.PICTURES_DIR / db.PICTURES_SUBDIRS[0] / "a.jpg").read_text(), "키즈")
        self.assertFalse((sd / "stale.jpg").exists())
        self.assertFalse((sd / "lost+found").exists())
        self.assertFalse((sd / db.DELETED_DIR / "y").exists())
        self.assertTrue(any((sd / db.DELETED_DIR).glob("*-backup2/stale.jpg")))
        status = db.read_status()
        self.assertEqual((status["second"]["state"], status["backup_sd"]["state"]), ("done", "done"))
        self.assertTrue((disk / db.SECOND_DIR / "사진 1.jpg").exists())   # 통합 백업도 따로 성공

    def test_backup_sd_guard_stops_on_empty_data2(self):
        self._second(backup_sd_state="on")
        sd = self.dst.parent / "backup2"
        (sd / "keep.jpg").write_text("유지")
        with mock.patch.object(db, "PICTURES_MIN_FILES", 50_000), \
             self.assertRaisesRegex(db.BackupError, "backup2 미러"):
            db.run_backup_sd()
        self.assertEqual((sd / "keep.jpg").read_text(), "유지")
        self.assertEqual(db.read_status()["backup_sd"]["state"], "failed")

    def test_prune_handles_suffixed_stamps(self):
        for name in ("20260101-053000-data1", "20260301-053000-data2", "20260301-053000"):
            (self.dst / db.DELETED_DIR / name).mkdir(parents=True)
        db.prune(self.dst, datetime(2026, 3, 10))
        self.assertEqual({p.name for p in (self.dst / db.DELETED_DIR).iterdir()},
                         {"20260301-053000-data2", "20260301-053000"})

    def test_status_preserves_stage_sections(self):
        with mock.patch.object(db, "STATUS", self.dst.parent / "status.json"):
            db.write_second(state="done", copied=1)
            db.write_backup_sd(state="done", copied=2)
            db.write_status(state="done", copied=3)
            data = db.read_status()
            self.assertEqual((data["state"], data["second"]["state"], data["backup_sd"]["state"]),
                             ("done", "done", "done"))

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

    def test_backup_sd_view_and_cloud_wording(self):
        status = {"state": "done", "second": {"state": "done"}, "backup_sd": {"state": "running"}}
        target = {"label": "MyPassport", "path": "/mnt/c", "fs_uuid": "cccc-3"}
        sd = {"label": "backup2", "path": "/mnt/b2", "fs_uuid": "dddd-4"}
        with mock.patch.object(self.office, "_is_locked", side_effect=lambda path, _: path == db.LOCK), \
             mock.patch.object(db, "read_status", return_value=status), \
             mock.patch.object(self.office.disks, "load_backup2_config", return_value=target), \
             mock.patch.object(self.office.disks, "load_backup_sd_config", return_value=sd):
            busy, _, detail = self.office._cloud(None)
            view = self.office._disk_backup_view()
        self.assertTrue(busy)
        self.assertIn("backup2", detail)
        self.assertEqual((view["backup_sd"]["state"], view["backup_sd"]["label"]), ("running", "backup2"))
        self.assertEqual(view["second"]["state"], "done")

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
