# -*- coding: utf-8 -*-
"""로컬 콘텐츠 크롤러 실행/상태 조회 (대시보드·챗봇 공용)

크롤러(content-crawler/main.py)를 이 PC에서 백그라운드로 실행합니다.
동시 실행은 main.py의 .runtime/crawler.lock 파일 잠금이 막아 주며,
여기서는 그 잠금으로 실행 여부를 판단합니다.
"""

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = PROJECT_ROOT / ".runtime"
LOCK_PATH = RUNTIME_DIR / "crawler.lock"
LAST_RUN_PATH = RUNTIME_DIR / "crawler_last_run.json"
LOG_PATH = PROJECT_ROOT / "logs" / "crawler.log"
MAIN_SCRIPT = PROJECT_ROOT / "content-crawler" / "main.py"


def _python_bin() -> str:
    venv_python = PROJECT_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(venv_python) if venv_python.exists() else sys.executable


def is_running() -> tuple[bool, str]:
    """크롤러 실행 여부와 잠금 정보(누가, 언제 시작했는지)를 반환합니다."""
    if not LOCK_PATH.exists():
        return False, ""
    try:
        handle = open(LOCK_PATH, "a+")
    except OSError:
        return False, ""
    try:
        handle.seek(0)
        owner = handle.read().strip()
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            return True, owner
        return False, ""
    finally:
        handle.close()


def last_run() -> dict:
    """마지막 크롤링 기록(started_at, finished_at, ok, args)을 반환합니다."""
    try:
        return json.loads(LAST_RUN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def last_finished_at() -> Optional[datetime]:
    value = (last_run().get("finished_at") or "").strip()
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def tail_log(lines: int = 80) -> str:
    if not LOG_PATH.exists():
        return ""
    with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
        return "\n".join(f.read().splitlines()[-lines:])


def start_crawl(target_url: str = "", extra_args: Optional[list[str]] = None) -> tuple[bool, str]:
    """크롤러를 백그라운드로 시작합니다. (성공 여부, 메시지)"""
    running, owner = is_running()
    if running:
        return False, f"이미 크롤링이 실행 중입니다. ({owner})"

    args = [_python_bin(), "-u", str(MAIN_SCRIPT)]
    target_url = (target_url or "").strip()
    if target_url:
        args += ["--url", target_url]
    args += list(extra_args or [])

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(LOG_PATH, "a", encoding="utf-8")
    log_file.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} 크롤링 시작: {' '.join(args[3:]) or '전체'} =====\n")
    log_file.flush()

    popen_kwargs = {
        "cwd": str(PROJECT_ROOT),
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "env": {**os.environ, "PYTHONIOENCODING": "utf-8"},
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(args, **popen_kwargs)
    except Exception as exc:
        return False, f"크롤러 실행 실패: {exc}"
    finally:
        log_file.close()

    if target_url:
        return True, f"단건 URL 크롤링을 시작했습니다: {target_url}"
    return True, "전체 크롤링을 시작했습니다."


def trigger_content_crawler(target_url: str = "") -> str:
    """챗봇용 문자열 결과 래퍼."""
    ok, message = start_crawl(target_url)
    return f"[OK] {message}" if ok else f"[ERROR] {message}"
