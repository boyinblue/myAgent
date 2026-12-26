# -*- coding: utf-8 -*-
"""빈 폴더 정리 — 선택한 로컬(외장하드) 폴더 아래의 빈 디렉토리를 bottom-up 으로 찾아 제거합니다.

  · 파일이 하나도 없고 하위 폴더도 없거나, 하위 폴더가 모두 빈 폴더여서 함께 지워지면
    부모 폴더도 빈 폴더가 되어 함께 정리 대상이 됩니다(깊은 폴더 → 위 폴더 순서).
  · Windows 탐색기가 사진 폴더에 남기는 메타데이터 파일(`Thumbs.db` · `desktop.ini`, 대소문자 무시 ·
    파일명 정확 일치)만 들어 있는 폴더도 빈 폴더로 봅니다. 그 파일은 폴더를 지우기 전에 함께 지웁니다
    (read-only · hidden · system 속성이 있어도 지울 수 있게 쓰기 가능으로 바꾼 뒤 삭제).
  · 그 밖의 파일(다른 숨김 파일 `.nomedia` · 사용자 문서 · 사진 · 이름이 비슷한 다른 확장자 파일)이
    하나라도 있으면 절대 지우지 않습니다.
  · 루트 폴더 자체는 절대 지우지 않습니다 (루트 폴더 안의 Thumbs.db · desktop.ini 도 건드리지 않습니다).
  · `$RECYCLE.BIN` · `System Volume Information` · `.Spotlight-V100` · `.Trashes` 같은
    OS 시스템 폴더는 내려가지도, 지우지도 않습니다(그 폴더가 있는 부모도 비지 않은 것으로 봅니다).
  · 심볼릭 링크는 따라가지도, 지우지도 않습니다(내용이 있는 것으로 봅니다).
  · 실패(권한·사용 중 등)는 예외로 멈추지 않고 건수와 사유를 모아 돌려줍니다.

tkinter 와 분리된 순수 로직이라 단위 테스트에서 그대로 시험합니다.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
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

# 빈 폴더와 함께 지울 수 있는 Windows 메타데이터 파일 — 화면에 보여 줄 정식 이름.
# 비교는 소문자로 바꾼 파일명이 이 목록과 **정확히** 같을 때만 합니다 (확장자·접미사가 붙은
# 비슷한 이름, 다른 숨김 파일은 절대 허용하지 않습니다).
METADATA_FILE_LABELS = ("Thumbs.db", "desktop.ini")
_METADATA_KEYS = {label.lower(): label for label in METADATA_FILE_LABELS}

# 확인 대화상자에 보여 줄 샘플 최대 개수
SAMPLE_LIMIT = 20


def is_skipped_name(name) -> bool:
    """시스템 폴더 이름이면 True (대소문자 무시)."""
    return str(name).lower() in SKIP_DIR_NAMES


def metadata_file_label(name):
    """허용된 메타데이터 파일 이름이면 정식 이름(`Thumbs.db` / `desktop.ini`), 아니면 None.

    대소문자는 무시하지만(`THUMBS.DB` · `Desktop.INI` 허용) 파일명 전체가 정확히 같아야 합니다
    (`Thumbs.db.bak`, `desktop.ini.txt`, `.nomedia` 등은 None).
    """
    return _METADATA_KEYS.get(str(name).lower())


@dataclass
class EmptyDirScan:
    """빈 폴더 정리 대상과 그 안에서 함께 지워질 메타데이터 파일 개수."""

    dirs: list = field(default_factory=list)     # bottom-up 순서(깊은 폴더 먼저)
    thumbs_db: int = 0                            # 함께 지워질 Thumbs.db 개수 (대소문자 무시)
    desktop_ini: int = 0                          # 함께 지워질 desktop.ini 개수 (대소문자 무시)

    @property
    def metadata_total(self) -> int:
        return self.thumbs_db + self.desktop_ini


class RemovalStats(tuple):
    """`(성공 수, 실패 수, 실패 목록)` 3-원소 튜플 + 실제로 함께 지운 메타데이터 파일 개수.

    기존 호출부처럼 `removed, failed, failures = remove_empty_dirs(dirs)` 로 풀어 쓸 수 있고,
    추가로 `.thumbs_db` · `.desktop_ini` 속성에서 함께 지운 파일 개수를 읽을 수 있습니다.
    """

    def __new__(cls, removed, failed, failures, thumbs_db=0, desktop_ini=0):
        obj = super().__new__(cls, (removed, failed, failures))
        obj.thumbs_db = int(thumbs_db)
        obj.desktop_ini = int(desktop_ini)
        return obj

    removed = property(lambda self: self[0])
    failed = property(lambda self: self[1])
    failures = property(lambda self: self[2])


def scan_empty_dirs(root, *, skip_names=None) -> EmptyDirScan:
    """root 아래(루트 제외)에서 빈 폴더를 찾아 bottom-up 순서로 돌려주고,
    함께 지워질 `Thumbs.db` · `desktop.ini` 개수도 셉니다.

    `Thumbs.db` · `desktop.ini` 만 들어 있는 폴더도 빈 폴더로 봅니다. 카운트는 실제로 지울
    대상 폴더(루트 제외) 안의 메타데이터 파일만 셉니다.
    root 가 폴더가 아니거나 읽을 수 없으면 빈 결과를 돌려줍니다.
    """
    root = Path(root)
    skip = SKIP_DIR_NAMES if skip_names is None else {str(n).lower() for n in skip_names}
    result = EmptyDirScan()
    try:
        if not root.is_dir():
            return result
    except OSError:
        return result

    def visit(dirpath: Path):
        """dirpath 가 (빈 하위 폴더들을 함께 지우면) 빈 폴더가 되는지 → (비어 있음, thumbs_db, desktop_ini).

        비어 있는 자식 폴더는 이 안에서 바로 `result.dirs` 에 (자식 먼저 → 부모 나중) 추가합니다.
        """
        try:
            entries = list(os.scandir(dirpath))
        except OSError:
            return False, 0, 0      # 읽지 못하는 폴더는 손대지 않습니다 — 부모도 비지 않은 것으로 봅니다
        has_content = False         # 허용 메타데이터 외의 파일 · 심볼릭 링크 · 시스템 폴더 · 읽지 못한 항목
        children = []
        thumbs_db = desktop_ini = 0
        for entry in entries:
            try:
                if entry.is_symlink():
                    has_content = True
                elif entry.is_dir(follow_symlinks=False):
                    if str(entry.name).lower() in skip:
                        has_content = True      # 시스템 폴더는 남겨 두므로 부모도 비지 않습니다
                    else:
                        children.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and metadata_file_label(entry.name):
                    if metadata_file_label(entry.name) == "Thumbs.db":
                        thumbs_db += 1
                    else:
                        desktop_ini += 1
                else:
                    has_content = True
            except OSError:
                has_content = True
        all_children_empty = True
        for child in children:
            child_empty, child_thumbs, child_ini = visit(child)
            if child_empty:
                result.dirs.append(child)       # 자식을 먼저, 부모를 나중에 (bottom-up)
                result.thumbs_db += child_thumbs
                result.desktop_ini += child_ini
            else:
                all_children_empty = False
        if has_content or not all_children_empty:
            return False, 0, 0
        return True, thumbs_db, desktop_ini

    try:
        visit(root)                             # 루트는 found 에 들어가지 않습니다 → 루트 자체·루트의 파일은 지우지 않음
    except OSError:
        return EmptyDirScan()
    return result


def find_empty_dirs(root, *, skip_names=None) -> list:
    """root 아래(루트 제외)에서 빈 폴더를 찾아 **bottom-up 순서(깊은 폴더 먼저)** 로 돌려줍니다.

    `Thumbs.db` · `desktop.ini` 만 들어 있는 폴더도 빈 폴더로 봅니다.
    root 가 폴더가 아니거나 읽을 수 없으면 빈 목록을 돌려줍니다.
    """
    return scan_empty_dirs(root, skip_names=skip_names).dirs


def _force_writable(path: Path) -> None:
    """read-only 파일도 지울 수 있게 쓰기 가능(읽기+쓰기)으로 바꿉니다.

    Windows 의 `Thumbs.db` · `desktop.ini` 는 보통 hidden · system · read-only 속성이라
    그대로 `os.remove` 하면 PermissionError 가 납니다. 속성 변경이 실패해도 예외를 삼키고
    실제 삭제 시도에서 진짜 오류를 받습니다. (Windows 의 os.chmod 는 read-only 비트만 다룹니다)
    """
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _remove_metadata_files(dirpath: Path) -> tuple:
    """dirpath 안에 허용 메타데이터 파일만 있으면 그 파일들을 지웁니다 → (thumbs_db, desktop_ini).

    그 밖의 항목(파일 · 하위 폴더 · 심볼릭 링크)이 하나라도 있으면 아무것도 지우지 않고 (0, 0) 을
    돌려줍니다 — 뒤이은 `os.rmdir` 이 실패해 폴더와 내용이 그대로 남습니다.
    폴더가 이미 없으면 FileNotFoundError, 파일 삭제가 실패하면 OSError 를 그대로 올립니다.
    """
    entries = list(os.scandir(dirpath))
    metadata = []
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                return 0, 0
        except OSError:
            return 0, 0
        label = metadata_file_label(entry.name)
        if label is None:
            return 0, 0
        metadata.append((Path(entry.path), label))
    thumbs_db = desktop_ini = 0
    for file_path, label in metadata:
        _force_writable(file_path)
        try:
            os.remove(file_path)
        except FileNotFoundError:
            pass            # 그 사이 사라진 파일은 넘어가고 폴더 삭제를 계속합니다
        if label == "Thumbs.db":
            thumbs_db += 1
        else:
            desktop_ini += 1
    return thumbs_db, desktop_ini


def remove_empty_dirs(dirs) -> RemovalStats:
    """bottom-up 순서대로 허용 메타데이터 파일을 정리한 뒤 `os.rmdir()` 로 제거합니다.

    돌려주는 값은 `(성공 수, 실패 수, 실패 목록)` 튜플(RemovalStats)이며, 추가로 `.thumbs_db` ·
    `.desktop_ini` 에 실제로 함께 지운 메타데이터 파일 개수가 담깁니다.
    실패 목록 항목은 (경로, 사유) 입니다. 이미 사라진 폴더(FileNotFoundError)는 실패로 세지 않습니다.
    파일 삭제나 `os.rmdir` 이 실패하면 그 폴더는 건너뛰고 실패로 집계합니다(예외로 멈추지 않음).
    """
    removed = 0
    failures = []
    thumbs_db = desktop_ini = 0
    for item in dirs or ():
        path = Path(item)
        try:
            file_thumbs, file_ini = _remove_metadata_files(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append((path, str(exc)))
            continue
        thumbs_db += file_thumbs
        desktop_ini += file_ini
        try:
            os.rmdir(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append((path, str(exc)))
    return RemovalStats(removed, len(failures), failures, thumbs_db, desktop_ini)


def format_metadata_counts(thumbs_db: int, desktop_ini: int, *, skip_zero: bool = False) -> str:
    """`Thumbs.db 3개 · desktop.ini 1개` — 확인 대화상자 · 완료 문구에 쓰는 개수 문구."""
    parts = []
    for label, count in (("Thumbs.db", int(thumbs_db)), ("desktop.ini", int(desktop_ini))):
        if skip_zero and not count:
            continue
        parts.append(f"{label} {count:,}개")
    return " · ".join(parts)


def format_summary(removed: int, failed: int, thumbs_db: int = 0, desktop_ini: int = 0) -> str:
    """완료 문구 — `N개 빈 폴더 삭제 (실패 M개)` + 함께 지운 `Thumbs.db` · `desktop.ini` 개수.

    메타데이터 파일을 하나도 지우지 않았으면 예전처럼 `N개 빈 폴더 삭제 (실패 M개)` 만 표시합니다.
    """
    text = f"{int(removed):,}개 빈 폴더 삭제 (실패 {int(failed):,}개)"
    extra = format_metadata_counts(thumbs_db, desktop_ini, skip_zero=True)
    if extra:
        text += f" · {extra} 삭제"
    return text
