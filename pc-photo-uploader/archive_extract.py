# -*- coding: utf-8 -*-
"""압축 일괄 해제 — 선택한 폴더 아래 모든 하위 폴더의 `.zip` 을 찾아 안전하게 풀고,
   전량 정상 해제된 압축파일만 원본을 삭제(기본 휴지통)합니다.

  · 대상: root 폴더(와 하위 디렉토리)의 `.zip` 파일 — 확장자 대소문자 무시.
    심볼릭 링크(파일 · 폴더)와 `$RECYCLE.BIN` · `System Volume Information` 같은 OS 시스템 폴더는 제외합니다.
  · Zip Slip(경로 탈출) 차단: 엔트리 이름이 절대 경로 · 드라이브 경로 · `..` 를 통해 목적 폴더 바깥으로
    나가면(또는 목적 폴더 안의 심볼릭 링크를 따라 밖으로 나가면) 그 압축파일은 실패 처리하고 원본을 지우지 않습니다.
  · 한글 파일명: UTF-8 플래그(0x800)가 없는 엔트리는 zipfile 이 cp437 로 읽어 온 바이트를 되돌려
    cp949 로 다시 해석해 봅니다(Windows 에서 만든 한글 zip 이름 깨짐 방지). cp949 로 해석되지 않으면 그대로 둡니다.
  · 해제 폴더 규칙: zip 안의 모든 파일이 하나의 최상위 폴더 안에 있으면 zip 과 같은 부모 폴더에 풀고,
    여러 파일이 흩어져 있으면 `<zip_stem>/` 폴더를 만들어 풉니다.
  · 이름 충돌: 이미 있는 파일은 덮어쓰지 않고 `이름_1.확장자`, `이름_2.확장자` … 로 피합니다.
    폴더 자리에 같은 이름의 파일이 있으면 실패로 처리합니다.
  · 원본 삭제 조건: 암호 필요 · 손상(BadZipFile · CRC 오류) · Zip Slip · 디스크 오류 · 취소 등으로
    단 하나의 엔트리라도 실패하면 원본 `.zip` 을 절대 삭제하지 않습니다. 실패한 시도에서 새로 만든 파일·폴더는
    되돌립니다(rollback). 전량 정상 해제된 뒤에만 원본을 옮깁니다 — 기본은 휴지통(`permanent=False`),
    영구 삭제는 `permanent=True` 를 명시했을 때만.
  · 취소(cancel) 는 다음 엔트리/청크로 넘어가기 전에 확인하며, 취소된 압축파일은 되돌리고 원본을 보존합니다.

tkinter 와 분리된 순수 로직이라 단위 테스트에서 그대로 시험합니다.
"""

from __future__ import annotations

import os
import re
import stat
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import deleter
from empty_dirs import SKIP_DIR_NAMES

#: 확인 대화상자에 보여 줄 샘플 최대 개수
SAMPLE_LIMIT = 20
#: 해제 중 읽고 쓰는 청크 크기 (취소 · 진행 확인 주기)
CHUNK_SIZE = 1 << 20

UTF8_FLAG = 0x800          # 일반 목적 플래그 비트 11 — 파일명이 UTF-8
ENCRYPTED_FLAG = 0x1       # 일반 목적 플래그 비트 0 — 암호화(비밀번호) 필요

_ARCHIVE_SUFFIX = ".zip"
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# Windows 예약 장치 이름 — 이런 이름의 파일을 열려고 하면 콘솔 장치 등에 붙을 수 있어 거부합니다.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class _ArchiveError(Exception):
    """이 압축파일 하나를 실패 처리할 사유 (원본은 삭제하지 않음)."""


class _ExtractionCancelled(Exception):
    """사용자가 작업을 취소했습니다."""


# ------------------------------------------------------------------ 공개 타입
@dataclass
class ZipArchive:
    """일괄 해제 대상 `.zip` 하나."""

    path: Path
    size: int = 0


@dataclass
class ArchiveScan:
    """`scan_archives()` 결과 — 찾은 `.zip` 목록과 총 용량."""

    archives: list = field(default_factory=list)
    total_size: int = 0

    @property
    def count(self) -> int:
        return len(self.archives)

    @property
    def paths(self) -> list:
        return [item.path for item in self.archives]


