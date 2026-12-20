#!/usr/bin/env python3
"""Gemini API 호출 기록을 photo_index.db 의 gemini_usage_log 표에 남깁니다.

Gemini 를 부르는 곳마다 HTTP 호출 직후 record_gemini_usage(...) 를 부릅니다.
기록에는 기능(feature)·모델·상태·토큰·지연 시간·짧은 참조(ref)만 남기고,
API 키·프롬프트·이미지 데이터는 절대 남기지 않습니다.
기록에 실패해도(DB 잠김·경로 없음 등) 호출 자체를 막지 않습니다 (fail-safe).

표는 tools/photo_index.py 의 SCHEMA·migrate() 가 같은 photo_index.db 안에 만듭니다.
"""

import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "archive" / "photo_index.db"
DEFAULT_DAYS = 30
DEFAULT_RECENT_LIMIT = 50
ALLOWED_STATUSES = ("ok", "error", "rate_limit", "auth_error")

# photo_index.py SCHEMA 의 gemini_usage_log 정의와 같은 내용입니다.
SCHEMA = """
CREATE TABLE IF NOT EXISTS gemini_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,           -- 호출 시각 (UTC ISO)
    feature TEXT NOT NULL,              -- photo_analyze | day_summary | post_hide | photo_dedupe | chatbot | text | other
    model TEXT NOT NULL,
    status TEXT NOT NULL,               -- ok | error | rate_limit | auth_error
    prompt_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    ref TEXT DEFAULT '',                -- 짧은 참조 (사진 id·날짜 등, 비밀 정보 금지)
    error TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_gemini_usage_created ON gemini_usage_log(created_at);
CREATE INDEX IF NOT EXISTS idx_gemini_usage_feature ON gemini_usage_log(feature);
"""

# 실수로 키 같은 비밀값이 error 글자에 섞여도 저장하지 않도록 지웁니다.
_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{16,}")
_SECRET_QUERY_RE = re.compile(r"\b(key|api_key|apikey|access_token)=([^&\s]+)", re.IGNORECASE)


def _safe_error(error):
    """오류 글자를 저장해도 되는 짧은 한 줄로 다듬습니다 (키·긴 본문 제거)."""
    if not error:
        return ""
    text = str(error)
    text = _API_KEY_RE.sub("[redacted]", text)
    text = _SECRET_QUERY_RE.sub(lambda m: f"{m.group(1)}=[redacted]", text)
    text = " ".join(text.split())
    return text[:300]


def _normalize_status(status):
    value = str(status or "").strip().lower()
    return value if value in ALLOWED_STATUSES else "error"


def _extract_usage(usage_metadata):
    """Gemini 응답의 usageMetadata 에서 (prompt, output, total) 토큰 수를 꺼냅니다.
    usageMetadata dict 자체 또는 {"usageMetadata": {...}} 형태의 응답 JSON 을 모두 받습니다."""
    if not isinstance(usage_metadata, dict):
        return 0, 0, 0
    src = usage_metadata
    if not any(k in src for k in ("promptTokenCount", "candidatesTokenCount", "totalTokenCount")):
        inner = src.get("usageMetadata")
        src = inner if isinstance(inner, dict) else {}

    def _int(*keys):
        for key in keys:
            value = src.get(key)
            if value is None:
                continue
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                continue
        return 0

    prompt = _int("promptTokenCount", "prompt_tokens", "inputTokenCount")
    output = _int("candidatesTokenCount", "outputTokenCount", "output_tokens")
    total = _int("totalTokenCount", "total_tokens")
    if not total:
        total = prompt + output
    return prompt, output, total


def _default_db_path():
    """config.json 의 photo_index.db 경로. 읽지 못하면 기본 archive/photo_index.db."""
    try:
        import photo_index as pix
        return Path(pix.load_config()["db_path"])
    except Exception:
        return DEFAULT_DB_PATH


def _connect(db_path):
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60.0)
    conn.execute("PRAGMA busy_timeout = 60000")
    try:
        conn.execute("PRAGMA synchronous = NORMAL")
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        pass
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "gemini_usage_log" not in tables:
        conn.executescript(SCHEMA)
    return conn


