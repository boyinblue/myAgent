# -*- coding: utf-8 -*-
"""로컬 스캔 캐시 (SQLite) — `path + size + mtime` 으로 파일별 sha256 · 마지막 분류/서버 상태를 기억합니다.

기본 위치: Windows `%APPDATA%\\MyAgentUploader\\scan_cache.db`
           그 밖의 OS `~/.config/myagent-uploader/scan_cache.db` (또는 `$XDG_CONFIG_HOME` 아래)

  · 앱을 다시 켜면 직전 스캔 폴더의 캐시된 목록을 바로 복원합니다(복원된 항목 수 · 마지막 스캔 시각 표시).
  · 다시 스캔하면 path + size + mtime 이 그대로인 파일은 sha256 을 다시 계산하지 않고 캐시를 재사용합니다.
  · 삭제·이동된 파일(현재 스캔에 없는 경로)은 스캔을 저장할 때 캐시에서 정리합니다.
  · 업로드 완료(서버에 생김) / 외장하드 삭제 완료 시 캐시 상태를 즉시 갱신합니다.

tkinter 와 분리된 순수 로직이라 단위 테스트에서 그대로 시험합니다.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from scanner import (CATEGORY_DELETE, CATEGORY_DELETED, CATEGORY_ERROR, CATEGORY_UPLOAD,
                     ScannedFile)

APP_NAME = "MyAgentUploader"
CACHE_FILENAME = "scan_cache.db"

# 서버 상태 — 캐시에 저장하는 세 갈래(+ 읽기 오류)
SERVER_STATE_UPLOADED = "uploaded"    # 서버에 이미 있음 → 삭제 가능
SERVER_STATE_DELETED = "deleted"      # 서버 정리함(photo_trash)에서 지운 사진 → 재업로드 금지
SERVER_STATE_NONE = "none"            # 서버에 없음 → 업로드 대상
SERVER_STATE_ERROR = "error"          # sha256 을 계산하지 못한 파일

_CATEGORY_TO_STATE = {
    CATEGORY_DELETE: SERVER_STATE_UPLOADED,
    CATEGORY_DELETED: SERVER_STATE_DELETED,
    CATEGORY_UPLOAD: SERVER_STATE_NONE,
    CATEGORY_ERROR: SERVER_STATE_ERROR,
}
_STATE_TO_CATEGORY = {
    SERVER_STATE_UPLOADED: CATEGORY_DELETE,
    SERVER_STATE_DELETED: CATEGORY_DELETED,
    SERVER_STATE_NONE: CATEGORY_UPLOAD,
    SERVER_STATE_ERROR: CATEGORY_ERROR,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_files (
    path_key TEXT PRIMARY KEY,          -- os.path.normcase(normpath(abspath(path)))
    path TEXT NOT NULL,                 -- 표시용 경로 원문
    root_key TEXT NOT NULL,             -- 스캔 기준 폴더 키
    root TEXT NOT NULL,                 -- 스캔 기준 폴더 원문
    name TEXT NOT NULL,
    extension TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    sha256 TEXT,
    category TEXT,                      -- 마지막 분류 (upload/delete/deleted/error)
    server_state TEXT,                  -- 마지막 서버 상태 (uploaded/deleted/none/error)
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_files_root ON scan_files(root_key);
CREATE INDEX IF NOT EXISTS idx_scan_files_sha256 ON scan_files(sha256);
CREATE TABLE IF NOT EXISTS scan_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

_LAST_ROOT_KEY = "last_root_key"
_LAST_ROOT = "last_root"
_LAST_SCAN_TS = "last_scan_ts"
_LAST_SCAN_AT = "last_scan_at"

# SQLite 바인딩 변수 한도(기본 999)를 넘지 않게 IN (...) 을 나눕니다
_SQL_BATCH = 400


def default_cache_path() -> Path:
    """`%APPDATA%\\MyAgentUploader\\scan_cache.db` (그 밖의 OS 는 설정 파일과 같은 폴더)."""
    if os.name == "nt":
        base = os.getenv("APPDATA") or os.getenv("LOCALAPPDATA") or str(Path.home())
        return Path(base) / APP_NAME / CACHE_FILENAME
    xdg = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "myagent-uploader" / CACHE_FILENAME


def path_key(path) -> str:
    """캐시 키 — 대소문자·슬래시 차이를 흡수한 절대 경로."""
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _iso_time(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError, TypeError):
        return ""


@dataclass
class CachedFile:
    path: str
    root: str
    name: str
    extension: str
    size: int
    mtime: float
    sha256: str | None
    category: str | None
    server_state: str | None
    updated_at: float = 0.0


@dataclass
class RestoredScan:
    """캐시에서 복원한 직전 스캔 결과."""
    root: str
    files: list = field(default_factory=list)
    uploaded_hashes: set = field(default_factory=set)
    deleted_hashes: set = field(default_factory=set)
    last_scan_ts: float = 0.0
    last_scan_at: str = ""


def apply_cached_hashes(files, cached_map):
    """스캔한 파일 목록에 캐시된 sha256 을 채우고 (재사용 수, 해시를 새로 계산할 파일 목록)을 돌려줍니다.

    재사용 조건: 같은 경로의 캐시 항목이 있고, size 와 mtime 이 그대로이며 sha256 이 저장돼 있을 때.
    """
    reused = 0
    to_hash = []
    lookup = cached_map or {}
    for item in files:
        entry = lookup.get(path_key(item.path))
        if (entry is not None and entry.sha256
                and int(entry.size) == int(item.size)
                and abs(float(entry.mtime) - float(item.mtime)) <= 1e-6):
            item.sha256 = entry.sha256
            item.error = None
            reused += 1
        else:
            to_hash.append(item)
    return reused, to_hash


class ScanCache:
    """SQLite 스캔 캐시. 연결은 호출마다 짧게 열고 닫아 여러 스레드에서도 안전합니다."""

    def __init__(self, path=None):
        self.path = Path(path) if path else default_cache_path()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise OSError(f"캐시 폴더를 만들지 못했습니다: {exc}") from exc
        self._schema_ready = False
        self._ensure_schema()

    # ---- 연결 ---- #
    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _db(self):
        conn = self._connect()
        try:
            if not self._schema_ready:
                conn.executescript(SCHEMA)
                self._schema_ready = True
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_schema(self):
        with self._db():
            pass

    # ---- 읽기 ---- #
    def load_root(self, root) -> dict:
        """그 폴더의 캐시 항목을 {path_key: CachedFile} 로 돌려줍니다."""
        rk = path_key(root)
        out = {}
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM scan_files WHERE root_key = ?", (rk,)).fetchall()
        for row in rows:
            item = CachedFile(path=row["path"], root=row["root"], name=row["name"],
                              extension=row["extension"], size=int(row["size"]), mtime=float(row["mtime"]),
                              sha256=row["sha256"], category=row["category"],
                              server_state=row["server_state"], updated_at=float(row["updated_at"] or 0))
            out[path_key(row["path"])] = item
        return out

    @staticmethod
    def _meta(conn, key, default=None):
        row = conn.execute("SELECT value FROM scan_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row and row["value"] is not None else default

    def stats(self) -> dict:
        with self._db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM scan_files").fetchone()[0]
            last_root = self._meta(conn, _LAST_ROOT, "")
            last_at = self._meta(conn, _LAST_SCAN_AT, "")
            last_ts = self._meta(conn, _LAST_SCAN_TS, 0.0)
        try:
            last_ts = float(last_ts or 0.0)
        except (TypeError, ValueError):
            last_ts = 0.0
        return {"count": int(count), "last_root": last_root or "", "last_scan_at": last_at or "",
                "last_scan_ts": last_ts, "path": str(self.path)}

    def restore_last(self, root=None) -> RestoredScan | None:
        """직전 스캔(또는 지정한 폴더)의 캐시 목록을 ScannedFile 로 복원합니다. 캐시가 없으면 None."""
        with self._db() as conn:
            if root is None:
                rk = self._meta(conn, _LAST_ROOT_KEY)
                root_display = self._meta(conn, _LAST_ROOT)
                if not rk:
                    return None
            else:
                rk = path_key(root)
                root_display = str(root)
            last_ts = self._meta(conn, _LAST_SCAN_TS, 0.0)
            last_at = self._meta(conn, _LAST_SCAN_AT, "")
            rows = conn.execute(
                "SELECT * FROM scan_files WHERE root_key = ? AND sha256 IS NOT NULL AND sha256 != '' "
                "ORDER BY path", (rk,)).fetchall()
        restored = RestoredScan(root=str(root_display or ""), last_scan_ts=float(last_ts or 0.0),
                                last_scan_at=str(last_at or ""))
        root_path = Path(restored.root) if restored.root else None
        for row in rows:
            state = row["server_state"] or SERVER_STATE_NONE
            category = _STATE_TO_CATEGORY.get(state, CATEGORY_UPLOAD)
            if category == CATEGORY_ERROR:
                continue
            item = ScannedFile(path=Path(row["path"]), size=int(row["size"]), mtime=float(row["mtime"]),
                               extension=row["extension"], root=root_path, sha256=row["sha256"],
                               category=category)
            restored.files.append(item)
            if state == SERVER_STATE_UPLOADED:
                restored.uploaded_hashes.add(row["sha256"])
            elif state == SERVER_STATE_DELETED:
                restored.deleted_hashes.add(row["sha256"])
        return restored

    # ---- 쓰기 ---- #
    def save_scan(self, root, files, scanned_at=None) -> int:
        """스캔 결과를 저장합니다 — 이 폴더에서 사라진(삭제·이동된) 파일은 캐시에서 정리합니다."""
        now = time.time() if scanned_at is None else float(scanned_at)
        root_display = str(root)
        rk = path_key(root)
        rows, current_keys = [], set()
        for item in files:
            key = path_key(item.path)
            current_keys.add(key)
            state = _CATEGORY_TO_STATE.get(item.category, SERVER_STATE_NONE)
            rows.append((key, str(item.path), rk, root_display, item.name, item.extension,
                         int(item.size or 0), float(item.mtime or 0.0), item.sha256,
                         item.category, state, now))
        with self._db() as conn:
            existing = [r["path_key"] for r in
                        conn.execute("SELECT path_key FROM scan_files WHERE root_key = ?", (rk,)).fetchall()]
            stale = [k for k in existing if k not in current_keys]
            for i in range(0, len(stale), _SQL_BATCH):
                part = stale[i:i + _SQL_BATCH]
                marks = ",".join("?" * len(part))
                conn.execute(f"DELETE FROM scan_files WHERE path_key IN ({marks})", part)
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO scan_files "
                    "(path_key, path, root_key, root, name, extension, size, mtime, sha256, category, server_state, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            meta = {
                _LAST_ROOT_KEY: rk,
                _LAST_ROOT: root_display,
                _LAST_SCAN_TS: str(now),
                _LAST_SCAN_AT: _iso_time(now),
            }
            conn.executemany("INSERT OR REPLACE INTO scan_meta (key, value) VALUES (?, ?)", list(meta.items()))
        return len(rows)

    def mark_uploaded(self, hashes, include_deleted=False) -> int:
        """업로드 완료/이미 서버에 있음으로 확인된 sha256 들 → '삭제 가능'(uploaded) 상태로 갱신.

        include_deleted=True — '서버에서 지운 사진' 탭에서 강제 업로드(Yes 확인)로 성공한 사진까지 갱신합니다.
        기본값(False)은 서버가 정리함(photo_trash)에서 지운 사진으로 분류한 항목을 되살리지 않습니다."""
        values = sorted({str(h).strip().lower() for h in (hashes or ()) if h})
        if not values:
            return 0
        now = time.time()
        changed = 0
        with self._db() as conn:
            for i in range(0, len(values), _SQL_BATCH):
                part = values[i:i + _SQL_BATCH]
                marks = ",".join("?" * len(part))
                if include_deleted:
                    cur = conn.execute(
                        f"UPDATE scan_files SET category = ?, server_state = ?, updated_at = ? "
                        f"WHERE sha256 IN ({marks})",
                        [CATEGORY_DELETE, SERVER_STATE_UPLOADED, now, *part])
                else:
                    cur = conn.execute(
                        f"UPDATE scan_files SET category = ?, server_state = ?, updated_at = ? "
                        f"WHERE sha256 IN ({marks}) AND COALESCE(server_state, '') != ?",
                        [CATEGORY_DELETE, SERVER_STATE_UPLOADED, now, *part, SERVER_STATE_DELETED])
                changed += cur.rowcount
        return changed

    def remove_paths(self, paths) -> int:
        """외장하드에서 삭제된 파일을 캐시에서 즉시 지웁니다."""
        keys = sorted({path_key(p) for p in (paths or ()) if p})
        if not keys:
            return 0
        changed = 0
        with self._db() as conn:
            for i in range(0, len(keys), _SQL_BATCH):
                part = keys[i:i + _SQL_BATCH]
                marks = ",".join("?" * len(part))
                cur = conn.execute(f"DELETE FROM scan_files WHERE path_key IN ({marks})", part)
                changed += cur.rowcount
        return changed

    def clear(self) -> None:
        """캐시 전체를 비웁니다 (다음 스캔은 모든 파일의 sha256 을 새로 계산)."""
        with self._db() as conn:
            conn.execute("DELETE FROM scan_files")
            conn.execute("DELETE FROM scan_meta")

    def clear_root(self, root) -> None:
        """한 폴더의 캐시만 비웁니다."""
        rk = path_key(root)
        with self._db() as conn:
            conn.execute("DELETE FROM scan_files WHERE root_key = ?", (rk,))
            if self._meta(conn, _LAST_ROOT_KEY) == rk:
                conn.execute("DELETE FROM scan_meta WHERE key IN (?, ?, ?, ?)",
                             (_LAST_ROOT_KEY, _LAST_ROOT, _LAST_SCAN_TS, _LAST_SCAN_AT))
