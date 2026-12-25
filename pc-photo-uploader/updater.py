# -*- coding: utf-8 -*-
"""자동 업데이트 — GitHub Releases 최신 릴리스를 확인하고, 내려받아 SHA-256 을 검증한 뒤,
작은 `.bat` 도우미로 현재 프로세스 종료를 기다렸다가 기존 `.exe` 를 교체하고 새 `.exe` 를 실행합니다.

  · 최신 버전 소스: GitHub Releases API
      https://api.github.com/repos/boyinblue/myAgent/releases/latest  (공개 저장소 — 토큰 불필요)
  · 릴리스 자산 (태그 vX.Y.Z):
      - MyAgentUploader.exe : 새 실행 파일 (필수)
      - latest.json         : 선택 — {"version": "X.Y.Z", "sha256": "<64자리>", "size": 123, "notes": "…"}
        (없으면 자산의 digest 필드에서 sha256 을 읽습니다)
  · 실패(릴리스 없음 · 네트워크 오류 · 형식 오류)는 UpdateError 로 알리고, 앱은 조용히 무시할 수 있습니다.
  · PyInstaller --onefile 로 빌드된 실행 파일(sys.frozen)일 때만 교체를 적용하고,
    소스 실행(`python myagent_uploader.py`)에서는 안내만 표시합니다.

tkinter 와 분리된 순수 로직이라 단위 테스트에서 그대로 시험합니다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from version import (APP_VERSION, EXE_ASSET_NAME, LATEST_JSON_ASSET_NAME,
                     RELEASES_API_URL, RELEASES_PAGE_URL)

STATUS_UPDATE_AVAILABLE = "update_available"
STATUS_UP_TO_DATE = "up_to_date"
STATUS_ERROR = "error"

DOWNLOAD_CHUNK = 1 << 20  # 1MB
_UPDATE_DIR_NAME = "update"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_USER_AGENT = f"MyAgentUploader/{APP_VERSION}"


class UpdateError(Exception):
    """업데이트 확인·다운로드·검증 실패."""


class UpdateCancelled(Exception):
    """사용자가 업데이트 다운로드를 취소했습니다."""


def normalize_version(text) -> str:
    """'v1.2.0' → '1.2.0'. 형식이 아니면 ValueError."""
    raw = str(text or "").strip()
    match = _VERSION_RE.match(raw)
    if not match:
        raise ValueError(f"버전 형식이 아닙니다: {text!r}")
    return ".".join(match.groups())


def parse_version(text) -> tuple:
    """'v1.2.0' → (1, 2, 0)."""
    raw = str(text or "").strip()
    match = _VERSION_RE.match(raw)
    if not match:
        raise ValueError(f"버전 형식이 아닙니다: {text!r}")
    return tuple(int(part) for part in match.groups())


def is_newer(latest, current) -> bool:
    """latest 버전이 current 보다 새로우면 True."""
    return parse_version(latest) > parse_version(current)


@dataclass
class ReleaseInfo:
    version: str                 # "1.2.0" (v 없음)
    tag: str                     # "v1.2.0"
    download_url: str
    sha256: str | None = None
    size: int | None = None
    notes: str = ""
    page_url: str = RELEASES_PAGE_URL
    latest_json_url: str = ""


@dataclass
class UpdateCheck:
    status: str                  # update_available | up_to_date | error
    current_version: str
    release: ReleaseInfo | None = None
    error: str | None = None


# ------------------------------------------------------------------ HTTP
def _open_url(url, *, timeout=10.0, accept="application/vnd.github+json"):
    req = urllib.request.Request(str(url), headers={"User-Agent": _USER_AGENT, "Accept": accept})
    return urllib.request.urlopen(req, timeout=float(timeout))


def _read_json(url, timeout=10.0):
    try:
        with _open_url(url, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"HTTP {exc.code}: {url}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise UpdateError(f"연결하지 못했습니다: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError("서버 응답이 JSON 이 아닙니다") from exc


def _sha_from_digest(digest) -> str | None:
    text = str(digest or "").strip().lower()
    if text.startswith("sha256:"):
        text = text.split(":", 1)[1].strip()
    return text if _SHA256_RE.match(text) else None


def parse_release_payload(payload) -> ReleaseInfo:
    """GitHub Releases API 의 release JSON → ReleaseInfo (순수 함수)."""
    if not isinstance(payload, dict):
        raise UpdateError("릴리스 응답이 올바르지 않습니다")
    if payload.get("draft"):
        raise UpdateError("초안 릴리스는 사용하지 않습니다")
    if payload.get("prerelease"):
        raise UpdateError("사전 릴리스는 사용하지 않습니다")
    tag = str(payload.get("tag_name") or "").strip()
    try:
        version = normalize_version(tag)
    except ValueError as exc:
        raise UpdateError(f"릴리스 태그가 버전 형식이 아닙니다: {tag!r}") from exc
    assets = payload.get("assets") or []
    if not isinstance(assets, list):
        assets = []

    def find_asset(name):
        for asset in assets:
            if isinstance(asset, dict) and str(asset.get("name") or "").lower() == name.lower():
                return asset
        return None

    exe_asset = find_asset(EXE_ASSET_NAME)
    if exe_asset is None:
        raise UpdateError(f"릴리스에 {EXE_ASSET_NAME} 자산이 없습니다")
    download_url = str(exe_asset.get("browser_download_url") or "").strip()
    if not download_url:
        raise UpdateError("다운로드 주소가 없습니다")
    size = exe_asset.get("size")
    try:
        size = int(size) if size is not None else None
    except (TypeError, ValueError):
        size = None
    meta_asset = find_asset(LATEST_JSON_ASSET_NAME)
    latest_url = str(meta_asset.get("browser_download_url") or "").strip() if meta_asset else ""
    return ReleaseInfo(
        version=version,
        tag=tag or f"v{version}",
        download_url=download_url,
        sha256=_sha_from_digest(exe_asset.get("digest")),
        size=size,
        notes=str(payload.get("body") or "").strip(),
        page_url=str(payload.get("html_url") or "").strip() or RELEASES_PAGE_URL,
        latest_json_url=latest_url,
    )


def fetch_latest_release(*, api_url=RELEASES_API_URL, timeout=10.0) -> ReleaseInfo:
    """GitHub Releases API 에서 최신 릴리스 정보를 가져옵니다. 실패하면 UpdateError."""
    payload = _read_json(api_url, timeout=timeout)
    info = parse_release_payload(payload)
    # latest.json 자산이 있으면 sha256·size·notes 를 그것으로 덮어씁니다 (실패해도 무시)
    if info.latest_json_url:
        try:
            meta = _read_json(info.latest_json_url, timeout=min(float(timeout), 5.0))
        except UpdateError:
            meta = None
        if isinstance(meta, dict):
            version = meta.get("version")
            if version:
                try:
                    info.version = normalize_version(version)
                except ValueError:
                    pass
            sha = str(meta.get("sha256") or "").strip().lower()
            if _SHA256_RE.match(sha):
                info.sha256 = sha
            size = meta.get("size")
            if isinstance(size, (int, float)) and int(size) > 0:
                info.size = int(size)
            notes = meta.get("notes")
            if isinstance(notes, str) and notes.strip():
                info.notes = notes.strip()
            url = str(meta.get("download_url") or "").strip()
            if url.startswith(("https://", "http://")):
                info.download_url = url
    return info


def check_for_update(current_version=APP_VERSION, *, fetch=None) -> UpdateCheck:
    """최신 버전을 확인합니다. 네트워크 오류·릴리스 없음은 status='error' 로 돌려줍니다(예외 없음)."""
    current = str(current_version)
    try:
        release = fetch() if fetch is not None else fetch_latest_release()
    except UpdateError as exc:
        return UpdateCheck(STATUS_ERROR, current, None, str(exc))
    except Exception as exc:  # noqa: BLE001 — 어떤 실패도 앱을 멈추지 않습니다
        return UpdateCheck(STATUS_ERROR, current, None, f"{type(exc).__name__}: {exc}")
    try:
        newer = is_newer(release.version, current)
    except ValueError as exc:
        return UpdateCheck(STATUS_ERROR, current, None, str(exc))
    if newer:
        return UpdateCheck(STATUS_UPDATE_AVAILABLE, current, release)
    return UpdateCheck(STATUS_UP_TO_DATE, current, release)


# ------------------------------------------------------------- 다운로드
def default_update_dir() -> Path:
    if os.name == "nt":
        base = os.getenv("APPDATA") or os.getenv("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "MyAgentUploader" / _UPDATE_DIR_NAME
    xdg = os.getenv("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "myagent-uploader" / _UPDATE_DIR_NAME


def download_update(release: ReleaseInfo, dest_dir=None, *, progress=None, cancel=None,
                    timeout=60.0) -> Path:
    """새 exe 를 임시 파일로 내려받아 SHA-256 을 검증하고 최종 경로를 돌려줍니다."""
    if release is None or not getattr(release, "download_url", ""):
        raise UpdateError("다운로드 주소가 없습니다")
    target_dir = Path(dest_dir) if dest_dir else default_update_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(f"업데이트 폴더를 만들지 못했습니다: {exc}") from exc
    safe_version = re.sub(r"[^0-9A-Za-z._-]", "_", str(release.version or "new"))
    final = target_dir / f"MyAgentUploader-{safe_version}.exe"
    part = target_dir / f"{final.name}.part"
    expected = (release.sha256 or "").strip().lower() or None
    total = int(release.size or 0)
    digest = hashlib.sha256()
    done = 0

    def cleanup():
        try:
            part.unlink()
        except OSError:
            pass

    try:
        with _open_url(release.download_url, timeout=timeout, accept="application/octet-stream") as resp:
            try:
                length = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
            except Exception:  # noqa: BLE001
                length = None
            if not total and length and str(length).isdigit():
                total = int(length)
            with open(part, "wb") as out:
                while True:
                    if cancel is not None and cancel():
                        raise UpdateCancelled()
                    chunk = resp.read(DOWNLOAD_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total or done)
    except UpdateCancelled:
        cleanup()
        raise
    except urllib.error.HTTPError as exc:
        cleanup()
        raise UpdateError(f"다운로드 실패 (HTTP {exc.code})") from exc
    except UpdateError:
        cleanup()
        raise
    except Exception as exc:  # noqa: BLE001
        cleanup()
        raise UpdateError(f"다운로드 실패: {type(exc).__name__}: {exc}") from exc

    got = digest.hexdigest()
    if expected and got != expected:
        cleanup()
        raise UpdateError(f"내려받은 파일의 SHA-256 이 일치하지 않습니다 (받은 값 {got[:12]}…, 기대 {expected[:12]}…)")
    try:
        os.replace(part, final)
    except OSError as exc:
        cleanup()
        raise UpdateError(f"다운로드 파일을 저장하지 못했습니다: {exc}") from exc
    return final


# ------------------------------------------------------ 교체 도우미 .bat
def _bat_encoding() -> str:
    # 한국어 Windows 의 cmd 는 ANSI(cp949) 코드 페이지로 .bat 을 읽습니다 — 경로에 한글이 있어도 되도록 mbcs 로 씁니다
    return "mbcs" if os.name == "nt" else "utf-8"


# PyInstaller --onefile 부모 프로세스가 물려주는 런타임 환경변수 — 새 .exe 는 이 값이 없어야
# 자기만의 새 임시 폴더(_MEIxxxxx)를 만들고 정상으로 시작합니다.
_PYINSTALLER_ENV_VARS = frozenset({
    "_MEIPASS2",
    "_MEIPASS",
    "PYTHONHOME",
    "PYTHONPATH",
    "TCL_LIBRARY",
    "TK_LIBRARY",
    "PYINSTALLER_RESET_ENVIRONMENT",
})
_PYINSTALLER_ENV_PREFIXES = ("_PYI_", "PYINSTALLER_")
_MEI_PATH_MARKER = "_mei"   # _MEIxxxxx 임시 폴더 조각


def clean_relaunch_env(env=None) -> dict:
    """새 `.exe` 를 다시 띄울 때 넘길 환경변수 사본 — PyInstaller 런타임 값을 걷어냅니다.

    · `_MEIPASS2` · `_PYI_*` · `PYINSTALLER_*` · `PYTHONHOME` · `PYTHONPATH` · `TCL_LIBRARY` · `TK_LIBRARY` 제거
    · `PATH` 에서 `_MEIxxxxx` 임시 폴더 항목 제거 (나머지 항목과 순서는 그대로)
    · 그 밖의 일반 환경변수는 값 그대로 유지
    """
    source = os.environ if env is None else env
    cleaned = {}
    for key, value in source.items():
        upper = str(key).upper()
        if upper in _PYINSTALLER_ENV_VARS or upper.startswith(_PYINSTALLER_ENV_PREFIXES):
            continue
        if upper == "PATH" and isinstance(value, str):
            parts = [part for part in value.split(os.pathsep)
                     if part and _MEI_PATH_MARKER not in part.lower()]
            cleaned[key] = os.pathsep.join(parts)
            continue
        cleaned[key] = value
    return cleaned


def write_update_script(new_exe, target_exe, *, pid=None, restart=True, bat_path=None) -> Path:
    """현재 프로세스(PID) 종료를 기다렸다가 기존 .exe 를 새 .exe 로 바꾸고 다시 실행하는 .bat 을 만듭니다.

    · .bat 스스로 PyInstaller --onefile 런타임 환경변수(_MEIPASS2·PYTHONHOME·TCL_LIBRARY 등)를 지웁니다.
    · PID 종료 대기는 최대 30회(약 30초)까지만 기다리고 교체로 넘어갑니다.
    · 교체 성공 후 1초 쉬었다가 새 실행 파일의 폴더(/D)를 작업 디렉터리로 새 .exe 를 띄웁니다.
    · 시작·대기·교체·재실행 결과는 같은 폴더의 apply_update.log 에 시각과 함께 남습니다.
    """
    new_exe = Path(new_exe)
    target_exe = Path(target_exe)
    target_dir = target_exe.parent
    bat = Path(bat_path) if bat_path else new_exe.with_name("apply_update.bat")
    pid_text = str(int(pid)) if pid else ""
    lines = [
        "@echo off",
        "setlocal EnableExtensions",
        "rem - do not inherit PyInstaller --onefile runtime env from the parent process",
        'set "_MEIPASS2="',
        'set "PYTHONHOME="',
        'set "PYTHONPATH="',
        'set "TCL_LIBRARY="',
        'set "TK_LIBRARY="',
        f'set "NEW={new_exe}"',
        f'set "TARGET={target_exe}"',
        f'set "TARGET_DIR={target_dir}"',
        'set "LOG=%~dp0apply_update.log"',
        f'>>"%LOG%" echo [%DATE% %TIME%] start: PID={pid_text or "-"} TARGET="%TARGET%"',
    ]
    if pid_text:
        lines += [
            f'set "OLD_PID={pid_text}"',
            "set /a WAIT_TRIES=0",
            ":waitloop",
            'tasklist /FI "PID eq %OLD_PID%" /NH 2>nul | find /I " %OLD_PID% " >nul',
            "if errorlevel 1 goto process_exited",
            "set /a WAIT_TRIES+=1",
            "if %WAIT_TRIES% GEQ 30 goto wait_timeout",
            "ping -n 2 127.0.0.1 >nul",
            "goto waitloop",
            ":wait_timeout",
            '>>"%LOG%" echo [%DATE% %TIME%] wait timeout: PID %OLD_PID% still running after 30 tries, continue replace',
            "goto copy_start",
            ":process_exited",
            '>>"%LOG%" echo [%DATE% %TIME%] old process exited: PID %OLD_PID% (waited %WAIT_TRIES%)',
            ":copy_start",
        ]
    lines += [
        "set /a TRIES=0",
        ":copyloop",
        'move /Y "%NEW%" "%TARGET%" >nul 2>&1',
        "if not errorlevel 1 goto replaced",
        'copy /Y "%NEW%" "%TARGET%" >nul 2>&1',
        "if not errorlevel 1 goto replaced",
        "set /a TRIES+=1",
        "if %TRIES% GEQ 30 goto copy_failed",
        "ping -n 2 127.0.0.1 >nul",
        "goto copyloop",
        ":replaced",
        '>>"%LOG%" echo [%DATE% %TIME%] replaced: "%TARGET%" (try %TRIES%)',
    ]
    if restart:
        lines += [
            "ping -n 2 127.0.0.1 >nul",
            'start "" /D "%TARGET_DIR%" "%TARGET%"',
            '>>"%LOG%" echo [%DATE% %TIME%] launch: "%TARGET%"',
        ]
    lines += [
        "goto cleanup",
        ":copy_failed",
        '>>"%LOG%" echo [%DATE% %TIME%] replace failed: "%NEW%" -> "%TARGET%" (30 tries)',
        ":cleanup",
        'if exist "%NEW%" del "%NEW%" >nul 2>&1',
        '>>"%LOG%" echo [%DATE% %TIME%] done',
        'del "%~f0" >nul 2>&1',
        "exit /b 0",
    ]
    text = "\r\n".join(lines) + "\r\n"
    try:
        # newline="" — Windows 에서도 CRLF 가 두 번 바뀌지 않게 원문 그대로 씁니다
        with bat.open("w", encoding=_bat_encoding(), newline="") as fh:
            fh.write(text)
    except OSError as exc:
        raise UpdateError(f"업데이트 스크립트를 쓰지 못했습니다: {exc}") from exc
    return bat


def is_frozen() -> bool:
    """PyInstaller --onefile 로 빌드된 실행 파일(sys.frozen)인지."""
    return bool(getattr(sys, "frozen", False))


def current_executable() -> Path:
    """지금 실행 중인 .exe 경로 (PyInstaller 에서는 sys.executable 이 원본 .exe)."""
    return Path(sys.executable)


# Windows CreateProcess 플래그 (subprocess.CREATE_NO_WINDOW 는 Windows 에만 있어 값을 직접 둡니다)
_CREATE_NO_WINDOW = 0x08000000


def hidden_console_flags(os_name=None) -> int:
    """.bat 을 '보이지 않는 콘솔'로 띄우는 creationflags.

    DETACHED_PROCESS 를 함께 주면 안 됩니다. Windows 는 그때 CREATE_NO_WINDOW 를 무시하고 콘솔 없이 cmd 를
    띄우므로, .bat 안의 tasklist·find·ping 이 매번 자기 콘솔을 새로 만들어 검은 창이 계속 깜박입니다.
    CREATE_NO_WINDOW 만 주면 자식들이 숨은 콘솔을 물려받고, 앱이 끝나도 .bat 은 계속 실행됩니다.
    """
    return _CREATE_NO_WINDOW if (os_name or os.name) == "nt" else 0


def launch_update_script(bat_path) -> None:
    """업데이트 .bat 을 창 없이 떼어 실행합니다 (앱은 바로 종료합니다).

    부모 .exe(PyInstaller --onefile)의 런타임 환경변수 · 작업 디렉터리 · 표준 입출력 핸들을
    물려주지 않도록 정리된 환경(clean_relaunch_env) · .bat 이 있는 폴더(cwd) · DEVNULL 로 띄웁니다.
    """
    bat = Path(bat_path)
    subprocess.Popen(
        ["cmd.exe", "/c", str(bat)],
        creationflags=hidden_console_flags(),
        close_fds=True,
        env=clean_relaunch_env(),
        cwd=str(bat.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
