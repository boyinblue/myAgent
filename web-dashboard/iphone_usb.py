# -*- coding: utf-8 -*-
"""Settings 탭의 📱 iPhone USB 자동 복사 API — 관리자 전용.

아이폰을 USB 로 연결하면 라즈베리파이의 스크립트(scripts/linux/iphone-usb-sync/iphone-usb-sync.sh)가
새 사진·동영상만 골라 사진 SSD 로 복사합니다. 기기마다 UDID 가 달라 이 모듈이 UDID 별로
별칭·저장 하위 폴더·자동 복사 여부를 관리하고, 스크립트가 남기는 진행 상태 JSON 을 대시보드·Porter 에게 보여 줍니다.

- GET  /api/iphone-usb/status            진행 상태 · 연결된 기기 · 등록된 기기 · 최근 기록 · 전역 설정
- POST /api/iphone-usb/devices/<udid>    기기 별칭·저장 하위 폴더·자동 복사 설정 저장
- POST /api/iphone-usb/sync              지금 수동 복사 (또는 dry_run 미리보기) — 백그라운드 실행
- POST /api/iphone-usb/config            전역 설정(enabled, auto_sync_default) 저장

런타임 파일(저장소 루트 data/, .gitignore):
  iphone_usb_devices.json  UDID → {alias, subfolder, auto_sync, last_seen, last_sync_at, ...}
  iphone_usb_status.json   스크립트가 원자적으로 쓰는 지금 진행 상태
  iphone_usb_runs.json     대시보드에서 시작한 최근 복사 기록
"""

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request

import photo_index as pix

