#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 GUI — 삭제 후 목록/체크/캐시 즉시 제거 · 더블클릭 열기 · 빈 폴더 정리 대화 흐름 회귀 테스트.

tkinter 창을 띄우지 않고, 실제 Tk 위젯 대신 가짜 트리/변수/노트북을 끼워
`UploaderApp` 의 메서드를 그대로 실행합니다.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import hashlib
import os
import queue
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
import scanner  # noqa: E402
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


class FakeRoot:
    def __init__(self):
        self.after_calls = []

    def after(self, ms, fn=None, *args):
        self.after_calls.append((ms, fn))
        return "after#1"


class FakeEvent:
    def __init__(self, x=10, y=20):
        self.x = x
        self.y = y


class FakeTree:
    """ttk.Treeview 대신 쓰는 가짜 목록 — iid/값/체크 표시 · 이벤트 · 오류 상황을 흉내 냅니다."""

    def __init__(self):
        self._values = {}
        self._order = []
        self._bindings = {}
        self._selection = ()
        self.click_row = None
        self.click_column = "#1"
        self.click_region = "cell"
        self.fail_bulk_delete = False
        self.fail_duplicate_insert = False

    def bind(self, sequence, func):
        self._bindings[sequence] = func

    def fire(self, sequence, event=None):
        return self._bindings[sequence](event if event is not None else FakeEvent())

    def get_children(self, item=""):
        return tuple(self._order)

    def insert(self, parent, index, iid=None, values=()):
        if self.fail_duplicate_insert and iid in self._values:
            raise gui.tk.TclError(f"Item {iid} already exists")
        self._values[iid] = list(values)
        if iid not in self._order:
            self._order.append(iid)

    def delete(self, *items):
        if self.fail_bulk_delete and len(items) > 1:
            raise gui.tk.TclError("bulk delete failed")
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
        return self._selection

    def select(self, *items):
        self._selection = tuple(items)

    def identify(self, what, x, y):
        if what == "region":
            return self.click_region if self.click_row else "nothing"
        if what == "column":
            return self.click_column
        if what == "row":
            return self.click_row or ""
        return ""

    def identify_column(self, x):
        return self.click_column

    def identify_row(self, y):
        return self.click_row or ""

    def marks(self):
        return {iid: self._values[iid][0] for iid in self._order}


def make_file(root, rel, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000.0):
    path = Path(root) / rel
    return ScannedFile(path=path, size=size, mtime=mtime, extension=path.suffix.lower(),
                       root=Path(root), sha256=sha256, category=category)


def make_app(cache=None):
    app = gui.UploaderApp.__new__(gui.UploaderApp)
    app.root = FakeRoot()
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
    app._ui_queue = queue.Queue()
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
    app.folder_var = FakeVar()
    app.scan_bar = FakeWidget()
    app.notebook = FakeNotebook()
    for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                 "upload_btn", "delete_btn", "deleted_upload_btn", "empty_dirs_btn",
                 "cancel_btn", "cache_clear_btn", "cache_clear_scan_btn", "update_btn"):
        setattr(app, name, FakeWidget())
    app._bind_tree_checks(app.upload_tree, "upload_checked")
    app._bind_tree_checks(app.delete_tree, "delete_checked")
    app._bind_tree_checks(app.deleted_tree, "deleted_checked")
    return app


class BaseCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()
        self.cache = scan_cache.ScanCache(self.tmp / "scan_cache.db")
        self.dl1 = make_file(self.scan_root, "dl1.jpg", self._make_content("dl1.jpg", b"delete-1"), CATEGORY_DELETE, size=20)
        self.dl2 = make_file(self.scan_root, "dl2.jpg", self._make_content("dl2.jpg", b"delete-2"), CATEGORY_DELETE, size=30)
        self.up1 = make_file(self.scan_root, "up1.jpg", self._make_content("up1.jpg", b"upload-1"), CATEGORY_UPLOAD, size=40)
        self.dd1 = make_file(self.scan_root, "dd1.jpg", self._make_content("dd1.jpg", b"trashed-1"), CATEGORY_DELETED, size=50)
        self.scanned_at = time.time()
        self.cache.save_scan(self.scan_root, [self.dl1, self.dl2, self.up1, self.dd1], scanned_at=self.scanned_at)

    def restored_app(self):
        app = make_app(self.cache)
        self.assertTrue(app._restore_cached_scan())
        return app

    def _make_content(self, rel, data):
        """실제 파일 내용과 그 sha256 — _delete_worker 의 삭제 전 재검증(sha256)을 통과하도록."""
        path = self.scan_root / rel
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def p(self, item):
        return str(item.path)


