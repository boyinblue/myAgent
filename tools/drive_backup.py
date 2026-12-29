#!/usr/bin/env python3
"""데이터를 Google Drive 에 백업하고(자동), 필요할 때만 복원합니다(수동). 소스 코드는 GitHub 가 맡습니다.

백업은 올리기만 하고 로컬을 바꾸지 않습니다. 복원은 사람이 시킬 때만 합니다.

대상        내용
  posts     글 (archive 의 md·index.json) + 글 DB (archive_index.db, 날짜 메모 포함)
  secret    비공개 글 (archive_secret) + 그 DB
  photos    사진 DB (photo_index.db: 설명·키워드·자막·가족 연표)
  images    글 이미지 (archive/assets)
  (설정)    config.json. 백업만 하고 복원 대상에는 없습니다. 필요하면 config/ 에서 직접 받습니다

Drive 폴더 ([Projects]/myAgent_archive)
  archive/ archive_secret/ db/    가장 최근 백업. DB 는 안전한 사본을 만들어 gzip 으로 올립니다
  config/config.json              가장 최근 설정
  _history/<시각>/                그 시각의 백업에서 바뀌거나 지워진 파일의 이전 버전
  _manifests/<시각>.json.gz       그 시각 백업이 끝난 뒤의 파일 목록과 md5 = 복원 시점

시점 T 로 복원할 때 파일의 내용은 T 보다 뒤의 _history 중 가장 이른 것에 있으면 그것, 없으면 최근 백업입니다.

사용법:
    python tools/drive_backup.py backup [--force]         # --force: 파일이 크게 줄었어도 백업
    python tools/drive_backup.py points [--refresh]       # 복원할 수 있는 시점
    python tools/drive_backup.py preview <시점> <대상>...  # 복원하면 무엇이 바뀌는지 (아무것도 바꾸지 않음)
    python tools/drive_backup.py restore <시점> <대상>...  # 지금 데이터는 backups/restore/<시각>/ 에 보관
    python tools/drive_backup.py undo                     # 마지막 복원을 되돌리기
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import disk_detach   # 💾 디스크 안전 분리 — drain 중에는 새 Drive 백업을 시작하지 않음
import staff_hold   # ☁️ Cloud 일시 정지·퇴근 — 쉬는 중이면 새 Drive 백업을 시작·계속하지 않음

ROOT = Path(os.environ.get("MYAGENT_BACKUP_ROOT_DIR") or Path(__file__).resolve().parents[1])   # 환경 변수는 시험용
RUNTIME = ROOT / ".runtime"
LOCK = RUNTIME / "drive_backup.lock"
STATUS = RUNTIME / "drive_backup_status.json"
LAST_OK = RUNTIME / "drive_backup_last_ok"
MANIFESTS = RUNTIME / "drive_manifests"      # Drive 의 _manifests 사본
SAFETY = ROOT / "backups" / "restore"
LOG = ROOT / "logs" / "drive_backup.log"
PHONE_WAIT_HOURS = 6                         # 전송이 계속 이어져도 이만큼 기다린 뒤에는 백업
STAMP_RE = re.compile(r"\d{8}-\d{6}")

# 백업 설정: config.json 의 drive_backup 섹션, 환경변수가 있으면 그 값이 우선합니다.
# (Settings 탭 ⚙️ 백업 드라이브 설정에서 같은 값을 읽고 저장합니다. config.json 은 .gitignore 대상)
CONFIG_PATH = Path(os.environ.get("MYAGENT_BACKUP_CONFIG") or (ROOT / "config.json"))
SECTION = "drive_backup"
DEFAULTS = {
    "remote": "gdrive:[Projects]/myAgent_archive",   # rclone 리모트 + Drive 폴더 경로
    "keep_days": 14,                                  # _history 보관 일수
    "keep_safety": 3,                                 # 복원 전 안전 사본 보관 개수
    "shrink_limit": 0.7,                              # 지난 백업의 이 비율보다 줄으면 실수로 보고 멈춤
    "phone_quiet_min": 5,                             # 마지막 아이폰 사진이 들어온 지 이만큼 지나야 전송 종료로 봄
    "enabled": True,                                  # 자동 백업(backup --auto) 활성화
}
ENV_NAMES = {
    "remote": "MYAGENT_BACKUP_REMOTE",
    "keep_days": "MYAGENT_BACKUP_KEEP_DAYS",
    "keep_safety": "MYAGENT_BACKUP_KEEP_SAFETY",
    "shrink_limit": "MYAGENT_BACKUP_SHRINK_LIMIT",
    "phone_quiet_min": "MYAGENT_BACKUP_PHONE_QUIET_MIN",
    "enabled": "MYAGENT_BACKUP_ENABLED",
}
LIMITS = {"keep_days": (1, 365), "keep_safety": (1, 20), "shrink_limit": (0.1, 1.0), "phone_quiet_min": (0, 120)}
LABELS = {"remote": "Google Drive 경로(remote)", "keep_days": "_history 보관 일수",
          "keep_safety": "복원 전 안전 사본 보관 개수", "shrink_limit": "급감 보호 비율",
          "phone_quiet_min": "아이폰 전송 종료 대기(분)", "enabled": "자동 백업"}
# 지금 적용 중인 값 (apply_settings 가 config.json·환경변수에서 다시 채웁니다)
REMOTE = DEFAULTS["remote"]
KEEP_DAYS = DEFAULTS["keep_days"]
KEEP_SAFETY = DEFAULTS["keep_safety"]
SHRINK_LIMIT = DEFAULTS["shrink_limit"]
PHONE_QUIET_MIN = DEFAULTS["phone_quiet_min"]
AUTO_ENABLED = DEFAULTS["enabled"]

CRAWLER = ("크롤링", "crawler.lock")
SETS = {
    "posts": {"label": "글", "dir": "archive", "db": ("archive/archive_index.db", "archive_index.db.gz"), "locks": [CRAWLER]},
    "secret": {"label": "비공개 글", "dir": "archive_secret",
               "db": ("archive_secret/archive_index.db", "archive_secret_index.db.gz"), "locks": [CRAWLER]},
    "photos": {"label": "사진 DB", "dir": None, "db": ("archive/photo_index.db", "photo_index.db.gz"),
               "locks": [("사진 스캔", "photo_scan.lock"), ("이미지 분석", "photo_ai.lock"), ("음성 자막", "photo_stt.lock")]},
    "images": {"label": "글 이미지", "dir": "archive/assets", "db": None, "locks": [CRAWLER]},
}
DB_COUNTS = {   # 화면에 보여줄 개수
    "posts": [("글", "SELECT COUNT(*) FROM posts"), ("날짜 메모", "SELECT COUNT(*) FROM day_notes")],
    "secret": [("글", "SELECT COUNT(*) FROM posts")],
    "photos": [("사진", "SELECT COUNT(*) FROM photos"), ("AI 설명", "SELECT COUNT(*) FROM photo_ai WHERE caption IS NOT NULL"),
               ("좋아요", "SELECT COUNT(*) FROM photo_flags WHERE liked = 1"), ("연표 시점", "SELECT COUNT(*) FROM history_events")],
}
# DB 는 따로 사본을 만들어 올리므로 파일 백업에서는 뺍니다 (임시 백업본 *.db.bak-... 포함)
SKIP_PATTERNS = ["*.db", "*.db-*", "*.db.*", ".DS_Store"]
SKIP_RE = re.compile(r"(\.db([-.].*)?|^\.DS_Store)$")


class BackupError(Exception):
    pass


class ConfigError(ValueError):
    """백업 설정 값이 잘못됐거나 config.json 을 저장하지 못했을 때 (API 400)."""


class BackupInterrupted(BaseException):
    """systemd stop·Ctrl+C 등 정지 요청(SIGTERM/SIGINT)을 받아 멈췄을 때. 실패 알림을 보내지 않습니다."""


_active_child = None        # 지금 돌고 있는 rclone 프로세스 (SIGTERM 을 그대로 넘겨 줍니다)
_interrupted_signal = None


def _terminate_active_child():
    """자식 rclone 을 SIGTERM 으로만 끝냅니다 (kill -9 금지)."""
    proc = _active_child
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def _on_signal(signum, frame):
    global _interrupted_signal
    _interrupted_signal = signum
    _terminate_active_child()
    raise BackupInterrupted(f"정지 요청(signal {signum})을 받아 멈췄습니다")


def install_signal_handlers():
    """backend stop 이 보내는 SIGTERM 을 잡아 자식 rclone 을 정리하고 상태를 남깁니다."""
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):   # 메인 스레드가 아니거나 지원하지 않는 환경
            pass


def _die_with_signal(signum):
    """정리 뒤 기본 처리로 되돌리고 같은 신호로 끝내 systemd 가 정상 정지로 보게 합니다."""
    try:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    except (OSError, ValueError):
        pass
    return 128 + int(signum or signal.SIGTERM)


def _stop_reason():
    """새 단계를 시작하면 안 되는 이유: 'disk'(디스크 분리 준비) · 'hold'(Cloud 일시 정지) · None."""
    if disk_detach.active():
        return "disk"
    if staff_hold.held("cloud"):
        return "hold"
    return None


def _stop_phrase(reason):
    return "디스크 분리 준비 중이라" if reason == "disk" else "Cloud 일시 정지 중이라"


# ---------------------------------------------------------------- 설정 (config.json · 환경변수)

_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*:.+$")
_REMOTE_BAD_RE = re.compile(r"[\s;|&$`<>\"'\\*?(){}\x00-\x1f\x7f]")


def _validate_remote(value):
    error = ("Google Drive 경로(remote)는 'gdrive:[Projects]/myAgent_archive' 형식이어야 하며 "
             "공백·..·위험한 문자는 쓸 수 없습니다.")
    if not isinstance(value, str):
        raise ConfigError(error)
    text = value.strip()
    if not text or len(text) > 512 or ".." in text or _REMOTE_BAD_RE.search(text) or not _REMOTE_RE.match(text):
        raise ConfigError(error)
    return text


def _validate_int(key, value):
    lo, hi = LIMITS[key]
    error = f"{LABELS[key]}은(는) {lo}~{hi} 사이의 정수여야 합니다."
    if isinstance(value, bool) or value is None:
        raise ConfigError(error)
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"[+-]?\d+", text):
            raise ConfigError(error)
        value = int(text)
    elif isinstance(value, float):
        if not value.is_integer():
            raise ConfigError(error)
        value = int(value)
    elif not isinstance(value, int):
        raise ConfigError(error)
    if not lo <= value <= hi:
        raise ConfigError(error)
    return value


def _validate_float(key, value):
    lo, hi = LIMITS[key]
    error = f"{LABELS[key]}은(는) {lo}~{hi} 사이의 숫자여야 합니다."
    if isinstance(value, bool) or value is None:
        raise ConfigError(error)
    try:
        if isinstance(value, str):
            value = float(value.strip())
        elif isinstance(value, (int, float)):
            value = float(value)
        else:
            raise ValueError
    except (TypeError, ValueError):
        raise ConfigError(error)
    if math.isnan(value) or math.isinf(value) or not lo <= value <= hi:
        raise ConfigError(error)
    return round(value, 4)


def _validate_bool(key, value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on", "y"}:
            return True
        if low in {"0", "false", "no", "off", "n"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ConfigError(f"{LABELS[key]}은(는) true 또는 false 여야 합니다.")


def validate_field(key, value):
    if key == "remote":
        return _validate_remote(value)
    if key in ("keep_days", "keep_safety", "phone_quiet_min"):
        return _validate_int(key, value)
    if key == "shrink_limit":
        return _validate_float(key, value)
    if key == "enabled":
        return _validate_bool(key, value)
    raise ConfigError(f"알 수 없는 설정 항목입니다: {key}")


def _config_file(path=None):
    return Path(path) if path is not None else Path(CONFIG_PATH)


def _read_config_file(path, missing_ok=True):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise ConfigError(f"설정 파일을 찾지 못했습니다: {path}")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"설정 파일을 읽지 못했습니다: {exc}")
    if not isinstance(data, dict):
        raise ConfigError("config.json 형식이 올바르지 않습니다.")
    return data


def stored_settings(path=None):
    """config.json 의 drive_backup 섹션(기본값과 합침). 깨진 값은 기본값으로 대체합니다."""
    try:
        raw = _read_config_file(_config_file(path))
    except ConfigError:
        raw = {}
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in sec:
            try:
                out[key] = validate_field(key, sec[key])
            except ConfigError:
                pass
    return out


def effective_settings(path=None):
    """(지금 적용되는 설정, 환경변수로 덮어쓴 항목 {항목: 환경변수 이름}). 환경변수가 config.json 보다 우선."""
    out = stored_settings(path)
    overrides = {}
    for key, env_name in ENV_NAMES.items():
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        try:
            out[key] = validate_field(key, raw)
            overrides[key] = env_name
        except ConfigError:
            pass
    return out, overrides


def current_settings(path=None):
    return effective_settings(path)[0]


def apply_settings(path=None):
    """config.json·환경변수에서 읽은 값을 모듈 전역에 반영하고 지금 설정을 돌려줍니다."""
    global REMOTE, KEEP_DAYS, KEEP_SAFETY, SHRINK_LIMIT, PHONE_QUIET_MIN, AUTO_ENABLED
    cfg = current_settings(path)
    REMOTE = cfg["remote"]
    KEEP_DAYS = cfg["keep_days"]
    KEEP_SAFETY = cfg["keep_safety"]
    SHRINK_LIMIT = cfg["shrink_limit"]
    PHONE_QUIET_MIN = cfg["phone_quiet_min"]
    AUTO_ENABLED = cfg["enabled"]
    return cfg


def config_view(path=None):
    """화면용: 지금 적용되는 설정·기본값·환경변수 우선 항목."""
    effective, overrides = effective_settings(path)
    return {"config": effective, "defaults": dict(DEFAULTS), "env_overrides": overrides}


def save_settings(values, path=None):
    """drive_backup 설정을 검증해 config.json 에 원자적으로 저장(다른 섹션 유지)하고 바로 반영합니다."""
    if not isinstance(values, dict):
        raise ConfigError("잘못된 요청입니다.")
    unknown = sorted(set(values) - set(DEFAULTS))
    if unknown:
        raise ConfigError(f"알 수 없는 설정 항목입니다: {', '.join(unknown)}")
    file_path = _config_file(path)
    raw = _read_config_file(file_path, missing_ok=True)
    current = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    merged = dict(DEFAULTS)
    for key in DEFAULTS:   # 일부 항목만 보내도 저장돼 있던 나머지 값은 그대로 유지
        if key in current:
            try:
                merged[key] = validate_field(key, current[key])
            except ConfigError:
                pass
    for key, value in values.items():
        merged[key] = validate_field(key, value)
    raw[SECTION] = merged
    tmp = file_path.with_name(file_path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, file_path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ConfigError(f"설정을 저장하지 못했습니다: {exc}")
    apply_settings(file_path)
    return merged


def list_remotes():
    """rclone listremotes 로 지금 설정된 리모트 이름 목록(읽기 전용). rclone 이 없거나 실패하면 빈 목록."""
    if os.name == "nt" or not shutil.which("rclone"):
        return []
    try:
        r = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode:
        return []
    return [line.strip().rstrip(":").strip() for line in (r.stdout or "").splitlines() if line.strip()]


apply_settings()   # 시작할 때 config.json · 환경변수에서 값을 읽어 둡니다


# ---------------------------------------------------------------- 공통

def say(text):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}", flush=True)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_status = {}


def status(**fields):
    _status.update(fields)
    write_json(STATUS, _status)


def step(text):
    say(text)
    status(step=text, percent=None)


def try_lock(path, wait=0):
    """잠금 파일을 잡습니다. wait 초까지 기다려도 다른 작업이 잡고 있으면 None."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")   # 다른 작업이 적어 둔 내용을 지우지 않게 a+
    until = time.time() + wait
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.time() >= until:
                fh.close()
                return None
            time.sleep(min(10, max(0.1, (until - time.time()) / 4)))


