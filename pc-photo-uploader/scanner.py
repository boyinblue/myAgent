# -*- coding: utf-8 -*-
"""외장하드 사진·동영상 재귀 스캔 → sha256 계산 → 서버 대조 결과로 3가지 분류 · 삭제 전 안전 검증.

GUI(tkinter)와 분리된 순수 로직입니다. 자동 삭제는 없습니다 —
삭제는 사용자가 목록에서 고르고 확인 대화상자를 거친 뒤, validate_before_delete() 를 통과한 파일만 합니다.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

# myAgent 사진 인덱서(tools/photo_index.py 의 DEFAULT_EXTENSIONS)와 같은 확장자
MEDIA_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".jfif", ".png", ".heic", ".heif", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".psd",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2",
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm",
})

# 사진이 아닌 시스템 폴더·휴지통
SKIP_DIRS = frozenset({
    "$RECYCLE.BIN", "System Volume Information", "lost+found",
    ".Trash-1000", ".Trashes", ".Trash", ".photo_trash", ".incoming",
})

CATEGORY_PENDING = "pending"
CATEGORY_UPLOAD = "upload"      # 서버에 없음 → 업로드 대상
CATEGORY_DELETE = "delete"      # 서버에 이미 있음(sha256 100% 일치) → 외장하드에서 삭제 가능
CATEGORY_DELETED = "deleted"    # 서버 정리함(photo_trash)에서 지운 사진 → 재업로드 금지
CATEGORY_ERROR = "error"

CHUNK_SIZE = 1 << 20


class CancelledError(Exception):
    """사용자가 스캔·해시 계산을 취소했습니다."""


@dataclass
class ScannedFile:
    path: Path
    size: int
    mtime: float
    extension: str
    root: Path | None = None
    sha256: str | None = None
    category: str = CATEGORY_PENDING
    error: str | None = None

    @property
    def name(self) -> str:
        return self.path.name

    def rel_path(self) -> str:
        """스캔 기준 폴더 기준 상대 경로(표시용, OS 기본 구분자)."""
        if self.root is None:
            return str(self.path)
        try:
            return str(self.path.relative_to(self.root))
        except ValueError:
            return str(self.path)


def is_media_file(path) -> bool:
    return Path(path).suffix.lower() in MEDIA_EXTENSIONS


def iter_media_files(folder, *, extensions=MEDIA_EXTENSIONS, skip_dirs=SKIP_DIRS, cancel=None):
    """folder 아래의 사진·동영상 파일을 재귀적으로 돌려줍니다 (심볼릭 링크 폴더는 따라가지 않음)."""
    root = Path(folder)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if cancel is not None and cancel():
            return
        # 숨김 폴더(점으로 시작)와 시스템·휴지통 폴더는 건너뜁니다
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue   # .DS_Store · AppleDouble(._IMG_...) 같은 숨김 파일
            path = Path(dirpath) / name
            if path.suffix.lower() in extensions:
                yield path


def scan_folder(folder, *, progress=None, cancel=None) -> list:
    """폴더를 재귀 스캔해 ScannedFile 목록을 만듭니다 (아직 sha256 없음)."""
    root = Path(folder)
    files = []
    for path in iter_media_files(root, cancel=cancel):
        if cancel is not None and cancel():
            raise CancelledError()
        try:
            st = path.stat()
        except OSError:
            continue   # 읽을 수 없는 파일은 건너뜁니다
        files.append(ScannedFile(path=path, size=st.st_size, mtime=st.st_mtime,
                                 extension=path.suffix.lower(), root=root))
        if progress is not None:
            progress(len(files), path)
    if cancel is not None and cancel():
        raise CancelledError()
    return files


def sha256_file(path, *, chunk_size: int = CHUNK_SIZE, cancel=None) -> str:
    """파일 내용의 SHA-256 (16진수 소문자)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if cancel is not None and cancel():
                raise CancelledError()
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def hash_files(files, *, progress=None, cancel=None) -> None:
    """ScannedFile 목록의 sha256 을 계산해 채웁니다. 읽지 못한 파일은 error 를 남기고 계속합니다."""
    total = len(files)
    for i, item in enumerate(files):
        if cancel is not None and cancel():
            raise CancelledError()
        try:
            item.sha256 = sha256_file(item.path, cancel=cancel)
            item.error = None
        except CancelledError:
            raise
        except OSError as exc:
            item.sha256 = None
            item.error = f"읽지 못함: {exc}"
        if progress is not None:
            progress(i + 1, total, item)


