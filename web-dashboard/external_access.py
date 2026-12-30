# -*- coding: utf-8 -*-
"""🌐 외부 접속 시도 감지 → 1시간 주기 텔레그램 요약 알림.

- Flask after_request 에서 외부(사설망·루프백 밖) IP 로 들어온 요청을 메모리 버퍼에 기록합니다.
- 데몬 스레드가 interval_seconds 마다 버퍼를 비우고, 1건 이상이면 텔레그램으로 요약 1통만 보냅니다.
  새 IP 자동 차단은 여기서 모으지 않고 ip_block 이 그 자리에서 바로 1통 보냅니다.
- 첫 화면·robots.txt 를 열어 보기만 한 흔한 방문은 알림에서 뺍니다 (접속 시도 이력에는 남음).
- 대시보드가 자주 재시작돼도 1시간을 채울 수 있게, 모은 기록과 시작 시각을 .runtime 에 보존합니다.
- 설정은 config.json 의 external_access_alert 섹션 (없으면 기본값으로 동작).
- 읽기·알림만 합니다. 차단·방화벽 조작 같은 변경은 하지 않습니다.
"""

import ipaddress
import json
import os
import threading
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from flask import Blueprint, g, jsonify, request, session

import access_log  # 🕘 외부 접속 시도 이력 (관리자 화면 조회·관리용)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("MYAGENT_CONFIG_PATH") or (PROJECT_ROOT / "config.json"))
SECTION = "external_access_alert"

DEFAULTS = {
    "enabled": True,
    "interval_seconds": 3600,
    "mode": "unauth_only",       # "unauth_only" | "all_external"
    "trust_tailscale": False,    # True 면 Tailscale(100.64.0.0/10) 도 내부로 간주
}
MODES = ("unauth_only", "all_external")
MIN_INTERVAL = 10
MAX_INTERVAL = 3600

# 내부망으로 보는 주소: 루프백·사설망·IPv6 ULA·링크로컬 (Tailscale 100.64.0.0/10 은 옵션)
INTERNAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
))
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1"})

# 정적 리소스·내부 헬스체크는 알림에서 뺍니다 (노이즈 방지)
EXCLUDED_PREFIXES = ("/static/",)
EXCLUDED_PATHS = frozenset({"/favicon.ico", "/apple-touch-icon.png", "/favicon.png", "/api/health"})

# 봇·검색엔진이 늘 두드리는 흔한 방문: 읽기 요청이 정상(2xx·3xx)으로 끝났으면 알리지 않습니다
COMMON_PATHS = frozenset({"/", "/dashboard", "/robots.txt", "/sitemap.xml", "/ads.txt",
                          "/.well-known/security.txt", "/i"})

MAX_IPS = 8
MAX_PATHS_PER_IP = 3
MAX_PATH_CHARS = 80
MAX_MESSAGE_CHARS = 3900

CONFIG_PATHS = ("/api/external-alert/config",)
bp = Blueprint("external_access", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}


class ConfigError(ValueError):
    """external_access_alert 설정 값이 잘못됐거나 config.json 을 저장하지 못했을 때 (API 400)."""


# ---------------------------------------------------------------- 설정 (config.json)

def _config_file(path=None):
    return Path(path) if path is not None else Path(CONFIG_PATH)


