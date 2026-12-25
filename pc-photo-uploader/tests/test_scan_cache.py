#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""로컬 스캔 캐시(SQLite) 테스트 — 저장·복원·변경 감지·삭제 정리·상태 갱신.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import hashlib
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import scan_cache  # noqa: E402
import scanner  # noqa: E402
from scanner import (CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_UPLOAD,  # noqa: E402
                     ScannedFile)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_file(root, rel, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000.0):
    path = Path(root) / rel
    return ScannedFile(path=path, size=size, mtime=mtime, extension=path.suffix.lower(),
                       root=Path(root), sha256=sha256, category=category)


class ScanCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache_path = self.tmp / "scan_cache.db"
        self.cache = scan_cache.ScanCache(self.cache_path)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()

    # ---- 1. 기본 경로 ----
    def test_default_cache_path_windows_uses_appdata(self):
        # os.name 을 바꾸면 pathlib.Path 가 WindowsPath 를 만들려 하므로, 함수가 보는 os 만 가짜로 바꿉니다
        fake_os = types.SimpleNamespace(
            name="nt", environ={}, getenv=lambda key, default=None: {"APPDATA": "/tmp/appdata-test"}.get(key, default))
        with mock.patch.object(scan_cache, "os", fake_os):
            path = scan_cache.default_cache_path()
        self.assertEqual(path.parts[-2:], ("MyAgentUploader", "scan_cache.db"))
        self.assertIn("appdata-test", str(path))

    def test_default_cache_path_linux_uses_xdg_config(self):
        fake_os = types.SimpleNamespace(
            name="posix", environ={}, getenv=lambda key, default=None: {"XDG_CONFIG_HOME": "/tmp/xdg"}.get(key, default))
        with mock.patch.object(scan_cache, "os", fake_os):
            path = scan_cache.default_cache_path()
        self.assertEqual(path.parts[-2:], ("myagent-uploader", "scan_cache.db"))
        self.assertIn("xdg", str(path))

    # ---- 2. 저장 → 복원 ----
    def test_save_and_restore_last_scan(self):
        files = [
            make_file(self.scan_root, "up.jpg", "a" * 64, CATEGORY_UPLOAD, size=10, mtime=1111.0),
            make_file(self.scan_root, "sub/dl.jpg", "b" * 64, CATEGORY_DELETE, size=20, mtime=2222.0),
            make_file(self.scan_root, "trash.jpg", "c" * 64, CATEGORY_DELETED, size=30, mtime=3333.0),
        ]
        scanned_at = 1800000000.0
        self.assertEqual(self.cache.save_scan(self.scan_root, files, scanned_at=scanned_at), 3)

        restored = self.cache.restore_last()
        self.assertIsNotNone(restored)
        self.assertEqual(Path(restored.root), self.scan_root)
        self.assertEqual(restored.last_scan_ts, scanned_at)
        self.assertTrue(restored.last_scan_at)
        by_name = {f.name: f for f in restored.files}
        self.assertEqual(set(by_name), {"up.jpg", "dl.jpg", "trash.jpg"})
        self.assertEqual(by_name["up.jpg"].category, CATEGORY_UPLOAD)
        self.assertEqual(by_name["dl.jpg"].category, CATEGORY_DELETE)
        self.assertEqual(by_name["trash.jpg"].category, CATEGORY_DELETED)
        self.assertEqual(by_name["up.jpg"].sha256, "a" * 64)
        self.assertEqual(by_name["up.jpg"].size, 10)
        self.assertEqual(by_name["up.jpg"].mtime, 1111.0)
        self.assertEqual(restored.uploaded_hashes, {"b" * 64})
        self.assertEqual(restored.deleted_hashes, {"c" * 64})

        stats = self.cache.stats()
        self.assertEqual(stats["count"], 3)
        self.assertEqual(Path(stats["last_root"]), self.scan_root)

    def test_restore_last_none_when_cache_empty(self):
        self.assertIsNone(self.cache.restore_last())

    # ---- 3. path + size + mtime 이 같을 때만 캐시 재사용 ----
    def test_apply_cached_hashes_reuses_only_unchanged_size_and_mtime(self):
        cached = {
            scan_cache.path_key(self.scan_root / "same.jpg"): make_file(self.scan_root, "same.jpg", "s" * 64),
            scan_cache.path_key(self.scan_root / "size.jpg"): make_file(self.scan_root, "size.jpg", "z" * 64),
            scan_cache.path_key(self.scan_root / "mtime.jpg"): make_file(self.scan_root, "mtime.jpg", "m" * 64),
            scan_cache.path_key(self.scan_root / "nohash.jpg"): make_file(self.scan_root, "nohash.jpg", None),
        }
        files = [
            make_file(self.scan_root, "same.jpg", None, CATEGORY_UPLOAD, size=100, mtime=1700000000.0),
            make_file(self.scan_root, "size.jpg", None, CATEGORY_UPLOAD, size=101, mtime=1700000000.0),
            make_file(self.scan_root, "mtime.jpg", None, CATEGORY_UPLOAD, size=100, mtime=1700000001.0),
            make_file(self.scan_root, "nohash.jpg", None, CATEGORY_UPLOAD, size=100, mtime=1700000000.0),
            make_file(self.scan_root, "new.jpg", None, CATEGORY_UPLOAD, size=100, mtime=1700000000.0),
        ]
        reused, to_hash = scan_cache.apply_cached_hashes(files, cached)
        self.assertEqual(reused, 1)
        self.assertEqual(files[0].sha256, "s" * 64)
        self.assertEqual([f.name for f in to_hash], ["size.jpg", "mtime.jpg", "nohash.jpg", "new.jpg"])
        for item in to_hash:
            self.assertIsNone(item.sha256)

    # ---- 4. 삭제·이동된 파일은 캐시에서 정리 ----
    def test_save_scan_removes_deleted_or_moved_files(self):
        first = [make_file(self.scan_root, "a.jpg", "a" * 64),
                 make_file(self.scan_root, "b.jpg", "b" * 64)]
        self.cache.save_scan(self.scan_root, first)
        second = [make_file(self.scan_root, "a.jpg", "a" * 64),
                  make_file(self.scan_root, "moved/c.jpg", "c" * 64)]
        self.cache.save_scan(self.scan_root, second)
        cached = self.cache.load_root(self.scan_root)
        names = sorted(Path(entry.path).name for entry in cached.values())
        self.assertEqual(names, ["a.jpg", "c.jpg"])
        self.assertEqual(self.cache.stats()["count"], 2)

    def test_roots_are_isolated(self):
        other = self.tmp / "hdd2"
        other.mkdir()
        self.cache.save_scan(self.scan_root, [make_file(self.scan_root, "a.jpg", "a" * 64)])
        self.cache.save_scan(other, [make_file(other, "b.jpg", "b" * 64)])
        self.assertEqual(set(self.cache.load_root(self.scan_root)), {scan_cache.path_key(self.scan_root / "a.jpg")})
        self.assertEqual(set(self.cache.load_root(other)), {scan_cache.path_key(other / "b.jpg")})
        restored = self.cache.restore_last(other)
        self.assertEqual([f.name for f in restored.files], ["b.jpg"])

    # ---- 5. 업로드 완료 → 캐시 상태 즉시 갱신 ----
    def test_mark_uploaded_flips_category_and_server_state(self):
        files = [make_file(self.scan_root, "up.jpg", "u" * 64, CATEGORY_UPLOAD)]
        self.cache.save_scan(self.scan_root, files)
        self.assertEqual(self.cache.mark_uploaded(["u" * 64]), 1)
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.scan_root / "up.jpg")]
        self.assertEqual(entry.category, CATEGORY_DELETE)
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_UPLOADED)
        restored = self.cache.restore_last()
        self.assertIn("u" * 64, restored.uploaded_hashes)

    def test_mark_uploaded_does_not_revive_server_deleted_photo(self):
        files = [make_file(self.scan_root, "trash.jpg", "t" * 64, CATEGORY_DELETED)]
        self.cache.save_scan(self.scan_root, files)
        self.assertEqual(self.cache.mark_uploaded(["t" * 64]), 0)
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.scan_root / "trash.jpg")]
        self.assertEqual(entry.category, CATEGORY_DELETED)
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_DELETED)

    # ---- 6. 외장하드 삭제 완료 → 캐시에서 즉시 제거 ----
    def test_remove_paths_deletes_cache_entries(self):
        files = [make_file(self.scan_root, "a.jpg", "a" * 64),
                 make_file(self.scan_root, "b.jpg", "b" * 64)]
        self.cache.save_scan(self.scan_root, files)
        self.assertEqual(self.cache.remove_paths([str(self.scan_root / "a.jpg")]), 1)
        cached = self.cache.load_root(self.scan_root)
        self.assertEqual([Path(entry.path).name for entry in cached.values()], ["b.jpg"])
        self.assertEqual(self.cache.stats()["count"], 1)

    # ---- 7. 비우기 ----
    def test_clear_and_clear_root(self):
        other = self.tmp / "hdd2"
        other.mkdir()
        self.cache.save_scan(self.scan_root, [make_file(self.scan_root, "a.jpg", "a" * 64)])
        self.cache.save_scan(other, [make_file(other, "b.jpg", "b" * 64)])
        self.cache.clear_root(other)
        self.assertEqual(self.cache.stats()["count"], 1)
        self.cache.clear()
        self.assertEqual(self.cache.stats()["count"], 0)
        self.assertIsNone(self.cache.restore_last())

    # ---- 8. 실제 파일 스캔과 함께: 새 파일·변경 파일만 해시 ----
    def test_rescan_hashes_only_new_or_changed_files(self):
        (self.scan_root / "a.jpg").write_bytes(b"photo-a")
        (self.scan_root / "b.jpg").write_bytes(b"photo-b")
        files = scanner.scan_folder(self.scan_root)
        scanner.hash_files(files)
        scanner.classify_files(files, uploaded_hashes={sha(b"photo-b")}, deleted_hashes=set())
        self.cache.save_scan(self.scan_root, files)

        # 다시 스캔 → 모두 캐시 재사용 (해시할 파일 0)
        files2 = scanner.scan_folder(self.scan_root)
        reused, to_hash = scan_cache.apply_cached_hashes(files2, self.cache.load_root(self.scan_root))
        self.assertEqual((reused, len(to_hash)), (2, 0))
        self.assertEqual({f.sha256 for f in files2}, {sha(b"photo-a"), sha(b"photo-b")})

        # b.jpg 내용 변경 + c.jpg 새 파일 → 변경·신규 2개만 해시
        (self.scan_root / "b.jpg").write_bytes(b"photo-b-changed")
        (self.scan_root / "c.jpg").write_bytes(b"photo-c")
        os.utime(self.scan_root / "b.jpg", (1700000000, 1700000000))
        files3 = scanner.scan_folder(self.scan_root)
        reused3, to_hash3 = scan_cache.apply_cached_hashes(files3, self.cache.load_root(self.scan_root))
        self.assertEqual(reused3, 1)
        self.assertEqual(sorted(f.name for f in to_hash3), ["b.jpg", "c.jpg"])
        scanner.hash_files(to_hash3)
        by_name = {f.name: f for f in files3}
        self.assertEqual(by_name["b.jpg"].sha256, sha(b"photo-b-changed"))
        self.assertEqual(by_name["c.jpg"].sha256, sha(b"photo-c"))

        # a.jpg 삭제 → 저장 시 캐시에서 정리
        (self.scan_root / "a.jpg").unlink()
        files4 = scanner.scan_folder(self.scan_root)
        scanner.hash_files(files4)
        scanner.classify_files(files4, set(), set())
        self.cache.save_scan(self.scan_root, files4)
        cached = self.cache.load_root(self.scan_root)
        self.assertEqual(sorted(Path(entry.path).name for entry in cached.values()), ["b.jpg", "c.jpg"])
        self.assertLessEqual(self.cache.stats()["last_scan_ts"], time.time())


if __name__ == "__main__":
    unittest.main()
