# -*- coding: utf-8 -*-
"""대시보드 '사무실' API: 이 PC에서 도는 서비스를 직원으로 보여주기 위한 작업 상태.

자리를 누르면 POST /api/office/call 로 직원을 부릅니다. 할 일이 있으면 그 서비스를 시작하고,
없으면 와서 자다가 5분 뒤 퇴근합니다.

상태는 세 가지입니다.
  working  지금 작업 중 (또는 방금 끝남)
  sleeping 작업이 끝나고 NAP_SECONDS(5분)가 지나지 않음 → 자리에서 취침
  off      그 뒤로도 작업이 없음 → 퇴근

마지막 작업 시각은 각 서비스가 남기는 기록(잠금 파일·로그·DB)에서 읽으므로
대시보드를 재시작하거나 아무도 보고 있지 않았어도 상태가 이어집니다.

대기 작업 자동 출근 워처(register_office_routes 가 띄우는 데몬 스레드, 1분 주기):
  아직 스캔하지 않은 인물 사진(Face)·음성 인식하지 않은 동영상(Scribe)·분석하지 않은 사진(Pixel)이
  남아 있으면 대시보드가 스스로 출근시킵니다. 한 번 점검에 최대 한 명만 새로 깨워 GPU 부담을 줄이고,
  PC 가 깨어 있으면 다음 점검(1분)마다 마지막으로 깨운 직원 다음 순서부터 돌아 이어서 출근시킵니다.
  DASHBOARD_OFFICE_AUTO_DISPATCH=0 이거나 단위 테스트 실행 중이면 띄우지 않습니다.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, jsonify, request

import access_log
import backup
import crawl_runner
import disk_backup
import disk_detach
import disks
import drive_backup
import external_access
import faces
import ip_block
import photo_ai
import photo_faces
import photo_index as pix
import photo_share
import photo_stt
import photos
import staff_hold
import storage_overflow
import upload_pause
import wol
import iphone_usb

NAP_SECONDS = 5 * 60       # 작업이 끝난 뒤 자리에서 자는 시간
LINGER_SECONDS = 20        # 몇 초 만에 끝나는 작업도 화면에 보이도록, 끝난 뒤 이만큼은 작업 중으로 봅니다
CACHE_SECONDS = 2
FACE_PROGRESS_CACHE_SECONDS = 20   # Face 팝업 '전체 진행' 집계 캐시 (사진이 많아 무거운 쿼리를 20초에 한 번만)
REEL_PROGRESS_CACHE_SECONDS = 20   # Reel 팝업 '전체 진행' 집계 캐시 (변환 대상 확인을 20초에 한 번만)
HANDOFF_MAX = 20           # 3D 사무실 전달 애니메이션용 최근 전달 기록 개수
TRANSCODE_LOG = pix.PROJECT_ROOT / "logs" / "video_transcode.log"
VIDEO_COMPAT_DIR = pix.PROJECT_ROOT / ".runtime" / "video_compat"

# 💾 디스크 안전 분리 — 분리 버튼을 누르면 곧바로 unmount 하지 않고, 먼저 drain 플래그(disk_detach)를 켜서
# 진행 중인 작업들이 새 일을 멈추게 한 뒤 상태가 0이 되면 자동으로 분리합니다. 대기 중 취소·시간 초과 처리도 여기서 합니다.
DETACH_POLL_SECONDS = 1.0          # blocker 재확인 간격 (1~2초)
WSL_TOSHIBA_LOCK = Path.home() / ".local" / "state" / "wsl_toshiba_backup.lock"
WSL_TOSHIBA_LOG = Path.home() / "logs" / "wsl_toshiba_backup.log"
_detach_lock = threading.Lock()
_detach_thread = None
_detach_wake = threading.Event()

bp = Blueprint("office", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
GUARD_LEVEL_LABELS = {"alert": "경계", "watching": "감시 중", "idle": "대기"}
GUARD_ALERT_WINDOW_SECONDS = 3600       # 최근 1시간 안에 자동 차단·차단 발생 → 경계
GUARD_LOOKBACK_SECONDS = 24 * 3600      # 최근 24시간 시도·차단 집계
GUARD_RECENT_LIMIT = 5                   # 팝업에 보여 줄 최근 차단 IP 최대 건수
GUARD_CALL_MESSAGE = "보안관은 외부 접속을 자동으로 감시합니다. 설정 → 🌐 외부 접속 알림에서 알림·자동 차단을 바꿀 수 있습니다."


def _admin_required():
    # admin_required: true 는 office.js 가 로그인 창을 띄우는 데 쓰는 기존 표시이고,
    # code: "admin_required" 는 모든 API 가 함께 돌려주는 공통 표시입니다.
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required", "admin_required": True}), 403


_cache = {"at": 0.0, "data": None}
_face_progress_cache = {"key": None, "at": 0.0, "data": None}
_face_progress_lock = threading.Lock()
_reel_progress_cache = {"key": None, "at": 0.0, "data": None}
_reel_progress_lock = threading.Lock()
_seen_busy = {}            # 직원 -> 마지막으로 작업 중인 것을 본 시각 (기록이 남지 않는 작업 보완)
_called = {}               # 직원 -> 화면에서 부른 시각
_medium = {"at": 0.0, "ok": True, "storage": []}
_lock = threading.Lock()
_handoffs = deque(maxlen=HANDOFF_MAX)   # 최근 전달 이벤트 (포터 -> 픽셀·스크리베), 최신이 오른쪽
_handoff_seq = 0


def register_office_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
    # 대시보드가 살아 있는 동안 미스캔 인물 사진(Face)·미변환 동영상(Scribe) 대기분을 주기적으로
    # 확인해 자동으로 출근시킵니다 (테스트·DASHBOARD_OFFICE_AUTO_DISPATCH=0 이면 안 띄움)
    start_auto_dispatch_watcher(app)
    # 대시보드가 재시작됐을 때 남아 있던 디스크 분리 대기(draining/unmounting)를 이어 갑니다 (테스트 실행 중에는 안 함)
    if not _running_under_test_runner():
        try:
            resume_disk_detach()
        except Exception:
            pass


# ---------------------------------------------------------------- 기록 읽기

def _proc_locked(path):
    """/proc/locks 로 flock 여부를 봅니다. 잠금을 직접 시도하지 않으므로 막 시작하는 작업을 방해하지 않습니다.
    /proc/locks 가 없으면(Windows) None."""
    try:
        st = path.stat()
        key = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
        with open("/proc/locks", encoding="ascii", errors="replace") as fh:
            return any(key in line.split() for line in fh)
    except FileNotFoundError:
        return False if os.path.exists("/proc/locks") else None
    except (OSError, AttributeError):
        return None


def _is_locked(path, fallback):
    held = _proc_locked(path)
    if held is None:
        return bool(fallback())
    if held:  # 다른 화면이 실행 여부를 확인하느라 순간적으로 잡은 잠금은 무시합니다
        time.sleep(0.05)
        held = _proc_locked(path)
    return bool(held)


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _epoch(value):
    # 스크립트가 남기는 date %z 표기(+0900)처럼 콜론 없는 오프셋도 datetime.fromisoformat 이
    # 읽을 수 있게 맞춥니다 (예전 파이썬은 +09:00 형식만 받습니다)
    raw = str(value).strip().replace("Z", "+00:00")
    raw = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", raw)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    return dt.timestamp()


_DONE_OF = re.compile(r"^\[\*\] (\d+)/(\d+)")                                             # [*] 40/275 완료 40 (...)
_TOTAL = re.compile(r"^\[\*\] .*?(\d+)(?:장|개) (?:분석|음성 인식|H\.264 변환|만들기)")     # 시작할 때 적는 전체 개수
_CHECKED = re.compile(r"^\[\*\] (\d+)개 확인")                                             # 사진 스캔
_STARTED = re.compile(r"^\[\*\] \d{4}-\d\d-\d\dT\S+ \S+ 시작")
# Reel(동영상 변환): "[*] [3/88] 변환 중: 이름 (1분 12초)" / "[+] [3/88] 완료: 이름 (12.3초)"
_REEL = re.compile(r"^\[[*+]\] \[(\d+)/(\d+)\] (?:변환 중|완료): (.+)$")
_REEL_SUFFIX = re.compile(r" \((?:\d+:\d{2}|\d+분 \d+초|\d+(?:\.\d+)?초)\)$")


def _progress(path, size=16384, limit=60):
    """로그에서 이번 작업의 진행률만 짧게 ("40/275 (15%)"). 안내·오류 줄은 길어서 보여주지 않습니다.

    동영상 변환은 지금 바꾸는(또는 방금 마친) 파일 이름을 진행 건수와 함께 보여 주고,
    길면 limit 글자 안에서 잘라 … 를 붙입니다."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if m := _DONE_OF.match(line):
            done, total = int(m[1]), int(m[2])
            return f"{done:,}/{total:,} ({done * 100 // max(total, 1)}%)"
        if m := _REEL.match(line):
            n, total = int(m[1]), int(m[2])
            name = _REEL_SUFFIX.sub("", m[3])
            detail = f"{n:,}/{total:,} ({n * 100 // max(total, 1)}%) · {name}"
            return detail if len(detail) <= limit else detail[:limit - 1].rstrip() + "…"
        if m := _TOTAL.match(line):
            return f"0/{int(m[1]):,} (0%)"
        if m := _CHECKED.match(line):
            return f"{int(m[1]):,}개 확인"
        if _STARTED.match(line):
            break
    return "준비 중"


