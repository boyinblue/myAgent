# -*- coding: utf-8 -*-
"""🛡️ 스캔 경로 자동 차단 · IP/CIDR 블랙리스트 (관리자 전용)

- ngrok 처럼 로컬 프록시를 거쳐 들어오는 요청은 OS 방화벽(ufw·iptables)으로 막을 수 없어
  Flask before_request 에서 막습니다.
- 외부 IP 가 /.env · /.bash_history · /.git/config · /wp-admin 같은 취약점 스캔 경로를 부르면
  자동으로 403 을 돌려주고, 그 IP 를 자동 차단 목록에 올립니다 (기본 24시간).
- 관리자는 설정 탭 → 🌐 외부 접속 알림 에서 차단 설정·수동 IP/CIDR 블랙리스트를 관리합니다.
- 차단 목록은 .runtime/ip_blocks.json (gitignore 대상) 에 원자적으로 저장합니다.
  시험용 환경변수 MYAGENT_IP_BLOCK_PATH 로 경로를 바꿀 수 있습니다.
- 내부망·루프백 IP(trust_tailscale 설정 포함)와 관리자 로그인 세션은 절대 차단하지 않습니다.
"""

import ipaddress
import json
import os
import re
import threading
import time
from pathlib import Path

from flask import Blueprint, g, jsonify, request

import external_access as ea
import access_log

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SECTION = "ip_block"

# config.json ip_block 섹션 기본값
DEFAULTS = {
    "auto_block_enabled": True,   # 스캔 경로 자동 차단
    "auto_block_hours": 24,       # 자동 차단 유지 시간(시간), 1~8760
    "notify_on_block": True,      # 새 IP 가 자동 차단되면 텔레그램 1통
}
MIN_HOURS = 1
MAX_HOURS = 8760
MAX_MANUAL_HOURS = 87600          # 수동 차단 최대 10년
MAX_REASON_CHARS = 200
FORBIDDEN_BODY = "Forbidden"

# 상태 파일 (기본 .runtime/ip_blocks.json — .gitignore 대상)
DEFAULT_BLOCK_PATH = PROJECT_ROOT / ".runtime" / "ip_blocks.json"
BLOCK_PATH = None                 # 시험에서 경로를 직접 바꿀 때 (None 이면 환경변수·기본값)

# ---------------------------------------------------------------- 스캔 경로 판별

# 첫 경로 조각(segment)이 이 이름이면 취약점 스캔 경로로 봅니다 (디렉터리·파일 모두)
SCAN_DIR_NAMES = frozenset({
    ".git", ".svn", ".hg", ".ssh", ".aws", ".vscode",
    "wp-admin", "wp-includes", "phpmyadmin", "pma", "actuator", "cgi-bin",
    "boaform", "solr",
})
SCAN_FILE_NAMES = frozenset({
    ".bash_history", ".htaccess", ".htpasswd", ".npmrc",
    "wp-login.php", "wp-config.php", "xmlrpc.php", "phpinfo.php",
    "admin.php", "config.php", "dump.sql", "backup.sql",
})
# 여러 조각으로 된 전형적인 스캔 경로
SCAN_MULTI_PREFIXES = ("/vendor/phpunit", "/storage/logs")


def normalize_path(raw):
    """요청 경로 정규화: 쿼리·조각(#) 제거, 소문자, 중복 슬래시·끝 슬래시 정리."""
    path = str(raw or "")
    path = path.split("?", 1)[0].split("#", 1)[0].strip().lower()
    if not path:
        return "/"
    path = re.sub(r"/{2,}", "/", path)
    if not path.startswith("/"):
        path = "/" + path
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return path


def _matches_scan_segment(seg):
    if not seg:
        return False
    if seg in SCAN_DIR_NAMES:
        return True
    if seg.startswith(".env"):   # /.env, /.env.local, /.env.bak, /.env.example ...
        return True
    for name in SCAN_FILE_NAMES:
        if seg == name or seg.startswith(name + ".") or seg.startswith(name + "~"):
            return True
    return False


