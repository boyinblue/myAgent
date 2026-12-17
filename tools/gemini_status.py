"""Gemini API 호출 결과를 .runtime/gemini_status.json 에 남겨 대시보드 Health Check 가 한도 도달을 보여주게 합니다.

API 키로 남은 한도를 물어보는 방법이 없고, 확인하려고 따로 호출하면 한도를 쓰게 되므로 실제 호출의 응답만 기록합니다.
Gemini 를 부르는 곳마다 응답을 받은 직후 record(model, response) 를 부릅니다. 기록 실패가 호출을 막지는 않습니다.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:   # 윈도우: 잠금 없이 기록
    fcntl = None

STATUS_PATH = Path(__file__).resolve().parent.parent / ".runtime" / "gemini_status.json"
DEFAULT_RETRY = 60            # 응답에 기다릴 시간이 없는 분당 한도


def _limit_info(resp, now):
    """429 응답에서 (한도 종류, 풀리는 시각)."""
    daily, wait = False, DEFAULT_RETRY
    try:
        details = (resp.json().get("error") or {}).get("details") or []
    except (ValueError, AttributeError):
        details = []
    for d in details:
        for v in d.get("violations") or []:
            daily = daily or "PerDay" in (v.get("quotaId") or "")
        if d.get("retryDelay"):
            try:
                wait = max(1.0, float(str(d["retryDelay"]).rstrip("s")))
            except ValueError:
                pass
    if daily:
        pacific = ZoneInfo("America/Los_Angeles")   # 하루 한도는 태평양 시간 자정에 초기화됩니다
        local = now.astimezone(pacific)
        midnight = datetime(local.year, local.month, local.day, tzinfo=pacific) + timedelta(days=1)
        return "day", midnight.astimezone(timezone.utc)
    return "minute", now + timedelta(seconds=wait)


def _is_auth_error(resp):
    return resp.status_code in (401, 403) or (resp.status_code == 400 and "API_KEY_INVALID" in (resp.text or ""))


def record(model, resp, path=None, now=None):
    """응답 하나를 기록합니다. 한도·인증과 상관없는 오류(5xx 등)는 남기지 않습니다."""
    try:
        path, now = path or STATUS_PATH, now or datetime.now(timezone.utc)
        at = now.isoformat(timespec="seconds")
        if resp.status_code == 200:
            entry = {"ok_at": at}
        elif resp.status_code == 429:
            kind, until = _limit_info(resp, now)
            entry = {"limited_at": at, "limit": kind, "limited_until": until.isoformat(timespec="seconds")}
        elif _is_auth_error(resp):
            entry = {"auth_error_at": at}
        else:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "w") as lock:   # 챗봇과 사진 정리가 동시에 쓸 수 있음
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)
            data = _load(path)
            data.setdefault(str(model), {}).update(entry)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
    except Exception:
        pass


def _load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _local(iso):
    return datetime.fromisoformat(iso).astimezone().strftime("%m-%d %H:%M")


def summary(has_key, path=None, now=None):
    """Health Check 용 (status, detail). 마지막 실제 호출 때의 상태입니다."""
    if not has_key:
        return "not_configured", "GEMINI_API_KEY 가 없습니다"
    data = _load(path or STATUS_PATH)
    now = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")   # 모두 UTC ISO 문자열이라 그대로 비교
    last = {k: max((m.get(k) or "" for m in data.values()), default="") for k in ("ok_at", "limited_at", "auth_error_at")}
    if not any(last.values()):
        return "not_configured", "아직 호출 기록이 없습니다"
    if last["auth_error_at"] > max(last["ok_at"], last["limited_at"]):
        return "unhealthy", f"인증 실패 · {_local(last['auth_error_at'])} · GEMINI_API_KEY 를 확인하세요"
    blocked = {name: m for name, m in data.items()
               if m.get("limited_at", "") > m.get("ok_at", "") and m.get("limited_until", "") > now}
    ok = f"마지막 성공 {_local(last['ok_at'])}" if last["ok_at"] else "성공 기록 없음"
    if blocked:
        names = ", ".join(f"{name} ({'하루' if m['limit'] == 'day' else '분당'} 한도, {_local(m['limited_until'])} 풀림)"
                          for name, m in sorted(blocked.items()))
        # 다른 모델로 넘어가 성공했으면 쓸 수는 있는 상태
        if last["ok_at"] >= last["limited_at"]:
            return "warning", f"일부 모델 한도 도달: {names} · {ok}"
        return "unhealthy", f"한도 도달: {names} · {ok}"
    return "healthy", ok + (f" · 최근 한도 도달 {_local(last['limited_at'])} (풀릴 시각 지남)" if last["limited_at"] else "")