@contextmanager
def job(name):
    """백업·복원은 한 번에 하나만. 진행 상황과 결과를 STATUS 에 남깁니다."""
    lock = try_lock(LOCK, wait=2)   # 화면이 실행 여부를 확인하느라 잠깐 잡은 것은 기다립니다
    if lock is None:
        raise BackupError("이미 백업이나 복원이 진행 중입니다.")
    _status.clear()
    status(job=name, state="running", started_at=datetime.now().isoformat(timespec="seconds"), step="준비 중", percent=None)
    try:
        yield
    except BaseException as exc:
        message = str(exc) or type(exc).__name__
        if isinstance(exc, BackupInterrupted):
            message = "정지 요청으로 백업을 멈췄습니다"
        status(state="failed", message=message, finished_at=datetime.now().isoformat(timespec="seconds"))
        raise
    else:
        status(state="done", finished_at=datetime.now().isoformat(timespec="seconds"))
    finally:
        lock.close()


def rclone(*args, progress=False):
    """rclone 실행. progress=True 면 퍼센트를 STATUS 에 적습니다. 실패하면 BackupError.
    도는 동안 _active_child 에 기록해 SIGTERM 이 오면 자식 rclone 도 바로 SIGTERM 으로 끝냅니다."""
    global _active_child
    cmd = ["rclone", *map(str, args)]
    if not progress:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _active_child = proc
        try:
            out, err = proc.communicate()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            _active_child = None
        if proc.returncode:
            raise BackupError(f"rclone {args[0]} 실패: {(err or out).strip()[-400:]}")
        return out
    cmd += ["--stats", "5s", "--stats-one-line", "--stats-log-level", "NOTICE"]
    tail = []
    shown = 0.0
    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True, errors="replace")
    _active_child = proc
    try:
        with proc:
            for line in proc.stderr:
                m = re.search(r"NOTICE:\s+(.+?), (\d+)%, (.+)$", line)
                if m:
                    status(percent=int(m.group(2)), transfer=f"{m.group(1)} · {m.group(3)}".strip())
                    if time.time() - shown < 60:   # 로그에는 1분에 한 줄만
                        continue
                    shown = time.time()
                else:
                    tail = (tail + [line.strip()])[-5:]
                print(line, end="", flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        _active_child = None
    status(percent=None, transfer=None)
    if proc.returncode:
        raise BackupError(f"rclone {args[0]} 실패: {' / '.join(tail)[-400:]}")
    return ""


def listing(remote):
    """{경로: [크기, md5]}. 폴더가 없으면 빈 dict."""
    try:
        out = rclone("lsjson", "-R", "--files-only", "--hash", "--hash-type", "MD5", "--no-modtime", "--no-mimetype",
                     "--fast-list", remote)
    except BackupError as exc:
        if "not found" in str(exc):
            return {}
        raise
    return {f["Path"]: [f["Size"], (f.get("Hashes") or {}).get("md5")] for f in json.loads(out)}


def md5_of(path):
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "md5").hexdigest()