def is_scan_path(raw_path):
    """취약점 스캔 성격의 경로인지. 정상 경로(/ · /api/* · /static/* · /.well-known/* · /login)는 False."""
    path = normalize_path(raw_path)
    if path == "/":
        return False
    for prefix in SCAN_MULTI_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    seg = path.lstrip("/").split("/", 1)[0]
    return _matches_scan_segment(seg)


# ---------------------------------------------------------------- 대상(IP/CIDR) 판별

class ConfigError(ValueError):
    """ip_block 설정 값이 잘못됐거나 config.json 을 저장하지 못했을 때 (API 400)."""


class BlockValidationError(ValueError):
    """차단 대상·기간이 잘못됐을 때 (API 400)."""

    def __init__(self, message, code="invalid_target"):
        super().__init__(message)
        self.code = code


def normalize_target(value):
    """IP 또는 CIDR 문자열을 표준형으로 돌려줍니다. 해석할 수 없으면 None."""
    text = str(value or "").strip()
    if not text:
        return None
    if "/" in text:
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            return None
        if isinstance(net, ipaddress.IPv6Network) and net.network_address.ipv4_mapped is not None:
            # ::ffff:1.2.3.0/120 같은 IPv4-mapped 대역은 IPv4 대역으로
            try:
                net = ipaddress.ip_network(
                    f"{net.network_address.ipv4_mapped}/{max(0, net.prefixlen - 96)}", strict=False)
            except ValueError:
                pass
        return str(net)
    ip = ea._parse_ip(text)
    return str(ip) if ip is not None else None


def _internal_networks(trust_tailscale=False):
    nets = list(ea.INTERNAL_NETS)
    if trust_tailscale:
        nets.append(ea.TAILSCALE_NET)
    return nets


def is_internal_target(target, trust_tailscale=False):
    """수동 차단을 거부해야 할 내부·루프백 대상인지.

    - 단일 IP: 기존 is_internal_ip 규칙(루프백·사설망·IPv6 ULA·링크로컬 + 옵션 Tailscale)
    - CIDR: 내부망과 겹치거나 루프백·링크로컬·멀티캐스트·미지정 대역이면 True
    """
    text = str(target or "").strip()
    if not text:
        return False
    if "/" in text:
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            return False
        if net.is_loopback or net.is_link_local or net.is_multicast or net.is_unspecified:
            return True
        for internal in _internal_networks(trust_tailscale):
            if net.version != internal.version:
                continue
            if net.subnet_of(internal) or net.overlaps(internal):
                return True
        return False
    return ea.is_internal_ip(text, trust_tailscale=trust_tailscale)


def _target_contains(target, ip_text):
    """대상(IP 또는 CIDR)이 ip_text 를 포함하는지."""
    ip = ea._parse_ip(ip_text)
    if ip is None:
        return False
    try:
        if "/" in target:
            net = ipaddress.ip_network(target, strict=False)
            return ip.version == net.version and ip in net
        return ip == ea._parse_ip(target)
    except ValueError:
        return False


# ---------------------------------------------------------------- 설정 (config.json ip_block)

def _config_file(path=None):
    if path is not None:
        return Path(path)
    env = (os.environ.get("MYAGENT_CONFIG_PATH") or "").strip()
    if env:
        return Path(env)
    return Path(getattr(ea, "CONFIG_PATH", PROJECT_ROOT / "config.json"))


