#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 v1.1.9 — '서버에서 지운 사진' 탭 전체 선택 회귀 테스트.

v1.1.8 까지는 탭 위 한 줄에 요약 문구(Label)와 버튼들을 같이 pack 했습니다.
기본 창 크기(1280px · 오른쪽 미리보기 패널 280px)에서는 요약 문구가 먼저 폭을 다 가져가,
요약 문구가 가장 긴 '서버에서 지운 사진' 탭에서는 나중에 붙은 `☑ 전체 선택` 버튼이
폭 0 으로 밀려(map 되지 않아) 클릭할 수 없었습니다.

  - 레이아웃 계약(헤드리스): 요약 문구(Label)는 버튼줄과 다른 컨테이너에 있어야 하고,
    `☑ 전체 선택` · `☐ 전체 해제` 버튼이 버튼줄(bar) 안에 있어야 합니다.
  - 동작: '서버에서 지운 사진' 탭의 `☑ 전체 선택` 명령을 실행하면 deleted_tree 의 모든 행이
    ☑ 로 바뀌고 deleted_checked · 요약 문구(체크 N장) · 다른 탭 체크 집합은 그대로입니다.
  - 실제 Tk 레이아웃(디스플레이가 있을 때만): 기본 1280x780 창에서 세 탭의 `☑ 전체 선택`
    버튼이 모두 화면에 보이고(폭 >= 요청 폭) 눌러서 전체 선택이 되는지 확인합니다.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import gui  # noqa: E402
import preview  # noqa: E402
from scanner import CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_UPLOAD, ScannedFile  # noqa: E402


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class FakeNotebook:
    def __init__(self):
        self.tabs = {}

    def tab(self, index, text=None):
        if text is not None:
            self.tabs[index] = text
        return self.tabs.get(index)


class FakeWidget:
    """pack/grid 만 기록하는 가짜 위젯 — 실제 Tk 없이 레이아웃 계약만 검사합니다."""

    widget_class = "Widget"

    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.children = []
        self.pack_info = {}
        self.grid_info = {}
        if isinstance(master, FakeWidget):
            master.children.append(self)

    # 위젯 메서드(모두 no-op)
    def pack(self, **kw):
        self.pack_info = kw

    def grid(self, **kw):
        self.grid_info = kw

    def heading(self, *a, **k):
        pass

    def column(self, *a, **k):
        pass

    def configure(self, *a, **k):
        pass

    config = configure

    def __setitem__(self, key, value):
        self.kwargs[key] = value

    def bind(self, *a, **k):
        pass

    def rowconfigure(self, *a, **k):
        pass

    def columnconfigure(self, *a, **k):
        pass

    def set(self, *a, **k):
        pass

    def yview(self, *a):
        pass

    def xview(self, *a):
        pass

    def get_children(self, item=""):
        return tuple()

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()


class FakeFrame(FakeWidget):
    widget_class = "Frame"


class FakeLabel(FakeWidget):
    widget_class = "Label"


class FakeButton(FakeWidget):
    widget_class = "Button"


class FakeScrollbar(FakeWidget):
    widget_class = "Scrollbar"


class FakeTree(FakeWidget):
    widget_class = "Treeview"

    def __init__(self, master=None, **kwargs):
        super().__init__(master, **kwargs)
        self._values = {}
        self._order = []

    def insert(self, parent, index, iid=None, values=()):
        self._values[iid] = list(values)
        self._order.append(iid)

    def delete(self, *items):
        for iid in items:
            self._values.pop(iid, None)
            if iid in self._order:
                self._order.remove(iid)

    def get_children(self, item=""):
        return tuple(self._order)

    def item(self, iid, option=None, **kwargs):
        if "values" in kwargs:
            self._values[iid] = list(kwargs["values"])
            return None
        if option == "values":
            return tuple(self._values[iid])
        return self._values[iid]

    def selection(self):
        return ()

    def focus(self, *a):
        return ""

    def marks(self):
        return {iid: self._values[iid][0] for iid in self._order}


def make_file(path, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000):
    return ScannedFile(path=Path(path), size=size, mtime=mtime, extension=Path(path).suffix.lower(),
                       sha256=sha256, category=category)


def make_app():
    """창 없이 `UploaderApp` 의 상태만 만듭니다 (실제 `_build_list_tab` 을 가짜 ttk 로 호출)."""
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
    app.upload_info_var = FakeVar()
    app.delete_info_var = FakeVar()
    app.deleted_info_var = FakeVar()
    app.summary_var = FakeVar()
    app.scan_status_var = FakeVar()
    app.scan_bar = FakeWidget()
    app.notebook = FakeNotebook()
    app._preview_token = preview.PreviewToken()
    app._preview_path = ""
    app._preview_photo = None
    app._preview_active = False
    app.preview_image_label = FakeWidget()
    app.preview_info_var = FakeVar()
    app.preview_open_btn = FakeWidget()
    for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                 "upload_btn", "delete_btn", "deleted_upload_btn", "cancel_btn"):
        setattr(app, name, FakeWidget())
    return app