class DeleteListRefreshTest(BaseCase):
    def test_delete_finished_removes_item_from_files_checked_tree_and_cache(self):
        app = self.restored_app()
        app.delete_checked.add(self.p(self.dl1))
        app.delete_checked.add(self.p(self.dl2))
        app.upload_checked.add(self.p(self.up1))
        ref_checked = app.delete_checked
        ref_upload = app.upload_checked

        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._delete_finished(1, 20, [], {self.p(self.dl1)}, False)

        # 1) 메모리 목록
        self.assertEqual({str(f.path) for f in app.files},
                         {self.p(self.dl2), self.p(self.up1), self.p(self.dd1)})
        self.assertNotIn(self.p(self.dl1), app._by_path)
        # 2) 체크 집합 — 같은 객체(재할당 금지), 지운 항목만 빠짐
        self.assertIs(app.delete_checked, ref_checked)
        self.assertIs(app.upload_checked, ref_upload)
        self.assertNotIn(self.p(self.dl1), app.delete_checked)
        self.assertIn(self.p(self.dl2), app.delete_checked)
        self.assertIn(self.p(self.up1), app.upload_checked)
        # 3) Treeview 표시
        self.assertNotIn(self.p(self.dl1), app.delete_tree.get_children())
        self.assertNotIn(self.p(self.dl1), app.delete_tree.marks())
        self.assertIn(self.p(self.dl2), app.delete_tree.get_children())
        self.assertIn(self.p(self.up1), app.upload_tree.get_children())
        self.assertIn(self.p(self.dd1), app.deleted_tree.get_children())
        # 4) SQLite 캐시
        cached = self.cache.load_root(self.scan_root)
        self.assertNotIn(scan_cache.path_key(self.p(self.dl1)), cached)
        self.assertEqual(len(cached), 3)
        self.assertIn(scan_cache.path_key(self.p(self.dl2)), cached)
        # 안내
        self.assertTrue(info.called)
        msg = info.call_args[0][1]
        self.assertIn("1개 파일을 휴지통으로 이동했습니다", msg)
        self.assertIn("목록에서 바로 뺐습니다", msg)
        self.assertFalse(warn.called)
        self.assertIn("삭제 완료", app.scan_status_var.get())
        # 탭 제목 개수도 즉시 줄어듭니다
        self.assertIn("삭제 가능 (1)", app.notebook.tabs[1])
        self.assertIn("업로드 대상 (1)", app.notebook.tabs[0])

    def test_delete_finished_matches_path_text_variants(self):
        """같은 파일을 다른 표기(중복 구분자 · '.' 조각)로 넘겨도 빠져야 합니다."""
        app = self.restored_app()
        app.delete_checked.add(self.p(self.dl1))
        variant = os.path.join(os.path.dirname(self.p(self.dl1)), os.curdir, os.path.basename(self.p(self.dl1)))
        self.assertNotEqual(variant, self.p(self.dl1))
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._delete_finished(1, 20, [], {variant}, False)
        self.assertNotIn(self.p(self.dl1), [str(f.path) for f in app.files])
        self.assertNotIn(self.p(self.dl1), app.delete_tree.get_children())
        self.assertNotIn(self.p(self.dl1), app.delete_checked)
        self.assertNotIn(scan_cache.path_key(self.p(self.dl1)), self.cache.load_root(self.scan_root))

    @unittest.skipUnless(os.name == "nt", "Windows 대소문자 경로 비교")
    def test_delete_finished_windows_case_insensitive(self):
        app = self.restored_app()
        app.delete_checked.add(self.p(self.dl1))
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._delete_finished(1, 20, [], {self.p(self.dl1).upper()}, False)
        self.assertNotIn(self.p(self.dl1), [str(f.path) for f in app.files])
        self.assertNotIn(self.p(self.dl1), app.delete_tree.get_children())

    def test_delete_finished_keeps_failed_item_and_shows_reason(self):
        app = self.restored_app()
        app.delete_checked.add(self.p(self.dl1))
        app.delete_checked.add(self.p(self.dl2))
        reason = "dl2.jpg: 파일 내용이 스캔 뒤 바뀌었습니다"
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._delete_finished(1, 20, [reason], {self.p(self.dl1)}, False)
        self.assertTrue(warn.called)
        self.assertFalse(info.called)
        msg = warn.call_args[0][1]
        self.assertIn("실패한 1개는 목록에 그대로 남아 있습니다", msg)
        self.assertIn(reason, msg)
        # 실패한 항목은 목록 · 체크 · 캐시에 그대로
        self.assertIn(self.p(self.dl2), [str(f.path) for f in app.files])
        self.assertIn(self.p(self.dl2), app.delete_tree.get_children())
        self.assertIn(self.p(self.dl2), app.delete_checked)
        self.assertIn(scan_cache.path_key(self.p(self.dl2)), self.cache.load_root(self.scan_root))
        self.assertIn("실패 1건", app.scan_status_var.get())

    def test_delete_selected_flow_end_to_end_updates_list(self):
        """_delete_selected → _delete_worker → UI 큐 → _delete_finished 전체 흐름."""
        app = self.restored_app()
        app.scan_root = self.scan_root
        app.delete_checked.add(self.p(self.dl1))
        app.permanent_var = type("PV", (), {"get": lambda self: False})()

        class Client:
            def check_hashes(self, hashes, **kwargs):
                return list(hashes), []      # 보낸 해시는 모두 '서버에 있음'으로 확인

        client = Client()
        app._make_client = mock.Mock(return_value=client)
        app._start_worker = lambda fn, *args: fn(*args)

        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask, \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn, \
                mock.patch.object(gui.deleter, "delete_file",
                                  side_effect=lambda path, permanent=False: Path(path).unlink()):
            app._delete_selected()
            self.assertTrue(ask.called)
            app._poll_ui()

        self.assertFalse(self.dl1.path.exists())
        self.assertNotIn(self.p(self.dl1), app.delete_tree.get_children())
        self.assertNotIn(self.p(self.dl1), [str(f.path) for f in app.files])
        self.assertNotIn(self.p(self.dl1), app.delete_checked)
        self.assertNotIn(scan_cache.path_key(self.p(self.dl1)), self.cache.load_root(self.scan_root))
        self.assertTrue(info.called)
        self.assertFalse(warn.called)
        self.assertIs(app.busy, False)

    def test_render_trees_survives_bulk_delete_error_and_duplicate_paths(self):
        app = self.restored_app()
        app.delete_tree.fail_bulk_delete = True
        app.delete_tree.fail_duplicate_insert = True
        # 같은 경로가 두 번 들어 있어도 예외 없이 한 줄만 그립니다
        app.files = [self.dl1, self.dl2, ScannedFile(path=self.dl2.path, size=30, mtime=1.0,
                                                      extension=".jpg", root=self.scan_root,
                                                      sha256=self.dl2.sha256, category=CATEGORY_DELETE)]
        app._render_trees()
        self.assertEqual(set(app.delete_tree.get_children()), {self.p(self.dl1), self.p(self.dl2)})

    def test_render_trees_retries_insert_after_removing_stale_row(self):
        app = self.restored_app()
        # 목록에 같은 iid 가 남아 있는데 지우기가 한 번에 안 되는 상황을 흉내
        app.delete_tree.insert("", "end", iid=self.p(self.dl1), values=("☐", "old", "", "", ""))
        app.delete_tree.fail_bulk_delete = True
        app._render_trees()
        self.assertEqual(set(app.delete_tree.get_children()), {self.p(self.dl1), self.p(self.dl2)})
        self.assertEqual(app.delete_tree.marks()[self.p(self.dl1)], "☐")


