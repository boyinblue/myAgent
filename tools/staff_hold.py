# -*- coding: utf-8 -*-
"""사무실 직원의 일시 정지·퇴근 기록. 대시보드가 쓰고, 백그라운드 작업(별도 프로세스)이 한 장마다 읽어 스스로 멈춥니다.

  pause  '부르기' 를 누를 때까지 쉼
  off    다음 오전 8시까지 쉼 (그전에 부르면 바로 출근)

작업을 강제로 끝내지 않으므로 하던 사진·동영상은 마저 저장되고, 남은 일은 다시 시작할 때 이어서 합니다.
파일: .runtime/staff_hold.json (환경변수 MYAGENT_STAFF_HOLD_FILE 로 바꿀 수 있음)
"""

import json
import os
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

STORE_FILE = Path(os.environ.get("MYAGENT_STAFF_HOLD_FILE")
                  or Path(__file__).resolve().parent.parent / ".runtime" / "staff_hold.json")
KEYS = ("face", "pixel", "scribe", "reel", "cloud")   # 대기 일감을 하나씩 처리해 중간에 멈출 수 있는 직원
MODES = ("pause", "off")
WORK_HOUR = 8

_lock = threading.Lock()


def _now():
    return datetime.now().astimezone()


def _read():
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data):
    STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_FILE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def get(key):
    """쉬는 중이면 {"mode", "since", "until"}, 아니면 None. 퇴근 시간이 지났으면 None."""
    hold = _read().get(key)
    if not isinstance(hold, dict) or hold.get("mode") not in MODES:
        return None
    if hold["mode"] == "off":
        try:
            if _now() >= datetime.fromisoformat(hold["until"]):
                return None
        except (KeyError, TypeError, ValueError):
            return None
    return hold


def held(key):
    return get(key) is not None


def hold(key, mode):
    if key not in KEYS or mode not in MODES:
        raise ValueError("멈출 수 없는 직원이거나 잘못된 동작입니다")
    now = _now()
    until = None
    if mode == "off":
        until = now.replace(hour=WORK_HOUR, minute=0, second=0, microsecond=0)
        if until <= now:
            until += timedelta(days=1)
        until = until.isoformat(timespec="seconds")
    entry = {"mode": mode, "since": now.isoformat(timespec="seconds"), "until": until}
    with _lock:
        _write({**_read(), key: entry})
    return entry


def release(key):
    """쉬는 것을 풉니다. 쉬고 있었으면 True."""
    with _lock:
        data = _read()
        if key not in data:
            return False
        was_held = held(key)
        del data[key]
        _write(data)
        return was_held


def main(argv=None):
    """셸 스크립트용: `staff_hold.py held <key>` → 쉬는 중이면 exit 0, 아니면 exit 1."""
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else ""
    key = argv[1] if len(argv) > 1 else ""
    if cmd == "held" and key in KEYS:
        return 0 if held(key) else 1
    if cmd == "get" and key in KEYS:
        print(json.dumps(get(key), ensure_ascii=False))
        return 0
    print("사용법: staff_hold.py held|get <" + "|".join(KEYS) + ">", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