def build_tab(app, info_var, checked_attr, button_specs):
    """가짜 ttk 로 실제 `_build_list_tab` 을 실행하고 (parent, bar, tree) 를 돌려줍니다."""
    parent = FakeFrame()
    patches = (
        mock.patch.object(gui.ttk, "Frame", FakeFrame),
        mock.patch.object(gui.ttk, "Label", FakeLabel),
        mock.patch.object(gui.ttk, "Button", FakeButton),
        mock.patch.object(gui.ttk, "Scrollbar", FakeScrollbar),
        mock.patch.object(gui.ttk, "Treeview", FakeTree),
    )
    for p in patches:
        p.start()
    try:
        bar, tree = app._build_list_tab(parent, info_var, checked_attr, button_specs, "안내 문구")
    finally:
        for p in reversed(patches):
            p.stop()
    return parent, bar, tree


def buttons_in(widget):
    return [w for w in widget.walk() if isinstance(w, FakeButton)]


class DeletedSelectAllLayoutTest(unittest.TestCase):
    """헤드리스 레이아웃 계약 + 전체 선택 명령 회귀 테스트."""

    def setUp(self):
        self.dd1 = make_file("/hdd/deleted_a.jpg", "x1", category=CATEGORY_DELETED)
        self.dd2 = make_file("/hdd/deleted_b.jpg", "x2", category=CATEGORY_DELETED, size=2048)
        self.dd3 = make_file("/hdd/deleted_c.mp4", "x3", category=CATEGORY_DELETED, size=300)
        self.up1 = make_file("/hdd/upload_a.jpg", "u1", category=CATEGORY_UPLOAD)
        self.dl1 = make_file("/hdd/delete_a.jpg", "d1", category=CATEGORY_DELETE)
        self.files = [self.dd1, self.dd2, self.dd3, self.up1, self.dl1]
        self.app = make_app()
        self.app.files = self.files
        self.app._by_path = {str(f.path): f for f in self.files}

    def p(self, item):
        return str(item.path)

    def _build_deleted_tab(self):
        app = self.app
        parent, bar, tree = build_tab(
            app, app.deleted_info_var, "deleted_checked",
            [("⬆ 선택 강제 업로드", lambda: None, "deleted_upload_btn"),
             ("🗑 선택 파일 삭제", lambda: None, "deleted_delete_btn")])
        for item in (self.dd1, self.dd2, self.dd3):
            tree.insert("", "end", iid=self.p(item), values=("☐", item.name, self.p(item), "1KB", "-"))
        app.deleted_tree = tree
        return parent, bar, tree

    # ---- 1. 요약 문구와 버튼 줄이 분리돼 있는지 (한 줄이면 문구가 버튼을 밀어냄) ----
    def test_summary_label_is_in_its_own_row_not_the_button_bar(self):
        cases = (
            ("upload", self.app.upload_info_var, "upload_checked",
             [("⬆ 선택 항목 업로드", lambda: None, "upload_btn"),
              ("🗑 선택 파일 삭제", lambda: None, "upload_delete_btn")]),
            ("delete", self.app.delete_info_var, "delete_checked",
             [("🗑 선택 항목 삭제", lambda: None, "delete_btn")]),
            ("deleted", self.app.deleted_info_var, "deleted_checked",
             [("⬆ 선택 강제 업로드", lambda: None, "deleted_upload_btn"),
              ("🗑 선택 파일 삭제", lambda: None, "deleted_delete_btn")]),
        )
        for name, info_var, checked_attr, specs in cases:
            with self.subTest(tab=name):
                parent, bar, tree = build_tab(self.app, info_var, checked_attr, specs)
                labels = [w for w in parent.walk() if isinstance(w, FakeLabel) and w.kwargs.get("textvariable") is info_var]
                self.assertEqual(len(labels), 1, "요약 문구 Label 이 하나 있어야 합니다")
                label = labels[0]
                # 요약 문구가 버튼과 같은 컨테이너에 있으면 문구가 폭을 다 차지해 버튼이 사라집니다
                self.assertNotIn(bar, (label.master,))
                self.assertEqual(buttons_in(label.master), [])
                # 버튼 줄(bar)에는 전체 선택/해제와 동작 버튼이 모두 있어야 합니다
                texts = [b.kwargs.get("text") for b in buttons_in(bar)]
                self.assertIn("☑ 전체 선택", texts)
                self.assertIn("☐ 전체 해제", texts)
                for _, _, attr in specs:
                    self.assertIsInstance(getattr(self.app, attr), FakeButton)

    # ---- 2. '서버에서 지운 사진' 탭 전체 선택 버튼이 실제로 모든 행을 체크하는지 ----
    def test_deleted_tab_select_all_button_checks_every_deleted_row(self):
        app = self.app
        parent, bar, tree = self._build_deleted_tab()
        select_btn = next(b for b in buttons_in(bar) if b.kwargs.get("text") == "☑ 전체 선택")
        clear_btn = next(b for b in buttons_in(bar) if b.kwargs.get("text") == "☐ 전체 해제")
        self.assertTrue(callable(select_btn.kwargs.get("command")))

        select_btn.kwargs["command"]()
        expected = {self.p(self.dd1), self.p(self.dd2), self.p(self.dd3)}
        self.assertEqual(app.deleted_checked, expected)
        self.assertEqual(set(tree.marks().values()), {"☑"})
        self.assertIn("체크 3장", app.deleted_info_var.get())
        # 다른 탭 체크 집합은 건드리지 않습니다
        self.assertEqual(app.upload_checked, set())
        self.assertEqual(app.delete_checked, set())

        clear_btn.kwargs["command"]()
        self.assertEqual(app.deleted_checked, set())
        self.assertEqual(set(tree.marks().values()), {"☐"})
        self.assertIn("체크 0장", app.deleted_info_var.get())

    # ---- 3. 기본 체크 해제 정책은 그대로 (스캔 직후 deleted_checked 비어 있음) ----
    def test_default_policy_stays_unchecked_until_button_pressed(self):
        app = self.app
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(gui.messagebox, "showwarning"):
            app.upload_tree = FakeTree()
            app.delete_tree = FakeTree()
            app.deleted_tree = FakeTree()
            app._reset_lists()
            app.files = self.files
            app.uploaded_hashes = {self.dl1.sha256}
            app.deleted_hashes = {self.dd1.sha256, self.dd2.sha256, self.dd3.sha256}
            app._scan_finished()
        self.assertEqual(app.deleted_checked, set())
        self.assertEqual(app.upload_checked, {self.p(self.up1)})


