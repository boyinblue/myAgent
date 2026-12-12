# -*- coding: utf-8 -*-
"""아카이브 사진 로컬 보관

포스트의 본문 사진을 원본 크기로 내려받아 archive/assets/ 아래에 저장하고,
md 파일 끝에 사진 목록(갤러리)을 넣습니다.

- 저장 위치: archive/assets/<platform>/<media>/<post-key>/NN.<ext>
  (post-key는 글 URL의 마지막 부분이라 제목이 바뀌어도 그대로입니다)
- 같은 폴더의 manifest.json에 "원래 주소 → 파일" 대응을 기록해 다시 받지 않습니다.
- 스티커, 프로필 사진, 링크 미리보기, 지도 썸네일 같은 장식 이미지는 받지 않습니다.
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import requests

GALLERY_START = "<!-- archive-images:start -->"
GALLERY_END = "<!-- archive-images:end -->"

# 본문 사진이 아닌 것으로 보는 호스트/경로
_SKIP_HOSTS = {
    "storep-phinf.pstatic.net",      # 스티커
    "blogpfthumb-phinf.pstatic.net",  # 프로필 사진
    "ssl.pstatic.net",               # 아이콘
    "dthumb-phinf.pstatic.net",      # 링크 미리보기
    "simg.pstatic.net",              # 지도 썸네일
    "maps.google.co.kr",
    "maps.googleapis.com",
    "shopping-phinf.pstatic.net",
    "musicmeta-phinf.pstatic.net",
    "bookthumb-phinf.pstatic.net",
    "blogthumb.pstatic.net",         # 대표 사진 썸네일 (본문 사진과 중복)
}
_ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp"}
_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/bmp": ".bmp",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def _url_of(item) -> str:
    if isinstance(item, dict):
        return str(item.get("url") or "").strip()
    return str(item or "").strip()


def is_content_image(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = urlparse(url).netloc.lower()
    if host in _SKIP_HOSTS:
        return False
    return True


def image_identity(url: str) -> str:
    """같은 사진의 다른 크기 주소를 하나로 묶는 키 (호스트+경로)."""
    parsed = urlparse(url)
    path = parsed.path
    if "googleusercontent.com" in parsed.netloc or "bp.blogspot.com" in parsed.netloc:
        path = re.sub(r"/(s\d+[^/]*|w\d+-h\d+[^/]*)/", "/", path)
    return f"{parsed.netloc.lower()}{path}"


def candidate_urls(url: str) -> List[str]:
    """원본에 가까운 크기부터 시도할 주소 목록."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    candidates: List[str] = []

    if host.endswith("pstatic.net"):
        candidates += [f"{base}?type=w966", f"{base}?type=w2", base]
    elif "googleusercontent.com" in host or "bp.blogspot.com" in host:
        candidates.append(re.sub(r"/(s\d+[^/]*|w\d+-h\d+[^/]*)/", "/s0/", url, count=1))
    elif host.endswith("daumcdn.net") and "fname=" in parsed.query:
        fname = parse_qs(parsed.query).get("fname", [""])[0]
        if fname:
            candidates.append(unquote(fname))
    candidates.append(url)
    if parsed.query and base not in candidates:
        candidates.append(base)

    seen, ordered = set(), []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


def post_key(post_url: str) -> str:
    parsed = urlparse(post_url or "")
    parts = [p for p in parsed.path.split("/") if p]
    key = parts[-1] if parts else parsed.netloc
    key = re.sub(r"\.html?$", "", key)
    if "logNo=" in (parsed.query or ""):
        key = parse_qs(parsed.query).get("logNo", [key])[0]
    key = re.sub(r"[^0-9A-Za-z._-]+", "_", unquote(key))[:80]
    return key or "post"


