#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""빈 폴더 정리(empty_dirs) 단위 테스트 — bottom-up 제거 · 보존 규칙 · 시스템 폴더 제외.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import os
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


class EmptyDirsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "hdd"
        self.root.mkdir()

    def p(self, *parts):
        return self.root.joinpath(*parts)

    def test_nested_empty_dirs_found_bottom_up_and_removed(self):
        # root/a/b/c (3단 빈 폴더) · root/x/y (빈 폴더) · root/x/photo.jpg (파일 있음)
        (self.root / "a" / "b" / "c").mkdir(parents=True)
        (self.root / "x" / "y").mkdir(parents=True)
        keep_file = self.root / "x" / "photo.jpg"
        keep_file.write_bytes(b"x")

        found = empty_dirs.find_empty_dirs(self.root)
        paths = [str(p) for p in found]
        self.assertEqual(set(paths), {str(self.p("a", "b", "c")), str(self.p("a", "b")),
                                      str(self.p("a")), str(self.p("x", "y"))})
        # 깊은 폴더가 먼저 (bottom-up)
        self.assertLess(paths.index(str(self.p("a", "b", "c"))), paths.index(str(self.p("a", "b"))))
        self.assertLess(paths.index(str(self.p("a", "b"))), paths.index(str(self.p("a"))))
        # 파일이 들어 있는 폴더와 그 부모(x), 루트는 대상이 아닙니다
        self.assertNotIn(str(self.p("x")), paths)
        self.assertNotIn(str(self.root), paths)

        removed, failed, failures = empty_dirs.remove_empty_dirs(found)
        self.assertEqual(removed, 4)
        self.assertEqual(failed, 0)
        self.assertEqual(failures, [])
        self.assertFalse(self.p("a").exists())
        self.assertFalse(self.p("x", "y").exists())
        self.assertTrue(self.p("x").is_dir())
        self.assertTrue(keep_file.is_file())
        self.assertTrue(self.root.is_dir())

    def test_folder_with_file_is_preserved(self):
        folder = self.p("파일있음")
        folder.mkdir()
        (folder / "a.jpg").write_bytes(b"1")
        self.assertEqual(empty_dirs.find_empty_dirs(self.root), [])
        self.assertTrue(folder.is_dir())

    def test_root_folder_is_never_selected_or_removed(self):
        # 루트 자체가 비어 있어도 지우지 않습니다
        self.assertEqual(empty_dirs.find_empty_dirs(self.root), [])
        self.assertTrue(self.root.is_dir())
        # 루트 아래 빈 폴더가 여러 단계여도 루트는 목록에 없습니다
        (self.root / "one" / "two").mkdir(parents=True)
        found = empty_dirs.find_empty_dirs(self.root)
        self.assertNotIn(self.root, found)
        removed, failed, _ = empty_dirs.remove_empty_dirs(found)
        self.assertEqual((removed, failed), (2, 0))
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_system_folders_are_excluded(self):
        # 이름 대소문자가 달라도 시스템 폴더로 봅니다
        system_names = ["$RECYCLE.BIN", "System Volume Information", ".Spotlight-V100", ".Trashes"]
        for name in system_names:
            (self.root / name / "inner").mkdir(parents=True, exist_ok=True)
        # 시스템 폴더만 품은 부모도 비지 않은 폴더로 봅니다 (시스템 폴더가 남기 때문)
        (self.root / "sub" / "System Volume Information").mkdir(parents=True)
        (self.root / "lower" / "$recycle.bin").mkdir(parents=True)

        found = empty_dirs.find_empty_dirs(self.root)
        self.assertEqual(found, [])
        for name in system_names:
            self.assertTrue((self.root / name).is_dir())
        self.assertTrue((self.root / "sub").is_dir())
        self.assertTrue((self.root / "lower").is_dir())

    def test_system_folder_children_are_not_removed(self):
        # 시스템 폴더 안의 빈 폴더도 건드리지 않습니다 (내려가지 않음)
        nested = self.root / "$RECYCLE.BIN" / "S-1-5-21" / "empty"
        nested.mkdir(parents=True)
        self.assertEqual(empty_dirs.find_empty_dirs(self.root), [])
        self.assertTrue(nested.is_dir())

    def test_symlink_is_not_followed_or_removed(self):
        target = self.root / "target_dir"
        target.mkdir()
        (target / "keep.txt").write_bytes(b"k")
        link = self.root / "link_dir"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("이 환경에서는 심볼릭 링크를 만들 수 없습니다")
        found = empty_dirs.find_empty_dirs(self.root)
        self.assertEqual(found, [])
        self.assertTrue(link.is_symlink())

    def test_missing_or_file_root_returns_empty(self):
        self.assertEqual(empty_dirs.find_empty_dirs(self.root / "nope"), [])
        f = self.root / "file.txt"
        f.write_bytes(b"1")
        self.assertEqual(empty_dirs.find_empty_dirs(f), [])

    def test_remove_counts_failures_separately(self):
        (self.root / "a" / "b").mkdir(parents=True)
        (self.root / "c").mkdir()
        found = empty_dirs.find_empty_dirs(self.root)
        self.assertEqual(len(found), 3)

        real_rmdir = os.rmdir

        def fake_rmdir(path):
            if Path(path).name == "b":
                raise PermissionError("다른 프로그램에서 사용 중입니다")
            return real_rmdir(path)

        with mock.patch.object(empty_dirs.os, "rmdir", side_effect=fake_rmdir) as _:
            removed, failed, failures = empty_dirs.remove_empty_dirs(found)
        # b 실패 → 부모 a 는 실제로 비지 않아 함께 실패(OSError) · c 는 삭제 성공
        self.assertEqual(removed, 1)
        self.assertEqual(failed, 2)
        self.assertEqual({Path(p).name for p, _reason in failures}, {"a", "b"})
        self.assertTrue(any(Path(p).name == "b" and "사용 중" in reason for p, reason in failures))
        self.assertTrue(self.p("a", "b").is_dir())          # 실패한 폴더는 그대로 남습니다
        self.assertFalse(self.p("c").exists())

    def test_remove_ignores_already_gone_folders(self):
        (self.root / "gone").mkdir()
        found = empty_dirs.find_empty_dirs(self.root)
        os.rmdir(found[0])                                  # 그 사이 사라짐
        removed, failed, failures = empty_dirs.remove_empty_dirs(found)
        self.assertEqual((removed, failed, failures), (0, 0, []))

    def test_remove_empty_dirs_empty_input(self):
        self.assertEqual(empty_dirs.remove_empty_dirs([]), (0, 0, []))
        self.assertEqual(empty_dirs.remove_empty_dirs(None), (0, 0, []))

    def test_format_summary(self):
        self.assertEqual(empty_dirs.format_summary(0, 0), "0개 빈 폴더 삭제 (실패 0개)")
        self.assertEqual(empty_dirs.format_summary(12, 3), "12개 빈 폴더 삭제 (실패 3개)")

    def test_skip_names_parameter(self):
        (self.root / "custom").mkdir()
        self.assertEqual(empty_dirs.find_empty_dirs(self.root, skip_names={"CUSTOM"}), [])
        self.assertEqual(len(empty_dirs.find_empty_dirs(self.root)), 1)


if __name__ == "__main__":
    unittest.main()
