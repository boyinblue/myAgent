#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC 업로더 v1.1.8 — 오른쪽 사진 미리보기 패널 · Shift/Ctrl 멀티 선택 · 일괄 체크 회귀 테스트.

tkinter 창을 띄우지 않고, 실제 Tk 위젯 대신 가짜 트리/라벨/변수를 끼워
`UploaderApp` · `preview` 모듈의 실제 메서드를 그대로 실행합니다.

  - 미리보기 헬퍼: JPEG EXIF 회전 반영, 260×260 썸네일, 동영상/없는 파일/손상 파일/RAW/HEIC 안내, 정보 문구
  - 세대 번호(PreviewToken): 늦게 끝난 이전 요청 결과는 무시
  - Shift/Ctrl 클릭은 체크 열이어도 가로채지 않음(다중 선택은 Tk 에 맡김)
  - 다중 선택 안의 행을 체크 열에서 클릭 → 선택된 모든 행을 클릭 행의 반전 상태로 일괄 체크/해제
  - Space 일괄 토글(섞여 있으면 전부 체크 · 전부 체크면 전부 해제) · Ctrl+A 전체 선택 바인딩
  - selectmode="extended" · <<TreeviewSelect>> 미리보기 갱신

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import inspect
import queue
from datetime import datetime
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
import preview  # noqa: E402
from scanner import (CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_UPLOAD,  # noqa: E402
                     ScannedFile)

try:
    from PIL import Image
except Exception:   # noqa: BLE001
    Image = None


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
    def __init__(self, x=10, y=20, state=0):
        self.x = x
        self.y = y
        self.state = state


class FakeTree:
    """ttk.Treeview 대신 쓰는 가짜 목록 — iid/값/체크 표시 · 선택 · 포커스 · 이벤트 콜백."""

    def __init__(self):
        self._values = {}
        self._order = []
        self._bindings = {}
        self._selection = ()
        self._focus = ""
        self.click_row = None
        self.click_column = "#1"
        self.click_region = "cell"
        self.select_calls = []

    def bind(self, sequence, func):
        self._bindings[sequence] = func

    def fire(self, sequence, event=None):
        return self._bindings[sequence](event if event is not None else FakeEvent())

    def has_binding(self, sequence):
        return sequence in self._bindings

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
            if self._focus == iid:
                self._focus = ""
            self._selection = tuple(s for s in self._selection if s != iid)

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
        self.select_calls.append(tuple(items))

    def selection_set(self, *items):
        if len(items) == 1 and isinstance(items[0], (list, tuple)):
            items = tuple(items[0])
        self._selection = tuple(items)

    def focus(self, iid=None):
        if iid is not None:
            self._focus = iid
        return self._focus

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
        return {iid: self._values[iid][0] for iid in self._order}


def make_file(path, sha256, category=CATEGORY_UPLOAD, size=100, mtime=1700000000):
    return ScannedFile(path=Path(path), size=size, mtime=mtime, extension=Path(path).suffix.lower(),
                       sha256=sha256, category=category)


def make_app():
    """창 없이 `UploaderApp` 의 위젯/상태만 흉내 내, 미리보기 패널 · 목록 이벤트가 연결된 상태를 만듭니다."""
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
    app._ui_queue = queue.Queue()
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
    app._bind_tree_checks(app.upload_tree, "upload_checked")
    app._bind_tree_checks(app.delete_tree, "delete_checked")
    app._bind_tree_checks(app.deleted_tree, "deleted_checked")
    return app


def scan_with(app, files, uploaded_hashes=(), deleted_hashes=()):
    app._reset_lists()
    app.files = files
    app.uploaded_hashes = set(uploaded_hashes)
    app.deleted_hashes = set(deleted_hashes)
    app._scan_finished()


