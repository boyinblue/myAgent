#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""아카이브 md 본문으로 본문 검색 색인(post_bodies)을 다시 만듭니다.

    python tools/archive_search_index.py            # archive/ 전체
    python tools/archive_search_index.py --secret   # archive_secret/ 도 함께
    python tools/archive_search_index.py --query "자전거 사고"   # 색인 후 바로 검색해 보기

새로 아카이브되는 글은 크롤러가 자동으로 색인하므로, 이 도구는 처음 한 번이면 충분합니다.
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "content-crawler"))

from archive_manager import ArchiveManager  # noqa: E402
from image_store import GALLERY_START  # noqa: E402


def md_body(path: str) -> str:
    body = ArchiveManager._read_markdown_body(path)
    cut = body.find(GALLERY_START)
    return body[:cut].rstrip() if cut != -1 else body


def rebuild(archive_dir: Path) -> int:
    db_path = archive_dir / "archive_index.db"
    if not db_path.exists():
        print(f"[i] DB 없음, 건너뜀: {db_path}")
        return 0
    mgr = ArchiveManager(str(archive_dir), db_path=str(db_path))
    rows = mgr.cur.execute(
        "SELECT url, file_path FROM posts WHERE file_path IS NOT NULL AND file_path != ''"
    ).fetchall()
    count = 0
    for row in rows:
        path = row["file_path"]
        if not path or not os.path.exists(path):
            continue
        mgr.cur.execute(
            "INSERT INTO post_bodies (url, body, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(url) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at",
            (row["url"], md_body(path)),
        )
        count += 1
    mgr.conn.commit()
    print(f"[+] {archive_dir.name}: 본문 {count}개 색인")
    return count


def search(archive_dir: Path, query: str) -> None:
    mgr = ArchiveManager(str(archive_dir), db_path=str(archive_dir / "archive_index.db"))
    urls = mgr.search_urls_by_body(query, limit=50)
    print(f"[*] '{query}' 본문 검색 결과 {len(urls)}건")
    for url in urls:
        row = mgr.cur.execute("SELECT title, created_at FROM posts WHERE url = ?", (url,)).fetchone()
        title = row["title"] if row else ""
        date = (row["created_at"] or "")[:10] if row else ""
        print(f"  {date}  {title}  {url}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--secret", action="store_true", help="archive_secret도 색인")
    parser.add_argument("--query", default="", help="색인 후 본문 검색 시험")
    args = parser.parse_args()

    rebuild(PROJECT_ROOT / "archive")
    if args.secret:
        rebuild(PROJECT_ROOT / "archive_secret")
    if args.query:
        search(PROJECT_ROOT / "archive", args.query)
        if args.secret:
            search(PROJECT_ROOT / "archive_secret", args.query)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
