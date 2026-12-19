#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC Wake-on-LAN(WoL) 공용 모듈 — 표준 라이브러리만 사용합니다.

- 설정은 프로젝트의 config.json(llm_wol 섹션)에 저장합니다.
    enabled       자동 깨우기 켜기/끄기 (기본 True, MAC 이 비어 있으면 동작하지 않음)
    mac           PC 의 MAC 주소 (AA:BB:CC:DD:EE:FF 로 정규화해 저장)
    broadcast     브로드캐스트 주소 (기본 255.255.255.255)
    port          UDP 포트 (기본 9)
    wait_seconds  매직 패킷을 보낸 뒤 깨어날 때까지 기다리는 최대 초 (기본 45)
- photo_ai.py / photo_stt.py 는 LLM Dashboard 연결이 끊기면 wake_and_wait() 로
  PC 를 깨우고, 살아나면 하던 요청을 다시 보냅니다.
- web-dashboard Settings 탭(⚡ PC 깨우기)도 같은 설정을 읽고 씁니다.

MAC 주소는 AA:BB:CC:DD:EE:FF, AA-BB-CC-DD-EE-FF, aabb.ccdd.eeff, aabbccddeeff 형식을 받습니다.
"""

import json
import os
import re
import socket
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# tools/photo_index.py 의 CONFIG_PATH 와 같은 규칙 (PHOTO_INDEX_CONFIG 로 바꿀 수 있음)
CONFIG_PATH = Path(os.environ.get("PHOTO_INDEX_CONFIG", PROJECT_ROOT / "config.json"))
SECTION = "llm_wol"
DEFAULTS = {
    "enabled": True,
    "mac": "",
    "broadcast": "255.255.255.255",
    "port": 9,
    "wait_seconds": 45,
}
COOLDOWN_SECONDS = 60      # 연결 끊김이 잇따라도 이 시간 안에는 매직 패킷을 다시 보내지 않습니다
POLL_INTERVAL = 3          # 깨어났는지 확인하는 간격(초)
MIN_WAIT_SECONDS = 0
MAX_WAIT_SECONDS = 600

_MAC_RE = re.compile(r"""
    ^(?:
        [0-9a-f]{2}(?P<sep>[:-])(?:[0-9a-f]{2}(?P=sep)){4}[0-9a-f]{2}
      | [0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}
      | [0-9a-f]{12}
    )$
