#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📋 날짜별 로그 · 몸무게 · 운동 기록 · 꼬몽(피클)과의 대화 히스토리 저장소.

저장 위치
  - 아카이브 DB(`archive/archive_index.db` — 날짜별 일기 `day_notes` 와 같은 DB)에 아래 4개 테이블을
    `CREATE TABLE IF NOT EXISTS` 로 자동 생성합니다. 기존 테이블·데이터는 건드리지 않습니다.
      · daily_logs       날짜별 로그 (하루에 여러 건 · 시각/카테고리/내용)
      · weight_logs      몸무게 기록 (kg · 체지방률 · 메모)
      · workout_logs     운동 기록 (종목 kind · 시간 · 거리 · 칼로리 · 상세/메모)
      · pickle_chat_logs 꼬몽과의 일별 대화 요약 (day 당 1건 upsert)
  - DB 경로 우선순위: --db → 환경변수 LIFE_LOGS_DB → ARCHIVE_DB → config.json archive_root
    → ./archive/archive_index.db

Python 헬퍼 (밤마다 대화 기록 스크립트에서 바로 사용)
    import sys; sys.path.insert(0, "tools")
    from life_logs import record_chat, record_weight, record_workout, record_daily
    record_chat("2026-12-23", "오늘 나눈 대화 요약", highlights=["...", "..."], has_sensitive_omitted=True)
    record_weight("2026-12-23", 83.6, memo="아침 공복")
    record_workout("2026-12-23", "트레드밀", duration_min=32, detail="경사 12% · 5km/h")
    record_daily("2026-12-23", "점심 트레드밀 32분", logged_at="12:40", category="health")

CLI
    python3 tools/life_logs.py init
    python3 tools/life_logs.py show --day 2026-12-23
    python3 tools/life_logs.py weight-add --day 2026-12-23 --kg 83.6 --memo "아침 공복"
    python3 tools/life_logs.py weight-trend --days 90
    python3 tools/life_logs.py workout-add --day 2026-12-23 --kind 트레드밀 --minutes 32 --detail "경사 12% · 5km/h"
    python3 tools/life_logs.py daily-add --day 2026-12-23 --time 12:40 --category health --content "점심 트레드밀"
    python3 tools/life_logs.py chat-put --day 2026-12-23 --summary "오늘 나눈 대화 요약" \
        --highlight "아침 브리핑" --highlight "몸무게 83.6kg 기록" --sensitive-omitted
    echo '{"day":"2026-12-23","summary":"...","highlights":["..."],"has_sensitive_omitted":true}' \
        | python3 tools/life_logs.py chat-put --stdin-json
    python3 tools/life_logs.py chat-get --day 2026-12-23

날짜(`day`)는 YYYY-MM-DD 형식이면 어느 날짜든 저장할 수 있습니다(과거 대화 포함).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "archive" / "archive_index.db"

try:
    from zoneinfo import ZoneInfo  # noqa: F401
    KST = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover - tzdata 없는 환경
    KST = timezone(timedelta(hours=9))

DEFAULT_CATEGORY = "general"
DEFAULT_SOURCE = "manual"
CHAT_SOURCE = "pickle"

MAX_CONTENT = 20000
MAX_MEMO = 500
MAX_DETAIL = 2000
MAX_KIND = 60
MAX_CATEGORY = 40
MAX_SOURCE = 40
MAX_SUMMARY = 20000
MAX_HIGHLIGHTS = 100

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    logged_at TEXT,
    category TEXT DEFAULT 'general',
    content TEXT NOT NULL,
    source TEXT DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_logs_day ON daily_logs(day);

CREATE TABLE IF NOT EXISTS weight_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    measured_at TEXT,
    weight_kg REAL NOT NULL,
    body_fat_pct REAL,
    memo TEXT,
    source TEXT DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weight_logs_day ON weight_logs(day);