def _validate_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _validate_hours(value):
    if isinstance(value, bool) or value is None:
        raise ConfigError("자동 차단 시간은 숫자(시간)여야 합니다.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError("자동 차단 시간은 숫자(시간)여야 합니다.")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError("자동 차단 시간은 정수(시간)여야 합니다.")
    if number < MIN_HOURS or number > MAX_HOURS:
        raise ConfigError(f"자동 차단 시간은 {MIN_HOURS}~{MAX_HOURS}시간 사이여야 합니다.")
    return number


_VALIDATORS = {
    "auto_block_enabled": _validate_bool,
    "auto_block_hours": _validate_hours,
    "notify_on_block": _validate_bool,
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
    """config.json 의 ip_block 섹션을 기본값과 합쳐 돌려줍니다. 깨진 값은 기본값으로 대체."""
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
    """ip_block 설정을 검증해 config.json 의 ip_block 에 원자적으로 저장합니다 (부분 저장 허용)."""
    if not isinstance(values, dict):
        raise ConfigError("잘못된 요청입니다.")
    unknown = sorted(set(values) - set(DEFAULTS))
    if unknown:
        raise ConfigError(f"알 수 없는 설정 항목입니다: {', '.join(unknown)}")
    file_path = _config_file(path)
    raw = _read_raw_config(file_path, missing_ok=True)
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    merged = dict(DEFAULTS)
    for key, fn in _VALIDATORS.items():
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
        file_path.parent.mkdir(parents=True, exist_ok=True)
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


# ---------------------------------------------------------------- 차단 목록 저장 (원자적 JSON)

_state_lock = threading.RLock()


def _state_file(path=None):
    if path is not None:
        return Path(path)
    if BLOCK_PATH is not None:
        return Path(BLOCK_PATH)
    env = (os.environ.get("MYAGENT_IP_BLOCK_PATH") or "").strip()
    if env:
        return Path(env)
    return DEFAULT_BLOCK_PATH


def _to_epoch(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_entry(item, now):
    if not isinstance(item, dict):
        return None
    target = normalize_target(item.get("target"))
    if target is None:
        return None
    source = str(item.get("source") or "manual").strip().lower()
    if source not in {"auto", "manual"}:
        source = "manual"
    created_at = _to_epoch(item.get("created_at"))
    if created_at is None:
        created_at = now
    expires_at = _to_epoch(item.get("expires_at")) if item.get("expires_at") is not None else None
    try:
        hit_count = max(0, int(item.get("hit_count") or 0))
    except (TypeError, ValueError):
        hit_count = 0
    reason = str(item.get("reason") or "")[:MAX_REASON_CHARS]
    return {
        "target": target,
        "source": source,
        "reason": reason,
        "created_at": int(created_at),
        "expires_at": int(expires_at) if expires_at is not None else None,
        "hit_count": hit_count,
    }


def _is_expired(entry, now):
    expires_at = entry.get("expires_at")
    return expires_at is not None and expires_at <= now


def _read_entries(file_path, now):
    """파일에서 차단 목록을 읽고 만료된 항목은 걸러냅니다. (entries, pruned) 반환."""
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return [], False
    items = raw.get("entries") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [], False
    entries, pruned = [], False
    for item in items:
        entry = _normalize_entry(item, now)
        if entry is None:
            pruned = True
            continue
        if _is_expired(entry, now):
            pruned = True
            continue
        entries.append(entry)
    return entries, pruned


def _write_entries(entries, file_path):
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = file_path.with_name(file_path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    payload = {"entries": entries}
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, file_path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _sorted_newest_first(entries):
    return sorted(entries, key=lambda e: (-int(e.get("created_at") or 0), str(e.get("target"))))


def list_bans(now=None, path=None):
    """활성 차단 목록(최신 등록 순). 만료 항목은 정리하고 바뀌었으면 파일에 반영합니다."""
    now = int(time.time() if now is None else now)
    file_path = _state_file(path)
    with _state_lock:
        entries, pruned = _read_entries(file_path, now)
        if pruned:
            try:
                _write_entries(entries, file_path)
            except OSError:
                pass
    return _sorted_newest_first(entries)


def _find_match(entries, ip_text):
    """IP 와 일치하는 차단 항목: 정확한 IP 우선, 그다음 가장 좁은(prefix 긴) CIDR."""
    exact = None
    cidr = None
    for entry in entries:
        target = entry["target"]
        if not _target_contains(target, ip_text):
            continue
        if "/" in target:
            try:
                prefix = ipaddress.ip_network(target, strict=False).prefixlen
            except ValueError:
                continue
            if cidr is None or prefix > cidr[0]:
                cidr = (prefix, entry)
        elif exact is None:
            exact = entry
    if exact is not None:
        return exact
    return cidr[1] if cidr is not None else None


def find_active_ban(ip_text, now=None, path=None):
    """ip_text 가 활성 차단(정확 IP 또는 CIDR)에 걸리면 그 항목을 돌려줍니다."""
    lookup = ea._normalize_ip(ip_text) or str(ip_text or "").strip()
    if not lookup:
        return None
    now = int(time.time() if now is None else now)
    file_path = _state_file(path)
    with _state_lock:
        entries, pruned = _read_entries(file_path, now)
        if pruned:
            try:
                _write_entries(entries, file_path)
            except OSError:
                pass
        match = _find_match(entries, lookup)
    return dict(match) if match is not None else None


def register_hit(ip_text, now=None, path=None):
    """활성 차단과 일치하면 hit_count 를 1 늘리고 그 항목을 돌려줍니다. 없으면 None."""
    lookup = ea._normalize_ip(ip_text) or str(ip_text or "").strip()
    if not lookup:
        return None
    now = int(time.time() if now is None else now)
    file_path = _state_file(path)
    with _state_lock:
        entries, _ = _read_entries(file_path, now)
        match = _find_match(entries, lookup)
        if match is None:
            return None
        match["hit_count"] = int(match.get("hit_count") or 0) + 1
        try:
            _write_entries(entries, file_path)
        except OSError:
            pass
        return dict(match)


def add_ban(target, hours=None, reason="", source="manual", hit_count=0, now=None, path=None,
            trust_tailscale=False):
    """차단 항목을 추가하거나 같은 대상이 있으면 갱신합니다. (entry, created) 반환.

    - hours: None 또는 0 이면 영구, 아니면 지금부터 그 시간 뒤 만료
    - source: "manual" | "auto" — 수동(manual)으로 내부·루프백 대상은 거부합니다.
    """
    normalized = normalize_target(target)
    if normalized is None:
        raise BlockValidationError("IP 주소 또는 CIDR 형식이 올바르지 않습니다. 예: 91.148.244.131 또는 203.0.113.0/24")
    if source == "manual" and is_internal_target(normalized, trust_tailscale=trust_tailscale):
        raise BlockValidationError("내부·루프백 IP(사설망 대역)는 차단할 수 없습니다.", code="internal_target")
    if hours is not None:
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or isinstance(hours, float) and not hours.is_integer():
            raise BlockValidationError("차단 시간은 숫자(시간)여야 합니다.", code="invalid_hours")
        hours = int(hours)
        if hours < 0 or hours > MAX_MANUAL_HOURS:
            raise BlockValidationError(f"차단 시간은 0(영구) 또는 1~{MAX_MANUAL_HOURS}시간 사이여야 합니다.",
                                       code="invalid_hours")
    now = int(time.time() if now is None else now)
    expires_at = None if not hours else now + hours * 3600
    reason = str(reason or "")[:MAX_REASON_CHARS]
    source = source if source in {"auto", "manual"} else "manual"
    file_path = _state_file(path)
    with _state_lock:
        entries, _ = _read_entries(file_path, now)
        existing = next((e for e in entries if e["target"] == normalized), None)
        if existing is not None:
            existing["source"] = source
            existing["reason"] = reason or existing.get("reason") or ""
            existing["expires_at"] = expires_at
            existing["hit_count"] = max(int(existing.get("hit_count") or 0), int(hit_count or 0))
            entry, created = existing, False
        else:
            entry = {
                "target": normalized,
                "source": source,
                "reason": reason,
                "created_at": now,
                "expires_at": expires_at,
                "hit_count": max(0, int(hit_count or 0)),
            }
            entries.append(entry)
            created = True
        try:
            _write_entries(entries, file_path)
        except OSError as exc:
            raise BlockValidationError(f"차단 목록을 저장하지 못했습니다: {exc}", code="storage_error")
        return dict(entry), created


def remove_ban(target, path=None, now=None):
    """대상(IP 또는 CIDR)을 차단 목록에서 지웁니다. 지웠으면 True."""
    normalized = normalize_target(target)
    if normalized is None:
        raise BlockValidationError("IP 주소 또는 CIDR 형식이 올바르지 않습니다. 예: 91.148.244.131 또는 203.0.113.0/24")
    now = int(time.time() if now is None else now)
    file_path = _state_file(path)
    with _state_lock:
        entries, _ = _read_entries(file_path, now)
        remaining = [e for e in entries if e["target"] != normalized]
        if len(remaining) == len(entries):
            return False
        try:
            _write_entries(remaining, file_path)
        except OSError as exc:
            raise BlockValidationError(f"차단 목록을 저장하지 못했습니다: {exc}", code="storage_error")
        return True


# ---------------------------------------------------------------- 텔레그램 안내 (신규 자동 차단 1통)

def _format_epoch(epoch):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(epoch)))
    except (OverflowError, OSError, ValueError):
        return None


def format_block_notice(entry, matched_path=None):
    """자동 차단 1건을 텔레그램용 짧은 문장 1통으로 만듭니다."""
    target = entry.get("target") or "알 수 없음"
    reason = entry.get("reason") or ""
    lines = ["🛡️ 스캔 경로 자동 차단", f"- IP: {target}"]
    if matched_path:
        lines.append(f"- 경로: {matched_path}")
    if reason:
        lines.append(f"- 사유: {reason}")
    expires_at = entry.get("expires_at")
    if expires_at is None:
        lines.append("- 차단: 영구")
    else:
        until = _format_epoch(expires_at)
        lines.append(f"- 차단: {until} 까지" if until else "- 차단: 일정 기간")
    lines.append("이 IP 의 이후 요청은 알림 없이 403 으로 막습니다. 설정 → 🌐 외부 접속 알림에서 해제할 수 있습니다.")
    return "\n".join(lines)[:ea.MAX_MESSAGE_CHARS]


def _send_notice(text):
    try:
        ea.send_telegram(text)
    except Exception:
        pass


def notify_block_async(text):
    """텔레그램 안내를 백그라운드 데몬 스레드로 1통 보냅니다 (요청 응답을 기다리게 하지 않음)."""
    if not text:
        return None
    thread = threading.Thread(target=_send_notice, args=(text,), name="ip-block-notify", daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- Flask 등록 (before_request 훅 + 관리자 API)

bp = Blueprint("ip_block", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}


def _trust_tailscale():
    try:
        return bool(ea.load_config().get("trust_tailscale"))
    except Exception:
        return False


def _check_request():
    """모든 요청 앞에서 실행: 차단 대상이면 403, 스캔 경로면 자동 차단 등록 후 403.

    - 내부망·루프백 IP 는 그대로 통과시킵니다.
    - 관리자 로그인 세션은 절대 막거나 자동 차단하지 않습니다.
    - 막거나 자동 차단한 요청은 g.ip_block_skip_alert 로 표시해 외부 접속 알림 버퍼에 쌓지 않습니다.
    """
    try:
        trust = _trust_tailscale()
        ip = ea.client_ip(request, trust_tailscale=trust)
        if not ip or ea.is_internal_ip(ip, trust_tailscale=trust):
            return None
        try:
            if _auth["is_admin"]():
                return None
        except Exception:
            pass
        now = int(time.time())
        hit = register_hit(ip, now=now)
        if hit is not None:
            g.ip_block_skip_alert = True
            _record_history(ip, 403, "blocked", note=f"차단 목록 일치: {hit['target']}")
            return FORBIDDEN_BODY, 403
        cfg = load_config()
        if not cfg["auto_block_enabled"]:
            return None
        path = normalize_path(request.path)
        if not is_scan_path(path):
            return None
        reason = f"스캔 경로 접근: {path}"[:MAX_REASON_CHARS]
        entry, created = add_ban(ip, hours=cfg["auto_block_hours"], reason=reason, source="auto",
                                 hit_count=1, now=now, trust_tailscale=trust)
        g.ip_block_skip_alert = True
        _record_history(ip, 403, "auto_blocked", note=reason)
        if created and cfg["notify_on_block"]:
            notify_block_async(format_block_notice(entry, matched_path=path))
        return FORBIDDEN_BODY, 403
    except Exception:
        return None   # 차단 판단 실패가 본 요청 처리를 망가뜨리면 안 됩니다


def _record_history(ip, status_code, outcome, note=""):
    """차단 요청을 🕘 접속 시도 이력에 남깁니다 (기록 실패가 차단을 망가뜨리지 않게 조용히)."""
    try:
        access_log.record_event(
            ip, request.method, request.path, status_code, outcome=outcome,
            user_agent=request.headers.get("User-Agent", ""), note=note)
    except Exception:
        pass


def register_ip_block(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
    app.before_request(_check_request)


@bp.before_request
def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return jsonify({"error": "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.",
                        "code": "admin_required"}), 403
    return None


def _ban_view(entry, now):
    expires_at = entry.get("expires_at")
    remaining = None if expires_at is None else max(0, int(expires_at - now))
    return {
        "target": entry["target"],
        "source": entry["source"],
        "reason": entry.get("reason") or "",
        "created_at": entry.get("created_at"),
        "created_at_text": _format_epoch(entry.get("created_at")),
        "expires_at": expires_at,
        "expires_at_text": _format_epoch(expires_at) if expires_at is not None else None,
        "permanent": expires_at is None,
        "remaining_seconds": remaining,
        "hit_count": int(entry.get("hit_count") or 0),
    }


def list_view(now=None):
    """GET /api/ip-block/list 응답 본문: 설정 + 활성 차단(최신 순) + 요약."""
    now = int(time.time() if now is None else now)
    entries = list_bans(now=now)
    bans = [_ban_view(entry, now) for entry in entries]
    token, chat_id = ea.telegram_credentials()
    return {
        "config": load_config(),
        "defaults": dict(DEFAULTS),
        "limits": {"min_hours": MIN_HOURS, "max_hours": MAX_HOURS, "max_manual_hours": MAX_MANUAL_HOURS},
        "bans": bans,
        "count": len(bans),
        "summary": {
            "total": len(bans),
            "auto": sum(1 for b in bans if b["source"] == "auto"),
            "manual": sum(1 for b in bans if b["source"] == "manual"),
        },
        "telegram_configured": bool(token and chat_id),
        "now": now,
    }


def _parse_manual_hours(value):
    """{hours} → None(영구) 또는 양의 정수. 0·null·빈 문자열은 영구."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise BlockValidationError("차단 시간은 숫자(시간)여야 합니다.", code="invalid_hours")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise BlockValidationError("차단 시간은 숫자(시간)여야 합니다.", code="invalid_hours")
    if isinstance(value, float) and not value.is_integer():
        raise BlockValidationError("차단 시간은 정수(시간)여야 합니다.", code="invalid_hours")
    if number < 0 or number > MAX_MANUAL_HOURS:
        raise BlockValidationError(f"차단 시간은 0(영구) 또는 1~{MAX_MANUAL_HOURS}시간 사이여야 합니다.",
                                   code="invalid_hours")
    return number or None


@bp.route("/api/ip-block/list", methods=["GET"])
def api_ip_block_list():
    return jsonify(list_view())


@bp.route("/api/ip-block/add", methods=["POST"])
def api_ip_block_add():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_request"}), 400
    target = body.get("target")
    if not isinstance(target, str) or not target.strip():
        return jsonify({"error": "차단할 IP 또는 CIDR 을 입력해 주세요.", "code": "invalid_target"}), 400
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return jsonify({"error": "사유는 문자열이어야 합니다.", "code": "invalid_reason"}), 400
    try:
        hours = _parse_manual_hours(body.get("hours"))
        entry, created = add_ban(target, hours=hours, reason=(reason or "").strip(),
                                 source="manual", hit_count=0,
                                 trust_tailscale=_trust_tailscale())
    except BlockValidationError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 400
    view = list_view()
    view["entry"] = _ban_view(entry, view["now"])
    view["added"] = created
    return jsonify(view)


@bp.route("/api/ip-block/remove", methods=["POST"])
def api_ip_block_remove():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_request"}), 400
    target = body.get("target")
    if not isinstance(target, str) or not target.strip():
        return jsonify({"error": "해제할 IP 또는 CIDR 을 입력해 주세요.", "code": "invalid_target"}), 400
    try:
        removed = remove_ban(target)
    except BlockValidationError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 400
    view = list_view()
    view["removed"] = removed
    return jsonify(view)


@bp.route("/api/ip-block/config", methods=["PUT"])
def api_ip_block_config_put():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_config"}), 400
    try:
        save_config(body)
    except ConfigError as exc:
        return jsonify({"error": str(exc), "code": "invalid_config"}), 400
    return jsonify(list_view())
