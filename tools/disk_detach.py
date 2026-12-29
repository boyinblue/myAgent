# -*- coding: utf-8 -*-
"""💾 디스크 안전 분리 — 분리 전에 디스크를 쓰는 직원·작업이 새 일을 멈추고(drain),
진행 중인 것들이 경계에서 끝나기를 기다린 뒤 자동으로 분리(unmount)합니다.

상태 파일: .runtime/disk_detach.json (환경변수 MYAGENT_DISK_DETACH_FILE 로 바꿀 수 있음)
  state           idle | draining | unmounting | detached | failed
  disk            분리하려는 매체 이름 (예: SSD · Backup · MyPassport)
  kind            data | backup — kind 가 backup 인 디스크(백업 디스크)를 분리할 때는 새 사진 업로드를 막지 않습니다
  started_at      분리를 시작한 시각 (ISO 8601, 현지 시간대)
  timeout_seconds 기다릴 최대 시간 (기본 120초, MYAGENT_DETACH_TIMEOUT_SECONDS)
  cancel_requested 사용자가 대기 중 취소를 누름
  blockers        지금 남아 있는 작업 이름들
  error           실패·시간 초과 메시지
  updated_at      마지막 갱신 시각

active() 는 draining · unmounting 일 때만 True 입니다 (분리 완료 detached·실패 failed 는 False).
blocks_uploads() 는 그 중 사진 매체(Data) 디스크를 분리할 때만 True 입니다 — 백업 디스크(Backup · MyPassport)
분리는 사진 원본을 쓰지 않으므로 사진 업로드를 막지 않습니다.
이 파일을 백그라운드 작업(photo_index·photo_ai·photo_stt·disk_backup·drive_backup·crawler 등)이
보고 새 작업을 시작하지 않거나 다음 경계에서 멈춥니다.

CLI:
  python3 tools/disk_detach.py active   # 활성(draining/unmounting)이면 exit 0, 아니면 exit 1
  python3 tools/disk_detach.py state    # 현재 상태 JSON 출력
"""

import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STORE_FILE = Path(os.environ.get("MYAGENT_DISK_DETACH_FILE")
                  or PROJECT_ROOT / ".runtime" / "disk_detach.json")
STATES = ("idle", "draining", "unmounting", "detached", "failed")
ACTIVE_STATES = ("draining", "unmounting")
KINDS = ("data", "backup")            # data: 사진 매체(SSD) · backup: 백업 디스크(Backup · MyPassport)
DEFAULT_TIMEOUT_SECONDS = 120
TIMEOUT_ENV = "MYAGENT_DETACH_TIMEOUT_SECONDS"

_lock = threading.RLock()


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _default_state():
    return {"state": "idle", "disk": None, "kind": None, "started_at": None, "timeout_seconds": None,
            "cancel_requested": False, "blockers": [], "error": None, "updated_at": None}


def _normalize(data):
    out = _default_state()
    if not isinstance(data, dict):
        return out
    state = str(data.get("state") or "idle")
    out["state"] = state if state in STATES else "idle"
    out["disk"] = data.get("disk") if isinstance(data.get("disk"), str) else None
    kind = data.get("kind")
    out["kind"] = kind if kind in KINDS else None
    out["started_at"] = data.get("started_at")
    timeout = data.get("timeout_seconds")
    try:
        out["timeout_seconds"] = float(timeout) if timeout is not None else None
    except (TypeError, ValueError):
        out["timeout_seconds"] = None
    out["cancel_requested"] = bool(data.get("cancel_requested"))
    blockers = data.get("blockers")
    out["blockers"] = [str(b) for b in blockers if str(b).strip()] if isinstance(blockers, list) else []
    out["error"] = str(data.get("error")) if data.get("error") else None
    out["updated_at"] = data.get("updated_at")
    return out


def _read_raw():
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def state():
    """현재 상태 딕셔너리 (파일이 없거나 깨졌으면 idle)."""
    return _normalize(_read_raw())


def active():
    """draining · unmounting 이면 True — 새 작업을 막고 기다리는 중."""
    return state()["state"] in ACTIVE_STATES


def should_stop():
    """백그라운드 작업의 루프가 보는 신호 (active() 와 같음)."""
    return active()


def blocks_uploads():
    """지금 사진 업로드를 막아야 하는지 — 분리 중인 디스크가 사진 매체(Data)일 때만 True.
    백업 디스크(Backup · MyPassport) 분리는 사진 원본을 쓰지 않으므로 사진 업로드를 멈추지 않습니다.
    kind 가 없는 예전 상태 파일은 안전하게 Data 디스크로 봅니다."""
    data = state()
    return data["state"] in ACTIVE_STATES and data.get("kind") != "backup"


def cancel_requested():
    data = state()
    return data["state"] in ACTIVE_STATES and bool(data["cancel_requested"])


def default_timeout_seconds():
    raw = os.environ.get(TIMEOUT_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _write(data):
    STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_FILE.with_name(f"{STORE_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def start(disk, timeout_seconds=None, kind="data"):
    """drain 시작 — draining 상태로 기록하고 active() 가 True 가 됩니다.
    kind: data(사진 매체) | backup(백업 디스크) — backup 이면 blocks_uploads() 가 False 라 사진 업로드는 계속 받습니다."""
    timeout = float(timeout_seconds) if timeout_seconds is not None else default_timeout_seconds()
    if timeout <= 0:
        timeout = DEFAULT_TIMEOUT_SECONDS
    with _lock:
        now = _now()
        data = {**_default_state(), "state": "draining", "disk": str(disk) if disk is not None else None,
                "kind": kind if kind in KINDS else "data",
                "started_at": now, "timeout_seconds": timeout, "updated_at": now}
        _write(data)
        return _normalize(data)


def update(**fields):
    """상태의 일부 필드만 바꿔 원자적으로 저장합니다."""
    with _lock:
        data = state()
        data.update(fields)
        data["updated_at"] = _now()
        _write(data)
        return _normalize(data)


def request_cancel():
    """대기 중 취소 요청. 코디네이터가 보고 clear() 합니다. 활성 상태가 아니면 False."""
    with _lock:
        data = state()
        if data["state"] not in ACTIVE_STATES:
            return False
        data["cancel_requested"] = True
        data["updated_at"] = _now()
        _write(data)
        return True


def clear():
    """idle 로 되돌립니다 (상태 파일 삭제)."""
    with _lock:
        try:
            STORE_FILE.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # 지우지 못하면 최소한 비활성 상태로 덮어씁니다
            try:
                _write(_default_state())
            except OSError:
                pass


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "state"
    if cmd == "active":
        return 0 if active() else 1
    if cmd == "state":
        print(json.dumps(state(), ensure_ascii=False))
        return 0
    if cmd == "clear":
        clear()
        return 0
    print("사용법: disk_detach.py active|state|clear", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