class DoubleClickOpenTest(BaseCase):
    def test_double_click_on_content_column_opens_file_without_toggling(self):
        app = self.restored_app()
        tree = app.upload_tree
        tree.click_row = self.p(self.up1)
        tree.click_column = "#2"        # 파일 이름 칸
        with mock.patch.object(gui, "open_with_default_app") as opener:
            tree.fire("<Double-1>")
        opener.assert_called_once()
        self.assertEqual(str(opener.call_args[0][0]), self.p(self.up1))
        self.assertIn(self.p(self.up1), app.upload_checked)   # 업로드 대상은 기본 체크 — 토글되지 않음

    def test_double_click_on_check_column_toggles_and_does_not_open(self):
        app = self.restored_app()
        tree = app.delete_tree
        tree.click_row = self.p(self.dl1)
        tree.click_column = "#1"        # 선택 칸
        with mock.patch.object(gui, "open_with_default_app") as opener:
            result = tree.fire("<Double-1>")
        self.assertEqual(result, "break")
        self.assertFalse(opener.called)
        self.assertEqual(app.delete_checked, {self.p(self.dl1)})

    def test_double_click_works_on_delete_and_deleted_tabs(self):
        app = self.restored_app()
        with mock.patch.object(gui, "open_with_default_app") as opener:
            app.delete_tree.click_row = self.p(self.dl1)
            app.delete_tree.click_column = "#3"     # 경로 칸
            app.delete_tree.fire("<Double-1>")
            app.deleted_tree.click_row = self.p(self.dd1)
            app.deleted_tree.click_column = "#4"    # 크기 칸
            app.deleted_tree.fire("<Double-1>")
        self.assertEqual([str(c.args[0]) for c in opener.call_args_list], [self.p(self.dl1), self.p(self.dd1)])
        self.assertEqual(app.delete_checked, set())
        self.assertEqual(app.deleted_checked, set())

    def test_double_click_on_empty_area_does_nothing(self):
        app = self.restored_app()
        tree = app.delete_tree
        tree.click_row = None
        with mock.patch.object(gui, "open_with_default_app") as opener:
            self.assertIsNone(tree.fire("<Double-1>"))
        self.assertFalse(opener.called)

    def test_double_click_missing_file_shows_friendly_warning(self):
        app = self.restored_app()
        tree = app.delete_tree
        tree.click_row = self.p(self.dl1)
        tree.click_column = "#2"
        self.dl1.path.unlink()                       # 그 사이 파일이 사라짐
        with mock.patch.object(gui, "open_with_default_app") as opener, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            tree.fire("<Double-1>")
        self.assertFalse(opener.called)
        self.assertTrue(warn.called)
        self.assertIn("파일이 없어 열 수 없습니다", warn.call_args[0][1])
        self.assertIn(self.p(self.dl1), warn.call_args[0][1])

    def test_open_failure_shows_warning(self):
        app = self.restored_app()
        with mock.patch.object(gui, "open_with_default_app", side_effect=OSError("연결된 프로그램 없음")), \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            ok = app._open_local_path(self.p(self.dl1))
        self.assertFalse(ok)
        self.assertIn("파일을 열지 못했습니다", warn.call_args[0][1])
        self.assertIn("연결된 프로그램 없음", warn.call_args[0][1])

    def test_open_with_default_app_dispatch_per_os(self):
        target = str(self.tmp / "photo one.jpg")
        with mock.patch.object(gui.os, "name", "nt"), \
                mock.patch.object(gui.os, "startfile", create=True) as startfile:
            gui.open_with_default_app(target)
        startfile.assert_called_once_with(target)

        # Windows 에서도 macOS 분기를 타도록 os.name 도 함께 바꿉니다
        with mock.patch.object(gui.os, "name", "posix"), \
                mock.patch.object(gui.sys, "platform", "darwin"), \
                mock.patch.object(gui.subprocess, "Popen") as popen:
            gui.open_with_default_app(target)
        self.assertEqual(popen.call_args[0][0][0], "open")
        self.assertEqual(popen.call_args[0][0][1], target)

        with mock.patch.object(gui.os, "name", "posix"), \
                mock.patch.object(gui.sys, "platform", "linux"), \
                mock.patch.object(gui.subprocess, "Popen") as popen:
            gui.open_with_default_app(target)
        self.assertEqual(popen.call_args[0][0][0], "xdg-open")
        self.assertEqual(popen.call_args[0][0][1], target)


