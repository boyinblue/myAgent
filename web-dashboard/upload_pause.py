# -*- coding: utf-8 -*-
"""⏸ 사진 업로드 일시 중지 — 아이폰 앱(Wi-Fi) 업로드와 USB 복사가 Data 디스크에 새로 쓰지 않게 합니다.

막는 이유는 네 가지이고, 하나라도 해당하면 blocked() 가 True 입니다.
  - paused    관리자가 '업로드 일시 중지' 를 누름. 재시작해도 유지되고 '다시 받기' 를 눌러야 풀립니다.
  - detaching 디스크를 분리하는 동안만 (메모리에만 있음). 분리 도중 새 업로드가 끼어드는 것을 막습니다.
  - disk_detach_active 디스크 안전 분리(drain: draining/unmounting) 중 — 진행 중인 작업이 끝나기를 기다릴 때도
              새 업로드를 막아 분리가 끝까지 진행되게 합니다. 분리 취소·타임아웃·완료로 플래그가 풀리면 저절로 해제됩니다.
              단 사진 매체(Data) 디스크를 분리할 때만 막고, 백업 디스크(Backup · MyPassport) 분리는 사진 업로드를
              막지 않습니다(disk_detach.blocks_uploads).
  - detached  디스크를 분리해 둔 상태. 디스크가 다시 연결되면 저절로 풀리므로 blocked() 에는 넣지 않고,
              매체가 없을 때 '고장' 과 '일부러 분리함' 을 구별하는 데만 씁니다 (phone_upload).

사진 보기·분석은 막지 않습니다. 받고 있던 파일은 끝까지 받습니다.
상태 파일: .runtime/upload_pause.json (환경변수 MYAGENT_UPLOAD_PAUSE_FILE 로 바꿀 수 있음)
"""

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import disk_detach   # 💾 디스크 안전 분리(drain) 중에도 새 업로드를 막습니다

STORE_FILE = Path(os.environ.get("MYAGENT_UPLOAD_PAUSE_FILE")
                  or Path(__file__).resolve().parent.parent / ".runtime" / "upload_pause.json")
MESSAGE = "사진 업로드가 일시 중지되어 있습니다. 다시 시작하면 이어서 받습니다"

_lock = threading.RLock()
_detaching = 0


def _read():
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {"paused": bool(data.get("paused")), "since": data.get("since"), "detached": bool(data.get("detached"))}


def _update(**fields):
    with _lock:
        data = {**_read(), **fields}
        STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE_FILE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STORE_FILE)
        return data


def status():
    """{"paused": 관리자가 중지했는지, "since": 중지한 시각, "detaching": 디스크 분리 준비 중인지}"""
    data = _read()
    return {"paused": data["paused"], "since": data["since"] if data["paused"] else None,
            "detaching": disk_detach.active()}


def set_paused(paused):
    with _lock:
        if _read()["paused"] != paused:
            _update(paused=paused, since=datetime.now().astimezone().isoformat(timespec="seconds") if paused else None)
        return status()


def blocked():
    return _detaching > 0 or _read()["paused"] or disk_detach.blocks_uploads()


def is_detached():
    return _read()["detached"]


def set_detached(detached):
    with _lock:
        if _read()["detached"] != detached:
            _update(detached=detached)


@contextmanager
def detaching():
    global _detaching
    with _lock:
        _detaching += 1
    try:
        yield
    finally:
        with _lock:
            _detaching -= 1