""", re.I | re.X)
_MAC_ERROR = "MAC 주소 형식이 올바르지 않습니다 (예: AA:BB:CC:DD:EE:FF)"

_last_packet_at = None     # 마지막 매직 패킷 전송 시각 (time.monotonic). 보낸 적 없으면 None


# ---------------------------------------------------------------- MAC 주소·패킷

def normalize_mac(mac):
    """MAC 주소를 'AA:BB:CC:DD:EE:FF' 형식으로 정규화합니다. 형식이 틀리면 ValueError."""
    if not isinstance(mac, str):
        raise ValueError(_MAC_ERROR)
    text = mac.strip()
    if not _MAC_RE.match(text):
        raise ValueError(_MAC_ERROR)
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).upper()
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def mac_to_bytes(mac):
    """MAC 문자열 → 6바이트."""
    return bytes.fromhex(normalize_mac(mac).replace(":", ""))


def build_magic_packet(mac):
    """Wake-on-LAN 매직 패킷: 0xFF 6바이트 + 대상 MAC 6바이트를 16번 반복 (102바이트)."""
    return b"\xff" * 6 + mac_to_bytes(mac) * 16


def _validate_port(port):
    if isinstance(port, bool):
        raise ValueError("포트는 1~65535 사이의 숫자여야 합니다")
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise ValueError("포트는 1~65535 사이의 숫자여야 합니다")
    if not 1 <= value <= 65535:
        raise ValueError("포트는 1~65535 사이의 숫자여야 합니다")
    return value


def _validate_broadcast(broadcast):
    text = str(broadcast if broadcast is not None else "").strip() or DEFAULTS["broadcast"]
    try:
        socket.inet_aton(text)
    except OSError:
        raise ValueError("브로드캐스트 주소 형식이 올바르지 않습니다 (예: 255.255.255.255)")
    return text


def send_magic_packet(mac, broadcast=DEFAULTS["broadcast"], port=DEFAULTS["port"]):
    """UDP 브로드캐스트(SO_BROADCAST)로 매직 패킷을 보냅니다. 보낸 패킷(102바이트)을 돌려줍니다."""
    packet = build_magic_packet(mac)
    addr = (_validate_broadcast(broadcast), _validate_port(port))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, addr)
    finally:
        sock.close()
    return packet


# ---------------------------------------------------------------- 설정 읽기·저장

def _config_file(path=None):
    return Path(path) if path is not None else Path(CONFIG_PATH)


def _read_json(path, missing_ok=True):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise ValueError(f"설정 파일을 찾지 못했습니다: {path}")
    except (OSError, ValueError) as exc:
        raise ValueError(f"설정 파일을 읽지 못했습니다 ({path}): {exc}")
    if not isinstance(data, dict):
        raise ValueError(f"설정 파일 형식이 올바르지 않습니다: {path}")
    return data


def _as_int(value, default):
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_wol_config(path=None):
    """config.json 의 llm_wol 섹션을 기본값과 합쳐 돌려줍니다. 저장된 MAC 이 깨져 있으면 빈 문자열."""
    try:
        raw = _read_json(_config_file(path))
    except ValueError:
        raw = {}
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    cfg = dict(DEFAULTS)
    cfg["enabled"] = bool(sec.get("enabled", DEFAULTS["enabled"]))
    mac = str(sec.get("mac") or "").strip()
    if mac:
        try:
            mac = normalize_mac(mac)
        except ValueError:
            mac = ""
    cfg["mac"] = mac
    try:
        cfg["broadcast"] = _validate_broadcast(sec.get("broadcast"))
    except ValueError:
        cfg["broadcast"] = DEFAULTS["broadcast"]
    port = _as_int(sec.get("port"), DEFAULTS["port"])
    cfg["port"] = port if 1 <= port <= 65535 else DEFAULTS["port"]
    wait = _as_int(sec.get("wait_seconds"), DEFAULTS["wait_seconds"])
    cfg["wait_seconds"] = wait if MIN_WAIT_SECONDS <= wait <= MAX_WAIT_SECONDS else DEFAULTS["wait_seconds"]
    return cfg


def validate_wol_settings(data, base=None):
    """data(일부 항목만 있어도 됨)를 base(현재 설정) 위에 얹어 검증·정규화한 전체 설정을 돌려줍니다."""
    if not isinstance(data, dict):
        raise ValueError("잘못된 요청입니다")
    cfg = dict(DEFAULTS, **(base or {}))
    if "enabled" in data:
        value = data["enabled"]
        if isinstance(value, str):
            value = value.strip().lower() not in {"", "0", "false", "off", "no"}
        cfg["enabled"] = bool(value)
    if "mac" in data:
        mac = str(data["mac"] if data["mac"] is not None else "").strip()
        cfg["mac"] = normalize_mac(mac) if mac else ""
    if "broadcast" in data:
        cfg["broadcast"] = _validate_broadcast(data["broadcast"])
    if "port" in data:
        cfg["port"] = _validate_port(data["port"])
    if "wait_seconds" in data:
        value = data["wait_seconds"]
        if isinstance(value, bool):
            raise ValueError(f"대기 시간은 {MIN_WAIT_SECONDS}~{MAX_WAIT_SECONDS}초 사이여야 합니다")
        try:
            wait = int(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"대기 시간은 {MIN_WAIT_SECONDS}~{MAX_WAIT_SECONDS}초 사이여야 합니다")
        if not MIN_WAIT_SECONDS <= wait <= MAX_WAIT_SECONDS:
            raise ValueError(f"대기 시간은 {MIN_WAIT_SECONDS}~{MAX_WAIT_SECONDS}초 사이여야 합니다")
        cfg["wait_seconds"] = wait
    # 저장은 늘 깨끗한 5개 항목만
    return {key: cfg[key] for key in DEFAULTS}


def save_wol_config(data, path=None):
    """설정을 검증해 config.json 의 llm_wol 섹션에 저장합니다 (다른 섹션은 그대로). 빈 MAC 은 해제."""
    file_path = _config_file(path)
    raw = _read_json(file_path)
    current = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    base = load_wol_config(file_path) if current else None
    cfg = validate_wol_settings(data, base=base)
    raw[SECTION] = cfg
    tmp = file_path.with_name(file_path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, file_path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ValueError(f"설정을 저장하지 못했습니다: {exc}")
    return cfg


def is_configured(cfg=None):
    """자동 깨우기가 실제로 동작할 조건: 켜져 있고 MAC 이 저장돼 있음."""
    cfg = load_wol_config() if cfg is None else cfg
    return bool(cfg.get("enabled", True) and cfg.get("mac"))


# ---------------------------------------------------------------- 깨우기·대기

def reset_cooldown():
    """쿨다운 기록을 지웁니다 (시험용·테스트용)."""
    global _last_packet_at
    _last_packet_at = None


def wake_now(mac=None, broadcast=None, port=None, cfg=None):
    """지금 매직 패킷을 한 번 보냅니다. 인자가 없으면 저장된 설정을 씁니다. 보낸 정보를 돌려줍니다."""
    cfg = load_wol_config() if cfg is None else cfg
    value = str(mac or "").strip()
    target = normalize_mac(value) if value else cfg.get("mac") or ""
    if not target:
        raise ValueError("MAC 주소가 설정되어 있지 않습니다. 먼저 PC MAC 주소를 저장해 주세요.")
    bcast = _validate_broadcast(broadcast if broadcast not in (None, "") else cfg.get("broadcast"))
    target_port = _validate_port(port if port not in (None, "") else cfg.get("port", DEFAULTS["port"]))
    packet = send_magic_packet(target, bcast, target_port)
    return {"mac": target, "broadcast": bcast, "port": target_port, "packet_bytes": len(packet)}


def wake_and_wait(check_fn, timeout=None, poll_interval=POLL_INTERVAL, *,
                  cfg=None, cooldown=COOLDOWN_SECONDS, log=None):
    """MAC 이 설정돼 있고 enabled 일 때만 매직 패킷을 보내고, check_fn() 이 True 가 될 때까지
    poll_interval 초마다 다시 확인합니다 (최대 timeout 초, 기본은 설정의 wait_seconds).

    - 같은 PC 에 짧은 사이에 여러 번 실패해도 cooldown(기본 60초) 안에는 패킷을 다시 보내지 않고
      깨어났는지만 계속 확인합니다.
    - 깨어났으면 True, 시간이 지나도 False 면 False. 설정이 없으면 아무것도 하지 않고 False.
    """
    cfg = load_wol_config() if cfg is None else cfg
    if not cfg or not cfg.get("enabled") or not cfg.get("mac"):
        return False
    if timeout is None:
        timeout = cfg.get("wait_seconds", DEFAULTS["wait_seconds"])
    try:
        timeout = max(0.0, float(timeout))
    except (TypeError, ValueError):
        timeout = float(DEFAULTS["wait_seconds"])
    poll = max(0.0, float(poll_interval or 0))
    say = log if log is not None else (lambda msg: print(msg, flush=True))
    mono = time.monotonic
    global _last_packet_at

    start = mono()
    waited_before = bool(cooldown) and _last_packet_at is not None and (start - _last_packet_at) < cooldown
    if not waited_before:
        say(f"[*] PC(LLM)가 잠든 것 같아 Wake-on-LAN 패킷 전송 중... "
            f"({cfg['mac']} → {cfg['broadcast']}:{cfg['port']})")
        send_magic_packet(cfg["mac"], cfg.get("broadcast", DEFAULTS["broadcast"]),
                          cfg.get("port", DEFAULTS["port"]))
        _last_packet_at = start
    else:
        say(f"[i] 방금 Wake-on-LAN 패킷을 보냈습니다 — 깨어나는지 계속 확인합니다 ({cfg['mac']})")

    deadline = start + timeout
    while True:
        try:
            if check_fn():
                say(f"[+] PC(LLM)가 깨어났습니다 ({mono() - start:.0f}초)")
                return True
        except Exception:      # 확인 중 생긴 오류는 '아직 안 깨어남'으로 봅니다
            pass
        remaining = deadline - mono()
        if remaining <= 0:
            break
        time.sleep(min(poll, remaining) if poll > 0 else 0)
    say(f"[!] PC(LLM)를 깨우지 못했습니다 ({timeout:.0f}초 기다림)")
    return False