CREATE TABLE IF NOT EXISTS workout_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    performed_at TEXT,
    kind TEXT NOT NULL,
    duration_min REAL,
    distance_km REAL,
    calories REAL,
    detail TEXT,
    memo TEXT,
    source TEXT DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workout_logs_day ON workout_logs(day);

CREATE TABLE IF NOT EXISTS pickle_chat_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    highlights_json TEXT,
    has_sensitive_omitted INTEGER DEFAULT 0,
    source TEXT DEFAULT 'pickle',
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pickle_chat_logs_day ON pickle_chat_logs(day);
"""

TABLES = ("daily_logs", "weight_logs", "workout_logs", "pickle_chat_logs")


# ---------------------------------------------------------------- 시간·경로

def now_kst() -> datetime:
    return datetime.now(KST)


def now_iso() -> str:
    return now_kst().isoformat(timespec="seconds")


def today_str() -> str:
    return now_kst().strftime("%Y-%m-%d")


def default_db_path() -> Path:
    """--db → LIFE_LOGS_DB → ARCHIVE_DB → config.json archive_root → ./archive/archive_index.db"""
    for env_name in ("LIFE_LOGS_DB", "ARCHIVE_DB"):
        env = os.environ.get(env_name, "").strip()
        if env:
            p = Path(env)
            return p if p.is_absolute() else PROJECT_ROOT / p
    try:
        cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
        root = Path(cfg.get("archive_root") or "./archive")
        base = root if root.is_absolute() else PROJECT_ROOT / root
        return base / "archive_index.db"
    except Exception:
        return DEFAULT_DB


def connect(db_path=None, ensure=True):
    """아카이브 DB 연결. ensure=True 면 4개 테이블을 CREATE TABLE IF NOT EXISTS 로 준비합니다."""
    path = Path(db_path) if db_path else default_db_path()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if ensure:
        ensure_schema(conn)
    return conn


def ensure_schema(conn) -> None:
    """신규 4개 테이블·인덱스를 만듭니다 (이미 있으면 그대로 — 기존 데이터 손상 없음)."""
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def table_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# ---------------------------------------------------------------- 입력 검증

def valid_day(value):
    """YYYY-MM-DD → 정규화된 문자열, 아니면 None."""
    try:
        return datetime.strptime(str(value or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _require_day(value) -> str:
    day = valid_day(value)
    if not day:
        raise ValueError("날짜는 YYYY-MM-DD 형식이어야 합니다")
    return day


_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::\d{2})?$")


def normalize_time(value):
    """'HH:MM' · 'HH:MM:SS' · ISO 날짜·시각 → 'HH:MM' (KST 기준). 비어 있으면 None."""
    text = str(value or "").strip()
    if not text:
        return None
    m = _HHMM_RE.match(text)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            raise ValueError("시각은 HH:MM 형식이어야 합니다")
        return f"{hh:02d}:{mm:02d}"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("시각은 HH:MM 또는 ISO 날짜·시각 형식이어야 합니다") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(KST)
    return dt.strftime("%H:%M")


def _clean_text(value, name, max_len, required=False):
    if value is None:
        if required:
            raise ValueError(f"{name} 값이 필요합니다")
        return None
    text = str(value).strip()
    if not text:
        if required:
            raise ValueError(f"{name} 값이 필요합니다")
        return None
    if len(text) > max_len:
        raise ValueError(f"{name} 은 {max_len}자까지 쓸 수 있습니다")
    return text


def _number(value, name, *, minimum=None, maximum=None, required=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{name} 값이 필요합니다")
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} 값이 올바르지 않습니다")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 값이 올바르지 않습니다") from None
    if not math.isfinite(parsed):
        raise ValueError(f"{name} 값이 올바르지 않습니다")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{name} 은 {minimum} 이상이어야 합니다")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{name} 은 {maximum} 이하여야 합니다")
    return round(parsed, 2)


def _flag(value) -> int:
    if isinstance(value, str):
        return 1 if value.strip().lower() in ("1", "true", "yes", "on", "y") else 0
    return 1 if value else 0


def _normalize_highlights(value):
    """highlights 를 JSON 에 저장할 값(list/dict/None)으로 정리합니다."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = text
        value = parsed
    if isinstance(value, dict):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [value]
    cleaned = []
    for item in items[:MAX_HIGHLIGHTS]:
        if item is None:
            continue
        if isinstance(item, str):
            text = item.strip()
            if text:
                cleaned.append(text[:MAX_DETAIL])
        else:
            cleaned.append(item)
    return cleaned or None