def _tail_line(path, size=8192, limit=40):
    """로그에서 '[' 로 시작하는 마지막 줄 (진행률이 없는 크롤러용). 주소는 빼고 짧게 자릅니다."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    line = next((l for l in reversed(lines) if l.startswith("[")), "")
    text = re.sub(r"\s*\(?https?://\S+", "", line.partition("]")[2]).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def invalidate_disk_cache():
    """디스크 구성이 바뀌었을 때(Backup 디스크 설정 저장·디스크 제어) 디스크 줄 캐시를 즉시 비웁니다.

    backup.py 가 설정 저장 직후 호출합니다 (office 가 backup 을 import 하므로 backup 에서는 늦게 import).
    """
    _medium["at"] = 0.0
    _cache["at"] = 0.0


# 사진 매체(data1)·Backup(backup1)·MyPassport 외에 대시보드에 함께 보여 줄 저장장치들 (config.json photo_index 섹션).
# section 은 photo_index.<section>, role 은 화면 동작(분리 확인 문구·차단 작업) 구분입니다.
#   Videos  = data2 (photo_index.videos) · Backup2 = backup2 SD카드(photo_index.backup_sd) · Toshiba = Toshiba 3TB
EXTRA_DISKS = (
    {"name": "Videos", "section": "videos", "role": "videos", "note": ""},
    {"name": "Backup2", "section": "backup_sd", "role": "backup", "note": ""},
    {"name": "Toshiba", "section": "toshiba", "role": "archive", "note": "백업 시에만 켜짐 (noauto)"},
)
_EXTRA_DISK_BY_NAME = {spec["name"]: spec for spec in EXTRA_DISKS}

# 화면에 보여 주는 상태 이름. standby 는 회전 디스크(HDD)면 '절전', 그 외에는 '꺼짐 · 쓰면 켜짐'.
DISK_STATE_LABELS = {"on": "켜짐", "off": "분리됨", "absent": "미연결", "unset": "준비 안 됨"}


def _disk_state_label(state, media_type=None):
    if state == "standby":
        return "절전" if media_type == "HDD" else "꺼짐 · 쓰면 켜짐"
    return DISK_STATE_LABELS.get(state, "")


def _load_extra_disk(spec):
    """photo_index.<section> 설정 (없으면 빈 설정)."""
    try:
        cfg = getattr(disks, f"load_{spec['section']}_config")() or {}
    except Exception:
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _extra_usage(name):
    """EXTRA_DISKS 항목 하나의 저장장치 자리 (_backup_usage). 설정(path)이 없으면 None."""
    spec = _EXTRA_DISK_BY_NAME.get(name)
    if not spec:
        return None
    extra = _load_extra_disk(spec)
    if not (extra.get("path") or "").strip():   # 설정한 저장장치만 표시합니다
        return None
    return _backup_usage(extra, spec["name"], role=spec["role"], note=spec.get("note", ""))


def _medium_connected():
    """사진 매체(Data 디스크)가 하나라도 연결돼 있는지 (15초 캐시). Backup 디스크는 세지 않습니다."""
    if time.time() - _medium["at"] > 15:
        cfg = pix.load_config()
        data = [_usage(m, i) for i, m in enumerate(cfg["media"])]
        _medium["ok"] = any(s["connected"] for s in data)
        # 표시 순서: data1(사진 매체) → data2(Videos) → backup1(Backup) → backup2(Backup2) → MyPassport → Toshiba 3TB
        # data2 가 사진 매체(media)로 등록돼 있으면 같은 경로의 Videos 카드는 겹치므로 건너뜁니다
        media_paths = {_clean_mount_path(m.get("path")) for m in cfg["media"] if isinstance(m, dict)} - {""}
        storage = list(data)
        for item in (_extra_usage("Videos"), _backup_usage(cfg.get("backup")), _extra_usage("Backup2")):
            if item and not (item.get("role") == "videos" and _clean_mount_path(item.get("path")) in media_paths):
                storage.append(item)
        second = disks.load_backup2_config()
        if second["path"]:   # 2차 백업 디스크는 설정했을 때만 보여 줍니다
            storage.append(_backup_usage(second, "MyPassport"))
        toshiba = _extra_usage("Toshiba")
        if toshiba:
            storage.append(toshiba)
        _medium["storage"] = storage
        _medium["at"] = time.time()
    return _medium["ok"]


def disk_label(m, index):
    """화면에 보이는 디스크 이름. 첫 사진 매체는 'Data' (설정의 label 로 바꿀 수 있음).
    설정의 name 은 사진 DB 가 디스크를 알아보는 이름이라 바꾸지 않고 그대로 둡니다 (바꾸면 전부 다시 색인)."""
    return (m.get("label") or "").strip() or ("Data" if index == 0 else m.get("name") or f"디스크 {index + 1}")


def _usage(m, index=0):
    """사진 매체(Data 디스크)의 용량. 연결되지 않았으면 SD카드의 용량을 잘못 보여주지 않도록 비워 둡니다."""
    info = {"name": m.get("name") or "SSD", "label": disk_label(m, index), "role": "data",
            "path": m.get("path") or "", "connected": pix.check_medium(m)[0],
            "total": None, "used": None, "free": None, "media_type": None, "media_label": None,
            "sleepable": False, "note": ""}
    info["state"], mount = disks.state(m)
    info["auto"] = mount["auto"]   # 안 쓰면 저절로 꺼지는 디스크
    info["usb"] = disks.usb_link(m)
    if info["state"] != "absent":
        info.update(disks.media_info(disks.device_for(m, mount)))
    info["sleepable"] = info.get("media_type") == "HDD"   # 끄기(sleep)는 회전을 멈출 수 있는 HDD 만 지원합니다
    info["state_label"] = _disk_state_label(info["state"], info.get("media_type"))
    if info["connected"]:
        try:
            info.update(disks.usage(m) or {})
        except OSError:
            info["connected"] = False
    return info


def _backup_usage(b, name="Backup", role="backup", note=""):
    """Backup · Backup2 · MyPassport · Videos · Toshiba 디스크 자리 (config.json photo_index 의 각 섹션: {"path", "fs_uuid"}).
    여기서는 연결 상태와 용량만 조용히 보여 주며, 마운트되지 않은 디스크는 절대 깨우지 않습니다."""
    b = {**(b or {}), "name": name}   # name: 저절로 꺼지는 디스크의 용량을 저장해 두는 이름 (disks.usage)
    info = {"name": name, "label": (b.get("label") or "").strip() or name, "role": role, "note": note or "",
            "path": (b.get("path") or "").strip(),
            "configured": bool((b.get("path") or "").strip()), "connected": False,
            "state": "unset", "state_label": DISK_STATE_LABELS["unset"], "auto": False,
            "total": None, "used": None, "free": None,
            "media_type": None, "media_label": None, "sleepable": False}
    if not info["configured"]:
        return info
    try:
        info["state"], mount = disks.state(b)
        info["auto"] = mount["auto"]
        info["usb"] = disks.usb_link(b)
        if role == "archive":
            # 3TB 백업 전용 디스크는 noauto 라 평소 마운트가 안 된 상태(off)가 정상이다 — 장착돼 있으면 조용히 '절전'으로 보여 줍니다
            info["connected"] = info["state"] != "absent"
        else:
            info["connected"] = info["state"] in ("on", "standby")
        if info["state"] != "absent":
            info.update(disks.media_info(disks.device_for(b, mount)))
        info["sleepable"] = info.get("media_type") == "HDD"   # 끄기(sleep)는 회전을 멈출 수 있는 HDD만
        info["state_label"] = "절전" if role == "archive" and info["state"] == "off" else _disk_state_label(info["state"], info.get("media_type"))
        if info["connected"]:
            info.update(disks.usage(b) or {})
    except OSError:
        info["connected"] = False
    return info


def _storage():
    try:
        _medium_connected()
    except Exception:   # 설정 파일이 깨져도 직원 상태는 보여줍니다
        return []
    return _medium["storage"]


def _wsl_toshiba_running():
    """WSL Toshiba 백업 스크립트가 도는지 — ~/.local/state/wsl_toshiba_backup.lock flock 으로 확인합니다."""
    try:
        return _is_locked(WSL_TOSHIBA_LOCK, lambda: False)
    except Exception:
        return False


def _face_scan_running():
    try:
        return bool((faces.get_scan_state() or {}).get("running"))
    except Exception:
        return False


def _storage_overflow_running():
    try:
        return bool(storage_overflow.is_running())
    except Exception:
        return False


def _photo_media_names():
    """config.json 사진 매체(photo_index.media) 이름들."""
    try:
        media = pix.load_config().get("media") or []
    except Exception:
        return set()
    return {m.get("name") for m in media if isinstance(m, dict) and m.get("name")}


def _data_disk(m):
    """사진 원본이 계속 쓰이는 Data 디스크(config.json photo_index.media 의 사진 매체)인지.
    Backup · MyPassport 같은 백업 디스크는 Data 디스크가 아닙니다 — 분리된 뒤 업로드 일시 중지 표시(upload_pause.detached)도
    Data 디스크에만 적용합니다."""
    name = (m or {}).get("name")
    if name:
        return name in _photo_media_names()
    try:   # 이름을 모르면 예전처럼 '저절로 꺼지지 않는 디스크 = Data' 로 봅니다
        return not disks.mount_info(m["path"])["auto"]
    except Exception:
        return True


def _is_backup_disk(m):
    """Backup · MyPassport 같은 백업 디스크인지 (Data 사진 매체가 아닌 디스크)."""
    return not _data_disk(m)


def _disk_by_name(name):
    """이름으로 디스크 설정 찾기 — 사진 매체(media) 와 1·2차 백업 디스크(Backup · MyPassport).
    사진 매체는 설정 항목 그대로, 백업 디스크는 {label, path, fs_uuid, name} 으로 돌려줍니다. 없으면 None."""
    key = str(name or "").strip()
    if not key:
        return None
    try:
        media = pix.load_config().get("media") or []
    except Exception:
        media = []
    for m in media:
        if isinstance(m, dict) and m.get("name") == key:
            return m
    for spec in EXTRA_DISKS:
        if key != spec["name"]:
            continue
        cfg = _load_extra_disk(spec)
        if (cfg.get("path") or "").strip():
            return {**cfg, "name": spec["name"]}
    for disk_name, getter in (("Backup", disks.load_backup_config), ("MyPassport", disks.load_backup2_config)):
        if key != disk_name:
            continue
        try:
            cfg = getter() or {}
        except Exception:
            cfg = {}
        if (cfg.get("path") or "").strip():
            return {**cfg, "name": disk_name}
    return None


def _disk_blockers(m, action):
    """끄면 안 되는, 지금 돌고 있는 작업 이름들. 여기 없는 것(파일 공유로 열어 둔 파일 등)은 마운트 해제가 실패해 알 수 있습니다."""
    if action == "on":
        return []
    disk_name = (m or {}).get("name")
    if disk_name == "Toshiba":   # 3TB 백업 대상: 3TB 로컬 백업만 막습니다
        jobs = [("WSL Toshiba 백업", WSL_TOSHIBA_LOCK)]
        return [name for name, path in jobs if _is_locked(path, lambda path=path: pix._lock_holder(path))]
    if disk_name == "Videos":   # 동영상 보관 SSD: 이 디스크를 읽을 수 있는 작업만 막습니다
        jobs = [("사진 스캔", pix.SCAN_LOCK), ("동영상 변환", pix.TRANSCODE_LOCK),
                ("WSL Toshiba 백업", WSL_TOSHIBA_LOCK)]
        return [name for name, path in jobs if _is_locked(path, lambda path=path: pix._lock_holder(path))]
    if _is_backup_disk(m):   # Backup · MyPassport: 이 디스크에 쓰는 백업(SD카드 백업)만 막습니다
        jobs = [("SD카드 백업", disk_backup.LOCK)]
        return [name for name, path in jobs if _is_locked(path, lambda path=path: pix._lock_holder(path))]
    data_disk = _data_disk(m)
    jobs = [("사진 스캔", pix.SCAN_LOCK)]
    if data_disk:   # Data 디스크: 사진 작업이 계속 쓰는 디스크
        jobs += [("AI 사진 분석", photo_ai.AI_LOCK), ("동영상 음성 인식", photo_stt.STT_LOCK),
                 ("동영상 변환", pix.TRANSCODE_LOCK), ("SD카드 백업", disk_backup.LOCK),
                 ("Drive 백업", drive_backup.LOCK), ("크롤러", crawl_runner.LOCK_PATH),
                 ("WSL Toshiba 백업", WSL_TOSHIBA_LOCK)]
    names = [name for name, path in jobs if _is_locked(path, lambda path=path: pix._lock_holder(path))]
    if data_disk:
        if _face_scan_running():
            names.append("얼굴 스캔")
        if _storage_overflow_running():
            names.append("저장공간 정리")
        uploads = _uploads()
        if uploads["receiving"]:
            names.append(f"사진 업로드 {uploads['receiving']}개")
        if uploads["usb_running"]:
            names.append("아이폰 USB 복사")
    return names


def _uploads():
    """사진 업로드 상태: 일시 중지 여부와, 지금 받고 있는 것 (중지해도 받던 파일은 끝까지 받음)."""
    import phone_upload   # phone_upload 가 이 모듈을 import 하므로 쓸 때 가져옵니다
    return {**upload_pause.status(), "receiving": phone_upload.upload_activity()["in_flight"],
            "usb_running": bool(iphone_usb._is_running())}


# ---------------------------------------------------------------- ☁️ Cloud 백업 정지 (SIGTERM)
# 실행 중인 백업 서비스에 systemctl --user stop --no-block 으로 안전 정지(SIGTERM)를 요청합니다.
# (kill -9 는 쓰지 않고, --no-block 이라 요청만 보내고 바로 돌아옵니다.)
CLOUD_BACKUP_UNITS = {
    "disk_backup": ("myagent-disk-backup.service", "SD카드 백업"),
    "drive_backup": ("myagent-drive-backup.service", "Google Drive 백업"),
    "wsl_toshiba": ("wsl-toshiba-backup.service", "PC 외장하드 백업"),
}
CLOUD_JOB_UNIT = "myagent-drive-job.service"   # 사무실에서 Cloud 를 부르면 바로 뜨는 임시 유닛 (SD카드 → Drive)
CLOUD_STOP_TARGETS = ("all",) + tuple(CLOUD_BACKUP_UNITS)
DETACH_BACKUP_BLOCKERS = ("SD카드 백업", "Drive 백업", "WSL Toshiba 백업")   # 디스크 분리할 때 먼저 정지시킬 백업
SYSTEMCTL_TIMEOUT = 5


def _systemctl_user(*args):
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                              timeout=SYSTEMCTL_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def _unit_active(unit):
    """systemd 사용자 유닛이 실행 중인가 (oneshot 이 도는 동안은 activating)."""
    r = _systemctl_user("is-active", unit)
    if r is None:
        return False
    return (getattr(r, "stdout", "") or "").strip() in ("active", "activating", "reloading")


def _cloud_target_running(target):
    """해당 백업이 지금 도는지 — 잠금 파일 또는 systemd 유닛 상태로 확인합니다."""
    if target == "disk_backup":
        return _is_locked(disk_backup.LOCK, lambda: False) or _unit_active(CLOUD_BACKUP_UNITS["disk_backup"][0])
    if target == "drive_backup":
        return _is_locked(drive_backup.LOCK, lambda: False) or _unit_active(CLOUD_BACKUP_UNITS["drive_backup"][0])
    if target == "wsl_toshiba":
        return _wsl_toshiba_running() or _unit_active(CLOUD_BACKUP_UNITS["wsl_toshiba"][0])
    return False


def stop_cloud_backups(target="all"):
    """실행 중인 Cloud 백업에 안전 정지(SIGTERM)를 요청하고, 요청한 목록을 돌려줍니다.
    target: all | disk_backup | drive_backup | wsl_toshiba. 실행 중인 것이 없으면 []"""
    if target not in CLOUD_STOP_TARGETS:
        raise ValueError("그런 백업이 없습니다")
    keys = list(CLOUD_BACKUP_UNITS) if target == "all" else [target]
    stopped = []
    for key in keys:
        if not _cloud_target_running(key):
            continue
        unit, label = CLOUD_BACKUP_UNITS[key]
        units = [unit]
        lock = {"disk_backup": disk_backup.LOCK, "drive_backup": drive_backup.LOCK}.get(key)
        # 사무실에서 Cloud 를 불러 뜬 임시 유닛(myagent-drive-job)이 같은 잠금을 잡고 있으면 함께 멈춥니다
        if lock is not None and _is_locked(lock, lambda: False):
            units.append(CLOUD_JOB_UNIT)
        requested, failed = [], []
        for u in units:
            r = _systemctl_user("stop", "--no-block", u)
            if r is not None and getattr(r, "returncode", 1) == 0:
                requested.append(u)
            else:
                failed.append(u)
        item = {"target": key, "label": label, "unit": unit, "units": requested, "ok": not failed}
        if failed:
            item["failed"] = failed
        stopped.append(item)
    return stopped


def _stop_detach_backups(m):
    """디스크 분리를 막고 있는 백업(rclone·rsync)이 있으면 안전 정지(SIGTERM)를 한 번 요청합니다.
    백업 디스크(Backup · MyPassport) 분리면 SD카드 백업만, Data 디스크 분리면 실행 중인 Cloud 백업 전부를 멈춥니다."""
    try:
        blockers = _disk_blockers(m, "detach")
    except Exception:
        return []
    if not any(name in DETACH_BACKUP_BLOCKERS for name in blockers):
        return []
    disk_name = (m or {}).get("name")
    if disk_name in ("Toshiba", "Videos"):   # 3TB 디스크와 그 원본(동영상 SSD)은 3TB 로컬 백업을 멈춥니다
        target = "wsl_toshiba"
    else:
        target = "disk_backup" if _is_backup_disk(m) else "all"
    try:
        return stop_cloud_backups(target)
    except Exception:
        return []


@bp.route("/api/uploads/pause", methods=["POST"])
def api_uploads_pause():
    """사진 업로드 일시 중지·다시 받기 (관리자). body: {paused: true|false}"""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("paused"), bool):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    upload_pause.set_paused(body["paused"])
    _cache["at"] = 0.0
    return jsonify({"success": True, "uploads": _uploads()})


def _control_disk(m, action):
    """(막는 작업 이름들). 디스크 켜기/끄기는 지금 하는 작업이 없으면 바로 실행합니다."""
    blockers = _disk_blockers(m, action)
    if not blockers:
        disks.control(m, action)
        if action == "on" and _data_disk(m):   # Data 디스크가 돌아오면 '분리됨' 표시를 풉니다 (백업 디스크는 무관)
            upload_pause.set_detached(False)
    return blockers


def _detach_view():
    """UI · /api/office 에 내려 줄 분리 상태 (경과·남은 초 포함)."""
    st = disk_detach.state()
    if st["state"] not in disk_detach.ACTIVE_STATES and st["state"] not in ("detached", "failed"):
        st["state"] = "idle"
    started = _epoch(st.get("started_at")) if st.get("started_at") else 0.0
    timeout = st.get("timeout_seconds")
    active = st["state"] in disk_detach.ACTIVE_STATES
    elapsed = max(0, int(time.time() - started)) if active and started else 0
    remaining = max(0, int(round(float(timeout) - elapsed))) if active and timeout else 0
    return {**st, "elapsed_seconds": elapsed, "remaining_seconds": remaining}


def run_detach_loop(m):
    """디스크 분리 코디네이터: drain(draining) → blocker 0 → unmounting → disks.control(m, "detach").
    취소→플래그 해제(디스크 유지), 시간 초과→failed 표기·drain 해제. 이미 성공한 분리는 취소가 와도 되돌리지 않습니다."""
    st = disk_detach.state()
    if st["state"] not in disk_detach.ACTIVE_STATES:
        return st["state"]
    started = _epoch(st.get("started_at")) or time.time()
    timeout = float(st.get("timeout_seconds") or disk_detach.default_timeout_seconds())
    deadline = started + timeout
    last_error = st.get("error")
    _stop_detach_backups(m)   # 실행 중인 백업(rclone·rsync)이 있으면 안전 정지(SIGTERM)를 요청합니다 (한 번)
    while True:
        if disk_detach.cancel_requested():
            disk_detach.clear()
            return "cancelled"
        now = time.time()
        if now >= deadline:
            blockers = _disk_blockers(m, "detach")
            reason = f"{int(round(timeout))}초 안에 분리하지 못했습니다"
            detail = ", ".join(blockers) if blockers else (last_error or "")
            disk_detach.update(state="failed", blockers=blockers, cancel_requested=False,
                               error=reason + (f": {detail}" if detail else ""))
            return "failed"
        blockers = _disk_blockers(m, "detach")
        if blockers:
            disk_detach.update(state="draining", blockers=blockers, error=None)
            _detach_wake.wait(min(DETACH_POLL_SECONDS, max(0.01, deadline - time.time())))
            _detach_wake.clear()
            continue
        # 막는 작업이 없습니다 → 마운트 해제 시도
        disk_detach.update(state="unmounting", blockers=[], error=None)
        try:
            disks.control(m, "detach")
        except disks.DiskError as exc:
            last_error = str(exc)
            blockers = _disk_blockers(m, "detach")
            if time.time() >= deadline:
                disk_detach.update(state="failed", blockers=blockers, cancel_requested=False,
                                   error=f"{int(round(timeout))}초 안에 분리하지 못했습니다: {last_error}")
                return "failed"
            # 사용 중(열어 둔 파일·프로세스 등)이면 남은 시간 동안 다시 시도합니다
            disk_detach.update(state="draining", blockers=blockers, error=last_error)
            _detach_wake.wait(min(DETACH_POLL_SECONDS, max(0.01, deadline - time.time())))
            _detach_wake.clear()
            continue
        # 성공 — unmount 중에 취소가 왔더라도 이미 분리된 것은 되돌리지 않고 detached 로 보고합니다
        if _data_disk(m):   # Data 사진 디스크만 '분리됨 — 업로드 멈춤'. 백업 디스크 분리(upload_pause.detached)는 무관합니다
            upload_pause.set_detached(True)
        disk_detach.update(state="detached", blockers=[], error=None, cancel_requested=False)
        invalidate_disk_cache()
        photos.forget_mounts()
        return "detached"


def _detach_worker(m):
    global _detach_thread
    try:
        run_detach_loop(m)
    except Exception as exc:   # 예상 못 한 오류에도 drain 이 영원히 남지 않게 failed 로 정리
        try:
            disk_detach.update(state="failed", error=f"{type(exc).__name__}: {exc}", cancel_requested=False)
        except Exception:
            pass
    finally:
        with _detach_lock:
            _detach_thread = None
        invalidate_disk_cache()
        _cache["at"] = 0.0


def _start_detach_coordinator(m):
    global _detach_thread
    with _detach_lock:
        if _detach_thread is not None and _detach_thread.is_alive():
            return _detach_thread
        _detach_wake.clear()
        thread = threading.Thread(target=_detach_worker, args=(m,), name="disk-detach", daemon=True)
        _detach_thread = thread
        thread.start()
        return thread


def wait_detach_idle(timeout=3.0):
    """코디네이터 스레드가 끝날 때까지 기다립니다 (테스트·취소 응답용)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _detach_lock:
            thread = _detach_thread
        if thread is None or not thread.is_alive():
            return True
        time.sleep(0.01)
    return False


