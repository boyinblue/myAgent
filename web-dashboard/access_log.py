# -*- coding: utf-8 -*-
"""🕘 외부 접속 시도 이력 (관리자 전용 · 최근 N건 보관)

- 외부(사설망·루프백 밖) IP 로 들어온 접속 시도를 .runtime/access_log.json 에 기록합니다.
  · normal       : 평소 외부 접속 시도 (미인증·로그인 시도·401/403/404 등 — 외부 접속 알림과 같은 기준)
  · auto_blocked : 스캔 경로(.env · .git · /wp-admin …)를 불러 자동 차단된 요청
  · blocked      : 이미 차단된 IP·대역에서 다시 들어와 403 으로 막힌 요청
- 최근 MAX_EVENTS 건, 최대 RETENTION_SECONDS(30일)만 보관해 디스크가 무한히 커지지 않습니다.
  시험용 환경변수 MYAGENT_ACCESS_LOG_PATH 로 저장 경로를 바꿀 수 있습니다.
- 관리자 API: GET /api/external-access/history · POST /api/external-access/history/clear
"""

import json
import os
import threading
import time
from collections import Counter
from pathlib import Path

from flask import Blueprint, jsonify, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG_PATH = PROJECT_ROOT / ".runtime" / "access_log.json"
LOG_PATH = None                  # 시험에서 경로를 직접 바꿀 때 (None 이면 환경변수·기본값)

OUTCOMES = ("normal", "auto_blocked", "blocked")
OUTCOME_LABELS = {
    "normal": "허용/미인증",
    "auto_blocked": "자동 차단",
    "blocked": "차단됨",
}
MAX_EVENTS = 500                 # 보관하는 최대 이력 수 (오래된 것부터 버림)
RETENTION_SECONDS = 30 * 24 * 3600   # 30일보다 오래된 이력은 버림
MAX_LIMIT = 500
MAX_PATH_CHARS = 200
MAX_UA_CHARS = 200
MAX_NOTE_CHARS = 200
MAX_IP_CHARS = 64
DEFAULT_LIMIT = 100
SAMPLE_PATH_COUNT = 3

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

_log_lock = threading.RLock()


def _log_file(path=None):
    if path is not None:
        return Path(path)
    if LOG_PATH is not None:
        return Path(LOG_PATH)
    env = (os.environ.get("MYAGENT_ACCESS_LOG_PATH") or "").strip()
    if env:
        return Path(env)
    return DEFAULT_LOG_PATH