def record_gemini_usage(feature, model, status, usage_metadata=None, latency_ms=0, ref="",
                        error="", db_path=None, created_at=None):
    """Gemini API 호출 한 건을 gemini_usage_log 에 남깁니다.

    - usage_metadata: Gemini 응답의 usageMetadata dict (또는 응답 JSON 전체)
    - status: ok | error | rate_limit | auth_error (그 밖의 값은 error 로 저장)
    - db_path: 비우면 photo_index.db (config.json photo_index.db)
    반환: 저장하면 True, 실패해도 예외를 올리지 않고 False.
    """
    try:
        prompt_tokens, output_tokens, total_tokens = _extract_usage(usage_metadata)
        try:
            latency = max(0, int(latency_ms or 0))
        except (TypeError, ValueError):
            latency = 0
        row = (
            created_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            str(feature or "other")[:60],
            str(model or "unknown")[:100],
            _normalize_status(status),
            prompt_tokens,
            output_tokens,
            total_tokens,
            latency,
            str(ref or "")[:200],
            _safe_error(error),
        )
        if db_path is None:
            target = _default_db_path()
            if not Path(target).exists():   # 기본 photo_index.db 가 아직 없으면 새로 만들지 않고 건너뜀
                return False
        else:
            target = Path(db_path)
        conn = _connect(target)
        try:
            delays = (0.2, 0.5, 1.0, 2.0, 3.0)
            for attempt in range(len(delays) + 1):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """INSERT INTO gemini_usage_log
                           (created_at, feature, model, status, prompt_tokens, output_tokens, total_tokens,
                            latency_ms, ref, error)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        row,
                    )
                    conn.commit()
                    break
                except sqlite3.OperationalError as exc:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    text = str(exc).lower()
                    if ("locked" not in text and "busy" not in text) or attempt >= len(delays):
                        raise
                    time.sleep(delays[attempt])
        finally:
            conn.close()
        return True
    except Exception:
        return False


def _cutoff_iso(days, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    return (now - timedelta(days=days)).isoformat(timespec="seconds")


def _empty_summary(days):
    return {
        "days": days,
        "total_calls": 0,
        "ok": 0,
        "error": 0,
        "rate_limit": 0,
        "auth_error": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "avg_latency_ms": 0,
        "by_feature": [],
        "by_model": [],
        "recent": [],
    }


def empty_summary(days=DEFAULT_DAYS):
    """기록이 없을 때(표가 없거나 DB 가 비었을 때) 돌려줄 빈 요약."""
    try:
        days = max(1, min(int(days), 3650))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    return _empty_summary(days)


def gemini_usage_summary(conn, days=DEFAULT_DAYS, limit=DEFAULT_RECENT_LIMIT, now=None):
    """최근 days 일 Gemini 사용 요약을 돌려줍니다.

    반환: total_calls, ok/error/rate_limit/auth_error, 토큰 합계, by_feature, by_model, recent(limit 개).
    gemini_usage_log 표가 없는 DB 도 빈 요약으로 돌려줍니다 (기존 DB 호환)."""
    try:
        days = max(1, min(int(days), 3650))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = DEFAULT_RECENT_LIMIT
    out = _empty_summary(days)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error:
        return out
    if "gemini_usage_log" not in tables:
        return out

    cutoff = _cutoff_iso(days, now)
    try:
        agg = conn.execute(
            """SELECT COUNT(*),
                      SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN status = 'rate_limit' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN status = 'auth_error' THEN 1 ELSE 0 END),
                      COALESCE(SUM(prompt_tokens), 0),
                      COALESCE(SUM(output_tokens), 0),
                      COALESCE(SUM(total_tokens), 0),
                      COALESCE(AVG(latency_ms), 0)
               FROM gemini_usage_log WHERE created_at >= ?""",
            (cutoff,),
        ).fetchone()
        out.update(
            total_calls=int(agg[0] or 0),
            ok=int(agg[1] or 0),
            error=int(agg[2] or 0),
            rate_limit=int(agg[3] or 0),
            auth_error=int(agg[4] or 0),
            prompt_tokens=int(agg[5] or 0),
            output_tokens=int(agg[6] or 0),
            total_tokens=int(agg[7] or 0),
            avg_latency_ms=int(round(float(agg[8] or 0))),
        )
        for name in ("feature", "model"):
            rows = conn.execute(
                f"""SELECT {name}, COUNT(*),
                           SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END),
                           SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END),
                           SUM(CASE WHEN status = 'rate_limit' THEN 1 ELSE 0 END),
                           SUM(CASE WHEN status = 'auth_error' THEN 1 ELSE 0 END),
                           COALESCE(SUM(total_tokens), 0),
                           COALESCE(AVG(latency_ms), 0)
                    FROM gemini_usage_log WHERE created_at >= ?
                    GROUP BY {name} ORDER BY COUNT(*) DESC, {name}""",
                (cutoff,),
            ).fetchall()
            out[f"by_{name}"] = [
                {
                    name: r[0],
                    "calls": int(r[1] or 0),
                    "ok": int(r[2] or 0),
                    "error": int(r[3] or 0),
                    "rate_limit": int(r[4] or 0),
                    "auth_error": int(r[5] or 0),
                    "total_tokens": int(r[6] or 0),
                    "avg_latency_ms": int(round(float(r[7] or 0))),
                }
                for r in rows
            ]
        recent = conn.execute(
            """SELECT id, created_at, feature, model, status, prompt_tokens, output_tokens,
                      total_tokens, latency_ms, ref, error
               FROM gemini_usage_log WHERE created_at >= ?
               ORDER BY created_at DESC, id DESC LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
        out["recent"] = [
            {
                "id": int(r[0]),
                "created_at": r[1],
                "feature": r[2],
                "model": r[3],
                "status": r[4],
                "prompt_tokens": int(r[5] or 0),
                "output_tokens": int(r[6] or 0),
                "total_tokens": int(r[7] or 0),
                "latency_ms": int(r[8] or 0),
                "ref": r[9] or "",
                "error": r[10] or "",
            }
            for r in recent
        ]
    except sqlite3.Error:
        return out
    return out
