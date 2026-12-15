# -*- coding: utf-8 -*-
"""대시보드 '사무실' API: 이 PC에서 도는 서비스를 직원으로 보여주기 위한 작업 상태.

상태는 세 가지입니다.
  working  지금 작업 중 (또는 방금 끝남)
  sleeping 작업이 끝나고 NAP_SECONDS(5분)가 지나지 않음 → 자리에서 취침
  off      그 뒤로도 작업이 없음 → 퇴근

마지막 작업 시각은 각 서비스가 남기는 기록(잠금 파일·로그·DB)에서 읽으므로
대시보드를 재시작하거나 아무도 보고 있지 않았어도 상태가 이어집니다.
"""

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, jsonify

import crawl_runner
import photo_ai
import photo_index as pix
import photo_share
import photos

NAP_SECONDS = 5 * 60       # 작업이 끝난 뒤 자리에서 자는 시간
LINGER_SECONDS = 20        # 몇 초 만에 끝나는 작업도 화면에 보이도록, 끝난 뒤 이만큼은 작업 중으로 봅니다
CACHE_SECONDS = 2
GDRIVE_LOCK = Path(tempfile.gettempdir()) / "myagent_gdrive_sync.lock"
GDRIVE_LOG = pix.PROJECT_ROOT / "logs" / "gdrive_sync.log"
TRANSCODE_LOG = pix.PROJECT_ROOT / "logs" / "video_transcode.log"
VIDEO_COMPAT_DIR = pix.PROJECT_ROOT / ".runtime" / "video_compat"

bp = Blueprint("office", __name__)
_auth = {"is_authenticated": lambda: False}
_cache = {"at": 0.0, "data": None}
_seen_busy = {}            # 직원 -> 마지막으로 작업 중인 것을 본 시각 (기록이 남지 않는 작업 보완)
_lock = threading.Lock()


def register_office_routes(app, is_authenticated):
    _auth["is_authenticated"] = is_authenticated
    app.register_blueprint(bp)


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
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return dt.timestamp()


def _tail_line(path, size=8192):
    """로그에서 '[' 로 시작하는 마지막 줄 (진행 상황)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    line = next((l for l in reversed(lines) if l.startswith("[")), "")
    return line.partition("]")[2].strip()[:120]


# ---------------------------------------------------------------- 직원별 상태: (작업 중?, 마지막 작업 시각, 설명)

def _crawler(conn):
    busy = _is_locked(crawl_runner.LOCK_PATH, lambda: crawl_runner.is_running()[0])
    return busy, _epoch(crawl_runner.last_run().get("finished_at")), _tail_line(crawl_runner.LOG_PATH) if busy else ""


def _pixel(conn):
    busy = _is_locked(photo_ai.AI_LOCK, lambda: pix._lock_holder(photo_ai.AI_LOCK))
    last = conn.execute("SELECT MAX(analyzed_at) FROM photo_ai").fetchone()[0] if conn else None
    return busy, _epoch(last), _tail_line(pix.PROJECT_ROOT / "logs" / "photo_ai.log") if busy else ""


def _scout(conn):
    busy = _is_locked(pix.SCAN_LOCK, pix.scan_running)
    last = conn.execute("SELECT MAX(last_scan_finished_at) FROM media").fetchone()[0] if conn else None
    return busy, max(_epoch(last), _mtime(pix.SCAN_LOG)), _tail_line(pix.SCAN_LOG) if busy else ""


def _reel(conn):
    busy = _is_locked(pix.TRANSCODE_LOCK, pix.transcode_job)
    detail = _tail_line(TRANSCODE_LOG) if busy else ""
    for job in list(photos._compat_jobs.values()):  # 동영상을 열 때 바로 하는 변환
        if job["state"] in ("queued", "converting"):
            busy, detail = True, f"재생용 변환 {round(job['progress'] * 100)}%"
    return busy, max(_mtime(TRANSCODE_LOG), _mtime(VIDEO_COMPAT_DIR)), detail


def _cloud(conn):
    busy = False
    try:
        os.kill(int(GDRIVE_LOCK.read_text().strip()), 0)
        busy = True
    except (OSError, ValueError):
        pass
    return busy, _mtime(GDRIVE_LOG), "바뀐 파일을 맞추는 중" if busy else ""


def _porter(conn):
    last, today = None, 0
    if conn and conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'phone_uploads'").fetchone():
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        since = midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
        last, today = conn.execute(
            "SELECT MAX(uploaded_at), COALESCE(SUM(uploaded_at >= ?), 0) FROM phone_uploads", (since,)).fetchone()
    last = _epoch(last) if last else 0.0
    return time.time() - last < 60, last, f"오늘 {today:,}개 받음" if today else ""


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


STAFF = [
    ("crawler", "Crawler", "콘텐츠 수집", _crawler),
    ("pixel", "Pixel", "이미지 분석", _pixel),
    ("scout", "Scout", "사진 스캔", _scout),
    ("reel", "Reel", "동영상 변환", _reel),
    ("cloud", "Cloud", "Drive 동기화", _cloud),
    ("porter", "Porter", "아이폰 사진 접수", _porter),
    ("echo", "Echo", "텔레그램 응대", _echo),
]


def staff_state(busy, last_active, now):
    """(상태, 퇴근까지 남은 초). 작업이 끝나면 5분 동안 자고, 그래도 일이 없으면 퇴근합니다."""
    idle = now - last_active
    if busy or idle < LINGER_SECONDS:
        return "working", None
    if idle < LINGER_SECONDS + NAP_SECONDS:
        return "sleeping", int(LINGER_SECONDS + NAP_SECONDS - idle)
    return "off", None


def _collect():
    now = time.time()
    conn, _ = photos._db()
    staff = []
    try:
        for key, name, role, probe in STAFF:
            try:
                busy, last, detail = probe(conn)
            except Exception as exc:  # 한 서비스의 기록이 깨져도 나머지는 보여줍니다
                busy, last, detail = False, 0.0, f"상태를 읽지 못함 ({type(exc).__name__})"
            if busy:
                _seen_busy[key] = now
            last = min(max(last, _seen_busy.get(key, 0.0)), now)
            state, leave_in = staff_state(busy, last, now)
            staff.append({
                "key": key, "name": name, "role": role, "state": state, "detail": detail, "leave_in": leave_in,
                "last_active": datetime.fromtimestamp(last).astimezone().isoformat(timespec="seconds") if last else None,
            })
    finally:
        if conn is not None:
            conn.close()
    return {"staff": staff, "nap_seconds": NAP_SECONDS}


@bp.route("/api/office")
def api_office():
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    with _lock:
        if _cache["data"] is None or time.time() - _cache["at"] > CACHE_SECONDS:
            _cache["data"] = _collect()
            _cache["at"] = time.time()
        return jsonify(_cache["data"])