def set_of(remote_path):
    """Drive 안의 경로 → (대상, 대상 폴더 안의 경로). DB 나 관계없는 파일은 None."""
    if SKIP_RE.search(remote_path.rsplit("/", 1)[-1]):
        return None
    for key in ("images", "posts", "secret"):   # archive/assets 를 archive 보다 먼저
        prefix = SETS[key]["dir"] + "/"
        if remote_path.startswith(prefix):
            return key, remote_path[len(prefix):]
    return None


def local_files(key):
    """대상의 로컬 파일 {경로: Path}."""
    base = ROOT / SETS[key]["dir"]
    out = {}
    for path in base.rglob("*") if base.is_dir() else []:
        if path.is_file() and not path.is_symlink():
            hit = set_of(path.relative_to(ROOT).as_posix())
            if hit and hit[0] == key:
                out[hit[1]] = path
    return out


# ---------------------------------------------------------------- DB

def db_counts(key, conn):
    out = []
    for label, sql in DB_COUNTS[key]:
        try:
            out.append([label, conn.execute(sql).fetchone()[0]])
        except sqlite3.OperationalError:   # 예전 DB 에 없는 테이블
            out.append([label, 0])
    return out


def open_ro(path):
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=60)


DB_LOCK_WAIT = 120   # 다른 프로그램이 DB 를 붙잡고 있을 때 기다리는 시간(초)


