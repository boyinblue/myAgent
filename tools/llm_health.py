"""LLM 서버(llm-dashboard) 호출 결과를 .runtime/llm_health.json 에 남겨 Health Check 에 보여 줍니다.

- last_success_at: 실제 LLM 호출(채팅·분류·얼굴 검출·음성 인식 등)이 성공한 마지막 시각
- last_disconnect_at: 연결 실패·타임아웃·끊김(502/503/504 등 포함)이 일어난 마지막 시각
- 두 시각은 서로 독립적입니다. 성공이 새로 기록돼도 끊김 기록은 남고, 끊김이 기록돼도 성공 시각은 지워지지 않습니다.
- Health Check 가 LLM 서버 생존을 확인하는 가벼운 프로브(GET /v1/models, 2.5초 타임아웃)는 45초 캐시합니다.
  프로브 실패는 last_disconnect_at 만 갱신하고 last_success_at 은 건드리지 않습니다.
- 기록 실패(I/O 오류 등)는 본 호출을 절대 방해하지 않습니다.
"""

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:   # 윈도우: 파일 잠금 없이 스레드 잠금만
    fcntl = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = PROJECT_ROOT / ".runtime" / "llm_health.json"
PROBE_TIMEOUT = 2.0            # Health Check 프로브 타임아웃(초)
PROBE_CACHE_SECONDS = 45       # 프로브 결과 캐시(초) — 대시보드를 자주 새로 열어도 LLM PC 를 자주 부르지 않게
SERVICE_NAME = "LLM 서버"

_lock = threading.Lock()
_probe_lock = threading.Lock()
_probe_cache = {}   # (base_url, state_path) -> {"at": epoch, "result": {...}}


