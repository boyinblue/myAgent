#!/usr/bin/env python3
"""이미 아카이브된 네이버 블로그 글의 태그·발행 시각을 보정합니다.

- 태그: 태그가 비어 있는 글마다 네이버 태그 API(BlogTagListInfo)로 태그를 받아
  DB posts.tags 와 md frontmatter 의 tags 에 넣습니다. (기존 태그는 유지하고 합칩니다)
- 발행 시각: "N분 전" 같은 상대 시간으로 저장된 글(소수점 6자리 시각)은
  글 페이지의 addDate(정확한 발행 시각)로 DB published_date/created_at 과 md created_at 을 고칩니다.

사용법:
    python tools/naver_backfill_meta.py                 # archive/
    python tools/naver_backfill_meta.py --secret        # archive_secret/ 도 함께
    python tools/naver_backfill_meta.py --limit 20 --dry-run
"""

import argparse
import json
import random
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KST = timezone(timedelta(hours=9))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}
URL_RE = re.compile(r"https://blog\.naver\.com/([\w-]+)/(\d+)$")
# datetime.now() 기반 상대 시간은 마이크로초 6자리, addDate(ms)는 .xxx000 입니다.
RELATIVE_DATE_RE = re.compile(r"T\d{2}:\d{2}:\d{2}\.(?!\d{3}000)\d{6}")


def fetch_tags(session, blog_id, log_no):
    resp = session.get(
        "https://blog.naver.com/BlogTagListInfo.naver",
        params={"blogId": blog_id, "logNoList": log_no, "logType": "mylog"},
        timeout=10,
    )
    resp.raise_for_status()
    data = json.loads(resp.text)
    for item in data.get("taglist", []):
        if str(item.get("logno")) == str(log_no):
            text = urllib.parse.unquote(item.get("tagName") or "")
            return [t.strip() for t in text.split(",") if t.strip()]
    return []


def fetch_add_date(session, blog_id, log_no):
    resp = session.get(
        "https://m.blog.naver.com/PostView.naver",
        params={"blogId": blog_id, "logNo": log_no},
        timeout=10,
    )
    resp.raise_for_status()
    m = re.search(r'addDate="(\d{10,16})"', resp.text)
    if not m:
        return ""
    return datetime.fromtimestamp(int(m.group(1)) / 1000, KST).isoformat()


def update_md(file_path, tags=None, created_at=None):
    """md frontmatter 의 tags 목록 / created_at 값만 바꿉니다."""
    if not file_path:
        return False
    path = Path(file_path)
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return False
    end = text.find("\n---\n", 4)
    if end == -1:
        return False
    lines = text[4:end].split("\n")
    out = []
    i = 0
    changed = False
    while i < len(lines):
        line = lines[i]
        if tags is not None and line.startswith("tags:"):
            existing = []
            i += 1
            while i < len(lines) and lines[i].startswith("  - "):
                existing.append(lines[i][4:].strip().strip('"'))
                i += 1
            merged = existing + [t for t in tags if t not in existing]
            out.append("tags:")
            out.extend(f'  - "{t}"' for t in merged)
            changed = changed or merged != existing
            continue
        if created_at and line.startswith("created_at:"):
            new_line = f'created_at: "{created_at}"'
            changed = changed or new_line != line
            line = new_line
        out.append(line)
        i += 1
    if changed:
        path.write_text("---\n" + "\n".join(out) + text[end:], encoding="utf-8")
    return changed


def merge_tags(tags_raw, new_tags):
    try:
        existing = json.loads(tags_raw) if tags_raw else []
        if not isinstance(existing, list):
            existing = [str(existing)]
    except ValueError:
        existing = [tags_raw]
    return existing + [t for t in new_tags if t not in existing]


def process(db_path, limit, dry_run, delay):
    if not db_path.exists():
        print(f"[!] DB 없음: {db_path}")
        return
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, url, tags, published_date, created_at, file_path FROM posts "
        "WHERE platform = 'NaverBlog' ORDER BY id"
    ).fetchall()

    def has_real_tags(raw):
        try:
            tags = json.loads(raw) if raw else []
        except ValueError:
            return True
        return any(not str(t).startswith("__") and str(t) != "private" for t in tags)

    todo = []
    for r in rows:
        need_tags = not has_real_tags(r["tags"])
        need_date = bool(RELATIVE_DATE_RE.search(r["published_date"] or "") or RELATIVE_DATE_RE.search(r["created_at"] or ""))
        if (need_tags or need_date) and URL_RE.match(r["url"] or ""):
            todo.append((r, need_tags, need_date))
    if limit:
        todo = todo[:limit]
    print(f"[*] {db_path}: 대상 {len(todo)}개 (태그 {sum(t[1] for t in todo)}, 날짜 {sum(t[2] for t in todo)})")

    session = requests.Session()
    session.headers.update(HEADERS)
    tagged = dated = errors = consecutive_errors = 0
    for n, (r, need_tags, need_date) in enumerate(todo, 1):
        blog_id, log_no = URL_RE.match(r["url"]).groups()
        try:
            new_tags = fetch_tags(session, blog_id, log_no) if need_tags else []
            if need_date:
                time.sleep(delay)
            new_date = fetch_add_date(session, blog_id, log_no) if need_date else ""
            consecutive_errors = 0
        except (requests.RequestException, ValueError) as exc:
            errors += 1
            consecutive_errors += 1
            print(f"[!] {r['url']}: {exc}")
            if consecutive_errors >= 5:
                print("[!] 연속 5회 실패 — 중단합니다. 잠시 후 다시 실행하세요.")
                break
            time.sleep(delay * 4)
            continue

        if new_tags:
            merged = merge_tags(r["tags"], new_tags)
            if not dry_run:
                conn.execute("UPDATE posts SET tags = ? WHERE id = ?", (json.dumps(merged, ensure_ascii=False), r["id"]))
                update_md(r["file_path"], tags=new_tags)
            tagged += 1
            print(f"  [태그] {r['url']} → {', '.join(new_tags)}")
        if new_date:
            if not dry_run:
                conn.execute("UPDATE posts SET published_date = ?, created_at = ? WHERE id = ?", (new_date, new_date, r["id"]))
                update_md(r["file_path"], created_at=new_date)
            dated += 1
            print(f"  [날짜] {r['url']}: {r['published_date']} → {new_date}")

        if not dry_run and n % 50 == 0:
            conn.commit()
            print(f"[*] 진행 {n}/{len(todo)} (태그 {tagged}, 날짜 {dated}, 오류 {errors})")
        time.sleep(delay + random.uniform(0, delay / 2))

    if not dry_run:
        conn.commit()
    conn.close()
    print(f"[+] 완료: 태그 보정 {tagged}개, 날짜 보정 {dated}개, 오류 {errors}개{' (dry-run)' if dry_run else ''}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--secret", action="store_true", help="archive_secret도 처리")
    parser.add_argument("--limit", type=int, default=0, help="처리할 최대 글 수 (테스트용)")
    parser.add_argument("--dry-run", action="store_true", help="조회만 하고 저장하지 않음")
    parser.add_argument("--delay", type=float, default=0.6, help="요청 간 대기(초)")
    args = parser.parse_args()

    process(PROJECT_ROOT / "archive" / "archive_index.db", args.limit, args.dry_run, args.delay)
    if args.secret:
        process(PROJECT_ROOT / "archive_secret" / "archive_index.db", args.limit, args.dry_run, args.delay)


if __name__ == "__main__":
    sys.exit(main())