def classify_files(files, uploaded_hashes, deleted_hashes) -> None:
    """서버 대조 결과로 세 갈래로 나눕니다.

    deleted(photo_trash)가 먼저 — 서버에서 지운 사진은 photos 행이 남아 있어도 다시 올리지 않습니다.
    그다음 uploaded(서버에 있음) → 삭제 가능, 그 밖은 업로드 대상.
    """
    uploaded = set(uploaded_hashes or ())
    deleted = set(deleted_hashes or ())
    for item in files:
        if not item.sha256:
            item.category = CATEGORY_ERROR
            if not item.error:
                item.error = "sha256 을 계산하지 못했습니다"
            continue
        if item.sha256 in deleted:
            item.category = CATEGORY_DELETED
        elif item.sha256 in uploaded:
            item.category = CATEGORY_DELETE
        else:
            item.category = CATEGORY_UPLOAD


def split_by_category(files):
    """{'upload': [...], 'delete': [...], 'deleted': [...], 'error': [...]}"""
    out = {CATEGORY_UPLOAD: [], CATEGORY_DELETE: [], CATEGORY_DELETED: [], CATEGORY_ERROR: []}
    for item in files:
        out.setdefault(item.category, []).append(item)
    return out


def _validate_local_delete_target(item: ScannedFile, *, root=None, cancel=None) -> tuple:
    """삭제 직전 로컬 파일 안전 검사 → (ok, 사유) — 두 삭제 경로가 함께 씁니다.

    · 스캔한 폴더(root) 안의 일반 파일이어야 함 (심볼릭 링크·폴더 밖 경로 거부)
    · 지금 파일을 다시 읽어 sha256 을 계산했을 때 스캔 때와 같아야 함 (스캔 뒤 내용이 바뀐 파일 보호)
    """
    path = Path(item.path)
    base_value = root if root is not None else item.root
    if base_value is not None:
        try:
            path.resolve().relative_to(Path(base_value).resolve())
        except ValueError:
            return False, "스캔한 폴더 밖의 파일입니다"
        except OSError:
            return False, "경로를 확인하지 못했습니다"
    if path.is_symlink():
        return False, "심볼릭 링크입니다"
    if not path.is_file():
        return False, "파일이 없습니다"
    try:
        now_sha = sha256_file(path, cancel=cancel)
    except CancelledError:
        raise
    except OSError as exc:
        return False, f"다시 읽지 못했습니다: {exc}"
    if now_sha != item.sha256:
        return False, "파일 내용이 스캔 뒤 바뀌었습니다"
    return True, ""


def validate_before_delete(item: ScannedFile, *, uploaded_hashes, root=None, cancel=None) -> tuple:
    """삭제 직전 안전 검증 → (ok, 사유).

    · 분류가 '서버에 있음(delete)' 인 항목만
    · 서버가 방금 확인해 준 해시 목록(uploaded_hashes)에 있어야 함 — sha256 100% 일치
    · 스캔한 폴더(root) 안의 일반 파일이어야 함 (심볼릭 링크·폴더 밖 경로 거부)
    · 지금 파일을 다시 읽어 sha256 을 계산했을 때 스캔 때와 같아야 함 (스캔 뒤 내용이 바뀐 파일 보호)
    """
    if not isinstance(item, ScannedFile):
        return False, "알 수 없는 항목입니다"
    if item.category != CATEGORY_DELETE:
        return False, "서버에 같은 사진이 확인된 항목이 아닙니다"
    if not item.sha256:
        return False, "sha256 이 없습니다"
    if item.sha256 not in set(uploaded_hashes or ()):
        return False, "서버 확인 목록에 없는 사진입니다"
    return _validate_local_delete_target(item, root=root, cancel=cancel)


