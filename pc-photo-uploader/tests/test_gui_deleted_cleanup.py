#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 — '서버에서 지운 사진' 탭에서 로컬 파일 정리(🗑 선택 파일 삭제) 회귀 테스트.

tkinter 창을 띄우지 않고, 실제 Tk 위젯 대신 가짜 트리/변수/노트북을 끼워
`UploaderApp` 의 메서드와 `scanner.validate_before_deleted_cleanup` 을 그대로 실행합니다.

  - 체크한 항목이 없으면 안내만 하고 확인 창을 띄우지 않음
  - 확인 문구: "선택한 N개 파일(용량)을 외장하드에서 휴지통으로 이동/영구 삭제합니다."
    + "서버 정리함(photo_trash)에서 이미 지운 사진(sha256 일치)만 지웁니다."
    + "지우기 전에 서버 상태와 파일 sha256을 다시 확인합니다."
  - No → 아무 것도 하지 않음 · Yes → 워커가 서버에 다시 물어 deleted 에 있고 uploaded 에 없는 해시만 삭제
  - 서버에서 복원·재업로드된 사진(uploaded 로 바뀜)은 지우지 않고 실패 사유에 명시
  - 로컬 안전 검사(스캔 폴더 안·심볼릭 링크 아님·일반 파일·sha256 재계산 일치) 통과한 파일만 삭제
  - 영구 삭제 옵션(permanent_var 공유) → 확인 문구와 deleter 호출 인자에 반영
  - 기존 '삭제 가능' 탭의 validate_before_delete 동작은 그대로 (약화 없음)
  - 성공한 항목은 목록·체크 집합(재할당 없음)·Treeview·scan_cache.db 에서 즉시 제거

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


class FakeTree:
    """ttk.Treeview 대신 쓰는 가짜 목록 — iid/값/체크 표시를 흉내 냅니다."""

    def __init__(self):
        self._values = {}
        self._order = []
        self._bindings = {}
        self._selection = ()

    def bind(self, sequence, func):
        self._bindings[sequence] = func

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
        return self._selection

    def marks(self):
        return {iid: self._values[iid][0] for iid in self._order}


def make_file(root, rel, sha256, category=CATEGORY_DELETED, size=100, mtime=1700000000.0):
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
                 "upload_btn", "delete_btn", "deleted_upload_btn", "deleted_delete_btn",
                 "empty_dirs_btn", "cancel_btn", "cache_clear_btn", "cache_clear_scan_btn",
                 "update_btn"):
        setattr(app, name, FakeWidget())
    app._bind_tree_checks(app.upload_tree, "upload_checked")
    app._bind_tree_checks(app.delete_tree, "delete_checked")
    app._bind_tree_checks(app.deleted_tree, "deleted_checked")
    return app


class DeletedCleanupBaseCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()
        self.cache = scan_cache.ScanCache(self.tmp / "scan_cache.db")
        self.up = make_file(self.scan_root, "up.jpg", self._write("up.jpg", b"upload-1"), CATEGORY_UPLOAD, size=40)
        self.dl = make_file(self.scan_root, "dl.jpg", self._write("dl.jpg", b"delete-1"), CATEGORY_DELETE, size=20)
        self.dd1 = make_file(self.scan_root, "gone_a.jpg", self._write("gone_a.jpg", b"trashed-1"),
                             CATEGORY_DELETED, size=50)
        self.dd2 = make_file(self.scan_root, "gone_b.jpg", self._write("gone_b.jpg", b"trashed-2"),
                             CATEGORY_DELETED, size=60)
        self.scanned_at = time.time()
        self.cache.save_scan(self.scan_root, [self.up, self.dl, self.dd1, self.dd2], scanned_at=self.scanned_at)

    def _write(self, rel, data):
        path = self.scan_root / rel
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def restored_app(self):
        app = make_app(self.cache)
        self.assertTrue(app._restore_cached_scan())
        app.scan_root = self.scan_root
        return app

    def p(self, item):
        return str(item.path)


