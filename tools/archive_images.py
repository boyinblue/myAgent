#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""기존 아카이브 글의 사진을 내려받아 로컬에 보관합니다 (1회성 백필, 이어하기 가능).

    python tools/archive_images.py --dry-run          # 대상 개수와 예상 사진 수만 확인
    python tools/archive_images.py --limit 20         # 20개 글만 시험
    python tools/archive_images.py                    # 전체 (중단 후 다시 실행하면 이어서 진행)
    python tools/archive_images.py --platform NaverBlog --secret

크롤러와 같은 잠금(.runtime/crawler.lock)을 잡으므로 크롤링 중에는 실행되지 않습니다.
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "content-crawler"))

from image_store import ImageStore, is_content_image  # noqa: E402


def iter_posts(db_path: Path, platform: str = ""):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    query = "SELECT url, platform, media_name, images, file_path FROM posts WHERE file_path IS NOT NULL AND file_path != ''"
    params = []
    if platform:
        query += " AND platform = ?"
        params.append(platform)
    query += " ORDER BY created_at DESC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return rows


def content_image_count(images_json: str) -> int:
    try:
        items = json.loads(images_json or "[]")
    except Exception:
        return 0
    return sum(1 for it in items if is_content_image(it.get("url") if isinstance(it, dict) else it))


def run(archive_dir: Path, args) -> dict:
    db_path = archive_dir / "archive_index.db"
    if not db_path.exists():
        print(f"[i] DB 없음, 건너뜀: {db_path}")
        return {}
    store = ImageStore(str(archive_dir), delay=args.delay)
    rows = iter_posts(db_path, args.platform)
    targets = []
    for row in rows:
        md = row["file_path"]
        if not md or not os.path.exists(md):
            continue
        n = content_image_count(row["images"])
        if n == 0:
            continue
        folder = store.post_dir(row["platform"], row["media_name"], row["url"])
        if not args.refresh and store.has_gallery(md) and (folder / "manifest.json").exists():
            continue
        targets.append((row, n))

    total_images = sum(n for _, n in targets)
    print(f"[*] {archive_dir.name}: 사진을 받을 글 {len(targets)}개, 사진 약 {total_images}장")
    if args.dry_run:
        return {"posts": len(targets), "images": total_images}
    if args.limit:
        targets = targets[: args.limit]

    started = time.time()
    for i, (row, _) in enumerate(targets, start=1):
        try:
            images = json.loads(row["images"] or "[]")
        except Exception:
            images = []
        store.store_for_post(row["file_path"], row["url"], row["platform"], row["media_name"], images)
        if i % 25 == 0 or i == len(targets):
            mb = store.stats["bytes"] / 1024 / 1024
            elapsed = time.time() - started
            print(
                f"[*] {i}/{len(targets)} 글 · 받음 {store.stats['downloaded']} · 기존 {store.stats['cached']}"
                f" · 실패 {store.stats['failed']} · {mb:.0f}MB · {elapsed/60:.1f}분",
                flush=True,
            )
    return store.stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="받지 않고 대상만 확인")
    parser.add_argument("--limit", type=int, default=0, help="처리할 글 수 제한")
    parser.add_argument("--platform", default="", help="NaverBlog | Tistory | Blogger")
    parser.add_argument("--secret", action="store_true", help="archive_secret도 처리")
    parser.add_argument("--refresh", action="store_true", help="이미 사진 목록이 있는 글도 다시 확인")
    parser.add_argument("--delay", type=float, default=0.1, help="사진 사이 대기(초)")
    args = parser.parse_args()

    if not args.dry_run:
        import main as crawler_main  # content-crawler/main.py의 잠금 재사용
        if not crawler_main.acquire_crawl_lock(str(PROJECT_ROOT)):
            return 1

    run(PROJECT_ROOT / "archive", args)
    if args.secret:
        run(PROJECT_ROOT / "archive_secret", args)
    print("[+] 완료. 다시 실행하면 남은 글만 이어서 처리합니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