def _now_iso(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def _short_error(error, limit=240):
    text = " ".join(str(error or "").split())
    return text[:limit]


def _load(path=None):
    try:
        data = json.loads(Path(path or STATE_PATH).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _update(mutate, path=None):
    """상태 파일을 읽어 mutate(dict) 를 적용하고 tmp 파일로 원자적 교체합니다. 실패는 조용히 False."""
    try:
        path = Path(path or STATE_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            lock_path = path.with_name(path.name + ".lock")
            with open(lock_path, "w", encoding="utf-8") as lock:
                if fcntl:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                data = _load(path)
                mutate(data)
                tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, path)
        return True
    except Exception:
        return False


def record_success(source="", latency_ms=None, path=None, now=None):
    """실제 LLM 호출이 성공했을 때 기록합니다 (last_success_at 만 갱신)."""
    at = _now_iso(now)

    def mutate(data):
        data["last_success_at"] = at
        data["last_source"] = str(source or data.get("last_source") or "")
        if latency_ms is not None:
            try:
                data["latency_ms"] = int(max(0, round(float(latency_ms))))
            except (TypeError, ValueError):
                pass

    return _update(mutate, path)


def record_disconnect(source="", error="", path=None, now=None):
    """LLM 서버 연결이 끊기거나 응답이 실패했을 때 기록합니다 (last_success_at 은 그대로)."""
    at = _now_iso(now)

    def mutate(data):
        data["last_disconnect_at"] = at
        data["last_disconnect_source"] = str(source or "")
        data["last_error"] = _short_error(error)

    return _update(mutate, path)


def record_probe(ok, latency_ms=None, error="", path=None, now=None):
    """Health Check 프로브 결과를 기록합니다. 실패하면 last_disconnect_at 도 갱신하되
    last_success_at 은 건드리지 않습니다 (프로브 실패가 실제 작업 성공 기록을 덮어쓰지 않음)."""
    at = _now_iso(now)

    def mutate(data):
        data["probe_at"] = at
        data["probe_ok"] = bool(ok)
        if latency_ms is not None:
            try:
                data["probe_latency_ms"] = int(max(0, round(float(latency_ms))))
            except (TypeError, ValueError):
                pass
        data["probe_error"] = "" if ok else _short_error(error)
        if not ok:
            data["last_disconnect_at"] = at
            data["last_disconnect_source"] = "health"
            data["last_error"] = _short_error(error)

    return _update(mutate, path)


def reset_probe_cache():
    with _probe_lock:
        _probe_cache.clear()


def probe(base_url, token, timeout=PROBE_TIMEOUT, cache_seconds=PROBE_CACHE_SECONDS,
          path=None, now=None, force=False):
    """LLM 서버 생존 확인: GET {base_url}/models (Bearer 토큰). 결과는 cache_seconds 동안 캐시합니다."""
    base = str(base_url or "").strip().rstrip("/")
    tok = str(token or "").strip()
    if not base or not tok:
        return {"configured": False, "ok": None, "status_code": None, "latency_ms": None,
                "error": "주소 또는 토큰이 설정되지 않았습니다", "checked_at": None, "cached": False}
    key = (base, str(path or STATE_PATH))
    with _probe_lock:
        entry = _probe_cache.get(key)
        if entry and not force and cache_seconds and (time.time() - entry["at"]) < cache_seconds:
            res = dict(entry["result"])
            res["cached"] = True
            return res
        started = time.monotonic()
        ok, status_code, error = False, None, ""
        try:
            import requests
            resp = requests.get(base + "/models", headers={"Authorization": f"Bearer {tok}"}, timeout=timeout)
            status_code = resp.status_code
            if status_code == 200:
                ok = True
            elif status_code in (401, 403):
                error = f"인증 오류 HTTP {status_code}"
            else:
                error = f"HTTP {status_code}"
        except Exception as exc:
            error = f"{type(exc).__name__}: {_short_error(exc, 120)}"
        latency = int(round((time.monotonic() - started) * 1000))
        checked_at = _now_iso(now)
        res = {"configured": True, "ok": ok, "status_code": status_code, "latency_ms": latency,
               "error": error, "checked_at": checked_at, "cached": False}
        record_probe(ok, latency_ms=latency, error=error, path=path, now=now)
        _probe_cache[key] = {"at": time.time(), "result": {k: v for k, v in res.items() if k != "cached"}}
        return res


def _local_text(iso):
    """ISO 시각 → MM-DD HH:MM:SS (서버 현지 시각)."""
    try:
        return datetime.fromisoformat(str(iso)).astimezone().strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(iso or "")


def _fmt_latency(ms):
    try:
        ms = int(ms)
    except (TypeError, ValueError):
        return ""
    return f"{ms / 1000:.1f}초" if ms >= 1000 else f"{ms}ms"


def _load_config():
    """photo_ai 설정(base_url·token). import 실패 등은 빈 설정으로 돌려줍니다."""
    try:
        import photo_ai
        cfg = photo_ai.load_ai_config()
        return str(cfg.get("base_url") or "").strip().rstrip("/"), str(cfg.get("token") or "").strip()
    except Exception:
        return "", ""


def service_status(base_url=None, token=None, path=None, probe_result=None, now=None,
                   timeout=PROBE_TIMEOUT, cache_seconds=PROBE_CACHE_SECONDS):
    """Health Check 용 LLM 서버 항목(dict)을 만듭니다.
    상태 배지 short: 정상 / 응답 없음 / 미설정 / 대기."""
    if base_url is None or token is None:
        cfg_base, cfg_token = _load_config()
        base_url = cfg_base if base_url is None else base_url
        token = cfg_token if token is None else token
    base_url = str(base_url or "").strip().rstrip("/")
    token = str(token or "").strip()
    configured = bool(base_url and token)
    probe_res = probe_result
    if configured and probe_res is None:
        probe_res = probe(base_url, token, timeout=timeout, cache_seconds=cache_seconds,
                          path=path, now=now)
    elif not configured:
        probe_res = {"configured": False, "ok": None, "latency_ms": None, "error": "", "checked_at": None, "cached": False}
    # 프로브가 방금 상태 파일을 갱신했을 수 있으므로 기록을 읽는 것은 프로브 뒤에 합니다
    state = _load(path)

    last_success = state.get("last_success_at") or None
    last_disconnect = state.get("last_disconnect_at") or None
    probe_at = state.get("probe_at") or (probe_res or {}).get("checked_at")
    probe_ok = state.get("probe_ok") if "probe_ok" in state else (probe_res or {}).get("ok")
    # 넘겨받은 프로브 결과가 있으면 그 결과를 현재 상태로 씁니다
    if (probe_res or {}).get("ok") is not None:
        probe_ok = bool(probe_res["ok"])
        probe_at = probe_res.get("checked_at") or probe_at

    # 가장 최근의 성공/끊김 증거로 상태를 정합니다.
    ok_at = max([t for t in (last_success, probe_at if probe_ok else None) if t] or [""])
    bad_at = last_disconnect or ""
    if not configured:
        status, short = "not_configured", "미설정"
    elif not ok_at and not bad_at:
        status, short = "unknown", "대기"
    elif bad_at and bad_at >= ok_at:
        status, short = "unhealthy", "응답 없음"
    else:
        status, short = "healthy", "정상"

    parts = []
    if last_success:
        src = state.get("last_source") or ""
        lat = _fmt_latency(state.get("latency_ms"))
        extra = " · ".join(x for x in (src, lat) if x)
        parts.append(f"마지막 성공 {_local_text(last_success)}" + (f" ({extra})" if extra else ""))
    else:
        parts.append("마지막 성공 기록 없음")
    if last_disconnect:
        src = state.get("last_disconnect_source") or ""
        parts.append(f"마지막 끊김 {_local_text(last_disconnect)}" + (f" ({src})" if src else ""))
    else:
        parts.append("마지막 끊김 기록 없음")
    if not configured:
        missing = ", ".join(x for x, ok in (("photo_ai.base_url", base_url), ("LLM_DASHBOARD_TOKEN", token)) if not ok)
        parts.append(f"설정 없음: {missing}")
    elif status == "unhealthy":
        err = state.get("last_error") or (probe_res or {}).get("error") or ""
        if err:
            parts.append(f"오류: {_short_error(err, 120)}")
    detail = " · ".join(parts)

    llm_info = {
        "configured": configured,
        "last_success_at": last_success,
        "last_success_source": state.get("last_source") or None,
        "last_success_latency_ms": state.get("latency_ms"),
        "last_disconnect_at": last_disconnect,
        "last_disconnect_source": state.get("last_disconnect_source") or None,
        "last_error": state.get("last_error") or (probe_res or {}).get("error") or None,
        "probe_ok": probe_ok if configured else None,
        "probe_at": probe_at,
        "probe_latency_ms": state.get("probe_latency_ms") if "probe_latency_ms" in state
        else (probe_res or {}).get("latency_ms"),
        "probe_cached": bool((probe_res or {}).get("cached")),
    }
    return {
        "name": SERVICE_NAME,
        "status": status,
        "short": short,
        "detail": detail,
        "llm_health": llm_info,
    }
