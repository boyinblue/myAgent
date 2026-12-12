# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""네이버 블로그 크롤러

RSS 피드 및 포스트 본문을 크롤링합니다.
"""

import os
import feedparser
import requests
import urllib.request
import urllib.parse
import json
import re
from typing import Dict, Optional, List
from datetime import datetime, timezone, timedelta
import time
import random
from collections import deque
from urllib.parse import urlparse, parse_qs, urljoin, urlunparse
from urllib import robotparser

try:
    from crawlers.google_api import search_naver_blog_posts
except Exception:
    search_naver_blog_posts = None


# 본문에 섞여 들어오는 네이버 화면 문구
_NAVER_UI_LINES = {
    "이웃추가", "본문 기타 기능", "이 블로그의 체크인", "이 장소의 다른 글",
    "공감한 사람 보러가기", "URL 복사", "번역보기", "신고하기", "공유하기",
}


def clean_naver_text(text: str) -> str:
    """네이버 본문 텍스트에서 화면 문구(헤더 블록, 지도 위젯 문구 등)를 걷어냅니다."""
    lines = [line.strip() for line in (text or "").splitlines()]
    # 옛 에디터 글: 맨 앞 '카테고리/제목/작성자/날짜/이웃추가/본문 기타 기능' 헤더 블록 제거
    head = lines[:12]
    if "본문 기타 기능" in head:
        lines = lines[head.index("본문 기타 기능") + 1:]
    cleaned = []
    for line in lines:
        if line in _NAVER_UI_LINES:
            continue
        if line.replace("\u200b", "").strip() == "":
            # 빈 줄/폭 없는 공백만 있는 줄은 한 번만 남김
            if cleaned and cleaned[-1] == "":
                continue
            cleaned.append("")
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


# 로그인 쿠키로 요청해도 본문이 없던 글(삭제/권한 없음)에 남기는 표시
LOCKED_COMMENT = "[system] 로그인 쿠키로도 본문 접근 불가(삭제되었거나 권한 없음)"


class NaverBlogCrawler:
    """네이버 블로그 크롤러"""

    def __init__(
        self,
        blog_id: str,
        rss_url: str = None,
        request_interval: float = 1.0,
        archive_mgr=None,
        crawler_version: str = "",
        request_interval_min: float = None,
        request_interval_max: float = None,
    ):
        """
        Args:
            blog_id: 블로그 ID (예: boyinblue)
            rss_url: RSS 피드 URL을 직접 지정하면 기본 형식을 무시합니다.
            request_interval: 요청 간격 (초)
            archive_mgr: 아카이브 관리자 인스턴스
        """
        self.blog_id = blog_id
        self.archive_mgr = archive_mgr
        self.crawler_version = crawler_version
        # Naver RSS URL. 변경될 수 있으므로 옵션 허용.
        if rss_url:
            self.rss_url = rss_url
        else:
            self.rss_url = f"https://rss.blog.naver.com/{blog_id}.xml"
        self.request_interval = request_interval
        self.request_interval_min = request_interval if request_interval_min is None else request_interval_min
        self.request_interval_max = request_interval if request_interval_max is None else request_interval_max
        if self.request_interval_min > self.request_interval_max:
            self.request_interval_min, self.request_interval_max = self.request_interval_max, self.request_interval_min
        self._robots_cache = {}
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        # 로그인 쿠키는 익명 접근으로 본문을 볼 수 없는 글(비공개/이웃공개)에만 사용합니다.
        # 쿠키로만 본문이 보이는 글은 secret archive 대상으로 분류됩니다.
        self.naver_cookie = os.getenv("NAVER_COOKIE", "").strip()
        self.auth_headers = dict(self.headers)
        if self.naver_cookie:
            self.auth_headers["Cookie"] = self.naver_cookie

    @staticmethod
    def _has_post_body(html_text: str) -> bool:
        """모바일 포스트 HTML에 본문 컨테이너가 있는지 확인합니다."""
        if not html_text:
            return False
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_text, "html.parser")
        container = soup.select_one("div.se-main-container") or soup.select_one("div.post_ct")
        return bool(container and container.get_text(strip=True))

    def _sleep_with_jitter(self):
        delay = random.uniform(self.request_interval_min, self.request_interval_max)
        time.sleep(max(0.0, delay))

    def _normalize_naver_post_url(self, url: str) -> str:
        if not url:
            return ""
        normalized_url = url.strip()

        try:
            parsed = urlparse(normalized_url)
            normalized_url = urlunparse((
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                "",
            ))
        except Exception:
            pass

        if "blog.naver.com/PostView.naver" in normalized_url:
            parsed = urlparse(normalized_url)
            params = parse_qs(parsed.query)
            blog_id = (params.get("blogId") or [""])[0]
            log_no = (params.get("logNo") or [""])[0]
            if blog_id and log_no:
                return f"https://m.blog.naver.com/{blog_id}/{log_no}"

        parsed = urlparse(normalized_url)
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""

        if host == "blog.naver.com":
            path_parts = [p for p in path.split("/") if p]
            if len(path_parts) >= 2 and path_parts[1].isdigit():
                return f"https://m.blog.naver.com/{path_parts[0]}/{path_parts[1]}"

        if host == "m.blog.naver.com":
            path_parts = [p for p in path.split("/") if p]
            if len(path_parts) >= 2 and path_parts[1].isdigit():
                return f"https://m.blog.naver.com/{path_parts[0]}/{path_parts[1]}"

        return normalized_url

    def _is_internal_blog_url(self, url: str) -> bool:
        if not url:
            return False
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        if host not in {"blog.naver.com", "m.blog.naver.com"}:
            return False

        path_parts = [p for p in parsed.path.split("/") if p]
        if len(path_parts) < 2:
            return False

        first = path_parts[0].lower()
        second = path_parts[1] if len(path_parts) >= 2 else ""

        if parsed.path.lower().startswith("/postview.naver"):
            params = parse_qs(parsed.query)
            blog_id = (params.get("blogId") or [""])[0].lower()
            log_no = (params.get("logNo") or [""])[0]
            return blog_id == self.blog_id.lower() and log_no.isdigit()

        return first == self.blog_id.lower() and second.isdigit()

    def _can_fetch_with_robots(self, target_url: str, respect_robots: bool = True) -> bool:
        if not respect_robots:
            return True

        parsed = urlparse(target_url)
        host = parsed.netloc.lower()
        if not host:
            return False

        rp = self._robots_cache.get(host)
        if rp is None:
            robots_url = f"{parsed.scheme or 'https'}://{host}/robots.txt"
            rp = robotparser.RobotFileParser()
            rp.set_url(robots_url)
            try:
                rp.read()
            except Exception:
                return True
            self._robots_cache[host] = rp

        try:
            return rp.can_fetch(self.headers.get("User-Agent", "*"), target_url)
        except Exception:
            return True

    def save_page_to_file(self, url, content):
        """다운로드 받은 페이지를 파일로 저장합니다."""
        import hashlib
        import os

        # temp 폴더 생성
        temp_dir = "./temp"
        os.makedirs(temp_dir, exist_ok=True)

        # URL을 기반으로 파일명 생성 (해시 사용)
        url_hash = hashlib.md5(url.encode()).hexdigest()
        filename = f"{url_hash}.html"
        filepath = os.path.join(temp_dir, filename)

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)

        print(f"[+] 페이지 저장됨: {filepath}")
        return filepath


    def fetch_rss(self) -> Optional[feedparser.FeedParserDict]:
        """RSS 피드를 가져옵니다."""
        try:
            print(f"[*] RSS 피드를 가져오는 중... ({self.rss_url})")
            response = requests.get(self.rss_url, headers=self.headers, timeout=10)
            response.raise_for_status()
            feed = feedparser.parse(response.content)

            if feed.bozo:
                print(f"[!] RSS 파싱 경고: {feed.bozo_exception}")

            return feed
        except Exception as e:
            print(f"[ERROR] RSS 가져오기 실패: {e}")
            return None

    def parse_feed_entries(
        self, feed: feedparser.FeedParserDict, max_posts: int = None) -> List[Dict]:
        """RSS 피드에서 포스트 메타데이터를 추출합니다."""
        posts = []

        if not feed or not feed.entries:
            print("[!] 피드에 항목이 없습니다.")
            return posts

        entries = feed.entries[:max_posts] if max_posts else feed.entries

        for idx, entry in enumerate(entries):
            link = self._normalize_naver_post_url(entry.get("link", ""))
            if self.archive_mgr and self.crawler_version and self.archive_mgr.should_skip_crawl(link, self.crawler_version):
                continue

            post = {
                "title": entry.get("title", "제목 없음"),
                "published": entry.get("published", ""),
                "link": link,
                "summary": entry.get("summary", ""),
                "category": entry.get("category", ""),
            }
            posts.append(post)

            # 속도 제한
            if idx > 0 and idx % 10 == 0:
                print(f"[*] {idx}개 포스트 메타데이터 추출... 대기 중")
                time.sleep(self.request_interval)

        return posts

    def parse_url(self, url, respect_robots: bool = True):
        """단일 URL을 파싱하여 포스트 정보를 리턴합니다."""

        def _normalize_published_date(raw_text: str) -> str:
            value = (raw_text or "").strip()
            if not value:
                return ""

            # "2026. 11. 13. 0:00 ・ 비공개"처럼 공개범위 등이 붙어 있어도 날짜만 추출
            import re as _re0
            m0 = _re0.search(r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.(?:\s*(\d{1,2}):(\d{2}))?", value)
            if m0:
                y, mo, d, hh, mm = m0.groups()
                dt = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0))
                return dt.replace(tzinfo=timezone(timedelta(hours=9))).isoformat()

            for fmt in ("%Y. %m. %d. %H:%M", "%Y. %m. %d. %H:%M:%S", "%Y. %m. %d."):
                try:
                    dt = datetime.strptime(value, fmt)
                    return dt.replace(tzinfo=timezone(timedelta(hours=9))).isoformat()
                except ValueError:
                    continue

            # 상대 시간 처리: "N분 전", "N시간 전", "N일 전"
            import re as _re
            now = datetime.now(timezone(timedelta(hours=9)))
            m = _re.match(r'(\d+)\s*분\s*전', value)
            if m:
                return (now - timedelta(minutes=int(m.group(1)))).isoformat()
            m = _re.match(r'(\d+)\s*시간\s*전', value)
            if m:
                return (now - timedelta(hours=int(m.group(1)))).isoformat()
            m = _re.match(r'(\d+)\s*일\s*전', value)
            if m:
                return (now - timedelta(days=int(m.group(1)))).isoformat()

            return value

        try:
            normalized_url = self._normalize_naver_post_url(url)

            print(f"[*] {url}, {normalized_url}에서 포스트 정보 추출 중...")

            if normalized_url != url:
                print(f"[*] 모바일 URL로 변환: {normalized_url}")

            if not self._can_fetch_with_robots(normalized_url, respect_robots=respect_robots):
                print(f"[i] robots.txt 정책으로 건너뜀: {normalized_url}")
                return None

            self._sleep_with_jitter()

            # 1) 익명으로 먼저 요청합니다. (공개 글 판별)
            resp = requests.get(normalized_url, headers=self.headers, timeout=10)
            resp.raise_for_status()
            page_text = resp.text
            visibility = "public"

            # 2) 익명으로 본문이 안 보이면 로그인 쿠키로 다시 요청합니다.
            if self.naver_cookie and not self._has_post_body(page_text):
                self._sleep_with_jitter()
                auth_resp = requests.get(normalized_url, headers=self.auth_headers, timeout=10)
                auth_resp.raise_for_status()
                if self._has_post_body(auth_resp.text):
                    page_text = auth_resp.text
                    visibility = "secret"
                    print(f"[i] 로그인 상태에서만 본문 접근 가능 → secret archive 대상: {url}")

            # 페이지를 파일로 저장
            saved_filepath = self.save_page_to_file(normalized_url, page_text)

            # 저장된 파일에서 파싱
            with open(saved_filepath, "r", encoding="utf-8") as f:
                html_content = f.read()

            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html_content, 'html.parser')

            # title 추출: og:title 우선
            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                title = og_title.get("content").strip()
            else:
                title = soup.title.string.strip() if soup.title and soup.title.string else "제목 없음"
            print(f"제목: {title}")

            # 발행 시각: 페이지의 addDate(ms 타임스탬프)가 정확하므로 먼저 씁니다.
            # 화면에 보이는 날짜(p.blog_date)는 새 글이면 "11분 전"처럼 상대 시간이라
            # 크롤링 시각에 따라 값이 달라지므로 addDate가 없을 때만 씁니다.
            published = ""
            post_property = soup.select_one("#_post_property")
            add_date = ""
            if post_property:
                # BeautifulSoup normalizes HTML attribute names to lowercase.
                add_date = post_property.get("addDate") or post_property.get("adddate") or ""
            # 일부 템플릿은 속성 접근이 불안정하므로 원문 HTML에서 addDate를 재탐색합니다.
            if not add_date:
                add_date_match = re.search(r'addDate="(\d{10,16})"', html_content)
                if add_date_match:
                    add_date = add_date_match.group(1)
            if add_date and add_date.isdigit():
                published = datetime.fromtimestamp(
                    int(add_date) / 1000,
                    timezone(timedelta(hours=9)),
                ).isoformat()

            if not published:
                blog_date = soup.select_one("p.blog_date")
                if blog_date:
                    published = _normalize_published_date(blog_date.get_text(" ", strip=True))
                    # 날짜로 해석되지 않은 값은 버립니다.
                    if published and not re.match(r"\d{4}-\d{2}-\d{2}", published):
                        published = ""

            # 네이버 태그: 페이지 스크립트의 gsTagName = "태그1,태그2" 에 들어 있습니다.
            blog_tags = []
            tag_match = re.search(r'gsTagName\s*=\s*"((?:[^"\\]|\\.)*)"', html_content)
            if tag_match:
                try:
                    tag_text = json.loads('"' + tag_match.group(1) + '"')
                except ValueError:
                    tag_text = tag_match.group(1)
                blog_tags = [t.strip() for t in tag_text.split(",") if t.strip()]

            summary = ""
            og_description = soup.find("meta", attrs={"property": "og:description"})
            if og_description and og_description.get("content"):
                summary = og_description.get("content").strip()

            # 대표 이미지: og:image 우선, 없으면 본문 첫 번째 img
            images = []
            og_image = soup.find("meta", attrs={"property": "og:image"})
            if og_image and og_image.get("content"):
                images = [{"url": og_image.get("content").strip()}]

            content_html = ""
            content_text = ""
            content_container = soup.select_one("div.se-main-container")
            if content_container is None:
                content_container = soup.select_one("div.post_ct")
            if content_container is not None:
                content_html = str(content_container)
                content_text = clean_naver_text(content_container.get_text("\n", strip=True))

            if not content_text:
                content_text = summary

            if not content_html and not published:
                print(f"[i] 본문/작성일을 확인할 수 없어 비공개 글로 표시합니다: {url}")
                content_text = "(비공개 글) 본문 비공개 또는 접근 권한이 없습니다."
                summary = summary or "비공개 글(접근 제한)"

            # 게시물 본문 안의 링크만 추출
            links = []

            if content_html:
                content_soup = BeautifulSoup(content_html, "html.parser")

                current_normalized = self._normalize_naver_post_url(url)

                for a_tag in content_soup.find_all("a", href=True):
                    href = a_tag["href"].strip()
                    link_text = a_tag.get_text(strip=True)

                    if not href:
                        continue

                    absolute_url = urljoin(url, href)
                    normalized = self._normalize_naver_post_url(absolute_url)

                    # 같은 블로그의 다른 게시물만 추가
                    if (
                        normalized
                        and normalized != current_normalized
                        and self._is_internal_blog_url(normalized)
                    ):
                        links.append({
                            "url": normalized,
                            "text": link_text
                        })

            # 중복 제거
            unique_links = []
            seen_urls = set()

            for link in links:
                if link["url"] not in seen_urls:
                    seen_urls.add(link["url"])
                    unique_links.append(link)

            links = unique_links

            print(f"[*] 본문 내부 포스트 링크 발견: {len(links)}개")
            for i, link in enumerate(links[:10], 1):
                print(f"  {i}. {link['url']}")

            is_private_post = (not content_html and not published) or visibility == "secret"
            if visibility == "secret":
                private_tags = ["__private__", "private", "__secret__"]
                private_comment = "[system] 로그인 상태에서만 본문 접근 가능 → secret archive에 본문 저장"
            elif self.naver_cookie:
                private_tags = ["__private__", "private"]
                private_comment = LOCKED_COMMENT
            else:
                private_tags = ["__private__", "private"]
                private_comment = "[system] 네이버 모바일 응답에서 본문/작성일 누락으로 비공개 글로 분류됨"

            post = {
                "title": title,
                "link": url,
                "published": published,
                "summary": summary,
                "content": content_text,
                "html": content_html,
                "images": images,
                "tags": (private_tags + blog_tags) if is_private_post else blog_tags,
                "comments": private_comment if is_private_post else "",
                "visibility": visibility if content_html else ("private" if is_private_post else "public"),
                "platform": "NaverBlog",
                "media_name": self.blog_id,
                "resolved_url": normalized_url,
                "links": links,  # 추출된 링크들 추가
                "saved_file": saved_filepath,
            }

            # archive_mgr이 있으면 URL로 찾은 포스트의 title을 업데이트
            if self.archive_mgr is not None:
                try:
                    # 정규화된 URL(모바일) 우선으로 시도, 없으면 원본 URL로 시도
                    post_id = self.archive_mgr.get_post_id_by_url(normalized_url)
                    lookup_url = normalized_url
                    
                    if not post_id and normalized_url != url:
                        post_id = self.archive_mgr.get_post_id_by_url(url)
                        lookup_url = url
                    
                    if post_id:
                        self.archive_mgr.update_post_metadata(post_id, title=title)
                        print(f"[+] 아카이브 업데이트(제목): ID={post_id}, title={title}, lookup_url={lookup_url}, platform={post['platform']}, media_name={post['media_name']}")
                    else:
                        print(f"[i] URL에 해당하는 포스트가 아카이브에 없습니다: {url}")
                except Exception as e:
                    print(f"[!] 아카이브 업데이트 실패: {e}")
            else:
                print(f"[!] 아카이브 관리자 인스턴스가 제공되지 않았습니다. 메타데이터 업데이트를 건너뜁니다.")

            return post

        except Exception as e:
            print(f"[!] {url}에 접근할 수 없습니다: {e}")

        return None

    def crawl_internal_links(
        self,
        seed_urls: List[str],
        max_pages: int = 100,
        max_depth: int = 2,
        respect_robots: bool = True,
    ) -> List[Dict]:
        """내부 링크를 BFS로 순회하며 포스트를 수집합니다."""
        discovered: List[Dict] = []
        queue = deque()
        visited = set()
        queued = set()

        for seed in seed_urls:
            normalized = self._normalize_naver_post_url(seed)
            if normalized and self._is_internal_blog_url(normalized) and normalized not in visited and normalized not in queued:
                queue.append((normalized, 0))
                queued.add(normalized)

        while queue and len(visited) < max_pages:
            current_url, depth = queue.popleft()
            queued.discard(current_url)
            if current_url in visited:
                continue
            visited.add(current_url)

            if not self._is_internal_blog_url(current_url):
                continue

            if not self._can_fetch_with_robots(current_url, respect_robots=respect_robots):
                print(f"[i] robots.txt 정책으로 건너뜀: {current_url}")
                continue

            # DB에 이미 존재하는 글이어도 링크 탐색은 수행해야 합니다.
            # 저장 여부와 링크 탐색 여부를 분리합니다.
            already_archived = (
                self.archive_mgr
                and self.crawler_version
                and self.archive_mgr.should_skip_crawl(
                    current_url, self.crawler_version
                )
            )

            if already_archived:
                print(f"[i] 기존 아카이브 글: 링크 탐색을 위해 페이지 확인 - {current_url}")

            post = self.parse_url(current_url, respect_robots=respect_robots)
            if post:
                discovered.append(post)

                if depth < max_depth:
                    # parse_url()에서 이미 정규화되고 필터링된 링크를 받음
                    for link in post.get("links", []):
                        normalized_url = link.get("url")
                        if normalized_url and normalized_url not in visited and normalized_url not in queued:
                            queue.append((normalized_url, depth + 1))
                            queued.add(normalized_url)

        return discovered

    def get_naver_blog_list(self, client_id, client_secret, blog_id):
        results = []
        display = 100  # 한 번에 가져올 개수 (최대 100)
        start = 1      # 시작 위치
        
        # 본인 블로그 글만 찾기 위해 'site:blog.naver.com/아이디' 쿼리 사용
        encText = urllib.parse.quote(f"\"blog.naver.com/{blog_id}\"")
        
        while start <= 1000:  # 검색 API는 최대 1000개까지 조회 가능
            url = f"https://openapi.naver.com/v1/search/blog.json?query={encText}&display={display}&start={start}"
            
            request = urllib.request.Request(url)
            request.add_header("X-Naver-Client-Id", client_id)
            request.add_header("X-Naver-Client-Secret", client_secret)
            
            try:
                response = urllib.request.urlopen(request)
                rescode = response.getcode()
                
                if rescode == 200:
                    response_body = response.read()
                    data = json.loads(response_body.decode('utf-8'))
                    
                    items = data.get('items', [])
                    if not items:
                        break

                    for item in items:
                        # 링크가 블로그 글인지 확인 (네이버 블로그 글은 'blog.naver.com' 포함)
                        print(f"Checking link: {item.get('link', '')}")
                        if f'blog.naver.com/{self.blog_id}' in item.get('link', ''):
                            normalized_link = self._normalize_naver_post_url(item.get('link', ''))
                            if self.archive_mgr and self.crawler_version and self.archive_mgr.should_skip_crawl(normalized_link, self.crawler_version):
                                continue

                            results.append({
                                "title": item.get("title", "제목 없음"),
                                "published": item.get("postdate", ""),
                                "link": normalized_link,
                                "summary": item.get("description", ""),
                            })
                        
                    start += display
                else:
                    print(f"Error Code: {rescode}")
                    break
            except Exception as e:
                print(f"Exception: {e}")
                break
                
        return results

    def crawl(
        self,
        max_posts: int = None,
        follow_internal_links: bool = False,
        internal_max_pages: int = 100,
        internal_max_depth: int = 2,
        respect_robots: bool = True,
        use_google_search: bool = False,
        google_cse_id: str = "",
        fetch_full_content: bool = True,
    ) -> List[Dict]:
        """
        블로그를 크롤링합니다.

        Args:
            max_posts: 최대 크롤링 포스트 수

        Returns:
            포스트 리스트
        """

        posts: List[Dict] = []

        print(f"[*] RSS 크롤러 시작(블로그: {self.blog_id})")

        feed = self.fetch_rss()
        if feed:
            posts = self.parse_feed_entries(feed, max_posts)

        print(f"[*] Naver API를 통한 추가 포스트 검색 중...")

        # Naver API를 사용하여 추가 포스트 검색
        client_id = os.getenv("NAVER_CLIENT_ID")
        client_secret = os.getenv("NAVER_CLIENT_SECRET")

        if client_id and client_secret:
            api_posts = self.get_naver_blog_list(client_id, client_secret, self.blog_id)
            print(f"Raw Data from Naver API: {api_posts[:2]}...")  # API 응답의 일부를 출력하여 확인
            posts.extend(api_posts)

        if use_google_search and search_naver_blog_posts:
            google_key = os.getenv("GOOGLE_API_KEY")
            cse_id = (google_cse_id or os.getenv("GOOGLE_CSE_ID") or "").strip()
            if google_key and cse_id:
                print(f"[*] Google Custom Search로 site:blog.naver.com/{self.blog_id} 검색 중...")
                google_posts = search_naver_blog_posts(self.blog_id, google_key, cse_id, max_results=100)
                posts.extend(google_posts)

        # 링크 중복 제거
        dedup = {}
        for post in posts:
            link = self._normalize_naver_post_url(post.get("link", ""))
            if not link:
                continue
            post["link"] = link
            dedup[link] = post
        posts = list(dedup.values())

        if follow_internal_links:
            seed_urls = [p.get("link", "") for p in posts if p.get("link")]
            internal_posts = self.crawl_internal_links(
                seed_urls=seed_urls,
                max_pages=internal_max_pages,
                max_depth=internal_max_depth,
                respect_robots=respect_robots,
            )
            for post in internal_posts:
                link = self._normalize_naver_post_url(post.get("link", ""))
                if not link:
                    continue
                post["link"] = link
                dedup[link] = post
            posts = list(dedup.values())

        if fetch_full_content:
            posts = self.fill_full_content(posts, respect_robots=respect_robots)

        print(f"[+] 총 {len(posts)}개 포스트 크롤링 완료")
        return posts

    def fill_full_content(self, posts: List[Dict], respect_robots: bool = True) -> List[Dict]:
        """RSS/검색 API에서 요약만 얻은 포스트의 본문 전체를 페이지에서 가져옵니다."""
        filled: List[Dict] = []
        pending = [p for p in posts if "html" not in p]
        if pending:
            print(f"[*] 본문이 없는 포스트 {len(pending)}개의 전체 본문을 가져옵니다...")
        for post in posts:
            if "html" in post:
                filled.append(post)
                continue
            parsed = self.parse_url(post.get("link", ""), respect_robots=respect_robots)
            if not parsed:
                filled.append(post)
                continue
            # RSS 메타데이터(작성일/카테고리)는 페이지에서 못 얻은 경우에만 보존
            if not parsed.get("published") and post.get("published"):
                parsed["published"] = post["published"]
            if post.get("category") and not parsed.get("category"):
                parsed["category"] = post["category"]
            parsed["link"] = post.get("link") or parsed.get("link")
            filled.append(parsed)
        return filled
