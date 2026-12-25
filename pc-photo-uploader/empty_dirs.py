# -*- coding: utf-8 -*-
"""빈 폴더 정리 — 선택한 로컬(외장하드) 폴더 아래의 빈 디렉토리를 bottom-up 으로 찾아 제거합니다.

  · 파일이 하나도 없고 하위 폴더도 없거나, 하위 폴더가 모두 빈 폴더여서 함께 지워지면
    부모 폴더도 빈 폴더가 되어 함께 정리 대상이 됩니다(깊은 폴더 → 위 폴더 순서).
  · 루트 폴더 자체는 절대 지우지 않습니다.
  · `$RECYCLE.BIN` · `System Volume Information` · `.Spotlight-V100` · `.Trashes` 같은
    OS 시스템 폴더는 내려가지도, 지우지도 않습니다(그 폴더가 있는 부모도 비지 않은 것으로 봅니다).
  · 심볼릭 링크는 따라가지도, 지우지도 않습니다(내용이 있는 것으로 봅니다).
  · 실패(권한·사용 중 등)는 예외로 멈추지 않고 건수와 사유를 모아 돌려줍니다.

tkinter 와 분리된 순수 로직이라 단위 테스트에서 그대로 시험합니다.
"""

from __future__ import annotations

import os
from pathlib import Path

from scanner import SKIP_DIRS as _SCANNER_SKIP_DIRS

# OS 시스템 폴더 — 대소문자 구분 없이 비교합니다 (Windows exFAT/NTFS · macOS · Linux)
SKIP_DIR_NAMES = frozenset(name.lower() for name in (
    set(_SCANNER_SKIP_DIRS) | {
        "$RECYCLE.BIN", "System Volume Information", "lost+found",
        ".Spotlight-V100", ".fseventsd", ".TemporaryItems", ".DocumentRevisions-V100",
        ".Trashes", ".Trash", ".Trash-1000",
    }
))

# 확인 대화상자에 보여 줄 샘플 최대 개수
SAMPLE_LIMIT = 20


def is_skipped_name(name) -> bool:
    """시스템 폴더 이름이면 True (대소문자 무시)."""
    return str(name).lower() in SKIP_DIR_NAMES


def find_empty_dirs(root, *, skip_names=None) -> list:
    """root 아래(루트 제외)에서 빈 폴더를 찾아 **bottom-up 순서(깊은 폴더 먼저)** 로 돌려줍니다.

    root 가 폴더가 아니거나 읽을 수 없으면 빈 목록을 돌려줍니다.
    """
    root = Path(root)
    skip = SKIP_DIR_NAMES if skip_names is None else {str(n).lower() for n in skip_names}
    try:
        if not root.is_dir():
            return []
    except OSError:
        return []
    found = []

    def visit(dirpath: Path) -> bool:
        """dirpath 가 (빈 하위 폴더들을 함께 지우면) 빈 폴더가 되는지."""
        try:
            entries = list(os.scandir(dirpath))
        except OSError:
            return False        # 읽지 못하는 폴더는 손대지 않습니다 — 부모도 비지 않은 것으로 봅니다
        has_content = False     # 파일 · 심볼릭 링크 · 시스템 폴더 · 읽지 못한 항목
        children = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    has_content = True
                elif entry.is_dir(follow_symlinks=False):
                    if str(entry.name).lower() in skip:
                        has_content = True      # 시스템 폴더는 남겨 두므로 부모도 비지 않습니다
                    else:
                        children.append(Path(entry.path))
                else:
                    has_content = True
            except OSError:
                has_content = True
        all_children_empty = True
        for child in children:
            if visit(child):
                found.append(child)             # 자식을 먼저, 부모를 나중에 (bottom-up)
            else:
                all_children_empty = False
        return (not has_content) and all_children_empty

    try:
        visit(root)                             # 루트는 found 에 들어가지 않습니다 → 루트 자체는 지우지 않음
    except OSError:
        return []
    return found


def remove_empty_dirs(dirs) -> tuple:
    """bottom-up 순서대로 `os.rmdir()` 로 제거합니다 → (성공 수, 실패 수, 실패 목록).

    실패 목록 항목은 (경로, 사유) 입니다. 이미 사라진 폴더(FileNotFoundError)는 실패로 세지 않습니다.
    """
    removed = 0
    failures = []
    for item in dirs or ():
        path = Path(item)
        try:
            os.rmdir(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append((path, str(exc)))
    return removed, len(failures), failures


def format_summary(removed: int, failed: int) -> str:
    """완료 문구 — `N개 빈 폴더 삭제 (실패 M개)`."""
    return f"{int(removed):,}개 빈 폴더 삭제 (실패 {int(failed):,}개)"