def drain_ui(app, timeout=3.0):
    """워커 스레드가 _post 로 넣은 화면 갱신 작업을 메인 스레드처럼 꺼내 실행합니다."""
    deadline = time.time() + timeout
    ran = 0
    while time.time() < deadline:
        try:
            fn, args, kwargs = app._ui_queue.get(timeout=0.05)
        except queue.Empty:
            if ran:
                break
            continue
        fn(*args, **kwargs)
        ran += 1
    return ran


# --------------------------------------------------------------------------- 미리보기 헬퍼
@unittest.skipUnless(preview.PIL_AVAILABLE, "Pillow 가 없어 이미지 미리보기 테스트를 건너뜁니다")
class PreviewHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _jpeg(self, name, size=(400, 200), orientation=None):
        path = self.dir / name
        img = Image.new("RGB", size, (200, 30, 30))
        if orientation is None:
            img.save(path, "JPEG")
        else:
            exif = Image.Exif()
            exif[0x0112] = orientation
            img.save(path, "JPEG", exif=exif)
        return path

    def test_exif_orientation_is_applied_and_reported(self):
        # EXIF Orientation=6 → 90° 회전: 400×200 이 200×400 으로 보여야 합니다
        path = self._jpeg("rotated.jpg", (400, 200), orientation=6)
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_IMAGE)
        self.assertEqual((result.width, result.height), (200, 400))
        self.assertEqual(result.image.size[0] <= 260, True)
        self.assertEqual(result.image.size[1] <= 260, True)
        # 세로가 더 긴 썸네일(회전 반영): 200×400 → 130×260
        self.assertLess(result.image.size[0], result.image.size[1])
        self.assertEqual(max(result.image.size), 260)

    def test_thumbnail_is_capped_at_max_size(self):
        path = self._jpeg("large.jpg", (1200, 600))
        result = preview.build_preview(path, (260, 260))
        self.assertEqual(result.kind, preview.KIND_IMAGE)
        self.assertEqual((result.width, result.height), (1200, 600))
        self.assertEqual(result.image.size, (260, 130))
        self.assertTrue(preview.PIL_AVAILABLE)

    def test_png_is_supported(self):
        path = self.dir / "a.png"
        Image.new("RGBA", (300, 300), (0, 120, 200, 255)).save(path)
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_IMAGE)
        self.assertEqual((result.width, result.height), (300, 300))

    def test_video_returns_play_hint(self):
        path = self.dir / "clip.mp4"
        path.write_bytes(b"not a real video")
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_VIDEO)
        self.assertEqual(result.message, preview.MSG_VIDEO)
        self.assertIsNone(result.image)

    def test_missing_file(self):
        result = preview.build_preview(self.dir / "nope.jpg")
        self.assertEqual(result.kind, preview.KIND_MISSING)
        self.assertIn("없", result.message)

    def test_corrupt_jpeg_falls_back_to_error_message(self):
        path = self.dir / "broken.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe0 broken bytes")
        result = preview.build_preview(path)
        self.assertEqual(result.kind, preview.KIND_ERROR)
        self.assertIn("더블클릭", result.message)

    def test_raw_and_unknown_extensions_are_unsupported(self):
        for name in ("a.CR2", "b.dng", "c.txt"):
            path = self.dir / name
            path.write_bytes(b"data")
            result = preview.build_preview(path)
            self.assertEqual(result.kind, preview.KIND_UNSUPPORTED, name)
            self.assertEqual(result.message, preview.MSG_UNSUPPORTED)

    def test_heic_is_unsupported_without_pillow_heif(self):
        path = self.dir / "IMG_0001.HEIC"
        path.write_bytes(b"\x00\x00\x00 ftyp")
        result = preview.build_preview(path)
        if preview.HEIF_AVAILABLE:
            self.skipTest("pillow_heif 가 설치돼 있어 HEIC 안내 문구 테스트를 건너뜁니다")
        self.assertEqual(result.kind, preview.KIND_UNSUPPORTED)
        self.assertEqual(result.message, preview.MSG_UNSUPPORTED)

    def test_describe_includes_name_resolution_size_date_path(self):
        result = preview.PreviewResult(preview.KIND_IMAGE, "", None, 400, 300)
        text = preview.describe("/hdd/2026/a.jpg", result, name="a.jpg", size_text="2.0MB", date_text="2026-01-02 03:04")
        self.assertEqual(text.splitlines()[0], "a.jpg")
        self.assertIn("400×300", text)
        self.assertIn("2.0MB", text)
        self.assertIn("2026-01-02 03:04", text)
        self.assertIn("/hdd/2026/a.jpg", text)

    def test_describe_without_result_has_no_resolution(self):
        text = preview.describe("/hdd/a.jpg", None, name="a.jpg", size_text="10KB", date_text="2026-01-01 00:00")
        self.assertNotIn("×", text)


