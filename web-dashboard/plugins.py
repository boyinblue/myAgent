# -*- coding: utf-8 -*-
"""🧩 플러그인 · 엔진 설치 허브 API (관리자 전용)

설정 탭 `🧩 플러그인 · 엔진 설치` 카드가 쓰는 상태 조회·설치 API 입니다.

라우트
    GET  /api/plugins/status           ffmpeg·ffprobe·rclone 실제 설치/버전 + whisper 설치 상태
    POST /api/plugins/whisper/install  whisper(faster-whisper)를 Pi .venv(현재 Python)에 백그라운드 pip 설치

원칙 (기존 `👤 얼굴 인식 로컬 엔진 (buffalo_l)` /api/faces/local-engine/* 패턴과 같음)
- 모두 관리자 전용 — 비로그인은 app 의 로그인 관문이 401 login_required,
  로그인한 비관리자는 403 admin_required.
- POST 는 기존 CSRF 보호(csrf.py)를 그대로 받습니다.
- `sudo` · `apt` 는 절대 쓰지 않습니다. ffmpeg·ffprobe·rclone 은 시스템 패키지라 상태·버전만 읽고,
  whisper 만 현재 인터프리터(sys.executable — 운영은 /home/parksejin/project/myAgent/.venv/bin/python)의
  `-m pip install` 로 일반 권한 설치합니다.
- 외부 명령은 고정 명령·고정 인자 배열 · shell=False · 짧은 타임아웃(3초)으로만 실행합니다.
- rclone 은 `rclone version` 첫 줄의 버전 문자열만 읽습니다. 설정 파일·리모트·토큰·경로는
  절대 읽거나 응답에 넣지 않습니다.

whisper 패키지 선택 — `faster-whisper`
- 기존 Whisper 전사(`tools/photo_stt.py` · `web-dashboard/voice.py`)는 PC(llm-dashboard)의 원격 Whisper 를
  부르고, Pi 로컬 전사 코드는 아직 없습니다. 그래서 Pi 5 ARM64 CPU 에 맞는 패키지를 새로 골랐습니다.
- `faster-whisper` 는 CTranslate2 기반이라 PyTorch 가 필요 없고, 의존성(ctranslate2 · av · tokenizers ·
  huggingface-hub · tqdm · onnxruntime)이 모두 aarch64 휠로 제공돼 Pi 5 CPU(8GB)에서 빠르고 가볍습니다.
  `openai-whisper` 는 torch(PyTorch) 를 끌어와 ARM64 에서 수 GB·오래 걸려 피했습니다.
- 설치는 `--no-cache-dir --prefer-binary` 로 휠만 받아 빌드를 피하고 `nice -n 10` 으로 Pi 를 배려합니다.
"""

import importlib
import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import deque
from datetime import datetime

from flask import Blueprint, jsonify

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

