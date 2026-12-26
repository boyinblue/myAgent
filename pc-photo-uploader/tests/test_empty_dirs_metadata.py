#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""빈 폴더 정리 — Thumbs.db · desktop.ini 만 남은 폴더 정리(v1.1.10) 회귀 테스트.

  · `Thumbs.db` · `desktop.ini` 만 들어 있는 폴더는 빈 폴더로 보고 함께 정리합니다
    (대소문자 무시 · 파일명 정확 일치 · 다른 파일이 하나라도 있으면 절대 지우지 않음).
  · 중첩 폴더는 bottom-up 으로 자식을 먼저 지운 뒤 부모를 정리합니다.
  · read-only 메타데이터 파일은 쓰기 가능으로 바꾼 뒤 삭제하고, rmdir 실패는 건너뛰고 실패로 집계합니다.
  · 삭제 확인 창과 완료 문구에 함께 지워질 Thumbs.db / desktop.ini 개수를 표시합니다.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import empty_dirs  # noqa: E402
import gui  # noqa: E402


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


def make_app():
    """clean_empty_dirs 만 실행할 수 있는 최소 가짜 UploaderApp (Tk 창을 띄우지 않음)."""
    app = gui.UploaderApp.__new__(gui.UploaderApp)
    app.root = None
    app.busy = False
    app.folder_var = FakeVar()
    app.scan_status_var = FakeVar()
    return app


class MetadataDirBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "hdd"
        self.root.mkdir()

    def p(self, *parts):
        return self.root.joinpath(*parts)

    def touch(self, rel, data=b"x"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


# ---------------------------------------------------------------- 이름 규칙
class MetadataFileNameTest(unittest.TestCase):
    def test_exact_names_case_insensitive(self):
        self.assertEqual(empty_dirs.metadata_file_label("Thumbs.db"), "Thumbs.db")
        self.assertEqual(empty_dirs.metadata_file_label("thumbs.db"), "Thumbs.db")
        self.assertEqual(empty_dirs.metadata_file_label("THUMBS.DB"), "Thumbs.db")
        self.assertEqual(empty_dirs.metadata_file_label("thumbs.Db"), "Thumbs.db")
        self.assertEqual(empty_dirs.metadata_file_label("desktop.ini"), "desktop.ini")
        self.assertEqual(empty_dirs.metadata_file_label("Desktop.INI"), "desktop.ini")
        self.assertEqual(empty_dirs.metadata_file_label("DESKTOP.ini"), "desktop.ini")

    def test_other_names_are_not_metadata(self):
        for name in ("Thumbs.db.bak", "Thumbs.db.txt", "desktop.ini.txt", "desktop.ini.bak",
                     "Thumbs.db ", " Thumbs.db", "thumbsdb", "desktop.ini2",
                     ".nomedia", ".DS_Store", "photo.jpg", "Thumbs.db:encryptable"):
            self.assertIsNone(empty_dirs.metadata_file_label(name), name)

    def test_labels_constant(self):
        self.assertEqual(empty_dirs.METADATA_FILE_LABELS, ("Thumbs.db", "desktop.ini"))


# ---------------------------------------------------------------- 스캔 · 삭제
class MetadataOnlyFolderTest(MetadataDirBase):
    def test_thumbs_db_only_folder_is_cleaned(self):
        folder = self.p("album1")
        thumbs = self.touch("album1/Thumbs.db", b"thumb-cache")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [folder])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (1, 0))

        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (1, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (1, 0))
        self.assertFalse(folder.exists())
        self.assertFalse(thumbs.exists())
        self.assertTrue(self.root.is_dir())

    def test_desktop_ini_only_folder_is_cleaned(self):
        folder = self.p("album2")
        ini = self.touch("album2/desktop.ini", b"[.ShellClassInfo]")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [folder])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 1))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual((stats.removed, stats.failed), (1, 0))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (0, 1))
        self.assertFalse(folder.exists())
        self.assertFalse(ini.exists())

    def test_mixed_thumbs_and_desktop_ini_counts(self):
        self.touch("both/Thumbs.db")
        self.touch("both/desktop.ini")
        self.touch("only_thumbs/Thumbs.db")
        self.touch("only_ini/desktop.ini")
        (self.root / "empty").mkdir()
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(len(scan.dirs), 4)
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (2, 2))
        self.assertEqual(scan.metadata_total, 4)

        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (4, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (2, 2))
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.root.is_dir())

    def test_case_variant_names_are_cleaned_and_counted(self):
        self.touch("upper/THUMBS.DB")
        self.touch("mixed/Desktop.INI")
        self.touch("combo/thumbs.Db")
        self.touch("combo/DESKTOP.INI")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(len(scan.dirs), 3)
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (2, 2))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (3, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (2, 2))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_other_hidden_file_preserves_folder(self):
        # 다른 숨김 파일이 하나라도 섞여 있으면 절대 삭제 대상이 아닙니다
        self.touch("with_nomedia/.nomedia")
        self.touch("with_nomedia/Thumbs.db")
        self.touch("with_ds_store/desktop.ini")
        self.touch("with_ds_store/.DS_Store")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 0))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (0, 0, []))
        self.assertTrue(self.p("with_nomedia", ".nomedia").is_file())
        self.assertTrue(self.p("with_nomedia", "Thumbs.db").is_file())
        self.assertTrue(self.p("with_ds_store", "desktop.ini").is_file())
        self.assertTrue(self.p("with_ds_store", ".DS_Store").is_file())

    def test_other_or_similarly_named_files_preserve_folder(self):
        self.touch("photo/Thumbs.db")
        self.touch("photo/IMG_0001.JPG")
        self.touch("doc/desktop.ini")
        self.touch("doc/메모.txt")
        self.touch("bak/Thumbs.db.bak")
        self.touch("bak/desktop.ini.txt")
        self.touch("plain/file.bin")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 0))
        empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertTrue(self.p("photo", "IMG_0001.JPG").is_file())
        self.assertTrue(self.p("photo", "Thumbs.db").is_file())
        self.assertTrue(self.p("doc", "메모.txt").is_file())
        self.assertTrue(self.p("doc", "desktop.ini").is_file())
        self.assertTrue(self.p("bak", "Thumbs.db.bak").is_file())
        self.assertTrue(self.p("bak", "desktop.ini.txt").is_file())
        self.assertTrue(self.p("plain", "file.bin").is_file())

    def test_root_metadata_is_never_touched(self):
        root_thumbs = self.touch("Thumbs.db")
        root_ini = self.touch("desktop.ini")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 0))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (0, 0, []))
        self.assertTrue(self.root.is_dir())
        self.assertTrue(root_thumbs.is_file())
        self.assertTrue(root_ini.is_file())

    def test_nested_bottom_up_with_metadata(self):
        album = self.p("album")
        year = self.p("album", "2020")
        sub = self.p("album", "2020", "empty_sub")
        self.touch("album/2020/Thumbs.db")            # 2020 · album 모두 정리 대상
        self.touch("album/desktop.ini")
        sub.mkdir(parents=True)
        # 사진이 섞인 폴더와 그 부모는 보존
        photo = self.touch("other/Thumbs.db")
        photo2 = self.touch("other/photo.jpg")
        self.touch("other/desktop.ini")

        scan = empty_dirs.scan_empty_dirs(self.root)
        paths = [str(p) for p in scan.dirs]
        self.assertEqual(set(paths), {str(year), str(sub), str(album)})
        self.assertLess(paths.index(str(year)), paths.index(str(album)))   # 자식 먼저 (bottom-up)
        self.assertLess(paths.index(str(sub)), paths.index(str(album)))
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (1, 1))

        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (3, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (1, 1))
        self.assertFalse(album.exists())
        self.assertTrue(self.p("other").is_dir())
        self.assertTrue(photo.is_file())
        self.assertTrue(photo2.is_file())
        self.assertTrue(self.p("other", "desktop.ini").is_file())

    def test_parent_with_metadata_only_becomes_target_after_child_removed(self):
        # album 안에 자식(빈 폴더 + Thumbs.db)과 album 자신의 desktop.ini 만 있는 경우
        self.touch("album/child/Thumbs.db")
        self.touch("album/desktop.ini")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual({str(p) for p in scan.dirs},
                         {str(self.p("album", "child")), str(self.p("album"))})
        self.assertLess([str(p) for p in scan.dirs].index(str(self.p("album", "child"))),
                        [str(p) for p in scan.dirs].index(str(self.p("album"))))
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (1, 1))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (2, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (1, 1))
        self.assertFalse(self.p("album").exists())

    def test_system_folder_metadata_is_not_touched(self):
        self.touch("$RECYCLE.BIN/Thumbs.db")
        self.touch("$RECYCLE.BIN/S-1-5-21/desktop.ini")
        self.touch("sub/System Volume Information/desktop.ini")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 0))
        empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertTrue(self.p("$RECYCLE.BIN", "Thumbs.db").is_file())
        self.assertTrue(self.p("$RECYCLE.BIN", "S-1-5-21", "desktop.ini").is_file())
        self.assertTrue(self.p("sub", "System Volume Information", "desktop.ini").is_file())

    def test_symlink_named_thumbs_db_is_preserved(self):
        real = self.touch("real.txt")
        folder = self.p("with_link")
        folder.mkdir()
        link = folder / "Thumbs.db"
        try:
            os.symlink(real, link)
        except (OSError, NotImplementedError):
            self.skipTest("이 환경에서는 심볼릭 링크를 만들 수 없습니다")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [])
        empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertTrue(link.is_symlink())
        self.assertTrue(real.is_file())

    def test_file_appearing_after_scan_preserves_folder_and_metadata(self):
        self.touch("race/Thumbs.db")
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [self.p("race")])
        newcomer = self.touch("race/새파일.txt")          # 스캔 후에 생긴 다른 파일
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual((stats.removed, stats.failed), (0, 1))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (0, 0))
        self.assertEqual([Path(p) for p, _ in stats.failures], [self.p("race")])
        self.assertTrue(self.p("race").is_dir())
        self.assertTrue(self.p("race", "Thumbs.db").is_file())   # 다른 파일이 있으면 메타데이터도 손대지 않음
        self.assertTrue(newcomer.is_file())

    def test_read_only_metadata_is_made_writable_then_removed(self):
        # Windows 의 read-only 속성처럼: 쓰기 비트가 없으면 os.remove 가 PermissionError 를 내는 상황을 흉내 냅니다
        thumbs = self.touch("locked/Thumbs.db")
        ini = self.touch("locked/desktop.ini")
        os.chmod(thumbs, stat.S_IREAD)
        os.chmod(ini, stat.S_IREAD)
        real_remove = os.remove

        def fake_remove(path, *args, **kwargs):
            if not (os.stat(path).st_mode & stat.S_IWRITE):
                raise PermissionError(13, "read-only 파일은 지울 수 없습니다", str(path))
            return real_remove(path, *args, **kwargs)

        scan = empty_dirs.scan_empty_dirs(self.root)
        with mock.patch.object(empty_dirs.os, "chmod", wraps=os.chmod) as chmod, \
                mock.patch.object(empty_dirs.os, "remove", side_effect=fake_remove):
            stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (1, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (1, 1))
        chmod_paths = {Path(call.args[0]) for call in chmod.call_args_list}
        self.assertEqual(chmod_paths, {thumbs, ini})
        for call in chmod.call_args_list:
            self.assertTrue(call.args[1] & stat.S_IWRITE)
        self.assertFalse(self.p("locked").exists())

    def test_rmdir_failure_after_metadata_delete_is_reported(self):
        self.touch("busy/Thumbs.db")
        self.touch("ok/desktop.ini")
        scan = empty_dirs.scan_empty_dirs(self.root)
        busy = self.p("busy")
        real_rmdir = os.rmdir

        def fake_rmdir(path):
            if Path(path) == busy:
                raise PermissionError(13, "다른 프로그램에서 사용 중입니다", str(path))
            return real_rmdir(path)

        with mock.patch.object(empty_dirs.os, "rmdir", side_effect=fake_rmdir):
            stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual((stats.removed, stats.failed), (1, 1))
        self.assertEqual([Path(p) for p, _ in stats.failures], [busy])
        self.assertIn("사용 중", stats.failures[0][1])
        self.assertTrue(busy.is_dir())                       # 실패한 폴더는 건너뛰고 남음
        self.assertFalse(self.p("ok").exists())
        self.assertFalse(self.p("busy", "Thumbs.db").exists())   # 메타데이터만 먼저 지워짐

    def test_metadata_delete_failure_is_reported_and_folder_kept(self):
        ini = self.touch("busy/desktop.ini")
        scan = empty_dirs.scan_empty_dirs(self.root)
        with mock.patch.object(empty_dirs.os, "remove", side_effect=PermissionError("사용 중")) as remove, \
                mock.patch.object(empty_dirs.os, "rmdir") as rmdir:
            stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertTrue(remove.called)
        self.assertFalse(rmdir.called)                        # 파일이 남아 있으니 폴더 rmdir 는 시도하지 않음
        self.assertEqual((stats.removed, stats.failed), (0, 1))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (0, 0))
        self.assertEqual([Path(p) for p, _ in stats.failures], [self.p("busy")])
        self.assertTrue(ini.is_file())
        self.assertTrue(self.p("busy").is_dir())

    def test_counts_only_target_folders_and_only_metadata_files(self):
        self.touch("keep/Thumbs.db")
        self.touch("keep/photo.jpg")               # 사진이 있는 폴더는 대상도 카운트도 아님
        self.touch("target/desktop.ini")
        self.touch("Thumbs.db")                    # 루트의 메타데이터는 카운트하지 않음
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [self.p("target")])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 1))

    def test_remove_ignores_folders_gone_before_removal(self):
        self.touch("gone/Thumbs.db")
        scan = empty_dirs.scan_empty_dirs(self.root)
        os.remove(self.p("gone", "Thumbs.db"))
        os.rmdir(self.p("gone"))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (0, 0, []))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (0, 0))

    def test_input_directory_named_thumbs_db_is_treated_as_folder(self):
        # `thumbs.db` 라는 이름의 하위 폴더도 일반 폴더로 bottom-up 처리합니다 (파일이 아님)
        nested = self.p("thumbs.db")
        nested.mkdir()
        scan = empty_dirs.scan_empty_dirs(self.root)
        self.assertEqual(scan.dirs, [nested])
        self.assertEqual((scan.thumbs_db, scan.desktop_ini), (0, 0))
        stats = empty_dirs.remove_empty_dirs(scan.dirs)
        self.assertEqual(tuple(stats), (1, 0, []))
        self.assertFalse(nested.exists())