# ---------------------------------------------------------------- 행 → dict

def _row(row):
    return dict(row) if row is not None else None


def _chat_row(row):
    if row is None:
        return None
    item = dict(row)
    raw = item.pop("highlights_json", None)
    highlights = None
    if raw:
        try:
            highlights = json.loads(raw)
        except (TypeError, ValueError):
            highlights = [str(raw)]
    item["highlights"] = highlights
    item["has_sensitive_omitted"] = int(item.get("has_sensitive_omitted") or 0)
    return item


# ---------------------------------------------------------------- daily_logs

def add_daily(conn, day, content, logged_at=None, category=None, source=None):
    day = _require_day(day)
    content = _clean_text(content, "내용", MAX_CONTENT, required=True)
    logged_at = normalize_time(logged_at)
    category = _clean_text(category, "카테고리", MAX_CATEGORY) or DEFAULT_CATEGORY
    source = _clean_text(source, "출처", MAX_SOURCE) or DEFAULT_SOURCE
    created_at = now_iso()
    cur = conn.execute(
        "INSERT INTO daily_logs (day, logged_at, category, content, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (day, logged_at, category, content, source, created_at),
    )
    conn.commit()
    return _row(conn.execute("SELECT * FROM daily_logs WHERE id = ?", (cur.lastrowid,)).fetchone())


def delete_daily(conn, log_id) -> bool:
    cur = conn.execute("DELETE FROM daily_logs WHERE id = ?", (int(log_id),))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- weight_logs

def add_weight(conn, day, weight_kg, measured_at=None, body_fat_pct=None, memo=None, source=None):
    day = _require_day(day)
    weight = _number(weight_kg, "몸무게(kg)", minimum=1, maximum=500, required=True)
    fat = _number(body_fat_pct, "체지방률(%)", minimum=1, maximum=80)
    measured_at = normalize_time(measured_at)
    memo = _clean_text(memo, "메모", MAX_MEMO)
    source = _clean_text(source, "출처", MAX_SOURCE) or DEFAULT_SOURCE
    created_at = now_iso()
    cur = conn.execute(
        "INSERT INTO weight_logs (day, measured_at, weight_kg, body_fat_pct, memo, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (day, measured_at, weight, fat, memo, source, created_at),
    )
    conn.commit()
    return _row(conn.execute("SELECT * FROM weight_logs WHERE id = ?", (cur.lastrowid,)).fetchone())


def delete_weight(conn, weight_id) -> bool:
    cur = conn.execute("DELETE FROM weight_logs WHERE id = ?", (int(weight_id),))
    conn.commit()
    return cur.rowcount > 0


def weight_trend(conn, days=90, until_day=None):
    """최근 `days` 일(기본 90) 몸무게 기록과 변화량."""
    if isinstance(days, bool):
        raise ValueError("days 값이 올바르지 않습니다")
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise ValueError("days 값이 올바르지 않습니다") from None
    if not 1 <= days <= 3650:
        raise ValueError("days 는 1~3650 사이여야 합니다")
    end = _require_day(until_day) if until_day else today_str()
    start = (datetime.strptime(end, "%Y-%m-%d").date() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT * FROM weight_logs WHERE day BETWEEN ? AND ? "
        "ORDER BY day ASC, COALESCE(measured_at, '99:99') ASC, id ASC",
        (start, end),
    ).fetchall()
    items = [_row(r) for r in rows]
    latest = items[-1] if items else None
    first = items[0] if items else None
    change = round(latest["weight_kg"] - first["weight_kg"], 2) if items else None
    return {
        "days": days,
        "from": start,
        "to": end,
        "count": len(items),
        "items": items,
        "latest": latest,
        "change_kg": change,
    }


