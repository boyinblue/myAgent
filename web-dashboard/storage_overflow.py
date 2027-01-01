# -*- coding: utf-8 -*-
"""💾 저장공간 부족 임시 저장 (오버플로) — 관리자 전용 API · 자동 이동 워처

사진 매체(원래 드라이브)의 여유 공간이 기준(기본 5GB) 아래로 떨어지면, 새 업로드를
사용자가 지정한 보조 드라이브(overflow_dir)에 같은 상대 경로로 먼저 저장합니다.
그 뒤 원래 드라이브의 여유 공간이 파일 크기 + 기준 이상으로 생기면:

  1. 보조 드라이브의 파일을 대상 폴더의 `*.part` 임시 파일로 복사
  2. 크기와 SHA-256 이 기록과 같은지 확인
  3. `os.replace` 로 원자적 이동
  4. 그래야만 보조 드라이브의 원본을 지우고 기록을 moved 로 바꿉니다.

원본 파일은 대상 복사본이 검증되기 전에는 절대 지우지 않습니다.
보조 드라이브 경로는 기본값이 비어 있으며(기능 꺼짐), 설정 화면에서 직접 넣은 경로만 씁니다.
어떤 개인 경로도 코드에 하드코딩하지 않습니다 (myAgent 는 공개 저장소).

설정·기록 파일: .runtime/storage_overflow.json (gitignore, 원자적 저장)
  환경변수 MYAGENT_STORAGE_OVERFLOW_FILE 로 위치를 바꿀 수 있습니다 (테스트용).

    settings: enabled(bool, 기본 True) · overflow_dir(str, 기본 "") · min_free_gb(float, 기본 5.0)
              · auto_migrate(bool, 기본 True) · check_interval_seconds(int, 기본 300)
    items:    [{id, sha256, staging_path, target_path, size_bytes, created_at, source,
                status("staged"|"moved"|"error"), error, ...}]
  enabled 가 기본 True 라도 overflow_dir 가 비어 있으면 실제로는 꺼진 상태(enabled=False)입니다.
  overflow_dir 를 설정해 쓸 수 있게 되면 자동으로 켜집니다 (기본 안전).

API (모두 관리자 전용):
  GET  /api/storage/overflow            현재 설정 · 원래/보조 드라이브 여유 · 임시 저장 건수 · 최근 기록
  POST /api/storage/overflow            설정 저장 (enabled, overflow_dir, min_free_gb, auto_migrate)
  POST /api/storage/overflow/migrate    지금 바로 옮기기 (auto_migrate 가 꺼져 있어도 실행)

자동 이동 워처: register_storage_overflow_routes 가 띄우는 데몬 스레드 하나.
  DASHBOARD_OVERFLOW_WATCHER=0 · TESTING · 단위 테스트 실행 중이면 띄우지 않습니다.
"""

import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request

import disk_detach
import photo_index as pix

PROJECT_ROOT = pix.PROJECT_ROOT
STORE_FILE = Path(
    os.environ.get("MYAGENT_STORAGE_OVERFLOW_FILE")
    or (PROJECT_ROOT / ".runtime" / "storage_overflow.json")
)
GB = 1024 ** 3
CHUNK = 1 << 20
MAX_ITEMS = 2000          # 기록 파일이 무한히 커지지 않게 최근 것만 보관
RECENT_LIMIT = 30         # API 가 돌려주는 최근 기록 수

DEFAULT_SETTINGS = {
    "enabled": True,
    "overflow_dir": "",
    "min_free_gb": 5.0,
    "auto_migrate": True,
    "check_interval_seconds": 300,
}

WATCHER_ENV = "DASHBOARD_OVERFLOW_WATCHER"
POLL_ENV = "DASHBOARD_OVERFLOW_POLL_SECONDS"
MIN_POLL_SECONDS = 0.2
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

