# -*- coding: utf-8 -*-
"""외장하드 파일 삭제 — 기본은 Windows 휴지통으로 이동(되돌릴 수 있음), 영구 삭제는 명시적으로 고를 때만.

Windows: ctypes 로 shell32.SHFileOperationW(FOF_ALLOWUNDO) 를 불러 휴지통으로 보냅니다 (외부 패키지 없음).
그 밖의 OS: send2trash 가 있으면 사용하고, 없으면 안전하게 오류를 냅니다.
"""

from __future__ import annotations

import os
from pathlib import Path

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400


def _windows_move_to_trash(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),          # FILEOP_FLAGS (WORD)
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    target = str(path.resolve())
    if "\0" in target:
        raise OSError("경로에 사용할 수 없는 문자가 있습니다")
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = target + "\0"     # 목록은 빈 문자열로 끝난다 (ctypes 가 마지막 null 을 더해 double-null)
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if result != 0 or op.fAnyOperationsAborted:
        raise OSError(f"휴지통으로 옮기지 못했습니다 (오류 코드 {result})")


def move_to_trash(path) -> None:
    """Windows 휴지통으로 이동합니다 (되돌릴 수 있음)."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise OSError(f"파일이 아닙니다: {path}")
    if os.name == "nt":
        _windows_move_to_trash(path)
        return
    try:
        from send2trash import send2trash
    except ImportError as exc:
        raise OSError("이 환경에서는 휴지통을 쓸 수 없습니다 (send2trash 없음). Windows 에서 실행하거나 영구 삭제를 선택하세요.") from exc
    send2trash(str(path))


def delete_permanently(path) -> None:
    """영구 삭제 (되돌릴 수 없음) — 사용자가 '영구 삭제'를 골랐을 때만 부릅니다."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise OSError(f"파일이 아닙니다: {path}")
    path.unlink()


def delete_file(path, *, permanent: bool = False) -> None:
    if permanent:
        delete_permanently(path)
    else:
        move_to_trash(path)
