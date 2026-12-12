# -*- coding: utf-8 -*-
"""네이버 블로그 글 목록으로 URL 목록 파일을 갱신합니다.

로그인 쿠키(NAVER_COOKIE)로 본인 블로그의 글 목록(PostTitleListAsync)을 읽으면
RSS에 나오지 않는 비공개 글 번호까지 얻을 수 있습니다. 새로 발견한 글은
URL 목록 파일 맨 앞(최신 순)에 추가합니다. 실패하면 파일을 건드리지 않습니다.
"""

import os
import re
import time
from typing import List, Tuple

import requests

LIST_ENDPOINT = "https://blog.naver.com/PostTitleListAsync.naver"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://blog.naver.com/",
}


def fetch_log_numbers(blog_id: str, cookie: str = "", max_pages: int = 300,
                      known: set = None, stop_after_known_pages: int = 2,
                      delay: float = 0.5) -> List[str]:
    """글 번호(logNo)를 최신 순으로 돌려줍니다.

    known에 있는 번호만 나오는 페이지가 stop_after_known_pages번 이어지면 멈춥니다(증분 갱신).
    """
    headers = dict(HEADERS)
    if cookie:
        headers["Cookie"] = cookie
    known = known or set()
    found: List[str] = []
    seen = set()
    known_streak = 0

    for page in range(1, max_pages + 1):
        params = {
            "blogId": blog_id,
            "viewdate": "",
            "currentPage": page,
            "categoryNo": 0,
            "parentCategoryNo": 0,
            "countPerPage": 30,
        }
        resp = requests.get(LIST_ENDPOINT, params=params, headers=headers, timeout=15)
        resp.raise_for_status()
        numbers = re.findall(r'"logNo"\s*:\s*"?(\d+)"?', resp.text)
        new_on_page = [n for n in numbers if n not in seen]
        if not new_on_page:
            break  # 마지막 페이지를 지나면 같은 목록이 반복되거나 비어 있음
        for n in new_on_page:
            seen.add(n)
            found.append(n)
        if all(n in known for n in new_on_page):
            known_streak += 1
            if known_streak >= stop_after_known_pages:
                break
        else:
            known_streak = 0
        time.sleep(delay)
    return found


def refresh_url_list(path: str, blog_id: str, cookie: str = "") -> Tuple[int, int]:
    """URL 목록 파일에 새 글을 추가합니다. (추가 개수, 전체 개수)"""
    existing: List[str] = []
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            existing = [line.strip() for line in f if line.strip()]
    known = {u.rstrip("/").rsplit("/", 1)[-1] for u in existing}

    numbers = fetch_log_numbers(blog_id, cookie=cookie, known=known)
    new_urls = [f"https://blog.naver.com/{blog_id}/{n}" for n in numbers if n not in known]
    if not new_urls:
        return 0, len(existing)

    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write("\n".join(new_urls + existing) + "\n")
    os.replace(tmp_path, path)
    return len(new_urls), len(new_urls) + len(existing)
