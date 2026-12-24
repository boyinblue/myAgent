#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 GUI 체크 집합 회귀 테스트 — tkinter 창을 띄우지 않고 실행합니다.

`_build_list_tab()` 이 만든 위젯 이벤트(행 클릭·더블클릭·Space, 전체 선택/해제 버튼)가
스캔 이후에도 살아 있는 체크 집합(self.upload_checked / delete_checked / deleted_checked)을
다루는지 확인합니다. 예전 버그는 스캔 결과를 반영할 때 체크 집합을 새 set 으로 덮어써서
(재할당) 스캔 전에 붙은 이벤트·버튼이 죽은 집합을 건드리고 "전체 선택/해제"가 아무 일도
하지 않던 것이었습니다.

실제 Tk 위젯 대신 가짜 트리/변수/노트북을 끼워 `UploaderApp` 의 메서드와
`_bind_tree_checks()` · `_set_all_command()` 로 실제 위젯에 연결되는 핸들러를 그대로 실행합니다.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import gui  # noqa: E402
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


class FakeEvent:
    def __init__(self, x=10, y=20):
        self.x = x
        self.y = y


class FakeTree:
    """ttk.Treeview 대신 쓰는 가짜 목록 — iid/값/체크 표시와 이벤트 콜백만 흉내 냅니다."""

    def __init__(self):
        self._values = {}
        self._order = []
        self._bindings = {}
        self._selection = ()
        self.click_row = None
        self.click_column = "#1"
        self.click_region = "cell"

    def bind(self, sequence, func):
        self._bindings[sequence] = func

    def fire(self, sequence, event=None):
        return self._bindings[sequence](event if event is not None else FakeEvent())

    def get_children(self, item=""):
        return tuple(self._order)

    def insert(self, parent, index, iid=None, values=()):
        self._values[iid] = list(values)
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

    def select(self, *items):
        self._selection = tuple(items)

    def identify(self, what, x, y):
        if what == "region":
            return self.click_region if self.click_row else "nothing"
        if what == "column":
            return self.click_column
        if what == "row":
            return self.click_row
        return ""

    def identify_column(self, x):
        return self.click_column

    def identify_row(self, y):
        return self.click_row or ""

    def marks(self):
        """{iid: 체크 표시('☑'/'☐')}"""
        return {iid: self._values[iid][0] for iid in self._order}


def make_file(path, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000):
    return ScannedFile(path=Path(path), size=size, mtime=mtime, extension=Path(path).suffix.lower(),
                       sha256=sha256, category=category)


def make_app():
    """창 없이 `UploaderApp` 의 위젯/상태만 흉내 내, 스캔 전에 목록 탭 이벤트가 연결된 상태를 만듭니다."""
    app = gui.UploaderApp.__new__(gui.UploaderApp)
    app.root = object()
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
    app.upload_tree = FakeTree()
    app.delete_tree = FakeTree()
    app.deleted_tree = FakeTree()
    app.upload_info_var = FakeVar()
    app.delete_info_var = FakeVar()
    app.deleted_info_var = FakeVar()
    app.summary_var = FakeVar()
    app.scan_status_var = FakeVar()
    app.scan_bar = FakeWidget()
    app.notebook = FakeNotebook()
    for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                 "upload_btn", "delete_btn", "deleted_upload_btn", "cancel_btn"):
        setattr(app, name, FakeWidget())
    # _build_list_tab() 이 하던 연결 그대로 — 스캔 전에 위젯이 만들어져 이벤트가 붙은 상태
    app._bind_tree_checks(app.upload_tree, "upload_checked")
    app._bind_tree_checks(app.delete_tree, "delete_checked")
    app._bind_tree_checks(app.deleted_tree, "deleted_checked")
    app.all_select_btn = {
        "upload": app._set_all_command(app.upload_tree, "upload_checked", True),
        "delete": app._set_all_command(app.delete_tree, "delete_checked", True),
        "deleted": app._set_all_command(app.deleted_tree, "deleted_checked", True),
    }
    app.all_clear_btn = {
        "upload": app._set_all_command(app.upload_tree, "upload_checked", False),
        "delete": app._set_all_command(app.delete_tree, "delete_checked", False),
        "deleted": app._set_all_command(app.deleted_tree, "deleted_checked", False),
    }
    return app


