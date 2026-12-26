# -*- coding: utf-8 -*-
"""MyAgent 사진 업로더 — tkinter GUI.

흐름:
  1) 서버 연결 설정 (서버 주소 · 기기 토큰 또는 1회용 페어링 코드)
  2) 외장하드/폴더 선택 → 재귀 스캔 → sha256 계산 → 서버 /api/phone/check-hashes 대조
  3) 세 목록: 업로드 대상(서버에 없음) · 삭제 가능(서버에 있음, sha256 100% 일치) · 서버에서 지운 사진(photo_trash)
  4) 사용자가 체크하고 버튼을 눌러야만 업로드/삭제 — 삭제는 확인 대화상자 + 삭제 전 재검증.
     기본은 Windows 휴지통으로 이동하며, 영구 삭제는 체크박스를 켰을 때만.
  5) 빈 폴더 정리 · 📦 압축 일괄 해제(하위 폴더의 .zip 안전 해제, 전량 성공한 zip 만 원본 삭제)도 확인 후에만.
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

import api_client
import archive_extract
import deleter
import empty_dirs
import exif_time
import preview
import scan_cache
import scanner
import settings_store
import updater
from scanner import (CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_ERROR, CATEGORY_UPLOAD,
                     CancelledError as ScanCancelledError, ScannedFile)
from version import APP_VERSION, window_title

try:   # Pillow 의 ImageTk — 빌드된 exe 에는 Pillow 와 함께 번들됩니다
    from PIL import ImageTk
    IMAGETK_AVAILABLE = True
except Exception:   # noqa: BLE001 — Pillow 가 없어도 앱은 안내 문구로 정상 동작
    ImageTk = None
    IMAGETK_AVAILABLE = False

APP_TITLE = window_title()   # 'MyAgent 사진 업로더 v1.1.12' — 창 제목과 헤더에 함께 표시
COLOR_OK = "#15803d"
COLOR_ERR = "#dc2626"
COLOR_MUTED = "#6b7280"

# 목록 Treeview 선택 모드 — Shift 범위 선택 · Ctrl 다중 선택 (모든 탭 공통)
TREE_SELECTMODE = "extended"
# 이벤트.state 비트 — Shift 는 범위 선택, Ctrl 은 행 토글
MOD_SHIFT = 0x0001
MOD_CTRL = 0x0004
# 오른쪽 미리보기 패널 폭 (px)
PREVIEW_PANEL_WIDTH = 280
PREVIEW_WRAP = PREVIEW_PANEL_WIDTH - 32


def make_photo_image(pil_image):
    """PIL 썸네일 → tkinter PhotoImage. ImageTk 가 없으면 None (호출부가 안내 문구로 폴백)."""
    if ImageTk is None:
        return None
    return ImageTk.PhotoImage(pil_image)


def open_with_default_app(path) -> None:
    """로컬 파일을 OS 기본 연결 프로그램으로 엽니다.

    Windows: `os.startfile` · macOS: `open` · 그 밖(Linux): `xdg-open`.
    """
    target = str(path)
    if os.name == "nt":
        os.startfile(target)   # noqa: S606 — Windows 전용 API
        return
    cmd = ["open", target] if sys.platform == "darwin" else ["xdg-open", target]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603


def path_match_keys(path) -> set:
    """같은 파일을 가리키는 표기 차이(Windows 대소문자 · 구분자)를 흡수하는 비교 키."""
    text = str(path)
    try:
        normalized = os.path.normcase(os.path.normpath(text))
    except (TypeError, ValueError):
        normalized = text
    return {text, normalized}


def fmt_size(num) -> str:
    n = float(num or 0)
    if n >= 1024 ** 4:
        return f"{n / 1024 ** 4:.2f}TB"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f}GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f}MB"
    if n >= 1024:
        return f"{round(n / 1024)}KB"
    return f"{int(n)}B"


def fmt_date(mtime) -> str:
    try:
        return datetime.fromtimestamp(float(mtime)).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError, TypeError):
        return "-"


class UploaderApp:
    # 탭별 (체크 집합 속성 이름, 목록 트리 속성 이름) — 체크 집합은 재할당 금지, 내용만 바꿉니다
    _CHECKED_TABS = (
        ("upload_checked", "upload_tree"),
        ("delete_checked", "delete_tree"),
        ("deleted_checked", "deleted_tree"),
    )

    def __init__(self, root: tk.Tk, config_path=None):
        self.root = root
        self.config_path = Path(config_path) if config_path else settings_store.default_config_path()
        self.settings = settings_store.load_settings(self.config_path)
        self.files = []
        self._by_path = {}
        self.uploaded_hashes = set()
        self.deleted_hashes = set()
        self.scan_root = None
        self.cancel_event = threading.Event()
        self.worker = None
        self.busy = False
        self.upload_checked = set()
        self.delete_checked = set()
        self.deleted_checked = set()
        self.cache_path = (Path(config_path).with_name(scan_cache.CACHE_FILENAME) if config_path
                           else scan_cache.default_cache_path())
        self.cache = self._open_cache()
        self._update_checking = False
        self._ui_queue = queue.Queue()   # 작업 스레드 → 화면 갱신 (Tk 위젯은 메인 스레드에서만 다룹니다)
        self._preview_token = preview.PreviewToken()   # 세대 번호 — 늦게 끝난 이전 미리보기 결과를 버립니다
        self._preview_path = ""
        self._preview_photo = None    # PhotoImage 참조 보관 (GC 방지)
        self._preview_active = False  # 이 행의 미리보기를 표시·로딩 중인지
        self._build_ui()
        self._apply_settings()
        self._update_counts()
        self._restore_cached_scan()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui()
        self.root.after(900, self.auto_check_update)   # 시작할 때 백그라운드로 최신 버전 확인 (실패는 조용히 무시)
    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.root.title(APP_TITLE)
        self.root.geometry("1280x780")
        self.root.minsize(1060, 640)
        style = ttk.Style()
        style.configure("Hint.TLabel", foreground=COLOR_MUTED)
        try:
            family = tkfont.nametofont("TkDefaultFont").actual("family")
        except tk.TclError:
            family = "TkDefaultFont"
        style.configure("Head.TLabel", font=(family, 10, "bold"))
        style.configure("Title.TLabel", font=(family, 14, "bold"))
        style.configure("Version.TLabel", font=(family, 10, "bold"), foreground="#2563eb")
        style.configure("Small.TButton", padding=(4, 1))

        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)

        # ---- 0. 헤더 (앱 이름 · 현재 버전 · 업데이트 확인) ----
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="MyAgent 사진 업로더", style="Title.TLabel").pack(side="left")
        self.version_label = ttk.Label(header, text=f"v{APP_VERSION}", style="Version.TLabel")
        self.version_label.pack(side="left", padx=(8, 0))
        self.update_status_var = tk.StringVar(value="")
        ttk.Label(header, textvariable=self.update_status_var, style="Hint.TLabel").pack(side="left", padx=(12, 0))
        self.update_btn = ttk.Button(header, text="🔄 업데이트 확인", command=self.manual_check_update)
        self.update_btn.pack(side="right")

        # ---- 1. 서버 연결 ----
        conn = ttk.LabelFrame(outer, text="1. 서버 연결", padding=8)
        conn.pack(fill="x", pady=(0, 8))
        row1 = ttk.Frame(conn)
        row1.pack(fill="x")
        ttk.Label(row1, text="서버 주소").pack(side="left")
        self.server_var = tk.StringVar()
        self.server_combo = ttk.Combobox(row1, textvariable=self.server_var, width=34,
                                         values=(api_client.DEFAULT_SERVER_URL, api_client.LAN_SERVER_URL))
        self.server_combo.pack(side="left", padx=(6, 10))
        self.allow_self_signed_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row1, text="자체 서명 인증서 허용 (사설 IP https://10.42.0.1 직결용)",
                        variable=self.allow_self_signed_var).pack(side="left", padx=(0, 10))
        self.test_btn = ttk.Button(row1, text="연결 확인", command=self.test_connection)
        self.test_btn.pack(side="left")
        self.conn_status = ttk.Label(row1, text="", style="Hint.TLabel")
        self.conn_status.pack(side="left", padx=(10, 0))

        row2 = ttk.Frame(conn)
        row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text="기기 토큰").pack(side="left")
        self.token_var = tk.StringVar()
        self.token_entry = ttk.Entry(row2, textvariable=self.token_var, show="•", width=56)
        self.token_entry.pack(side="left", padx=(6, 8))
        self.show_token_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="보기", variable=self.show_token_var,
                        command=self._toggle_token_visibility).pack(side="left", padx=(0, 10))
        self.pair_btn = ttk.Button(row2, text="페어링 코드로 연결", command=self.connect_with_pairing_code)
        self.pair_btn.pack(side="left", padx=(0, 6))
        self.save_btn = ttk.Button(row2, text="설정 저장", command=lambda: self.save_settings_from_ui(silent=False))
        self.save_btn.pack(side="left")
        ttk.Label(conn, text="기기 토큰은 이 PC 의 로컬 설정 파일에만 저장됩니다. 토큰이 없으면 대시보드의 "
                             "'📱 아이폰 앱 QR 연결' 창에 있는 'PC 앱 코드'로 1회 연결하세요.",
                  style="Hint.TLabel").pack(fill="x", pady=(6, 0))

        # ---- 2. 외장하드 스캔 ----
        scan = ttk.LabelFrame(outer, text="2. 외장하드 · 폴더 스캔", padding=8)
        scan.pack(fill="x", pady=(0, 8))
        rowf = ttk.Frame(scan)
        rowf.pack(fill="x")
        ttk.Label(rowf, text="폴더").pack(side="left")
        self.folder_var = tk.StringVar()
        ttk.Entry(rowf, textvariable=self.folder_var).pack(side="left", fill="x", expand=True, padx=(6, 8))
        self.folder_btn = ttk.Button(rowf, text="📁 폴더 선택…", command=self.choose_folder)
        self.folder_btn.pack(side="left", padx=(0, 6))
        self.scan_btn = ttk.Button(rowf, text="🔍 스캔 시작", command=self.start_scan)
        self.scan_btn.pack(side="left", padx=(0, 6))
        self.empty_dirs_btn = ttk.Button(rowf, text="🧹 빈 폴더 정리", command=self.clean_empty_dirs)
        self.empty_dirs_btn.pack(side="left", padx=(0, 6))
        self.archive_btn = ttk.Button(rowf, text="📦 압축 일괄 해제", command=self.extract_archives)
        self.archive_btn.pack(side="left", padx=(0, 6))
        self.cancel_btn = ttk.Button(rowf, text="✕ 취소", command=self.cancel_work, state="disabled")
        self.cancel_btn.pack(side="left")

        prow = ttk.Frame(scan)
        prow.pack(fill="x", pady=(8, 0))
        self.scan_bar = ttk.Progressbar(prow, maximum=100, mode="determinate")
        self.scan_bar.pack(side="left", fill="x", expand=True)
        self.scan_status_var = tk.StringVar(value="외장하드를 고르고 '스캔 시작'을 누르세요.")
        ttk.Label(scan, textvariable=self.scan_status_var, style="Hint.TLabel").pack(fill="x", pady=(4, 0))
        self.summary_var = tk.StringVar(value="")
        ttk.Label(scan, textvariable=self.summary_var, style="Head.TLabel").pack(fill="x", pady=(4, 0))
        crow = ttk.Frame(scan)
        crow.pack(fill="x", pady=(6, 0))
        self.cache_info_var = tk.StringVar(value="")
        ttk.Label(crow, textvariable=self.cache_info_var, style="Hint.TLabel").pack(side="left")
        self.cache_clear_scan_btn = ttk.Button(crow, text="🧹 캐시 지우고 다시 스캔", style="Small.TButton",
                                               command=self.clear_cache_and_rescan)
        self.cache_clear_scan_btn.pack(side="right")
        self.cache_clear_btn = ttk.Button(crow, text="캐시 비우기", style="Small.TButton", command=self.clear_cache)
        self.cache_clear_btn.pack(side="right", padx=(0, 6))
        self._refresh_cache_info()

        # ---- 3. 목록 (탭 3개) + 오른쪽 사진 미리보기 패널 ----
        list_area = ttk.Frame(outer)
        list_area.pack(fill="both", expand=True)
        list_area.columnconfigure(0, weight=1)     # 목록이 남는 폭을 모두 차지
        list_area.columnconfigure(1, weight=0, minsize=PREVIEW_PANEL_WIDTH)
        list_area.rowconfigure(0, weight=1)
        self.notebook = ttk.Notebook(list_area)
        self.notebook.grid(row=0, column=0, sticky="nsew")
        self._build_preview_panel(list_area)

        # 영구 삭제 옵션 — 세 탭이 같은 변수(self.permanent_var)를 공유합니다 (체크 표시가 함께 바뀝니다).
        self.permanent_var = tk.BooleanVar(value=False)

        # 탭 1: 업로드 대상
        self.upload_tab = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.upload_tab, text="업로드 대상 (0)")
        self.upload_info_var = tk.StringVar(
            value="서버에 없는 사진 — 체크한 항목을 서버로 올리거나(서버 백업 없음), 🗑 선택 파일 삭제로 외장하드에서 지울 수 있습니다.")
        bar1, self.upload_tree = self._build_list_tab(
            self.upload_tab, self.upload_info_var, "upload_checked",
            [("⬆ 선택 항목 업로드", lambda: self._upload_selected(self.upload_tree, self.upload_checked), "upload_btn"),
             ("🗑 선택 파일 삭제", self._delete_upload_selected, "upload_delete_btn")],
            note="스캔 후 '스캔 시작'을 누르면 여기에 서버에 없는 사진이 나타납니다. 체크를 푼 사진은 올리지 않습니다. "
                 "'🗑 선택 파일 삭제'를 누르면 ⚠ 서버에 백업이 없는 파일이라는 경고를 확인한 뒤 외장하드에서 지웁니다 "
                 "(지우기 전에 서버 상태와 파일 sha256 을 다시 확인 · 기본은 휴지통으로 이동).")
        ttk.Checkbutton(bar1, text="영구 삭제 (휴지통 거치지 않음 — 되돌릴 수 없음)", variable=self.permanent_var).pack(side="right")

        # 탭 2: 삭제 가능
        self.delete_tab = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.delete_tab, text="삭제 가능 (0)")
        self.delete_info_var = tk.StringVar(value="서버에 이미 있는 사진 (sha256 100% 일치) — 외장하드에서 지워도 됩니다.")
        bar2, self.delete_tree = self._build_list_tab(
            self.delete_tab, self.delete_info_var, "delete_checked",
            [("🗑 선택 항목 삭제", self._delete_selected, "delete_btn")],
            note="목록에 있어도 체크는 기본 해제입니다. 버튼을 누르면 확인 대화상자가 뜨고, 지우기 전에 서버에서 한 번 더 확인한 뒤 "
                 "파일 sha256 을 다시 계산해 검증합니다. 기본은 Windows 휴지통으로 이동(되돌릴 수 있음)입니다.")
        ttk.Checkbutton(bar2, text="영구 삭제 (휴지통 거치지 않음 — 되돌릴 수 없음)", variable=self.permanent_var).pack(side="right")

        # 탭 3: 서버에서 지운 사진
        self.deleted_tab = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.deleted_tab, text="서버에서 지운 사진 (0)")
        self.deleted_info_var = tk.StringVar(value="서버 정리함(photo_trash)에서 지운 사진 — 체크 후 ⬆ 선택 강제 업로드(Yes 확인)로 다시 올리거나 🗑 선택 파일 삭제로 외장하드에서 정리할 수 있습니다.")
        bar3, self.deleted_tree = self._build_list_tab(
            self.deleted_tab, self.deleted_info_var, "deleted_checked",
            [("⬆ 선택 강제 업로드", self._force_upload_selected, "deleted_upload_btn"),
             ("🗑 선택 파일 삭제", self._delete_deleted_selected, "deleted_delete_btn")],
            note="서버 정리함(photo_trash)에서 지운 사진입니다. 실수로 되살아나지 않게 기본 체크 해제입니다. "
                 "체크한 뒤 '⬆ 선택 강제 업로드'를 누르면 Yes/No 확인을 거쳐 서버에 다시 올리고, "
                 "'🗑 선택 파일 삭제'를 누르면 서버 정리함에 그대로 남아 있는 사진(sha256 일치)만 확인 후 외장하드에서 지웁니다 "
                 "(지우기 전에 서버 상태와 파일 sha256 을 다시 확인).")
        # 영구 삭제 옵션은 '삭제 가능' 탭과 같은 변수(self.permanent_var)를 공유합니다 — 두 탭의 체크 표시가 함께 바뀝니다.
        ttk.Checkbutton(bar3, text="영구 삭제 (휴지통 거치지 않음 — 되돌릴 수 없음)", variable=self.permanent_var).pack(side="right")

    def _build_preview_panel(self, parent):
        """오른쪽 미리보기 패널 — 세 탭이 함께 씁니다 (선택한 행의 썸네일 · 정보 · 원본 열기)."""
        panel = ttk.LabelFrame(parent, text="미리보기", padding=6)
        panel.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        self.preview_panel = panel
        self.preview_image_label = ttk.Label(panel, text=preview.MSG_EMPTY, anchor="center",
                                             justify="center", wraplength=PREVIEW_WRAP)
        self.preview_image_label.pack(fill="x", pady=(0, 6))
        self.preview_info_var = tk.StringVar(value="")
        ttk.Label(panel, textvariable=self.preview_info_var, style="Hint.TLabel",
                  justify="left", wraplength=PREVIEW_WRAP).pack(fill="x")
        self.preview_open_btn = ttk.Button(panel, text="🖼 원본 열기", command=self._open_preview_file,
                                           state="disabled")
        self.preview_open_btn.pack(fill="x", pady=(8, 0))

    def _build_list_tab(self, parent, info_var, checked_attr, buttons, note):
        # 요약 문구와 버튼은 서로 다른 줄에 둡니다. 한 줄에 같이 pack 하면 문구(Label)가
        # 먼저 폭을 다 가져가서, 창이 좁을 때(기본 1280px · 미리보기 패널 280px) 나중에 붙은
        # '☑ 전체 선택' 버튼이 폭 0 으로 밀려 사라집니다.
        # ('서버에서 지운 사진' 탭은 요약 문구가 가장 길어 기본 크기에서 전체 선택이 안 보였음 — v1.1.9)
        info_row = ttk.Frame(parent)
        info_row.pack(fill="x")
        ttk.Label(info_row, textvariable=info_var, style="Head.TLabel", anchor="w").pack(side="left", fill="x", expand=True)

        # 버튼 줄 (전체 선택/해제 · 동작 버튼 · '영구 삭제' 체크박스가 이 프레임에 붙습니다)
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(4, 6))
        for text, command, attr in buttons:
            btn = ttk.Button(bar, text=text, command=command)
            btn.pack(side="right", padx=(6, 0))
            setattr(self, attr, btn)

        wrap = ttk.Frame(parent)
        wrap.pack(fill="both", expand=True)
        columns = ("sel", "name", "path", "size", "date")
        # selectmode="extended" — Shift 범위 선택 · Ctrl 행 토글 다중 선택
        tree = ttk.Treeview(wrap, columns=columns, show="headings", selectmode=TREE_SELECTMODE)
        for col, text, width, anchor in (
            ("sel", "선택", 46, "center"),
            ("name", "파일 이름", 250, "w"),
            ("path", "경로", 560, "w"),
            ("size", "크기", 90, "e"),
            ("date", "수정일", 140, "center"),
        ):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor=anchor, stretch=(col == "path"))
        ysb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        # 체크 토글: '선택' 칸 클릭 · 더블클릭 · Space · Shift/Ctrl 멀티 선택 · Ctrl+A 전체 선택
        self._bind_tree_checks(tree, checked_attr)

        # 전체 선택 / 해제 (호출 시점의 체크 집합을 사용 — 스캔으로 내용이 바뀌어도 같은 집합)
        ttk.Button(bar, text="☐ 전체 해제",
                   command=self._set_all_command(tree, checked_attr, False)).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="☑ 전체 선택",
                   command=self._set_all_command(tree, checked_attr, True)).pack(side="right", padx=(6, 0))

        ttk.Label(parent, text=note, style="Hint.TLabel", wraplength=820, justify="left").pack(fill="x", pady=(6, 0))
        return bar, tree

    def _bind_tree_checks(self, tree, checked_attr):
        """행 체크 토글을 위젯 이벤트에 연결합니다.

        체크 집합 객체를 람다 기본 인자로 붙잡지 않고 호출 시점에 `getattr(self, checked_attr)` 로 찾습니다.
        그래서 스캔 전에 만든 위젯 이벤트도 스캔 후 항상 현재 체크 집합을 다룹니다.
        """
        tree.bind("<Button-1>", lambda ev, t=tree, a=checked_attr: self._on_tree_click(t, getattr(self, a), ev))
        tree.bind("<Double-1>", lambda ev, t=tree, a=checked_attr: self._on_tree_double(t, getattr(self, a), ev))
        tree.bind("<space>", lambda ev, t=tree, a=checked_attr: self._toggle_selected_rows(t, getattr(self, a)))
        # Ctrl+A — 이 목록의 모든 행 선택 (Treeview 바인딩이라 입력창 Entry 등에는 영향 없음)
        tree.bind("<Control-a>", lambda ev, t=tree: self._select_all_rows(t))
        tree.bind("<Control-A>", lambda ev, t=tree: self._select_all_rows(t))
        # 행 선택이 바뀌면(클릭 · ↑/↓ 방향키 · Ctrl+A) 오른쪽 미리보기 패널을 갱신합니다
        tree.bind("<<TreeviewSelect>>", lambda ev, t=tree: self._on_tree_select(t))

    def _set_all_command(self, tree, checked_attr, on):
        return lambda t=tree, a=checked_attr, flag=on: self._set_all(getattr(self, a), flag, tree=t)

    # ------------------------------------------------------------ 설정/토큰
    def _apply_settings(self):
        s = self.settings
        self.server_var.set(s.get("server_url") or api_client.DEFAULT_SERVER_URL)
        self.token_var.set(s.get("token") or "")
        self.allow_self_signed_var.set(not bool(s.get("verify_tls", True)))
        self.folder_var.set(s.get("last_folder") or "")

    def _collect_settings(self):
        return {
            "server_url": self.server_var.get().strip() or api_client.DEFAULT_SERVER_URL,
            "token": self.token_var.get().strip(),
            "verify_tls": not bool(self.allow_self_signed_var.get()),
            "last_folder": self.folder_var.get().strip(),
        }

    def save_settings_from_ui(self, silent=True):
        try:
            path = settings_store.save_settings(self._collect_settings(), self.config_path)
        except OSError as exc:
            messagebox.showwarning(APP_TITLE, str(exc), parent=self.root)
            return False
        if not silent:
            messagebox.showinfo(APP_TITLE, f"설정을 저장했습니다.\n{path}", parent=self.root)
        return True

    def _toggle_token_visibility(self):
        self.token_entry.config(show="" if self.show_token_var.get() else "•")

    def _make_client(self, token=None, timeout=30):
        return api_client.UploaderClient(
            self.server_var.get().strip(),
            self.token_var.get().strip() if token is None else token,
            verify_tls=not bool(self.allow_self_signed_var.get()),
            timeout=timeout)

    # ------------------------------------------------------- 로컬 스캔 캐시
    def _open_cache(self):
        """SQLite 스캔 캐시 (`%APPDATA%/MyAgentUploader/scan_cache.db`). 실패하면 캐시 없이 동작합니다."""
        try:
            return scan_cache.ScanCache(self.cache_path)
        except Exception:   # noqa: BLE001 — 캐시를 못 열어도 앱은 정상 동작
            return None

    def _cache_load_root(self, folder):
        cache = getattr(self, "cache", None)
        if cache is None:
            return {}
        try:
            return cache.load_root(folder)
        except Exception:   # noqa: BLE001
            return {}

    def _cache_save_scan(self, folder, files, scanned_at=None):
        cache = getattr(self, "cache", None)
        if cache is None:
            return
        try:
            cache.save_scan(folder, files, scanned_at=scanned_at)
        except Exception:   # noqa: BLE001
            pass

    def _cache_mark_uploaded(self, hashes, include_deleted=False):
        cache = getattr(self, "cache", None)
        if cache is None or not hashes:
            return
        try:
            if include_deleted:
                cache.mark_uploaded(hashes, include_deleted=True)
            else:
                cache.mark_uploaded(hashes)
        except Exception:   # noqa: BLE001
            pass

    def _cache_remove_paths(self, paths):
        cache = getattr(self, "cache", None)
        if cache is None or not paths:
            return
        try:
            cache.remove_paths(paths)
        except Exception:   # noqa: BLE001
            pass

    def _clear_cache_data(self):
        cache = getattr(self, "cache", None)
        if cache is None:
            return
        try:
            cache.clear()
        except Exception:   # noqa: BLE001
            pass

    def _refresh_cache_info(self):
        if not hasattr(self, "cache_info_var"):
            return
        cache = getattr(self, "cache", None)
        if cache is None:
            self.cache_info_var.set("로컬 캐시를 사용할 수 없습니다")
            return
        try:
            st = cache.stats()
        except Exception:   # noqa: BLE001
            self.cache_info_var.set("로컬 캐시 상태를 읽지 못했습니다")
            return
        if not st.get("count"):
            self.cache_info_var.set("캐시 비어 있음")
        else:
            self.cache_info_var.set(f"캐시 {int(st['count']):,}개 · 마지막 스캔 {st.get('last_scan_at') or '-'}")

    def _restore_cached_scan(self):
        """앱을 다시 켜면 직전 스캔 폴더의 캐시된 목록을 바로 복원해 보여 줍니다."""
        cache = getattr(self, "cache", None)
        restored = None
        if cache is not None:
            try:
                restored = cache.restore_last()
            except Exception:   # noqa: BLE001
                restored = None
        if restored is None or not restored.files:
            self._refresh_cache_info()
            return False
        self.scan_root = Path(restored.root) if restored.root else None
        self.files = list(restored.files)
        self._by_path = {str(f.path): f for f in self.files}
        self.uploaded_hashes = set(restored.uploaded_hashes)
        self.deleted_hashes = set(restored.deleted_hashes)
        groups = scanner.split_by_category(self.files)
        self._replace_checked(self.upload_checked, (str(f.path) for f in groups[CATEGORY_UPLOAD]))
        self._replace_checked(self.delete_checked, ())
        self._replace_checked(self.deleted_checked, ())
        self._render_trees()
        when = restored.last_scan_at or "-"
        missing = ""
        if self.scan_root is not None and not self.scan_root.is_dir():
            missing = f" · 폴더를 찾을 수 없습니다 ({self.scan_root})"
        self._update_progress(100, f"캐시에서 복원 — {len(self.files):,}개 · 마지막 스캔 {when}{missing}")
        self._refresh_cache_info()
        return True

    def clear_cache(self):
        """캐시를 비우고 목록도 지웁니다 — 다음 스캔은 모든 파일을 새로 해시합니다."""
        if self.busy:
            return
        self._clear_cache_data()
        self._reset_lists()
        self._update_progress(0, "로컬 스캔 캐시를 비웠습니다. 다음 스캔은 모든 파일의 sha256 을 새로 계산합니다.")
        self._refresh_cache_info()

    def clear_cache_and_rescan(self):
        """캐시를 비우고 바로 다시 스캔합니다 (모든 파일 새로 계산)."""
        self.start_scan(clear_cache=True)

    # -------------------------------------------------------- 스레드 → UI
    def _post(self, fn, *args, **kwargs):
        """작업 스레드에서 화면 갱신을 예약합니다 (실제 위젯 갱신은 메인 스레드의 _poll_ui 가 꺼내 실행)."""
        self._ui_queue.put((fn, args, kwargs))

    def _poll_ui(self):
        try:
            while True:
                fn, args, kwargs = self._ui_queue.get_nowait()
                try:
                    fn(*args, **kwargs)
                except tk.TclError:
                    pass
                except Exception:   # noqa: BLE001 — 화면 갱신 하나가 실패해도 폴링은 계속합니다
                    traceback.print_exc()
        except queue.Empty:
            pass
        try:
            self.root.after(60, self._poll_ui)
        except tk.TclError:
            pass

    def _set_busy(self, on):
        self.busy = bool(on)
        state = "disabled" if on else "normal"
        for name in ("scan_btn", "test_btn", "pair_btn", "save_btn", "folder_btn",
                     "upload_btn", "upload_delete_btn", "delete_btn", "deleted_upload_btn", "deleted_delete_btn",
                     "empty_dirs_btn", "archive_btn",
                     "cache_clear_btn", "cache_clear_scan_btn", "update_btn"):
            btn = getattr(self, name, None)
            if btn is not None:
                try:
                    btn.config(state=state)
                except tk.TclError:
                    pass
        try:
            self.cancel_btn.config(state="normal" if on else "disabled")
        except tk.TclError:
            pass

    def _start_worker(self, fn, *args):
        if self.worker is not None and self.worker.is_alive():
            messagebox.showinfo(APP_TITLE, "이미 작업이 진행 중입니다. 끝나거나 취소된 뒤 다시 시도해 주세요.", parent=self.root)
            return
        self.cancel_event.clear()
        self._set_busy(True)
        self.worker = threading.Thread(target=fn, args=args, daemon=True)
        self.worker.start()

    def cancel_work(self):
        self.cancel_event.set()
        self.scan_status_var.set("취소하는 중…")

    def _update_progress(self, percent, text=None):
        try:
            self.scan_bar.config(mode="determinate")
            self.scan_bar["value"] = max(0.0, min(100.0, float(percent)))
        except tk.TclError:
            pass
        if text is not None:
            self.scan_status_var.set(text)

    # ------------------------------------------------------------ 연결 확인
    def _conn_result(self, ok, message):
        try:
            self.conn_status.config(text=message, foreground=COLOR_OK if ok else COLOR_ERR)
        except tk.TclError:
            pass
        if ok:
            self.save_settings_from_ui(silent=True)

    def test_connection(self):
        def work():
            try:
                client = self._make_client(timeout=15)
                if not client.token:
                    self._post(self._conn_result, False, "기기 토큰이 없습니다. 토큰을 입력하거나 '페어링 코드로 연결'을 눌러 주세요.")
                    return
                data = client.ping()
                if data.get("storage_ready"):
                    self._post(self._conn_result, True, f"연결됨 — 서버 저장 공간 준비 완료 ({data.get('server_time', '')})")
                else:
                    self._post(self._conn_result, True,
                               f"연결됨 — 다만 서버 저장 매체를 쓸 수 없습니다: {data.get('storage_error') or '알 수 없음'}")
            except api_client.ApiError as exc:
                if exc.status == 401:
                    msg = "토큰이 맞지 않습니다. 기기 토큰을 확인하거나 페어링 코드로 다시 연결하세요."
                else:
                    msg = str(exc)
                self._post(self._conn_result, False, msg)
            except Exception as exc:   # noqa: BLE001
                self._post(self._conn_result, False, f"{type(exc).__name__}: {exc}")
        threading.Thread(target=work, daemon=True).start()

    def connect_with_pairing_code(self):
        code = simpledialog.askstring(
            "페어링 코드로 연결",
            "대시보드의 '📱 아이폰 앱 QR 연결' 창에 표시된\n'PC 앱 코드'를 입력하세요.\n(5분 안에 한 번만 쓸 수 있습니다)",
            parent=self.root)
        if not code or not code.strip():
            return
        code = code.strip()

        def work():
            try:
                client = self._make_client(token="", timeout=20)
                data = client.exchange_pairing_code(code)
                token = str(data.get("token") or "")
                if not token:
                    self._post(self._conn_result, False, "서버가 토큰을 돌려주지 않았습니다.")
                    return
                self._post(self._pairing_done, token)
            except api_client.ApiError as exc:
                self._post(self._conn_result, False, f"페어링 실패: {exc}")
            except Exception as exc:   # noqa: BLE001
                self._post(self._conn_result, False, f"페어링 실패: {type(exc).__name__}: {exc}")
        threading.Thread(target=work, daemon=True).start()

    def _pairing_done(self, token):
        self.token_var.set(token)
        self._conn_result(True, "페어링 코드로 연결했습니다 — 토큰을 저장했습니다.")

    # ------------------------------------------------------------ 목록 표시
    def _reset_lists(self):
        self.files = []
        self._by_path = {}
        self.uploaded_hashes = set()
        self.deleted_hashes = set()
        # 체크 집합 3개는 절대 새 set 으로 덮어쓰지 않습니다 — 위젯 이벤트가 이 집합들을 계속 참조하므로
        # 내용만 비웁니다 (재할당하면 이벤트 핸들러가 죽은 집합을 건드립니다).
        self.upload_checked.clear()
        self.delete_checked.clear()
        self.deleted_checked.clear()
        for tree in (self.upload_tree, self.delete_tree, self.deleted_tree):
            tree.delete(*tree.get_children())
        self._clear_preview()
        self._update_counts()

    @staticmethod
    def _clear_tree(tree):
        """Treeview 의 모든 행을 지웁니다 — 한 번에 지우기가 실패하면 한 줄씩 다시 시도합니다."""
        try:
            children = list(tree.get_children())
        except tk.TclError:
            return
        if not children:
            return
        try:
            tree.delete(*children)
        except tk.TclError:
            for iid in children:
                try:
                    tree.delete(iid)
                except tk.TclError:
                    pass

    def _render_trees(self):
        """메모리 목록(self.files)을 그대로 세 Treeview 에 다시 그립니다.

        한 행의 오류(이미 있는 iid 등)로 목록 전체 갱신이 조용히 멈추지 않도록
        중복 iid 는 건너뛰고, insert 실패는 한 번 지우고 다시 넣어 봅니다.
        """
        self._clear_preview()   # 목록이 다시 그려지면 선택이 사라지므로 미리보기도 비웁니다
        trees = (self.upload_tree, self.delete_tree, self.deleted_tree)
        for tree in trees:
            self._clear_tree(tree)
        seen = {id(tree): set() for tree in trees}
        for item in sorted(self.files, key=lambda f: str(f.path).lower()):
            if item.category == CATEGORY_UPLOAD:
                tree, checked = self.upload_tree, self.upload_checked
            elif item.category == CATEGORY_DELETE:
                tree, checked = self.delete_tree, self.delete_checked
            elif item.category == CATEGORY_DELETED:
                tree, checked = self.deleted_tree, self.deleted_checked
            else:
                continue
            iid = str(item.path)
            if iid in seen[id(tree)]:
                continue
            seen[id(tree)].add(iid)
            mark = "☑" if iid in checked else "☐"
            values = (mark, item.name, str(item.path), fmt_size(item.size), fmt_date(item.mtime))
            try:
                tree.insert("", "end", iid=iid, values=values)
            except tk.TclError:
                try:
                    tree.delete(iid)
                    tree.insert("", "end", iid=iid, values=values)
                except tk.TclError:
                    continue
        self._update_counts()

    def _update_counts(self):
        groups = scanner.split_by_category(self.files)
        up, dl, dd, er = (groups.get(CATEGORY_UPLOAD, []), groups.get(CATEGORY_DELETE, []),
                          groups.get(CATEGORY_DELETED, []), groups.get(CATEGORY_ERROR, []))
        dl_size = sum(f.size for f in dl)
        sel_up = sum(f.size for f in up if str(f.path) in self.upload_checked)
        sel_dl = sum(f.size for f in dl if str(f.path) in self.delete_checked)
        sel_dd = sum(f.size for f in dd if str(f.path) in self.deleted_checked)
        summary = (f"총 {len(self.files):,}개 · 업로드 대상 {len(up):,}장 · 삭제 가능 {len(dl):,}장 ({fmt_size(dl_size)}) · "
                   f"서버에서 지운 사진 {len(dd):,}장")
        if er:
            summary += f" · 읽기 오류 {len(er):,}개"
        self.summary_var.set(summary)
        self.upload_info_var.set(f"서버에 없는 사진 {len(up):,}장 — 체크한 항목을 업로드하거나 🗑 로컬 삭제합니다 "
                                 f"(체크 {sum(1 for f in up if str(f.path) in self.upload_checked):,}장 · {fmt_size(sel_up)})")
        self.delete_info_var.set(f"서버에 이미 있는 사진 {len(dl):,}장 ({fmt_size(dl_size)}) — 체크한 항목을 외장하드에서 지웁니다 "
                                 f"(체크 {sum(1 for f in dl if str(f.path) in self.delete_checked):,}장 · {fmt_size(sel_dl)})")
        self.deleted_info_var.set(f"서버 정리함에서 지운 사진 {len(dd):,}장 — 기본 체크 해제 · 체크 후 ⬆ 강제 업로드 또는 🗑 로컬 삭제 "
                                  f"(체크 {sum(1 for f in dd if str(f.path) in self.deleted_checked):,}장 · {fmt_size(sel_dd)})")
        try:
            self.notebook.tab(0, text=f"업로드 대상 ({len(up):,})")
            self.notebook.tab(1, text=f"삭제 가능 ({len(dl):,})")
            self.notebook.tab(2, text=f"서버에서 지운 사진 ({len(dd):,})")
        except tk.TclError:
            pass

    # ------------------------------------------------------- 체크 토글 도우미
    def _set_mark(self, tree, checked, iid, on):
        if on:
            checked.add(iid)
            mark = "☑"
        else:
            checked.discard(iid)
            mark = "☐"
        try:
            vals = list(tree.item(iid, "values"))
            if vals:
                vals[0] = mark
                tree.item(iid, values=vals)
        except tk.TclError:
            pass

    def _toggle_checked(self, tree, checked, iid):
        self._set_mark(tree, checked, iid, iid not in checked)
        self._update_counts()

    def _on_tree_click(self, tree, checked, event):
        # Shift(범위 선택)·Ctrl(행 토글) 이 눌린 클릭은 어느 열이든 Tk 기본 다중 선택에 그대로 맡깁니다
        if int(getattr(event, "state", 0) or 0) & (MOD_SHIFT | MOD_CTRL):
            return None
        if tree.identify("region", event.x, event.y) not in ("cell", "tree"):
            return None
        if tree.identify_column(event.x) != "#1":
            return None
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        selection = list(tree.selection() or ())
        if len(selection) > 1 and iid in selection:
            # 다중 선택 안의 행을 체크 열에서 클릭 — 클릭한 행의 반전 상태로 선택된 모든 행을 한꺼번에
            self._toggle_rows(tree, checked, selection, iid not in checked)
            return "break"
        self._toggle_checked(tree, checked, iid)
        return "break"

    def _on_tree_double(self, tree, checked, event):
        """행 더블클릭 — '선택' 칸은 체크 토글, 내용 칸(파일 이름·경로·크기·수정일)은 기본 뷰어로 열기."""
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        column = tree.identify_column(event.x)
        if column == "#1":
            self._toggle_checked(tree, checked, iid)
            return "break"
        self._open_row_file(iid)
        return "break"

    def _open_row_file(self, iid):
        """목록 행의 iid(=파일 경로)를 로컬 기본 뷰어로 엽니다."""
        item = self._by_path.get(iid) if isinstance(getattr(self, "_by_path", None), dict) else None
        path = str(item.path) if item is not None else str(iid)
        return self._open_local_path(path)

    def _open_local_path(self, path):
        """로컬 파일을 기본 연결 프로그램으로 엽니다. 파일이 없거나 열지 못하면 안내만 띄웁니다."""
        target = Path(str(path))
        try:
            exists = target.is_file()
        except OSError:
            exists = False
        if not exists:
            messagebox.showwarning(APP_TITLE, f"파일이 없어 열 수 없습니다.\n{target}", parent=self.root)
            return False
        try:
            open_with_default_app(target)
        except Exception as exc:   # noqa: BLE001 — 연결 프로그램이 없거나 권한 문제
            messagebox.showwarning(APP_TITLE, f"파일을 열지 못했습니다: {type(exc).__name__}: {exc}\n{target}",
                                   parent=self.root)
            return False
        return True

    def _toggle_rows(self, tree, checked, iids, on):
        """여러 행을 한 번에 같은 상태(on)로 체크/해제합니다."""
        for iid in iids:
            self._set_mark(tree, checked, iid, on)
        self._update_counts()

    def _toggle_selected_rows(self, tree, checked):
        """Space — 선택된 모든 행을 일괄 토글: 전부 체크돼 있으면 전부 해제, 아니면(섞여 있어도) 전부 체크."""
        selection = list(tree.selection() or ())
        if not selection:
            return "break"
        target_on = not all(iid in checked for iid in selection)
        self._toggle_rows(tree, checked, selection, target_on)
        return "break"

    def _select_all_rows(self, tree):
        """Ctrl+A — 이 Treeview 의 모든 행을 선택합니다 (입력창 Entry 등 다른 위젯에는 영향 없음)."""
        try:
            children = list(tree.get_children())
        except tk.TclError:
            return "break"
        if not children:
            return "break"
        setter = getattr(tree, "selection_set", None)
        if callable(setter):
            setter(*children)
        else:
            tree.select(*children)
        focus = getattr(tree, "focus", None)
        if callable(focus):
            try:
                focus(children[-1])
            except tk.TclError:
                pass
        return "break"

    # --------------------------------------------------------- 미리보기 패널
    def _on_tree_select(self, tree):
        """<<TreeviewSelect>> — 포커스 행(tree.focus()) 우선, 없으면 선택의 마지막 행을 미리보기."""
        try:
            selection = list(tree.selection() or ())
        except tk.TclError:
            selection = []
        focus = ""
        focus_fn = getattr(tree, "focus", None)
        if callable(focus_fn):
            try:
                focus = str(focus_fn() or "")
            except tk.TclError:
                focus = ""
        if focus and (not selection or focus in selection):
            iid = focus
        elif selection:
            iid = selection[-1]
        else:
            iid = ""
        self.show_preview(iid)

    def show_preview(self, iid):
        """선택한 행(iid=파일 경로)의 미리보기를 백그라운드 스레드로 불러옵니다."""
        iid = str(iid or "")
        if iid and iid == getattr(self, "_preview_path", "") and getattr(self, "_preview_active", False):
            return   # 같은 행이면 다시 읽지 않습니다
        token = self._preview_token.next()   # 세대 번호를 올려 이전 요청 결과를 무효화
        self._preview_path = iid
        self._preview_active = bool(iid)
        self._preview_photo = None
        if not iid:
            self._preview_set_placeholder(preview.MSG_EMPTY)
            self._set_preview_info("")
            self._set_preview_open_enabled(False)
            return
        self._set_preview_info(self._preview_info_text(iid))
        self._set_preview_open_enabled(True)
        self._preview_set_placeholder("미리보기 불러오는 중…")
        threading.Thread(target=self._preview_worker, args=(token, iid), daemon=True).start()

    def _preview_worker(self, token, iid):
        try:
            result = preview.build_preview(iid, preview.THUMB_SIZE)
        except Exception as exc:   # noqa: BLE001 — 미리보기 실패로 앱이 멈추지 않습니다
            result = preview.PreviewResult(preview.KIND_ERROR, f"{preview.MSG_ERROR} ({type(exc).__name__})")
        self._post(self._apply_preview, token, iid, result)

    def _apply_preview(self, token, iid, result):
        """워커 스레드 결과를 메인 스레드에서 화면에 반영 — 세대 번호가 다르면 늦게 끝난 이전 사진은 버립니다."""
        if not self._preview_token.is_current(token) or iid != getattr(self, "_preview_path", ""):
            return
        self._set_preview_info(self._preview_info_text(iid, result))
        if result.kind == preview.KIND_IMAGE and result.image is not None:
            try:
                photo = make_photo_image(result.image)
            except Exception:   # noqa: BLE001 — tkinter 이미지 변환 실패는 안내 문구로 폴백
                photo = None
            if photo is not None:
                self._preview_photo = photo   # GC 방지 — 인스턴스 속성에 참조 보관
                self._preview_set_image(photo)
                return
            self._preview_set_placeholder(preview.MSG_ERROR)
            return
        self._preview_set_placeholder(result.message or preview.MSG_UNSUPPORTED)

    def _preview_info_text(self, iid, result=None):
        item = self._by_path.get(iid) if isinstance(getattr(self, "_by_path", None), dict) else None
        if item is not None:
            name, size_text, date_text = item.name, fmt_size(item.size), fmt_date(item.mtime)
        else:
            name, size_text, date_text = Path(str(iid)).name, "", ""
        return preview.describe(iid, result, name=name, size_text=size_text, date_text=date_text)

    def _preview_set_image(self, photo):
        label = getattr(self, "preview_image_label", None)
        if label is None:
            return
        try:
            label.config(image=photo, text="")
        except tk.TclError:
            pass

    def _preview_set_placeholder(self, text):
        self._preview_photo = None
        label = getattr(self, "preview_image_label", None)
        if label is None:
            return
        try:
            label.config(image="", text=text)
        except tk.TclError:
            pass

    def _set_preview_info(self, text):
        var = getattr(self, "preview_info_var", None)
        if var is not None:
            try:
                var.set(text)
            except tk.TclError:
                pass

    def _set_preview_open_enabled(self, on):
        btn = getattr(self, "preview_open_btn", None)
        if btn is None:
            return
        try:
            btn.config(state="normal" if on else "disabled")
        except tk.TclError:
            pass

    def _open_preview_file(self):
        path = getattr(self, "_preview_path", "")
        if not path:
            return False
        return self._open_row_file(path)

    def _clear_preview(self):
        token = getattr(self, "_preview_token", None)
        if token is not None:
            token.next()   # 진행 중인 로딩 결과도 무효화
        self._preview_path = ""
        self._preview_active = False
        self._preview_set_placeholder(preview.MSG_EMPTY)
        self._set_preview_info("")
        self._set_preview_open_enabled(False)

    def _tree_for_checked(self, checked):
        for checked_attr, tree_attr in self._CHECKED_TABS:
            if getattr(self, checked_attr, None) is checked:
                return getattr(self, tree_attr, None)
        return None

    def _set_all(self, checked, on, tree=None):
        """'전체 선택 / 전체 해제' — checked 집합이 속한 탭의 목록 전체를 체크/해제합니다."""
        if tree is None:
            tree = self._tree_for_checked(checked)
        if tree is None:
            return
        if on:
            checked.update(tree.get_children())
        else:
            checked.clear()
        for iid in tree.get_children():
            self._set_mark(tree, checked, iid, on)
        self._update_counts()

    @staticmethod
    def _replace_checked(checked, paths):
        """체크 집합 객체는 그대로 두고 내용만 바꿉니다 (위젯 이벤트가 같은 객체를 계속 봅니다)."""
        checked.clear()
        checked.update(paths)

    # ------------------------------------------------------------- 스캔
    def choose_folder(self):
        initial = self.folder_var.get().strip()
        kwargs = {"title": "외장하드 또는 사진 폴더 선택", "parent": self.root}
        if initial and Path(initial).is_dir():
            kwargs["initialdir"] = initial
        folder = filedialog.askdirectory(**kwargs)
        if folder:
            self.folder_var.set(folder)

    def start_scan(self, clear_cache=False):
        if self.busy:
            return
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showwarning(APP_TITLE, "외장하드나 사진 폴더를 먼저 선택해 주세요.", parent=self.root)
            return
        if not self.token_var.get().strip():
            messagebox.showwarning(APP_TITLE, "기기 토큰이 없습니다. 토큰을 입력하거나 '페어링 코드로 연결'을 눌러 주세요.",
                                   parent=self.root)
            return
        if clear_cache:
            self._clear_cache_data()
        self.save_settings_from_ui(silent=True)
        self._reset_lists()
        self.scan_root = Path(folder)
        start_text = "스캔을 시작합니다…" + (" (캐시를 비우고 모든 파일을 새로 계산)" if clear_cache else "")
        self._update_progress(0, start_text)
        self._start_worker(self._scan_worker, folder)

    def _scan_worker(self, folder):
        try:
            self._post(self._update_progress, 0, "폴더에서 사진·동영상 파일을 찾는 중…")
            files = scanner.scan_folder(
                folder, cancel=self.cancel_event.is_set,
                progress=lambda n, path: self._post(self._update_progress, 0, f"사진·동영상 파일 찾는 중… {n:,}개") if n % 50 == 0 else None)
            if not files:
                self._cache_save_scan(folder, [], scanned_at=time.time())
                self._post(self._scan_empty)
                return
            total = len(files)
            # path + size + mtime 이 그대로인 파일은 캐시의 sha256 을 재사용하고 새 파일·변경 파일만 해시합니다
            cached = self._cache_load_root(folder)
            reused, to_hash = scan_cache.apply_cached_hashes(files, cached)
            if to_hash:
                self._post(self._update_progress, 0.5,
                           f"사진·동영상 {total:,}개 — 새 파일·변경 파일 {len(to_hash):,}개만 sha256 계산합니다 (캐시 재사용 {reused:,}개)")

                def hash_progress(i, n, item):
                    if i == n or i % 5 == 1:
                        self._post(self._update_progress, 70.0 * i / max(1, n),
                                   f"sha256 계산 중 (새·변경 파일)… {i:,}/{n:,} · {item.name}")

                scanner.hash_files(to_hash, progress=hash_progress, cancel=self.cancel_event.is_set)
            else:
                self._post(self._update_progress, 35.0,
                           f"사진·동영상 {total:,}개 — 모두 캐시에서 sha256 을 재사용했습니다 ({reused:,}개)")
            hashes = [f.sha256 for f in files if f.sha256]
            self._post(self._update_progress, 70.0, f"서버에 이미 있는지 확인하는 중… ({len(hashes):,}개)")
            client = self._make_client(timeout=60)
            uploaded, deleted = client.check_hashes(
                hashes, batch_size=api_client.DEFAULT_BATCH_SIZE,
                progress=lambda done, batches: self._post(
                    self._update_progress, 70.0 + 30.0 * done / max(1, batches),
                    f"서버 대조 중… ({done:,}/{batches:,} 묶음)"),
                cancel=self.cancel_event.is_set)
            self.files = files
            self.uploaded_hashes = set(uploaded)
            self.deleted_hashes = set(deleted)
            scanner.classify_files(self.files, self.uploaded_hashes, self.deleted_hashes)
            scanned_at = time.time()
            self._cache_save_scan(folder, self.files, scanned_at=scanned_at)
            self._post(self._scan_finished, {"reused": reused, "hashed": len(to_hash), "total": total,
                                              "scanned_at": scanned_at})
        except (ScanCancelledError, api_client.CancelledError):
            self._post(self._work_cancelled, "스캔을 취소했습니다.")
        except api_client.ApiError as exc:
            self._post(self._work_failed, f"서버 대조에 실패했습니다: {exc}")
        except Exception as exc:   # noqa: BLE001
            self._post(self._work_failed, f"오류가 났습니다: {type(exc).__name__}: {exc}")

    def _scan_empty(self):
        self._update_progress(100, "이 폴더에는 사진·동영상 파일이 없습니다.")
        self._set_busy(False)
        self._refresh_cache_info()

    def _scan_finished(self, scan_meta=None):
        self._by_path = {str(f.path): f for f in self.files}
        scanner.classify_files(self.files, self.uploaded_hashes, self.deleted_hashes)
        groups = scanner.split_by_category(self.files)
        self._replace_checked(self.upload_checked, (str(f.path) for f in groups[CATEGORY_UPLOAD]))
        self._replace_checked(self.delete_checked, ())          # 삭제는 기본 체크 해제 — 사용자가 직접 고른 것만
        self._replace_checked(self.deleted_checked, ())         # 서버에서 지운 사진도 기본 체크 해제
        self._render_trees()
        message = f"완료 — 사진·동영상 {len(self.files):,}개를 서버와 대조했습니다."
        if isinstance(scan_meta, dict):
            message += (f" (캐시 재사용 {int(scan_meta.get('reused') or 0):,}개 · "
                        f"새로 계산 {int(scan_meta.get('hashed') or 0):,}개)")
        self._update_progress(100, message)
        self._set_busy(False)
        self._refresh_cache_info()

    def _work_cancelled(self, message):
        self._update_progress(0, message)
        self._set_busy(False)

    def _work_failed(self, message):
        self._update_progress(0, message)
        self._set_busy(False)
        messagebox.showerror(APP_TITLE, message, parent=self.root)

    # ------------------------------------------------------------- 업로드
    def _upload_selected(self, tree, checked):
        if self.busy:
            return
        items = [self._by_path.get(p) for p in sorted(checked)]
        items = [f for f in items if f is not None and f.category in (CATEGORY_UPLOAD, CATEGORY_DELETED)]
        if not items:
            messagebox.showinfo(APP_TITLE, "업로드할 항목을 체크해 주세요.", parent=self.root)
            return
        total_bytes = sum(f.size or 0 for f in items)
        self._update_progress(0, f"{len(items):,}개 파일 ({fmt_size(total_bytes)}) 업로드를 시작합니다…")
        self._start_worker(self._upload_worker, items, total_bytes)

    def _force_upload_selected(self):
        """`⬆ 선택 강제 업로드` — '서버에서 지운 사진' 탭에서 체크한 항목을 Yes/No 확인 뒤 서버에 다시 올립니다.

        Yes 를 골랐을 때만 X-Force-Upload: 1 헤더로 업로드합니다. No 면 아무 것도 하지 않습니다.
        """
        if self.busy:
            return
        items = [self._by_path.get(p) for p in sorted(self.deleted_checked)]
        items = [f for f in items if f is not None and f.category == CATEGORY_DELETED]
        if not items:
            messagebox.showinfo(APP_TITLE,
                                "강제로 다시 올릴 항목을 체크해 주세요. (서버에서 지운 사진은 기본 체크 해제입니다)",
                                parent=self.root)
            return
        total_bytes = sum(f.size or 0 for f in items)
        msg = (f"선택한 {len(items):,}개 파일은 예전에 서버에서 지운 기록이 있습니다.\n"
               "정말 다시 업로드할까요?\n\n"
               "성공한 사진은 서버에 다시 저장되고 '삭제 가능' 목록으로 옮겨집니다.")
        if not messagebox.askyesno("강제 업로드 확인", msg, icon="warning", parent=self.root):
            return
        self._update_progress(0, f"{len(items):,}개 파일 ({fmt_size(total_bytes)}) 강제 업로드를 시작합니다…")
        self._start_worker(self._upload_worker, items, total_bytes, True)

    def _upload_worker(self, items, total_bytes, force=False):
        client = self._make_client(timeout=120)
        summary = {"saved": 0, "duplicate": 0, "deleted": 0, "error": 0}
        errors = []
        ok_hashes = set()
        done_bytes = 0
        try:
            for i, item in enumerate(items):
                if self.cancel_event.is_set():
                    raise api_client.CancelledError()
                base = done_bytes
                self._post(self._update_progress, 100.0 * base / max(1, total_bytes),
                           f"업로드 중 {i + 1:,}/{len(items):,} · {item.name}")
                # X-Created-At: EXIF 촬영일(DateTimeOriginal 우선) → 없으면 기존 mtime fallback
                created = exif_time.created_at_iso(item.path, item.mtime)
                try:
                    upload_kwargs = {}
                    if force:
                        upload_kwargs["force"] = True
                    data = client.upload_file(
                        item.path, sha256=item.sha256, size=item.size, file_name=item.name, created_at=created,
                        progress=lambda sent, total, idx=i, name=item.name, base=base: self._post(
                            self._update_progress, 100.0 * (base + sent) / max(1, total_bytes),
                            f"업로드 중 {idx + 1:,}/{len(items):,} · {name} · {fmt_size(sent)}/{fmt_size(total)}"),
                        cancel=self.cancel_event.is_set, **upload_kwargs)
                    status = str(data.get("status") or "")
                    if data.get("deleted"):
                        # 서버가 정리함(photo_trash)에서 지운 사진으로 거절 — status 보다 먼저 봅니다
                        # (서버는 기존 앱과 호환되도록 status 도 duplicate 로 답함)
                        summary["deleted"] += 1
                    elif status == "saved":
                        summary["saved"] += 1
                        ok_hashes.add(item.sha256)
                    elif status in ("duplicate", "already"):
                        summary["duplicate"] += 1
                        ok_hashes.add(item.sha256)
                    else:
                        summary["error"] += 1
                        errors.append(f"{item.name}: 예상하지 못한 응답 ({status or '?'})")
                except api_client.ApiError as exc:
                    summary["error"] += 1
                    errors.append(f"{item.name}: {exc}")
                    if exc.status in (401, 403, 503):
                        errors.append("(토큰·저장 매체 문제로 업로드를 멈췄습니다)")
                        break
                done_bytes += item.size or 0
                self._post(self._update_progress, 100.0 * done_bytes / max(1, total_bytes),
                           f"업로드 중 {i + 1:,}/{len(items):,} · {item.name}")
            self._post(self._upload_finished, summary, errors, ok_hashes, bool(force))
        except api_client.CancelledError:
            self._post(self._upload_finished, summary, errors + ["(사용자가 취소했습니다)"], ok_hashes, bool(force))

    def _upload_finished(self, summary, errors, ok_hashes, forced=False):
        ok_hashes = set(ok_hashes or ())
        self.uploaded_hashes |= ok_hashes
        if forced:
            # '서버에서 지운 사진'이 강제 업로드로 서버에 다시 살아남 → 더 이상 '지운 사진'이 아닙니다
            self.deleted_hashes -= ok_hashes
        self._cache_mark_uploaded(ok_hashes, include_deleted=bool(forced))   # 서버에 생긴 사진 → 캐시도 '삭제 가능'으로 즉시 갱신
        if self.files:
            scanner.classify_files(self.files, self.uploaded_hashes, self.deleted_hashes)
            groups = scanner.split_by_category(self.files)
            self._replace_checked(self.upload_checked, (str(f.path) for f in groups[CATEGORY_UPLOAD]))
            self.delete_checked &= {str(f.path) for f in groups[CATEGORY_DELETE]}
            self.deleted_checked &= {str(f.path) for f in groups[CATEGORY_DELETED]}
            self._render_trees()
        self._update_progress(100, "강제 업로드 완료" if forced else "업로드 완료")
        self._set_busy(False)
        self._refresh_cache_info()
        lines = ["강제 업로드 결과" if forced else "업로드 결과", "",
                 f"신규 저장: {summary['saved']:,}장",
                 f"이미 서버에 있음(중복): {summary['duplicate']:,}장",
                 f"서버에서 삭제된 사진 제외: {summary['deleted']:,}장"]
        if forced and summary["deleted"]:
            lines.append("(서버가 강제 업로드를 받아들이지 않았습니다 — 서버 버전을 확인해 주세요)")
        if summary["error"]:
            lines.append(f"실패: {summary['error']:,}장")
        if ok_hashes:
            lines += ["", f"성공한 {len(ok_hashes):,}장은 이제 '삭제 가능' 목록에 나타납니다."]
        if errors:
            lines += ["", "실패 목록:"] + errors[:10] + ([f"… 외 {len(errors) - 10}건"] if len(errors) > 10 else [])
            messagebox.showwarning(APP_TITLE, "\n".join(lines), parent=self.root)
        else:
            messagebox.showinfo(APP_TITLE, "\n".join(lines), parent=self.root)

    # -------------------------------------------------------------- 삭제
    def _delete_selected(self):
        if self.busy:
            return
        items = [self._by_path.get(p) for p in sorted(self.delete_checked)]
        items = [f for f in items if f is not None and f.category == CATEGORY_DELETE]
        if not items:
            messagebox.showinfo(APP_TITLE, "삭제할 항목을 체크해 주세요. (삭제 가능 목록은 기본 체크 해제입니다)", parent=self.root)
            return
        permanent = bool(self.permanent_var.get())
        total = sum(f.size or 0 for f in items)
        action = "영구 삭제" if permanent else "휴지통으로 이동"
        msg = (f"선택한 {len(items):,}개 파일을 외장하드에서 {action}합니다.\n\n"
               "· 서버에 같은 내용(sha256 100% 일치)이 있는 파일만 지웁니다.\n"
               "· 지우기 전에 서버에서 한 번 더 확인하고, 파일의 sha256 도 다시 계산해 검증합니다.\n"
               f"· 줄어드는 공간: {fmt_size(total)}\n")
        if permanent:
            msg += "\n⚠ 영구 삭제는 되돌릴 수 없습니다!"
        else:
            msg += "\n휴지통으로 옮기므로 Windows 휴지통에서 되돌릴 수 있습니다."
        if not messagebox.askyesno("삭제 확인", msg, icon="warning", parent=self.root):
            return
        self._update_progress(0, f"{len(items):,}개 파일 ({fmt_size(total)}) 삭제를 시작합니다…")
        self._start_worker(self._delete_worker, items, permanent, total)

    def _delete_worker(self, items, permanent, total):
        deleted_count = 0
        deleted_bytes = 0
        removed_paths = set()
        failures = []
        try:
            # 1) 서버에 지금도 있는지 한 번 더 확인 (해시만 주고받는 기기 토큰 API)
            client = self._make_client(timeout=60)
            self._post(self._update_progress, 0, "서버에 아직 있는 사진인지 다시 확인하는 중…")
            uploaded_now, _ = client.check_hashes([f.sha256 for f in items],
                                                  batch_size=api_client.DEFAULT_BATCH_SIZE,
                                                  cancel=self.cancel_event.is_set)
            confirmed = set(uploaded_now)
            # 2) 파일마다 삭제 전 안전 검증(폴더 안·일반 파일·sha256 재계산 일치) → 삭제
            for i, item in enumerate(items):
                if self.cancel_event.is_set():
                    raise api_client.CancelledError()
                self._post(self._update_progress, 100.0 * i / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
                ok, reason = scanner.validate_before_delete(item, uploaded_hashes=confirmed, root=self.scan_root,
                                                            cancel=self.cancel_event.is_set)
                if not ok:
                    failures.append(f"{item.name}: {reason}")
                else:
                    try:
                        deleter.delete_file(item.path, permanent=permanent)
                        deleted_count += 1
                        removed_paths.add(str(item.path))
                        deleted_bytes += item.size or 0
                    except OSError as exc:
                        failures.append(f"{item.name}: {exc}")
                self._post(self._update_progress, 100.0 * (i + 1) / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
            self._post(self._delete_finished, deleted_count, deleted_bytes, failures, removed_paths, permanent)
        except api_client.CancelledError:
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + ["(사용자가 취소했습니다)"], removed_paths, permanent)
        except api_client.ApiError as exc:
            self._post(self._delete_finished, 0, 0,
                       [f"서버 확인에 실패해 아무것도 삭제하지 않았습니다: {exc}"], set(), permanent)
        except Exception as exc:   # noqa: BLE001
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + [f"{type(exc).__name__}: {exc}"], removed_paths, permanent)

    def _delete_finished(self, deleted_count, deleted_bytes, failures, removed_paths, permanent):
        """삭제 결과 반영 — 실제로 지운 파일은 메모리 목록 · 체크 집합 · Treeview · 스캔 캐시에서 모두 즉시 제거합니다.

        체크 집합은 절대 새 set 으로 바꾸지 않고 내용만 지웁니다(위젯 이벤트가 같은 객체를 봅니다).
        실패한 항목은 self.files 에 그대로 남아 목록에 보이고, 사유를 결과 대화상자에 나열합니다.
        """
        removed = [str(p) for p in (removed_paths or ()) if p]
        if removed:
            removed_keys = set()
            for path in removed:
                removed_keys |= path_match_keys(path)

            # 1) 메모리 목록 — 경로 표기 차이(Windows 대소문자·구분자)를 흡수해 비교
            self.files = [f for f in self.files if not (path_match_keys(f.path) & removed_keys)]
            self._by_path = {str(f.path): f for f in self.files}

            # 2) 체크 집합 (내용만 제거 — 재할당 금지)
            for checked in (self.upload_checked, self.delete_checked, self.deleted_checked):
                for iid in list(checked):
                    if path_match_keys(iid) & removed_keys:
                        checked.discard(iid)

            # 3) Treeview 행 — iid 표기가 조금 달라도 바로 지웁니다 (이어서 전체를 다시 그립니다)
            for tree, checked in ((self.upload_tree, self.upload_checked),
                                  (self.delete_tree, self.delete_checked),
                                  (self.deleted_tree, self.deleted_checked)):
                try:
                    children = list(tree.get_children())
                except tk.TclError:
                    children = []
                for iid in children:
                    if path_match_keys(iid) & removed_keys:
                        try:
                            tree.delete(iid)
                        except tk.TclError:
                            pass
                        checked.discard(iid)

            # 4) SQLite 스캔 캐시
            self._cache_remove_paths(removed)
            self._render_trees()
        status = "삭제 완료" if deleted_count else "삭제한 파일이 없습니다"
        if failures:
            status += f" · 실패 {len(failures):,}건 (목록에 남아 있음)"
        self._update_progress(100, status)
        self._set_busy(False)
        self._refresh_cache_info()
        action = "영구 삭제" if permanent else "휴지통으로 이동"
        if deleted_count:
            lines = [f"{deleted_count:,}개 파일을 {action}했습니다.", f"줄어든 공간: {fmt_size(deleted_bytes)}"]
            if not permanent:
                lines.append("(휴지통을 비우면 공간이 완전히 회수됩니다)")
            lines.append("삭제한 파일은 목록에서 바로 뺐습니다.")
        else:
            lines = ["삭제한 파일이 없습니다."]
        if failures:
            lines += ["", f"실패한 {len(failures):,}개는 목록에 그대로 남아 있습니다:"] + failures[:10] + (
                [f"… 외 {len(failures) - 10}건"] if len(failures) > 10 else [])
            messagebox.showwarning(APP_TITLE, "\n".join(lines), parent=self.root)
        else:
            messagebox.showinfo(APP_TITLE, "\n".join(lines), parent=self.root)

    # ------------------------------------------- 업로드 대상 로컬 삭제 (서버 백업 없음)
    def _delete_upload_selected(self):
        """`🗑 선택 파일 삭제` — '업로드 대상'(서버에 없는 사진) 탭에서 체크한 항목을 외장하드에서 지웁니다.

        서버에 백업이 없는 파일이므로 확인 대화상자에 아주 분명하게 경고합니다. 지우기 전에 서버 상태를
        다시 확인해 지금도 uploaded·deleted 어디에도 없는 항목만 지우고, 파일 sha256 도 다시 검사합니다.
        영구 삭제 옵션은 다른 탭들과 같은 self.permanent_var 를 공유합니다.
        """
        if self.busy:
            return
        items = [self._by_path.get(p) for p in sorted(self.upload_checked)]
        items = [f for f in items if f is not None and f.category == CATEGORY_UPLOAD]
        if not items:
            messagebox.showinfo(APP_TITLE, "로컬에서 지울 항목을 체크해 주세요. (서버에 없는 사진만 지울 수 있습니다)",
                                parent=self.root)
            return
        permanent = bool(self.permanent_var.get())
        total = sum(f.size or 0 for f in items)
        action = "영구 삭제" if permanent else "휴지통으로 이동"
        msg = ("⚠ 이 파일들은 서버에 백업이 없는 파일입니다!\n\n"
               f"선택한 {len(items):,}개 파일({fmt_size(total)})을 외장하드에서 {action}합니다.\n"
               "· 지우기 전에 서버 상태와 파일 sha256을 다시 확인합니다.\n"
               f"· 줄어드는 공간: {fmt_size(total)}\n")
        if permanent:
            msg += "\n⚠ 영구 삭제는 되돌릴 수 없습니다!"
        else:
            msg += "\n휴지통으로 옮기므로 Windows 휴지통에서 되돌릴 수 있습니다."
        if not messagebox.askyesno("삭제 확인 — 서버 백업 없음", msg, icon="warning", parent=self.root):
            return
        self._update_progress(0, f"{len(items):,}개 파일 ({fmt_size(total)}) 삭제를 시작합니다…")
        self._start_worker(self._delete_upload_worker, items, permanent, total)

    def _delete_upload_worker(self, items, permanent, total):
        deleted_count = 0
        deleted_bytes = 0
        removed_paths = set()
        failures = []
        try:
            # 1) 서버 상태 재확인 — 서버에 올라갔거나(uploaded) 정리함으로 간(deleted) 사진은 지우지 않습니다
            client = self._make_client(timeout=60)
            self._post(self._update_progress, 0, "서버에 아직 없는 사진인지 다시 확인하는 중…")
            uploaded_now, deleted_now = client.check_hashes([f.sha256 for f in items],
                                                             batch_size=api_client.DEFAULT_BATCH_SIZE,
                                                             cancel=self.cancel_event.is_set)
            # 2) 파일마다 삭제 전 안전 검증(폴더 안·일반 파일·sha256 재계산 일치) → 삭제
            for i, item in enumerate(items):
                if self.cancel_event.is_set():
                    raise api_client.CancelledError()
                self._post(self._update_progress, 100.0 * i / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
                ok, reason = scanner.validate_before_upload_cleanup(
                    item, uploaded_hashes=uploaded_now, deleted_hashes=deleted_now,
                    root=self.scan_root, cancel=self.cancel_event.is_set)
                if not ok:
                    failures.append(f"{item.name}: {reason}")
                else:
                    try:
                        deleter.delete_file(item.path, permanent=permanent)
                        deleted_count += 1
                        removed_paths.add(str(item.path))
                        deleted_bytes += item.size or 0
                    except OSError as exc:
                        failures.append(f"{item.name}: {exc}")
                self._post(self._update_progress, 100.0 * (i + 1) / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
            self._post(self._delete_finished, deleted_count, deleted_bytes, failures, removed_paths, permanent)
        except api_client.CancelledError:
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + ["(사용자가 취소했습니다)"], removed_paths, permanent)
        except api_client.ApiError as exc:
            self._post(self._delete_finished, 0, 0,
                       [f"서버 확인에 실패해 아무것도 삭제하지 않았습니다: {exc}"], set(), permanent)
        except Exception as exc:   # noqa: BLE001
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + [f"{type(exc).__name__}: {exc}"], removed_paths, permanent)

    # ------------------------------------------- 서버에서 지운 사진 로컬 정리
    def _delete_deleted_selected(self):
        """`🗑 선택 파일 삭제` — '서버에서 지운 사진' 탭에서 체크한 항목을 외장하드에서 지웁니다.

        서버 정리함(photo_trash)에 그대로 남아 있는 사진(sha256 일치 · 살아 있는 사본 없음)만 지우고,
        지우기 전에 서버 상태와 파일 sha256 을 다시 확인합니다. 영구 삭제 옵션은 '삭제 가능' 탭과 같은
        self.permanent_var 를 공유하며, 확인 대화상자에 휴지통으로 이동 / 영구 삭제 여부를 분명히 적습니다.
        """
        if self.busy:
            return
        items = [self._by_path.get(p) for p in sorted(self.deleted_checked)]
        items = [f for f in items if f is not None and f.category == CATEGORY_DELETED]
        if not items:
            messagebox.showinfo(APP_TITLE,
                                "로컬에서 지울 항목을 체크해 주세요. (서버에서 지운 사진은 기본 체크 해제입니다)",
                                parent=self.root)
            return
        permanent = bool(self.permanent_var.get())
        total = sum(f.size or 0 for f in items)
        action = "영구 삭제" if permanent else "휴지통으로 이동"
        msg = (f"선택한 {len(items):,}개 파일({fmt_size(total)})을 외장하드에서 {action}합니다.\n\n"
               "· 서버 정리함(photo_trash)에서 이미 지운 사진(sha256 일치)만 지웁니다.\n"
               "· 지우기 전에 서버 상태와 파일 sha256을 다시 확인합니다.\n"
               f"· 줄어드는 공간: {fmt_size(total)}\n")
        if permanent:
            msg += "\n⚠ 영구 삭제는 되돌릴 수 없습니다!"
        else:
            msg += "\n휴지통으로 옮기므로 Windows 휴지통에서 되돌릴 수 있습니다."
        if not messagebox.askyesno("삭제 확인", msg, icon="warning", parent=self.root):
            return
        self._update_progress(0, f"{len(items):,}개 파일 ({fmt_size(total)}) 삭제를 시작합니다…")
        self._start_worker(self._delete_deleted_worker, items, permanent, total)

    def _delete_deleted_worker(self, items, permanent, total):
        deleted_count = 0
        deleted_bytes = 0
        removed_paths = set()
        failures = []
        try:
            # 1) 서버 상태 재확인 — 정리함(photo_trash)에 그대로 있고 살아 있는 사본(uploaded)에는 없는 해시만 지웁니다
            client = self._make_client(timeout=60)
            self._post(self._update_progress, 0, "서버 정리함에 아직 있는 사진인지 다시 확인하는 중…")
            uploaded_now, deleted_now = client.check_hashes([f.sha256 for f in items],
                                                             batch_size=api_client.DEFAULT_BATCH_SIZE,
                                                             cancel=self.cancel_event.is_set)
            # 2) 파일마다 삭제 전 안전 검증(폴더 안·일반 파일·sha256 재계산 일치) → 삭제
            for i, item in enumerate(items):
                if self.cancel_event.is_set():
                    raise api_client.CancelledError()
                self._post(self._update_progress, 100.0 * i / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
                ok, reason = scanner.validate_before_deleted_cleanup(
                    item, deleted_hashes=deleted_now, uploaded_hashes=uploaded_now,
                    root=self.scan_root, cancel=self.cancel_event.is_set)
                if not ok:
                    failures.append(f"{item.name}: {reason}")
                else:
                    try:
                        deleter.delete_file(item.path, permanent=permanent)
                        deleted_count += 1
                        removed_paths.add(str(item.path))
                        deleted_bytes += item.size or 0
                    except OSError as exc:
                        failures.append(f"{item.name}: {exc}")
                self._post(self._update_progress, 100.0 * (i + 1) / max(1, len(items)),
                           f"삭제 중 {i + 1:,}/{len(items):,} · {item.name}")
            self._post(self._delete_finished, deleted_count, deleted_bytes, failures, removed_paths, permanent)
        except api_client.CancelledError:
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + ["(사용자가 취소했습니다)"], removed_paths, permanent)
        except api_client.ApiError as exc:
            self._post(self._delete_finished, 0, 0,
                       [f"서버 확인에 실패해 아무것도 삭제하지 않았습니다: {exc}"], set(), permanent)
        except Exception as exc:   # noqa: BLE001
            self._post(self._delete_finished, deleted_count, deleted_bytes,
                       failures + [f"{type(exc).__name__}: {exc}"], removed_paths, permanent)

    # ------------------------------------------------------------ 빈 폴더 정리
    def clean_empty_dirs(self):
        """`🧹 빈 폴더 정리` — 지금 고른 폴더 아래의 빈 디렉토리를 확인 후 bottom-up 으로 지웁니다.

        `Thumbs.db` · `desktop.ini` 만 들어 있는 폴더도 빈 폴더로 보고 함께 정리합니다(확인 창에 개수 표시).
        """
        if self.busy:
            return
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showwarning(APP_TITLE, "빈 폴더를 정리할 외장하드나 사진 폴더를 먼저 선택해 주세요.",
                                   parent=self.root)
            return
        try:
            scan = empty_dirs.scan_empty_dirs(folder)
        except Exception as exc:   # noqa: BLE001
            messagebox.showwarning(APP_TITLE, f"빈 폴더를 찾지 못했습니다: {type(exc).__name__}: {exc}",
                                   parent=self.root)
            return
        targets = scan.dirs
        if not targets:
            self.scan_status_var.set("빈 폴더가 없습니다.")
            messagebox.showinfo(APP_TITLE, "빈 폴더가 없습니다.", parent=self.root)
            return
        samples = targets[:empty_dirs.SAMPLE_LIMIT]
        lines = [f"'{folder}' 아래의 빈 폴더 {len(targets):,}개를 삭제할까요?",
                 "· 함께 지워질 메타데이터 파일: " + empty_dirs.format_metadata_counts(scan.thumbs_db, scan.desktop_ini),
                 ""]
        lines += [f"  · {path}" for path in samples]
        if len(targets) > len(samples):
            lines.append(f"  … 외 {len(targets) - len(samples):,}개")
        lines += ["",
                  "· Thumbs.db · desktop.ini 만 들어 있는 폴더도 빈 폴더로 보고 함께 지웁니다.",
                  "· 파일이 들어 있는 폴더와 맨 위 폴더(루트)는 지우지 않습니다.",
                  "· $RECYCLE.BIN · System Volume Information 같은 시스템 폴더는 건너뜁니다.",
                  "· 빈 폴더는 휴지통을 거치지 않고 바로 삭제됩니다."]
        if not messagebox.askyesno("빈 폴더 정리", "\n".join(lines), icon="question", parent=self.root):
            return
        result = empty_dirs.remove_empty_dirs(targets)
        removed, failed, failures = result
        summary = empty_dirs.format_summary(removed, failed,
                                            int(getattr(result, "thumbs_db", 0)),
                                            int(getattr(result, "desktop_ini", 0)))
        self.scan_status_var.set(summary)
        if failures:
            detail = [f"  · {path}: {reason}" for path, reason in failures[:10]]
            if len(failures) > 10:
                detail.append(f"  … 외 {len(failures) - 10:,}개")
            messagebox.showwarning(APP_TITLE, summary + "\n\n" + "지우지 못한 폴더:\n" + "\n".join(detail),
                                   parent=self.root)
        else:
            messagebox.showinfo(APP_TITLE, summary, parent=self.root)

    # ------------------------------------------------------------ 압축 일괄 해제
    def extract_archives(self):
        """`📦 압축 일괄 해제` — 고른 폴더 아래 모든 하위 폴더의 `.zip` 을 확인 후 안전하게 풀고,
        전량 정상 해제된 압축파일만 원본을 삭제(기본 휴지통 · 영구 삭제 체크 시에만 영구 삭제)합니다."""
        if self.busy:
            return
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showwarning(APP_TITLE, "압축을 풀 외장하드나 사진 폴더를 먼저 선택해 주세요.",
                                   parent=self.root)
            return
        try:
            scan = archive_extract.scan_archives(folder)
        except Exception as exc:   # noqa: BLE001
            messagebox.showwarning(APP_TITLE, f"압축파일을 찾지 못했습니다: {type(exc).__name__}: {exc}",
                                   parent=self.root)
            return
        if not scan.count:
            self.scan_status_var.set("압축파일이 없습니다.")
            messagebox.showinfo(APP_TITLE, "압축파일(.zip)이 없습니다.", parent=self.root)
            return
        permanent_var = getattr(self, "permanent_var", None)
        permanent = bool(permanent_var.get()) if permanent_var is not None else False
        message = archive_extract.format_confirm_message(folder, scan, permanent=permanent)
        if not messagebox.askyesno("압축 일괄 해제", message, icon="question", parent=self.root):
            return
        self._update_progress(
            0, f"압축파일 {scan.count:,}개 ({archive_extract.format_size(scan.total_size)}) 해제를 시작합니다…")
        self._start_worker(self._extract_archive_worker, list(scan.archives), permanent)

    def _extract_archive_worker(self, archives, permanent):
        def report_progress(index, total, path):
            self._post(self._update_progress, 100.0 * index / max(1, total),
                       f"압축 해제 중 {index + 1:,}/{total:,} · {Path(path).name}")
        try:
            result = archive_extract.extract_archives(archives, permanent=permanent,
                                                      progress=report_progress,
                                                      cancel=self.cancel_event.is_set)
            self._post(self._extract_archives_finished, result)
        except Exception as exc:   # noqa: BLE001
            self._post(self._work_failed, f"압축 해제 중 오류가 났습니다: {type(exc).__name__}: {exc}")

    def _extract_archives_finished(self, result):
        summary = archive_extract.format_batch_summary(result)
        self._update_progress(100, summary)
        self._set_busy(False)
        lines = [summary]
        if result.renamed_count:
            lines.append(f"(같은 이름의 파일이 있어 _1, _2 … 로 저장한 파일: {result.renamed_count:,}개)")
        if result.failed_count:
            lines += ["", "실패한 압축파일 (원본은 보존됩니다):",
                      archive_extract.format_failure_samples(result)]
            messagebox.showwarning(APP_TITLE, "\n".join(lines), parent=self.root)
        else:
            messagebox.showinfo(APP_TITLE, "\n".join(lines), parent=self.root)

    # ------------------------------------------------------------ 자동 업데이트
    def auto_check_update(self):
        """앱 시작 시 백그라운드로 최신 버전을 확인합니다 (실패는 조용히 무시)."""
        self._start_update_check(manual=False)

    def manual_check_update(self):
        """'🔄 업데이트 확인' 버튼 — 결과를 상태 라벨과 대화상자로 알려 줍니다."""
        self._start_update_check(manual=True)

    def _start_update_check(self, manual):
        if getattr(self, "_update_checking", False):
            if manual:
                self.update_status_var.set("업데이트 확인 중…")
            return
        self._update_checking = True
        self.update_status_var.set("업데이트 확인 중…" if manual else "")

        def work():
            try:
                result = updater.check_for_update(APP_VERSION)
            except Exception as exc:   # noqa: BLE001 — 확인 실패로 앱이 멈추지 않습니다
                result = updater.UpdateCheck(updater.STATUS_ERROR, APP_VERSION, None,
                                             f"{type(exc).__name__}: {exc}")
            self._post(self._update_check_done, result, manual)

        threading.Thread(target=work, daemon=True).start()

    def _update_check_done(self, result, manual=False):
        self._update_checking = False
        if result.status == updater.STATUS_UPDATE_AVAILABLE and result.release is not None:
            self.update_status_var.set(f"새 버전 v{result.release.version} 있음")
            if self.busy:
                if manual:
                    messagebox.showinfo(APP_TITLE,
                                        f"새 버전 v{result.release.version}이(가) 있습니다.\n"
                                        "진행 중인 작업이 끝난 뒤 '🔄 업데이트 확인'을 다시 눌러 주세요.",
                                        parent=self.root)
                return
            self._prompt_update(result.release)
        elif result.status == updater.STATUS_UP_TO_DATE:
            self.update_status_var.set("" if not manual else f"최신 버전 v{APP_VERSION}")
            if manual:
                messagebox.showinfo(APP_TITLE, f"현재 최신 버전입니다 (v{APP_VERSION}).", parent=self.root)
        else:
            self.update_status_var.set("" if not manual else "업데이트 확인 실패")
            if manual:
                messagebox.showwarning(APP_TITLE,
                                       f"업데이트를 확인하지 못했습니다.\n{result.error or '알 수 없는 오류'}",
                                       parent=self.root)

    def _prompt_update(self, release):
        notes = (release.notes or "").strip()
        if len(notes) > 500:
            notes = notes[:500] + "…"
        if not updater.is_frozen():
            messagebox.showinfo(
                APP_TITLE,
                f"새 버전 v{release.version}이(가) 있습니다 (현재 v{APP_VERSION}).\n\n"
                "소스 실행 중에는 자동 교체를 할 수 없습니다.\n"
                "빌드된 MyAgentUploader.exe 에서만 자동 업데이트가 적용됩니다.\n\n"
                f"릴리스 페이지: {release.page_url}", parent=self.root)
            return
        message = (f"새 버전 v{release.version}이(가) 있습니다. 지금 업데이트할까요?\n\n"
                   f"현재 버전: v{APP_VERSION} → 새 버전: v{release.version}")
        if release.size:
            message += f" ({fmt_size(release.size)})"
        if notes:
            message += f"\n\n[변경 내용]\n{notes}"
        message += "\n\n내려받은 뒤 앱을 닫고 새 버전으로 다시 시작합니다."
        if not messagebox.askyesno("업데이트", message, parent=self.root):
            return
        self._update_progress(0, f"v{release.version} 내려받는 중…")
        self._start_worker(self._update_worker, release)

    def _update_worker(self, release):
        try:
            def dl_progress(done, total):
                self._post(self._update_progress, 100.0 * done / max(1, total),
                           f"업데이트 내려받는 중… {fmt_size(done)}/{fmt_size(total)}")

            new_exe = updater.download_update(release, progress=dl_progress, cancel=self.cancel_event.is_set)
            bat = updater.write_update_script(new_exe, updater.current_executable(), pid=os.getpid())
            self._post(self._update_ready, release, new_exe, bat)
        except updater.UpdateCancelled:
            self._post(self._work_cancelled, "업데이트를 취소했습니다.")
        except Exception as exc:   # noqa: BLE001
            self._post(self._work_failed, f"업데이트에 실패했습니다: {exc}")

    def _update_ready(self, release, new_exe, bat_path):
        self._set_busy(False)
        self._update_progress(100, f"v{release.version} 내려받았습니다. 앱을 닫고 새 버전으로 다시 시작합니다.")
        messagebox.showinfo("업데이트",
                            f"새 버전 v{release.version}을(를) 내려받았습니다.\n"
                            "확인을 누르면 앱을 닫고 새 버전으로 다시 시작합니다.", parent=self.root)
        try:
            updater.launch_update_script(bat_path)
        except Exception as exc:   # noqa: BLE001
            messagebox.showwarning(APP_TITLE,
                                   f"업데이트 스크립트를 실행하지 못했습니다: {exc}\n\n내려받은 파일: {new_exe}",
                                   parent=self.root)
            return
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # --------------------------------------------------------------- 종료
    def _on_close(self):
        if self.busy:
            if not messagebox.askyesno(APP_TITLE, "작업이 진행 중입니다. 취소하고 종료할까요?", parent=self.root):
                return
            self.cancel_event.set()
        self.save_settings_from_ui(silent=True)
        self.root.destroy()


def enable_dpi_awareness():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:   # noqa: BLE001
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:   # noqa: BLE001
                pass


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    UploaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
