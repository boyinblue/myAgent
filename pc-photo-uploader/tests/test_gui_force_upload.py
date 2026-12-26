#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 — '서버에서 지운 사진 → ⬆ 선택 강제 업로드 (Yes/No 확인)' 회귀 테스트

tkinter 창을 띄우지 않고, 실제 Tk 위젯 대신 가짜 트리/변수/노트북을 끼워
`UploaderApp` 의 메서드를 그대로 실행합니다.

  - 체크한 항목이 없으면 안내만 하고 확인 창을 띄우지 않음
  - Yes/No 확인 창 문구: "선택한 N개 파일은 예전에 서버에서 지운 기록이 있습니다.\n정말 다시 업로드할까요?"
  - No → 아무 것도 하지 않음 · Yes → force=True 로 업로드 작업 시작
  - 업로드 요청에 force=True (api_client 는 X-Force-Upload: 1 헤더)
  - 강제 업로드 성공 → 목록·체크 집합(.discard)·scan_cache.db 에서 '서버에서 지운 사진' 상태가 빠지고 '삭제 가능'으로 이동
  - 서버가 여전히 deleted 로 거절하면(구버전 서버) 목록에 그대로 남음

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import api_client  # noqa: E402
import gui  # noqa: E402
import scan_cache  # noqa: E402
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
        self._selection = ()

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
        return self._selection

    def marks(self):
        return {iid: self._values[iid][0] for iid in self._order}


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
    app._ui_queue = None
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


class ForceUploadDialogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()
        self.cache = scan_cache.ScanCache(self.tmp / "scan_cache.db")
        self.up = make_file(self.scan_root, "up.jpg", "u" * 64, CATEGORY_UPLOAD, size=10)
        self.dl = make_file(self.scan_root, "dl.jpg", "d" * 64, CATEGORY_DELETE, size=20)
        self.dd1 = make_file(self.scan_root, "gone_a.jpg", "a" * 64, CATEGORY_DELETED, size=30)
        self.dd2 = make_file(self.scan_root, "gone_b.jpg", "b" * 64, CATEGORY_DELETED, size=40)
        self.cache.save_scan(self.scan_root, [self.up, self.dl, self.dd1, self.dd2], scanned_at=time.time())
        self.app = make_app(self.cache)
        self.assertTrue(self.app._restore_cached_scan())

    def p(self, item):
        return str(item.path)

    def test_no_selection_shows_info_without_confirmation(self):
        app = self.app
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._force_upload_selected()
        self.assertTrue(info.called)
        self.assertFalse(ask.called)
        app._start_worker.assert_not_called()

    def test_no_answer_does_nothing(self):
        app = self.app
        app.deleted_checked.add(self.p(self.dd1))
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as ask:
            app._force_upload_selected()
        self.assertTrue(ask.called)
        app._start_worker.assert_not_called()
        self.assertEqual(app.deleted_checked, {self.p(self.dd1)})
        self.assertIn(self.p(self.dd1), app.deleted_tree.get_children())

    def test_yes_starts_worker_with_force_and_asks_exact_question(self):
        app = self.app
        app.deleted_checked.update({self.p(self.dd1), self.p(self.dd2)})
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask:
            app._force_upload_selected()
        self.assertTrue(ask.called)
        question = ask.call_args[0][1]
        self.assertIn("선택한 2개 파일은 예전에 서버에서 지운 기록이 있습니다.\n정말 다시 업로드할까요?", question)
        app._start_worker.assert_called_once()
        args = app._start_worker.call_args[0]
        self.assertEqual(args[0].__func__, app._upload_worker.__func__)
        self.assertIs(args[0].__self__, app)
        self.assertEqual([f.path for f in args[1]], [self.dd1.path, self.dd2.path])
        self.assertEqual(args[2], 70)
        self.assertIs(args[3], True)

    def test_busy_ignores_click(self):
        app = self.app
        app.busy = True
        app.deleted_checked.add(self.p(self.dd1))
        app._start_worker = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._force_upload_selected()
        self.assertFalse(ask.called)
        app._start_worker.assert_not_called()