bp = Blueprint("plugins", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

# ---------------------------------------------------------------- 상태 조회 (ffmpeg · rclone)

VERSION_TIMEOUT_SECONDS = 3.0     # 버전 확인 전용 짧은 타임아웃 — 대시보드 응답을 늦추지 않게
VERSION_MAX_LEN = 80

_FFMPEG_VERSION_RE = re.compile(r"(?:ffmpeg|ffprobe)\s+version\s+(\S+)", re.IGNORECASE)
_RCLONE_VERSION_RE = re.compile(r"rclone\s+(v[\w.+-]+)", re.IGNORECASE)


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _ffmpeg_command():
    """ffmpeg 실행 이름 — daily_memory 와 같은 DASHBOARD_FFMPEG 환경변수를 존중합니다."""
    return (os.environ.get("DASHBOARD_FFMPEG") or "ffmpeg").strip() or "ffmpeg"


def _ffprobe_command():
    return (os.environ.get("DASHBOARD_FFPROBE") or "ffprobe").strip() or "ffprobe"


def _which(command):
    """고정 명령 이름(또는 환경변수로 지정한 실행 파일 경로)만 shutil.which 로 찾습니다."""
    try:
        return shutil.which(command)
    except (OSError, ValueError, TypeError):
        return None


def _run_version(argv):
    """고정 인자 배열을 shell=False 로 짧게 실행해 첫 비어 있지 않은 줄만 돌려줍니다.

    실패(없음·타임아웃·권한)해도 예외를 내지 않고 None 을 돌려줍니다.
    """
    try:
        completed = subprocess.run(
            list(argv),            # 고정 인자 배열만 — 셸을 거치지 않습니다 (shell=False 기본값)
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    for line in (completed.stdout or "").splitlines():
        text = line.strip()
        if text:
            return text[:200]      # 첫 줄만 — rclone 설정 경로 같은 다음 줄은 읽지도 않습니다
    return None


def _clean_version(text):
    if not text:
        return None
    first = str(text).strip().splitlines()[0].strip()
    return first[:VERSION_MAX_LEN] or None


def _binary_status(command, args, version_re, name=None):
    """실행 파일 존재(shutil.which) + 버전 명령 첫 줄에서 버전 토큰만 뽑아 dict 로."""
    info = {"name": name or command, "installed": False, "path": None, "version": None}
    path = _which(command)
    if not path:
        return info
    info["installed"] = True
    info["path"] = path
    line = _run_version([path, *args])
    if line:
        match = version_re.search(line)
        info["version"] = _clean_version(match.group(1) if match else line)
    return info


def ffmpeg_status():
    """ffmpeg · ffprobe 실제 설치 여부·경로·버전 (시스템 패키지 — 설치 API 없음)."""
    ff = _binary_status(_ffmpeg_command(), ["-version"], _FFMPEG_VERSION_RE, name="ffmpeg")
    probe = _binary_status(_ffprobe_command(), ["-version"], _FFMPEG_VERSION_RE, name="ffprobe")
    return {
        "installed": bool(ff["installed"]),
        "path": ff["path"],
        "version": ff["version"],
        "ffprobe": {
            "installed": bool(probe["installed"]),
            "path": probe["path"],
            "version": probe["version"],
        },
        "managed_by": "system",
    }


def rclone_status():
    """rclone 실제 설치 여부·경로·버전만. 설정·리모트·토큰은 절대 읽거나 노출하지 않습니다."""
    info = _binary_status("rclone", ["version"], _RCLONE_VERSION_RE, name="rclone")
    return {
        "installed": bool(info["installed"]),
        "path": info["path"],
        "version": info["version"],
        "managed_by": "system",
    }


# ---------------------------------------------------------------- whisper (faster-whisper · .venv pip)

WHISPER_PACKAGE = "faster-whisper"              # pip 패키지 이름
WHISPER_REQUIRED_MODULES = ("faster_whisper", "ctranslate2")   # import 이름 (설치 여부 판정)
WHISPER_INSTALL_PACKAGES = ("faster-whisper",)
WHISPER_INSTALL_HINT = "pip install --no-cache-dir --prefer-binary faster-whisper"
WHISPER_INSTALL_LOG_KEEP = 200                  # 최근 로그를 이만큼만 메모리에 보관
WHISPER_INSTALL_LOG_TAIL = 40                   # 상태 응답으로 돌려줄 최근 줄 수 (30~50줄)

_install_lock = threading.Lock()
_install = {
    "status": "idle",      # idle | installing | done | error
    "log": deque(maxlen=WHISPER_INSTALL_LOG_KEEP),
    "error": None,
    "started_at": None,
    "finished_at": None,
    "returncode": None,
    "pid": None,
    "thread": None,
}


def _module_installed(name):
    """importlib.util.find_spec 로 설치 여부만 봅니다 (무거운 패키지를 import 하지 않음)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _package_version(dist_name):
    """설치된 배포판 버전 문자열. 없거나 읽지 못하면 None."""
    try:
        return importlib.metadata.version(dist_name)
    except Exception:
        return None


def whisper_missing_modules():
    return [name for name in WHISPER_REQUIRED_MODULES if not _module_installed(name)]


def whisper_installed():
    """faster-whisper(및 ctranslate2)가 현재 .venv 에 설치돼 있는지."""
    try:
        importlib.invalidate_caches()
    except Exception:
        pass
    return not whisper_missing_modules()


def reset_whisper_install_state():
    """테스트용: 설치 상태를 처음으로 되돌립니다 (설치 중이 아니면)."""
    with _install_lock:
        if _install.get("status") == "installing":
            return False
        _install.update({"status": "idle", "log": deque(maxlen=WHISPER_INSTALL_LOG_KEEP),
                         "error": None, "started_at": None, "finished_at": None,
                         "returncode": None, "pid": None, "thread": None})
        return True


def _append_install_log(line):
    text = str(line if line is not None else "").rstrip("\r\n")
    with _install_lock:
        _install["log"].append(text)


def whisper_install_command():
    """설치 버튼이 실행하는 pip 명령. 서비스와 같은 인터프리터(sys.executable, 운영은 .venv)를 씁니다.

    sudo·apt 없이 현재 사용자 권한으로 .venv 안에만 설치합니다.
    """
    python = sys.executable or "python3"
    return [python, "-m", "pip", "install", "--no-cache-dir", "--prefer-binary", *WHISPER_INSTALL_PACKAGES]


def _install_argv(cmd=None):
    """Pi 보호: POSIX 에서는 nice -n 10 으로 낮은 우선순위에서 실행합니다."""
    base = list(cmd or whisper_install_command())
    if os.name == "posix":
        nice = shutil.which("nice")
        if nice:
            return [nice, "-n", "10", *base]
    return base


def _run_whisper_install(cmd=None):
    """백그라운드 스레드: pip install 실행, 출력 한 줄씩 로그 버퍼에, 끝나면 status=done/error."""
    argv = _install_argv(cmd)
    _append_install_log("$ " + " ".join(argv))
    rc = None
    error = None
    try:
        env = dict(os.environ)
        env.setdefault("PIP_NO_INPUT", "1")
        env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
        proc = subprocess.Popen(
            argv,                       # 고정 인자 배열 · shell=False
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
        try:
            with _install_lock:
                _install["pid"] = getattr(proc, "pid", None)
            stream = getattr(proc, "stdout", None)
            if stream is not None:
                for line in stream:
                    _append_install_log(line)
            rc = proc.wait()
        finally:
            try:
                if getattr(proc, "stdout", None) is not None:
                    proc.stdout.close()
            except Exception:
                pass
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        _append_install_log(f"[!] 설치 실행 오류: {error}")
    if not error and rc not in (0, None):
        error = f"pip install 실패 (종료 코드 {rc})"
    if not error:
        if not whisper_installed():
            error = "설치 명령이 끝났지만 faster-whisper 패키지를 찾지 못했습니다"
    with _install_lock:
        _install["returncode"] = rc
        _install["error"] = error
        _install["status"] = "error" if error else "done"
        _install["finished_at"] = _now_iso()
    if error:
        _append_install_log(f"[!] {error}")
    else:
        _append_install_log("[+] whisper(faster-whisper) 설치 완료")


def start_whisper_install():
    """whisper 설치를 백그라운드로 시작합니다 (단일 작업 · 중복 실행 방지).

    돌려줌: "installed" (이미 설치됨) | "installing" (이미 설치 중) | "started" (새로 시작)
    """
    if whisper_installed():
        return "installed"
    with _install_lock:
        if _install.get("status") == "installing":
            return "installing"
        _install.update({"status": "installing", "log": deque(maxlen=WHISPER_INSTALL_LOG_KEEP),
                         "error": None, "started_at": _now_iso(), "finished_at": None,
                         "returncode": None, "pid": None})
        worker = threading.Thread(target=_run_whisper_install, name="whisper-install", daemon=True)
        _install["thread"] = worker
        worker.start()
        return "started"


def whisper_install_status():
    """GET /api/plugins/status 의 whisper 부분: 설치 여부·버전·진행 상태·최근 로그."""
    installed = whisper_installed()
    missing = whisper_missing_modules()
    version = _package_version(WHISPER_PACKAGE) if installed else None
    with _install_lock:
        status = _install.get("status") or "idle"
        log_tail = list(_install.get("log") or [])[-WHISPER_INSTALL_LOG_TAIL:]
        error = _install.get("error")
        started_at = _install.get("started_at")
        finished_at = _install.get("finished_at")
        returncode = _install.get("returncode")
    return {
        "package": WHISPER_PACKAGE,
        "installed": bool(installed),
        "version": version,
        "missing": missing,
        "status": status,
        "log_tail": log_tail,
        "error": error,
        "started_at": started_at,
        "finished_at": finished_at,
        "returncode": returncode,
        "managed_by": "venv",
        "install_command": WHISPER_INSTALL_HINT,
    }


def plugins_status():
    """허브 카드 전체 상태: ffmpeg(ffprobe 포함) · rclone · whisper."""
    return {
        "ffmpeg": ffmpeg_status(),
        "rclone": rclone_status(),
        "whisper": whisper_install_status(),
    }


# ---------------------------------------------------------------- 라우트

def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    """관리자가 아니면 403 admin_required 응답을, 관리자면 None 을 돌려줍니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


@bp.route("/api/plugins/status")
def api_plugins_status():
    """허브 카드 상태 조회 (관리자 전용).

    돌려줌: {ok, plugins: {ffmpeg: {installed, path, version, ffprobe{...}},
                           rclone: {installed, path, version},
                           whisper: {installed, version, status: idle|installing|done|error, log_tail, error, ...}}}
    """
    denied = _require_admin()
    if denied:
        return denied
    try:
        data = plugins_status()
    except Exception as exc:
        return jsonify({"error": f"플러그인 상태를 확인하지 못했습니다: {type(exc).__name__}: {exc}",
                        "code": "plugins_status_error"}), 500
    return jsonify({"ok": True, "plugins": data})


@bp.route("/api/plugins/whisper/install", methods=["POST"])
def api_plugins_whisper_install():
    """whisper(faster-whisper) 설치를 백그라운드로 시작합니다 (관리자 전용 · CSRF 보호 적용).

    - 이미 설치돼 있으면 {ok: true, status: "installed"}
    - 이미 설치 중이면 중복 실행하지 않고 {ok: true, status: "installing", started: false}
    - 새로 시작하면 백그라운드 .venv pip install 을 돌리고 {ok: true, status: "installing", started: true}
    진행 상태·최근 로그는 GET /api/plugins/status 로 확인합니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    try:
        result = start_whisper_install()
        data = whisper_install_status()
    except Exception as exc:
        return jsonify({"error": f"whisper 설치를 시작하지 못했습니다: {type(exc).__name__}: {exc}",
                        "code": "whisper_install_error"}), 500
    if result == "installed":
        return jsonify({"ok": True, "status": "installed", "started": False, "whisper": data})
    if result == "installing":
        return jsonify({"ok": True, "status": "installing", "started": False, "whisper": data})
    return jsonify({"ok": True, "status": "installing", "started": True, "whisper": data})


def register_plugin_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