class CleanEmptyDirsGuiTest(BaseCase):
    def test_missing_folder_warns(self):
        app = make_app(self.cache)
        app.folder_var.set("")
        with mock.patch.object(gui.messagebox, "showwarning") as warn:
            app.clean_empty_dirs()
        self.assertTrue(warn.called)
        self.assertIn("먼저 선택해 주세요", warn.call_args[0][1])

    def test_no_empty_dirs_shows_message(self):
        app = make_app(self.cache)
        app.folder_var.set(str(self.scan_root))
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "askyesno") as ask:
            app.clean_empty_dirs()
        self.assertFalse(ask.called)
        self.assertTrue(info.called)
        self.assertIn("빈 폴더가 없습니다.", info.call_args[0][1])
        self.assertIn("빈 폴더가 없습니다", app.scan_status_var.get())

    def test_confirm_removes_empty_dirs_and_reports(self):
        app = make_app(self.cache)
        nested = self.scan_root / "empty_a" / "empty_b"
        nested.mkdir(parents=True)
        (self.scan_root / "empty_c").mkdir()
        app.folder_var.set(str(self.scan_root))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask, \
                mock.patch.object(gui.messagebox, "showinfo") as info:
            app.clean_empty_dirs()
        self.assertTrue(ask.called)
        confirm = ask.call_args[0][1]
        self.assertIn("빈 폴더 3개를 삭제할까요?", confirm)
        self.assertIn(str(nested), confirm)              # 샘플 경로 표시
        self.assertEqual(set(info.call_args[0][1].splitlines()[-1:]), {"3개 빈 폴더 삭제 (실패 0개)"})
        self.assertIn("3개 빈 폴더 삭제 (실패 0개)", app.scan_status_var.get())
        self.assertFalse((self.scan_root / "empty_a").exists())
        self.assertFalse((self.scan_root / "empty_c").exists())
        self.assertTrue(self.scan_root.is_dir())
        self.assertTrue(self.up1.path.is_file())

    def test_cancel_does_not_remove(self):
        app = make_app(self.cache)
        empty = self.scan_root / "keep_me"
        empty.mkdir()
        app.folder_var.set(str(self.scan_root))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False), \
                mock.patch.object(gui.messagebox, "showinfo") as info:
            app.clean_empty_dirs()
        self.assertFalse(info.called)
        self.assertTrue(empty.is_dir())

    def test_sample_list_is_limited(self):
        app = make_app(self.cache)
        for i in range(25):
            (self.scan_root / f"empty_{i:02d}").mkdir()
        app.folder_var.set(str(self.scan_root))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask:
            app.clean_empty_dirs()
        confirm = ask.call_args[0][1]
        self.assertIn("빈 폴더 25개를 삭제할까요?", confirm)
        self.assertIn("… 외 5개", confirm)

    def test_failures_are_reported(self):
        app = make_app(self.cache)
        (self.scan_root / "empty_x").mkdir()
        app.folder_var.set(str(self.scan_root))
        busy = self.scan_root / "busy"
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.empty_dirs, "remove_empty_dirs",
                                  return_value=(1, 1, [(busy, "Permission denied")])), \
                mock.patch.object(gui.messagebox, "showwarning") as warn, \
                mock.patch.object(gui.messagebox, "showinfo") as info:
            app.clean_empty_dirs()
        self.assertFalse(info.called)
        self.assertTrue(warn.called)
        msg = warn.call_args[0][1]
        self.assertIn("1개 빈 폴더 삭제 (실패 1개)", msg)
        self.assertIn("Permission denied", msg)
        self.assertIn(str(busy), msg)
        self.assertIn("1개 빈 폴더 삭제 (실패 1개)", app.scan_status_var.get())


if __name__ == "__main__":
    unittest.main()