def validate_before_deleted_cleanup(item: ScannedFile, *, deleted_hashes, uploaded_hashes=(), root=None,
                                    cancel=None) -> tuple:
    """'서버에서 지운 사진'을 외장하드에서 정리하기 직전 안전 검증 → (ok, 사유).

    · 분류가 '서버에서 지운 사진(deleted)' 인 항목만
    · 서버가 방금 확인해 준 정리함 목록(deleted_hashes)에 아직 있어야 함 — sha256 100% 일치
    · 살아 있는 사본 목록(uploaded_hashes)에는 없어야 함 — 그 사이 복원·재업로드된 사진은 지우지 않음
    · 스캔한 폴더(root) 안의 일반 파일이어야 함 (심볼릭 링크·폴더 밖 경로 거부)
    · 지금 파일을 다시 읽어 sha256 을 계산했을 때 스캔 때와 같아야 함 (스캔 뒤 내용이 바뀐 파일 보호)
    """
    if not isinstance(item, ScannedFile):
        return False, "알 수 없는 항목입니다"
    if item.category != CATEGORY_DELETED:
        return False, "서버에서 지운 사진으로 분류된 항목이 아닙니다"
    if not item.sha256:
        return False, "sha256 이 없습니다"
    deleted = {str(h).strip().lower() for h in (deleted_hashes or ()) if h}
    uploaded = {str(h).strip().lower() for h in (uploaded_hashes or ()) if h}
    sha = str(item.sha256).strip().lower()
    if sha not in deleted:
        return False, "서버 정리함(photo_trash)에서 확인되지 않는 사진입니다"
    if sha in uploaded:
        return False, "서버에서 복원·재업로드되어 지금은 서버에 있습니다"
    return _validate_local_delete_target(item, root=root, cancel=cancel)


def validate_before_upload_cleanup(item: ScannedFile, *, uploaded_hashes=(), deleted_hashes=(), root=None,
                                   cancel=None) -> tuple:
    """'업로드 대상'(서버에 백업이 없는 사진)을 외장하드에서 지우기 직전 안전 검증 → (ok, 사유).

    · 분류가 '업로드 대상(upload)' 인 항목만
    · 서버가 방금 확인해 준 목록에서 uploaded(서버에 있음)·deleted(정리함) 어디에도 없어야 함
      — 그 사이 서버에 올라가거나 정리함으로 간 사진은 지우지 않음
    · 스캔한 폴더(root) 안의 일반 파일이어야 함 (심볼릭 링크·폴더 밖 경로 거부)
    · 지금 파일을 다시 읽어 sha256 을 계산했을 때 스캔 때와 같아야 함 (스캔 뒤 내용이 바뀐 파일 보호)
    """
    if not isinstance(item, ScannedFile):
        return False, "알 수 없는 항목입니다"
    if item.category != CATEGORY_UPLOAD:
        return False, "업로드 대상(서버에 없는 사진)으로 분류된 항목이 아닙니다"
    if not item.sha256:
        return False, "sha256 이 없습니다"
    uploaded = {str(h).strip().lower() for h in (uploaded_hashes or ()) if h}
    deleted = {str(h).strip().lower() for h in (deleted_hashes or ()) if h}
    sha = str(item.sha256).strip().lower()
    if sha in deleted:
        return False, "서버 정리함에서 지운 사진입니다"
    if sha in uploaded:
        return False, "이미 서버에 있습니다"
    return _validate_local_delete_target(item, root=root, cancel=cancel)
