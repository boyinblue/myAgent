#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📝 날짜별 기록(day_notes) 작성자 구분 + 이력(day_note_history) 초기 백필

운영 archive_index.db 에서 한 번 돌리는 도구입니다 (여러 번 돌려도 안전합니다).

1) day_notes.author 컬럼 추가 (없으면) — 'user' | 'ai'
   - updated_at 이 AI 정리 시간대(기본 2026-12-15 08:53:00 ~ 09:05:00) 안이면 'ai', 나머지는 'user'
2) day_note_history 테이블·인덱스 생성 (없으면)
   - 이력이 아직 없는 날짜마다 초기 'created' 스냅샷 1행
     (author = 그 날짜의 day_notes.author, new_note = 지금 note, created_at = updated_at)

사용법
  python3 tools/day_notes_backfill.py --db archive/archive_index.db
  python3 tools/day_notes_backfill.py --db archive/archive_index.db --dry-run
"""

import argparse
import json
import sqlite3
import sys

AI_FROM_DEFAULT = "2026-12-15T08:53:00"
AI_TO_DEFAULT = "2026-12-15T09:05:00"

DAY_NOTE_HISTORY_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS day_note_history ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "  date TEXT NOT NULL, "
    "  author TEXT NOT NULL, "
    "  action TEXT NOT NULL, "
    "  old_note TEXT, "
    "  new_note TEXT, "
    "  created_at TEXT NOT NULL)"
)
DAY_NOTE_HISTORY_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_day_note_history_date ON day_note_history(date, id DESC)"
)


def ensure_schema(conn):
    """day_notes.author 컬럼과 day_note_history 테이블·인덱스를 만듭니다."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS day_notes "
        "(date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT, "
        "author TEXT NOT NULL DEFAULT 'user')"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(day_notes)")}
    if "author" not in cols:
        conn.execute("ALTER TABLE day_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'user'")
    conn.execute(DAY_NOTE_HISTORY_SCHEMA)
    conn.execute(DAY_NOTE_HISTORY_INDEX)
    conn.commit()


def backfill(conn, ai_from=AI_FROM_DEFAULT, ai_to=AI_TO_DEFAULT, dry_run=False):
    """작성자 구분과 초기 이력 스냅샷을 채웁니다. 돌려줌: 통계 dict."""
    ensure_schema(conn)
    conn.execute("SAVEPOINT day_notes_backfill")
    try:
        rows = conn.execute(
            "SELECT date, note, updated_at, author FROM day_notes ORDER BY date").fetchall()
        ai_dates = {r[0] for r in rows if ai_from <= str(r[2] or "") <= ai_to}
        author_changed = 0
        for date, _note, _updated_at, author in rows:
            want = "ai" if date in ai_dates else "user"
            if (author or "") != want:
                conn.execute("UPDATE day_notes SET author = ? WHERE date = ?", (want, date))
                author_changed += 1
        existing = {r[0] for r in conn.execute("SELECT DISTINCT date FROM day_note_history")}
        history_added = 0
        for date, note, updated_at, _author in rows:
            if date in existing:
                continue
            want = "ai" if date in ai_dates else "user"
            conn.execute(
                "INSERT INTO day_note_history (date, author, action, old_note, new_note, created_at) "
                "VALUES (?, ?, 'created', NULL, ?, ?)",
                (date, want, note, str(updated_at or "")))
            history_added += 1
        stats = {
            "dry_run": bool(dry_run),
            "total": len(rows),
            "author_ai": len(ai_dates),
            "author_user": len(rows) - len(ai_dates),
            "author_changed": author_changed,
            "history_added": history_added,
            "history_skipped_existing": len(rows) - history_added,
        }
        if dry_run:
            conn.execute("ROLLBACK TO day_notes_backfill")
            conn.execute("RELEASE day_notes_backfill")
        else:
            conn.execute("RELEASE day_notes_backfill")
            conn.commit()
        return stats
    except Exception:
        try:
            conn.execute("ROLLBACK TO day_notes_backfill")
            conn.execute("RELEASE day_notes_backfill")
        except sqlite3.Error:
            pass
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description="day_notes 작성자 구분 + day_note_history 초기 백필")
    ap.add_argument("--db", required=True, help="archive_index.db 경로")
    ap.add_argument("--ai-from", default=AI_FROM_DEFAULT, help="AI 정리 시간대 시작 (updated_at 포함)")
    ap.add_argument("--ai-to", default=AI_TO_DEFAULT, help="AI 정리 시간대 끝 (updated_at 포함)")
    ap.add_argument("--dry-run", action="store_true", help="변경 없이 결과만 확인")
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
        stats = backfill(conn, ai_from=args.ai_from, ai_to=args.ai_to, dry_run=args.dry_run)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        if not args.dry_run:
            print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
