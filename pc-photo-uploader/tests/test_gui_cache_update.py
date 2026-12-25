#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 GUI — 버전 표시 · 스캔 캐시 복원/갱신 · 업데이트 확인 대화 흐름 회귀 테스트.

tkinter 창을 띄우지 않고, 실제 Tk 위젯 대신 가짜 트리/변수/노트북을 끼워
`UploaderApp` 의 메서드를 그대로 실행합니다.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import gui  # noqa: E402
import scan_cache  # noqa: E402
import updater  # noqa: E402
import version  # noqa: E402
from scanner import (CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_UPLOAD,  # noqa: E402
                     ScannedFile)


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeWidget:
    def __init__(self):
        self.options = {}

    def config(self, **kwargs):
        self.options.update(kwargs)

    def __setitem__(self, key, value):
        self.options[key] = value


class FakeNotebook:
    def __init__(self):
        self.tabs = {}

    def tab(self, index, text=None):
        if text is not None:
            self.tabs[index] = text
        return self.tabs.get(index)


class FakeTree:
    def __init__(self):
        self._values = {}
        self._order = []

    def bind(self, sequence, func):
        pass

    def get_children(self, item=""):
        return tuple(self._order)

    def insert(self, parent, index, iid=None, values=()):
        self._values[iid] = list(values)
        if iid not in self._order:
            self._order.append(iid)

    def delete(self, *items):
        for iid in items:
            self._values.pop(iid, None)
            if iid in self._order:
                self._order.remove(iid)

    def item(self, iid, option=None, **kwargs):
        if "values" in kwargs:
            self._values[iid] = list(kwargs["values"])
            return None
        if option == "values":
            return tuple(self._values[iid])
        return self._values[iid]

    def selection(self):
        return ()


def make_file(root, rel, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000.0):
    path = Path(root) / rel
    return ScannedFile(path=path, size=size, mtime=mtime, extension=path.suffix.lower(),
                       root=Path(root), sha256=sha256, category=category)


def make_app(cache=None):
    app = gui.UploaderApp.__new__(gui.UploaderApp)
    app.root = object()
    app.config_path = None
    app.files = []
    app._by_path = {}
    app.uploaded_hashes = set()
    app.deleted_hashes = set()
    app.scan_root = None
    app.busy = False
    app.worker = None
    app.cancel_event = threading.Event()
    app.upload_checked = set()
    app.delete_checked = set()
    app.deleted_checked = set()
    app.cache = cache
    app._update_checking = False
    app.upload_tree = FakeTree()
    app.delete_tree = FakeTree()
    app.deleted_tree = FakeTree()
    app.upload_info_var = FakeVar()
    app.delete_info_var = FakeVar()
    app.deleted_info_var = FakeVar()
    app.summary_var = FakeVar()
    app.scan_status_var = FakeVar()
    app.cache_info_var = FakeVar()
    app.update_status_var = FakeVar()
    app.scan_bar = FakeWidget()
    app.notebook = FakeNotebook()
    for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                 "upload_btn", "delete_btn", "deleted_upload_btn", "cancel_btn",
                 "cache_clear_btn", "cache_clear_scan_btn", "update_btn"):
        setattr(app, name, FakeWidget())
    return app


