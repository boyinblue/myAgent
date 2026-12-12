# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""Google Blogger(blogspot) 크롤러

Blogger 공개 JSON 피드(feeds/posts/default?alt=json)를 페이지 단위로 읽어
본문 HTML 전체를 포함한 포스트 목록을 만듭니다.
"""

import time
from typing import Dict, List, Optional
from urllib.parse import urlparse

import requests

FEED_PAGE_SIZE = 150  # Blogger 피드의 max-results 상한


class BloggerCrawler:
    """Blogger 블로그 크롤러"""

    def __init__(
        self,
        blog_url: str,
        request_interval: float = 1.0,
        archive_mgr=None,
        crawler_version: str = "",
    ):
        self.blog_url = (blog_url or "").rstrip("/")
        self.request_interval = request_interval
        self.archive_mgr = archive_mgr
        self.crawler_version = crawler_version
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }

    @property
    def blog_name(self) -> str:
        host = urlparse(self.blog_url).netloc
        return host.split(".")[0] if host else "unknown"

    @staticmethod
    def _text(node) -> str:
        if isinstance(node, dict):
            return str(node.get("$t", ""))
        return str(node or "")

    def _fetch_page(self, start_index: int, page_size: int) -> Optional[Dict]:
        url = f"{self.blog_url}/feeds/posts/default"
        params = {
            "alt": "json",
            "start-index": start_index,
            "max-results": page_size,
        }
        try:
            resp = requests.get(url, params=params, headers=self.headers, timeout=20)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            print(f"[!] Blogger 피드 가져오기 실패 ({url}, start={start_index}): {e}")
            return None

    @staticmethod
    def html_to_text(html: str) -> str:
        """본문 HTML을 줄바꿈이 보존된 텍스트로 변환합니다 (인라인 태그는 붙여 씀)."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html or "", "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        for br in soup.find_all("br"):
            br.replace_with("\n")
        block_tags = ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "table"]
        for tag in soup.find_all(block_tags):
            tag.insert_after("\n")
        lines = [line.strip() for line in soup.get_text("").splitlines()]
        return "\n".join(line for line in lines if line)

    def _entry_to_post(self, entry: Dict) -> Optional[Dict]:

        link = ""
        for item in entry.get("link", []) or []:
            if item.get("rel") == "alternate" and item.get("href"):
                link = item["href"].strip()
                break
        if not link:
            return None

        title = self._text(entry.get("title")).strip() or "제목 없음"
        published = self._text(entry.get("published")).strip()
        content_html = self._text(entry.get("content")) or self._text(entry.get("summary"))

        content_text = self.html_to_text(content_html)

        tags = [
            str(cat.get("term", "")).strip()
            for cat in entry.get("category", []) or []
            if str(cat.get("term", "")).strip()
        ]

        # 본문의 모든 사진 (대표 썸네일만이 아니라). 같은 사진의 다른 크기는 ImageStore가 하나로 묶습니다.
        from bs4 import BeautifulSoup

        images: List[Dict] = []
        seen_src = set()
        for img in BeautifulSoup(content_html or "", "html.parser").find_all("img"):
            src = (img.get("src") or "").strip()
            parent = img.find_parent("a")
            if parent is not None and parent.get("href", "").startswith("http") and \
                    any(host in parent["href"] for host in ("googleusercontent.com", "bp.blogspot.com")):
                src = parent["href"].strip()  # 링크된 큰 사진을 우선
            if src.startswith("//"):
                src = "https:" + src
            if src.startswith("http") and src not in seen_src:
                seen_src.add(src)
                images.append({"url": src})
        thumb = entry.get("media$thumbnail") or {}
        if not images and isinstance(thumb, dict) and thumb.get("url"):
            images.append({"url": thumb["url"]})

        summary = content_text[:200]
        return {
            "title": title,
            "link": link,
            "published": published,
            "summary": summary,
            "content": content_text,
            "html": content_html,
            "images": images,
            "tags": tags,
            "platform": "Blogger",
            "media_name": self.blog_name,
        }

    def crawl(self, max_posts: int = None) -> List[Dict]:
        """피드 전체를 순회하며 포스트(본문 포함)를 수집합니다."""
        if not self.blog_url:
            return []

        print(f"[*] Blogger 피드 크롤링 시작: {self.blog_url}")
        posts: List[Dict] = []
        start_index = 1

        while True:
            page_size = FEED_PAGE_SIZE
            if max_posts:
                remaining = max_posts - len(posts)
                if remaining <= 0:
                    break
                page_size = min(page_size, remaining)

            data = self._fetch_page(start_index, page_size)
            if not data:
                break

            entries = (data.get("feed") or {}).get("entry") or []
            if not entries:
                break

            for entry in entries:
                post = self._entry_to_post(entry)
                if not post:
                    continue
                if (
                    self.archive_mgr
                    and self.crawler_version
                    and self.archive_mgr.should_skip_crawl(post["link"], self.crawler_version)
                    and not self.archive_mgr.needs_body_refresh(post["link"])
                ):
                    continue
                posts.append(post)

            if len(entries) < page_size:
                break
            start_index += len(entries)
            time.sleep(max(0.0, self.request_interval))

        print(f"[+] Blogger 포스트 {len(posts)}개 수집 ({self.blog_name})")
        return posts