def scan_with(app, files, uploaded_hashes=(), deleted_hashes=()):
    """스캔 완료(_scan_finished) 와 같은 순서로 상태를 반영합니다."""
    app._reset_lists()
    app.files = files
    app.uploaded_hashes = set(uploaded_hashes)
    app.deleted_hashes = set(deleted_hashes)
    app._scan_finished()


class CheckedSetsRegressionTest(unittest.TestCase):
    def setUp(self):
        self.up1 = make_file("/hdd/upload_a.jpg", "hash-up-1")
        self.up2 = make_file("/hdd/upload_b.mp4", "hash-up-2", size=2048)
        self.dl1 = make_file("/hdd/delete_a.jpg", "hash-dl-1")
        self.dl2 = make_file("/hdd/delete_b.jpg", "hash-dl-2")
        self.dd1 = make_file("/hdd/deleted_a.jpg", "hash-dd-1")
        self.dd2 = make_file("/hdd/deleted_b.jpg", "hash-dd-2")
        self.files = [self.up1, self.up2, self.dl1, self.dl2, self.dd1, self.dd2]
        self.app = make_app()

    def p(self, item):
        return str(item.path)

    # ---- 1. 스캔 전후로 체크 집합 객체가 그대로인지 ----
    def test_reset_lists_and_scan_keep_same_checked_set_objects(self):
        app = self.app
        refs = (app.upload_checked, app.delete_checked, app.deleted_checked)

        app._reset_lists()
        self.assertIs(app.upload_checked, refs[0])
        self.assertIs(app.delete_checked, refs[1])
        self.assertIs(app.deleted_checked, refs[2])

        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})
        self.assertIs(app.upload_checked, refs[0])
        self.assertIs(app.delete_checked, refs[1])
        self.assertIs(app.deleted_checked, refs[2])
        # 기본 체크: 업로드 대상만 체크, 삭제 가능·서버에서 지운 사진은 해제
        self.assertEqual(app.upload_checked, {self.p(self.up1), self.p(self.up2)})
        self.assertEqual(app.delete_checked, set())
        self.assertEqual(app.deleted_checked, set())
        self.assertEqual(app.upload_tree.marks(), {self.p(self.up1): "☑", self.p(self.up2): "☑"})
        self.assertEqual(app.delete_tree.marks(), {self.p(self.dl1): "☐", self.p(self.dl2): "☐"})
        self.assertEqual(app.deleted_tree.marks(), {self.p(self.dd1): "☐", self.p(self.dd2): "☐"})

    # ---- 2. 스캔 후 세 탭 모두 전체 선택 / 전체 해제 ----
    def test_all_select_and_clear_work_on_every_tab_after_scan(self):
        app = self.app
        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})

        cases = (
            ("upload", app.upload_tree, app.upload_checked, {self.p(self.up1), self.p(self.up2)}),
            ("delete", app.delete_tree, app.delete_checked, {self.p(self.dl1), self.p(self.dl2)}),
            ("deleted", app.deleted_tree, app.deleted_checked, {self.p(self.dd1), self.p(self.dd2)}),
        )
        for name, tree, checked, expected in cases:
            with self.subTest(tab=name):
                app.all_clear_btn[name]()
                self.assertEqual(checked, set())
                self.assertEqual(set(tree.marks().values()), {"☐"})

                app.all_select_btn[name]()
                self.assertEqual(checked, expected)
                self.assertEqual(set(tree.marks().values()), {"☑"})
                # 다른 탭의 체크 집합은 건드리지 않습니다
                others = {"upload": (app.delete_checked, app.deleted_checked),
                          "delete": (app.upload_checked, app.deleted_checked),
                          "deleted": (app.upload_checked, app.delete_checked)}[name]
                self.assertEqual(others[0], set())
                self.assertEqual(others[1], set())

                app.all_clear_btn[name]()
                self.assertEqual(checked, set())
                self.assertEqual(set(tree.marks().values()), {"☐"})

    # ---- 3. 스캔 후 _set_all(집합만 넘기는 기존 호출) 도 같은 집합이면 동작 ----
    def test_set_all_resolves_tab_from_live_checked_set(self):
        app = self.app
        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})

        app._set_all(app.delete_checked, True)
        self.assertEqual(app.delete_checked, {self.p(self.dl1), self.p(self.dl2)})
        self.assertEqual(set(app.delete_tree.marks().values()), {"☑"})

        app._set_all(app.delete_checked, False)
        self.assertEqual(app.delete_checked, set())
        self.assertEqual(set(app.delete_tree.marks().values()), {"☐"})

        # 이 앱의 집합이 아닌 set 은 아무것도 바꾸지 않습니다
        foreign = set()
        app._set_all(foreign, True)
        self.assertEqual(foreign, set())

    # ---- 4. 스캔 후 개별 토글(선택 칸 클릭 · 더블클릭 · Space) ----
    def test_row_clicks_and_space_toggle_live_sets_after_scan(self):
        app = self.app
        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})

        # 4-1. '선택' 칸 한 번 클릭 → 체크 / 다시 클릭 → 해제
        tree = app.delete_tree
        tree.click_row = self.p(self.dl1)
        tree.fire("<Button-1>")
        self.assertEqual(app.delete_checked, {self.p(self.dl1)})
        self.assertEqual(tree.marks()[self.p(self.dl1)], "☑")
        tree.fire("<Button-1>")
        self.assertEqual(app.delete_checked, set())
        self.assertEqual(tree.marks()[self.p(self.dl1)], "☐")

        # 다른 열 클릭은 무시
        tree.click_column = "#2"
        tree.fire("<Button-1>")
        self.assertEqual(app.delete_checked, set())
        tree.click_column = "#1"

        # 4-2. 더블클릭 → 체크
        dt = app.deleted_tree
        dt.click_row = self.p(self.dd2)
        dt.fire("<Double-1>")
        self.assertEqual(app.deleted_checked, {self.p(self.dd2)})
        self.assertEqual(dt.marks()[self.p(self.dd2)], "☑")

        # 4-3. Space → 선택한 행 토글 (업로드 대상은 기본 체크 상태)
        ut = app.upload_tree
        ut.select(self.p(self.up1))
        ut.fire("<space>")
        self.assertEqual(app.upload_checked, {self.p(self.up2)})
        self.assertEqual(ut.marks()[self.p(self.up1)], "☐")
        ut.fire("<space>")
        self.assertEqual(app.upload_checked, {self.p(self.up1), self.p(self.up2)})
        self.assertEqual(ut.marks()[self.p(self.up1)], "☑")

    # ---- 5. 스캔 결과 문구에도 체크 수가 반영되는지 (사용자가 보는 표시) ----
    def test_counts_update_when_selecting_all_after_scan(self):
        app = self.app
        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})
        self.assertIn("체크 0장", app.delete_info_var.get())
        app.all_select_btn["delete"]()
        self.assertIn("체크 2장", app.delete_info_var.get())
        app.all_clear_btn["delete"]()
        self.assertIn("체크 0장", app.delete_info_var.get())

    # ---- 6. 업로드 완료 뒤에도 집합이 살아 있고 토글이 동작 ----
    def test_upload_finished_keeps_checked_sets_alive(self):
        app = self.app
        scan_with(app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256, self.dd2.sha256})
        refs = (app.upload_checked, app.delete_checked, app.deleted_checked)

        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app._upload_finished({"saved": 1, "duplicate": 0, "deleted": 0, "error": 0}, [], {self.up2.sha256})

        self.assertIs(app.upload_checked, refs[0])
        self.assertIs(app.delete_checked, refs[1])
        self.assertIs(app.deleted_checked, refs[2])
        # up2 는 서버에 올라갔으니 '삭제 가능'으로 이동, 업로드 대상 체크에는 up1 만 남음
        self.assertEqual(app.upload_checked, {self.p(self.up1)})
        self.assertNotIn(self.p(self.up1), app.delete_tree.get_children())
        self.assertIn(self.p(self.up2), app.delete_tree.get_children())

        # 업로드 후에도 전체 선택/해제·개별 토글이 계속 동작
        app.all_select_btn["delete"]()
        self.assertEqual(app.delete_checked, {self.p(self.up2), self.p(self.dl1), self.p(self.dl2)})
        app.all_clear_btn["delete"]()
        self.assertEqual(app.delete_checked, set())

        ut = app.upload_tree
        ut.click_row = self.p(self.up1)
        ut.fire("<Button-1>")
        self.assertEqual(app.upload_checked, set())
        self.assertEqual(ut.marks()[self.p(self.up1)], "☐")


if __name__ == "__main__":
    unittest.main()