bp = Blueprint("storage_overflow", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

_store_lock = threading.RLock()
_tick_lock = threading.Lock()
_migration_hooks = []          # 이동이 끝난 뒤 부르는 콜백(예: phone_upload 인덱싱)
_hooks_lock = threading.Lock()


def is_running():
    """지금 저장공간 정리(임시 저장 항목 이동)가 도는지 — 디스크 분리 blocker 판단용."""
    try:
        return bool(_tick_lock.locked())
    except Exception:
        return False

_watcher_lock = threading.Lock()
_watcher_thread = None
_watcher_stop_event = None


def _iso_now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def disk_usage(path):
    """shutil.disk_usage 래퍼 — 테스트에서 이것만 바꿔 끼우면 됩니다."""
    return shutil.disk_usage(str(path))


# ---------------------------------------------------------------- 저장 파일 (원자적 JSON)

def _normalize_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = copy.deepcopy(DEFAULT_SETTINGS)
    if "enabled" in raw:
        out["enabled"] = bool(raw.get("enabled"))
    if "overflow_dir" in raw:
        out["overflow_dir"] = str(raw.get("overflow_dir") or "").strip()
    if "min_free_gb" in raw:
        try:
            value = float(raw.get("min_free_gb"))
            if value == value and value >= 0:   # NaN 아님
                out["min_free_gb"] = round(value, 3)
        except (TypeError, ValueError):
            pass
    if "auto_migrate" in raw:
        out["auto_migrate"] = bool(raw.get("auto_migrate"))
    if "check_interval_seconds" in raw:
        try:
            out["check_interval_seconds"] = max(1, int(raw.get("check_interval_seconds")))
        except (TypeError, ValueError):
            pass
    return out


def _read_store():
    path = Path(STORE_FILE)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    return {
        "settings": _normalize_settings(raw.get("settings")),
        "items": [copy.deepcopy(i) for i in items if isinstance(i, dict)],
        "last_migrate_at": raw.get("last_migrate_at"),
        "last_error": raw.get("last_error"),
    }


def _write_store(data):
    path = Path(STORE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def load_settings():
    with _store_lock:
        return _read_store()["settings"]


def _validate_patch(current, body):
    """POST 로 들어온 설정 값을 검증해 새 settings 를 돌려줍니다. 잘못되면 ValueError."""
    updated = dict(current)
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise ValueError("enabled 는 true 또는 false 여야 합니다.")
        updated["enabled"] = body["enabled"]
    if "overflow_dir" in body:
        value = body["overflow_dir"]
        if not isinstance(value, str):
            raise ValueError("overflow_dir 는 문자열이어야 합니다.")
        text = value.strip()
        if any(ord(ch) < 32 for ch in text):
            raise ValueError("경로에 제어 문자를 쓸 수 없습니다.")
        if len(text) > 1024:
            raise ValueError("경로가 너무 깁니다.")
        if text:
            expanded = os.path.expanduser(text)
            if not os.path.isabs(expanded):
                raise ValueError("임시 저장 경로는 절대 경로여야 합니다 (예: /mnt/backup/myagent-staging).")
            normalized = os.path.normpath(expanded)
            if normalized == "/":
                raise ValueError("임시 저장 경로로 / (루트)는 쓸 수 없습니다.")
            text = normalized
        updated["overflow_dir"] = text
    if "min_free_gb" in body:
        value = body["min_free_gb"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("min_free_gb 는 숫자여야 합니다.")
        value = float(value)
        if value != value or value < 0 or value > 100000:
            raise ValueError("min_free_gb 는 0 이상 100000 이하의 숫자여야 합니다.")
        updated["min_free_gb"] = round(value, 3)
    if "auto_migrate" in body:
        if not isinstance(body["auto_migrate"], bool):
            raise ValueError("auto_migrate 는 true 또는 false 여야 합니다.")
        updated["auto_migrate"] = body["auto_migrate"]
    if "check_interval_seconds" in body:
        value = body["check_interval_seconds"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("check_interval_seconds 는 숫자여야 합니다.")
        value = int(value)
        if value < 1 or value > 86400:
            raise ValueError("check_interval_seconds 는 1 이상 86400 이하여야 합니다.")
        updated["check_interval_seconds"] = value
    return updated


def save_settings(body):
    """settings 일부를 저장하고 새 settings 를 돌려줍니다. 잘못된 값이면 ValueError."""
    if not isinstance(body, dict):
        raise ValueError("잘못된 요청입니다.")
    with _store_lock:
        data = _read_store()
        updated = _validate_patch(data["settings"], body)
        data["settings"] = updated
        _write_store(data)
        return updated


# ---------------------------------------------------------------- 보조 드라이브 선택

def _dir_usable(path_text):
    """폴더가 이미 있으면 쓰기 가능한 디렉터리인지, 없으면 만들 수 있는 위치인지 확인합니다."""
    if not path_text:
        return False
    try:
        path = Path(path_text)
        if path.exists():
            return path.is_dir() and os.access(path, os.W_OK | os.X_OK)
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
    except OSError:
        return False


def effective_enabled(settings=None):
    """실제로 오버플로를 쓰는 상태인지 — enabled 이고 경로가 비어 있지 않으며 쓸 수 있어야 합니다."""
    s = settings if settings is not None else load_settings()
    if not s.get("enabled"):
        return False
    path_text = str(s.get("overflow_dir") or "").strip()
    return bool(path_text) and _dir_usable(path_text)


def pick_target_dir(primary_dir):
    """이번 파일을 어디에 저장할지 고릅니다 → (Path, overflowed: bool).

    원래 매체 여유가 min_free_gb 이상이거나, 오버플로가 꺼져 있거나 보조 드라이브를 쓸 수 없으면
    (primary_dir, False) 로 평소와 똑같이 저장합니다.
    원래 매체가 기준 아래이고 보조 드라이브에 저장할 공간이 있으면 (overflow_dir, True).
    """
    primary = Path(primary_dir)
    settings = load_settings()
    threshold = max(0.0, float(settings.get("min_free_gb") or 0)) * GB
    try:
        primary_free = disk_usage(primary).free
    except OSError:
        primary_free = None
    if primary_free is None or not effective_enabled(settings):
        return primary, False
    if primary_free >= threshold:
        return primary, False

    path_text = str(settings.get("overflow_dir") or "").strip()
    if not path_text or not _dir_usable(path_text):
        return primary, False
    try:
        overflow = Path(path_text)
        overflow.mkdir(parents=True, exist_ok=True)
        overflow_free = disk_usage(overflow).free
    except OSError:
        return primary, False
    if overflow_free <= 0:
        return primary, False
    # 기준 이상 남았거나, 기준 미만이라도 원래 매체보다는 여유가 있으면 보조 드라이브로
    if overflow_free >= threshold or overflow_free > primary_free:
        return overflow, True
    return primary, False


# ---------------------------------------------------------------- 임시 저장 기록

def record_staged(sha256, staging_path, target_path, size_bytes, source="phone_upload",
                  rel_path=None, primary_dir=None):
    """보조 드라이브에 임시 저장한 파일을 기록합니다."""
    with _store_lock:
        data = _read_store()
        item = {
            "id": uuid.uuid4().hex,
            "sha256": str(sha256 or "").lower(),
            "staging_path": str(staging_path),
            "target_path": str(target_path),
            "size_bytes": int(size_bytes or 0),
            "created_at": _iso_now(),
            "source": str(source or "phone_upload"),
            "status": "staged",
            "error": None,
        }
        if rel_path is not None:
            item["rel_path"] = str(rel_path)
        if primary_dir is not None:
            item["primary_dir"] = str(primary_dir)
        data["items"].append(item)
        if len(data["items"]) > MAX_ITEMS:
            data["items"] = data["items"][-MAX_ITEMS:]
        _write_store(data)
        return copy.deepcopy(item)


def _update_item(item_id, **fields):
    with _store_lock:
        data = _read_store()
        found = None
        for it in data["items"]:
            if it.get("id") == item_id:
                it.update(fields)
                it["updated_at"] = _iso_now()
                found = copy.deepcopy(it)
                break
        _write_store(data)
        return found


def add_migration_hook(callback):
    """파일이 원래 매체로 옮겨진 뒤 부를 콜백을 등록합니다 (중복 등록은 한 번만)."""
    if not callable(callback):
        return
    with _hooks_lock:
        if callback not in _migration_hooks:
            _migration_hooks.append(callback)


def _run_hooks(item):
    with _hooks_lock:
        hooks = list(_migration_hooks)
    for hook in hooks:
        try:
            hook(copy.deepcopy(item))
        except Exception as exc:   # 인덱싱 훅이 실패해도 이동 사실은 남습니다
            print(f"[!] 오버플로 이동 후 처리 실패 ({item.get('target_path')}): "
                  f"{type(exc).__name__}: {exc}", flush=True)


# ---------------------------------------------------------------- 안전한 이동 (자동/수동)

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _nearest_existing(path):
    cur = Path(path)
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _prune_empty_dirs(start, stop):
    """이동을 마친 보조 드라이브의 빈 하위 폴더를 정리합니다 (overflow_dir 위로는 안 올라감)."""
    if not start or not stop:
        return
    try:
        cur = Path(start)
        stop = Path(stop)
    except (OSError, TypeError):
        return
    while cur != stop and stop in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _migrate_one(item, settings, threshold):
    """항목 하나를 옮깁니다 → "migrated" | "skipped" | "failed".

    원본(보조 드라이브 파일)은 대상 복사본을 크기·SHA-256 으로 검증한 뒤에만 지웁니다.
    """
    item_id = item.get("id")
    staging = Path(str(item.get("staging_path") or ""))
    target = Path(str(item.get("target_path") or ""))
    expected = str(item.get("sha256") or "").lower()
    try:
        size = int(item.get("size_bytes") or 0)
    except (TypeError, ValueError):
        size = 0
    if not item_id or not str(staging) or str(staging) == "." or not str(target) or not expected:
        _update_item(item_id, status="error", error="기록에 필요한 경로·해시가 없습니다")
        return "failed"
    if not staging.is_file():
        _update_item(item_id, status="error", error="임시 저장된 파일이 없습니다")
        return "failed"
    try:
        staged_size = staging.stat().st_size
    except OSError as exc:
        _update_item(item_id, status="error", error=f"임시 파일을 읽을 수 없습니다: {exc}")
        return "failed"
    if size and staged_size != size:
        _update_item(item_id, status="error",
                     error=f"임시 파일 크기가 기록과 다릅니다 ({staged_size} != {size})")
        return "failed"
    size = staged_size

    # 대상에 이미 같은 파일이 있으면 옮긴 것으로 보고 임시 파일을 지웁니다 (다른 내용이면 덮어쓰지 않음)
    if target.exists():
        try:
            same = (target.is_file() and target.stat().st_size == size
                    and _sha256_file(target) == expected)
        except OSError:
            same = False
        if not same:
            _update_item(item_id, status="error", error="대상 경로에 다른 파일이 이미 있습니다")
            return "failed"
        try:
            staging.unlink()
        except OSError as exc:
            _update_item(item_id, status="moved", error=f"임시 파일을 지우지 못했습니다: {exc}")
            return "migrated"
        updated = _update_item(item_id, status="moved", error=None)
        _run_hooks(updated)
        return "migrated"

    # 이동 전에 원래 드라이브 여유가 기준 + 파일 크기만큼 있어야 합니다
    existing = _nearest_existing(target.parent)
    try:
        free = disk_usage(existing).free
    except OSError as exc:
        _update_item(item_id, status="error", error=f"대상 드라이브 여유를 확인하지 못했습니다: {exc}")
        return "failed"
    if free < threshold + size:
        return "skipped"       # 아직 공간이 부족합니다 — 기록은 staged 로 두고 다음에 다시

    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        copied = 0
        with open(staging, "rb") as src, open(tmp, "wb") as dst:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                dst.write(chunk)
                h.update(chunk)
                copied += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if copied != size or h.hexdigest().lower() != expected:
            raise ValueError("복사한 파일의 크기·SHA-256 이 기록과 다릅니다")
        os.replace(tmp, str(target))     # 검증된 임시 파일만 원자적으로 대상 경로로
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        _update_item(item_id, status="error", error=f"이동하지 못했습니다: {type(exc).__name__}: {exc}")
        return "failed"

    # 대상 복사본이 검증됐으므로 이제야 보조 드라이브의 원본을 지웁니다
    cleanup_error = None
    try:
        staging.unlink()
    except OSError as exc:
        cleanup_error = f"임시 파일을 지우지 못했습니다: {exc}"
    _prune_empty_dirs(staging.parent, settings.get("overflow_dir") or "")
    updated = _update_item(item_id, status="moved", error=cleanup_error)
    _run_hooks(updated)
    return "migrated"


def run_migrate_tick(force=False):
    """임시 저장된 항목 중 원래 드라이브에 자리를 얻을 수 있는 것을 옮깁니다.

    force=False 이면 auto_migrate 가 꺼져 있을 때 건너뜁니다 (수동 '지금 옮기기' 는 force=True).
    """
    out = {"checked": 0, "migrated": 0, "skipped": 0, "failed": 0, "reason": None}
    if not _tick_lock.acquire(blocking=False):
        out["reason"] = "tick_busy"
        return out
    try:
        if disk_detach.active():   # 💾 디스크 분리 준비 중 — 새 이동을 시작하지 않습니다
            out["reason"] = "disk_detaching"
            return out
        settings = load_settings()
        if not force and not settings.get("auto_migrate", True):
            out["reason"] = "auto_migrate_off"
            return out
        with _store_lock:
            data = _read_store()
        staged = [it for it in data["items"] if it.get("status") == "staged"]
        out["checked"] = len(staged)
        if not staged:
            return out
        threshold = max(0.0, float(settings.get("min_free_gb") or 0)) * GB
        last_reason = None
        for item in staged:
            if disk_detach.active():
                last_reason = "disk_detaching"
                break
            res = _migrate_one(item, settings, threshold)
            if res == "migrated":
                out["migrated"] += 1
            elif res == "skipped":
                out["skipped"] += 1
                last_reason = "low_space"
            else:
                out["failed"] += 1
                last_reason = "error"
        out["reason"] = last_reason
        with _store_lock:
            data = _read_store()
            data["last_migrate_at"] = _iso_now()
            _write_store(data)
        return out
    finally:
        _tick_lock.release()


# ---------------------------------------------------------------- 상태 조회 · API

def primary_media_dir():
    """phone_upload 가 지금 쓰는 사진 매체 루트 — phone_upload.medium, 없으면 여유가 가장 많은 매체. 모르면 None."""
    try:
        cfg = json.loads(Path(pix.CONFIG_PATH).read_text(encoding="utf-8"))
    except Exception:
        return None
    media = ((cfg.get("photo_index") or {}).get("media") or [])
    media = [m for m in media if isinstance(m, dict)]
    pu = cfg.get("phone_upload") or {}
    chosen = next((m for m in media if m.get("name") == pu.get("medium")), None)
    if chosen is None and media:
        chosen = pix.roomiest_medium(media)[0] or media[0]
    if not chosen or not chosen.get("path"):
        return None
    return Path(str(chosen["path"]))


def _free_gb(path_text):
    if not path_text:
        return None
    try:
        return round(disk_usage(Path(str(path_text))).free / GB, 2)
    except OSError:
        return None


def status_payload():
    with _store_lock:
        data = _read_store()
    settings = data["settings"]
    primary = primary_media_dir()
    overflow_dir = str(settings.get("overflow_dir") or "")
    items = data["items"]
    staged = [it for it in items if it.get("status") == "staged"]
    moved = [it for it in items if it.get("status") == "moved"]
    errors = [it for it in items if it.get("status") == "error"]
    return {
        "settings": settings,
        "enabled": effective_enabled(settings),
        "configured": bool(overflow_dir),
        "overflow_usable": _dir_usable(overflow_dir) if overflow_dir else False,
        "primary_dir": str(primary) if primary else None,
        "overflow_dir": overflow_dir,
        "primary_free_gb": _free_gb(primary) if primary else None,
        "overflow_free_gb": _free_gb(overflow_dir) if overflow_dir else None,
        "min_free_gb": settings.get("min_free_gb"),
        "staged_count": len(staged),
        "staged_bytes": sum(int(it.get("size_bytes") or 0) for it in staged),
        "moved_count": len(moved),
        "error_count": len(errors),
        "recent": list(reversed(items[-RECENT_LIMIT:])),
        "last_migrate_at": data.get("last_migrate_at"),
    }


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


@bp.route("/api/storage/overflow", methods=["GET"])
def api_storage_overflow_get():
    denied = _require_admin()
    if denied:
        return denied
    return jsonify(status_payload())


@bp.route("/api/storage/overflow", methods=["POST"])
def api_storage_overflow_save():
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    try:
        save_settings(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    payload = status_payload()
    payload["success"] = True
    return jsonify(payload)


@bp.route("/api/storage/overflow/migrate", methods=["POST"])
def api_storage_overflow_migrate():
    denied = _require_admin()
    if denied:
        return denied
    result = run_migrate_tick(force=True)
    payload = status_payload()
    payload["success"] = True
    payload["result"] = result
    return jsonify(payload)


# ---------------------------------------------------------------- 자동 이동 워처

def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 백그라운드 워처 스레드를 띄우지 않습니다."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None)
    if str(getattr(spec, "name", "") or "").split(".")[0] in ("unittest", "pytest"):
        return True
    main_file = os.path.basename(getattr(main_mod, "__file__", "") or "")
    if main_file.startswith("test_") or main_file.endswith("_test.py") or main_file in ("pytest", "py.test"):
        return True
    return False


def watcher_enabled(app=None):
    if str(os.environ.get(WATCHER_ENV, "1")).strip() == "0":
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def watcher_interval():
    raw = str(os.environ.get(POLL_ENV, "") or "").strip()
    if raw:
        try:
            return max(MIN_POLL_SECONDS, float(raw))
        except ValueError:
            pass
    try:
        return max(MIN_POLL_SECONDS, float(load_settings().get("check_interval_seconds") or 300))
    except (TypeError, ValueError):
        return 300.0


def _watcher_loop(stop_event):
    while not stop_event.is_set():
        try:
            run_migrate_tick()
        except Exception:
            pass   # 워처 스레드는 어떤 오류에도 죽지 않습니다
        if stop_event.wait(watcher_interval()):
            break


def start_auto_migrate_watcher(app=None):
    """자동 이동 워처 데몬 스레드를 앱당 하나만 띄웁니다 (중복 방지)."""
    global _watcher_thread, _watcher_stop_event
    if not watcher_enabled(app):
        return None
    with _watcher_lock:
        if _watcher_thread is not None and _watcher_thread.is_alive():
            return _watcher_thread
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_watcher_loop, args=(stop_event,),
            name="storage-overflow-watcher", daemon=True,
        )
        _watcher_stop_event = stop_event
        _watcher_thread = thread
        thread.start()
        return thread


def stop_auto_migrate_watcher(timeout=2.0):
    """워처 스레드를 멈춥니다 (종료·테스트용)."""
    global _watcher_thread, _watcher_stop_event
    with _watcher_lock:
        thread, event = _watcher_thread, _watcher_stop_event
        _watcher_thread = None
        _watcher_stop_event = None
    if event is not None:
        event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    return thread is None or not thread.is_alive()


def register_storage_overflow_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
    start_auto_migrate_watcher(app)