# ---------------------------------------------------------------- workout_logs

def add_workout(conn, day, kind, performed_at=None, duration_min=None, distance_km=None,
                calories=None, detail=None, memo=None, source=None):
    day = _require_day(day)
    kind = _clean_text(kind, "운동 종목", MAX_KIND, required=True)
    duration = _number(duration_min, "운동 시간(분)", minimum=0, maximum=1440)
    distance = _number(distance_km, "거리(km)", minimum=0, maximum=1000)
    kcal = _number(calories, "칼로리", minimum=0, maximum=20000)
    detail = _clean_text(detail, "상세", MAX_DETAIL)
    memo = _clean_text(memo, "메모", MAX_MEMO)
    performed_at = normalize_time(performed_at)
    source = _clean_text(source, "출처", MAX_SOURCE) or DEFAULT_SOURCE
    created_at = now_iso()
    cur = conn.execute(
        "INSERT INTO workout_logs (day, performed_at, kind, duration_min, distance_km, calories, "
        "detail, memo, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (day, performed_at, kind, duration, distance, kcal, detail, memo, source, created_at),
    )
    conn.commit()
    return _row(conn.execute("SELECT * FROM workout_logs WHERE id = ?", (cur.lastrowid,)).fetchone())


def delete_workout(conn, workout_id) -> bool:
    cur = conn.execute("DELETE FROM workout_logs WHERE id = ?", (int(workout_id),))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- pickle_chat_logs

def upsert_chat(conn, day, summary, highlights=None, has_sensitive_omitted=False, source=None):
    """날짜당 1건 대화 요약 upsert — 같은 날 다시 저장하면 깔끔하게 갱신합니다."""
    day = _require_day(day)
    summary = _clean_text(summary, "대화 요약", MAX_SUMMARY, required=True)
    highlights = _normalize_highlights(highlights)
    highlights_json = json.dumps(highlights, ensure_ascii=False) if highlights is not None else None
    omitted = _flag(has_sensitive_omitted)
    source = _clean_text(source, "출처", MAX_SOURCE) or CHAT_SOURCE
    now = now_iso()
    conn.execute(
        "INSERT INTO pickle_chat_logs (day, summary, highlights_json, has_sensitive_omitted, "
        "source, updated_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(day) DO UPDATE SET summary = excluded.summary, "
        "highlights_json = excluded.highlights_json, "
        "has_sensitive_omitted = excluded.has_sensitive_omitted, "
        "source = excluded.source, updated_at = excluded.updated_at",
        (day, summary, highlights_json, omitted, source, now, now),
    )
    conn.commit()
    return _chat_row(conn.execute("SELECT * FROM pickle_chat_logs WHERE day = ?", (day,)).fetchone())


def get_chat(conn, day):
    day = _require_day(day)
    return _chat_row(conn.execute("SELECT * FROM pickle_chat_logs WHERE day = ?", (day,)).fetchone())


# ---------------------------------------------------------------- 하루치 묶음

def get_day(conn, day, default_day=None):
    """하루치 로그·몸무게·운동·대화 히스토리를 한꺼번에 돌려줍니다."""
    if day is None or str(day).strip() == "":
        day = default_day or today_str()
    day = _require_day(day)
    daily = [_row(r) for r in conn.execute(
        "SELECT * FROM daily_logs WHERE day = ? ORDER BY COALESCE(logged_at, '99:99') ASC, id ASC", (day,))]
    weights = [_row(r) for r in conn.execute(
        "SELECT * FROM weight_logs WHERE day = ? ORDER BY COALESCE(measured_at, '99:99') ASC, id ASC", (day,))]
    workouts = [_row(r) for r in conn.execute(
        "SELECT * FROM workout_logs WHERE day = ? ORDER BY COALESCE(performed_at, '99:99') ASC, id ASC", (day,))]
    chat = get_chat(conn, day)
    return {"day": day, "daily": daily, "weights": weights, "workouts": workouts, "chat": chat}