@dataclass
class ExtractResult:
    """압축파일 하나의 해제·삭제 결과."""

    archive: Path
    destination: Path | None = None
    extracted: bool = False        # 모든 엔트리를 정상 해제했는지
    deleted: bool = False          # 원본 .zip 을 실제로 삭제(휴지통 이동 포함)했는지
    error: str | None = None       # 실패 사유 (해제 실패 · 원본 삭제 실패 · 취소)
    entries: int = 0               # 해제한 파일 엔트리 수
    renamed: int = 0               # 이름 충돌을 피해 _1, _2 … 로 저장한 파일 수
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.extracted and self.deleted and not self.error


@dataclass
class BatchResult:
    """`extract_archives()` 결과 — 압축파일별 결과 모음."""

    results: list = field(default_factory=list)
    total: int = 0
    cancelled: bool = False

    @property
    def extracted_count(self) -> int:
        return sum(1 for r in self.results if r.extracted)

    @property
    def deleted_count(self) -> int:
        return sum(1 for r in self.results if r.deleted)

    @property
    def failed(self) -> list:
        return [r for r in self.results if r.error]

    @property
    def failed_count(self) -> int:
        return len(self.failed)

    @property
    def failures(self) -> list:
        """`(압축파일 경로, 사유)` 목록."""
        return [(r.archive, r.error) for r in self.failed]

    @property
    def renamed_count(self) -> int:
        return sum(r.renamed for r in self.results)


# ------------------------------------------------------------------ 형식 도우미
def format_size(num) -> str:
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


def is_archive_name(name) -> bool:
    """`.zip` 인지 (대소문자 무시)."""
    return str(name).lower().endswith(_ARCHIVE_SUFFIX)