def _to_epoch(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _normalize_event(item, now):
    if not isinstance(item, dict):
        return None
    ts = _to_epoch(item.get("ts"))
    if ts is None:
        return None
    outcome = str(item.get("outcome") or "normal").strip().lower()
    if outcome not in OUTCOMES:
        outcome = "normal"
    try:
        status_code = int(item.get("status_code") or 0)
    except (TypeError, ValueError):
        status_code = 0
    return {
        "ts": ts,
        "ip": str(item.get("ip") or "unknown")[:MAX_IP_CHARS],
        "method": str(item.get("method") or "GET").upper()[:10],
        "path": str(item.get("path") or "/")[:MAX_PATH_CHARS],
        "status_code": status_code,
        "outcome": outcome,
        "user_agent": str(item.get("user_agent") or "")[:MAX_UA_CHARS],
        "note": str(item.get("note") or "")[:MAX_NOTE_CHARS],
    }


def _read_events(file_path, now):
    """파일에서 이력을 읽고 30일이 지난 항목은 걸러냅니다. (events, pruned) — 오래된 순."""
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return [], False
    items = raw.get("events") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [], False
    cutoff = now - RETENTION_SECONDS
    events, pruned = [], False
    for item in items:
        event = _normalize_event(item, now)
        if event is None:
            pruned = True
            continue
        if event["ts"] < cutoff:
            pruned = True
            continue
        events.append(event)
    events.sort(key=lambda e: e["ts"])
    if len(events) > MAX_EVENTS:
        events = events[-MAX_EVENTS:]
        pruned = True
    return events, pruned


def _write_events(events, file_path):
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = file_path.with_name(file_path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"events": events[-MAX_EVENTS:]}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, file_path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def record_event(ip, method, req_path, status_code, outcome="normal", user_agent="", note="",
                 now=None, file_path=None):
    """외부 접속 시도 1건을 이력에 추가합니다 (최근 MAX_EVENTS 건·30일만 보관)."""
    now = int(time.time() if now is None else now)
    outcome = str(outcome or "normal").strip().lower()
    if outcome not in OUTCOMES:
        outcome = "normal"
    event = {
        "ts": now,
        "ip": str(ip or "unknown")[:MAX_IP_CHARS],
        "method": str(method or "GET").upper()[:10],
        "path": str(req_path or "/")[:MAX_PATH_CHARS],
        "status_code": int(status_code or 0),
        "outcome": outcome,
        "user_agent": str(user_agent or "")[:MAX_UA_CHARS],
        "note": str(note or "")[:MAX_NOTE_CHARS],
    }
    target = _log_file(file_path)
    with _log_lock:
        events, _ = _read_events(target, now)
        events.append(event)
        if len(events) > MAX_EVENTS:
            events = events[-MAX_EVENTS:]
        try:
            _write_events(events, target)
        except OSError:
            pass
    return event


def load_events(now=None, file_path=None):
    """보관 중인 이력 전체 (오래된 순). 만료·초과분은 정리해 파일에 반영합니다."""
    now = int(time.time() if now is None else now)
    target = _log_file(file_path)
    with _log_lock:
        events, pruned = _read_events(target, now)
        if pruned:
            try:
                _write_events(events, target)
            except OSError:
                pass
    return events


def _filter_ip(events, ip):
    needle = str(ip or "").strip().lower()
    if not needle:
        return list(events)
    return [e for e in events if needle in e["ip"].lower()]


def _format_epoch(epoch):
    if epoch is None:
        return None
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(epoch)))
    except (OverflowError, OSError, ValueError):
        return None


def _event_view(event):
    out = dict(event)
    out["ts_text"] = _format_epoch(event["ts"])
    out["outcome_label"] = OUTCOME_LABELS.get(event["outcome"], event["outcome"])
    return out


def _summary_row(ip, ip_events):
    ordered = sorted(ip_events, key=lambda e: e["ts"])
    last = ordered[-1]
    first = ordered[0]
    paths = Counter(e["path"] for e in ordered)
    outcomes = Counter(e["outcome"] for e in ordered)
    top_paths = [{"path": p, "count": n} for p, n in paths.most_common(SAMPLE_PATH_COUNT)]
    return {
        "ip": ip,
        "count": len(ordered),
        "first_seen": first["ts"],
        "first_seen_text": _format_epoch(first["ts"]),
        "last_seen": last["ts"],
        "last_seen_text": _format_epoch(last["ts"]),
        "paths": top_paths,
        "outcomes": {key: int(outcomes.get(key, 0)) for key in OUTCOMES},
        "last_method": last["method"],
        "last_path": last["path"],
        "last_status_code": last["status_code"],
        "last_outcome": last["outcome"],
    }


def build_summary(events, banned_lookup=None):
    """이벤트 목록을 IP 별로 묶어 요약합니다 (최근 활동 순)."""
    grouped = {}
    for event in events:
        grouped.setdefault(event["ip"], []).append(event)
    rows = []
    for ip, ip_events in grouped.items():
        row = _summary_row(ip, ip_events)
        ban = None
        if banned_lookup is not None:
            try:
                ban = banned_lookup(ip)
            except Exception:
                ban = None
        row["banned"] = ban is not None
        row["ban_target"] = (ban or {}).get("target")
        row["ban_source"] = (ban or {}).get("source")
        rows.append(row)
    rows.sort(key=lambda r: (-int(r["last_seen"]), -int(r["count"]), r["ip"]))
    return rows