def resume_disk_detach():
    """대시보드 시작 시 남아 있는 draining/unmounting 상태를 이어 갑니다.
    이미 off(분리됨)면 detached 로 마무리하고, 아니면 코디네이터를 다시 띄웁니다."""
    st = disk_detach.state()
    if st["state"] not in disk_detach.ACTIVE_STATES:
        return None
    try:
        m = _disk_by_name(st.get("disk"))
    except Exception:
        m = None
    if m is None:
        disk_detach.clear()
        return None
    try:
        disk_state = disks.state(m)[0]
    except Exception:
        disk_state = None
    if disk_state == "off":
        if _data_disk(m):
            upload_pause.set_detached(True)
        disk_detach.update(state="detached", blockers=[], error=None, cancel_requested=False)
        invalidate_disk_cache()
        photos.forget_mounts()
        return "detached"
    if st["state"] == "unmounting":
        disk_detach.update(state="draining")
    return _start_detach_coordinator(m)


@bp.route("/api/disks", methods=["POST"])
def api_disk_control():
    """디스크 켜기/끄기 (관리자). body: {name: "SSD"|"Backup"|"MyPassport", action: "on"|"sleep"|"detach"}
    detach 는 비동기: 먼저 drain(disk_detach)을 켜고 202 Accepted 로 돌려준 뒤, 진행 중 작업이 끝나면 자동으로 분리합니다.
    백업 디스크(Backup · MyPassport)도 같은 API 로 켜기·분리하며, 백업 디스크 분리는 사진 업로드를 막지 않습니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = request.get_json(silent=True) or {}
    m = _disk_by_name(body.get("name"))
    action = body.get("action")
    if m is None or action not in disks.ACTIONS:
        return jsonify({"error": "잘못된 요청입니다"}), 400
    if action == "detach":
        current = disk_detach.state()
        if current["state"] in disk_detach.ACTIVE_STATES:
            if current.get("disk") == m.get("name"):
                # 이미 같은 디스크를 분리 준비 중 — 중복 시작하지 않고 현재 상태를 돌려줍니다
                return jsonify({"success": True, "accepted": True, "state": disks.state(m)[0],
                                "detach": _detach_view()}), 202
            return jsonify({"error": f"{current.get('disk') or '다른 디스크'} 분리 준비 중입니다. 먼저 취소해 주세요."}), 409
        disk_detach.start(m.get("name"), timeout_seconds=disk_detach.default_timeout_seconds(),
                          kind="backup" if _is_backup_disk(m) else "data")
        blockers = _disk_blockers(m, "detach")
        disk_detach.update(blockers=blockers)
        _start_detach_coordinator(m)
        invalidate_disk_cache()
        photos.forget_mounts()
        _cache["at"] = 0.0
        return jsonify({"success": True, "accepted": True, "state": disks.state(m)[0],
                        "detach": _detach_view()}), 202
    if disk_detach.active():
        return jsonify({"error": "디스크 분리 준비 중입니다. 먼저 취소해 주세요."}), 409
    try:
        blockers = _control_disk(m, action)
        if blockers:
            return jsonify({"error": f"작업 중이라 끌 수 없습니다: {', '.join(blockers)}"}), 409
    except disks.DiskError as exc:
        return jsonify({"error": str(exc)}), 409
    finally:
        invalidate_disk_cache()
        photos.forget_mounts()
    if action == "on":
        if _data_disk(m):
            upload_pause.set_detached(False)
        if disk_detach.state().get("disk") in (None, m.get("name")):
            disk_detach.clear()
    return jsonify({"success": True, "state": disks.state(m)[0]})


@bp.route("/api/disks/detach/cancel", methods=["POST"])
def api_disk_detach_cancel():
    """분리 대기 취소 (관리자) — drain 플래그를 풀고 디스크를 그대로 둡니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    st = disk_detach.state()
    if st["state"] not in disk_detach.ACTIVE_STATES:
        return jsonify({"success": True, "cancelled": False, "detach": _detach_view()})
    disk_detach.request_cancel()
    _detach_wake.set()
    with _detach_lock:
        alive = _detach_thread is not None and _detach_thread.is_alive()
    if not alive:
        disk_detach.clear()   # 코디네이터가 없으면(재시작 직후 등) 바로 풀어 줍니다
    else:
        # 코디네이터가 취소를 보고 지울 때까지 잠깐 기다려 응답에 반영합니다 (최대 1초)
        deadline = time.time() + 1.0
        while time.time() < deadline and disk_detach.active():
            time.sleep(0.02)
    invalidate_disk_cache()
    _cache["at"] = 0.0
    active_now = disk_detach.active()
    return jsonify({"success": True, "cancelled": not active_now, "cancelling": active_now,
                    "detach": _detach_view()})


# ---------------------------------------------------------------- 디스크 지금 하는 작업
# 디스크 줄을 클릭·호버하면 그 디스크에서 지금 어떤 작업·프로세스가 읽고 쓰는지 보여 줍니다.
# /proc/diskstats · /proc/<pid>/fd(os.readlink) · /sys · 파일 잠금만 읽고,
# 마운트 경로 아래 파일을 stat/ls/find 하지 않으므로 절전 중인 MyPassport 같은 HDD 도 깨우지 않습니다.

DISKSTATS_PATH = "/proc/diskstats"
PROC_ROOT = "/proc"
DISK_ACTIVITY_MAX_PROCESSES = 10
DISK_ACTIVITY_MAX_EXAMPLES = 2
DISK_ACTIVITY_MIN_DELTA = 0.2      # 이보다 짧은 간격의 재요청은 직전에 계산한 속도를 그대로 씁니다
DISK_ACTIVITY_SECTOR_BYTES = 512   # /proc/diskstats 의 섹터 단위(항상 512바이트)
SLEEP_ACTIVITY_MESSAGE = "절전 / 미연결 — 깨우지 않음"

_activity_samples = {}
_activity_samples_lock = threading.Lock()

_PROCESS_ROLES = (
    ("photo_index.py", "사진 색인"),
    ("photo_ai.py", "AI 사진 분석"),
    ("photo_stt.py", "음성 인식"),
    ("photo_faces.py", "얼굴 스캔"),
    ("disk_backup.py", "SD카드 백업"),
    ("drive_backup.py", "Drive 백업"),
    ("iphone-usb-sync", "아이폰 USB 복사"),
    ("ifuse", "아이폰 USB 마운트"),
    ("ffmpeg", "동영상 변환"),
    ("ffprobe", "동영상 확인"),
    ("rsync", "파일 복사"),
    ("smbd", "삼바 공유"),
    ("nmbd", "삼바 공유"),
    ("myagent-dashboard", "대시보드"),
    ("app.py", "대시보드"),
)


def reset_disk_activity_cache():
    """디스크 I/O 속도 샘플 캐시를 비웁니다 (테스트용)."""
    with _activity_samples_lock:
        _activity_samples.clear()


def _clean_mount_path(value):
    text = str(value or "").strip()
    if not text.startswith("/") or "\x00" in text:
        return ""
    return text.rstrip("/")


def disk_targets():
    """활동을 볼 수 있는 설정된 디스크 목록
    (data1 사진 매체 → data2 Videos → backup1 Backup → backup2 Backup2 → MyPassport → Toshiba 3TB).
    config.json 만 읽고 마운트 경로에는 접근하지 않습니다."""
    targets, seen = [], set()
    try:
        media = pix.load_config().get("media") or []
    except Exception:
        media = []
    for i, m in enumerate(media):
        if not isinstance(m, dict):
            continue
        path = _clean_mount_path(m.get("path"))
        if not path or path in seen:
            continue
        seen.add(path)
        targets.append({"name": m.get("name") or "SSD", "label": disk_label(m, i), "role": "data",
                        "path": path, "fs_uuid": (m.get("fs_uuid") or "").strip()})
    def add_target(name, role, b):
        path = _clean_mount_path((b or {}).get("path"))
        if not path or path in seen:
            return
        seen.add(path)
        targets.append({"name": name, "label": ((b or {}).get("label") or "").strip() or name, "role": role,
                        "path": path, "fs_uuid": ((b or {}).get("fs_uuid") or "").strip()})
    try:
        videos = _EXTRA_DISK_BY_NAME["Videos"]
        add_target("Videos", videos["role"], _load_extra_disk(videos))
    except Exception:
        pass
    try:
        add_target("Backup", "backup", disks.load_backup_config() or {})
    except Exception:
        pass
    try:
        backup_sd = _EXTRA_DISK_BY_NAME["Backup2"]
        add_target("Backup2", backup_sd["role"], _load_extra_disk(backup_sd))
    except Exception:
        pass
    try:
        add_target("MyPassport", "backup", disks.load_backup2_config() or {})
    except Exception:
        pass
    try:
        toshiba = _EXTRA_DISK_BY_NAME["Toshiba"]
        add_target("Toshiba", toshiba["role"], _load_extra_disk(toshiba))
    except Exception:
        pass
    return targets


def parse_diskstats(text):
    """{디바이스 이름: {reads, sectors_read, writes, sectors_written, in_flight, io_ticks}} — /proc/diskstats 해석."""
    rows = {}
    for line in str(text or "").splitlines():
        parts = line.split()
        if len(parts) < 14:
            continue
        try:
            rows[parts[2]] = {
                "reads": int(parts[3]), "sectors_read": int(parts[5]),
                "writes": int(parts[7]), "sectors_written": int(parts[9]),
                "in_flight": int(parts[11]), "io_ticks": int(parts[12]),
            }
        except ValueError:
            continue
    return rows


def _diskstats_row(rows, device):
    """마운트된 파티션(/dev/sda1)의 부모 디스크(sda) 집계를 우선 씁니다. 없으면 파티션 행을 씁니다."""
    base = os.path.basename(str(device or ""))
    parent = disks._block_disk_name(device) if device else None
    for name in (parent, base):
        if name and name in rows:
            return name, rows[name]
    return None, None