# ---------------------------------------------------------------- 문구
class SummaryFormatTest(unittest.TestCase):
    def test_format_metadata_counts(self):
        self.assertEqual(empty_dirs.format_metadata_counts(3, 1), "Thumbs.db 3개 · desktop.ini 1개")
        self.assertEqual(empty_dirs.format_metadata_counts(0, 0), "Thumbs.db 0개 · desktop.ini 0개")
        self.assertEqual(empty_dirs.format_metadata_counts(1234, 0), "Thumbs.db 1,234개 · desktop.ini 0개")
        self.assertEqual(empty_dirs.format_metadata_counts(0, 2, skip_zero=True), "desktop.ini 2개")
        self.assertEqual(empty_dirs.format_metadata_counts(0, 0, skip_zero=True), "")

    def test_format_summary_keeps_plain_text_without_metadata(self):
        self.assertEqual(empty_dirs.format_summary(0, 0), "0개 빈 폴더 삭제 (실패 0개)")
        self.assertEqual(empty_dirs.format_summary(12, 3), "12개 빈 폴더 삭제 (실패 3개)")

    def test_format_summary_with_metadata_counts(self):
        self.assertEqual(empty_dirs.format_summary(3, 0, 2, 1),
                         "3개 빈 폴더 삭제 (실패 0개) · Thumbs.db 2개 · desktop.ini 1개 삭제")
        self.assertEqual(empty_dirs.format_summary(1, 1, 0, 4),
                         "1개 빈 폴더 삭제 (실패 1개) · desktop.ini 4개 삭제")
        # remove_empty_dirs 결과(stats)에서 바로 완료 문구를 만드는 GUI 흐름과 같습니다
        stats = empty_dirs.RemovalStats(2, 0, [], 1, 3)
        self.assertEqual(empty_dirs.format_summary(stats[0], stats[1], stats.thumbs_db, stats.desktop_ini),
                         "2개 빈 폴더 삭제 (실패 0개) · Thumbs.db 1개 · desktop.ini 3개 삭제")

    def test_removal_stats_is_backward_compatible_tuple(self):
        stats = empty_dirs.RemovalStats(1, 2, [("p", "r")], 3, 4)
        self.assertIsInstance(stats, tuple)
        removed, failed, failures = stats
        self.assertEqual((removed, failed, failures), (1, 2, [("p", "r")]))
        self.assertEqual(stats, (1, 2, [("p", "r")]))
        self.assertEqual((stats.thumbs_db, stats.desktop_ini), (3, 4))