class ValidateBeforeDeletedCleanupTest(DeletedCleanupBaseCase):
    def test_allows_still_deleted_hash_with_matching_local_file(self):
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dd1, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertTrue(ok, reason)
        self.assertEqual(reason, "")

    def test_rejects_when_hash_no_longer_in_deleted_list(self):
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dd1, deleted_hashes=[], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("정리함", reason)

    def test_rejects_when_hash_is_also_uploaded_restored_or_reuploaded(self):
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dd1, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[self.dd1.sha256], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("복원·재업로드", reason)

    def test_rejects_wrong_category(self):
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dl, deleted_hashes=[self.dl.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("서버에서 지운 사진", reason)

    def test_rejects_changed_file_content(self):
        self.dd1.path.write_bytes(b"changed-after-scan")
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dd1, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("바뀌었습니다", reason)

    def test_rejects_file_outside_scan_root(self):
        outside_dir = self.tmp / "elsewhere"
        outside_dir.mkdir()
        outside = outside_dir / "gone_a.jpg"
        outside.write_bytes(b"trashed-1")
        item = make_file(self.scan_root, "elsewhere/gone_a.jpg", self.dd1.sha256, CATEGORY_DELETED,
                         size=9)
        item.path = outside
        ok, reason = scanner.validate_before_deleted_cleanup(
            item, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("밖", reason)

    @unittest.skipIf(os.name == "nt", "Windows 에서는 심볼릭 링크 생성 권한이 필요할 수 있음")
    def test_rejects_symlink(self):
        link = self.scan_root / "link_a.jpg"
        link.symlink_to(self.dd1.path)
        item = make_file(self.scan_root, "link_a.jpg", self.dd1.sha256, CATEGORY_DELETED, size=50)
        ok, reason = scanner.validate_before_deleted_cleanup(
            item, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("심볼릭 링크", reason)

    def test_rejects_missing_file(self):
        self.dd1.path.unlink()
        ok, reason = scanner.validate_before_deleted_cleanup(
            self.dd1, deleted_hashes=[self.dd1.sha256], uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("파일이 없습니다", reason)

    def test_existing_delete_validation_is_not_weakened(self):
        # '삭제 가능' 탭 검증은 그대로 — 서버에 있음(uploaded) 확인 + delete 분류만
        ok, _ = scanner.validate_before_delete(self.dl, uploaded_hashes=[self.dl.sha256], root=self.scan_root)
        self.assertTrue(ok)
        ok, reason = scanner.validate_before_delete(self.dl, uploaded_hashes=[], root=self.scan_root)
        self.assertFalse(ok)
        self.assertIn("서버 확인 목록에 없는 사진", reason)
        ok, _ = scanner.validate_before_delete(self.dd1, uploaded_hashes=[self.dd1.sha256], root=self.scan_root)
        self.assertFalse(ok)   # deleted 분류는 '삭제 가능' 경로로 지울 수 없음


class DeletedCleanupDialogTest(DeletedCleanupBaseCase):
    def test_no_selection_shows_info_without_confirmation(self):
        app = self.restored_app()
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._delete_deleted_selected()
        self.assertTrue(info.called)
        self.assertFalse(ask.called)
        app._start_worker.assert_not_called()

    def test_only_deleted_category_items_are_considered(self):
        app = self.restored_app()
        app.deleted_checked.update({self.p(self.dl), self.p(self.up)})   # 다른 탭 항목만 체크
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._delete_deleted_selected()
        self.assertTrue(info.called)
        self.assertFalse(ask.called)
        app._start_worker.assert_not_called()

    def test_no_answer_does_nothing(self):
        app = self.restored_app()
        app.deleted_checked.add(self.p(self.dd1))
        app.permanent_var = FakeVar(False)
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask:
            app._delete_deleted_selected()
        self.assertTrue(ask.called)
        app._start_worker.assert_not_called()
        self.assertTrue(self.dd1.path.exists())
        self.assertEqual(app.deleted_checked, {self.p(self.dd1)})

    def test_yes_trash_confirm_message_and_worker_start(self):
        app = self.restored_app()
        app.deleted_checked.update({self.p(self.dd1), self.p(self.dd2)})
        app.permanent_var = FakeVar(False)
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask:
            app._delete_deleted_selected()
        question = ask.call_args[0][1]
        self.assertIn("선택한 2개 파일(110B)을 외장하드에서 휴지통으로 이동합니다.", question)
        self.assertIn("서버 정리함(photo_trash)에서 이미 지운 사진(sha256 일치)만 지웁니다.", question)
        self.assertIn("지우기 전에 서버 상태와 파일 sha256을 다시 확인합니다.", question)
        self.assertIn("휴지통에서 되돌릴 수 있습니다", question)
        self.assertNotIn("영구 삭제는 되돌릴 수 없습니다", question)
        app._start_worker.assert_called_once()
        args = app._start_worker.call_args[0]
        self.assertEqual(args[0].__func__, app._delete_deleted_worker.__func__)
        self.assertIs(args[0].__self__, app)
        self.assertEqual([f.path for f in args[1]], [self.dd1.path, self.dd2.path])
        self.assertIs(args[2], False)
        self.assertEqual(args[3], 110)

    def test_yes_permanent_shows_irreversible_warning_and_passes_permanent(self):
        app = self.restored_app()
        app.deleted_checked.add(self.p(self.dd1))
        app.permanent_var = FakeVar(True)      # '삭제 가능' 탭과 공유하는 영구 삭제 옵션
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask:
            app._delete_deleted_selected()
        question = ask.call_args[0][1]
        self.assertIn("선택한 1개 파일(50B)을 외장하드에서 영구 삭제합니다.", question)
        self.assertIn("영구 삭제는 되돌릴 수 없습니다", question)
        self.assertIn("서버 정리함(photo_trash)에서 이미 지운 사진(sha256 일치)만 지웁니다.", question)
        args = app._start_worker.call_args[0]
        self.assertIs(args[2], True)

    def test_busy_ignores_click(self):
        app = self.restored_app()
        app.busy = True
        app.deleted_checked.add(self.p(self.dd1))
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._delete_deleted_selected()
        self.assertFalse(ask.called)
        app._start_worker.assert_not_called()

    def test_set_busy_disables_deleted_delete_button(self):
        app = self.restored_app()
        app._set_busy(True)
        self.assertEqual(app.deleted_delete_btn.options.get("state"), "disabled")
        self.assertEqual(app.deleted_upload_btn.options.get("state"), "disabled")
        app._set_busy(False)
        self.assertEqual(app.deleted_delete_btn.options.get("state"), "normal")


class DeletedCleanupWorkerTest(DeletedCleanupBaseCase):
    def _run_worker(self, app, items, permanent=False, uploaded_now=None, deleted_now=None, delete_calls=None):
        posted = []

        class Client:
            def check_hashes(self, hashes, **kwargs):
                self.seen = list(hashes)
                return list(uploaded_now or []), list(deleted_now or [])

        client = Client()
        app._make_client = lambda **kwargs: client
        app._post = lambda fn, *args, **kwargs: posted.append((fn, args))
        app._update_progress = lambda *args, **kwargs: None

        def fake_delete(path, permanent=False):
            if delete_calls is not None:
                delete_calls.append((str(path), permanent))
            Path(path).unlink()

        with mock.patch.object(gui.deleter, "delete_file", side_effect=fake_delete):
            app._delete_deleted_worker(items, permanent, sum(f.size for f in items))
        return posted, client

    def test_worker_deletes_only_hashes_still_deleted_and_not_uploaded(self):
        app = self.restored_app()
        items = [self.dd1, self.dd2]
        posted, client = self._run_worker(
            app, items, permanent=False,
            uploaded_now=[self.dd2.sha256],            # 그 사이 서버에 다시 살아남
            deleted_now=[self.dd1.sha256, self.dd2.sha256])
        self.assertCountEqual(client.seen, [self.dd1.sha256, self.dd2.sha256])
        fn, args = posted[-1]
        self.assertEqual(fn.__func__, app._delete_finished.__func__)
        deleted_count, deleted_bytes, failures, removed_paths, permanent = args
        self.assertEqual(deleted_count, 1)
        self.assertEqual(deleted_bytes, 50)
        self.assertEqual(removed_paths, {self.p(self.dd1)})
        self.assertIs(permanent, False)
        self.assertEqual(len(failures), 1)
        self.assertIn("gone_b.jpg", failures[0])
        self.assertIn("복원·재업로드", failures[0])
        self.assertFalse(self.dd1.path.exists())    # 지워짐 (mock deleter 가 unlink)
        self.assertTrue(self.dd2.path.exists())     # 복원된 사진은 지우지 않음

    def test_worker_rejects_when_server_no_longer_lists_as_deleted(self):
        app = self.restored_app()
        posted, _ = self._run_worker(app, [self.dd1], deleted_now=[], uploaded_now=[])
        _, args = posted[-1]
        deleted_count, _, failures, removed_paths, _ = args
        self.assertEqual(deleted_count, 0)
        self.assertEqual(removed_paths, set())
        self.assertEqual(len(failures), 1)
        self.assertIn("정리함", failures[0])
        self.assertTrue(self.dd1.path.exists())

    def test_worker_passes_permanent_flag_to_deleter(self):
        app = self.restored_app()
        calls = []
        posted, _ = self._run_worker(app, [self.dd1], permanent=True, deleted_now=[self.dd1.sha256],
                                     delete_calls=calls)
        self.assertEqual(calls, [(self.p(self.dd1), True)])
        fn, args = posted[-1]
        self.assertIs(args[4], True)
        self.assertEqual(args[0], 1)

    def test_worker_api_error_deletes_nothing(self):
        app = self.restored_app()

        class Client:
            def check_hashes(self, hashes, **kwargs):
                raise gui.api_client.ApiError("연결 실패", status=None)

        app._make_client = lambda **kwargs: Client()
        posted = []
        app._post = lambda fn, *args, **kwargs: posted.append((fn, args))
        app._update_progress = lambda *args, **kwargs: None
        app._delete_deleted_worker([self.dd1], False, 50)
        fn, args = posted[-1]
        self.assertEqual(args[0], 0)
        self.assertEqual(args[3], set())
        self.assertIn("서버 확인에 실패해 아무것도 삭제하지 않았습니다", args[2][0])
        self.assertTrue(self.dd1.path.exists())

    def test_worker_validates_local_file_before_delete(self):
        app = self.restored_app()
        self.dd1.path.write_bytes(b"changed-after-scan")   # 스캔 뒤 내용이 바뀐 파일
        posted, _ = self._run_worker(app, [self.dd1], deleted_now=[self.dd1.sha256])
        _, args = posted[-1]
        self.assertEqual(args[0], 0)
        self.assertEqual(args[3], set())
        self.assertIn("바뀌었습니다", args[2][0])
        self.assertTrue(self.dd1.path.exists())


class DeletedCleanupEndToEndTest(DeletedCleanupBaseCase):
    def _client(self, app, uploaded_now=None, deleted_now=None):
        class Client:
            def check_hashes(self, hashes, **kwargs):
                return list(uploaded_now or []), list(deleted_now or [])

        app._make_client = mock.Mock(return_value=Client())

    def test_end_to_end_removes_successful_item_from_files_checked_tree_and_cache(self):
        app = self.restored_app()
        app.deleted_checked.update({self.p(self.dd1), self.p(self.dd2)})
        app.permanent_var = FakeVar(False)
        app._start_worker = lambda fn, *args: fn(*args)
        ref_deleted_checked = app.deleted_checked
        ref_upload = app.upload_checked
        self._client(app, uploaded_now=[self.dd2.sha256], deleted_now=[self.dd1.sha256, self.dd2.sha256])

        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn, \
                mock.patch.object(gui.deleter, "delete_file",
                                  side_effect=lambda path, permanent=False: Path(path).unlink()):
            app._delete_deleted_selected()
            app._poll_ui()

        # 성공한 dd1 은 즉시 모든 곳에서 제거, 복원된 dd2 는 목록에 남음 + 실패 사유 표시
        self.assertFalse(self.dd1.path.exists())
        self.assertTrue(self.dd2.path.exists())
        self.assertNotIn(self.p(self.dd1), [str(f.path) for f in app.files])
        self.assertNotIn(self.p(self.dd1), app._by_path)
        self.assertNotIn(self.p(self.dd1), app.deleted_tree.get_children())
        self.assertIn(self.p(self.dd2), app.deleted_tree.get_children())
        self.assertIs(app.deleted_checked, ref_deleted_checked)      # 체크 집합 재할당 금지
        self.assertIs(app.upload_checked, ref_upload)
        self.assertNotIn(self.p(self.dd1), app.deleted_checked)
        self.assertIn(self.p(self.dd2), app.deleted_checked)
        cached = self.cache.load_root(self.scan_root)
        self.assertNotIn(scan_cache.path_key(self.p(self.dd1)), cached)
        self.assertIn(scan_cache.path_key(self.p(self.dd2)), cached)
        self.assertEqual(len(cached), 3)
        # 결과 창: 성공 1건 + 실패 1건(복원·재업로드 사유)
        self.assertTrue(warn.called)
        self.assertFalse(info.called)
        msg = warn.call_args[0][1]
        self.assertIn("1개 파일을 휴지통으로 이동했습니다", msg)
        self.assertIn("실패한 1개는 목록에 그대로 남아 있습니다", msg)
        self.assertIn("복원·재업로드", msg)
        self.assertIn("실패 1건", app.scan_status_var.get())
        self.assertIs(app.busy, False)
        self.assertIn("서버에서 지운 사진 (1)", app.notebook.tabs[2])

    def test_end_to_end_permanent_delete_success_all(self):
        app = self.restored_app()
        app.deleted_checked.update({self.p(self.dd1), self.p(self.dd2)})
        app.permanent_var = FakeVar(True)
        app._start_worker = lambda fn, *args: fn(*args)
        self._client(app, deleted_now=[self.dd1.sha256, self.dd2.sha256])

        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn, \
                mock.patch.object(gui.deleter, "delete_file") as delete_file:
            app._delete_deleted_selected()
            app._poll_ui()

        self.assertEqual(delete_file.call_count, 2)
        for call in delete_file.call_args_list:
            self.assertIs(call.kwargs.get("permanent"), True)
        self.assertTrue(info.called)
        self.assertFalse(warn.called)
        self.assertIn("2개 파일을 영구 삭제했습니다", info.call_args[0][1])
        self.assertNotIn(self.p(self.dd1), app.deleted_tree.get_children())
        self.assertNotIn(self.p(self.dd2), app.deleted_tree.get_children())
        self.assertEqual(app.deleted_checked, set())
        self.assertEqual(len(self.cache.load_root(self.scan_root)), 2)   # up, dl 만 남음


if __name__ == "__main__":
    unittest.main()