def _safe(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", text or "unknown")[:60] or "unknown"


class ImageStore:
    def __init__(
        self,
        archive_root: str,
        delay: float = 0.1,
        timeout: int = 20,
        max_images_per_post: int = 300,
        max_bytes: int = 30 * 1024 * 1024,
    ):
        self.archive_root = Path(archive_root).resolve()
        self.assets_root = self.archive_root / "assets"
        self.delay = delay
        self.timeout = timeout
        self.max_images_per_post = max_images_per_post
        self.max_bytes = max_bytes
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.stats = {"downloaded": 0, "cached": 0, "failed": 0, "bytes": 0}

    # ---------- 경로 ----------
    def post_dir(self, platform: str, media: str, post_url: str) -> Path:
        return self.assets_root / _safe(platform) / _safe(media) / post_key(post_url)

    def _load_manifest(self, folder: Path) -> Dict[str, str]:
        try:
            return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_manifest(self, folder: Path, manifest: Dict[str, str]) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ---------- 다운로드 ----------
    def _fetch(self, url: str, referer: str) -> Optional[requests.Response]:
        headers = {"Referer": referer} if referer else {}
        for candidate in candidate_urls(url):
            try:
                resp = self.session.get(candidate, headers=headers, timeout=self.timeout, stream=True)
            except Exception:
                continue
            content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if resp.status_code == 200 and content_type.startswith("image/"):
                return resp
            resp.close()
        return None

    def _ext_for(self, url: str, content_type: str) -> str:
        ext = _CONTENT_TYPE_EXT.get(content_type)
        if ext:
            return ext
        ext = os.path.splitext(urlparse(url).path)[1].lower()
        return ext if ext in _ALLOWED_EXTS else ".jpg"

    def download_post_images(self, post_url: str, platform: str, media: str, images: Iterable) -> List[Path]:
        """본문 사진을 내려받고 (이미 받은 건 건너뜀) 저장된 파일 목록을 순서대로 돌려줍니다."""
        urls: List[str] = []
        seen = set()
        for item in images or []:
            url = _url_of(item)
            if not is_content_image(url):
                continue
            ident = image_identity(url)
            if ident in seen:
                continue
            seen.add(ident)
            urls.append(url)
        urls = urls[: self.max_images_per_post]
        if not urls:
            return []

        folder = self.post_dir(platform, media, post_url)
        manifest = self._load_manifest(folder)
        referer = "https://blog.naver.com/" if "naver" in (post_url or "") else (post_url or "")
        files: List[Path] = []
        changed = False

        for index, url in enumerate(urls, start=1):
            ident = image_identity(url)
            cached = manifest.get(ident)
            if cached and (folder / cached).exists():
                files.append(folder / cached)
                self.stats["cached"] += 1
                continue

            resp = self._fetch(url, referer)
            if resp is None:
                self.stats["failed"] += 1
                continue
            content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            name = f"{index:03d}{self._ext_for(url, content_type)}"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            size = 0
            try:
                with open(target, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise ValueError("too large")
                        f.write(chunk)
            except Exception:
                target.unlink(missing_ok=True)
                self.stats["failed"] += 1
                continue
            finally:
                resp.close()

            manifest[ident] = name
            changed = True
            files.append(target)
            self.stats["downloaded"] += 1
            self.stats["bytes"] += size
            if self.delay:
                time.sleep(self.delay)

        if changed:
            self._save_manifest(folder, manifest)
        return files

    # ---------- md 갤러리 ----------
    @staticmethod
    def write_gallery(md_path: str, files: List[Path]) -> bool:
        """md 끝에 사진 목록을 넣거나 바꿉니다. 바뀌었으면 True."""
        path = Path(md_path)
        if not path.exists():
            return False
        text = path.read_text(encoding="utf-8")
        start = text.find(GALLERY_START)
        if start != -1:
            end = text.find(GALLERY_END, start)
            end = end + len(GALLERY_END) if end != -1 else len(text)
            text = text[:start].rstrip() + text[end:]
        if files:
            lines = [GALLERY_START, "", "## 사진", ""]
            for file in files:
                rel = os.path.relpath(file, path.parent).replace(os.sep, "/")
                lines.append(f"![]({rel})")
            lines += ["", GALLERY_END]
            new_text = text.rstrip() + "\n\n" + "\n".join(lines) + "\n"
        else:
            new_text = text.rstrip() + "\n"
        if new_text == path.read_text(encoding="utf-8"):
            return False
        path.write_text(new_text, encoding="utf-8")
        return True

    @staticmethod
    def has_gallery(md_path: str) -> bool:
        try:
            return GALLERY_START in Path(md_path).read_text(encoding="utf-8")
        except Exception:
            return False

    def store_for_post(self, md_path: str, post_url: str, platform: str, media: str, images: Iterable) -> int:
        files = self.download_post_images(post_url, platform, media, images)
        self.write_gallery(md_path, files)
        return len(files)
