# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""GitHub Pages 정적 사이트 크롤러"""

import requests
from bs4 import BeautifulSoup
from typing import List, Dict, Optional
from datetime import datetime
import time
import re
from urllib.parse import urlparse
import archive_manager


class GitHubPagesCrawler:
    """GitHub Pages와 유사한 정적 사이트의 블로그 포스트를 크롤링합니다."""

    def __init__(self, blog_url: str, request_interval: float = 1.0, archive_mgr=None, crawler_version: str = ""):
        """
        Args:
            blog_url: 블로그 기본 주소 (예: https://boyinblue.github.io)
            request_interval: 요청 간격 (초)
            archive_mgr: 아카이브 관리자 인스턴스
        """
        self.blog_url = blog_url.rstrip("/")
        self.request_interval = request_interval
        self.archive_mgr = archive_mgr
        self.crawler_version = crawler_version
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }

    def _extract_date_from_url(self, url: str) -> Optional[str]:
        """URL에서 날짜 패턴을 추출합니다 (YYYY-MM-DD 형식)."""
        match = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", url)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        return None

    def _is_probable_post_url(self, url: str) -> bool:
        """카테고리/정적/앵커 페이지를 제외하고 포스트 URL만 선별합니다."""
        try:
            parsed = urlparse(url)
        except Exception:
            return False

        path = (parsed.path or "").strip()
        fragment = (parsed.fragment or "").strip()

        # 앵커 링크/루트/메일 링크 제외
        if fragment:
            return False
        if not path or path == "/":
            return False
        if "mailto:" in url:
            return False

        lowered = path.lower()

        # 정적 리소스/카테고리/태그/소개성 페이지 제외
        blocked_prefixes = (
            "/about",
            "/link",
            "/memo",
            "/writing",
            "/category",
            "/categories",
            "/tag",
            "/tags",
            "/archive",
            "/assets",
            "/_pages",
        )
        if lowered.startswith(blocked_prefixes):
            return False

        blocked_exact = {"/posts", "/posts.html", "/raw.html"}
        if lowered in blocked_exact:
            return False

        if re.search(r"\.(css|js|json|png|jpe?g|gif|svg|ico|webp|xml|txt)$", lowered):
            return False

        # 날짜가 들어간 URL은 포스트로 간주
        if self._extract_date_from_url(url):
            return True

        # /_posts/는 포스트 소스 경로
        if "/_posts/" in lowered:
            return True

        # 숫자 slug 기반 분류(/004_python 등)는 카테고리 가능성이 높아 제외
        return False

    def crawl_index_page(self, index_url: Optional[str] = None) -> List[Dict]:
        """
        블로그 인덱스 페이지를 파싱하여 포스트 링크를 찾습니다.

        Args:
            index_url: 인덱스 페이지 URL (기본: /blog, /posts, 또는 루트)

        Returns:
            포스트 메타데이터 리스트
        """
        posts: List[Dict] = []

        # 가능한 인덱스 페이지 경로
        if not index_url:
            possible_paths = ["", "/blog", "/posts", "/archive"]
        else:
            possible_paths = [index_url]

        for path in possible_paths:
            url = f"{self.blog_url}{path}" if path else self.blog_url
            try:
                print(f"[*] {url}에서 포스트 링크 탐색 중...")
                resp = requests.get(url, headers=self.headers, timeout=10)
                resp.raise_for_status()
                soup = BeautifulSoup(resp.text, "html.parser")

                # 모든 링크 추출
                for link in soup.find_all("a", href=True):
                    href = link["href"]

                    # 상대 URL을 절대 URL로 변환
                    if href.startswith("/"):
                        href = f"{self.blog_url}{href}"
                    elif not href.startswith("http"):
                        href = f"{self.blog_url}/{href}"

                    # 외부 링크 제외
                    if not href.startswith(self.blog_url):
                        continue

                    # 포스트가 아닌 페이지(카테고리/정적 페이지)는 아카이브에서 제외
                    if not self._is_probable_post_url(href):
                        continue

                    if self.archive_mgr and self.crawler_version and self.archive_mgr.should_skip_crawl(href, self.crawler_version):
                        continue

                    title = link.get_text(strip=True)
                    if not title:
                        continue

                    # 날짜 추출
                    published = self._extract_date_from_url(href)

                    posts.append({
                        "title": title,
                        "published": published or "",
                        "link": href,
                        "summary": "",
                    })

                print(f"[i] {len(posts)}개 링크를 찾았습니다.")
                time.sleep(self.request_interval)
                break  # 첫 번째 성공한 경로에서 중단

            except Exception as e:
                print(f"[!] {url} 크롤 실패: {e}")
                continue

        # 중복 제거
        unique_posts = {p["link"]: p for p in posts}.values()
        return list(unique_posts)

    def _sitemap_urls(self) -> List[str]:
        """sitemap.xml에서 포스트 URL을 모읍니다 (Jekyll jekyll-sitemap)."""
        try:
            resp = requests.get(f"{self.blog_url}/sitemap.xml", headers=self.headers, timeout=15)
            resp.raise_for_status()
        except Exception as e:
            print(f"[i] sitemap.xml 없음/실패: {e}")
            return []
        urls = []
        for loc in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", resp.text):
            loc = loc.strip()
            if ".." in loc or not loc.startswith(self.blog_url):
                continue
            if self._is_probable_post_url(loc) and loc not in urls:
                urls.append(loc)
        print(f"[i] sitemap에서 포스트 {len(urls)}개 발견")
        return urls

    @staticmethod
    def _is_decorative_image(src: str) -> bool:
        """아이콘·방문자 배지·사이트 로고처럼 글 내용과 무관한 이미지인지."""
        parsed = urlparse(src)
        host = (parsed.netloc or "").lower()
        path = (parsed.path or "").lower()
        name = path.rsplit("/", 1)[-1]
        if host in ("hits.sh", "hits.seeyoufarm.com", "img.shields.io", "badgen.net"):
            return True
        if path.endswith(".svg") or "/icon/" in path or "/icons/" in path:
            return True
        if name.startswith(("logo.", "favicon")):
            return True
        return False

    def parse_post(self, url: str) -> Optional[Dict]:
        """포스트 페이지에서 제목, 본문, 사진을 읽습니다."""
        from crawlers.blogger import BloggerCrawler

        try:
            resp = requests.get(url, headers=self.headers, timeout=15)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
        except Exception as e:
            print(f"[!] 페이지 가져오기 실패 ({url}): {e}")
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        og_tag = soup.find("meta", attrs={"property": "og:image"})
        og_image = (og_tag.get("content") or "").strip() if og_tag else ""

        # 제목·날짜는 post-header 안에 있을 수 있어 헤더를 지우기 전에 읽습니다.
        title_tag = soup.select_one("h1.post-title, article h1, section.inner h1, h1") or soup.title
        title = title_tag.get_text(strip=True) if title_tag else ""
        published = self._extract_date_from_url(url) or ""
        time_tag = soup.find("time")
        if time_tag and time_tag.get("datetime"):
            published = time_tag["datetime"].strip()

        # 헤더(메뉴 아이콘·방문자 배지), 사이드 글 목록(다른 글 썸네일)은 본문이 아닙니다.
        for tag in soup.select(
            "nav, header, #header_wrap, aside, footer, script, style, .pagination, .related"
        ):
            tag.decompose()

        container = None
        for selector in (
            "article .post-content", ".post-content", "article", ".post",
            "section.inner", "main", "#main_content", "#content", ".content",
        ):
            container = soup.select_one(selector)
            if container and container.get_text(strip=True):
                break
        if container is None:
            container = soup.body or soup

        def absolutize(src: str) -> str:
            src = (src or "").strip()
            if not src or src.startswith("data:"):
                return ""
            if src.startswith("//"):
                return "https:" + src
            if src.startswith("/"):
                return f"{self.blog_url}{src}"
            if not src.startswith("http"):
                return url.rsplit("/", 1)[0] + "/" + src
            return src

        # 본문 <img>는 절대 주소로 바꾸고, 배지·아이콘·로고는 HTML에서도 뺍니다
        # (archive 단계가 html에서 이미지를 다시 뽑아 합치기 때문).
        images = []
        seen = set()

        def add_image(src: str):
            if src and src not in seen and not self._is_decorative_image(src):
                seen.add(src)
                images.append({"url": src})

        # og:image는 글쓴이가 고른 대표 사진이라 맨 앞에 둡니다 (사진 없는 글은 logo라 걸러짐).
        add_image(absolutize(og_image))
        for img in container.find_all("img"):
            src = absolutize(img.get("src") or img.get("data-src"))
            if (
                not src
                or (img.get("alt") or "").strip().lower() == "hits"
                or self._is_decorative_image(src)
            ):
                img.decompose()
                continue
            img["src"] = src
            add_image(src)

        content_html = str(container)
        content_text = BloggerCrawler.html_to_text(content_html)

        return {
            "title": title or url.rsplit("/", 1)[-1],
            "link": url,
            "published": published,
            "summary": content_text[:200],
            "content": content_text,
            "html": content_html,
            "images": images,
            "tags": [],
        }

    def crawl(
        self,
        max_posts: int = None,
        index_url: Optional[str] = None,
    ) -> List[Dict]:
        """sitemap(없으면 인덱스 페이지)에서 포스트를 찾고 본문까지 읽습니다."""
        print(f"[*] GitHub Pages 크롤러 시작 ({self.blog_url})")

        urls = self._sitemap_urls()
        if not urls:
            urls = [p["link"] for p in self.crawl_index_page(index_url)]

        pending = []
        for url in urls:
            if (
                self.archive_mgr
                and self.crawler_version
                and self.archive_mgr.should_skip_crawl(url, self.crawler_version)
                and not self.archive_mgr.needs_body_refresh(url)
            ):
                continue
            pending.append(url)
        if max_posts:
            pending = pending[:max_posts]

        posts: List[Dict] = []
        for url in pending:
            post = self.parse_post(url)
            if post:
                posts.append(post)
            time.sleep(self.request_interval)

        print(f"[+] 총 {len(posts)}개 포스트 크롤링 완료")
        return posts