def copy_db(src, dest):
    """쓰는 중인 DB 도 안전하게 복사합니다. dest 가 쓰이고 있는 DB 여도 한 트랜잭션으로 바꿉니다."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    locked_since = None

    def check(status, _remaining, _total):
        # 잠겨서 진행하지 못한 시간만 잽니다. 큰 DB 는 복사 자체가 오래 걸리고, 다 끝난 뒤에도 한 번 불립니다
        nonlocal locked_since
        if status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            locked_since = None
            return
        locked_since = locked_since or time.time()
        if time.time() - locked_since > DB_LOCK_WAIT:
            raise BackupError(f"{dest.name} 을 다른 프로그램이 계속 쓰고 있어 바꾸지 못했습니다.")
    a, b = open_ro(src), sqlite3.connect(dest, timeout=30)
    try:
        a.backup(b, progress=check)
    finally:
        b.close()
        a.close()


def snapshot_db(key, folder):
    """DB 사본을 gzip 으로 만들고 개수를 돌려줍니다. DB 가 없으면 None."""
    src, name = ROOT / SETS[key]["db"][0], SETS[key]["db"][1]
    if not src.exists():
        return None
    tmp = folder / "snapshot.db"
    tmp.unlink(missing_ok=True)
    copy_db(src, tmp)
    conn = sqlite3.connect(tmp)
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise BackupError(f"{src.name} 이 손상된 것 같아 올리지 않았습니다: {check}")
        counts = db_counts(key, conn)
    finally:
        conn.close()
    # 시각을 넣지 않아, 내용이 그대로면 gzip 도 같아서 다시 올리지 않습니다
    with open(tmp, "rb") as fh, open(folder / name, "wb") as raw, gzip.GzipFile("", "wb", 6, raw, mtime=0) as out:
        shutil.copyfileobj(fh, out, 1 << 20)
    for leftover in folder.glob("snapshot.db*"):
        leftover.unlink()
    return counts


# ---------------------------------------------------------------- 복원 시점(manifest)

def load_manifest(stamp):
    if not STAMP_RE.fullmatch(stamp or ""):
        raise BackupError("잘못된 백업 시점입니다.")
    try:
        with gzip.open(MANIFESTS / f"{stamp}.json.gz", "rt", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise BackupError("그 시점의 백업 목록이 없습니다. 목록을 새로고침하세요.")


def stamps():
    return sorted(p.name[:15] for p in MANIFESTS.glob("*.json.gz") if STAMP_RE.fullmatch(p.name[:-8]))


def refresh_points():
    """Drive 의 시점 목록을 내려받습니다 (새 PC 에서 처음 복원할 때 필요)."""
    MANIFESTS.mkdir(parents=True, exist_ok=True)
    try:
        rclone("sync", f"{REMOTE}/_manifests", MANIFESTS, "--include", "*.json.gz")
    except BackupError as exc:
        if "not found" not in str(exc):
            raise


_summaries = {}


def points():
    """화면용 시점 목록 (최근 것부터)."""
    out = []
    for stamp in reversed(stamps()):
        mtime = (MANIFESTS / f"{stamp}.json.gz").stat().st_mtime_ns
        if (stamp, mtime) not in _summaries:
            m = load_manifest(stamp)
            _summaries[stamp, mtime] = {
                "stamp": stamp, "at": m["at"], "errors": m["errors"],
                "sets": {k: {"files": len(s["files"]), "bytes": sum(f[0] for f in s["files"].values()) + (s["db"][0] if s["db"] else 0),
                             "counts": s["counts"]} for k, s in m["sets"].items()}}
        out.append(_summaries[stamp, mtime])
    return out


def save_manifest(stamp, counts, done, errors):
    """Drive 에 실제로 있는 것을 다시 조회해 시점으로 남깁니다. 이번에 못 올린 대상도 Drive 에 있는 그대로 적습니다."""
    sets = {k: {"files": {}, "db": None, "counts": counts.get(k) or []} for k in SETS if k in done}
    for path, info in listing(f"{REMOTE}/archive").items():
        hit = set_of(f"archive/{path}")
        if hit and hit[0] in sets:
            sets[hit[0]]["files"][hit[1]] = info
    if "secret" in sets:
        for path, info in listing(f"{REMOTE}/archive_secret").items():
            hit = set_of(f"archive_secret/{path}")
            if hit:
                sets["secret"]["files"][hit[1]] = info
    dbs = listing(f"{REMOTE}/db")
    for key, s in sets.items():
        if SETS[key]["db"]:
            s["db"] = dbs.get(SETS[key]["db"][1])
    manifest = {"version": 1, "stamp": stamp, "at": datetime.strptime(stamp, "%Y%m%d-%H%M%S").isoformat(), "sets": sets, "errors": errors}
    MANIFESTS.mkdir(parents=True, exist_ok=True)
    path = MANIFESTS / f"{stamp}.json.gz"
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)
    os.replace(tmp, path)
    rclone("copyto", path, f"{REMOTE}/_manifests/{path.name}")


# ---------------------------------------------------------------- 백업

def check_shrink(key, last, counts):
    """로컬이 비었거나 크게 줄었으면 지난 백업을 밀어내지 않도록 멈춥니다."""
    old = (last or {}).get("sets", {}).get(key)
    if not old:
        return
    if SETS[key]["dir"]:
        now, before = len(local_files(key)), len(old["files"])
        if now < before * SHRINK_LIMIT:
            raise BackupError(f"파일이 {before:,}개에서 {now:,}개로 크게 줄어 올리지 않았습니다. 맞다면 --force 로 백업하세요.")
    if old["counts"]:
        label, before = old["counts"][0]
        now = counts[0][1] if counts else 0
        if now < before * SHRINK_LIMIT:
            raise BackupError(f"DB 의 {label} 수가 {before:,}개에서 {now:,}개로 크게 줄어 올리지 않았습니다. 맞다면 --force 로 백업하세요.")


def sync_files(key, stamp):
    folder = SETS[key]["dir"]
    if not (ROOT / folder).is_dir():
        raise BackupError(f"{folder} 폴더가 없습니다.")
    skip = [x for p in SKIP_PATTERNS for x in ("--exclude", p)]
    if key == "posts":
        skip += ["--exclude", "/assets/**"]
    rclone("sync", ROOT / folder, f"{REMOTE}/{folder}", *skip, "--backup-dir", f"{REMOTE}/_history/{stamp}/{folder}",
           "--fast-list", "--transfers", "8", progress=True)


def upload_config(work, stamp):
    """config.json 을 올립니다. 비었거나 깨진 파일이 지난 백업을 밀어내지 않도록 먼저 확인합니다."""
    try:
        raw = CONFIG_PATH.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"config.json 을 읽지 못해 올리지 않았습니다: {exc}")
    if not isinstance(data, dict) or not data:
        raise BackupError("config.json 이 비었거나 형식이 달라 올리지 않았습니다.")
    (work / "config.json").write_bytes(raw)
    rclone("copy", work, f"{REMOTE}/config", "--include", "/config.json", "--checksum",
           "--backup-dir", f"{REMOTE}/_history/{stamp}/config")


def phone_upload_dir():
    """아이폰 사진이 저장되는 폴더 (web-dashboard/phone_upload.py 와 같은 규칙). 없으면 None."""
    cfg = read_json(ROOT / "config.json") or {}
    up, media = cfg.get("phone_upload") or {}, (cfg.get("photo_index") or {}).get("media") or []
    medium = next((m for m in media if m.get("name") == up.get("medium")), media[0] if media else None)
    path = medium and Path(medium["path"]) / (up.get("dir", "iPhone").strip("/") or "iPhone")
    return path if path and path.is_dir() else None


def phone_busy():
    """아이폰 사진을 받는 중인지. SMB·SFTP 로 들어온 것도 알 수 있게 폴더의 파일 시각으로 봅니다."""
    folder = phone_upload_dir()
    if folder is None:
        return False
    r = subprocess.run(["find", str(folder), "-cmin", f"-{PHONE_QUIET_MIN}", "-print", "-quit"], capture_output=True, text=True)
    return bool(r.stdout.strip())


def wait_for_phone(until):
    """같은 Wi-Fi 를 쓰는 사진 전송이 크게 느려지므로, 자동 백업은 전송이 끝나기를 기다립니다."""
    if phone_busy():
        step("아이폰 사진 전송이 끝나기를 기다리는 중")
        while time.time() < until and phone_busy() and not _stop_reason():
            time.sleep(60)


def cmd_backup(force=False, auto=False):
    settings = apply_settings()
    if auto and not settings["enabled"]:
        say("자동 백업이 꺼져 있어 건너뜁니다.")
        return
    reason = _stop_reason()   # 💾 디스크 분리 준비 중 · ☁️ Cloud 일시 정지 — 새 백업을 시작하지 않습니다
    if reason:
        say(f"{_stop_phrase(reason)} Drive 백업을 건너뜁니다.")
        return
    with job("backup"):
        phone_until = time.time() + PHONE_WAIT_HOURS * 3600
        if auto:
            wait_for_phone(phone_until)
        reason = _stop_reason()
        if reason:
            say(f"{_stop_phrase(reason)} Drive 백업을 건너뜁니다.")
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        refresh_points()
        known = stamps()
        last = load_manifest(known[-1]) if known else None
        work = RUNTIME / "drive_backup_db"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        done, errors, counts = [], {}, {}
        for key, s in (last or {}).get("sets", {}).items():   # 이번에 실패한 대상은 지난번 개수를 이어 적습니다
            counts[key] = s["counts"]

        # 글·DB: 크롤러가 쓰는 동안에는 글과 DB 가 어긋날 수 있어 끝나기를 기다립니다
        step("크롤링이 끝나기를 기다리는 중")
        crawler = try_lock(RUNTIME / CRAWLER[1], wait=2 * 3600)
        if crawler is None:
            raise BackupError("크롤링이 2시간 넘게 끝나지 않아 백업하지 못했습니다.")
        try:
            for key in ("posts", "secret", "photos"):
                reason = _stop_reason()   # 단계 경계: 쉬거나 디스크 분리 준비 중이면 다음 단계로 넘어가지 않습니다
                if reason:
                    say(f"{_stop_phrase(reason)} 남은 백업 단계를 멈춥니다.")
                    return
                label = SETS[key]["label"]
                try:
                    step(f"{label} 올리는 중")
                    snap = snapshot_db(key, work)
                    if not force:
                        check_shrink(key, last, snap)
                    if snap is not None:
                        reason = _stop_reason()   # 단계 경계: DB 업로드 전
                        if reason:
                            say(f"{_stop_phrase(reason)} 남은 백업 단계를 멈춥니다.")
                            return
                        name = SETS[key]["db"][1]
                        rclone("copy", work, f"{REMOTE}/db", "--include", f"/{name}", "--checksum",
                               "--backup-dir", f"{REMOTE}/_history/{stamp}/db", progress=True)
                        counts[key] = snap
                    if SETS[key]["dir"]:
                        reason = _stop_reason()   # 단계 경계: 파일 동기화(sync_files) 전
                        if reason:
                            say(f"{_stop_phrase(reason)} 남은 백업 단계를 멈춥니다.")
                            return
                        sync_files(key, stamp)
                    done.append(key)
                except (BackupError, sqlite3.Error, OSError) as exc:
                    errors[key] = str(exc)
                    say(f"[!] {label}: {exc}")
            reason = _stop_reason()
            if reason:
                say(f"{_stop_phrase(reason)} 설정·이미지 단계를 멈춥니다.")
                return
            try:
                step("설정 올리는 중")
                upload_config(work, stamp)
            except (BackupError, OSError) as exc:
                errors["config"] = str(exc)
                say(f"[!] 설정: {exc}")
        finally:
            crawler.close()
            shutil.rmtree(work, ignore_errors=True)
        present = set(done) | set((last or {}).get("sets", {}))
        step("백업 목록 저장 중")
        save_manifest(stamp, counts, present, errors)   # 이미지가 오래 걸려도 글·DB 는 여기서부터 복원할 수 있습니다

        # 이미지: 한 번 받으면 바뀌지 않는 파일이라 크롤러를 막지 않습니다
        try:
            reason = _stop_reason()
            if reason:
                say(f"{_stop_phrase(reason)} 글 이미지 백업을 건너뜁니다.")
                return
            if auto:
                wait_for_phone(phone_until)
            step("글 이미지 올리는 중")
            if not force:
                check_shrink("images", last, None)
            sync_files("images", stamp)
            done.append("images")
        except (BackupError, OSError) as exc:
            errors["images"] = str(exc)
            say(f"[!] 글 이미지: {exc}")
        step("백업 목록 저장 중")
        save_manifest(stamp, counts, present | set(done), errors)

        if errors:
            raise BackupError("일부를 백업하지 못했습니다. " + " / ".join(f"{SETS[k]['label'] if k in SETS else '설정'}: {e}" for k, e in errors.items()))
        LAST_OK.write_text(datetime.now().isoformat(timespec="seconds"))
        move_old_dbs(stamp)
        prune()
        status(message="백업을 마쳤습니다.")
        say("[+] 백업 완료")


def move_old_dbs(stamp):
    """예전 방식으로 올라간 DB(archive/*.db)를 _history 로 옮깁니다. KEEP_DAYS 뒤에 함께 지워집니다."""
    names = rclone("lsf", "--files-only", f"{REMOTE}/archive").splitlines()
    old = [n for n in names if SKIP_RE.search(n)]
    for name in old:
        rclone("moveto", f"{REMOTE}/archive/{name}", f"{REMOTE}/_history/{stamp}/archive/{name}")
        say(f"예전 DB 사본을 _history 로 옮김: {name}")


def prune():
    """KEEP_DAYS 보다 오래된 시점과, 남은 시점의 복원에 필요 없는 _history 를 지웁니다."""
    cutoff = (datetime.now() - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d-%H%M%S")
    known = stamps()
    keep = [s for s in known if s >= cutoff] or known[-1:]
    for stamp in set(known) - set(keep):
        rclone("deletefile", f"{REMOTE}/_manifests/{stamp}.json.gz")
        (MANIFESTS / f"{stamp}.json.gz").unlink(missing_ok=True)
    for stamp in history_stamps():
        if stamp < cutoff and keep and stamp <= keep[0]:
            rclone("purge", f"{REMOTE}/_history/{stamp}")
            say(f"오래된 이전 버전 정리: {stamp}")


def history_stamps():
    try:
        out = rclone("lsf", "--dirs-only", f"{REMOTE}/_history")
    except BackupError as exc:
        if "not found" in str(exc):
            return []
        raise
    return sorted(n for n in (line.strip("/") for line in out.splitlines()) if STAMP_RE.fullmatch(n))


# ---------------------------------------------------------------- 복원

def pick_sets(manifest, keys):
    keys = list(dict.fromkeys(keys))
    if not keys or any(k not in SETS for k in keys):
        raise BackupError("복원할 대상을 골라 주세요.")
    for k in keys:
        if k not in manifest["sets"]:
            raise BackupError(f"이 시점에는 {SETS[k]['label']} 백업이 없습니다.")
    return keys


def compare(manifest, key):
    """로컬과 시점의 차이: {"add": 로컬에 없는 것, "replace": 내용이 다른 것, "extra": 시점에 없던 것}."""
    if not SETS[key]["dir"]:
        return {"add": [], "replace": [], "extra": []}
    want, have = manifest["sets"][key]["files"], local_files(key)
    return {
        "add": sorted(want.keys() - have.keys()),
        "replace": sorted(p for p in want.keys() & have.keys()
                          if have[p].stat().st_size != want[p][0] or md5_of(have[p]) != want[p][1]),
        "extra": sorted(have.keys() - want.keys()),
    }


def cmd_preview(stamp, keys):
    manifest = load_manifest(stamp)
    out = []
    for key in pick_sets(manifest, keys):
        diff = compare(manifest, key)
        now = []
        if SETS[key]["db"] and (ROOT / SETS[key]["db"][0]).exists():
            conn = open_ro(ROOT / SETS[key]["db"][0])
            try:
                now = db_counts(key, conn)
            finally:
                conn.close()
        then = dict(manifest["sets"][key]["counts"])
        out.append({"key": key, "label": SETS[key]["label"], "has_files": bool(SETS[key]["dir"]), **{k: len(v) for k, v in diff.items()},
                    "db": [{"label": n, "now": v, "then": then.get(n)} for n, v in now] if now
                    else [{"label": n, "now": None, "then": v} for n, v in then.items()]})
    return out


def lock_sets(keys):
    """복원할 데이터를 쓰는 작업이 있으면 거절하고, 복원하는 동안 새로 시작하지 못하게 잠급니다."""
    held = []
    for label, name in dict.fromkeys(l for k in keys for l in SETS[k]["locks"]):
        fh = try_lock(RUNTIME / name, wait=1)
        if fh is None:
            for h in held:
                h.close()
            raise BackupError(f"{label} 작업이 진행 중이라 복원할 수 없습니다. 끝난 뒤 다시 시도하세요.")
        held.append(fh)
    return held


def download(manifest, wanted, stage):
    """wanted: {Drive 경로: [크기, md5]}. 시점의 내용이 있는 곳에서 받아 md5 를 확인합니다."""
    source, missing = defaultdict(list), dict(wanted)
    for later in (s for s in history_stamps() if s > manifest["stamp"]):
        for path in listing(f"{REMOTE}/_history/{later}").keys() & missing.keys():
            source[f"_history/{later}"].append(path)
            del missing[path]
    source[""] = list(missing)
    for folder, paths in source.items():
        if not paths:
            continue
        names = stage / "files.txt"
        names.write_text("\n".join(paths) + "\n", encoding="utf-8")
        rclone("copy", f"{REMOTE}/{folder}".rstrip("/"), stage / "data", "--files-from-raw", names, "--no-traverse",
               "--transfers", "8", progress=True)
    bad = [p for p, (size, md5) in wanted.items()
           if not (stage / "data" / p).is_file() or (stage / "data" / p).stat().st_size != size or md5_of(stage / "data" / p) != md5]
    if bad:
        raise BackupError(f"백업에서 받은 파일 {len(bad)}개가 기록과 달라 복원을 멈췄습니다. 지금 데이터는 그대로입니다. (예: {bad[0]})")


def cmd_restore(stamp, keys):
    apply_settings()
    with job("restore"):
        refresh_points()
        manifest = load_manifest(stamp)
        keys = pick_sets(manifest, keys)
        locks = lock_sets(keys)
        stage = RUNTIME / "drive_restore"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        try:
            step("바뀔 내용을 비교하는 중")
            record = {"point": stamp, "sets": keys, "at": datetime.now().isoformat(timespec="seconds"), "state": "applying",
                      "added": [], "moved": [], "dbs": []}
            wanted = {}
            for key in keys:
                diff, folder, s = compare(manifest, key), SETS[key]["dir"], manifest["sets"][key]
                for path in diff["add"] + diff["replace"]:
                    wanted[f"{folder}/{path}"] = s["files"][path]
                record["added"] += [f"{folder}/{p}" for p in diff["add"]]
                record["moved"] += [f"{folder}/{p}" for p in diff["replace"] + diff["extra"]]
                if s["db"]:
                    wanted[f"db/{SETS[key]['db'][1]}"] = s["db"]
                    record["dbs"].append(SETS[key]["db"][0])
            step("Drive 에서 내려받는 중")
            download(manifest, wanted, stage)
            step("내려받은 DB 확인 중")
            fresh = {}
            for key in keys:
                if not manifest["sets"][key]["db"]:
                    continue
                live, name = SETS[key]["db"]
                fresh[live] = stage / f"{key}.db"
                with gzip.open(stage / "data" / "db" / name, "rb") as fh, open(fresh[live], "wb") as out:
                    shutil.copyfileobj(fh, out, 1 << 20)
                conn = sqlite3.connect(fresh[live])
                try:
                    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise BackupError(f"백업된 {live} 이 손상되어 복원을 멈췄습니다. 지금 데이터는 그대로입니다.")
                finally:
                    conn.close()

            step("지금 데이터를 보관하고 바꾸는 중")
            safe = SAFETY / datetime.now().strftime("%Y%m%d-%H%M%S")
            safe.mkdir(parents=True)
            for live in record["dbs"]:
                if (ROOT / live).exists():
                    copy_db(ROOT / live, safe / "db" / live)
            write_json(safe / "record.json", record)   # 이 뒤로는 중간에 꺼져도 undo 로 되돌릴 수 있습니다
            try:
                for path in record["moved"]:
                    move(ROOT / path, safe / "files" / path)
                for path in wanted:
                    if not path.startswith("db/"):
                        move(stage / "data" / path, ROOT / path)
                for live, new in fresh.items():
                    copy_db(new, ROOT / live)
            except BaseException as exc:
                say(f"[!] 복원 중 오류, 원래대로 되돌립니다: {exc}")
                put_back(safe, record)
                raise BackupError(f"복원하지 못해 원래대로 되돌렸습니다: {exc}")
            record["state"] = "applied"
            write_json(safe / "record.json", record)
            for old in sorted(p for p in SAFETY.iterdir() if STAMP_RE.fullmatch(p.name))[:-KEEP_SAFETY]:
                shutil.rmtree(old)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            for fh in locks:
                fh.close()
        status(message=f"{manifest['at'].replace('T', ' ')[:16]} 백업으로 복원했습니다: {', '.join(SETS[k]['label'] for k in keys)}")
        say("[+] 복원 완료")
    restart_dashboard()


def move(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dest)


def put_back(safe, record):
    """복원 전 상태로. 여러 번 실행하거나 복원이 중간에 멈춘 상태에서 실행해도 됩니다."""
    for path in record["added"]:
        if (ROOT / path).exists():
            move(ROOT / path, safe / "restored" / path)
    for path in record["moved"]:
        if (safe / "files" / path).exists():
            move(safe / "files" / path, ROOT / path)
    for live in record["dbs"]:
        if (safe / "db" / live).exists():
            copy_db(safe / "db" / live, ROOT / live)
    record["state"] = "undone"
    write_json(safe / "record.json", record)


def last_restore():
    """(보관 폴더, 기록). 되돌릴 복원이 없으면 (None, None)."""
    for folder in sorted((p for p in SAFETY.glob("*") if STAMP_RE.fullmatch(p.name)), reverse=True):
        record = read_json(folder / "record.json")
        if record:   # 가장 최근 복원만 되돌릴 수 있습니다
            return (folder, record) if record["state"] != "undone" else (None, None)
    return None, None


def cmd_undo():
    with job("undo"):
        safe, record = last_restore()
        if not safe:
            raise BackupError("되돌릴 복원이 없습니다.")
        locks = lock_sets(record["sets"])
        try:
            step("복원하기 전 데이터로 되돌리는 중")
            put_back(safe, record)
        finally:
            for fh in locks:
                fh.close()
        status(message="복원하기 전 상태로 되돌렸습니다.")
        say("[+] 되돌리기 완료")
    restart_dashboard()


def restart_dashboard():
    """DB 구조를 기억해 둔 대시보드가 바뀐 DB 를 새로 읽도록 다시 시작합니다."""
    if "MYAGENT_BACKUP_ROOT_DIR" not in os.environ and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "try-restart", "myagent-dashboard.service"], capture_output=True)


# ---------------------------------------------------------------- 화면용

def current_status():
    """STATUS 에 잠금 확인을 더합니다. 작업이 강제로 꺼졌으면 running 으로 남아 있으므로 failed 로 바꿔 알려줍니다."""
    data = read_json(STATUS) or {"state": "idle"}
    lock = try_lock(LOCK)
    if lock is None:
        data["state"] = "running"
    else:
        lock.close()
        if data["state"] == "running":
            data.update(state="failed", message="작업이 중간에 멈췄습니다.")
    try:
        data["last_backup_at"] = LAST_OK.read_text().strip()
    except OSError:
        data["last_backup_at"] = None
    return data


def notify_failure(message):
    """자동 백업이 조용히 계속 실패하지 않게 텔레그램으로 알립니다."""
    import html
    text = f"⚠️ <b>Drive 백업 실패</b>\n{html.escape(message[:500])}"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "content-crawler"))
    try:
        from utils.secrets import load_environment
        from utils.telegram_notifier import TelegramNotifier
        load_environment()   # systemd 타이머로 실행하면 .env 가 아직 읽히지 않은 상태
        TelegramNotifier().send_message(text)
    except Exception as exc:
        say(f"[!] 텔레그램 알림 실패: {type(exc).__name__}")
    try:
        from utils.kakao_notifier import KakaoNotifier
        KakaoNotifier().send_message(text)   # 설정이 없으면 아무 일도 하지 않음
    except Exception as exc:
        say(f"[!] 카카오톡 알림 실패: {type(exc).__name__}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("backup")
    p.add_argument("--force", action="store_true", help="파일이나 글 수가 크게 줄었어도 백업")
    p.add_argument("--auto", action="store_true", help="자동 실행용: 아이폰 사진을 받는 중이면 기다리고, 실패하면 텔레그램(설정 시 카카오톡도)으로 알림")
    p = sub.add_parser("points")
    p.add_argument("--refresh", action="store_true")
    for name in ("preview", "restore"):
        p = sub.add_parser(name)
        p.add_argument("stamp")
        p.add_argument("sets", nargs="+", choices=list(SETS))
    sub.add_parser("undo")
    args = parser.parse_args()
    install_signal_handlers()
    try:
        if args.cmd == "backup":
            cmd_backup(args.force, args.auto)
        elif args.cmd == "points":
            if args.refresh:
                refresh_points()
            for pt in points():
                print(pt["stamp"], " ".join(f"{SETS[k]['label']}({s['files']:,}개 {s['counts']})" for k, s in pt["sets"].items()), pt["errors"] or "")
        elif args.cmd == "preview":
            print(json.dumps(cmd_preview(args.stamp, args.sets), ensure_ascii=False, indent=1))
        elif args.cmd == "restore":
            cmd_restore(args.stamp, args.sets)
        elif args.cmd == "undo":
            cmd_undo()
    except BackupInterrupted as exc:
        say(f"[i] {exc}")
        return _die_with_signal(_interrupted_signal or signal.SIGTERM)
    except (BackupError, sqlite3.Error, OSError) as exc:
        say(f"[!] {exc}")
        if getattr(args, "auto", False):
            notify_failure(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
