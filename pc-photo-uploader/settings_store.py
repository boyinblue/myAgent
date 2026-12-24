# -*- coding: utf-8 -*-
"""로컬 설정 파일 — 서버 주소·기기 토큰·인증서 옵션·마지막 폴더.

Windows: %APPDATA%\\MyAgentUploader\\config.json
그 밖의 OS: ~/.config/myagent-uploader/config.json (또는 $XDG_CONFIG_HOME 아래)
토큰은 이 파일에만 저장하며 저장소에는 절대 올리지 않습니다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from api_client import DEFAULT_SERVER_URL

APP_NAME = "MyAgentUploader"

DEFAULTS = {
    "server_url": DEFAULT_SERVER_URL,
    "token": "",
    "verify_tls": True,
    "last_folder": "",
}


def default_config_path() -> Path:
    if os.name == "nt":
        base = os.getenv("APPDATA") or os.getenv("LOCALAPPDATA") or str(Path.home())
        return Path(base) / APP_NAME / "config.json"
    xdg = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "myagent-uploader" / "config.json"


def load_settings(path=None) -> dict:
    target = Path(path) if path else default_config_path()
    data = dict(DEFAULTS)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return data
    if isinstance(raw, dict):
        for key in DEFAULTS:
            if key in raw:
                data[key] = raw[key]
    data["server_url"] = str(data.get("server_url") or DEFAULT_SERVER_URL)
    data["token"] = str(data.get("token") or "")
    data["verify_tls"] = bool(data.get("verify_tls", True))
    data["last_folder"] = str(data.get("last_folder") or "")
    return data


def save_settings(settings: dict, path=None) -> Path:
    target = Path(path) if path else default_config_path()
    data = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in settings:
            data[key] = settings[key]
    data["verify_tls"] = bool(data.get("verify_tls", True))
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)   # 토큰이 들어 있으므로 소유자만 읽게 (Windows 에서는 무시될 수 있음)
        except OSError:
            pass
        os.replace(tmp, target)
    except OSError as exc:
        raise OSError(f"설정 파일을 저장하지 못했습니다: {exc}") from exc
    return target