def read_diskstats(device, path=None):
    try:
        text = Path(path or DISKSTATS_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    return _diskstats_row(parse_diskstats(text), device)


def _disk_rate(key, row, now=None):
    """직전 샘플과의 차이로 읽기/쓰기 bytes/s 를 계산합니다 (짧은 간격이면 이전 값을 재사용)."""
    now = time.time() if now is None else now
    with _activity_samples_lock:
        prev = _activity_samples.get(key)
        if prev is not None and 0 <= now - prev["at"] < DISK_ACTIVITY_MIN_DELTA:
            return {"read_bps": prev.get("read_bps"), "write_bps": prev.get("write_bps"),
                    "io_active": bool(prev.get("io_active"))}
        if prev is None or now <= prev["at"]:
            _activity_samples[key] = {"at": now, **row, "read_bps": None, "write_bps": None, "io_active": False}
            return {"read_bps": None, "write_bps": None, "io_active": False}
        elapsed = now - prev["at"]
        d_read = max(0, row["sectors_read"] - prev["sectors_read"])
        d_write = max(0, row["sectors_written"] - prev["sectors_written"])
        read_bps = int(d_read * DISK_ACTIVITY_SECTOR_BYTES / elapsed)
        write_bps = int(d_write * DISK_ACTIVITY_SECTOR_BYTES / elapsed)
        io_active = row["io_ticks"] > prev["io_ticks"]
        _activity_samples[key] = {"at": now, **row, "read_bps": read_bps, "write_bps": write_bps, "io_active": io_active}
        return {"read_bps": read_bps, "write_bps": write_bps, "io_active": io_active}


def _proc_cmdline(pid, proc_root=None):
    try:
        raw = Path(proc_root or PROC_ROOT, str(pid), "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _proc_comm(pid, proc_root=None):
    try:
        return Path(proc_root or PROC_ROOT, str(pid), "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _process_role(name, cmdline):
    joined = " ".join(cmdline).lower()
    for needle, role in _PROCESS_ROLES:
        if needle.lower() in joined:
            return role
    return name or "프로세스"


def scan_open_processes(mount_path, proc_root=None, limit=DISK_ACTIVITY_MAX_PROCESSES):
    """마운트 경로 아래 파일을 열어 둔 프로세스 목록. /proc/<pid>/fd 의 readlink 만 읽습니다
    (마운트 경로의 파일시스템은 건드리지 않음 — 디스크를 깨우지 않습니다). 권한 없는 PID 는 조용히 건너뜁니다."""
    root = _clean_mount_path(mount_path)
    if not root:
        return []
    proc_root = proc_root or PROC_ROOT
    prefix = root + "/"
    found = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue   # 권한 없는 프로세스(PID)는 조용히 건너뜁니다
        files = []
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target.startswith(prefix):
                files.append(target)
        if not files:
            continue
        pid = int(entry)
        cmdline = _proc_cmdline(pid, proc_root)
        name = _proc_comm(pid, proc_root) or (os.path.basename(cmdline[0]) if cmdline else f"pid {pid}")
        examples = []
        for target in sorted(files)[:DISK_ACTIVITY_MAX_EXAMPLES]:
            examples.append(target[len(prefix):] if target.startswith(prefix) else os.path.basename(target))
        found.append({"pid": pid, "name": name, "role": _process_role(name, cmdline),
                      "open_files": len(files), "examples": examples})
    found.sort(key=lambda p: (-p["open_files"], p["pid"]))
    return found[:limit]


def _disk_backup_detail(info):
    if not isinstance(info, dict):
        return ""
    second = info.get("second") if isinstance(info.get("second"), dict) else {}
    backup_sd = info.get("backup_sd") if isinstance(info.get("backup_sd"), dict) else {}
    if second.get("state") == "running":
        return "data1+data2/Pictures → MyPassport 통합 백업"
    if backup_sd.get("state") == "running":
        return "data2 → backup2 미러"
    return "사진 디스크 → SD카드 복사"


def _active_jobs(targets=None):
    """지금 돌고 있는 알려진 작업 목록. 각 항목: {"key", "label", "detail", "paths"(영향받는 마운트 경로)}."""
    targets = disk_targets() if targets is None else targets
    data_paths = [t["path"] for t in targets if t.get("role") == "data"]
    backup_paths = [t["path"] for t in targets if t.get("role") == "backup"]
    video_paths = [t["path"] for t in targets if t.get("role") == "videos"]
    archive_paths = [t["path"] for t in targets if t.get("role") == "archive"]
    jobs = []

    def locked(path):
        try:
            return _is_locked(path, lambda: False)
        except Exception:
            return False

    if locked(pix.SCAN_LOCK):
        jobs.append({"key": "photo_scan", "label": "📸 사진 스캔 중",
                     "detail": _progress(pix.SCAN_LOG), "paths": data_paths})
    if locked(photo_ai.AI_LOCK):
        jobs.append({"key": "photo_ai", "label": "🔍 AI 사진 분석 중",
                     "detail": _progress(photo_ai.AI_LOG), "paths": data_paths})
    if locked(photo_stt.STT_LOCK):
        jobs.append({"key": "photo_stt", "label": "🎙️ 음성 인식 중",
                     "detail": _progress(photo_stt.STT_LOG), "paths": data_paths})
    if locked(pix.TRANSCODE_LOCK):
        jobs.append({"key": "video_transcode", "label": "🎬 동영상 변환 중",
                     "detail": _progress(TRANSCODE_LOG), "paths": data_paths})
    if locked(disk_backup.LOCK):
        jobs.append({"key": "disk_backup", "label": "💾 백업 중",
                     "detail": _disk_backup_detail(disk_backup.read_status() or {}),
                     "paths": data_paths + video_paths + backup_paths})
    if locked(drive_backup.LOCK):
        info = drive_backup.read_json(drive_backup.STATUS) or {}
        step = info.get("step") or ""
        percent = info.get("percent")
        detail = f"{step} {percent}%" if step and percent is not None else step
        jobs.append({"key": "drive_backup", "label": "☁️ Drive 백업 중", "detail": detail, "paths": data_paths})
    if locked(crawl_runner.LOCK_PATH):
        jobs.append({"key": "crawler", "label": "🕷️ 크롤러 실행 중",
                     "detail": _tail_line(crawl_runner.LOG_PATH), "paths": data_paths})
    if _wsl_toshiba_running():
        jobs.append({"key": "wsl_toshiba", "label": "☁️ PC 외장하드 백업 중",
                     "detail": "WSL Toshiba 백업", "paths": data_paths + video_paths + archive_paths})
    if _storage_overflow_running():
        jobs.append({"key": "storage_overflow", "label": "📦 저장공간 정리 중",
                     "detail": "", "paths": data_paths})
    try:
        if iphone_usb._is_running():
            usb = iphone_usb._status() or {}
            copied, total = int(usb.get("copied") or 0), int(usb.get("total") or 0)
            detail = f"{copied:,}/{total:,}" if total else (usb.get("current_file") or "")
            jobs.append({"key": "iphone_usb_sync", "label": "📱 아이폰 USB 복사 중",
                         "detail": detail, "paths": data_paths})
    except Exception:
        pass
    try:
        import phone_upload   # phone_upload 가 이 모듈을 import 하므로 쓸 때 가져옵니다
        act = phone_upload.upload_activity() or {}
        if int(act.get("in_flight") or 0) > 0:
            cur = act.get("current") or {}
            jobs.append({"key": "phone_upload", "label": "📱 사진 업로드 받는 중",
                         "detail": cur.get("file_name") or "", "paths": data_paths})
    except Exception:
        pass
    try:
        scan = faces.get_scan_state() or {}
        if scan.get("running"):
            done, total = int(scan.get("done") or 0), int(scan.get("total") or 0)
            jobs.append({"key": "face_scan", "label": "🙂 얼굴 스캔 중",
                         "detail": f"{done:,}/{total:,}" if total else "", "paths": data_paths})
    except Exception:
        pass
    return jobs


def _disk_activity(target):
    """디스크 하나의 지금 상태. 마운트되지 않았으면(절전·미연결) 아무것도 건드리지 않고 바로 돌려줍니다."""
    m = {"name": target["name"], "path": target["path"], "fs_uuid": target.get("fs_uuid") or ""}
    state, mount = disks.state(m)
    info = {
        "path": target["path"], "name": target["name"], "label": target["label"], "role": target["role"],
        "state": state, "mounted": state == "on", "sleeping": False,
        "media_type": None, "media_label": None,
        "status": "idle", "status_label": "유휴",
        "device": None, "read_bps": None, "write_bps": None, "in_flight": None,
        "read_bytes_total": None, "write_bytes_total": None,
        "jobs": [], "processes": [], "message": "",
        "sampled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    device = None
    try:
        device = disks.device_for(m, mount)
    except Exception:
        device = None
    if state != "absent" and device:
        try:
            info.update(disks.media_info(device))
        except Exception:
            pass
    if state != "on":   # standby(automount 대기) · off(분리) · absent(없음): 깨우지 않고 바로 반환
        info.update(sleeping=True, status="sleep", status_label="절전", message=SLEEP_ACTIVITY_MESSAGE)
        return info

    # 마운트된(켜져 있는) 디스크: /proc · /sys 만 읽고 마운트 경로의 파일시스템은 건드리지 않습니다.
    device_name, row = read_diskstats(device)
    in_flight, read_bps, write_bps, io_active = 0, None, None, False
    if row is not None:
        in_flight = int(row.get("in_flight") or 0)
        rate = _disk_rate(target["path"], row)
        read_bps, write_bps, io_active = rate["read_bps"], rate["write_bps"], rate["io_active"]
        info["read_bytes_total"] = row["sectors_read"] * DISK_ACTIVITY_SECTOR_BYTES
        info["write_bytes_total"] = row["sectors_written"] * DISK_ACTIVITY_SECTOR_BYTES
    jobs = [j for j in _active_jobs(disk_targets()) if target["path"] in j["paths"]]
    processes = scan_open_processes(target["path"])
    active = in_flight > 0 or bool(io_active) or (read_bps or 0) > 0 or (write_bps or 0) > 0
    busy = active or bool(jobs)
    info.update({
        "device": device_name or (os.path.basename(device) if device else None),
        "in_flight": in_flight,
        "read_bps": read_bps, "write_bps": write_bps, "io_active": bool(io_active),
        "status": "busy" if busy else "idle",
        "status_label": "읽기·쓰기 중" if busy else "유휴",
        "jobs": [{k: j.get(k) for k in ("key", "label", "detail")} for j in jobs],
        "processes": processes,
    })
    return info


@bp.route("/api/disks/activity")
def api_disk_activity():
    """디스크 지금 하는 작업 (관리자 전용). ?path=<마운트 경로> — 설정된 디스크 경로만 허용합니다."""
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 401
    if not _auth["is_admin"]():
        return _admin_required()
    raw = request.args.get("path")
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        return jsonify({"error": "디스크 경로(path)가 필요합니다.", "code": "invalid_path"}), 400
    if ".." in text.replace("\\", "/").split("/"):
        return jsonify({"error": "경로가 올바르지 않습니다.", "code": "invalid_path"}), 400
    wanted = _clean_mount_path(text)
    target = next((t for t in disk_targets() if t["path"] == wanted), None)
    if target is None:
        return jsonify({"error": "설정된 디스크 경로가 아닙니다.", "code": "path_not_allowed"}), 403
    return jsonify(_disk_activity(target))


NO_MEDIUM = "Data 디스크가 연결되지 않아 쉬는 중"


# ---------------------------------------------------------------- 직원별 상태: (작업 중?, 마지막 작업 시각, 설명)

def _crawler(conn):
    busy = _is_locked(crawl_runner.LOCK_PATH, lambda: crawl_runner.is_running()[0])
    return busy, _epoch(crawl_runner.last_run().get("finished_at")), _tail_line(crawl_runner.LOG_PATH) if busy else ""


def _pixel(conn):
    busy = _is_locked(photo_ai.AI_LOCK, lambda: pix._lock_holder(photo_ai.AI_LOCK))
    last = conn.execute("SELECT MAX(analyzed_at) FROM photo_ai").fetchone()[0] if conn else None
    return busy, _epoch(last), _progress(photo_ai.AI_LOG) if busy else "" if _medium_connected() else NO_MEDIUM


def _pixel_photo(conn):
    """Pixel 이 지금 분석하는 사진 id (생각 말풍선에 넣을 미리보기). 민감 사진은 알려주지 않습니다."""
    photo_id = photo_ai.current_photo()
    if conn is None or photo_id is None:
        return None
    row = conn.execute(f"SELECT p.id FROM photos p WHERE p.id = ? AND NOT {photos.SENSITIVE_SQL}", (photo_id,)).fetchone()
    return row["id"] if row else None


def _porter_photo(conn):
    """Porter 가 받은 직전 사진·동영상 id (생각 말풍선에 넣을 미리보기).
    받고 있는 중인 파일 대신 phone_uploads 에 가장 최근에 기록된(photos 와 sha256 으로 매칭되는) 것을 보여주고,
    민감 사진은 _pixel_photo 와 똑같이 절대 알려주지 않습니다."""
    if conn is None:
        return None
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('phone_uploads', 'photos')")}
    if len(tables) < 2:
        return None
    row = conn.execute(
        f"""SELECT p.id, {photos.SENSITIVE_SQL} AS sensitive
            FROM phone_uploads u JOIN photos p ON p.sha256 = u.sha256
            ORDER BY u.uploaded_at DESC, u.rowid DESC LIMIT 1""").fetchone()
    if row is None or row["sensitive"]:
        return None
    return row["id"]


def _scout(conn):
    busy = _is_locked(pix.SCAN_LOCK, pix.scan_running)
    last = conn.execute("SELECT MAX(last_scan_finished_at) FROM media").fetchone()[0] if conn else None
    return busy, max(_epoch(last), _mtime(pix.SCAN_LOG)), _progress(pix.SCAN_LOG) if busy else "" if _medium_connected() else NO_MEDIUM


def _reel(conn):
    busy = _is_locked(pix.TRANSCODE_LOCK, pix.transcode_job)
    detail = _progress(TRANSCODE_LOG) if busy else ""
    for job in list(photos._compat_jobs.values()):  # 동영상을 열 때 바로 하는 변환
        if job["state"] in ("queued", "converting"):
            busy, detail = True, f"재생용 변환 {round(job['progress'] * 100)}%"
    return busy, max(_mtime(TRANSCODE_LOG), _mtime(VIDEO_COMPAT_DIR)), detail


def _cloud(conn):
    info = drive_backup.read_json(drive_backup.STATUS) or {}
    busy = _is_locked(drive_backup.LOCK, lambda: False)
    detail = info.get("step") or "" if busy else ""
    if detail and info.get("percent") is not None:
        detail += f" {info['percent']}%"
    if busy and detail:
        detail = f"Drive: {detail}"
    if _is_locked(disk_backup.LOCK, lambda: False):
        info = disk_backup.read_status()
        second = info.get("state") == "done" and (info.get("second") or {}).get("state") == "running"
        backup_sd = (info.get("state") == "done" and (info.get("second") or {}).get("state") in ("done", None)
                     and (info.get("backup_sd") or {}).get("state") == "running")
        copying = ("MyPassport로 통합 백업하는 중" if second else
                   "backup2로 미러하는 중" if backup_sd else "사진 디스크를 SD카드로 복사하는 중")
        busy, detail = True, " · ".join(filter(None, (copying, detail)))
    if _wsl_toshiba_running():
        # ☁️ Cloud 의 또 다른 일 — PC 외장하드(Toshiba) 백업 (wsl_toshiba_backup.sh)
        busy, detail = True, " · ".join(filter(None, ("PC 외장하드 백업 중", detail)))
    return busy, max(_mtime(drive_backup.STATUS), _mtime(disk_backup.STATUS), _mtime(WSL_TOSHIBA_LOG)), detail


def _drive_backup_view():
    """클라우드 팝업 카드: Google Drive 백업(rclone)의 지금 상태."""
    info = drive_backup.read_json(drive_backup.STATUS) or {}
    running = _is_locked(drive_backup.LOCK, lambda: False)
    state = "running" if running else info.get("state")
    if not running and state == "running":
        state = "failed"   # 기록만 running 이고 잠금이 없으면 도중에 꺼진 것입니다
    try:
        last_ok = drive_backup.LAST_OK.read_text(encoding="utf-8").strip() or None
    except OSError:
        last_ok = None
    return {"label": "Google Drive 백업", "service": "myagent-drive-backup", "running": running,
            "state": state, "step": (info.get("step") or "") if running else "",
            "percent": info.get("percent") if running else None,
            "message": info.get("message") or "", "last_ok": last_ok or info.get("last_ok"),
            "finished_at": info.get("finished_at")}


def _disk_backup_view():
    """클라우드 팝업 카드: SD카드 백업의 마지막 결과. 기록만 running 이고 잠금이 없으면 도중에 꺼진 것입니다."""
    info = disk_backup.read_status()
    keys = ("state", "finished_at", "last_ok", "copied", "deleted", "free", "message")
    locked = _is_locked(disk_backup.LOCK, lambda: False)
    view = {k: info.get(k) for k in keys}
    second = {k: (info.get("second") or {}).get(k) for k in keys}
    backup_sd = {k: (info.get("backup_sd") or {}).get(k) for k in keys}
    on_second = locked and view["state"] == "done" and second["state"] == "running"   # 1차는 이미 끝남
    on_backup_sd = (locked and view["state"] == "done" and second["state"] == "done"
                    and backup_sd["state"] == "running")   # 통합 백업까지 끝남
    if locked and not on_second and not on_backup_sd:
        view["state"] = "running"
    for v, active in ((view, locked), (second, on_second), (backup_sd, on_backup_sd)):
        if not active and v["state"] == "running":
            v.update(state="failed", message="백업이 도중에 끊겼습니다")
    view["configured"] = bool(disks.load_backup_config()["path"])
    target = disks.load_backup2_config()
    if target["path"]:
        view["second"] = {**second, "configured": True, "label": target["label"]}
    sd_target = disks.load_backup_sd_config()
    if sd_target["path"]:
        view["backup_sd"] = {**backup_sd, "configured": True, "label": sd_target["label"]}
    # ☁️ Cloud 의 PC 외장하드 백업 (wsl_toshiba_backup) — 기존 SD카드·Drive 백업 카드와 같은 팝업에 표시
    wsl_m = _mtime(WSL_TOSHIBA_LOG)
    view["pc_backup"] = {
        "label": "PC 외장하드 백업", "service": "wsl_toshiba_backup",
        "running": _wsl_toshiba_running(),
        "last_at": datetime.fromtimestamp(wsl_m).astimezone().isoformat(timespec="seconds") if wsl_m else None,
    }
    view["drive"] = _drive_backup_view()
    view["hold"] = staff_hold.get("cloud")   # ☁️ Cloud 일시 정지·퇴근 (다른 직원과 같은 필드)
    return view


PORTER_RECENT_MAX = 5        # 포터 작업 목록에 보여 줄 최근 완료 전달 개수


def _porter_usb_transfer(usb):
    """진행 중인 USB 자동 복사(대기·마운트·복사·인덱싱) 항목 하나."""
    state = usb.get("state") or ""
    name = usb.get("display_name") or usb.get("status_name") or usb.get("device_name") or "iPhone"
    copied, skipped, failed = int(usb.get("copied") or 0), int(usb.get("skipped") or 0), int(usb.get("failed") or 0)
    total = int(usb.get("total") or 0)
    done = copied + skipped + failed
    percent = min(100, done * 100 // total) if state == "copying" and total > 0 else None
    label = {"waiting": "USB 연결 대기 중", "copying": "USB 복사 중", "indexing": "USB 인덱싱 중",
             "mounting": "USB 연결 중"}.get(state, "USB 작업 중")
    return {
        "id": "usb", "kind": "usb", "active": True, "state": state,
        "label": f"{label} · {name}", "device": name,
        "copied": copied, "skipped": skipped, "failed": failed, "skipped_dup": int(usb.get("skipped_dup") or 0),
        "total": total, "done": done,
        "percent": percent, "current_file": usb.get("current_file") or "",
        "updated_at": usb.get("updated_at") or "",
    }


def _porter_wifi_transfer(in_flight, current=None):
    """진행 중인 Wi-Fi(앱) 수신 항목 하나. 지금 받는 파일 이름·받은 바이트가 있으면 진행률(percent)도 보여 줍니다."""
    current = current if isinstance(current, dict) else {}
    size = int(current.get("size") or 0)
    received = int(current.get("received") or 0)
    percent = min(100, max(0, received * 100 // size)) if size > 0 else None
    file_name = current.get("file_name") or ""
    return {
        "id": "wifi", "kind": "wifi", "active": True, "state": "receiving",
        "label": "앱(Wi-Fi/ngrok) 수신 중", "count": int(in_flight),
        "copied": 0, "skipped": 0, "failed": 0, "total": size, "done": received,
        "size_bytes": size, "received_bytes": received,
        "percent": percent, "current_file": file_name, "file_name": file_name, "updated_at": "",
    }


def _porter_recent(conn, usb=None, limit=PORTER_RECENT_MAX):
    """포터가 마친 최근 전달(완료된 Wi-Fi 업로드와 방금 끝난 USB 복사) 목록. 최신이 위입니다.
    민감 사진은 photo_id 를 숨기고 목록에서도 뺍니다(_porter_photo 와 같은 원칙)."""
    items = []
    usb = usb or {}
    if usb.get("state") == "done" and not usb.get("active"):
        name = usb.get("status_name") or usb.get("display_name") or usb.get("device_name") or "iPhone"
        copied, skipped, failed = int(usb.get("copied") or 0), int(usb.get("skipped") or 0), int(usb.get("failed") or 0)
        total = int(usb.get("total") or 0)
        at = usb.get("finished_at") or usb.get("last_sync_at") or usb.get("updated_at") or ""
        if at or copied or total:
            items.append({
                "id": "usb:done", "kind": "usb", "active": False, "state": "done",
                "label": f"USB 복사 완료 · {name}", "file_name": "", "media_type": "", "photo_id": None,
                "device": name, "copied": copied, "skipped": skipped, "failed": failed,
                "skipped_dup": int(usb.get("skipped_dup") or 0), "total": total,
                "done": copied + skipped + failed, "uploaded_at": at, "at": at,
            })
    if conn is not None:
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('phone_uploads', 'photos')")}
            if "phone_uploads" in tables:
                if "photos" in tables:
                    # 민감 사진 제외 몫까지 넉넉히 최신 후보를 먼저 추린 뒤 사진 테이블과 이어 붙입니다
                    sql = f"""SELECT u.rowid AS rid, u.file_name, u.size_bytes, u.uploaded_at, u.rel_path,
                                     p.id AS photo_id, p.media_type AS media_type
                              FROM (SELECT rowid, sha256, file_name, size_bytes, uploaded_at, rel_path
                                    FROM phone_uploads ORDER BY uploaded_at DESC, rowid DESC LIMIT ?) u
                              LEFT JOIN photos p ON p.sha256 = u.sha256
                              WHERE p.id IS NULL OR NOT {photos.SENSITIVE_SQL}
                              ORDER BY u.uploaded_at DESC, u.rowid DESC LIMIT ?"""
                    params = (limit * 4, limit)
                else:
                    sql = """SELECT rowid AS rid, file_name, size_bytes, uploaded_at, rel_path,
                                    NULL AS photo_id, NULL AS media_type
                             FROM phone_uploads ORDER BY uploaded_at DESC, rowid DESC LIMIT ?"""
                    params = (limit,)
                for row in conn.execute(sql, params):
                    at = row["uploaded_at"] or ""
                    items.append({
                        "id": f"wifi:{row['rid']}", "kind": "wifi", "active": False, "state": "done",
                        "label": row["file_name"] or "사진", "file_name": row["file_name"] or "",
                        "media_type": row["media_type"] or "", "photo_id": row["photo_id"],
                        "size_bytes": row["size_bytes"], "saved": bool(row["rel_path"]),
                        "device": "", "uploaded_at": at, "at": at,
                    })
        except Exception:   # 기록을 못 읽어도 포터 상태는 그대로 보여 줍니다
            pass
    items.sort(key=lambda item: _epoch(item.get("at")) or 0.0, reverse=True)
    return items[:limit]


def _porter_flow(conn):
    """포터의 (작업 중?, 마지막 작업 시각, 설명, 진행 중 전달 목록, 최근 완료 전달 목록).
    USB 복사와 Wi-Fi 수신이 동시에 진행 중이면 transfers 에 둘 다 들어갑니다."""
    last, today = None, 0
    if conn and conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'phone_uploads'").fetchone():
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        since = midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
        last, today = conn.execute(
            "SELECT MAX(uploaded_at), COALESCE(SUM(uploaded_at >= ?), 0) FROM phone_uploads", (since,)).fetchone()
    last = _epoch(last) if last else 0.0

    # iphone_usb 는 STATUS_FILE 과 짧게 캐시된 연결 확인만 읽으므로 office 폴링을 막지 않습니다.
    try:
        usb = iphone_usb.get_porter_usb_status() or {}
    except Exception:
        usb = {}
    usb_state = usb.get("state") or ""
    usb_active = bool(usb.get("active")) and usb_state in ("waiting", "mounting", "copying", "indexing")

    # phone_uploads 에는 다 받은 뒤에만 기록이 남으므로, 큰 파일을 오래 받는 중이거나 이미 받은 사진(already)을
    # 확인하는 동안에도 Porter 가 작업 중이도록 phone_upload 가 세는 진행 중 개수·마지막 활동 시각을 함께 봅니다.
    # phone_upload 는 이 모듈(office)을 import 하므로, 순환 import 를 피해 쓸 때 가져옵니다.
    activity = {"in_flight": 0, "last_activity": 0.0}
    try:
        import phone_upload
        activity = phone_upload.upload_activity()
    except Exception:
        pass
    in_flight = int(activity.get("in_flight") or 0)

    # 지금 전달 중인 작업 목록: USB 가 먼저, Wi-Fi 수신이 이어서 (둘 다 되면 둘 다)
    transfers = []
    if usb_active:
        transfers.append(_porter_usb_transfer(usb))
    if in_flight > 0:
        transfers.append(_porter_wifi_transfer(in_flight, activity.get("current")))
    recent = _porter_recent(conn, usb)

    # 1) USB 자동 복사가 진행 중이면 가장 먼저 보여 줍니다 (마운트 · 복사 · 인덱싱).
    if usb_active:
        name = usb.get("display_name") or "iPhone"
        if usb_state == "copying":
            done = int(usb.get("copied") or 0) + int(usb.get("skipped") or 0) + int(usb.get("failed") or 0)
            total = int(usb.get("total") or 0)
            detail = f"USB 복사 중 ({name})"
            if total > 0:
                detail += f" · {done}/{total}장"
            elif usb.get("current_file"):
                detail += f" · {usb['current_file']}"
        elif usb_state == "indexing":
            detail = f"USB 인덱싱 중 ({name})"
        elif usb_state == "waiting":
            detail = f"USB 연결 준비 중 ({name})"
        else:
            detail = f"USB 연결 중 ({name})"
        return True, (_epoch(usb.get("updated_at")) or time.time()), detail, transfers, recent

    last = max(last, float(activity.get("last_activity") or 0.0))
    if in_flight > 0:
        detail = f"{in_flight}개 받는 중" + (f" · 오늘 {today:,}개" if today else "")
        return True, last, detail, transfers, recent

    # 2) USB 아이폰이 연결만 되어 있으면(대기 / 방금 복사 완료) Porter 가 자리에 앉아 기다립니다.
    connected = usb.get("connected") or []
    if connected:
        synced_udid = usb.get("udid") or ""
        conn_udids = [c.get("udid") for c in connected if isinstance(c, dict)]
        if usb_state == "done" and synced_udid and synced_udid in conn_udids:
            name = usb.get("status_name") or usb.get("display_name") or "iPhone"
            copied = int(usb.get("copied") or 0)
            detail = f"USB 복사 완료 ({name})" + (f" · {copied}장" if copied > 0 else "")
        else:
            name = usb.get("connected_name") or usb.get("display_name") or "iPhone"
            detail = f"USB 연결됨 ({name})"
        return True, max(last, time.time()), detail, transfers, recent

    # 3) 기존 Wi-Fi 업로드 기준 그대로
    busy = time.time() - last < 60
    detail = f"오늘 {today:,}개 받음" if today else ""
    return busy, last, detail, transfers, recent


def _porter(conn):
    busy, last, detail, _, _ = _porter_flow(conn)
    return busy, last, detail


def _echo(conn):
    last = 0.0
    try:
        with open(photo_share._chatbot_log(), "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 65536))
            for line in reversed(fh.read().splitlines()):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") != "startup":
                    last = _epoch(event.get("ts"))
                    break
    except OSError:
        pass
    return False, last, ""


def _scribe(conn):
    busy = _is_locked(photo_stt.STT_LOCK, lambda: pix._lock_holder(photo_stt.STT_LOCK))
    last = conn.execute("SELECT MAX(subtitle_at) FROM photos").fetchone()[0] if conn else None
    return busy, _epoch(last), _progress(photo_stt.STT_LOG) if busy else ""


def _face_scan():
    """얼굴 스캔 상태 스냅샷 (face 스캔·자동 그룹화 진행률). faces 모듈이 깨져도 사무실은 멈추지 않게."""
    try:
        return faces.get_face_scan_state() or {}
    except Exception:
        return {}


def _face_stats(conn):
    """Face 팝업에 보여 줄 숫자 — 얼굴·미분류 그룹·이름 붙인 사람 수."""
    empty = {"faces": 0, "groups": 0, "people": 0, "labeled": 0, "unassigned": 0}
    if conn is None:
        return empty
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_faces'").fetchone():
            return empty
        info = faces.pf.face_stats(conn)
    except Exception:
        return empty
    return {
        "faces": int(info.get("face_count") or 0),
        "groups": int(info.get("cluster_count") or 0),
        "people": int(info.get("people_count") or 0),
        "labeled": int(info.get("labeled_count") or 0),
        "unassigned": int(info.get("unassigned_count") or 0),
    }


def reset_face_progress_cache():
    """테스트·수동 갱신용: Face 전체 진행률 캐시를 비웁니다."""
    with _face_progress_lock:
        _face_progress_cache.update({"key": None, "at": 0.0, "data": None})


def _face_progress_db_key(conn):
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2]) if row and row[2] else "main"
    except Exception:
        return "main"


def _face_progress_base(conn, now=None):
    """Face 팝업 '전체 진행' 숫자 — 스캔 대상·완료·남은 사진 수와 진행률.

    사진이 많으면 집계가 무거우므로 20초 동안 캐시하고, DB 가 아직 없거나 모듈이 깨져도
    사무실이 멈추지 않게 빈 값을 돌려줍니다."""
    empty = {"scanned_total": 0, "eligible_total": 0, "remaining": 0, "overall_pct": 0.0}
    if conn is None:
        return dict(empty)
    now = time.time() if now is None else now
    key = _face_progress_db_key(conn)
    with _face_progress_lock:
        if (_face_progress_cache["key"] == key and _face_progress_cache["data"] is not None
                and now - _face_progress_cache["at"] < FACE_PROGRESS_CACHE_SECONDS):
            return dict(_face_progress_cache["data"])
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_faces'").fetchone():
            return dict(empty)
        data = photo_faces.face_scan_progress(conn)
    except Exception:
        return dict(empty)
    with _face_progress_lock:
        _face_progress_cache.update({"key": key, "at": now, "data": dict(data)})
    return dict(data)


def reset_reel_progress_cache():
    """테스트·수동 갱신용: Reel 전체 진행률 캐시를 비웁니다."""
    with _reel_progress_lock:
        _reel_progress_cache.update({"key": None, "at": 0.0, "data": None})


def _reel_progress_base(conn, now=None):
    """Reel 팝업 '전체 진행' 숫자 — 변환 대상·완료·남은 동영상 수와 진행률.

    동영상이 많으면 집계가 무거우므로 20초 동안 캐시하고, DB 가 아직 없거나 모듈이 깨져도
    사무실이 멈추지 않게 빈 값을 돌려줍니다."""
    empty = {"done_total": 0, "eligible_total": 0, "remaining": 0, "overall_pct": 0.0}
    if conn is None:
        return dict(empty)
    now = time.time() if now is None else now
    key = _face_progress_db_key(conn)
    with _reel_progress_lock:
        if (_reel_progress_cache["key"] == key and _reel_progress_cache["data"] is not None
                and now - _reel_progress_cache["at"] < REEL_PROGRESS_CACHE_SECONDS):
            return dict(_reel_progress_cache["data"])
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('photos', 'photo_files')")}
        if len(tables) < 2:
            return dict(empty)
        data = pix.transcode_progress(conn)
    except Exception:
        return dict(empty)
    with _reel_progress_lock:
        _reel_progress_cache.update({"key": key, "at": now, "data": dict(data)})
    return dict(data)


def _face_eta_seconds(progress, scan, now=None):
    """남은 작업 예상 시간(초) — 지금 도는 배치의 시작 시각과 처리 건수(done)로 계산.

    처리량을 믿기 어려운 극초반(10초·2장 미만), 도는 스캔이 없거나 남은 사진이 없으면 None."""
    if not isinstance(scan, dict) or not scan.get("running"):
        return None
    remaining = int((progress or {}).get("remaining") or 0)
    if remaining <= 0:
        return 0
    done = int(scan.get("done") or 0)
    if done < 2:
        return None
    started = _epoch(scan.get("started_at"))
    if not started:
        return None
    now = time.time() if now is None else now
    elapsed = now - started
    if elapsed < 10:
        return None
    rate = done / elapsed
    if rate <= 0:
        return None
    return int(round(remaining / rate))


def _face_summary(conn):
    """Face 가 퇴근해 있을 때 보여 줄 DB 요약 ("얼굴 N개 · 그룹 M개" / "대기 중")."""
    stats = _face_stats(conn)
    if not stats["faces"]:
        return "대기 중"
    parts = [f"얼굴 {stats['faces']:,}개", f"그룹 {stats['groups']:,}개"]
    if stats["people"]:
        parts.append(f"이름 {stats['people']:,}명")
    return " · ".join(parts)


def _face_engine_suffix(scan):
    """Face 상태 문구 끝에 붙일 현재 엔진 표시 (PC GPU / Pi CPU 폴백 / PC GPU + Pi CPU 병렬)."""
    eng = (scan or {}).get("engine")
    if eng == "local_cpu":
        return " · Pi CPU 폴백"
    if eng == "remote":
        return " · PC GPU"
    if eng == "parallel":
        return " · PC GPU + Pi CPU 병렬"
    return ""


def _face_workers_suffix(scan):
    """병렬 스캔에서 워커별 처리 건수 (PC n장 · Pi m장). 없으면 빈 문자열."""
    workers = (scan or {}).get("workers")
    if not isinstance(workers, dict):
        return ""
    remote = int(workers.get("remote") or 0)
    local = int(workers.get("local") or 0)
    if not (remote or local):
        return ""
    return f" · PC {remote:,}장 · Pi {local:,}장"


def _face(conn):
    """Face: 얼굴 스캔이 도는 동안은 작업 중, 끝나고 LINGER_SECONDS 안에는 작업 중,
    그 뒤 NAP_SECONDS 까지는 취침(잠시 휴식), 그 다음은 퇴근(DB 요약)입니다."""
    scan = _face_scan()
    now = time.time()
    suffix = _face_engine_suffix(scan)
    workers = _face_workers_suffix(scan)
    if scan.get("running"):
        done, total = int(scan.get("done") or 0), int(scan.get("total") or 0)
        found = int(scan.get("faces_found") or 0)
        started = _epoch(scan.get("started_at")) or now
        if total > 0:
            detail = f"얼굴 스캔 중{suffix}{workers} · {done}/{total}장 · 얼굴 {found}개 발견"
        else:
            detail = scan.get("last_message") or "얼굴 스캔 준비 중…"
            if suffix and suffix not in detail:
                detail += suffix
        return True, started, detail
    finished = _epoch(scan.get("finished_at"))
    if finished and now - finished <= LINGER_SECONDS + NAP_SECONDS:
        detail = scan.get("last_message") or "얼굴 정리 마치고 휴식 중"
        return False, finished, detail
    return False, finished or 0.0, _face_summary(conn)


def _iso_epoch(value):
    """epoch 초 → 로컬 시간대 ISO 문자열 (값이 없으면 None)."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _guard_snapshot(now=None):
    """보안관(네트워크 보안) 현황 스냅샷 — ip_block · access_log · external_access 의 읽기 함수만 재사용합니다.

    - level: alert(경계 — 최근 1시간 내 자동 차단·차단 발생) | watching(감시 중 — 활성 차단 or 감시 가동) |
             idle(대기 — 외부 접속 알림·자동 차단 모두 꺼짐)
    - detail: 모든 로그인 사용자에게 보여 줄 요약 (외부 IP 주소 없음)
    - admin_detail · recent_bans · recent_blocked · last_blocked_ip: 관리자에게만 노출 (IP·사유·경로)
    파일이 없거나 읽기 함수가 실패해도 예외 없이 안전한 기본값을 돌려줍니다.
    """
    now = time.time() if now is None else float(now)
    try:
        ip_cfg = ip_block.load_config()
    except Exception:
        ip_cfg = dict(ip_block.DEFAULTS)
    try:
        ext_cfg = external_access.load_config()
    except Exception:
        ext_cfg = dict(external_access.DEFAULTS)
    try:
        bans = ip_block.list_bans(now=now) or []
    except Exception:
        bans = []
    try:
        events = access_log.load_events(now=now) or []
    except Exception:
        events = []
    try:
        alert_running = bool(external_access.is_flusher_running())
    except Exception:
        alert_running = False

    cutoff_24h = now - GUARD_LOOKBACK_SECONDS
    cutoff_1h = now - GUARD_ALERT_WINDOW_SECONDS
    recent_24h = [e for e in events if float(e.get("ts") or 0) >= cutoff_24h]
    auto_blocked_24h = sum(1 for e in recent_24h if e.get("outcome") == "auto_blocked")
    blocked_24h = sum(1 for e in recent_24h if e.get("outcome") == "blocked")
    recent_1h_blocked = sum(1 for e in events
                            if float(e.get("ts") or 0) >= cutoff_1h
                            and e.get("outcome") in ("auto_blocked", "blocked"))
    blocked_events = sorted([e for e in events if e.get("outcome") in ("auto_blocked", "blocked")],
                            key=lambda e: float(e.get("ts") or 0), reverse=True)
    last_blocked = blocked_events[0] if blocked_events else None
    last_event_ts = max((float(e.get("ts") or 0) for e in events), default=0.0) or None
    last_blocked_ts = (float(last_blocked.get("ts") or 0) or None) if last_blocked else None
    last_blocked_ip = (last_blocked.get("ip") if last_blocked else None) or None

    auto_block_enabled = bool(ip_cfg.get("auto_block_enabled", True))
    alert_enabled = bool(ext_cfg.get("enabled", True))
    active_bans = len(bans)
    auto_bans = sum(1 for b in bans if (b.get("source") or "") == "auto")
    manual_bans = sum(1 for b in bans if (b.get("source") or "") == "manual")

    if recent_1h_blocked > 0:
        level = "alert"
    elif active_bans > 0 or auto_block_enabled or alert_enabled:
        level = "watching"
    else:
        level = "idle"
    label = GUARD_LEVEL_LABELS[level]
    if level == "alert":
        detail = f"경계 · 최근 1시간 차단 {recent_1h_blocked}건"
        if active_bans:
            detail += f" · 활성 차단 {active_bans}건"
    elif level == "watching":
        detail = f"감시 중 · 활성 차단 {active_bans}건 · 최근 24시간 시도 {len(recent_24h)}건"
    else:
        detail = "대기 · 외부 접속 알림·자동 차단 꺼짐"
    admin_detail = detail
    if level == "alert" and last_blocked_ip:
        admin_detail += f" · 최근 IP {last_blocked_ip}"

    recent_bans = []
    for entry in bans[:GUARD_RECENT_LIMIT]:
        expires_at = entry.get("expires_at")
        remaining = None if expires_at is None else max(0, int(expires_at - now))
        recent_bans.append({
            "target": entry.get("target"),
            "source": entry.get("source") or "manual",
            "reason": entry.get("reason") or "",
            "created_at": _iso_epoch(entry.get("created_at")),
            "expires_at": _iso_epoch(expires_at) if expires_at is not None else None,
            "permanent": expires_at is None,
            "remaining_seconds": remaining,
            "hit_count": int(entry.get("hit_count") or 0),
        })
    recent_blocked = []
    for event in blocked_events[:GUARD_RECENT_LIMIT]:
        recent_blocked.append({
            "ip": event.get("ip"),
            "outcome": event.get("outcome"),
            "outcome_label": access_log.OUTCOME_LABELS.get(event.get("outcome"), event.get("outcome")),
            "ts": _iso_epoch(event.get("ts")),
            "path": event.get("path"),
            "status_code": event.get("status_code"),
        })

    try:
        alert_interval = int(ext_cfg.get("interval_seconds") or external_access.DEFAULTS["interval_seconds"])
    except (TypeError, ValueError):
        alert_interval = int(external_access.DEFAULTS["interval_seconds"])
    try:
        auto_block_hours = int(ip_cfg.get("auto_block_hours") or ip_block.DEFAULTS["auto_block_hours"])
    except (TypeError, ValueError):
        auto_block_hours = int(ip_block.DEFAULTS["auto_block_hours"])
    return {
        "level": level, "label": label, "detail": detail, "admin_detail": admin_detail,
        "counts": {
            "active_bans": active_bans, "auto_bans": auto_bans, "manual_bans": manual_bans,
            "recent_1h_blocked": recent_1h_blocked, "attempts_24h": len(recent_24h),
            "auto_blocked_24h": auto_blocked_24h, "blocked_24h": blocked_24h,
        },
        "alert_enabled": alert_enabled, "alert_running": alert_running,
        "alert_interval_seconds": alert_interval,
        "alert_mode": ext_cfg.get("mode") or external_access.DEFAULTS["mode"],
        "auto_block_enabled": auto_block_enabled, "auto_block_hours": auto_block_hours,
        "notify_on_block": bool(ip_cfg.get("notify_on_block", True)),
        "last_event_at": _iso_epoch(last_event_ts), "last_blocked_at": _iso_epoch(last_blocked_ts),
        "last_blocked_ip": last_blocked_ip,
        "last_event_ts": last_event_ts, "last_blocked_ts": last_blocked_ts,
        "recent_bans": recent_bans, "recent_blocked": recent_blocked,
    }


def _guard_probe(snap):
    """(busy, last_active, detail) — 경계·감시 중이면 작업 중, 모두 꺼져 대기면 퇴근(대기)으로 보입니다."""
    busy = snap["level"] != "idle"
    last = float(snap.get("last_blocked_ts") or 0.0) if busy else 0.0
    return busy, last, snap["detail"]


def _guard(conn):
    return _guard_probe(_guard_snapshot())


def _guard_status_view(snap, admin=False):
    """직원 목록·팝업에 내려줄 보안관 상태. admin=True 일 때만 외부 IP·차단 사유·경로를 붙입니다."""
    view = {
        "level": snap["level"], "label": snap["label"],
        "counts": dict(snap["counts"]),
        "alert_enabled": snap["alert_enabled"], "alert_running": snap["alert_running"],
        "alert_interval_seconds": snap["alert_interval_seconds"], "alert_mode": snap["alert_mode"],
        "auto_block_enabled": snap["auto_block_enabled"], "auto_block_hours": snap["auto_block_hours"],
        "notify_on_block": snap["notify_on_block"],
        "last_event_at": snap["last_event_at"], "last_blocked_at": snap["last_blocked_at"],
        "is_admin": bool(admin),
    }
    if admin:
        view["admin"] = {
            "recent_bans": [dict(b) for b in snap["recent_bans"]],
            "recent_blocked": [dict(e) for e in snap["recent_blocked"]],
            "last_blocked_ip": snap["last_blocked_ip"],
        }
    return view


def _office_view(data, admin):
    """캐시된 사무실 상태의 요청자별 사본 — 보안관의 외부 IP·차단 상세와 디스크 마운트 경로는 관리자에게만 붙입니다."""
    if not admin:
        storage = data.get("storage") or []
        if any(isinstance(s, dict) and "path" in s for s in storage):
            out = dict(data)
            out["storage"] = [{k: v for k, v in s.items() if k != "path"} if isinstance(s, dict) else s
                              for s in storage]
            return out
        return data
    out = dict(data)
    staff = []
    for entry in data.get("staff") or []:
        item = dict(entry)
        if item.get("key") == "guard":
            snap = _guard_snapshot()
            item["guard_status"] = _guard_status_view(snap, admin=True)
            item["detail"] = snap["admin_detail"]
        staff.append(item)
    out["staff"] = staff
    return out


def _face_photo(conn):
    """Face 가 지금 살펴보는 사진 id (생각 말풍선). 얼굴이 검출된 최신 사진 중
    민감·숨김 사진은 _pixel_photo 와 똑같이 알려주지 않습니다."""
    if conn is None:
        return None
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_faces'").fetchone():
            return None
        row = conn.execute(
            f"""SELECT p.id FROM photo_faces f JOIN photos p ON p.sha256 = f.sha256
                WHERE COALESCE(f.ignored, 0) = 0 AND NOT {photos.SENSITIVE_SQL} AND NOT {photos.HIDDEN_SQL}
                ORDER BY f.id DESC LIMIT 1""").fetchone()
        return row["id"] if row else None
    except Exception:
        return None


# 앉는 자리 순서: office.js 가 5칸씩 한 줄로 배치합니다 (0~4 = 첫째 줄, 5~9 = 둘째 줄).
# Porter 는 Pixel 과 Scribe 사이에 앉아 양쪽으로 사진·동영상을 건넵니다.
STAFF = [
    ("crawler", "Crawler", "콘텐츠 수집", _crawler),
    ("pixel", "Pixel", "이미지 분석", _pixel),
    ("porter", "Porter", "아이폰 사진 접수", _porter),
    ("scribe", "Scribe", "음성 자막", _scribe),
    ("scout", "Scout", "사진 스캔", _scout),
    ("reel", "Reel", "동영상 변환", _reel),
    ("cloud", "Cloud", "Drive·SD카드·PC 백업", _cloud),
    ("echo", "Echo", "텔레그램 응대", _echo),
    ("face", "Face", "인물 라벨링", _face),
    ("guard", "보안관", "네트워크 보안", _guard),
]

# 직원별 프로필 카드 (업무 보고 팝업 맨 위). 색은 3D 사무실의 옷 색(office.js LOOKS.shirt)과 맞춥니다.
PROFILES = {
    "crawler": {
        "avatar": "📰", "role": "콘텐츠 수집가", "dept": "뉴스·블로그 수집",
        "bio": "세상 돌아가는 소식을 먼저 주워 오는 발 빠른 기록 담당.",
        "hours": "정해진 시각 · 수동 호출", "skills": ["뉴스 크롤링", "아카이브 정리", "중복 링크 제거"],
        "color": "#2563eb",
    },
    "pixel": {
        "avatar": "🔍", "role": "이미지 분석관", "dept": "사진 AI 분석·태깅",
        "bio": "사진 한 장 한 장을 들여다보고 무슨 장면인지 정리하는 관찰자.",
        "hours": "상시 대기 · 새 사진 즉시", "skills": ["이미지 설명", "태그 분류", "민감 사진 제외"],
        "color": "#db2777",
    },
    "porter": {
        "avatar": "📦", "role": "사진 접수 담당", "dept": "아이폰 USB·Wi-Fi 전달",
        "bio": "어느 길로 오든 사진은 일단 나를 거쳐 간다. 빠뜨리지 않고 차곡차곡.",
        "hours": "상시 대기 · 전달 즉시", "skills": ["USB 자동 복사", "Wi-Fi 수신", "중복 해시 확인"],
        "color": "#16a34a",
    },
    "scribe": {
        "avatar": "🎙️", "role": "자막 기록가", "dept": "영상 음성 인식·자막",
        "bio": "영상 속 목소리를 듣고 글로 옮겨 적는 조용한 필기 담당.",
        "hours": "동영상 대기 시 자동 · 호출 가능", "skills": ["음성 인식", "한국어 자막", "동영상 분류"],
        "color": "#be123c",
    },
    "scout": {
        "avatar": "🔭", "role": "사진 탐색가", "dept": "Data 디스크 스캔·색인",
        "bio": "새로 들어온 파일을 제일 먼저 훑어 색인표에 올리는 탐색 담당.",
        "hours": "상시 대기 · 수동 호출", "skills": ["매체 스캔", "중복 파일 탐지", "색인 갱신"],
        "color": "#ea580c",
    },
    "reel": {
        "avatar": "🎬", "role": "영상 변환가", "dept": "동영상 H.264·재생 변환",
        "bio": "아이폰 영상을 어디서든 잘 돌아가는 모습으로 바꿔 주는 변환 담당.",
        "hours": "상시 대기 · 변환 요청 시", "skills": ["H.264 변환", "재생 호환 변환", "진행률 기록"],
        "color": "#7c3aed",
    },
    "cloud": {
        "avatar": "☁️", "role": "백업 파수꾼", "dept": "Google Drive·SD카드·PC 외장하드 백업",
        "bio": "기록은 구름 위에, 사진은 SD카드에 한 벌 더 남겨 두고, PC 외장하드에도 한 벌 더 챙기는 보험 담당.",
        "hours": "매일 05:30 SD카드 · 12:30 Drive · 4회 PC 외장하드", "skills": ["드라이브 동기화", "SD카드 복사", "PC 외장하드 백업", "삭제분 30일 보관"],
        "color": "#0891b2",
    },
    "echo": {
        "avatar": "💬", "role": "메신저 응대", "dept": "텔레그램 챗봇 응대",
        "bio": "텔레그램에서 말을 걸면 가장 먼저 대답하는 창구 담당.",
        "hours": "상시 대기 · 메시지 즉시", "skills": ["텔레그램 응대", "명령 라우팅", "기록 요약"],
        "color": "#ca8a04",
    },
    "face": {
        "avatar": "🧑‍🤝‍🧑", "role": "인물 라벨링", "dept": "얼굴 검출 · 그룹화",
        "bio": "사진 속 얼굴을 찾아 비슷한 사람끼리 묶어 둡니다. 이름을 붙여 주시면 앞으로는 알아서 챙겨요.",
        "hours": "인물 사진 도착 시 자동 · 호출 가능", "skills": ["얼굴 검출", "자동 묶기", "인물 라벨링"],
        "color": "#ec4899",
    },
    "guard": {
        "avatar": "🛡️", "role": "네트워크 보안관", "dept": "외부 접속 감시 · 차단",
        "bio": "돌아오는 문서 창구는 하나지만 네트워크 문은 여럿. 수상한 발길(.env·/wp-admin …)은 바로 막아 세우고 기록을 남깁니다.",
        "hours": "상시 감시 · 스캔 경로 자동 차단", "skills": ["외부 접속 감시", "스캔 경로 자동 차단", "IP 블랙리스트"],
        "color": "#0f766e",
    },
}


def _profile(key):
    profile = PROFILES.get(key)
    if not profile:
        return None
    return dict(profile, skills=list(profile["skills"]))


# 생각 말풍선에 보여줄 미리보기 사진 (작업 중일 때만). 직원 키 -> 사진 id 를 찾는 함수
THINK_PHOTO = {"pixel": _pixel_photo, "porter": _porter_photo, "face": _face_photo}


def staff_state(busy, last_active, now):
    """(상태, 퇴근까지 남은 초). 작업이 끝나면 5분 동안 자고, 그래도 일이 없으면 퇴근합니다."""
    idle = now - last_active
    if busy or idle < LINGER_SECONDS:
        return "working", None
    if idle < LINGER_SECONDS + NAP_SECONDS:
        return "sleeping", int(LINGER_SECONDS + NAP_SECONDS - idle)
    return "off", None


def record_handoff(to, photo_id=None, kind="photo", sender="porter"):
    """포터가 사진·동영상을 직원에게 건넨 일을 기록합니다 (3D 사무실 전달 애니메이션용).
    to: ["pixel"] 또는 ["pixel", "scribe"]. 오래된 것부터 최근 HANDOFF_MAX 건까지 남습니다."""
    global _handoff_seq
    with _lock:
        _handoff_seq += 1
        event = {
            "id": _handoff_seq, "from": sender, "to": list(to), "photo_id": photo_id,
            "kind": "video" if kind == "video" else "photo",
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        _handoffs.append(event)
        _cache["at"] = 0.0
        _cache["data"] = None
    return dict(event)


def _handoffs_view(conn):
    """최근 전달 기록 사본. 민감 사진은 photo_id 를 숨깁니다 (기록된 뒤 민감으로 바뀐 경우에도)."""
    items = []
    for event in list(_handoffs):
        item = dict(event)
        item["to"] = list(event["to"])
        if item["photo_id"] is not None:
            photo_id = None
            if conn is not None:
                try:
                    row = conn.execute(f"SELECT p.id FROM photos p WHERE p.id = ? AND NOT {photos.SENSITIVE_SQL}",
                                       (item["photo_id"],)).fetchone()
                    photo_id = row["id"] if row else None
                except Exception:   # 민감 여부를 확인할 수 없으면 id 를 보여주지 않습니다
                    photo_id = None
            item["photo_id"] = photo_id
        items.append(item)
    return items


def _until_text(iso):
    until = datetime.fromisoformat(iso)
    day = "오늘" if until.date() == datetime.now(until.tzinfo).date() else "내일"
    return f"{day} 오전 {until.hour}시"


def _collect():
    now = time.time()
    conn, _ = photos._db()
    staff = []
    try:
        for key, name, role, probe in STAFF:
            transfers, recent = [], []
            guard_snap = None
            try:
                if key == "porter":
                    busy, last, detail, transfers, recent = _porter_flow(conn)
                elif key == "guard":
                    guard_snap = _guard_snapshot()
                    busy, last, detail = _guard_probe(guard_snap)
                else:
                    busy, last, detail = probe(conn)
            except Exception as exc:  # 한 서비스의 기록이 깨져도 나머지는 보여줍니다
                busy, last, detail = False, 0.0, f"상태를 읽지 못함 ({type(exc).__name__})"
            if busy:
                _seen_busy[key] = now
            last = min(max(last, _seen_busy.get(key, 0.0)), now)
            # 불려 온 직원은 할 일이 없으면 바로 자기 시작하므로 작업 중으로 보이는 시간을 뺍니다
            state, leave_in = staff_state(busy, max(last, _called.get(key, 0.0) - LINGER_SECONDS), now)
            photo_id = None
            if busy and key in THINK_PHOTO:
                try:
                    photo_id = THINK_PHOTO[key](conn)
                except Exception:   # 미리보기를 못 찾아도 직원 상태는 보여줍니다
                    photo_id = None
            hold = staff_hold.get(key)
            if hold and busy:
                detail = f"하던 일까지 마치고 멈추는 중{f' · {detail}' if detail else ''}"
            elif hold:   # 남은 취침 시간을 기다리지 않고 바로 바꿉니다
                state, leave_in = ("paused" if hold["mode"] == "pause" else "off"), None
                detail = "부를 때까지 쉽니다" if hold["mode"] == "pause" else f"{_until_text(hold['until'])}까지 쉽니다"
            entry = {
                "key": key, "name": name, "role": role, "state": state, "detail": detail, "leave_in": leave_in,
                "hold": hold, "holdable": key in staff_hold.KEYS,
                "last_active": datetime.fromtimestamp(last).astimezone().isoformat(timespec="seconds") if last else None,
                "photo_id": photo_id, "profile": _profile(key),
            }
            if key == "porter":   # 포터 작업 목록: 진행 중인 전달(transfers)과 최근 완료 전달(recent)
                entry["transfers"] = transfers
                entry["recent"] = recent
            if key == "face":     # 페이스: 얼굴·그룹 현황과 스캔 진행률 (팝업 카드)
                entry["face_stats"] = _face_stats(conn)
                scan = _face_scan()
                entry["face_scan"] = {k: scan.get(k) for k in (
                    "running", "done", "total", "faces_found", "matched", "errors",
                    "started_at", "finished_at", "last_message", "stopped", "engine", "workers")}
                progress = _face_progress_base(conn)
                progress["eta_seconds"] = _face_eta_seconds(progress, scan)
                entry["face_progress"] = progress
                try:
                    entry["face_engine"] = faces.get_face_engine_state()
                except Exception:
                    entry["face_engine"] = {"engine": None, "label": "", "local_fallback_available": False}
            if key == "reel":     # 릴: 동영상 H.264 변환 전체 진행률 (팝업 카드)
                entry["reel_progress"] = _reel_progress_base(conn)
            if key == "cloud":    # 클라우드: SD카드 백업 결과 (팝업 카드)
                entry["disk_backup"] = _disk_backup_view()
            if key == "guard":    # 보안관: 네트워크 보안 현황 (외부 IP 상세는 api_office 가 관리자에게만 붙임)
                entry["guard_status"] = _guard_status_view(guard_snap or _guard_snapshot(), admin=False)
            staff.append(entry)
        handoffs = _handoffs_view(conn)
    finally:
        if conn is not None:
            conn.close()
    return {"staff": staff, "nap_seconds": NAP_SECONDS, "storage": _attach_detach(_storage()), "handoffs": handoffs,
            "uploads": _uploads()}


def _attach_detach(storage):
    """storage 항목(복사본)에 분리(detach) 상태를 붙입니다 — Data 사진 매체와 Backup · MyPassport(백업 디스크) 모두."""
    view = _detach_view()
    out = []
    for s in storage or []:
        item = dict(s) if isinstance(s, dict) else s
        if isinstance(item, dict):
            if view.get("state") == "idle" or not view.get("disk") or view.get("disk") == item.get("name"):
                item["detach"] = view
            else:
                item["detach"] = {**view, "state": "idle"}   # 다른 디스크의 분리 상태
        out.append(item)
    return out


@bp.route("/api/office")
def api_office():
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    # 포터 팝업·진행 중 전달이 있으면 office.js 가 fresh=1 로 불러 2초 캐시를 건너뜁니다
    fresh = request.args.get("fresh") == "1" or disk_detach.active()
    with _lock:
        if fresh or _cache["data"] is None or time.time() - _cache["at"] > CACHE_SECONDS:
            _cache["data"] = _collect()
            _cache["at"] = time.time()
        data = _cache["data"]
    return jsonify(_office_view(data, bool(_auth["is_admin"]())))


# ---------------------------------------------------------------- 자리를 눌러 출근시키기: (시작했나?, 안내)

def _call_crawler(conn):
    return crawl_runner.start_crawl("")


def _call_pixel(conn):
    if not _medium_connected():
        return False, "Data 디스크가 연결되지 않아 분석할 수 없습니다."
    cfg = photo_ai.load_ai_config()
    count = len(photo_ai.todo(conn, cfg))
    if not count:
        return False, "분석할 새 사진이 없습니다."
    photo_ai.pick_model(dict(cfg, timeout=5))
    photo_ai.start_background()
    return True, f"사진 {count:,}장 분석을 시작했습니다."


def _call_scout(conn):
    if not _medium_connected():
        return False, "Data 디스크가 연결되지 않아 스캔할 수 없습니다."
    photos._start_scan()
    return True, "사진 스캔을 시작했습니다."


def _call_reel(conn):
    count = len(pix.transcode_todo(conn))
    if not count:
        return False, "변환할 동영상이 없습니다."
    if not _medium_connected():
        return False, "Data 디스크가 연결되지 않아 변환할 수 없습니다."
    pix.start_transcode_background()
    return True, f"동영상 {count:,}개 변환을 시작했습니다."


def _call_cloud(conn):
    if backup.start_all():
        return True, "SD카드 백업을 시작했습니다. 끝나면 Drive 백업을 이어서 합니다."
    return True, "SD카드가 연결되지 않아 Drive 백업만 시작했습니다."


def _call_porter(conn):
    return False, "아이폰 앱에서 사진을 보내면 일을 시작합니다."


def _call_echo(conn):
    return False, "텔레그램으로 말을 걸면 일을 시작합니다."


def _call_scribe(conn):
    cfg = photo_stt.load_stt_config()
    count = len(photo_stt.todo(conn, cfg))
    if not count:
        return False, "음성 인식할 동영상이 없습니다."
    photo_stt.check_model(dict(cfg, timeout=5))
    photo_stt.start_background()
    return True, f"동영상 {count:,}개 음성 인식을 시작했습니다."


def _call_face(conn):
    try:
        return faces.start_face_scan_from_office()
    except Exception as exc:   # 시작하지 못해도 사무실 호출이 500 으로 끊기지 않게
        return False, f"얼굴 스캔을 시작하지 못했습니다: {type(exc).__name__}: {exc}"


def _call_guard(conn):
    return False, GUARD_CALL_MESSAGE


# 직원 -> (부르는 함수, 관리자만). 자리를 눌러 일을 시작하는 것은 열람이 아니므로 모두 관리자만 할 수 있습니다.
CALLS = {
    "crawler": (_call_crawler, True),
    "pixel": (_call_pixel, True),
    "scout": (_call_scout, True),
    "reel": (_call_reel, True),
    "cloud": (_call_cloud, True),
    "porter": (_call_porter, True),
    "echo": (_call_echo, True),
    "scribe": (_call_scribe, True),
    "face": (_call_face, True),
    "guard": (_call_guard, True),
}


@bp.route("/api/office/cloud/stop", methods=["POST"])
def api_office_cloud_stop():
    """실행 중인 Cloud 백업 정지 (관리자). body: {target: "all"|"disk_backup"|"drive_backup"|"wsl_toshiba"}.
    systemctl --user stop --no-block (안전 SIGTERM)으로 요청하고, 요청한 목록을 돌려줍니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    target = body.get("target") or "all"
    if target not in CLOUD_STOP_TARGETS:
        return jsonify({"error": "잘못된 요청입니다"}), 400
    stopped = stop_cloud_backups(target)
    _cache["at"] = 0.0
    labels = [s["label"] for s in stopped if s.get("ok")]
    if not stopped:
        message = "지금 실행 중인 백업이 없습니다."
    elif labels:
        message = f"{', '.join(labels)} 정지를 요청했습니다."
    else:
        message = "정지를 요청하지 못했습니다."
    return jsonify({"success": True, "target": target, "stopped": stopped, "message": message})


@bp.route("/api/office/hold", methods=["POST"])
def api_office_hold():
    """일시 정지·퇴근 (관리자). body: {key, mode: "pause"|"off"}. 하던 한 장을 마치고 멈춥니다. 다시 부르면 풀립니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    try:
        hold = staff_hold.hold(body.get("key"), body.get("mode"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    _called.pop(body["key"], None)
    _cache["at"] = 0.0
    message = "일시 정지합니다. 부르면 이어서 일합니다." if hold["mode"] == "pause" \
        else f"퇴근합니다. {_until_text(hold['until'])}부터 다시 일합니다."
    return jsonify({"success": True, "hold": hold, "message": message})


@bp.route("/api/office/call", methods=["POST"])
def api_office_call():
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    if not _auth["is_admin"]():
        return _admin_required()   # 자리를 눌러 일을 시작하는 것은 열람이 아니므로 관리자만
    key = (request.get_json(silent=True) or {}).get("key")
    if key not in CALLS:
        return jsonify({"error": "그런 직원이 없습니다."}), 404
    if disk_detach.active():
        return jsonify({"error": "디스크 분리 준비 중이라 새 작업을 시작할 수 없습니다. 분리가 끝나거나 취소된 뒤 다시 시도해 주세요.",
                        "code": "disk_detaching"}), 409
    call, admin_only = CALLS[key]
    if admin_only and not _auth["is_admin"]():
        return _admin_required()
    released = staff_hold.release(key)   # 쉬던 직원을 부르면 다시 자동으로도 출근합니다
    with _lock:
        _cache["at"] = 0.0
        working = next(s for s in _collect()["staff"] if s["key"] == key)["state"] == "working"
        if working and released:
            return jsonify({"started": False, "message": "계속 일합니다. 이미 멈추던 중이었다면 잠시 뒤 다시 불러 주세요."})
        if working:
            return jsonify({"started": False, "message": "이미 일하고 있습니다."})
        conn, _ = photos._db()
        try:
            started, message = call(conn)
        except photo_ai.LLMError as exc:
            started, message = False, str(exc)
        except Exception as exc:
            return jsonify({"error": f"시작하지 못했습니다: {exc}"}), 500
        finally:
            if conn is not None:
                conn.close()
        _called[key] = time.time()
        _cache["data"] = None
    return jsonify({"started": started, "message": message})


# ---------------------------------------------------------------- 대기 작업 자동 출근 워처 (Face·Scribe·Pixel)

# 대시보드가 살아 있는 동안 미스캔 인물 사진(Face)·미변환 동영상(Scribe)·미분석 사진(Pixel) 대기분을
# 주기적으로 확인해 할 일이 있으면 스스로 출근시킵니다. 한 번 점검에 최대 한 명만 새로 깨워 GPU 부담을
# 줄이고, PC 가 깨어 있으면 다음 점검(1분)마다 이어서 깨웁니다.
# start_auto_dispatch_watcher 가 띄우는 데몬 스레드 하나만 돕니다.
AUTO_DISPATCH_ENV = "DASHBOARD_OFFICE_AUTO_DISPATCH"
AUTO_DISPATCH_INTERVAL_ENV = "DASHBOARD_OFFICE_AUTO_DISPATCH_SECONDS"
AUTO_DISPATCH_DELAY_ENV = "DASHBOARD_OFFICE_AUTO_DISPATCH_INITIAL_DELAY"
AUTO_DISPATCH_INTERVAL_SECONDS = 60.0      # 1분마다 대기 작업 확인
AUTO_DISPATCH_INITIAL_DELAY_SECONDS = 20.0 # 앱 시작 직후엔 잠깐 기다렸다 첫 점검 (시작이 빠르도록)
SCRIBE_AUTO_START_ENV = "DASHBOARD_SCRIBE_AUTO_START"
SCRIBE_AUTO_COOLDOWN_ENV = "DASHBOARD_SCRIBE_AUTO_COOLDOWN"
SCRIBE_AUTO_COOLDOWN_SECONDS = 300
SCRIBE_REACHABLE_TIMEOUT = 1.5             # llm-dashboard PC가 잠들어 있으면 빨리 포기
PIXEL_AUTO_START_ENV = "DASHBOARD_PIXEL_AUTO_START"
PIXEL_AUTO_COOLDOWN_ENV = "DASHBOARD_PIXEL_AUTO_COOLDOWN"
PIXEL_AUTO_COOLDOWN_SECONDS = 60           # 이미지 분석 자동 시작 뒤 같은 점검이 반복되지 않게
PIXEL_REACHABLE_TIMEOUT = 1.5              # llm-dashboard PC가 잠들어 있으면 빨리 포기
FACE_DISPATCH_LIMIT = 200                  # 자동 출근 시 한 번에 스캔할 최대 사진 수
# 얼굴 인식(Face)은 PC 가 꺼져 있어도 Wake-on-LAN 으로 깨우지 않습니다 — Pi 로컬 CPU 로만 실행합니다.
# (photo_ai 이미지 분석·음성 인식의 WoL 경로는 그대로 유지합니다.)

_auto_dispatch_tick_lock = threading.Lock()   # 틱 점검 중복 실행 방지
_auto_dispatch_state = {"last_tick_at": 0.0, "last_scribe_started_at": 0.0, "last_pixel_started_at": 0.0,
                        "last_dispatched": None}
DISPATCH_ORDER = ("face", "scribe", "pixel")   # 기본 순서 — 마지막으로 깨운 직원 다음부터 돌면서 한 명만 새로 깨움
_watcher_lock = threading.Lock()
_watcher_thread = None
_watcher_stop_event = None
_tick_now_event = threading.Event()           # 얼굴 스캔 한 묶음이 끝나면 기다리지 않고 바로 다음 점검


def request_auto_dispatch_tick():
    """워처가 다음 간격을 기다리지 않고 곧바로 한 번 더 점검하게 합니다 (Face 연속 처리용)."""
    _tick_now_event.set()


def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 자동 출근 워처 스레드를 띄우지 않습니다 (iphone_usb·pi_metrics 와 같은 규칙)."""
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


def _env_flag_enabled(name, default=True):
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_float(name, default, minimum):
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    return max(minimum, value)


def auto_dispatch_watcher_enabled(app=None):
    """자동 출근 워처 사용 여부. DASHBOARD_OFFICE_AUTO_DISPATCH=0 · TESTING · 단위 테스트 실행 중이면 꺼짐."""
    if not _env_flag_enabled(AUTO_DISPATCH_ENV, True):
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def auto_dispatch_interval():
    return _env_float(AUTO_DISPATCH_INTERVAL_ENV, AUTO_DISPATCH_INTERVAL_SECONDS, 1.0)


def auto_dispatch_initial_delay():
    return _env_float(AUTO_DISPATCH_DELAY_ENV, AUTO_DISPATCH_INITIAL_DELAY_SECONDS, 0.0)


def scribe_auto_enabled():
    """Scribe 대기분 자동 시작 사용 여부. DASHBOARD_SCRIBE_AUTO_START=0 이면 꺼짐."""
    return _env_flag_enabled(SCRIBE_AUTO_START_ENV, True)


def scribe_auto_cooldown():
    return _env_float(SCRIBE_AUTO_COOLDOWN_ENV, SCRIBE_AUTO_COOLDOWN_SECONDS, 0.0)


def pixel_auto_enabled(app=None):
    """Pixel(이미지 분석) 대기분 자동 시작 사용 여부.
    DASHBOARD_PIXEL_AUTO_START=0 · TESTING · 단위 테스트 실행 중이면 꺼짐."""
    if not _env_flag_enabled(PIXEL_AUTO_START_ENV, True):
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def pixel_auto_cooldown():
    return _env_float(PIXEL_AUTO_COOLDOWN_ENV, PIXEL_AUTO_COOLDOWN_SECONDS, 0.0)


def reset_auto_dispatch_state():
    """테스트용: 자동 출근 워처의 쿨다운·마지막 점검 기록을 처음으로 되돌립니다."""
    with _auto_dispatch_tick_lock:
        _auto_dispatch_state.update({"last_tick_at": 0.0, "last_scribe_started_at": 0.0,
                                     "last_pixel_started_at": 0.0, "last_dispatched": None})


def _pending_person_photo_rows(conn):
    """아직 얼굴을 스캔하지 않은 인물 사진 후보 (얼굴 없다고 기록한 사진·민감 제외, 숨김은 포함)."""
    return photo_faces.pending_scan_candidates(conn, only_people=True)


def _auto_dispatch_face(app=None):
    """미스캔 인물 사진이 남아 있으면 Face 를 자동으로 출근시킵니다.

    비활성·이미 스캔 중·쿨다운(기본 60초)·엔진 상태 확인은 faces.auto_trigger_face_scan 이 함께 봅니다.
    """
    out = {"checked": False, "started": False, "reason": "", "count": None, "message": ""}
    if not faces.auto_scan_enabled(app):
        out["reason"] = "disabled"
        return out
    if disk_detach.active():
        out["reason"] = "disk_detaching"
        return out
    if staff_hold.held("face"):
        out["reason"] = "held"
        return out
    try:
        scan = faces.get_face_scan_state() or {}
    except Exception:
        scan = {}
    if scan.get("running"):
        out["reason"] = "already_running"
        return out
    try:
        status = faces.auto_scan_status(app) or {}
        remaining = int(status.get("cooldown_remaining") or 0)
    except Exception:
        remaining = 0
    if remaining > 0:
        out.update(reason="cooldown", retry_after=remaining)
        return out

    conn, _ = photos._db()
    if conn is None:
        out["reason"] = "no_db"
        return out
    try:
        rows = _pending_person_photo_rows(conn)
        count = len(rows)
        photo_ids = [int(r["id"]) for r in rows[:FACE_DISPATCH_LIMIT]]
    finally:
        conn.close()
    out.update(checked=True, count=count)
    if count <= 0:
        out["reason"] = "no_work"
        return out

    res = faces.auto_trigger_face_scan(photo_ids=photo_ids, reason="backlog", app=app,
                                       limit=FACE_DISPATCH_LIMIT, only_people=True)
    res = res if isinstance(res, dict) else {}
    out.update(started=bool(res.get("started")), reason=res.get("reason") or "error",
               message=res.get("message") or "")
    if res.get("engine"):
        out["engine"] = res.get("engine")
    if res.get("retry_after") is not None:
        out["retry_after"] = res.get("retry_after")
    # 얼굴 인식은 PC 가 꺼져 있으면 깨우지 않습니다 — Pi 로컬 CPU 로만 처리하도록 두고 WoL 은 보내지 않습니다.
    return out


def _auto_dispatch_scribe(app=None):
    """음성 인식 대기 동영상이 남아 있으면 Scribe 를 자동으로 출근시킵니다 (PC가 깨어 있을 때만)."""
    out = {"checked": False, "started": False, "reason": "", "count": None, "message": ""}
    if not scribe_auto_enabled():
        out["reason"] = "disabled"
        return out
    if disk_detach.active():
        out["reason"] = "disk_detaching"
        return out
    if staff_hold.held("scribe"):
        out["reason"] = "held"
        return out
    if _is_locked(photo_stt.STT_LOCK, lambda: pix._lock_holder(photo_stt.STT_LOCK)):
        out["reason"] = "already_running"
        return out
    cooldown = scribe_auto_cooldown()
    now = time.time()
    last = float(_auto_dispatch_state.get("last_scribe_started_at") or 0.0)
    if cooldown > 0 and last and now - last < cooldown:
        remaining = max(1, int(cooldown - (now - last)) + 1)
        out.update(reason="cooldown", retry_after=remaining)
        return out
    try:
        cfg = photo_stt.load_stt_config()
    except Exception as exc:
        out.update(reason="config_error", message=f"{type(exc).__name__}: {exc}")
        return out
    if not isinstance(cfg, dict) or not str(cfg.get("base_url") or "").strip():
        out["reason"] = "not_configured"
        return out
    conn, _ = photos._db()
    if conn is None:
        out["reason"] = "no_db"
        return out
    try:
        rows = photo_stt.todo(conn, cfg)
        count = len(rows)
    finally:
        conn.close()
    out.update(checked=True, count=count)
    if count <= 0:
        out["reason"] = "no_work"
        return out
    try:
        reachable = bool(photo_ai.llm_host_reachable(cfg.get("base_url"), timeout=SCRIBE_REACHABLE_TIMEOUT))
    except Exception:
        reachable = False
    if reachable:
        try:
            wol.notify_awake()   # PC 가 응답하면 깨우기 실패 쿨다운을 즉시 해제합니다
        except Exception:
            pass
    if not reachable:
        out["reason"] = "pc_unreachable"
        try:
            remaining = int(wol.failure_cooldown_remaining() or 0)
        except Exception:
            remaining = 0
        if remaining > 0:
            out["wol_cooldown_remaining"] = remaining   # 실패 쿨다운 중 — 다시 WoL 을 보내지 않고 조용히 대기
        return out
    try:
        via = photo_stt.start_background()
    except Exception as exc:
        out.update(reason="error", message=f"{type(exc).__name__}: {exc}")
        return out
    if not via:   # 그사이 다른 경로가 먼저 시작함
        out["reason"] = "already_running"
        return out
    _auto_dispatch_state["last_scribe_started_at"] = time.time()
    out.update(started=True, reason="started", via=via,
               message=f"동영상 {count:,}개 음성 인식 대기분을 자동으로 시작했습니다.")
    return out


def _auto_dispatch_pixel(app=None):
    """이미지 분석(AI 사진 분석) 대기 사진이 남아 있으면 Pixel 을 자동으로 출근시킵니다.

    PC(llm-dashboard)가 깨어 있고 Data 디스크가 연결돼 있으며, 지금 돌고 있지 않을 때만 시작합니다.
    DASHBOARD_PIXEL_AUTO_START=0 이면 끄고, 쿨다운은 DASHBOARD_PIXEL_AUTO_COOLDOWN(기본 60초)입니다.
    """
    out = {"checked": False, "started": False, "reason": "", "count": None, "message": ""}
    if not pixel_auto_enabled(app):
        out["reason"] = "disabled"
        return out
    if disk_detach.active():
        out["reason"] = "disk_detaching"
        return out
    if staff_hold.held("pixel"):
        out["reason"] = "held"
        return out
    if _is_locked(photo_ai.AI_LOCK, lambda: pix._lock_holder(photo_ai.AI_LOCK)):
        out["reason"] = "already_running"
        return out
    cooldown = pixel_auto_cooldown()
    now = time.time()
    last = float(_auto_dispatch_state.get("last_pixel_started_at") or 0.0)
    if cooldown > 0 and last and now - last < cooldown:
        remaining = max(1, int(cooldown - (now - last)) + 1)
        out.update(reason="cooldown", retry_after=remaining)
        return out
    try:
        cfg = photo_ai.load_ai_config()
    except Exception as exc:
        out.update(reason="config_error", message=f"{type(exc).__name__}: {exc}")
        return out
    if not isinstance(cfg, dict) or not str(cfg.get("base_url") or "").strip():
        out["reason"] = "not_configured"
        return out
    if not _medium_connected():
        out["reason"] = "no_medium"
        return out
    conn, _ = photos._db()
    if conn is None:
        out["reason"] = "no_db"
        return out
    try:
        rows = photo_ai.todo(conn, cfg)
        count = len(rows)
    finally:
        conn.close()
    out.update(checked=True, count=count)
    if count <= 0:
        out["reason"] = "no_work"
        return out
    try:
        reachable = bool(photo_ai.llm_host_reachable(cfg.get("base_url"), timeout=PIXEL_REACHABLE_TIMEOUT))
    except Exception:
        reachable = False
    if reachable:
        try:
            wol.notify_awake()   # PC 가 응답하면 깨우기 실패 쿨다운을 즉시 해제합니다
        except Exception:
            pass
    if not reachable:
        out["reason"] = "pc_unreachable"
        try:
            remaining = int(wol.failure_cooldown_remaining() or 0)
        except Exception:
            remaining = 0
        if remaining > 0:
            out["wol_cooldown_remaining"] = remaining   # 실패 쿨다운 중 — 다시 WoL 을 보내지 않고 조용히 대기
        return out
    try:
        via = photo_ai.start_background()
    except Exception as exc:
        out.update(reason="error", message=f"{type(exc).__name__}: {exc}")
        return out
    if not via:   # 그사이 다른 경로가 먼저 시작함
        out["reason"] = "already_running"
        return out
    _auto_dispatch_state["last_pixel_started_at"] = time.time()
    out.update(started=True, reason="started", via=via,
               message=f"사진 {count:,}장 이미지 분석 대기분을 자동으로 시작했습니다.")
    return out


def _dispatch_order():
    """이번 점검에서 볼 순서 — 마지막으로 출근시긴 직원 다음 순서부터 Face → Scribe → Pixel 순환.
    (= 한 직원의 대기분이 많아 연속 처리로 이어져도 Scribe·Pixel 이 굶지 않습니다.)"""
    last = _auto_dispatch_state.get("last_dispatched")
    if last not in DISPATCH_ORDER:
        return list(DISPATCH_ORDER)
    start = (DISPATCH_ORDER.index(last) + 1) % len(DISPATCH_ORDER)
    return list(DISPATCH_ORDER[start:] + DISPATCH_ORDER[:start])


def run_auto_dispatch_tick(app=None):
    """대기 작업을 한 번 점검해, 할 일이 있으면 Face·Scribe·Pixel 중 한 명만 새로 출근시킵니다.

    한 틱에 최대 1명만 깨워(PC가 막 깨어났을 때 무거운 모델 두 개가 동시에 뜨지 않게) GPU 부담을 줄입니다.
    순서는 Face → Scribe → Pixel 이고, 한 명을 깨우면 다음 틱은 그 다음 직원부터 돌아 봅니다(순환).
    앞의 직원이 시작되지 못했으면(할 일 없음·이미 돌고 있음·엔진 문제·쿨다운 등) 다음 직원도 점검합니다.
    워처는 1분마다 돌기 때문에 PC 가 깨어 있으면 다음 점검에서 이어서 출근시킵니다(Face 는 한 묶음이
    끝나면 바로 다음 점검을 깨웁니다).
    돌려줌: {"dispatched": "face"|"scribe"|"pixel"|None, "face": {...}, "scribe": {...}, "pixel": {...}}
    """
    with _auto_dispatch_tick_lock:
        result = {"dispatched": None,
                  "face": {"checked": False, "started": False, "reason": "not_checked", "count": None},
                  "scribe": {"checked": False, "started": False, "reason": "not_checked", "count": None},
                  "pixel": {"checked": False, "started": False, "reason": "not_checked", "count": None}}
        handlers = {"face": _auto_dispatch_face, "scribe": _auto_dispatch_scribe, "pixel": _auto_dispatch_pixel}
        try:
            if disk_detach.active():   # 💾 디스크 분리 준비 중 — 누구도 새로 출근시키지 않습니다
                for key in handlers:
                    result[key] = {"checked": False, "started": False, "reason": "disk_detaching", "count": None}
                return result
            order = _dispatch_order()
            for pos, key in enumerate(order):
                try:
                    res = handlers[key](app)
                except Exception as exc:   # 어떤 오류에도 워처는 죽지 않고 결과만 남깁니다
                    res = {"checked": False, "started": False, "reason": "error",
                           "count": None, "message": f"{type(exc).__name__}: {exc}"}
                result[key] = res
                if res.get("started"):
                    result["dispatched"] = key
                    _auto_dispatch_state["last_dispatched"] = key
                    for rest in order[pos + 1:]:   # 이번 틱에서 보지 않은 나머지 직원
                        result[rest] = {"checked": False, "started": False,
                                        "reason": f"{key}_dispatched", "count": None}
                    return result
            return result
        finally:
            _auto_dispatch_state["last_tick_at"] = time.time()


def _auto_dispatch_watcher_loop(stop_event, interval, initial_delay):
    # 앱 시작 직후엔 잠깐 기다렸다가 첫 점검을 합니다 (시작이 빨라지도록)
    if initial_delay > 0 and stop_event.wait(initial_delay):
        return
    while not stop_event.is_set():
        try:
            run_auto_dispatch_tick()
        except Exception:
            pass   # 워처 스레드는 어떤 오류에도 죽지 않습니다
        _tick_now_event.wait(interval)     # 간격만큼 쉬되, request_auto_dispatch_tick() 이면 바로 깸
        _tick_now_event.clear()
        if stop_event.is_set():
            break


def start_auto_dispatch_watcher(app=None):
    """대기 작업 자동 출근 워처 데몬 스레드를 앱당 하나만 띄웁니다 (중복 방지)."""
    global _watcher_thread, _watcher_stop_event
    if not auto_dispatch_watcher_enabled(app):
        return None
    with _watcher_lock:
        if _watcher_thread is not None and _watcher_thread.is_alive():
            return _watcher_thread
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_auto_dispatch_watcher_loop,
            args=(stop_event, auto_dispatch_interval(), auto_dispatch_initial_delay()),
            name="office-auto-dispatch-watcher", daemon=True,
        )
        _watcher_stop_event = stop_event
        _watcher_thread = thread
        thread.start()
        return thread


def stop_auto_dispatch_watcher(timeout=2.0):
    """워처 스레드를 멈춥니다 (종료·테스트용)."""
    global _watcher_thread, _watcher_stop_event
    with _watcher_lock:
        thread, event = _watcher_thread, _watcher_stop_event
        _watcher_thread = None
        _watcher_stop_event = None
    if event is not None:
        event.set()
    _tick_now_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    return thread is None or not thread.is_alive()