def _validate_enabled(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _validate_interval(value):
    if isinstance(value, bool) or value is None:
        raise ConfigError("알림 주기는 숫자(초)여야 합니다.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError("알림 주기는 숫자(초)여야 합니다.")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError("알림 주기는 정수(초)여야 합니다.")
    if number < MIN_INTERVAL or number > MAX_INTERVAL:
        raise ConfigError(f"알림 주기는 {MIN_INTERVAL}~{MAX_INTERVAL}초 사이여야 합니다.")
    return number


def _validate_mode(value):
    mode = str(value if value is not None else "").strip()
    if mode not in MODES:
        raise ConfigError("알림 모드는 'unauth_only'(미인증·차단만) 또는 'all_external'(모든 외부 요청)이어야 합니다.")
    return mode


def _validate_trust_tailscale(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


_VALIDATORS = {
    "enabled": _validate_enabled,
    "interval_seconds": _validate_interval,
    "mode": _validate_mode,
    "trust_tailscale": _validate_trust_tailscale,
}


def _read_raw_config(file_path, missing_ok=True):
    try:
        with open(file_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise ConfigError(f"설정 파일을 찾지 못했습니다: {file_path}")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"설정 파일을 읽지 못했습니다: {exc}")
    if not isinstance(data, dict):
        raise ConfigError("config.json 형식이 올바르지 않습니다.")
    return data


def load_config(path=None):
    """config.json 의 external_access_alert 섹션을 기본값과 합쳐 돌려줍니다. 깨진 값은 기본값으로 대체."""
    try:
        raw = _read_raw_config(_config_file(path))
    except ConfigError:
        raw = {}
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    out = dict(DEFAULTS)
    for key, fn in _VALIDATORS.items():
        if key in sec:
            try:
                out[key] = fn(sec[key])
            except ConfigError:
                pass
    return out


def save_config(values, path=None):
    """설정을 검증해 config.json 의 external_access_alert 에 원자적으로 저장합니다."""
    if not isinstance(values, dict):
        raise ConfigError("잘못된 요청입니다.")
    unknown = sorted(set(values) - set(DEFAULTS))
    if unknown:
        raise ConfigError(f"알 수 없는 설정 항목입니다: {', '.join(unknown)}")
    file_path = _config_file(path)
    raw = _read_raw_config(file_path, missing_ok=True)
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    merged = dict(DEFAULTS)
    for key, fn in _VALIDATORS.items():   # 일부만 보내도 저장돼 있던 나머지는 유지
        if key in sec:
            try:
                merged[key] = fn(sec[key])
            except ConfigError:
                pass
    for key, value in values.items():
        merged[key] = _VALIDATORS[key](value)
    saved = dict(sec)
    saved.update(merged)
    raw[SECTION] = saved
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
    return merged


def telegram_credentials():
    return (os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            os.getenv("TELEGRAM_CHAT_ID", "").strip())


def config_view(path=None):
    token, chat_id = telegram_credentials()
    return {
        "config": load_config(path),
        "defaults": dict(DEFAULTS),
        "modes": list(MODES),
        "limits": {"min_interval": MIN_INTERVAL, "max_interval": MAX_INTERVAL},
        "telegram_configured": bool(token and chat_id),
        "pending": pending_count(),
    }


# ---------------------------------------------------------------- IP 판별

def _parse_ip(value):
    text = str(value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _normalize_ip(value):
    ip = _parse_ip(value)
    return str(ip) if ip is not None else None


def is_internal_ip(value, trust_tailscale=False):
    """루프백·사설망·IPv6 ULA·링크로컬(옵션으로 Tailscale)이면 True. 해석할 수 없는 값은 False."""
    ip = _parse_ip(value)
    if ip is None:
        return False
    if ip.is_loopback:
        return True
    if trust_tailscale and ip.version == 4 and ip in TAILSCALE_NET:
        return True
    return any(ip in net for net in INTERNAL_NETS)


def client_ip(req=None, trust_tailscale=False):
    """접속한 기기의 실제 IP.

    - remote_addr 이 루프백이 아니면 그 주소를 그대로 씁니다 (헤더 위조 헤더 무시).
    - 루프백(Apache·ngrok 같은 로컬 프록시)이면 X-Forwarded-For 의 오른쪽부터 보며
      외부 IP 를 찾고, 없으면 X-Real-IP, 그것도 없으면 프록시가 본 내부 주소를 돌려줍니다.
      ngrok→Apache 처럼 사설 프록시가 한 줄 더 붙어도 외부 클라이언트를 놓치지 않습니다.
    """
    req = req if req is not None else request
    peer = (req.remote_addr or "").strip()
    if peer not in LOOPBACK_PEERS:
        return _normalize_ip(peer) or peer
    fallback = None
    for raw in str(req.headers.get("X-Forwarded-For", "")).split(","):
        raw = raw.strip()
        if not raw:
            continue
        ip = _parse_ip(raw)
        if ip is None:
            continue
        if not is_internal_ip(ip, trust_tailscale=trust_tailscale):
            return str(ip)
        if fallback is None:
            fallback = str(ip)
    for raw in str(req.headers.get("X-Real-IP", "")).split(","):
        raw = raw.strip()
        ip = _parse_ip(raw)
        if ip is None:
            continue
        if not is_internal_ip(ip, trust_tailscale=trust_tailscale):
            return str(ip)
        if fallback is None:
            fallback = str(ip)
    return fallback or _normalize_ip(peer) or peer


# ---------------------------------------------------------------- 기록 버퍼

_lock = threading.Lock()
_pending = {}   # (ip, path, status) -> 건수
_window = {"start": None, "dirty": False}   # 지금 모으는 구간의 시작 시각 · 파일에 안 쓴 변경 여부


def clear_pending():
    """메모리 버퍼 비우기 (시험·진단용)."""
    with _lock:
        _pending.clear()


def pending_count():
    with _lock:
        return sum(_pending.values())


def record_attempt(ip, path, status):
    """외부 접속 시도 1건을 메모리 버퍼에 더합니다."""
    with _lock:
        key = (str(ip), str(path or "/")[:MAX_PATH_CHARS], int(status))
        _pending[key] = _pending.get(key, 0) + 1
        _window["dirty"] = True


def _snapshot_and_clear():
    with _lock:
        events = [{"ip": ip, "path": path, "status": status, "count": count}
                  for (ip, path, status), count in _pending.items()]
        _pending.clear()
        _window["dirty"] = True
    return events


def _state_file():
    return _config_file().parent / ".runtime" / "external_access_pending.json"


def _load_state():
    """재시작 전에 모으던 기록과 구간 시작 시각을 이어받습니다. 파일이 없거나 깨졌으면 지금부터 새로 셉니다."""
    now = time.time()
    start, events = now, []
    try:
        data = json.loads(_state_file().read_text(encoding="utf-8"))
        saved = float(data["window_start"])
        rows = [((str(e["ip"]), str(e["path"]), int(e["status"])), int(e["count"])) for e in data["events"]]
        start, events = (saved if 0 < saved <= now else now), rows   # 시계가 뒤로 간 경우는 지금부터
    except (OSError, ValueError, TypeError, KeyError):
        pass
    with _lock:
        for key, count in events:
            _pending[key] = _pending.get(key, 0) + count
        _window["start"] = start


def _save_state():
    """바뀐 것이 있을 때만 원자적으로 저장합니다."""
    with _lock:
        if not _window["dirty"]:
            return
        data = {"window_start": _window["start"] or time.time(),
                "events": [{"ip": ip, "path": path, "status": status, "count": count}
                           for (ip, path, status), count in _pending.items()]}
        _window["dirty"] = False
    path = _state_file()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        with _lock:
            _window["dirty"] = True
        print(f"[!] 외부 접속 알림 기록 보존 실패: {exc}", flush=True)


def is_common_visit(method, path, status):
    """첫 화면·robots.txt 등을 읽기만 하고 정상으로 끝난 흔한 방문인지."""
    return method in ("GET", "HEAD") and status < 400 and path in COMMON_PATHS


def is_excluded_path(path):
    path = str(path or "")
    if path in EXCLUDED_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def should_record(path, status, authenticated, login_attempt=False, mode="unauth_only"):
    """이 요청을 알림 버퍼에 남길지. unauth_only: 미인증·로그인 시도·401/403(및 미인증 404)."""
    if is_excluded_path(path):
        return False
    if mode == "all_external":
        return True
    if login_attempt:
        return True
    if status in (401, 403):
        return True
    if status == 404 and not authenticated:
        return True
    return not authenticated


def _after_request(response):
    try:
        # 🛡️ IP 차단(ip_block)이 403 으로 막은 요청은 요약 알림 버퍼에 쌓지 않습니다.
        if getattr(g, "ip_block_skip_alert", False):
            return response
        cfg = load_config()
        path = request.path or ""
        if is_excluded_path(path):
            return response
        trust = cfg["trust_tailscale"]
        ip = client_ip(request, trust_tailscale=trust)
        if not ip or is_internal_ip(ip, trust_tailscale=trust):
            return response
        # 🔐 URL 초대장 게스트(myagent_guest 쿠키)로 인증된 요청도 '인증'으로 봅니다 — 게스트 사진 열람이
        # 미인증 외부 접속 알림으로 쏟아지지 않게 (게스트 접근 기록은 guest_access_log 에 따로 남습니다).
        authenticated = (session.get("authenticated") is True and bool(session.get("username"))) or bool(
            getattr(g, "device_widget", False)) or bool(getattr(g, "guest", None))
        login_attempt = path == "/api/auth/login"
        if should_record(path, response.status_code, authenticated, login_attempt, cfg["mode"]):
            common = cfg["mode"] != "all_external" and is_common_visit(
                request.method, path, response.status_code)
            if cfg["enabled"] and not common:
                record_attempt(ip, path, response.status_code)
            try:   # 🕘 접속 시도 이력 — 알림 설정과 무관하게 남김
                access_log.record_event(
                    ip, request.method, path, response.status_code, outcome="normal",
                    user_agent=request.headers.get("User-Agent", ""),
                    note="로그인 시도" if login_attempt else "")
            except Exception:
                pass
    except Exception:
        pass   # 기록 실패가 본 요청을 망가뜨리면 안 됩니다
    return response


# ---------------------------------------------------------------- 요약·발송

def _window_label(seconds):
    seconds = int(seconds or DEFAULTS["interval_seconds"])
    if seconds % 3600 == 0:
        return f"최근 {seconds // 3600}시간"
    if seconds == 60:
        return "최근 1분"
    if seconds % 60 == 0:
        return f"최근 {seconds // 60}분"
    return f"최근 {seconds}초"


def summarize(events, window_seconds=3600):
    """외부 접속 시도 묶음을 텔레그램용 요약 텍스트 1통으로 만듭니다.

    events: [{"ip", "path", "status", "count"}...]
    예) 🌐 외부 접속 시도 감지 (최근 1시간, 총 3건)
        - 1.2.3.4 (2건) · /login (401), /admin (404)
    """
    items = [e for e in events if int(e.get("count") or 0) > 0]
    total = sum(int(e.get("count") or 0) for e in items)
    lines = [f"🌐 외부 접속 시도 감지 ({_window_label(window_seconds)}, 총 {total}건)"]
    by_ip = defaultdict(lambda: {"count": 0, "paths": defaultdict(int)})
    for event in items:
        ip = str(event.get("ip") or "unknown")
        count = int(event.get("count") or 0)
        by_ip[ip]["count"] += count
        by_ip[ip]["paths"][(str(event.get("path") or "/"), event.get("status"))] += count
    ranked = sorted(by_ip.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    for ip, info in ranked[:MAX_IPS]:
        top = sorted(info["paths"].items(), key=lambda kv: (-kv[1], kv[0][0]))[:MAX_PATHS_PER_IP]
        detail = ", ".join(f"{path} ({status})" for (path, status), _ in top)
        lines.append(f"- {ip} ({info['count']}건) · {detail}")
    rest = len(ranked) - MAX_IPS
    if rest > 0:
        lines.append(f"- 외 {rest}개 IP")
    return "\n".join(lines)


def send_telegram(text, token=None, chat_id=None, timeout=10):
    """텔레그램 sendMessage 호출. 토큰·Chat ID 가 없거나 실패하면 조용히 False."""
    if token is None or chat_id is None:
        env_token, env_chat = telegram_credentials()
        token = env_token if token is None else token
        chat_id = env_chat if chat_id is None else chat_id
    token, chat_id = str(token or "").strip(), str(chat_id or "").strip()
    if not token or not chat_id or not text:
        return False
    payload = json.dumps({"chat_id": chat_id, "text": str(text)[:MAX_MESSAGE_CHARS],
                          "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        data = json.loads(body or "{}")
        return bool(data.get("ok", True))
    except Exception:
        return False


def flush_pending(sender=None, window_seconds=None):
    """버퍼를 비우고, 1건 이상이면 요약 1통을 보냅니다.

    - 기록이 없으면 None (발송하지 않음).
    - 토큰/Chat ID 가 없으면 발송하지 않고 결과만 돌려줍니다 (조용히 스킵).
    - 반환: {"count", "text", "sent"} 또는 None.
    """
    events = _snapshot_and_clear()
    if not events:
        return None
    cfg = load_config()
    if not cfg["enabled"]:
        return None
    window = cfg["interval_seconds"] if window_seconds is None else window_seconds
    text = summarize(events, window)
    total = sum(int(e["count"]) for e in events)
    if sender is None:
        token, chat_id = telegram_credentials()
        if not token or not chat_id:
            return {"count": total, "text": text, "sent": False}
        sender = lambda message: send_telegram(message, token=token, chat_id=chat_id)
    try:
        sent = bool(sender(text))
    except Exception:
        sent = False
    return {"count": total, "text": text, "sent": sent}


# ---------------------------------------------------------------- 주기 발송 데몬 스레드

POLL_SECONDS = 10   # 이 간격으로 기록을 파일에 보존하고, 바뀐 주기 설정도 반영합니다
_flusher_lock = threading.Lock()
_flusher = {"thread": None, "stop": None}


def _flush_loop(stop):
    while not stop.is_set():
        try:
            interval = load_config().get("interval_seconds") or DEFAULTS["interval_seconds"]
        except Exception:
            interval = DEFAULTS["interval_seconds"]
        remaining = _window["start"] + interval - time.time()
        if remaining > 0:
            stopping = stop.wait(min(remaining, POLL_SECONDS))
            _save_state()
            if stopping:
                break
            continue
        with _lock:   # 보내기 전에 새 구간을 시작해, 보내는 도중 재시작돼도 같은 요약을 두 번 보내지 않음
            _window["start"] = time.time()
        try:
            flush_pending()
        except Exception as exc:
            print(f"[!] 외부 접속 알림 발송 실패: {exc}", flush=True)
        _save_state()


def start_flusher():
    """주기 발송 데몬 스레드를 한 번만 시작합니다 (이미 살아 있으면 그 스레드를 돌려줍니다)."""
    with _flusher_lock:
        thread = _flusher["thread"]
        if thread is not None and thread.is_alive():
            return thread
        _load_state()
        stop = threading.Event()
        thread = threading.Thread(target=_flush_loop, args=(stop,), name="external-access-alert", daemon=True)
        _flusher["thread"], _flusher["stop"] = thread, stop
        thread.start()
        return thread


def stop_flusher(timeout=2.0):
    with _flusher_lock:
        stop, thread = _flusher["stop"], _flusher["thread"]
        _flusher["thread"], _flusher["stop"] = None, None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def is_flusher_running():
    thread = _flusher["thread"]
    return bool(thread is not None and thread.is_alive())


# ---------------------------------------------------------------- Flask 등록 (관리자 설정 API)

def register_external_access(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
    app.after_request(_after_request)


@bp.before_request
def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return jsonify({"error": "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.",
                        "code": "admin_required"}), 403
    return None


@bp.route("/api/external-alert/config", methods=["GET"])
def api_external_alert_config_get():
    """외부 접속 알림 설정 조회 (관리자). 지금 적용되는 값·기본값·텔레그램 설정 여부."""
    return jsonify(config_view())


@bp.route("/api/external-alert/config", methods=["PUT"])
def api_external_alert_config_put():
    """외부 접속 알림 설정 저장 (관리자). 검증 후 config.json 에 원자적으로 저장하고 바로 반영합니다."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_config"}), 400
    try:
        save_config(body)
    except ConfigError as exc:
        return jsonify({"error": str(exc), "code": "invalid_config"}), 400
    return jsonify(config_view())
