# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""콘텐츠 크롤러 메인 실행 스크립트

여러 플랫폼에서 콘텐츠를 수집하고 아카이브에 저장합니다.
지원: 네이버 블로그, Tistory, YouTube, Google Blogger

비공개(로그인 상태에서만 본문이 보이는) 글은 secret archive(archive_secret/)에
본문 전체를 담은 md로 저장하고, 메인 아카이브 DB에는 비공개 레코드만 남깁니다.
"""

import json
import os
import sys
import platform
import argparse
from urllib.parse import urlparse
from datetime import datetime
from typing import List, Dict

# 환경 변수 로드
from utils.secrets import load_environment
load_environment()

# Windows 콘솔 UTF-8 출력 설정 (한글 출력 오류 방지)
# 주의: reconfigure를 사용하면 기존 stdout/stderr를 닫지 않음
if sys.platform == 'win32' and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass  # UTF-8 설정 실패해도 계속 진행

# 로컬 모듈 import
from crawlers.naver_blog import NaverBlogCrawler, LOCKED_COMMENT
from crawlers.tistory_blog import TistoryBlogCrawler
from crawlers.youtube import YouTubeCrawler
from crawlers.blogger import BloggerCrawler
from crawlers.github_pages import GitHubPagesCrawler
from image_store import ImageStore
from archive_manager import ArchiveManager
from event_date_extractor import EventDateExtractor
from utils.kakao_notifier import KakaoNotifier
from utils.telegram_notifier import TelegramNotifier
from utils.error_collector import ErrorCollector
from scheduler import DailyDigestScheduler
from mail_collector import collect_mail

# 버전 정보 (아카이브 업데이트를 추적하기 위해)
CRAWLER_VERSION = "2.2"

def load_config(config_file="config.json"):
    """설정 파일을 로드합니다."""
    # 상대경로면 프로젝트 루트 기준으로 해석
    if not os.path.isabs(config_file):
        script_dir = os.path.dirname(os.path.abspath(__file__))
        # 프로젝트 루트로 이동 (content-crawler의 부모)
        project_root = os.path.dirname(script_dir)
        config_file = os.path.join(project_root, config_file)
    
    if not os.path.exists(config_file):
        print(f"[!] 설정 파일을 찾을 수 없습니다: {config_file}")
        return None

    with open(config_file, "r", encoding="utf-8") as f:
        return json.load(f)


_CRAWL_LOCK_HANDLE = None
_RUN_STARTED_AT = ""


def acquire_crawl_lock(project_root: str, wait: bool = False) -> bool:
    """크롤러 동시 실행을 막는 파일 잠금을 겁니다 (로컬 실행과 GitHub Actions 공용).

    잠금은 프로세스가 끝나면(비정상 종료 포함) 운영체제가 자동으로 풉니다.
    """
    global _CRAWL_LOCK_HANDLE
    lock_dir = os.path.join(project_root, ".runtime")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, "crawler.lock")
    handle = open(lock_path, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
            msvcrt.locking(handle.fileno(), mode, 1)
        else:
            import fcntl
            flags = fcntl.LOCK_EX if wait else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle.fileno(), flags)
    except OSError:
        handle.seek(0)
        owner = handle.read().strip()
        handle.close()
        print(f"[!] 다른 크롤러가 실행 중입니다 ({owner or '정보 없음'}). 끝난 뒤 다시 실행하세요.")
        print("    기다렸다가 이어서 실행하려면 --wait-lock 옵션을 쓰세요.")
        return False

    handle.seek(0)
    handle.truncate()
    runner = "GitHub Actions" if os.getenv("GITHUB_ACTIONS") else "로컬"
    handle.write(f"{runner} pid={os.getpid()} 시작={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    handle.flush()
    _CRAWL_LOCK_HANDLE = handle
    global _RUN_STARTED_AT
    _RUN_STARTED_AT = datetime.now().astimezone().isoformat(timespec="seconds")
    return True


def record_run_finished(ok: bool) -> None:
    """잠금을 잡은 실행이 끝나면 .runtime/crawler_last_run.json에 결과를 남깁니다.

    대시보드가 마지막 완료 시각을 보고 시작 시 자동 크롤링 여부를 판단합니다.
    """
    if _CRAWL_LOCK_HANDLE is None:
        return
    script_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(os.path.dirname(script_dir), ".runtime", "crawler_last_run.json")
    record = {
        "started_at": _RUN_STARTED_AT,
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": bool(ok),
        "args": sys.argv[1:],
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[!] 실행 기록 저장 실패: {e}")


# secret archive 매니저 (main()에서 설정 기반으로 초기화)
_SECRET_ARCHIVE_MGR = None


def init_secret_archive(config: Dict, project_root: str):
    """config의 secret_archive 설정이 켜져 있으면 별도 ArchiveManager를 생성합니다.

    secret archive는 메인 아카이브와 분리된 디렉토리/DB를 사용하므로
    Google Drive 동기화·대시보드 인덱스에 비공개 본문이 섞이지 않습니다.
    """
    global _SECRET_ARCHIVE_MGR
    secret_cfg = (config or {}).get("secret_archive", {}) or {}
    if not secret_cfg.get("enabled"):
        _SECRET_ARCHIVE_MGR = None
        return None

    secret_root = secret_cfg.get("root", "./archive_secret")
    if not os.path.isabs(secret_root):
        secret_root = os.path.abspath(os.path.join(project_root, secret_root))
    secret_db = secret_cfg.get("db", os.path.join(secret_root, "archive_index.db"))
    if not os.path.isabs(secret_db):
        secret_db = os.path.abspath(os.path.join(project_root, secret_db))

    _SECRET_ARCHIVE_MGR = ArchiveManager(secret_root, db_path=secret_db)
    print(f"[*] secret archive 활성화: {secret_root}")
    if not os.getenv("NAVER_COOKIE", "").strip():
        print("[!] NAVER_COOKIE가 없어 비공개 글 본문은 가져올 수 없습니다 (.env에 로그인 쿠키 설정 필요)")
    return _SECRET_ARCHIVE_MGR


def attach_image_stores(config: Dict, archive_mgr, secret_mgr=None) -> None:
    """config의 images.download가 켜져 있으면 사진 로컬 보관을 켭니다."""
    image_cfg = (config or {}).get("images", {}) or {}
    if not image_cfg.get("download", True):
        return
    delay = float(image_cfg.get("delay_seconds", 0.1))
    for mgr in (archive_mgr, secret_mgr):
        if mgr is not None:
            mgr.image_store = ImageStore(mgr.archive_root, delay=delay)


def _is_non_post_url(url: str) -> bool:
    """카테고리/태그 페이지 등 실제 게시물이 아닌 URL인지 판별합니다."""
    import re
    if not url:
        return False
    # Tistory 카테고리/태그 페이지
    if '/category/' in url:
        return True
    if re.search(r'tistory\.com/tag/', url, re.IGNORECASE):
        return True
    # Naver 블로그 — 숫자 포스트 ID가 없는 URL (리스트/카테고리 페이지)
    if 'blog.naver.com' in url and not re.search(r'/\d{6,}', url):
        return True
    return False


def parse_url(url: str, archive_mgr=None):
    """URL에서 플랫폼을 판별해 단건 포스트를 추출합니다.

    Returns:
        {
            "post": Dict,
            "platform_type": str,
            "media_name": str,
        } 또는 None
    """

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()

    def _safe_title_from_page(target_url: str) -> str:
        try:
            import requests
            from bs4 import BeautifulSoup

            resp = requests.get(target_url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                return og_title.get("content").strip()

            if soup.title and soup.title.string:
                return soup.title.string.strip()
        except Exception:
            pass
        return "제목 없음"

    if "blog.naver.com" in host or "m.blog.naver.com" in host:
        parts = [p for p in parsed.path.split("/") if p]
        blog_id = parts[0] if parts else "unknown"
        crawler = NaverBlogCrawler(blog_id, archive_mgr=archive_mgr)
        post = crawler.parse_url(url)
        if not post:
            return None
        post.setdefault("published", "")
        post.setdefault("summary", "")
        post.setdefault("content", post.get("summary", ""))
        return {"post": post, "platform_type": "NaverBlog", "media_name": blog_id}

    if "tistory.com" in host:
        base = f"{parsed.scheme}://{host}" if parsed.scheme else f"https://{host}"
        blog_name = host.split(".")[0] if host else "unknown"
        crawler = TistoryBlogCrawler(base, archive_mgr=archive_mgr)
        post = crawler.parse_url(url)
        if not post:
            return None
        post.setdefault("content", post.get("summary", ""))
        return {"post": post, "platform_type": "Tistory", "media_name": blog_name}

    if "youtube.com" in host or "youtu.be" in host:
        title = "제목 없음"
        author = "unknown"
        try:
            import requests

            oembed = requests.get(
                "https://www.youtube.com/oembed",
                params={"url": url, "format": "json"},
                timeout=10,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            oembed.raise_for_status()
            data = oembed.json()
            title = data.get("title", title)
            author = data.get("author_name", author)
        except Exception:
            pass

        post = {
            "title": title,
            "published": "",
            "link": url,
            "summary": "",
            "content": "",
        }
        return {"post": post, "platform_type": "YouTube", "media_name": author}

    # 기타 일반 URL
    title = _safe_title_from_page(url)
    media_name = host or "unknown"
    post = {
        "title": title,
        "published": "",
        "link": url,
        "summary": "",
        "content": "",
    }
    return {"post": post, "platform_type": "Unknown", "media_name": media_name}

def archive_posts(posts, archive_mgr, platform_type="", media_name="", raw_dir: str = None, secret_mgr=None):
    """포스트를 아카이브에 저장합니다.

    HTML이 제공된 포스트에서는 본문에서 이미지를 찾아 메타데이터(주소, 설명, 크기, SHA256)를 추출하고
    Frontmatter에 `images` 필드로 추가합니다.

    raw_dir가 지정되면 각 포스트의 원본 HTML/Raw 데이터를 해당 디렉토리에 저장합니다 (로컬 전용).
    """
    extractor = EventDateExtractor()
    archived_count = 0
    if secret_mgr is None:
        secret_mgr = _SECRET_ARCHIVE_MGR

    for post in posts:
        try:
            title = post.get("title", "제목 없음")
            link = post.get("link", "")
            content = post.get("content", "")
            published = post.get("published", "")
            tags = post.get("tags") or []
            summary = post.get("summary") or ""
            comments = post.get("comments") or ""

            if link.startswith("https://blog.naver.com") and "?" in link:
                link = link.split("?")[0]

            # 비-게시물 URL 필터: 카테고리/태그 페이지 제외
            if _is_non_post_url(link):
                print(f"[i] 비-게시물 URL 건너뜁니다: {link}")
                continue

            incoming_private = any(
                str(tag).strip().lower() in {"__private__", "private"} for tag in tags
            )
            incoming_secret = (
                post.get("visibility") == "secret"
                and bool(content)
                and secret_mgr is not None
            )

            # 중복 확인
            if archive_mgr.is_archived(link):
                if post.get("force_rearchive") and not incoming_private:
                    print(f"[i] --recrawl: 다시 저장: {link}")
                elif incoming_secret and not secret_mgr.has_full_body(link):
                    print(f"[i] secret archive에 본문 저장 대상: {link}")
                elif not incoming_private and not archive_mgr.has_full_body(link):
                    print(f"[i] md 본문이 비어 있어 본문 전체로 재저장: {link}")
                elif incoming_private and archive_mgr.is_private_record(link):
                    # 비공개 레코드는 파일 경로가 없어 needs_rearchive가 매번 참이 되므로 여기서 멈춥니다.
                    print(f"[i] 비공개 글 레코드 유지, 건너뜁니다: {link}")
                    if comments == LOCKED_COMMENT:
                        post_id = archive_mgr.get_post_id_by_url(link)
                        if post_id:
                            archive_mgr.update_post_metadata(post_id, comment=comments)
                    post["new"] = False
                    continue
                elif archive_mgr.needs_content_refresh(link):
                    print(f"[i] 대표 이미지 누락 항목 재갱신: {link}")
                elif archive_mgr.needs_rearchive(
                    link,
                    title=title,
                    platform_type=platform_type,
                    media_name=media_name,
                    created_at=published,
                ):
                    print(f"[i] 메타데이터가 갱신되어 재아카이브합니다: {link}")
                else:
                    print(f"[i] 이미 아카이브됨, 건너뜁니다: {link}")
                    post["new"] = False
                    continue

            # 발견된 링크를 아카이브에 저장
            print(f"[*] 아카이브 저장 중: {title} ({link})")

            # 이벤트 날짜 추출
            extracted_dates = extractor.extract(content) if content else []
            if extracted_dates is None:
                extracted_dates = []
            elif not isinstance(extracted_dates, list):
                extracted_dates = list(extracted_dates)

            # 키워드 추출
            from utils.keyword_extractor import extract_keywords
            keywords = extract_keywords(content or "", top_n=5)
            if keywords is None:
                keywords = []
            elif not isinstance(keywords, list):
                keywords = list(keywords)

            # 이미지 메타 추출 함수
            def extract_images(html_str):
                images = []
                try:
                    from bs4 import BeautifulSoup

                    soup = BeautifulSoup(html_str or "", "html.parser")
                    for img in soup.find_all("img", src=True):
                        url = img["src"]
                        desc = img.get("alt", "")
                        images.append({
                            "url": url,
                            "description": desc,
                            "blog": media_name,
                        })
                except Exception:
                    pass
                return images

            # ollama를 이용한 요약 시도
            summary_text = ""
            is_private_post = any(str(tag).strip().lower() in {"__private__", "private"} for tag in tags)
            if content and not is_private_post:
                try:
                    summary_text = archive_mgr.summarize_with_ollama(content) or ""
                    if summary_text:
                        print(f"[+] Ollama 요약 생성 완료")
                except Exception as e:
                    print(f"[!] 요약 생성 실패: {e}")

            # 이미지 리스트 생성
            html_for_images = post.get("html") or content or summary or ""
            extracted_images = extract_images(html_for_images)

            # 크롤러에서 추출한 대표 이미지(og:image)도 유지
            images = post.get("images") or []
            if not isinstance(images, list):
                images = []

            # 본문에서 추출한 이미지와 합치되 URL 중복 제거
            seen_image_urls = {
                img.get("url")
                for img in images
                if isinstance(img, dict) and img.get("url")
            }

            for img in extracted_images:
                image_url = img.get("url")
                if image_url and image_url not in seen_image_urls:
                    images.append(img)
                    seen_image_urls.add(image_url)

            # raw_html 준비 (있으면 html 저장)
            raw_html = post.get("html") or ""

            if is_private_post:
                # 로그인으로만 읽을 수 있는 글은 secret archive에 본문 전체를 md로 저장합니다.
                if incoming_secret:
                    secret_path = secret_mgr.create_markdown_file(
                        title=title,
                        url=link,
                        platform_type=platform_type,
                        media_name=media_name,
                        content=content,
                        created_at=published,
                        event_dates=extracted_dates,
                        tags=tags,
                        comments=comments,
                        keywords=keywords,
                        crawler_version=CRAWLER_VERSION,
                        images=images,
                    )
                    print(f"[+] secret archive 저장: {secret_path}")
                # 메인 아카이브에는 파일 없이 DB 레코드만 유지합니다.
                archive_mgr.upsert_private_post(
                    title=title,
                    url=link,
                    platform_type=platform_type,
                    media_name=media_name,
                    created_at=published,
                    tags=tags,
                    comments=comments,
                    crawler_version=CRAWLER_VERSION,
                    images=images,
                )
                archived_count += 1
                post["new"] = True
                continue

            # 마크다운 생성 및 저장 (create_markdown_file 사용)
            archive_mgr.create_markdown_file(
                title=title,
                url=link,
                platform_type=platform_type,
                media_name=media_name,
                content=content or "(본문 없음)",
                created_at=published,
                event_dates=extracted_dates,
                tags=tags,
                comments=summary_text or comments,
                keywords=keywords,
                crawler_version=CRAWLER_VERSION,
                images=images,
                raw_html=raw_html,
                raw_dir=raw_dir,
            )
            archived_count += 1
            post["new"] = True

        except Exception as e:
            print(f"[!] 아카이브 실패 ({title}) [{type(e).__name__}]: {e}")

    print(f"[+] {archived_count}개 포스트를 아카이브에 저장했습니다")
    archive_mgr.update_index(media_name, platform="mixed")
    if secret_mgr is not None and any(p.get("visibility") == "secret" for p in posts):
        secret_mgr.update_index(media_name, platform="secret")


def load_url_list(path: str) -> List[str]:
    """한 줄에 URL 하나인 텍스트 파일을 읽습니다 (빈 줄/# 주석 무시, 순서 유지 중복 제거)."""
    urls: List[str] = []
    seen = set()
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            url = line.strip()
            if not url or url.startswith("#"):
                continue
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def url_needs_archiving(url: str, archive_mgr, secret_mgr=None, retry_locked: bool = False) -> bool:
    """URL 목록 항목을 (다시) 가져와야 하는지 판단합니다. 네트워크 요청 없음."""
    if not archive_mgr.is_archived(url):
        return True
    if archive_mgr.is_private_record(url):
        if not retry_locked:
            row = archive_mgr.cur.execute(
                "SELECT comment FROM posts WHERE url = ? LIMIT 1",
                (archive_mgr._normalize_url(url),),
            ).fetchone()
            if row is not None and (row["comment"] or "") == LOCKED_COMMENT:
                return False
        # 비공개 레코드: secret archive가 켜져 있고 본문이 아직 없으면 다시 시도
        return bool(
            secret_mgr is not None
            and os.getenv("NAVER_COOKIE", "").strip()
            and not secret_mgr.has_full_body(url)
        )
    return not archive_mgr.has_full_body(url)


def archive_url_list(
    urls: List[str],
    archive_mgr,
    blog_info: Dict = None,
    max_posts: int = None,
    batch_size: int = 10,
    retry_locked: bool = False,
) -> List[Dict]:
    """네이버 블로그 URL 목록을 아카이브합니다.

    이미 본문까지 저장된 글은 건너뛰고, 새 글·본문이 빈 글·secret 본문이 없는 비공개 글만
    가져옵니다. 중단 후 다시 실행하면 남은 URL부터 이어집니다.
    """
    blog_info = blog_info or {}
    secret_mgr = _SECRET_ARCHIVE_MGR
    pending = [u for u in urls if url_needs_archiving(u, archive_mgr, secret_mgr, retry_locked)]
    if max_posts:
        pending = pending[:max_posts]
    print(f"[*] URL 목록 {len(urls)}개 중 아카이브 필요 {len(pending)}개")
    if not pending:
        return []

    groups: Dict[str, List[str]] = {}
    for url in pending:
        parts = [p for p in urlparse(url).path.split("/") if p]
        blog_id = parts[0] if parts else blog_info.get("blog_id", "unknown")
        groups.setdefault(blog_id, []).append(url)

    all_posts: List[Dict] = []
    for blog_id, blog_urls in groups.items():
        interval = blog_info.get("request_interval_seconds", 1.0)
        crawler = NaverBlogCrawler(
            blog_id,
            request_interval=interval,
            request_interval_min=blog_info.get("request_interval_min_seconds", interval),
            request_interval_max=blog_info.get("request_interval_max_seconds", interval),
            archive_mgr=archive_mgr,
            crawler_version=CRAWLER_VERSION,
        )
        respect_robots = bool(blog_info.get("respect_robots_txt", True))
        for start in range(0, len(blog_urls), batch_size):
            batch = blog_urls[start:start + batch_size]
            fetched = []
            for url in batch:
                post = crawler.parse_url(url, respect_robots=respect_robots)
                if post:
                    post["link"] = url
                    fetched.append(post)
            if fetched:
                archive_posts(fetched, archive_mgr, "NaverBlog", blog_id)
                all_posts.extend(fetched)
            done = min(start + len(batch), len(blog_urls))
            print(f"[*] URL 목록 진행: {blog_id} {done}/{len(blog_urls)}")

    notify_if_cookie_expired(all_posts)
    return all_posts


def notify_if_cookie_expired(posts: List[Dict]) -> None:
    """쿠키가 있는데 비공개 글을 하나도 못 읽었으면 텔레그램으로 알립니다."""
    if not os.getenv("NAVER_COOKIE", "").strip():
        return
    locked = sum(1 for p in posts if p.get("comments") == LOCKED_COMMENT)
    secret = sum(1 for p in posts if p.get("visibility") == "secret")
    if locked >= 3 and secret == 0:
        message = (
            "⚠️ <b>네이버 로그인 쿠키가 만료된 것 같습니다</b>\n\n"
            f"비공개 글 {locked}개를 로그인 상태로 읽지 못했습니다.\n"
            "네이버에 다시 로그인한 뒤 아래를 실행하세요.\n"
            "<code>python tools/set_naver_cookie.py</code>\n"
            "<code>python content-crawler/main.py --url-list-only --retry-locked</code>"
        )
        print("[!] 네이버 쿠키 만료 의심: 비공개 글을 하나도 읽지 못했습니다")
        try:
            notifier = TelegramNotifier()
            if notifier.is_configured():
                notifier.send_message(message)
        except Exception as e:
            print(f"[!] 쿠키 만료 알림 실패: {e}")
        notify_kakao("send_message", message)


def notify_kakao(method: str, *args) -> None:
    """카카오톡으로도 알립니다. 설정이 없으면 아무 일도 하지 않고, 실패해도 크롤링에 영향을 주지 않습니다."""
    try:
        getattr(KakaoNotifier(), method)(*args)
    except Exception as e:
        print(f"[!] 카카오톡 알림 실패: {type(e).__name__}")


def crawl_naver_url_lists(config: Dict, args, archive_mgr=None, project_root: str = "") -> List[Dict]:
    """config의 naver_blog.blogs[].url_list_files와 --url-list 파일을 처리합니다."""
    naver_config = config.get("platforms", {}).get("naver_blog", {})
    jobs = []
    if naver_config.get("enabled"):
        for info in naver_config.get("blogs", []) or []:
            for path in info.get("url_list_files", []) or []:
                jobs.append((path, info))
    for path in (getattr(args, "url_list", None) or []):
        jobs.append((path, {}))

    all_posts: List[Dict] = []
    for path, info in jobs:
        full_path = path if os.path.isabs(path) else os.path.join(project_root, path)
        if not os.path.exists(full_path):
            print(f"[!] URL 목록 파일을 찾을 수 없습니다: {full_path}")
            continue
        # 로그인 쿠키가 있으면 블로그 글 목록으로 새 글(비공개 포함)을 목록에 추가
        if info.get("refresh_url_list", True) and info.get("blog_id") and os.getenv("NAVER_COOKIE", "").strip():
            try:
                from naver_url_list import refresh_url_list
                added, total = refresh_url_list(full_path, info["blog_id"], os.getenv("NAVER_COOKIE", "").strip())
                print(f"[*] URL 목록 갱신: 새 글 {added}개 추가 (전체 {total}개)")
            except Exception as e:
                print(f"[!] URL 목록 갱신 실패 (기존 목록으로 진행): {e}")
        print(f"\n[*] URL 목록 아카이브: {full_path}")
        urls = load_url_list(full_path)
        all_posts.extend(archive_url_list(
            urls, archive_mgr, info,
            max_posts=args.max_posts,
            retry_locked=bool(getattr(args, "retry_locked", False)),
        ))
    return all_posts

def crawl_naver_blog(config: Dict, args, archive_mgr=None):
    """네이버 블로그 크롤링

    config 플랫폼 섹션에서 blogs 리스트를 읽어 여러 블로그를 순회합니다.
    또한 CLI의 --naver-blog 옵션을 통해 수동 블로그 ID를 추가로 크롤할 수 있습니다.
    """
    naver_config = config.get("platforms", {}).get("naver_blog", {})
    if not naver_config.get("enabled"):
        return []

    # 기본 블로그 목록
    blogs = []
    if isinstance(naver_config.get("blogs"), list):
        blogs = naver_config.get("blogs")
    else:
        # 이전 구조 호환성
        blogs = [{
            "platform_type": naver_config.get("platform_type", "NaverBlog"),
            "blog_id": naver_config.get("blog_id", "boyinblue"),
            "rss_url": naver_config.get("rss_url"),
            "request_interval_seconds": naver_config.get("request_interval_seconds", 1.0),
        }]

    # CLI에 추가된 블로그 ID 처리
    if args.naver_blog:
        for bid in args.naver_blog:
            blogs.append({"blog_id": bid, "rss_url": None, "request_interval_seconds": 1.0})

    all_posts = []

    for info in blogs:
        platform_type = info.get("platform_type", "NaverBlog")
        blog_id = info.get("blog_id")
        request_interval = info.get("request_interval_seconds", 1.0)
        request_interval_min = info.get("request_interval_min_seconds", request_interval)
        request_interval_max = info.get("request_interval_max_seconds", request_interval)
        follow_internal_links = bool(info.get("follow_internal_links", False))
        internal_max_pages = int(info.get("internal_max_pages", 100))
        internal_max_depth = int(info.get("internal_max_depth", 2))
        respect_robots = bool(info.get("respect_robots_txt", True))
        use_google_search = bool(info.get("use_google_search", False))
        google_cse_id = str(info.get("google_cse_id", "")).strip()
        rss_url = info.get("rss_url")

        print(f"\n[*] 네이버 블로그 크롤링 시작 (블로그: {blog_id})")
        print(f"[*] 요청 간격: {request_interval}초")

        crawler = NaverBlogCrawler(
            blog_id,
            rss_url=rss_url,
            request_interval=request_interval,
            request_interval_min=request_interval_min,
            request_interval_max=request_interval_max,
            archive_mgr=archive_mgr,
            crawler_version=CRAWLER_VERSION,
        )
        posts = crawler.crawl(
            max_posts=args.max_posts,
            follow_internal_links=follow_internal_links,
            internal_max_pages=internal_max_pages,
            internal_max_depth=internal_max_depth,
            respect_robots=respect_robots,
            use_google_search=use_google_search,
            google_cse_id=google_cse_id,
        )

        if posts:
            archive_posts(posts, archive_mgr, platform_type, blog_id)
            all_posts.extend(posts)

    return all_posts


def crawl_tistory_blogs(config: Dict, args, archive_mgr=None):
    """티스토리 블로그 크롤링"""
    tistory_config = config.get("platforms", {}).get("tistory", {})
    if not tistory_config.get("enabled"):
        return []

    blogs = tistory_config.get("blogs", [])
    all_posts: List[Dict] = []

    for blog_info in blogs:
        blog_url = blog_info.get("blog_url")
        platform_type = blog_info.get("platform_type", "Tistory")
        blog_name = blog_info.get("name", "unknown")
        request_interval = blog_info.get("request_interval_seconds", 1.0)

        if not blog_url:
            continue

        print(f"\n[*] 티스토리 블로그 크롤링 시작 ({blog_name}: {blog_url})")
        print(f"[*] 요청 간격: {request_interval}초")

        crawler = TistoryBlogCrawler(
            blog_url,
            request_interval=request_interval,
            archive_mgr=archive_mgr,
            crawler_version=CRAWLER_VERSION,
        )
        posts = crawler.crawl(max_posts=args.max_posts, archive_mgr=archive_mgr)

        if posts:
            archive_root = config.get("archive_root", "./archive")
            raw_dir = config.get("raw_directory")
            archive_posts(posts, archive_mgr, platform_type, blog_name, raw_dir=raw_dir)
            all_posts.extend(posts)

    return all_posts


def crawl_blogger(config: Dict, args, archive_mgr=None):
    """Google Blogger(blogspot) 블로그 크롤링"""
    blogger_config = config.get("platforms", {}).get("blogger", {})
    if not blogger_config.get("enabled"):
        return []

    all_posts: List[Dict] = []
    for blog_info in blogger_config.get("blogs", []):
        blog_url = blog_info.get("blog_url")
        if not blog_url:
            continue
        platform_type = blog_info.get("platform_type", "Blogger")
        blog_name = blog_info.get("name") or urlparse(blog_url).netloc.split(".")[0]

        print(f"\n[*] Blogger 블로그 크롤링 시작 ({blog_name}: {blog_url})")
        recrawl = bool(getattr(args, "recrawl", False))
        crawler = BloggerCrawler(
            blog_url,
            request_interval=blog_info.get("request_interval_seconds", 1.0),
            archive_mgr=archive_mgr,
            crawler_version="" if recrawl else CRAWLER_VERSION,
        )
        posts = crawler.crawl(max_posts=args.max_posts)
        for post in posts:
            post["force_rearchive"] = recrawl
        if posts:
            archive_posts(posts, archive_mgr, platform_type, blog_name, raw_dir=config.get("raw_directory"))
            all_posts.extend(posts)

    return all_posts


def crawl_github_pages(config: Dict, args, archive_mgr=None):
    """GitHub Pages(Jekyll) 사이트 크롤링"""
    gh_config = config.get("platforms", {}).get("github_pages", {})
    if not gh_config.get("enabled"):
        return []

    all_posts: List[Dict] = []
    for site in gh_config.get("blogs", []):
        blog_url = site.get("blog_url")
        if not blog_url:
            continue
        platform_type = site.get("platform_type", "GitHubPages")
        site_name = site.get("name") or urlparse(blog_url).netloc.split(".")[0]
        recrawl = bool(getattr(args, "recrawl", False))
        crawler = GitHubPagesCrawler(
            blog_url,
            request_interval=site.get("request_interval_seconds", 1.0),
            archive_mgr=archive_mgr,
            crawler_version="" if recrawl else CRAWLER_VERSION,
        )
        posts = crawler.crawl(max_posts=args.max_posts)
        for post in posts:
            post["force_rearchive"] = recrawl
        if posts:
            archive_posts(posts, archive_mgr, platform_type, site_name, raw_dir=config.get("raw_directory"))
            all_posts.extend(posts)
    return all_posts


def crawl_youtube(config: Dict, args, archive_mgr=None):
    """YouTube 채널 크롤링"""
    yt_config = config.get("platforms", {}).get("youtube", {})
    if not yt_config.get("enabled"):
        return []

    channels = yt_config.get("channels", [])
    all_videos: List[Dict] = []

    for channel_info in channels:
        channel_url = channel_info.get("channel_url")
        platform_type = channel_info.get("platform_type", "YouTube")
        channel_id = channel_info.get("channel_id")
        channel_name = channel_info.get("name", "unknown")
        request_interval = channel_info.get("request_interval_seconds", 1.0)

        if not channel_url:
            continue

        print(f"\n[*] YouTube 채널 크롤링 시작 ({channel_name}: {channel_url}, ID: {channel_id})")
        print(f"[*] 요청 간격: {request_interval}초")

        crawler = YouTubeCrawler(
            channel_url=channel_url,
            channel_id=channel_id,
            request_interval=request_interval,
            archive_mgr=archive_mgr,
            crawler_version=CRAWLER_VERSION,
        )
        videos = crawler.crawl(max_videos=args.max_posts)

        if videos:
            archive_root = config.get("archive_root", "./archive")
            raw_dir = config.get("raw_directory")
            archive_posts(videos, archive_mgr, platform_type, channel_name, raw_dir=raw_dir)
            all_videos.extend(videos)

    return all_videos


def get_number_of_new_archived(posts: List[Dict]) -> int:
    """새로 아카이브된 포스트 수를 계산합니다."""
    return sum(1 for post in posts if post.get("new"))


def test_telegram_config():
    """텔레그램 설정을 테스트합니다."""
    from utils.secrets import get_telegram_token, get_telegram_chat_id
    
    print("\n[*] 텔레그램 설정 확인 중...")
    token = get_telegram_token()
    chat_id = get_telegram_chat_id()
    
    print(f"  TELEGRAM_BOT_TOKEN: {'✓ 설정됨' if token and token != 'your_telegram_bot_token_here' else '✗ 설정 필요'}")
    print(f"  TELEGRAM_CHAT_ID: {'✓ 설정됨' if chat_id else '✗ 설정 필요'}")
    
    if not token or token == 'your_telegram_bot_token_here':
        print("\n[i] 텔레그램 봇 토큰을 설정하려면:")
        print("  1. Telegram에서 @BotFather와 대화")
        print("  2. /newbot 명령어로 새 봇 생성")
        print("  3. 얻은 토큰을 .env 파일의 TELEGRAM_BOT_TOKEN에 입력")
        return False
    
    if not chat_id:
        print("\n[i] 텔레그램 채팅 ID를 설정하려면 .env 파일의 TELEGRAM_CHAT_ID를 입력하세요.")
        return False
    
    # 실제 테스트
    print("\n[*] 텔레그램 메시지 발송 테스트...")
    notifier = TelegramNotifier()
    
    if not notifier.is_configured():
        print("[!] 텔레그램이 설정되지 않았습니다.")
        return False

    success = notifier.send_message("🔔 <b>테스트 메시지</b>\n\n콘텐츠 크롤러 텔레그램 설정이 정상작동합니다!")
    if success:
        print("[+] 텔레그램 설정 성공!")
    else:
        print("[!] 텔레그램 발송 실패 - 토큰이나 채팅 ID를 확인하세요")

    return success


def main():
    """메인 함수"""
    parser = argparse.ArgumentParser(description="콘텐츠 크롤러 v2.2 - 다중 플랫폼 지원")
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="아카이브에 저장하지 않고 메타데이터만 저장",
    )
    parser.add_argument(
        "--max-posts",
        type=int,
        default=None,
        help="최대 크롤링 포스트 수 (테스트용)",
    )
    parser.add_argument(
        "--use-sitemap",
        action="store_true",
        help="티스토리 블로그의 sitemap.xml에 있는 링크를 추가로 수집합니다.",
    )
    parser.add_argument(
        "--schedule",
        action="store_true",
        help="스케줄러 모드로 실행 (일일 다이제스트)",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="텔레그램 설정을 테스트합니다",
    )
    parser.add_argument(
        "--no-error-report",
        action="store_true",
        help="에러가 발생해도 텔레그램으로 보고하지 않습니다",
    )
    parser.add_argument(
        "--naver-blog",
        action="append",
        help="추가로 수동 크롤링할 네이버 블로그 ID를 지정 (여러 개 반복 가능)",
    )
    parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="단건 URL만 아카이브 처리 (플랫폼 자동 판별)",
    )
    parser.add_argument(
        "--no-follow",
        action="store_true",
        help="--url 처리 때 본문 속 내부 링크를 따라가지 않고 그 글 하나만 저장",
    )
    parser.add_argument(
        "--url-list",
        action="append",
        help="한 줄에 URL 하나인 네이버 블로그 URL 목록 파일을 아카이브 (여러 번 지정 가능)",
    )
    parser.add_argument(
        "--url-list-only",
        action="store_true",
        help="URL 목록(config의 url_list_files + --url-list)만 처리하고 종료",
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=["youtube", "naver", "urllist", "tistory", "blogger", "github", "mail"],
        help="지정한 플랫폼만 크롤링 (여러 번 지정 가능, 예: --only blogger · --only mail 은 이메일 수집만)",
    )
    parser.add_argument(
        "--recrawl",
        action="store_true",
        help="Blogger·GitHub Pages 글을 이미 받은 것도 다시 읽어 저장 (사진 목록 갱신 등)",
    )
    parser.add_argument(
        "--wait-lock",
        action="store_true",
        help="다른 크롤러가 실행 중이면 끝날 때까지 기다렸다가 실행 (기본: 바로 종료)",
    )
    parser.add_argument(
        "--retry-locked",
        action="store_true",
        help="로그인 쿠키로도 본문을 못 가져온 URL도 다시 시도 (쿠키 갱신 후 사용)",
    )
    parser.add_argument(
        "--index-local-images",
        action="store_true",
        help="로컬 이미지 파일을 스캔하여 archive DB(local_images)에 저장",
    )
    parser.add_argument(
        "--local-image-root",
        action="append",
        help="추가 로컬 이미지 스캔 루트 경로 (여러 번 지정 가능)",
    )

    args = parser.parse_args()

    # Windows에서 UTF-8 이모지 출력을 위한 설정 (argparse 이후)
    if platform.system() == 'Windows' and hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass  # UTF-8 reconfigure 실패해도 계속 진행

    print("=" * 60)
    print(f"콘텐츠 크롤러 v{CRAWLER_VERSION}")
    print("=" * 60)
    print()

    import time
    debug_start = time.perf_counter()

    # 텔레그램 테스트 모드
    if args.test_telegram:
        step_start = time.perf_counter()
        test_telegram_config()
        print(f"[TIME] test_telegram_config: {time.perf_counter() - debug_start:.2f}초", flush=True)
        return

    # 설정 로드
    step_start = time.perf_counter()
    config = load_config("config.json")
    print(f"[TIME] load_config: {time.perf_counter() - debug_start:.2f}초", flush=True)
    if not config:
        return
    
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(script_dir)

    # 스케줄러(다이제스트 발송)는 읽기만 하므로 잠금 없이 실행
    if not args.schedule and not acquire_crawl_lock(project_root, wait=args.wait_lock):
        sys.exit(1)

    step_start = time.perf_counter()
    archive_root = config.get("archive_root", "archive")
    print(f"[TIME] ArchiveManager: {time.perf_counter() - step_start:.2f}초", flush=True)
    if not os.path.isabs(archive_root):
        archive_root = os.path.abspath(os.path.join(project_root, archive_root))

    raw_dir = config.get("raw_directory", ".raw")
    if not os.path.isabs(raw_dir):
        raw_dir = os.path.abspath(os.path.join(project_root, raw_dir))

    step_start = time.perf_counter()
    archive_mgr = ArchiveManager(archive_root)  # 아카이브 매니저 인스턴스 생성
    print(f"[TIME] ArchiveManager: {time.perf_counter() - step_start:.2f}초", flush=True)
    secret_mgr = init_secret_archive(config, project_root)
    attach_image_stores(config, archive_mgr, secret_mgr)

    step_start = time.perf_counter()
    backfilled_versions = archive_mgr.backfill_crawler_versions()
    print(f"[TIME] backfill_crawler_versions: {time.perf_counter() - step_start:.2f}초", flush=True)
    if backfilled_versions:
        print(f"[+] 기존 아카이브 crawler_version 역채움 완료: {backfilled_versions}건")

    step_start = time.perf_counter()
    duplicate_cleanup_result = archive_mgr.cleanup_duplicate_url_files()
    print(f"[TIME] cleanup_duplicate_url_files: {time.perf_counter() - step_start:.2f}초", flush=True)
    if duplicate_cleanup_result.get("duplicate_groups"):
        print(
            "[+] URL 중복 md 정리 완료 "
            f"(그룹 {duplicate_cleanup_result['duplicate_groups']} / 삭제 {duplicate_cleanup_result['deleted_files']} / "
            f"DB경로갱신 {duplicate_cleanup_result['updated_db_paths']})"
        )
    else:
        print("[+] URL 중복 md 없음")
    print(f"[i] 중복 정리 리포트: {duplicate_cleanup_result.get('report_path')}")

    def _index_local_images_once() -> None:
        roots = [archive_root, raw_dir]
        if args.local_image_root:
            roots.extend(args.local_image_root)
        result = archive_mgr.index_local_images(roots)
        print(
            "[+] 로컬 이미지 인덱싱 완료 "
            f"(스캔 {result['scanned']} / 추가 {result['inserted']} / 갱신 {result['updated']} / 건너뜀 {result['skipped']})"
        )

    # 단건 URL 모드
    if args.url:
        print(f"[*] 단건 URL 처리 모드: {args.url}")

        result = parse_url(args.url, archive_mgr=archive_mgr)

        if not result:
            print("[!] URL 처리 실패")
            return

        post = result["post"]
        platform_type = result["platform_type"]
        media_name = result["media_name"]

        posts = [post]

        # 네이버 블로그인 경우 설정 파일의 내부 링크 옵션 적용
        if platform_type == "NaverBlog":
            naver_config = config.get("platforms", {}).get("naver_blog", {})
            blog_info = next(
                (
                    item for item in naver_config.get("blogs", [])
                    if item.get("blog_id") == media_name
                ),
                {}
            )

            follow_internal_links = bool(
                blog_info.get("follow_internal_links", False)
            ) and not args.no_follow

            if follow_internal_links:
                crawler = NaverBlogCrawler(
                    media_name,
                    rss_url=blog_info.get("rss_url"),
                    request_interval=blog_info.get("request_interval_seconds", 1.0),
                    request_interval_min=blog_info.get(
                        "request_interval_min_seconds",
                        blog_info.get("request_interval_seconds", 1.0)
                    ),
                    request_interval_max=blog_info.get(
                        "request_interval_max_seconds",
                        blog_info.get("request_interval_seconds", 1.0)
                    ),
                    archive_mgr=archive_mgr,
                    crawler_version=CRAWLER_VERSION,
                )

                internal_posts = crawler.crawl_internal_links(
                    seed_urls=[post.get("link", args.url)],
                    max_pages=int(blog_info.get("internal_max_pages", 100)),
                    max_depth=int(blog_info.get("internal_max_depth", 2)),
                    respect_robots=bool(
                        blog_info.get("respect_robots_txt", True)
                    ),
                )

                # 최초 게시물과 내부 링크 게시물 합치기
                posts_by_url = {
                    item.get("link"): item
                    for item in [post] + internal_posts
                    if item.get("link")
                }
                posts = list(posts_by_url.values())

                print(f"[+] 내부 링크 탐색 결과: {len(posts)}개 게시물")

        archive_posts(
            posts,
            archive_mgr,
            platform_type=platform_type,
            media_name=media_name,
            raw_dir=raw_dir,
        )

        if args.index_local_images:
            _index_local_images_once()

        print(f"[+] 단건 URL 아카이브 완료: {len(posts)}개 게시물 처리")
        return

    # URL 목록 단독 모드
    if args.url_list_only:
        list_posts = crawl_naver_url_lists(config, args, archive_mgr, project_root)
        secret_count = sum(1 for p in list_posts if p.get("visibility") == "secret")
        print(f"[+] URL 목록 처리 완료: {len(list_posts)}개 가져옴 (secret {secret_count}개)")
        return

    # 스케줄러 모드
    if args.schedule:
        # 스케쥴러 시작, 만약 즉시 실행을 원할 경우 run_anniversary_digest.py를 별도로 실행
        print("[*] 스케줄러 모드로 실행합니다. 일일 다이제스트가 설정된 시간에 자동으로 발송됩니다.")
        print("[*] 즉시 다이제스트를 발송하려면 run_anniversary_digest.py 스크립트를 별도로 실행하세요.")

        notifier = TelegramNotifier()
        scheduler_config = config.get("scheduler", {}).copy()
        scheduler_config["archive_root"] = archive_root
        scheduler = DailyDigestScheduler(scheduler_config, notifier)
        scheduler.start()
        return

    if args.index_local_images and args.no_archive:
        print("[*] 로컬 이미지 인덱싱 단독 실행")
        _index_local_images_once()
        return

    # Archive Manager에서 "title", "platform", "media_name"이 하나라도 누락된 레코드가 있으면 다시 크롤링
    print(f"[*] 아카이브 무결성 검사 중...")
    incomplete_posts = archive_mgr.get_incomplete_posts()
    if incomplete_posts:
        print(f"[!] 아카이브에 누락된 정보가 있는 레코드가 {len(incomplete_posts)}개 발견되었습니다. 다시 크롤링을 시도합니다.")
        for post in incomplete_posts:
            post = dict(post)  # sqlite3.Row 객체를 일반 딕셔너리로 변환
            print(f"  - URL: {post.get('url')}, Title: {post.get('title')}, Platform: {post.get('platform')}, Media: {post.get('media_name')}")
            parse_url(post.get("url"), archive_mgr=archive_mgr)


    # 크롤링 모드
    print("[*] 크롤링 시작...")
    all_posts: List[Dict] = []
    youtube_videos: List[Dict] = []
    tistory_posts: List[Dict] = []
    naver_posts: List[Dict] = []
    blogger_posts: List[Dict] = []
    mail_result: Dict = {}
    
    # 에러 수집 시작
    error_collector = ErrorCollector()
    
    with error_collector:
        # 각 플랫폼별 크롤링
        if not args.no_archive:
            only = set(args.only or [])
            want = lambda name: not only or name in only

            if want("youtube"):
                youtube_videos = crawl_youtube(config, args, archive_mgr)
                all_posts.extend(youtube_videos)

            if want("naver"):
                naver_posts = crawl_naver_blog(config, args, archive_mgr)
            if want("urllist"):
                naver_posts.extend(crawl_naver_url_lists(config, args, archive_mgr, project_root))
            all_posts.extend(naver_posts)

            if want("blogger"):
                blogger_posts = crawl_blogger(config, args, archive_mgr)
                all_posts.extend(blogger_posts)

            if want("tistory"):
                tistory_posts = crawl_tistory_blogs(config, args, archive_mgr)
                all_posts.extend(tistory_posts)

            if want("github"):
                all_posts.extend(crawl_github_pages(config, args, archive_mgr))

            if want("mail"):
                # 크롤러(Crawler) 일과: 3사(Gmail·Daum·Naver) 받은메일함 .eml 증분 수집
                mail_result = collect_mail(config)

    new_archived_count_youtube = get_number_of_new_archived(youtube_videos)
    new_archived_count_naver = get_number_of_new_archived(naver_posts)
    new_archived_count_tistory = get_number_of_new_archived(tistory_posts)
    new_archived_count_blogger = get_number_of_new_archived(blogger_posts)
    new_archived_total = (
        new_archived_count_youtube + new_archived_count_naver
        + new_archived_count_tistory + new_archived_count_blogger
    )

    print("\n" + "=" * 60)
    print(f"[+] 모든 작업 완료! (총 {len(all_posts)}개 발견 / {new_archived_total}개 추가)")
    print(f"  - YouTube 영상: {len(youtube_videos)}개 발견 / {new_archived_count_youtube}개 추가")
    print(f"  - 네이버 블로그 포스트: {len(naver_posts)}개 발견 / {new_archived_count_naver}개 추가")
    print(f"  - 티스토리 블로그 포스트: {len(tistory_posts)}개 발견 / {new_archived_count_tistory}개 추가")
    print(f"  - Blogger 포스트: {len(blogger_posts)}개 발견 / {new_archived_count_blogger}개 추가")
    if mail_result:
        mail_accounts = mail_result.get("accounts") or {}
        mail_detail = " / ".join(f"{k} {v.get('saved', 0):,}통" for k, v in mail_accounts.items())
        print(f"  - 이메일(.eml): 신규 {mail_result.get('saved', 0):,}통 저장 ({mail_detail})")
    duplicate_metrics = archive_mgr.get_duplicate_url_file_metrics()
    print(
        "  - URL 중복 md 상태: "
        f"중복그룹 {duplicate_metrics['duplicate_groups']} / 중복파일 {duplicate_metrics['duplicate_files']} / "
        f"추적URL {duplicate_metrics['tracked_urls']}"
    )

    if error_collector.has_errors():
        print(f"[!] 에러 {len(error_collector.errors)}개 발생")
    print("=" * 60)
    
    # 에러가 있으면 텔레그램으로 전송 (옵션으로 비활성화 가능)
    if error_collector.has_errors() and not args.no_error_report:
        notifier = TelegramNotifier()
        if notifier.is_configured():
            notifier.send_errors(error_collector.errors)
        else:
            print("[!] 텔레그램이 설정되지 않아 에러를 전송할 수 없습니다.")
        notify_kakao("send_errors", error_collector.errors)
    elif error_collector.has_errors() and args.no_error_report:
        print("[i] 에러 리포팅이 비활성화되어 있으므로 텔레그램으로 전송하지 않습니다.")

    if args.index_local_images:
        _index_local_images_once()


if __name__ == "__main__":
    _ok = False
    try:
        main()
        _ok = True
    except SystemExit as e:
        _ok = e.code in (0, None)
        raise
    except Exception as e:
        print(f"[!] 예기치 않은 오류 발생: {e}")
    finally:
        record_run_finished(_ok)
        notify_kakao("keep_alive")   # 매일 크롤링 때 로그인 만료가 가까우면 연장