def _is_link(path: Path) -> bool:
    """심볼릭 링크(Windows 정션 포함)인지."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


# ------------------------------------------------------------------ 탐색
def scan_archives(root, *, skip_names=None, cancel=None) -> ArchiveScan:
    """root 와 그 하위 디렉토리의 `.zip` 을 재귀 탐색합니다.

    심볼릭 링크(파일 · 폴더)와 `$RECYCLE.BIN` · `System Volume Information` 같은 시스템 폴더는 제외합니다.
    확장자 대소문자 무시(`.ZIP` · `.Zip` 포함). root 가 폴더가 아니면 빈 결과.
    """
    root = Path(root)
    result = ArchiveScan()
    skip = SKIP_DIR_NAMES if skip_names is None else {str(n).lower() for n in skip_names}
    try:
        if not root.is_dir():
            return result
    except OSError:
        return result
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if cancel is not None and cancel():
            break
        current = Path(dirpath)
        kept = []
        for name in sorted(dirnames):
            if str(name).lower() in skip:
                continue
            path = current / name
            try:
                if _is_link(path):
                    continue
            except OSError:
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if not is_archive_name(name):
                continue
            path = current / name
            try:
                if _is_link(path):
                    continue
                st = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            size = int(st.st_size)
            result.archives.append(ZipArchive(path=path, size=size))
            result.total_size += size
    return result


# ------------------------------------------------------------------ 엔트리 이름
def decode_entry_name(info) -> str:
    """zip 엔트리(`ZipInfo`)의 파일명을 돌려줍니다.

    UTF-8 플래그(0x800)가 있으면 zipfile 이 이미 UTF-8 로 디코딩한 이름을 그대로 씁니다.
    플래그가 없으면 zipfile 은 cp437 로 읽으므로, 원래 바이트를 되돌려(cp437 인코딩) cp949 로 다시
    해석해 봅니다 — Windows 에서 만든 한글 zip 파일명 깨짐 방지. cp949 로 해석되지 않으면 원래 이름을 씁니다.
    """
    name = info.filename
    if info.flag_bits & UTF8_FLAG:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    try:
        return raw.decode("cp949")
    except UnicodeDecodeError:
        return name


def _normalized_entry_name(name: str) -> str:
    return str(name).replace("\\", "/")


def _entry_is_unsafe(name: str) -> bool:
    """Zip Slip 위험 이름 — 절대 경로 · 드라이브 경로 · NUL · `..` 구성요소.

    Windows 에서는 추가로 콜론(대체 데이터 스트림 `file:stream`)과 예약 장치 이름(CON · NUL · COM1 …)도 거부합니다.
    """
    normalized = _normalized_entry_name(name)
    if not normalized:
        return False
    if normalized.startswith("/"):
        return True
    if _DRIVE_RE.match(normalized):
        return True
    if "\x00" in normalized:
        return True
    parts = normalized.split("/")
    if any(part == ".." for part in parts):
        return True
    if os.name == "nt":
        for part in parts:
            if not part:
                continue
            if ":" in part:
                return True
            if part.split(".")[0].strip().upper() in _WINDOWS_RESERVED_NAMES:
                return True
    return False


def _split_entry_parts(name: str) -> list:
    return [part for part in _normalized_entry_name(name).split("/") if part not in ("", ".")]


@dataclass
class _Entry:
    info: zipfile.ZipInfo
    name: str
    parts: list
    is_dir: bool


def _collect_entries(zf) -> tuple:
    """엔트리를 검사해 (엔트리 목록, 파일 엔트리 경로 구성요소 목록) 을 돌려줍니다.

    암호화 플래그 · Zip Slip 위험 이름이 하나라도 있으면 `_ArchiveError` 를 올립니다(아무것도 풀지 않음).
    """
    entries = []
    file_parts = []
    for info in zf.infolist():
        name = decode_entry_name(info)
        if info.flag_bits & ENCRYPTED_FLAG:
            raise _ArchiveError(f"암호가 걸린 압축파일입니다 (비밀번호 필요): {name}")
        if _entry_is_unsafe(name):
            raise _ArchiveError(f"경로 탈출(Zip Slip) 차단: {name}")
        parts = _split_entry_parts(name)
        if not parts:
            continue
        is_dir = info.is_dir() or _normalized_entry_name(name).endswith("/")
        entries.append(_Entry(info=info, name=name, parts=parts, is_dir=is_dir))
        if not is_dir:
            file_parts.append(parts)
    return entries, file_parts


def choose_destination(zip_path, file_parts) -> Path:
    """해제 폴더 규칙.

    zip 안의 모든 파일이 하나의 최상위 폴더 안에 있으면 zip 과 같은 부모 폴더에 풀고,
    여러 파일이 흩어져 있거나 최상위에 파일이 있으면 `<zip_stem>/` 폴더를 만들어 풉니다.
    """
    zip_path = Path(zip_path)
    parts_list = [list(parts) for parts in file_parts or ()]
    if not parts_list:
        return zip_path.parent
    top = {parts[0] for parts in parts_list}
    all_nested = all(len(parts) >= 2 for parts in parts_list)
    if len(top) == 1 and all_nested:
        return zip_path.parent
    return zip_path.parent / zip_path.stem


# ------------------------------------------------------------------ 안전 해제
def _is_within(path: Path, root: Path) -> bool:
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False


def unique_path(target: Path) -> Path:
    """이미 같은 이름이 있으면 덮어쓰지 않고 `이름_1.확장자`, `이름_2.확장자` … 로 피합니다."""
    target = Path(target)
    if not os.path.lexists(target):
        return target
    stem, suffix = target.stem, target.suffix
    parent = target.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


def _prepare_root(zip_path: Path, destination: Path, created_dirs: list) -> Path:
    """해제 기준 폴더(root)를 확인·생성하고 실제 경로(resolve)를 돌려줍니다."""
    parent = zip_path.parent
    if destination == parent:
        try:
            if not parent.is_dir():
                raise _ArchiveError(f"압축파일이 있는 폴더를 찾을 수 없습니다: {parent}")
            return parent.resolve()
        except OSError as exc:
            raise _ArchiveError(f"목적 폴더를 확인하지 못했습니다: {exc}") from exc
    try:
        if os.path.lexists(destination):
            if _is_link(destination):
                raise _ArchiveError(f"목적 폴더가 심볼릭 링크입니다: {destination.name}")
            if not destination.is_dir():
                raise _ArchiveError(f"목적 폴더를 만들지 못했습니다 (같은 이름의 파일이 있음): {destination.name}")
            return destination.resolve()
        os.mkdir(destination)
    except _ArchiveError:
        raise
    except OSError as exc:
        raise _ArchiveError(f"목적 폴더를 만들지 못했습니다: {destination.name}: {exc}") from exc
    created_dirs.append(destination)
    return destination.resolve()


def _ensure_dir(root: Path, parts, created_dirs: list) -> Path:
    """root 안에 parts 경로의 폴더들을 만들고 마지막 폴더 경로를 돌려줍니다.

    경로 중간에 root 바깥을 가리키는 심볼릭 링크가 있으면 Zip Slip 으로 실패,
    폴더 자리에 같은 이름의 파일이 있으면 이름 충돌로 실패합니다.
    """
    cur = root
    for part in parts:
        nxt = cur / part
        try:
            is_link = _is_link(nxt)
        except OSError as exc:
            raise _ArchiveError(f"폴더를 확인하지 못했습니다: {part}: {exc}") from exc
        if is_link:
            try:
                resolved = nxt.resolve()
            except (OSError, RuntimeError) as exc:
                raise _ArchiveError(f"경로 탈출(Zip Slip) 차단: {'/'.join(parts)} ({exc})") from exc
            if not _is_within(resolved, root):
                raise _ArchiveError(f"경로 탈출(Zip Slip) 차단: {'/'.join(parts)}")
            try:
                is_dir = nxt.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                raise _ArchiveError(f"폴더를 만들지 못했습니다 (링크가 폴더가 아님): {part}")
            cur = nxt
            continue
        try:
            exists = nxt.exists()
        except OSError:
            exists = False
        if exists:
            if not nxt.is_dir():
                raise _ArchiveError(f"이름 충돌: 폴더 자리에 파일이 있습니다: {'/'.join(parts)}")
            cur = nxt
            continue
        try:
            os.mkdir(nxt)
        except FileExistsError:
            if nxt.is_dir():
                cur = nxt
                continue
            raise _ArchiveError(f"이름 충돌: 폴더 자리에 파일이 있습니다: {'/'.join(parts)}")
        except OSError as exc:
            raise _ArchiveError(f"폴더를 만들지 못했습니다: {'/'.join(parts)}: {exc}") from exc
        created_dirs.append(nxt)
        cur = nxt
    return cur


def _apply_mtime(path: Path, info: zipfile.ZipInfo) -> None:
    """zip 엔트리에 기록된 수정 시각을 파일에 반영합니다 (실패는 조용히 무시)."""
    try:
        ts = time.mktime(datetime(*info.date_time).timetuple())
        os.utime(path, (ts, ts))
    except (OSError, OverflowError, ValueError, TypeError):
        pass


def _write_entry(zf, entry: _Entry, parent: Path, created_files: list, cancel) -> tuple:
    """엔트리 하나를 `parent` 아래에 씁니다 → (저장된 경로, 이름을 바꿨는지)."""
    base_target = parent / entry.parts[-1]
    out = None
    target = None
    for _ in range(1000):
        candidate = unique_path(base_target)
        try:
            out = open(candidate, "xb")       # 있으면 실패 — 절대 덮어쓰지 않음
        except FileExistsError:
            continue
        target = candidate
        break
    if out is None or target is None:
        raise _ArchiveError(f"안전한 새 이름을 찾지 못했습니다: {base_target.name}")
    renamed = target.name != base_target.name
    try:
        created_files.append(target)
        with out, zf.open(entry.info) as src:
            while True:
                if cancel is not None and cancel():
                    raise _ExtractionCancelled()
                chunk = src.read(CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
    except _ExtractionCancelled:
        raise
    except _ArchiveError:
        raise
    except Exception as exc:   # noqa: BLE001 — BadZipFile(CRC) · RuntimeError(암호) · OSError …
        raise _ArchiveError(_describe_error(exc, entry.name)) from exc
    _apply_mtime(target, entry.info)
    return target, renamed


def _rollback(created_files: list, created_dirs: list) -> None:
    """실패·취소한 시도에서 새로 만든 파일과 폴더를 되돌립니다 (원래 있던 것은 건드리지 않음)."""
    for path in reversed(created_files):
        try:
            if os.path.lexists(path):
                os.remove(path)
        except OSError:
            pass
    for path in reversed(created_dirs):
        try:
            os.rmdir(path)
        except OSError:
            pass


def _describe_error(exc, entry_name: str = "") -> str:
    where = f" — {entry_name}" if entry_name else ""
    if isinstance(exc, zipfile.BadZipFile):
        return f"손상된 압축파일입니다{where} (BadZipFile: {exc})"
    if isinstance(exc, RuntimeError):
        text = str(exc).lower()
        if "encrypted" in text or "password" in text:
            return f"암호가 걸린 압축파일입니다{where} (비밀번호 필요)"
        return f"압축 해제 오류{where}: {exc}"
    if isinstance(exc, NotImplementedError):
        return f"지원하지 않는 압축 방식입니다{where}: {exc}"
    if isinstance(exc, (EOFError, zlib.error)):
        return f"손상된 압축파일입니다{where} ({type(exc).__name__}: {exc})"
    if isinstance(exc, zipfile.LargeZipFile):
        return f"지원하지 않는 zip 형식입니다{where} (LargeZipFile: {exc})"
    if isinstance(exc, OSError):
        return f"디스크 오류{where}: {exc}"
    if isinstance(exc, ValueError):
        return f"잘못된 압축 엔트리입니다{where} ({type(exc).__name__}: {exc})"
    return f"{type(exc).__name__}{where}: {exc}"


def extract_zip(zip_path, *, permanent: bool = False, cancel=None) -> ExtractResult:
    """`.zip` 하나를 안전하게 해제하고, 전량 정상 해제된 경우에만 원본을 삭제합니다.

    · 기본(permanent=False)은 휴지통으로 이동(`deleter.delete_file`), permanent=True 일 때만 영구 삭제.
    · 어느 엔트리든 실패 · 취소되면 이번 시도에서 새로 만든 파일·폴더를 되돌리고 원본 `.zip` 을 보존합니다.
    · 해제는 성공했는데 원본 삭제가 실패하면 extracted=True · deleted=False · error="해제는 됐지만 …".
    """
    zip_path = Path(zip_path)
    result = ExtractResult(archive=zip_path)
    created_files: list = []
    created_dirs: list = []
    current_name = ""
    try:
        try:
            zf = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile as exc:
            result.error = f"손상된 압축파일입니다 (BadZipFile: {exc})"
            return result
        except (OSError, EOFError, zipfile.LargeZipFile) as exc:
            result.error = f"압축파일을 열지 못했습니다: {type(exc).__name__}: {exc}"
            return result

        with zf:
            entries, file_parts = _collect_entries(zf)
            destination = choose_destination(zip_path, file_parts)
            result.destination = destination
            root = _prepare_root(zip_path, destination, created_dirs)
            file_count = 0
            renamed = 0
            for entry in entries:
                if cancel is not None and cancel():
                    raise _ExtractionCancelled()
                current_name = entry.name
                if entry.is_dir:
                    _ensure_dir(root, entry.parts, created_dirs)
                    continue
                parent = _ensure_dir(root, entry.parts[:-1], created_dirs)
                _target, was_renamed = _write_entry(zf, entry, parent, created_files, cancel)
                file_count += 1
                if was_renamed:
                    renamed += 1
            result.extracted = True
            result.entries = file_count
            result.renamed = renamed
    except _ExtractionCancelled:
        _rollback(created_files, created_dirs)
        return ExtractResult(archive=zip_path, destination=result.destination,
                             error="사용자가 취소했습니다", cancelled=True)
    except _ArchiveError as exc:
        _rollback(created_files, created_dirs)
        return ExtractResult(archive=zip_path, destination=result.destination, error=str(exc))
    except Exception as exc:   # noqa: BLE001
        _rollback(created_files, created_dirs)
        return ExtractResult(archive=zip_path, destination=result.destination,
                             error=_describe_error(exc, current_name))

    # 전량 정상 해제된 뒤에만 원본 .zip 삭제 (기본: 휴지통)
    try:
        deleter.delete_file(zip_path, permanent=permanent)
        result.deleted = True
    except Exception as exc:   # noqa: BLE001 — 삭제 실패는 안내하고 원본을 남깁니다
        result.error = f"해제는 됐지만 원본 삭제에 실패했습니다: {exc}"
    return result


def extract_archives(archives, *, permanent: bool = False, progress=None, cancel=None) -> BatchResult:
    """여러 `.zip` 을 차례로 안전하게 해제합니다.

    archives 는 `ZipArchive` 목록 또는 경로 목록. `progress(index, total, path)` 는 각 압축파일을
    시작하기 전에 부릅니다. cancel() 이 True 면 남은 압축파일을 처리하지 않고 멈춥니다.
    """
    items = list(archives or ())
    batch = BatchResult(total=len(items))
    for index, item in enumerate(items):
        if cancel is not None and cancel():
            batch.cancelled = True
            break
        path = item.path if isinstance(item, ZipArchive) else Path(item)
        if progress is not None:
            try:
                progress(index, len(items), path)
            except Exception:   # noqa: BLE001 — 화면 갱신 콜백 오류로 해제를 멈추지 않습니다
                pass
        result = extract_zip(path, permanent=permanent, cancel=cancel)
        batch.results.append(result)
        if result.cancelled:
            batch.cancelled = True
            break
    return batch


# ------------------------------------------------------------------ 문구
def format_confirm_message(folder, scan: ArchiveScan, *, permanent: bool = False) -> str:
    """확인 대화상자 문구 — 압축파일 수 · 총 용량 · 샘플 경로 · 안전 안내."""
    lines = [f"'{folder}' 아래에서 압축파일(.zip) {scan.count:,}개 (총 {format_size(scan.total_size)})를 찾았습니다.",
             "· 해제에 성공한 압축파일만 삭제합니다.",
             ""]
    samples = scan.archives[:SAMPLE_LIMIT]
    for item in samples:
        lines.append(f"  · {item.path} ({format_size(item.size)})")
    if scan.count > len(samples):
        lines.append(f"  … 외 {scan.count - len(samples):,}개")
    lines += ["",
              "· 압축 안의 모든 파일이 하나의 최상위 폴더에 들어 있으면 그 폴더를 .zip 과 같은 위치에 풀고, "
              "여러 파일이 흩어져 있으면 '<zip 이름>/' 폴더를 만들어 풉니다.",
              "· 이미 있는 파일은 덮어쓰지 않고 이름 뒤에 _1, _2 … 를 붙여 저장합니다.",
              "· 암호 필요 · 손상 · 경로 탈출(Zip Slip) · 디스크 오류로 하나라도 실패하면 원본 .zip 을 삭제하지 않습니다."]
    if permanent:
        lines.append("· 원본 .zip 은 ⚠ 영구 삭제합니다 (휴지통 거치지 않음 — 되돌릴 수 없음).")
    else:
        lines.append("· 원본 .zip 은 Windows 휴지통으로 이동합니다 (되돌릴 수 있음).")
    return "\n".join(lines)


def format_batch_summary(batch: BatchResult) -> str:
    """완료 요약 — `해제 성공 N개 · 삭제 N개 · 실패 M개` (+ 취소 표시)."""
    text = (f"해제 성공 {batch.extracted_count:,}개 · 삭제 {batch.deleted_count:,}개 · "
            f"실패 {batch.failed_count:,}개")
    if batch.cancelled:
        text += " (사용자가 취소함)"
    return text


def format_failure_samples(batch: BatchResult, limit: int = 10) -> str:
    """실패한 압축파일 파일명 · 사유 샘플 (최대 limit 개 + 나머지 개수)."""
    lines = [f"  · {Path(path).name}: {reason}" for path, reason in batch.failures[:limit]]
    if batch.failed_count > limit:
        lines.append(f"  … 외 {batch.failed_count - limit:,}개")
    return "\n".join(lines)