bp = Blueprint("iphone_usb", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
INSTALL_HINT = "sudo apt-get update && sudo apt-get install -y usbmuxd libimobiledevice-utils ifuse"

DATA_DIR = pix.PROJECT_ROOT / "data"
DEVICES_FILE = Path(os.environ.get("MYAGENT_IPHONE_USB_DEVICES_FILE") or (DATA_DIR / "iphone_usb_devices.json"))
STATUS_FILE = Path(os.environ.get("MYAGENT_IPHONE_USB_STATUS_FILE") or (DATA_DIR / "iphone_usb_status.json"))
RUNS_FILE = Path(os.environ.get("MYAGENT_IPHONE_USB_RUNS_FILE") or (DATA_DIR / "iphone_usb_runs.json"))
SCRIPT_PATH = Path(
    os.environ.get("MYAGENT_IPHONE_USB_SCRIPT")
    or (pix.PROJECT_ROOT / "scripts" / "linux" / "iphone-usb-sync" / "iphone-usb-sync.sh")
)
LOG_FILE = Path(os.environ.get("MYAGENT_IPHONE_USB_LOG_FILE") or (pix.PROJECT_ROOT / "logs" / "iphone_usb_sync.log"))

CONNECTED_TTL = 10.0            # idevice_id 연결 확인 캐시(초)
DEVICE_INFO_TTL = 60.0          # 기기 이름(ideviceinfo) 캐시(초)
CONNECTED_TIMEOUT = 2.0         # 대시보드 상태 폴링 명령 제한 시간(초)
FAST_CONNECTED_TIMEOUT = 1.0    # office 폴링용 짧은 제한 시간(초)
STALE_SECONDS = 30 * 60         # 이보다 오래 갱신되지 않은 active 상태는 죽은 실행으로 봅니다
RUNS_MAX = 20
WORKING_STATES = ("mounting", "copying", "indexing")

UDID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{3,63}$")
SUBFOLDER_ALLOWED_RE = re.compile(r"^[\w.\- ]+$", re.UNICODE)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_lock = threading.RLock()          # 등록부·기록 파일 읽고 쓰기
_conn_lock = threading.Lock()      # 연결 확인 캐시
_conn_cache = {"at": 0.0, "data": None}
_device_names = {}                 # udid -> (name, at)
_proc = None                       # 대시보드가 띄운 마지막 복사 프로세스


def register_iphone_usb_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


# ---------------------------------------------------------------- 공용 도우미

def _iso_now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _epoch(value):
    """ISO 시각(±HH:MM, ±HHMM, Z) → epoch 초. 못 읽으면 0."""
    if not value:
        return 0.0
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    m = re.search(r"([+-]\d{2})(\d{2})$", text)
    if m:
        text = text[:m.start()] + f"{m.group(1)}:{m.group(2)}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def _write_json_atomic(path, data):
    path = Path(path)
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


def udid_short(udid):
    return re.sub(r"[^A-Za-z0-9]", "", str(udid or ""))[:8]


def _sanitize_subfolder(value):
    text = re.sub(r"[\x00-\x1f\x7f/\\]+", "", str(value or "").strip())
    text = text.replace("..", ".")
    text = re.sub(r"[^\w.\- ]+", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "_", text).strip("._-")
    return text[:64]


def default_subfolder(alias, udid):
    return _sanitize_subfolder(alias) or udid_short(udid) or "iphone"


def validate_udid(udid):
    value = str(udid or "").strip()
    if not UDID_RE.match(value):
        raise ValueError("UDID 형식이 올바르지 않습니다.")
    return value


def validate_alias(value):
    if not isinstance(value, str):
        raise ValueError("별칭은 문자열이어야 합니다.")
    text = value.strip()
    if CONTROL_RE.search(text):
        raise ValueError("별칭에 제어 문자를 쓸 수 없습니다.")
    if len(text) > 60:
        raise ValueError("별칭은 60자 이하로 입력해 주세요.")
    return text


def validate_subfolder(value):
    """저장 하위 폴더 이름 하나만 허용합니다. 경로 구분자(/), '..', 절대 경로는 거절합니다."""
    if not isinstance(value, str):
        raise ValueError("저장 하위 폴더는 문자열이어야 합니다.")
    text = value.strip()
    if not text:
        return ""
    if text.startswith(".") or ".." in text or "/" in text or "\\" in text:
        raise ValueError("저장 하위 폴더에는 '/' 나 '..' 같은 경로를 쓸 수 없습니다. 폴더 이름 하나만 입력해 주세요.")
    if len(text) > 60:
        raise ValueError("저장 하위 폴더는 60자 이하로 입력해 주세요.")
    if not SUBFOLDER_ALLOWED_RE.match(text):
        raise ValueError("저장 하위 폴더에는 한글·영문·숫자·공백·.-_ 만 쓸 수 있습니다.")
    sanitized = re.sub(r"\s+", "_", text).strip("._-")[:60]
    if not sanitized:
        raise ValueError("저장 하위 폴더로 쓸 수 없습니다.")
    return sanitized


# ---------------------------------------------------------------- 등록부·상태 파일

def _registry():
    data = _read_json(DEVICES_FILE, {})
    if not isinstance(data, dict):
        data = {}
    devices = data.get("devices") if isinstance(data.get("devices"), dict) else {}
    cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
    return {
        "devices": devices,
        "config": {
            "enabled": bool(cfg.get("enabled", True)),
            "auto_sync_default": bool(cfg.get("auto_sync_default", True)),
        },
    }


def _save_registry(reg):
    _write_json_atomic(DEVICES_FILE, {"devices": reg["devices"], "config": reg["config"]})


def _normalize_status(raw):
    data = raw if isinstance(raw, dict) else {}
    out = {
        "connected_devices": data.get("connected_devices") if isinstance(data.get("connected_devices"), list) else [],
        "active": bool(data.get("active")),
        "udid": str(data.get("udid") or ""),
        "device_name": str(data.get("device_name") or ""),
        "alias": str(data.get("alias") or ""),
        "subfolder": str(data.get("subfolder") or ""),
        "state": str(data.get("state") or "idle"),
        "total": _int(data.get("total")),
        "copied": _int(data.get("copied")),
        "skipped": _int(data.get("skipped")),
        "failed": _int(data.get("failed")),
        "current_file": str(data.get("current_file") or ""),
        "updated_at": str(data.get("updated_at") or ""),
        "last_error": data.get("last_error"),
        "last_sync_at": data.get("last_sync_at"),
        "finished_at": data.get("finished_at"),
        "dry_run": bool(data.get("dry_run")),
        "pid": _int(data.get("pid")),
        "recent": data.get("recent") if isinstance(data.get("recent"), list) else [],
    }
    return out


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _status():
    return _normalize_status(_read_json(STATUS_FILE, {}))


def _status_live(st):
    """스크립트가 남긴 active 상태가 정말 진행 중인지 (오래되거나 프로세스가 없으면 False)."""
    if not st.get("active"):
        return False
    pid = st.get("pid") or 0
    if pid > 0 and os.path.isdir("/proc") and not os.path.exists(f"/proc/{pid}"):
        return False
    updated = _epoch(st.get("updated_at"))
    if updated and time.time() - updated > STALE_SECONDS:
        return False
    return True


def reset_cache():
    """테스트용: 연결 확인 캐시와 프로세스 핸들을 비웁니다."""
    global _proc
    with _conn_lock:
        _conn_cache["at"] = 0.0
        _conn_cache["data"] = None
        _device_names.clear()
    with _lock:
        _proc = None


# ---------------------------------------------------------------- libimobiledevice 확인

def _missing_tools():
    required = ("idevice_id", "idevicepair", "ifuse")
    return [tool for tool in required if not shutil.which(tool)]


def _run_idevice(argv, timeout):
    """libimobiledevice 명령 하나를 짧게 실행합니다 (테스트에서 바꿔 끼우는 지점)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _device_name(udid, timeout, force=False):
    now = time.time()
    with _conn_lock:
        hit = _device_names.get(udid)
        if not force and hit and now - hit[1] < DEVICE_INFO_TTL:
            return hit[0]
    name = ""
    if shutil.which("ideviceinfo"):
        try:
            result = _run_idevice(["ideviceinfo", "-u", udid, "-k", "DeviceName"], timeout)
            if getattr(result, "returncode", 1) == 0:
                name = (getattr(result, "stdout", "") or "").strip()[:80]
        except Exception:
            name = ""
    with _conn_lock:
        _device_names[udid] = (name, now)
    return name


def _probe_connected(force=False, timeout=CONNECTED_TIMEOUT):
    """usbmuxd 에 보이는 iOS 기기 목록. 짧은 TTL 캐시로 대시보드·office 폴링을 막지 않습니다."""
    now = time.time()
    with _conn_lock:
        if not force and _conn_cache["data"] is not None and now - _conn_cache["at"] < CONNECTED_TTL:
            return copy.deepcopy(_conn_cache["data"])

    result = {"available": False, "devices": [], "error": None, "missing": []}
    if not shutil.which("idevice_id"):
        result["missing"] = ["idevice_id"]
        result["error"] = "libimobiledevice(idevice_id)가 설치되어 있지 않습니다."
    else:
        result["available"] = True
        try:
            out = _run_idevice(["idevice_id", "-l"], timeout)
            if getattr(out, "returncode", 1) != 0:
                result["error"] = (getattr(out, "stderr", "") or "idevice_id 실행 실패").strip()[:200]
            else:
                udids = []
                for line in (getattr(out, "stdout", "") or "").splitlines():
                    value = line.strip()
                    if value and UDID_RE.match(value) and value not in udids:
                        udids.append(value)
                result["devices"] = [{"udid": udid, "device_name": _device_name(udid, timeout)} for udid in udids]
        except subprocess.TimeoutExpired:
            result["error"] = "USB 기기 확인 시간 초과"
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"

    with _conn_lock:
        _conn_cache["at"] = time.time()
        _conn_cache["data"] = copy.deepcopy(result)
    return result


# ---------------------------------------------------------------- 기기 보기·Porter 상태

def _device_view(udid, entry, conn_info, config, registered=True):
    entry = entry if isinstance(entry, dict) else {}
    conn_info = conn_info if isinstance(conn_info, dict) else None
    alias = str(entry.get("alias") or "")
    subfolder = str(entry.get("subfolder") or "") or default_subfolder(alias, udid)
    if registered:
        auto_sync = bool(entry.get("auto_sync", True))
    else:
        auto_sync = bool(config.get("auto_sync_default", True))
    device_name = (conn_info or {}).get("device_name") or str(entry.get("device_name") or "")
    display = alias or device_name or f"iPhone {udid_short(udid) or '?'}"
    return {
        "udid": udid,
        "udid_short": udid_short(udid),
        "alias": alias,
        "subfolder": subfolder,
        "auto_sync": auto_sync,
        "registered": bool(registered),
        "connected": bool(conn_info),
        "device_name": device_name,
        "display_name": display,
        "last_seen": entry.get("last_seen"),
        "last_sync_at": entry.get("last_sync_at"),
        "last_copied": _int(entry.get("last_copied")),
        "last_skipped": _int(entry.get("last_skipped")),
        "last_failed": _int(entry.get("last_failed")),
        "last_error": entry.get("last_error"),
    }


def _merged_devices(reg, probe):
    conn_map = {}
    for item in (probe or {}).get("devices", []) or []:
        if isinstance(item, dict) and item.get("udid"):
            conn_map[item["udid"]] = item
    items, seen = [], set()
    for udid, entry in reg["devices"].items():
        if not isinstance(entry, dict):
            continue
        items.append(_device_view(udid, entry, conn_map.get(udid), reg["config"], registered=True))
        seen.add(udid)
    for udid, info in conn_map.items():
        if udid in seen:
            continue
        items.append(_device_view(udid, {}, info, reg["config"], registered=False))
    items.sort(key=lambda d: (not d["connected"], (d["alias"] or d["device_name"] or d["udid"]).lower()))
    return items


def get_porter_usb_status():
    """office.py 의 Porter 상태용. STATUS_FILE 과 캐시된 빠른 연결 확인만 읽고 절대 예외를 내지 않습니다."""
    out = {
        "available": False, "active": False, "state": "idle", "udid": "", "device_name": "", "alias": "",
        "subfolder": "", "display_name": "", "status_name": "", "connected_name": "", "total": 0,
        "copied": 0, "skipped": 0, "failed": 0, "current_file": "", "updated_at": "",
        "last_error": None, "last_sync_at": None, "dry_run": False, "connected": [], "error": None,
    }
    try:
        st = _status()
        live = _status_live(st)
        out.update({
            "active": live, "state": st["state"],
            "udid": st["udid"], "device_name": st["device_name"], "alias": st["alias"],
            "subfolder": st["subfolder"], "total": st["total"], "copied": st["copied"],
            "skipped": st["skipped"], "failed": st["failed"], "current_file": st["current_file"],
            "updated_at": st["updated_at"], "last_error": st["last_error"], "last_sync_at": st["last_sync_at"],
            "dry_run": st["dry_run"],
        })
        try:
            probe = _probe_connected(timeout=FAST_CONNECTED_TIMEOUT)
        except Exception:
            probe = {"available": False, "devices": []}
        reg = _registry()
        connected = []
        for item in probe.get("devices", []) or []:
            udid = item.get("udid")
            if not udid:
                continue
            entry = reg["devices"].get(udid) if isinstance(reg["devices"].get(udid), dict) else {}
            connected.append(_device_view(udid, entry, item, reg["config"], registered=bool(entry)))
        out["connected"] = connected
        out["available"] = bool(probe.get("available"))

        # 표시 이름: 상태 파일의 기기(status_name), 연결된 첫 기기(connected_name), 지금 우선 보여 줄 이름(display_name)
        status_name = ""
        if st["udid"]:
            status_name = st["alias"] or st["device_name"] or ""
            if not status_name:
                match = next((c for c in connected if c["udid"] == st["udid"]), None)
                status_name = match["display_name"] if match else f"iPhone {udid_short(st['udid'])}"
        out["status_name"] = status_name
        out["connected_name"] = connected[0]["display_name"] if connected else ""
        if live and status_name:
            out["display_name"] = status_name
        elif connected:
            out["display_name"] = out["connected_name"]
        else:
            out["display_name"] = status_name or "iPhone"
    except Exception as exc:   # Porter 상태 계산이 대시보드 사무실 화면을 막지 않게
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------- 실행 기록·프로세스

def _runs():
    data = _read_json(RUNS_FILE, [])
    return data if isinstance(data, list) else []


def _append_run(entry):
    with _lock:
        runs = _runs()
        runs.append(entry)
        _write_json_atomic(RUNS_FILE, runs[-RUNS_MAX:])


def _is_running():
    global _proc
    with _lock:
        if _proc is not None:
            try:
                if _proc.poll() is None:
                    return True
            except Exception:
                pass
            _proc = None
    st = _status()
    return _status_live(st)


def _spawn(cmd, env):
    """복사 스크립트를 백그라운드로 띄웁니다 (테스트에서 바꿔 끼우는 지점)."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            cmd, cwd=str(pix.PROJECT_ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
    return proc


# ---------------------------------------------------------------- API

@bp.route("/api/iphone-usb/status", methods=["GET"])
def api_iphone_usb_status():
    denied = _require_admin()
    if denied:
        return denied
    force = request.args.get("refresh") == "1"
    probe = _probe_connected(force=force)
    reg = _registry()
    st = _status()
    live = _status_live(st)
    missing = _missing_tools()
    script_ok = Path(SCRIPT_PATH).is_file()
    return jsonify({
        "available": not missing and script_ok,
        "missing_tools": missing,
        "install_hint": INSTALL_HINT,
        "help": "아이폰을 USB로 연결하면 새 사진·동영상만 골라 사진 SSD로 자동 복사합니다." if script_ok else "",
        "script": {"path": str(SCRIPT_PATH), "exists": script_ok},
        "connected_devices": [
            _device_view(d["udid"], reg["devices"].get(d["udid"], {}) if isinstance(reg["devices"].get(d["udid"]), dict) else {},
                         d, reg["config"], registered=isinstance(reg["devices"].get(d["udid"]), dict))
            for d in probe.get("devices", [])
        ],
        "devices": _merged_devices(reg, probe),
        "probe_error": probe.get("error"),
        "status": dict(st, active=live),
        "running": bool(live or _is_running()),
        "recent_runs": list(reversed(_runs()[-RUNS_MAX:])),
        "recent_log": list(reversed(st["recent"][-20:])),
        "config": reg["config"],
    })


@bp.route("/api/iphone-usb/devices/<udid>", methods=["POST"])
def api_iphone_usb_device(udid):
    denied = _require_admin()
    if denied:
        return denied
    try:
        udid = validate_udid(udid)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400

    with _lock:
        reg = _registry()
        existing = reg["devices"].get(udid)
        entry = dict(existing) if isinstance(existing, dict) else {
            "alias": "", "subfolder": "", "auto_sync": True, "device_name": "",
            "last_seen": None, "last_sync_at": None, "last_copied": 0, "last_skipped": 0,
            "last_failed": 0, "last_error": None, "registered_at": _iso_now(),
        }
        try:
            if "alias" in body:
                entry["alias"] = validate_alias(body["alias"])
            if "subfolder" in body:
                subfolder = validate_subfolder(body["subfolder"])
                if subfolder:
                    entry["subfolder"] = subfolder
                else:   # 비우면 별칭(또는 UDID 앞 8자리)으로 다시 정합니다
                    entry["subfolder"] = default_subfolder(entry.get("alias"), udid)
            if "auto_sync" in body:
                if not isinstance(body["auto_sync"], bool):
                    raise ValueError("auto_sync 는 true 또는 false 여야 합니다.")
                entry["auto_sync"] = body["auto_sync"]
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if not str(entry.get("subfolder") or "").strip():
            entry["subfolder"] = default_subfolder(entry.get("alias"), udid)
        entry["updated_at"] = _iso_now()
        reg["devices"][udid] = entry
        _save_registry(reg)

    probe = _probe_connected()
    conn = next((d for d in probe.get("devices", []) if d.get("udid") == udid), None)
    return jsonify({"success": True, "device": _device_view(udid, entry, conn, reg["config"], registered=True)})


@bp.route("/api/iphone-usb/config", methods=["POST"])
def api_iphone_usb_config():
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    with _lock:
        reg = _registry()
        for key in ("enabled", "auto_sync_default"):
            if key in body:
                if not isinstance(body[key], bool):
                    return jsonify({"error": f"{key} 는 true 또는 false 여야 합니다."}), 400
                reg["config"][key] = body[key]
        _save_registry(reg)
    return jsonify({"success": True, "config": reg["config"]})


@bp.route("/api/iphone-usb/sync", methods=["POST"])
def api_iphone_usb_sync():
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    udid = body.get("udid")
    if udid is not None and udid != "":
        try:
            udid = validate_udid(udid)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    else:
        udid = ""
    dry_run = bool(body.get("dry_run"))

    reg = _registry()
    if not reg["config"].get("enabled", True):
        return jsonify({"error": "USB 자동 복사가 꺼져 있습니다. 먼저 'USB 자동 복사 켜기'를 켜 주세요."}), 409

    missing = _missing_tools()
    if missing:
        return jsonify({
            "error": f"libimobiledevice 도구가 없어 복사할 수 없습니다 (없음: {', '.join(missing)}). {INSTALL_HINT}",
            "code": "libimobiledevice_missing", "missing_tools": missing, "install_hint": INSTALL_HINT,
        }), 409

    script = Path(SCRIPT_PATH)
    if not script.is_file():
        return jsonify({"error": f"복사 스크립트를 찾을 수 없습니다: {script}"}), 409

    if _is_running():
        return jsonify({"error": "이미 USB 복사가 진행 중입니다."}), 409

    cmd = [str(script)]
    if udid:
        cmd += ["--udid", udid]
    if dry_run:
        cmd += ["--dry-run"]

    env = os.environ.copy()
    env["STATUS_FILE"] = str(STATUS_FILE)
    env["DEVICES_FILE"] = str(DEVICES_FILE)
    env["AUTO_TRIGGER"] = "0"
    env["DRY_RUN"] = "1" if dry_run else "0"
    if os.environ.get("MYAGENT_IPHONE_USB_LOCK_FILE"):
        env["LOCK_FILE"] = os.environ["MYAGENT_IPHONE_USB_LOCK_FILE"]

    try:
        proc = _spawn(cmd, env)
    except Exception as exc:
        return jsonify({"error": f"복사 작업을 시작하지 못했습니다: {exc}"}), 500

    global _proc
    with _lock:
        _proc = proc

    entry = reg["devices"].get(udid) if udid else None
    alias = entry.get("alias") if isinstance(entry, dict) else ""
    record = {"at": _iso_now(), "udid": udid, "alias": alias or "", "dry_run": dry_run, "mode": "manual"}
    try:
        _append_run(record)
    except Exception:
        pass
    return jsonify({"started": True, "udid": udid, "dry_run": dry_run, "alias": alias or ""})