def query(limit=DEFAULT_LIMIT, ip=None, outcome="all", now=None, file_path=None, banned_lookup=None):
    """이력 조회 결과: 최근 이벤트(최신 순, limit) + IP별 요약."""
    now = int(time.time() if now is None else now)
    all_events = load_events(now=now, file_path=file_path)
    ip_filtered = _filter_ip(all_events, ip)
    outcome = str(outcome or "all").strip().lower() or "all"
    filtered = ip_filtered if outcome == "all" else [e for e in ip_filtered if e["outcome"] == outcome]
    newest = sorted(filtered, key=lambda e: e["ts"], reverse=True)
    limit = max(1, min(int(limit), MAX_LIMIT))
    page = newest[:limit]
    summary = build_summary(ip_filtered, banned_lookup=banned_lookup)
    return {
        "events": [_event_view(e) for e in page],
        "count": len(page),
        "matched": len(newest),
        "total_stored": len(all_events),
        "limit": limit,
        "filters": {"ip": str(ip or "").strip(), "outcome": outcome},
        "summary": summary,
        "summary_count": len(summary),
        "outcomes": [{"value": "all", "label": "전체"}] + [
            {"value": key, "label": OUTCOME_LABELS[key]} for key in OUTCOMES],
        "now": now,
    }


def clear_events(ip=None, now=None, file_path=None):
    """이력을 비웁니다. ip 가 있으면 그 IP 의 이력만 지웁니다. 지운 건수 반환."""
    now = int(time.time() if now is None else now)
    target = _log_file(file_path)
    wanted = str(ip or "").strip()
    with _log_lock:
        events, _ = _read_events(target, now)
        if wanted:
            remaining = [e for e in events if e["ip"] != wanted]
        else:
            remaining = []
        removed = len(events) - len(remaining)
        if removed:
            try:
                _write_events(remaining, target)
            except OSError:
                pass
        return removed


# ---------------------------------------------------------------- 관리자 API

bp = Blueprint("access_log", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}


@bp.before_request
def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return jsonify({"error": ADMIN_ERROR, "code": "admin_required"}), 403
    return None


def _banned_lookup(ip):
    import ip_block   # 순환 import 방지를 위해 호출 시점에
    return ip_block.find_active_ban(ip)


@bp.route("/api/external-access/history", methods=["GET"])
def api_history_get():
    raw_limit = request.args.get("limit", str(DEFAULT_LIMIT))
    try:
        limit = int(str(raw_limit).strip())
    except (TypeError, ValueError):
        return jsonify({"error": "limit 은 1 이상의 숫자여야 합니다.", "code": "invalid_request"}), 400
    if limit < 1:
        return jsonify({"error": "limit 은 1 이상의 숫자여야 합니다.", "code": "invalid_request"}), 400
    outcome = (request.args.get("outcome") or "all").strip().lower() or "all"
    if outcome not in ("all",) + OUTCOMES:
        return jsonify({"error": "outcome 은 all·normal·auto_blocked·blocked 중 하나여야 합니다.",
                        "code": "invalid_filter"}), 400
    ip = (request.args.get("ip") or "").strip()
    return jsonify(query(limit=min(limit, MAX_LIMIT), ip=ip, outcome=outcome, banned_lookup=_banned_lookup))


@bp.route("/api/external-access/history/clear", methods=["POST"])
def api_history_clear():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_request"}), 400
    ip = body.get("ip")
    if ip is not None and not isinstance(ip, str):
        return jsonify({"error": "ip 는 문자열이어야 합니다.", "code": "invalid_request"}), 400
    ip = (ip or "").strip() or None
    cleared = clear_events(ip=ip)
    remaining = load_events()
    return jsonify({"ok": True, "cleared": cleared, "ip": ip, "total_stored": len(remaining)})


def register_access_log(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)