# ---------------------------------------------------------------- GUI 확인 창 · 완료 문구
class CleanEmptyDirsMetadataGuiTest(MetadataDirBase):
    def run_clean(self, confirm=True):
        app = make_app()
        app.folder_var.set(str(self.root))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=confirm) as ask, \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            app.clean_empty_dirs()
        return app, ask, info, warn

    def test_confirm_dialog_shows_folder_and_metadata_counts(self):
        self.touch("thumbs_only/Thumbs.db")
        self.touch("both/Thumbs.db")
        self.touch("both/desktop.ini")
        (self.root / "empty").mkdir()
        app, ask, info, warn = self.run_clean()
        self.assertTrue(ask.called)
        confirm = ask.call_args[0][1]
        self.assertIn("빈 폴더 3개를 삭제할까요?", confirm)
        self.assertIn("함께 지워질 메타데이터 파일: Thumbs.db 2개 · desktop.ini 1개", confirm)
        self.assertIn("Thumbs.db · desktop.ini 만 들어 있는 폴더도 빈 폴더로 보고 함께 지웁니다.", confirm)
        self.assertFalse(warn.called)
        self.assertTrue(info.called)
        expected = "3개 빈 폴더 삭제 (실패 0개) · Thumbs.db 2개 · desktop.ini 1개 삭제"
        self.assertEqual(info.call_args[0][1], expected)
        self.assertEqual(app.scan_status_var.get(), expected)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.root.is_dir())

    def test_protected_folder_is_not_offered_and_metadata_counts_are_zero_for_it(self):
        self.touch("keep/Thumbs.db")
        self.touch("keep/.nomedia")
        self.touch("ok/desktop.ini")
        app, ask, info, _warn = self.run_clean()
        confirm = ask.call_args[0][1]
        self.assertIn("빈 폴더 1개를 삭제할까요?", confirm)
        self.assertIn("함께 지워질 메타데이터 파일: Thumbs.db 0개 · desktop.ini 1개", confirm)
        self.assertNotIn(str(self.p("keep")), confirm)
        self.assertIn("1개 빈 폴더 삭제 (실패 0개) · desktop.ini 1개 삭제", info.call_args[0][1])
        self.assertTrue(self.p("keep", "Thumbs.db").is_file())
        self.assertTrue(self.p("keep", ".nomedia").is_file())
        self.assertFalse(self.p("ok").exists())

    def test_no_targets_message_when_only_protected_folders(self):
        self.touch("keep/Thumbs.db")
        self.touch("keep/.nomedia")
        app, ask, info, _warn = self.run_clean()
        self.assertFalse(ask.called)
        self.assertIn("빈 폴더가 없습니다.", info.call_args[0][1])
        self.assertTrue(self.p("keep", "Thumbs.db").is_file())

    def test_cancel_keeps_metadata_folders(self):
        self.touch("thumbs_only/Thumbs.db")
        app, ask, info, _warn = self.run_clean(confirm=False)
        self.assertTrue(ask.called)
        self.assertFalse(info.called)
        self.assertTrue(self.p("thumbs_only", "Thumbs.db").is_file())


if __name__ == "__main__":
    unittest.main()