# ---------------------------------------------------------------- 바로 부르는 헬퍼

def _with_conn(db_path, fn):
    conn = connect(db_path)
    try:
        return fn(conn)
    finally:
        conn.close()


def record_daily(day, content, logged_at=None, category=None, source=None, db_path=None):
    return _with_conn(db_path, lambda c: add_daily(c, day, content, logged_at=logged_at,
                                                    category=category, source=source))


def record_weight(day, weight_kg, measured_at=None, body_fat_pct=None, memo=None,
                  source=None, db_path=None):
    return _with_conn(db_path, lambda c: add_weight(c, day, weight_kg, measured_at=measured_at,
                                                    body_fat_pct=body_fat_pct, memo=memo, source=source))


def record_workout(day, kind, performed_at=None, duration_min=None, distance_km=None,
                   calories=None, detail=None, memo=None, source=None, db_path=None):
    return _with_conn(db_path, lambda c: add_workout(
        c, day, kind, performed_at=performed_at, duration_min=duration_min, distance_km=distance_km,
        calories=calories, detail=detail, memo=memo, source=source))


def record_chat(day, summary, highlights=None, has_sensitive_omitted=False, source=None, db_path=None):
    return _with_conn(db_path, lambda c: upsert_chat(
        c, day, summary, highlights=highlights, has_sensitive_omitted=has_sensitive_omitted,
        source=source))


def day_snapshot(day=None, db_path=None):
    return _with_conn(db_path, lambda c: get_day(c, day))


# ---------------------------------------------------------------- CLI