class VersionDisplayTest(unittest.TestCase):
    def test_version_is_semver_and_shown_in_title(self):
        self.assertRegex(version.APP_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(version.window_title(), f"MyAgent 사진 업로더 v{version.APP_VERSION}")
        self.assertEqual(gui.APP_TITLE, version.window_title())
        self.assertIn(version.APP_VERSION, gui.APP_TITLE)
        self.assertEqual(version.version_tag(), f"v{version.APP_VERSION}")
        self.assertEqual(version.version_tag("2.0.0"), "v2.0.0")


class ScanCacheGuiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()
        self.cache = scan_cache.ScanCache(self.tmp / "scan_cache.db")
        self.files = [
            make_file(self.scan_root, "up.jpg", "u" * 64, CATEGORY_UPLOAD, size=10, mtime=1111.0),
            make_file(self.scan_root, "dl.jpg", "d" * 64, CATEGORY_DELETE, size=20, mtime=2222.0),
            make_file(self.scan_root, "trash.jpg", "t" * 64, CATEGORY_DELETED, size=30, mtime=3333.0),
        ]
        self.scanned_at = time.time()
        self.cache.save_scan(self.scan_root, self.files, scanned_at=self.scanned_at)

    def test_restore_on_startup_shows_count_and_last_scan_time(self):
        app = make_app(self.cache)
        self.assertTrue(app._restore_cached_scan())
        self.assertEqual(len(app.files), 3)
        self.assertEqual(app.scan_root, self.scan_root)
        status = app.scan_status_var.get()
        self.assertIn("캐시에서 복원", status)
        self.assertIn("3개", status)
        self.assertIn("마지막 스캔", status)
        self.assertIn(self.cache.stats()["last_scan_at"], status)
        # 기본 체크: 업로드 대상만 체크, 삭제 가능·서버에서 지운 사진은 해제
        self.assertEqual(app.upload_checked, {str(self.scan_root / "up.jpg")})
        self.assertEqual(app.delete_checked, set())
        self.assertEqual(app.deleted_checked, set())
        self.assertEqual(app.uploaded_hashes, {"d" * 64})
        self.assertEqual(app.deleted_hashes, {"t" * 64})
        self.assertEqual(set(app.upload_tree.get_children()), {str(self.scan_root / "up.jpg")})
        self.assertEqual(set(app.delete_tree.get_children()), {str(self.scan_root / "dl.jpg")})
        self.assertEqual(set(app.deleted_tree.get_children()), {str(self.scan_root / "trash.jpg")})
        self.assertIn("캐시 3개", app.cache_info_var.get())
        self.assertIn("마지막 스캔", app.cache_info_var.get())

    def test_restore_notes_missing_folder(self):
        self.scan_root.rmdir()
        app = make_app(self.cache)
        self.assertTrue(app._restore_cached_scan())
        self.assertIn("폴더를 찾을 수 없습니다", app.scan_status_var.get())

    def test_restore_without_cache_does_nothing(self):
        empty = scan_cache.ScanCache(self.tmp / "empty.db")
        app = make_app(empty)
        self.assertFalse(app._restore_cached_scan())
        self.assertEqual(app.files, [])

    def test_scan_finished_reports_cache_reuse_counts(self):
        app = make_app(self.cache)
        app.files = [make_file(self.scan_root, "up.jpg", "u" * 64, CATEGORY_UPLOAD)]
        app.uploaded_hashes = set()
        app.deleted_hashes = set()
        app._scan_finished({"reused": 2, "hashed": 1, "total": 3})
        status = app.scan_status_var.get()
        self.assertIn("캐시 재사용 2개", status)
        self.assertIn("새로 계산 1개", status)

    def test_upload_finished_updates_cache_immediately(self):
        app = make_app(self.cache)
        app._restore_cached_scan()
        up_path = str(self.scan_root / "up.jpg")
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._upload_finished({"saved": 1, "duplicate": 0, "deleted": 0, "error": 0}, [], {"u" * 64})
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(up_path)]
        self.assertEqual(entry.category, CATEGORY_DELETE)
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_UPLOADED)
        self.assertIn(up_path, app.delete_tree.get_children())
        self.assertNotIn(up_path, app.upload_tree.get_children())

    def test_delete_finished_removes_cache_entries_immediately(self):
        app = make_app(self.cache)
        app._restore_cached_scan()
        dl_path = str(self.scan_root / "dl.jpg")
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._delete_finished(1, 20, [], {dl_path}, False)
        cached = self.cache.load_root(self.scan_root)
        self.assertNotIn(scan_cache.path_key(dl_path), cached)
        self.assertEqual(len(cached), 2)
        self.assertNotIn(dl_path, [str(f.path) for f in app.files])

    def test_clear_cache_empties_cache_and_lists(self):
        app = make_app(self.cache)
        app._restore_cached_scan()
        app.clear_cache()
        self.assertEqual(self.cache.stats()["count"], 0)
        self.assertEqual(app.files, [])
        self.assertEqual(app.upload_tree.get_children(), ())
        self.assertEqual(app.cache_info_var.get(), "캐시 비어 있음")
        self.assertIn("캐시를 비웠습니다", app.scan_status_var.get())