class PreviewTokenTest(unittest.TestCase):
    def test_generation_tokens_increase_and_only_latest_is_current(self):
        token = preview.PreviewToken()
        first = token.next()
        second = token.next()
        self.assertLess(first, second)
        self.assertFalse(token.is_current(first))
        self.assertTrue(token.is_current(second))
        self.assertEqual(token.current(), second)
        self.assertFalse(token.is_current("bad"))
        self.assertFalse(token.is_current(None))


# --------------------------------------------------------------------------- GUI 미리보기 · 멀티 선택
class PreviewMultiselectGuiTest(unittest.TestCase):
    def setUp(self):
        self.up1 = make_file("/hdd/upload_a.jpg", "h1", size=1000, mtime=1700000000)
        self.up2 = make_file("/hdd/upload_b.mp4", "h2", size=2048, mtime=1700000100)
        self.up3 = make_file("/hdd/upload_c.jpg", "h3", size=300, mtime=1700000200)
        self.dl1 = make_file("/hdd/delete_a.jpg", "d1", category=CATEGORY_DELETE)
        self.dl2 = make_file("/hdd/delete_b.jpg", "d2", category=CATEGORY_DELETE)
        self.dd1 = make_file("/hdd/deleted_a.jpg", "x1", category=CATEGORY_DELETED)
        self.files = [self.up1, self.up2, self.up3, self.dl1, self.dl2, self.dd1]
        self.app = make_app()
        scan_with(self.app, self.files,
                  uploaded_hashes={self.dl1.sha256, self.dl2.sha256},
                  deleted_hashes={self.dd1.sha256})

    def p(self, item):
        return str(item.path)

    # ---- 1. selectmode · 바인딩 ----
    def test_trees_use_extended_selectmode_and_bind_select_and_ctrl_a(self):
        self.assertEqual(gui.TREE_SELECTMODE, "extended")
        src = inspect.getsource(gui.UploaderApp._build_list_tab)
        self.assertIn("selectmode=TREE_SELECTMODE", src)
        bind_src = inspect.getsource(gui.UploaderApp._bind_tree_checks)
        self.assertIn("<<TreeviewSelect>>", bind_src)
        self.assertIn("<Control-a>", bind_src)
        for tree in (self.app.upload_tree, self.app.delete_tree, self.app.deleted_tree):
            self.assertTrue(tree.has_binding("<<TreeviewSelect>>"))
            self.assertTrue(tree.has_binding("<Control-a>"))
            self.assertTrue(tree.has_binding("<Control-A>"))
        # Ctrl+A 는 Treeview 바인딩으로만 — Entry 등에 전역 바인딩하지 않습니다
        full_src = inspect.getsource(gui)
        self.assertNotIn("bind_all(\"<Control-a>\"", full_src)

    # ---- 2. Shift/Ctrl 클릭은 어느 열이든 가로채지 않음 ----
    def test_shift_or_ctrl_click_on_check_column_is_not_intercepted(self):
        tree = self.app.upload_tree
        tree.click_row = self.p(self.up1)
        tree.click_column = "#1"
        before = set(self.app.upload_checked)
        for state in (gui.MOD_SHIFT, gui.MOD_CTRL, gui.MOD_SHIFT | gui.MOD_CTRL):
            result = tree.fire("<Button-1>", FakeEvent(state=state))
            self.assertIsNone(result)
            self.assertEqual(self.app.upload_checked, before)
            self.assertEqual(tree.marks()[self.p(self.up1)], "☑")

    def test_plain_click_on_check_column_toggles_single_row(self):
        tree = self.app.upload_tree
        tree.click_row = self.p(self.up1)
        result = tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertEqual(result, "break")
        self.assertNotIn(self.p(self.up1), self.app.upload_checked)
        self.assertEqual(tree.marks()[self.p(self.up1)], "☐")
        tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertIn(self.p(self.up1), self.app.upload_checked)

    def test_clicking_check_column_inside_multi_selection_toggles_all_selected(self):
        tree = self.app.upload_tree
        ids = [self.p(self.up1), self.p(self.up2), self.p(self.up3)]
        # 세 행 모두 현재 체크 상태 → 하나를 선택에 넣고 '선택' 열 클릭 → 세 행 모두 해제
        tree.select(*ids)
        tree.click_row = ids[1]
        tree.click_column = "#1"
        result = tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertEqual(result, "break")
        self.assertEqual(self.app.upload_checked, set())
        self.assertEqual(tree.marks(), {iid: "☐" for iid in ids})
        self.assertEqual(tree.selection(), tuple(ids))   # 선택은 그대로

        # 이번엔 꺼진 상태에서 선택 안의 한 행을 클릭 → 세 행 모두 체크
        result = tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertEqual(result, "break")
        self.assertEqual(self.app.upload_checked, set(ids))
        self.assertEqual(tree.marks(), {iid: "☑" for iid in ids})

    def test_mixed_selection_click_uses_inverted_state_of_clicked_row(self):
        tree = self.app.upload_tree
        ids = [self.p(self.up1), self.p(self.up2), self.p(self.up3)]
        tree.select(*ids)
        # up3 만 해제된 섞인 상태에서 체크된 행(up1)을 클릭 → 반전 상태(해제)로 전부 해제
        app = self.app
        app._toggle_checked(tree, app.upload_checked, self.p(self.up3))
        tree.click_row = self.p(self.up1)
        tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertEqual(app.upload_checked, set())
        self.assertEqual(set(tree.marks().values()), {"☐"})

    def test_click_on_unselected_row_outside_selection_only_toggles_that_row(self):
        tree = self.app.upload_tree
        tree.select(self.p(self.up2), self.p(self.up3))
        tree.click_row = self.p(self.up1)
        tree.fire("<Button-1>", FakeEvent(state=0))
        self.assertNotIn(self.p(self.up1), self.app.upload_checked)
        self.assertIn(self.p(self.up2), self.app.upload_checked)
        self.assertIn(self.p(self.up3), self.app.upload_checked)

    # ---- 3. Space 일괄 토글 ----
    def test_space_toggles_all_selected_rows(self):
        tree = self.app.upload_tree
        ids = [self.p(self.up1), self.p(self.up2), self.p(self.up3)]
        self.app._toggle_checked(tree, self.app.upload_checked, ids[2])   # 섞인 상태
        tree.select(*ids)
        result = tree.fire(" <space>".strip())
        self.assertEqual(result, "break")
        self.assertEqual(self.app.upload_checked, set(ids))     # 하나라도 꺼져 있으면 전부 체크
        tree.fire("<space>")
        self.assertEqual(self.app.upload_checked, set())        # 전부 체크 → 전부 해제
        self.assertEqual(set(tree.marks().values()), {"☐"})

    def test_space_with_empty_selection_changes_nothing(self):
        tree = self.app.upload_tree
        before = set(self.app.upload_checked)
        self.assertEqual(tree.fire("<space>"), "break")
        self.assertEqual(self.app.upload_checked, before)

    # ---- 4. Ctrl+A 전체 선택 ----
    def test_ctrl_a_selects_all_rows_in_that_tree_only(self):
        tree = self.app.delete_tree
        result = tree.fire("<Control-a>")
        self.assertEqual(result, "break")
        self.assertEqual(set(tree.selection()), set(tree.get_children()))
        self.assertEqual(tree.focus(), tree.get_children()[-1])
        self.assertEqual(self.app.upload_tree.selection(), ())
        self.assertEqual(tree.fire("<Control-A>"), "break")
        # 빈 목록에서도 안전
        empty = FakeTree()
        self.app._bind_tree_checks(empty, "deleted_checked")
        self.assertEqual(empty.fire("<Control-a>"), "break")
        self.assertEqual(empty.selection(), ())

    # ---- 5. <<TreeviewSelect>> 미리보기 갱신 ----
    def test_treeview_select_uses_focus_row_then_last_selection(self):
        app = self.app
        app.show_preview = mock.Mock()
        tree = app.upload_tree
        tree.select(self.p(self.up1), self.p(self.up2))
        tree.focus(self.p(self.up2))
        tree.fire("<<TreeviewSelect>>")
        app.show_preview.assert_called_with(self.p(self.up2))

        # 포커스가 선택 밖이면 선택의 마지막 행
        tree.focus(self.p(self.dl1))
        tree.fire("<<TreeviewSelect>>")
        app.show_preview.assert_called_with(self.p(self.up2))

        # 포커스가 비어 있으면 선택의 마지막 행
        tree.focus("")
        tree.select(self.p(self.up1), self.p(self.up3))
        tree.fire("<<TreeviewSelect>>")
        app.show_preview.assert_called_with(self.p(self.up3))

        # 선택 없음 → 빈 문자열(패널 비우기)
        tree.select()
        tree.fire("<<TreeviewSelect>>")
        app.show_preview.assert_called_with("")

    def test_show_preview_loads_in_background_and_applies_result(self):
        app = self.app
        fake_photo = object()
        result = preview.PreviewResult(preview.KIND_IMAGE, "", object(), 400, 300)
        with mock.patch.object(gui.preview, "build_preview", return_value=result) as build, \
                mock.patch.object(gui, "make_photo_image", return_value=fake_photo):
            app.show_preview(self.p(self.up1))
            drain_ui(app)
        build.assert_called_once_with(self.p(self.up1), preview.THUMB_SIZE)
        self.assertIs(app._preview_photo, fake_photo)       # GC 방지 참조 보관
        self.assertIs(app.preview_image_label.options.get("image"), fake_photo)
        self.assertEqual(app.preview_image_label.options.get("text"), "")
        info = app.preview_info_var.get()
        self.assertIn("upload_a.jpg", info)
        self.assertIn("400×300", info)
        self.assertIn("1000B", info)
        # 수정 날짜는 PC 로컬 시간대 기준 — 시간대에 따라 날짜가 달라지므로 같은 계산으로 비교합니다
        self.assertIn(datetime.fromtimestamp(self.up1.mtime).strftime("%Y-%m-%d"), info)
        self.assertIn(self.p(self.up1), info)
        self.assertEqual(app.preview_open_btn.options.get("state"), "normal")
        self.assertEqual(app._preview_path, self.p(self.up1))

    def test_stale_generation_result_is_discarded(self):
        app = self.app
        token = app._preview_token.next()
        app._preview_path = self.p(self.up1)
        app._preview_active = True
        # 그새 다른 행을 골라 세대 번호가 올라간 상태
        app._preview_token.next()
        app._preview_path = self.p(self.up2)
        app.preview_image_label.config(image="", text="미리보기 불러오는 중…")
        with mock.patch.object(gui, "make_photo_image", return_value=object()) as make:
            app._apply_preview(token, self.p(self.up1),
                               preview.PreviewResult(preview.KIND_IMAGE, "", object(), 10, 10))
        make.assert_not_called()
        self.assertEqual(app.preview_image_label.options.get("text"), "미리보기 불러오는 중…")

        # 현재 세대지만 다른 행이면 역시 버림
        current = app._preview_token.current()
        app._apply_preview(current, self.p(self.up1),
                           preview.PreviewResult(preview.KIND_VIDEO, preview.MSG_VIDEO))
        self.assertEqual(app.preview_image_label.options.get("text"), "미리보기 불러오는 중…")

    def test_apply_preview_placeholders_for_video_missing_and_photo_failure(self):
        app = self.app
        for result, expected in (
            (preview.PreviewResult(preview.KIND_VIDEO, preview.MSG_VIDEO), preview.MSG_VIDEO),
            (preview.PreviewResult(preview.KIND_MISSING, preview.MSG_MISSING), preview.MSG_MISSING),
            (preview.PreviewResult(preview.KIND_UNSUPPORTED, preview.MSG_UNSUPPORTED), preview.MSG_UNSUPPORTED),
        ):
            token = app._preview_token.next()
            app._preview_path = self.p(self.up2)
            app.preview_image_label.config(image="", text="")
            app._apply_preview(token, self.p(self.up2), result)
            self.assertEqual(app.preview_image_label.options.get("text"), expected)
            self.assertEqual(app.preview_image_label.options.get("image"), "")
            self.assertIsNone(app._preview_photo)

        # 이미지 결과인데 PhotoImage 변환이 실패하면 안내 문구로 폴백
        token = app._preview_token.next()
        app._preview_path = self.p(self.up1)
        with mock.patch.object(gui, "make_photo_image", return_value=None):
            app._apply_preview(token, self.p(self.up1),
                               preview.PreviewResult(preview.KIND_IMAGE, "", object(), 10, 10))
        self.assertEqual(app.preview_image_label.options.get("text"), preview.MSG_ERROR)
        self.assertIsNone(app._preview_photo)

    def test_show_preview_same_row_does_not_reload_but_empty_clears_panel(self):
        app = self.app
        with mock.patch.object(gui.preview, "build_preview",
                               return_value=preview.PreviewResult(preview.KIND_VIDEO, preview.MSG_VIDEO)) as build:
            app.show_preview(self.p(self.up2))
            drain_ui(app)
            app.show_preview(self.p(self.up2))   # 같은 행은 다시 읽지 않음
            drain_ui(app)
            self.assertEqual(build.call_count, 1)
            app.show_preview("")
        self.assertEqual(build.call_count, 1)
        self.assertEqual(app._preview_path, "")
        self.assertEqual(app.preview_image_label.options.get("text"), preview.MSG_EMPTY)
        self.assertEqual(app.preview_info_var.get(), "")
        self.assertEqual(app.preview_open_btn.options.get("state"), "disabled")

    def test_preview_open_button_opens_current_file(self):
        app = self.app
        app._preview_path = self.p(self.up1)
        with mock.patch.object(app, "_open_row_file", return_value=True) as opener:
            app._open_preview_file()
        opener.assert_called_once_with(self.p(self.up1))
        app._preview_path = ""
        with mock.patch.object(app, "_open_row_file") as opener:
            self.assertFalse(app._open_preview_file())
        opener.assert_not_called()

    def test_rerender_or_reset_clears_preview(self):
        app = self.app
        app._preview_path = self.p(self.up1)
        app._preview_active = True
        app.preview_image_label.config(image="x", text="")
        before = app._preview_token.current()
        app._render_trees()
        self.assertEqual(app._preview_path, "")
        self.assertFalse(app._preview_active)
        self.assertGreater(app._preview_token.current(), before)
        self.assertEqual(app.preview_image_label.options.get("text"), preview.MSG_EMPTY)

    def test_show_preview_missing_item_uses_path_name(self):
        app = self.app
        text = app._preview_info_text("/hdd/unknown/clip.mp4")
        self.assertEqual(text.splitlines()[0], "clip.mp4")
        self.assertIn("/hdd/unknown/clip.mp4", text)


if __name__ == "__main__":
    unittest.main()