def _build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="DB 경로 (기본: archive/archive_index.db)")

    parser = argparse.ArgumentParser(
        description="📋 날짜별 로그 · 몸무게 · 운동 · 꼬몽 대화 히스토리 (archive_index.db)")
    parser.add_argument("--db", default=None, help="DB 경로 (기본: archive/archive_index.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="4개 테이블을 만듭니다")

    p = sub.add_parser("show", parents=[common], help="하루치 전체(로그·몸무게·운동·대화) JSON")
    p.add_argument("--day", default=None, help="YYYY-MM-DD (기본: 오늘)")

    p = sub.add_parser("daily-add", parents=[common], help="날짜별 로그 추가")
    p.add_argument("--day", required=True)
    p.add_argument("--content", required=True)
    p.add_argument("--time", dest="logged_at", default=None, help="HH:MM")
    p.add_argument("--category", default=None)
    p.add_argument("--source", default=None)

    p = sub.add_parser("weight-add", parents=[common], help="몸무게 기록 추가")
    p.add_argument("--day", required=True)
    p.add_argument("--kg", dest="weight_kg", required=True, type=float)
    p.add_argument("--body-fat", dest="body_fat_pct", default=None, type=float)
    p.add_argument("--memo", default=None)
    p.add_argument("--time", "--measured-at", dest="measured_at", default=None, help="HH:MM")
    p.add_argument("--source", default=None)

    p = sub.add_parser("weight-trend", parents=[common], help="몸무게 추이 (기본 최근 90일)")
    p.add_argument("--days", default=90, type=int)
    p.add_argument("--until", dest="until_day", default=None, help="기준일 YYYY-MM-DD (기본: 오늘)")

    p = sub.add_parser("workout-add", parents=[common], help="운동 기록 추가")
    p.add_argument("--day", required=True)
    p.add_argument("--kind", required=True)
    p.add_argument("--minutes", dest="duration_min", default=None, type=float)
    p.add_argument("--distance", dest="distance_km", default=None, type=float)
    p.add_argument("--calories", default=None, type=float)
    p.add_argument("--detail", default=None)
    p.add_argument("--memo", default=None)
    p.add_argument("--time", "--performed-at", dest="performed_at", default=None, help="HH:MM")
    p.add_argument("--source", default=None)

    p = sub.add_parser("chat-put", parents=[common], help="꼬몽과의 일별 대화 요약 upsert")
    p.add_argument("--day", default=None)
    p.add_argument("--summary", default=None)
    p.add_argument("--summary-file", default=None, help="요약을 파일에서 읽습니다")
    p.add_argument("--highlight", action="append", default=None, help="주요 항목 (여러 번 가능)")
    p.add_argument("--highlights-json", default=None, help="주요 항목 JSON 배열")
    p.add_argument("--sensitive-omitted", action="store_true", default=None,
                   help="민감한 항목을 빼고 요약했음을 표시")
    p.add_argument("--source", default=None)
    p.add_argument("--stdin-json", action="store_true",
                   help="표준입력 JSON {day, summary, highlights, has_sensitive_omitted, source}")

    p = sub.add_parser("chat-get", parents=[common], help="그 날짜의 대화 히스토리 JSON")
    p.add_argument("--day", required=True)

    for name, label in (("delete-daily", "daily_logs"), ("delete-weight", "weight_logs"),
                        ("delete-workout", "workout_logs")):
        p = sub.add_parser(name, parents=[common], help=f"{label} 한 건 삭제")
        p.add_argument("--id", dest="row_id", required=True, type=int)

    return parser


def _emit(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    db_path = getattr(args, "db", None)
    conn = connect(db_path)
    try:
        cmd = args.command
        if cmd == "init":
            _emit({"success": True, "db": str(Path(db_path) if db_path else default_db_path()),
                   "tables": sorted(t for t in table_names(conn) if t in TABLES)})
        elif cmd == "show":
            _emit(get_day(conn, args.day))
        elif cmd == "daily-add":
            _emit(add_daily(conn, args.day, args.content, logged_at=args.logged_at,
                            category=args.category, source=args.source))
        elif cmd == "weight-add":
            _emit(add_weight(conn, args.day, args.weight_kg, measured_at=args.measured_at,
                             body_fat_pct=args.body_fat_pct, memo=args.memo, source=args.source))
        elif cmd == "weight-trend":
            _emit(weight_trend(conn, days=args.days, until_day=args.until_day))
        elif cmd == "workout-add":
            _emit(add_workout(conn, args.day, args.kind, performed_at=args.performed_at,
                              duration_min=args.duration_min, distance_km=args.distance_km,
                              calories=args.calories, detail=args.detail, memo=args.memo,
                              source=args.source))
        elif cmd == "chat-put":
            data = {}
            if args.stdin_json:
                raw = sys.stdin.read().strip()
                if raw:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("표준입력 JSON 은 객체여야 합니다")
            day = args.day if args.day is not None else data.get("day")
            summary = args.summary
            if summary is None and args.summary_file:
                summary = Path(args.summary_file).read_text(encoding="utf-8")
            if summary is None:
                summary = data.get("summary")
            highlights = data.get("highlights")
            if args.highlights_json is not None:
                highlights = args.highlights_json
            if args.highlight is not None:
                highlights = args.highlight
            omitted = args.sensitive_omitted
            if omitted is None:
                omitted = data.get("has_sensitive_omitted", False)
            source = args.source if args.source is not None else data.get("source")
            _emit(upsert_chat(conn, day, summary, highlights=highlights,
                              has_sensitive_omitted=omitted, source=source))
        elif cmd == "chat-get":
            chat = get_chat(conn, args.day)
            _emit(chat if chat is not None else {"day": valid_day(args.day), "chat": None})
        elif cmd == "delete-daily":
            _emit({"success": delete_daily(conn, args.row_id), "id": args.row_id})
        elif cmd == "delete-weight":
            _emit({"success": delete_weight(conn, args.row_id), "id": args.row_id})
        elif cmd == "delete-workout":
            _emit({"success": delete_workout(conn, args.row_id), "id": args.row_id})
        else:  # pragma: no cover
            parser.print_help()
            return 2
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