@unittest.skipUnless(os.environ.get("DISPLAY"), "실제 Tk 창(디스플레이)이 있을 때만 실행합니다")
class DeletedSelectAllRealTkTest(unittest.TestCase):
    """실제 Tk(1280x780)에서 '서버에서 지운 사진' 탭의 `☑ 전체 선택` 버튼이 보이고 동작하는지 확인."""

    def test_select_all_button_is_visible_and_checks_all_deleted_rows_at_default_size(self):
        import tkinter as tk
        from tkinter import ttk

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tk.Tk()
        self.addCleanup(root.destroy)
        with mock.patch.object(gui.UploaderApp, "auto_check_update", lambda self: None):
            app = gui.UploaderApp(root, config_path=str(Path(tmp.name) / "config.json"))
        root.geometry("1280x780")
        root.update_idletasks()
        root.update()

        files = [make_file(f"/hdd/deleted_{i:03d}.jpg", f"x{i}", category=CATEGORY_DELETED)
                 for i in range(120)]
        files += [make_file(f"/hdd/upload_{i:03d}.jpg", f"u{i}", category=CATEGORY_UPLOAD)
                  for i in range(40)]
        files += [make_file(f"/hdd/delete_{i:03d}.jpg", f"d{i}", category=CATEGORY_DELETE)
                  for i in range(80)]
        app.files = files
        app.uploaded_hashes = {f.sha256 for f in files if f.category == CATEGORY_DELETE}
        app.deleted_hashes = {f.sha256 for f in files if f.category == CATEGORY_DELETED}
        app._scan_finished()
        root.update_idletasks()
        root.update()

        for name, tab, tree in (("upload", app.upload_tab, app.upload_tree),
                                ("delete", app.delete_tab, app.delete_tree),
                                ("deleted", app.deleted_tab, app.deleted_tree)):
            with self.subTest(tab=name):
                app.notebook.select(tab)
                root.update_idletasks()
                root.update()
                bar = tree.master.master.winfo_children()[1]   # 0: 요약 문구 줄, 1: 버튼 줄
                select_btn = next(w for w in bar.winfo_children()
                                  if isinstance(w, ttk.Button) and w.cget("text") == "☑ 전체 선택")
                clear_btn = next(w for w in bar.winfo_children()
                                 if isinstance(w, ttk.Button) and w.cget("text") == "☐ 전체 해제")
                self.assertEqual(select_btn.winfo_ismapped(), 1)
                self.assertGreaterEqual(select_btn.winfo_width(), select_btn.winfo_reqwidth())
                self.assertEqual(clear_btn.winfo_ismapped(), 1)
                self.assertGreaterEqual(clear_btn.winfo_width(), clear_btn.winfo_reqwidth())

                select_btn.invoke()
                root.update_idletasks()
                checked = {"upload": app.upload_checked, "delete": app.delete_checked,
                           "deleted": app.deleted_checked}[name]
                children = tree.get_children()
                self.assertEqual(checked, set(children))
                self.assertEqual({tree.item(iid, "values")[0] for iid in children}, {"☑"})
                clear_btn.invoke()
                self.assertEqual(checked, set())

        # 실제 Tk 에서도 '서버에서 지운 사진' 기본 체크 해제 정책 유지
        self.assertEqual(app.deleted_checked, set())


if __name__ == "__main__":
    unittest.main()