class ForceUploadWorkerTest(unittest.TestCase):
    def _app(self, calls, responses):
        app = gui.UploaderApp.__new__(gui.UploaderApp)
        app.root = object()
        app.cancel_event = threading.Event()
        app._post = lambda fn, *args, **kwargs: None
        app._update_progress = lambda *args, **kwargs: None

        class FakeClient:
            def upload_file(self, path, **kwargs):
                calls.append({"path": Path(path), **kwargs})
                return responses.pop(0)

        app._make_client = lambda **kwargs: FakeClient()
        return app

    def _item(self, tmp, name="gone.jpg", sha="a" * 64):
        path = Path(tmp) / name
        path.write_bytes(b"photo-bytes")
        return ScannedFile(path=path, size=len(b"photo-bytes"), mtime=1700000000.0,
                           extension=".jpg", sha256=sha, category=CATEGORY_DELETED)

    def test_worker_passes_force_true_and_counts_saved(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls, responses = [], [{"status": "saved", "sha256": "a" * 64, "path": "Pictures/05년도/200501/gone.jpg"}]
        app = self._app(calls, responses)
        posted = []
        app._post = lambda fn, *args, **kwargs: posted.append((fn, args))
        app._upload_worker([self._item(tmp.name)], 11, True)
        self.assertEqual(calls[0].get("force"), True)
        fn, args = posted[-1]
        self.assertEqual(fn.__func__, app._upload_finished.__func__)
        self.assertEqual(args[0]["saved"], 1)
        self.assertEqual(args[2], {"a" * 64})
        self.assertIs(args[3], True)

    def test_worker_does_not_send_force_for_normal_upload(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls, responses = [], [{"status": "saved"}]
        app = self._app(calls, responses)
        app._upload_worker([self._item(tmp.name)], 11)
        self.assertNotIn("force", calls[0])

    def test_worker_treats_deleted_response_as_not_uploaded_even_with_duplicate_status(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls, responses = [], [{"status": "duplicate", "deleted": True, "reason": "photo_trash", "path": None}]
        app = self._app(calls, responses)
        posted = []
        app._post = lambda fn, *args, **kwargs: posted.append((fn, args))
        app._upload_worker([self._item(tmp.name)], 11, True)
        fn, args = posted[-1]
        self.assertEqual(args[0]["deleted"], 1)
        self.assertEqual(args[0]["duplicate"], 0)
        self.assertEqual(args[2], set())   # 성공으로 세지 않음


class ForceUploadFinishedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scan_root = self.tmp / "hdd"
        self.scan_root.mkdir()
        self.cache = scan_cache.ScanCache(self.tmp / "scan_cache.db")
        self.up = make_file(self.scan_root, "up.jpg", "u" * 64, CATEGORY_UPLOAD)
        self.dl = make_file(self.scan_root, "dl.jpg", "d" * 64, CATEGORY_DELETE)
        self.dd1 = make_file(self.scan_root, "gone_a.jpg", "a" * 64, CATEGORY_DELETED)
        self.dd2 = make_file(self.scan_root, "gone_b.jpg", "b" * 64, CATEGORY_DELETED)
        self.cache.save_scan(self.scan_root, [self.up, self.dl, self.dd1, self.dd2], scanned_at=time.time())
        self.app = make_app(self.cache)
        self.assertTrue(self.app._restore_cached_scan())

    def p(self, item):
        return str(item.path)

    def test_forced_success_moves_item_to_delete_list_and_cache(self):
        app = self.app
        app.deleted_checked.update({self.p(self.dd1), self.p(self.dd2)})
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._upload_finished({"saved": 1, "duplicate": 0, "deleted": 0, "error": 0}, [], {"a" * 64}, forced=True)
        self.assertTrue(info.called)
        self.assertFalse(warn.called)
        # 목록: 성공한 dd1 은 '서버에서 지운 사진'에서 빠지고 '삭제 가능'으로 이동, 실패 dd2 는 그대로
        self.assertNotIn(self.p(self.dd1), app.deleted_tree.get_children())
        self.assertIn(self.p(self.dd1), app.delete_tree.get_children())
        self.assertIn(self.p(self.dd2), app.deleted_tree.get_children())
        # 체크 집합: 성공한 항목은 discard, 남은 항목은 유지
        self.assertEqual(app.deleted_checked, {self.p(self.dd2)})
        # 해시 집합
        self.assertIn("a" * 64, app.uploaded_hashes)
        self.assertNotIn("a" * 64, app.deleted_hashes)
        self.assertIn("b" * 64, app.deleted_hashes)
        # 스캔 캐시: deleted → uploaded(삭제 가능)
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.dd1.path)]
        self.assertEqual(entry.category, CATEGORY_DELETE)
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_UPLOADED)
        other = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.dd2.path)]
        self.assertEqual(other.category, CATEGORY_DELETED)
        # 다음 스캔 없이 복원해도 유지
        restored = self.cache.restore_last()
        self.assertIn("a" * 64, restored.uploaded_hashes)
        self.assertNotIn("a" * 64, restored.deleted_hashes)
        # 결과 문구
        self.assertIn("이제 '삭제 가능' 목록에 나타납니다", info.call_args[0][1])

    def test_forced_upload_rejected_by_server_keeps_item_in_deleted_list(self):
        app = self.app
        app.deleted_checked.add(self.p(self.dd1))
        with mock.patch.object(gui.messagebox, "showinfo") as info, \
                mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._upload_finished({"saved": 0, "duplicate": 0, "deleted": 1, "error": 0}, [], set(), forced=True)
        self.assertFalse(warn.called)
        self.assertTrue(info.called)
        self.assertIn("서버가 강제 업로드를 받아들이지 않았습니다", info.call_args[0][1])
        self.assertIn(self.p(self.dd1), app.deleted_tree.get_children())
        self.assertEqual(app.deleted_checked, {self.p(self.dd1)})
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.dd1.path)]
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_DELETED)

    def test_normal_upload_finished_does_not_touch_deleted_state(self):
        app = self.app
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._upload_finished({"saved": 1, "duplicate": 0, "deleted": 0, "error": 0}, [], {"u" * 64})
        self.assertIn("a" * 64, app.deleted_hashes)
        self.assertIn(self.p(self.dd1), app.deleted_tree.get_children())
        # mark_uploaded 기본값은 서버에서 지운 사진을 되살리지 않음
        self.assertEqual(self.cache.mark_uploaded(["a" * 64]), 0)
        entry = self.cache.load_root(self.scan_root)[scan_cache.path_key(self.dd1.path)]
        self.assertEqual(entry.server_state, scan_cache.SERVER_STATE_DELETED)


class ForceHeaderClientTest(unittest.TestCase):
    def test_upload_file_sends_x_force_upload_header_only_when_force(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                received.append({k.lower(): v for k, v in self.headers.items()})
                raw = json.dumps({"status": "saved", "sha256": hashlib.sha256(body).hexdigest()}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "006.jpg"
        path.write_bytes(b"hello-photo")
        digest = hashlib.sha256(b"hello-photo").hexdigest()
        client = api_client.UploaderClient(base, "token-0123456789", timeout=5)
        client.upload_file(path, sha256=digest, size=11, file_name=path.name)
        client.upload_file(path, sha256=digest, size=11, file_name=path.name, force=True)
        self.assertNotIn("x-force-upload", received[0])
        self.assertEqual(received[1].get("x-force-upload"), "1")

    def test_version_is_current(self):
        self.assertEqual(version.APP_VERSION, "1.1.11")
        self.assertIn("v1.1.11", gui.APP_TITLE)


if __name__ == "__main__":
    unittest.main()