class UpdatePromptGuiTest(unittest.TestCase):
    def make_release(self, version="1.2.0"):
        return updater.ReleaseInfo(version=version, tag=f"v{version}",
                                   download_url="https://example.test/MyAgentUploader.exe",
                                   sha256="a" * 64, size=1024 * 1024, notes="버그 수정")

    def test_new_version_available_prompts_when_source_run(self):
        app = make_app()
        result = updater.UpdateCheck(updater.STATUS_UPDATE_AVAILABLE, version.APP_VERSION, self.make_release())
        with mock.patch.object(updater, "is_frozen", return_value=False), \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._update_check_done(result, manual=True)
        self.assertIn("새 버전 v1.2.0 있음", app.update_status_var.get())
        self.assertTrue(info.called)
        self.assertIn("소스 실행", info.call_args[0][1])
        self.assertFalse(ask.called)   # 소스 실행에서는 교체하지 않고 안내만

    def test_new_version_available_prompts_update_when_frozen(self):
        app = make_app()
        app._start_worker = mock.Mock()
        release = self.make_release()
        result = updater.UpdateCheck(updater.STATUS_UPDATE_AVAILABLE, version.APP_VERSION, release)
        with mock.patch.object(updater, "is_frozen", return_value=True), \
                mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask:
            app._update_check_done(result, manual=False)
        self.assertTrue(ask.called)
        self.assertIn("새 버전 v1.2.0", ask.call_args[0][1])
        app._start_worker.assert_called_once_with(app._update_worker, release)

    def test_declined_update_does_nothing(self):
        app = make_app()
        app._start_worker = mock.Mock()
        release = self.make_release()
        with mock.patch.object(updater, "is_frozen", return_value=True), \
                mock.patch.object(gui.messagebox, "askyesno", return_value=False):
            app._prompt_update(release)
        app._start_worker.assert_not_called()

    def test_up_to_date_manual_shows_info_auto_is_silent(self):
        app = make_app()
        result = updater.UpdateCheck(updater.STATUS_UP_TO_DATE, version.APP_VERSION, self.make_release())
        with mock.patch.object(gui.messagebox, "showinfo") as info:
            app._update_check_done(result, manual=True)
        self.assertTrue(info.called)
        self.assertIn(version.APP_VERSION, info.call_args[0][1])
        self.assertIn("최신 버전", app.update_status_var.get())

        app2 = make_app()
        with mock.patch.object(gui.messagebox, "showinfo") as info2, \
                mock.patch.object(gui.messagebox, "showwarning") as warn2:
            app2._update_check_done(result, manual=False)
        self.assertFalse(info2.called)
        self.assertFalse(warn2.called)
        self.assertEqual(app2.update_status_var.get(), "")

    def test_check_error_is_silent_on_auto_and_warns_on_manual(self):
        app = make_app()
        result = updater.UpdateCheck(updater.STATUS_ERROR, version.APP_VERSION, None, "연결하지 못했습니다")
        with mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._update_check_done(result, manual=False)
        self.assertFalse(warn.called)
        self.assertEqual(app.update_status_var.get(), "")

        app2 = make_app()
        with mock.patch.object(gui.messagebox, "showwarning") as warn2:
            app2._update_check_done(result, manual=True)
        self.assertTrue(warn2.called)
        self.assertIn("연결하지 못했습니다", warn2.call_args[0][1])
        self.assertEqual(app2.update_status_var.get(), "업데이트 확인 실패")

    def test_available_while_busy_waits_for_manual_retry(self):
        app = make_app()
        app.busy = True
        app._start_worker = mock.Mock()
        result = updater.UpdateCheck(updater.STATUS_UPDATE_AVAILABLE, version.APP_VERSION, self.make_release())
        with mock.patch.object(gui.messagebox, "showinfo") as info:
            app._update_check_done(result, manual=True)
        self.assertTrue(info.called)
        app._start_worker.assert_not_called()
        self.assertIn("새 버전 v1.2.0 있음", app.update_status_var.get())


if __name__ == "__main__":
    unittest.main()
