#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""네이버 블로그 사진 ↔ 로컬 사진(photo_index.db) pHash 유사도 자동 매칭 + 날짜별 글 링크.

블로그 글의 작성일은 실제로 사진을 찍은 날과 다를 수 있습니다(여행 글·월간 일상 글 등).
이 도구는 각 블로그 글의 본문 사진과 로컬 사진 인덱스(photo_index.db)의 64비트 pHash를
비교해, 같은 사진이 있는 날짜(photos.taken_at 의 YYYY-MM-DD)에 글을 연결합니다.

저장 위치: photo_index.db (archive_index.db 와 분리)
  post_day_links : (post_id, day) 별 자동 매칭 결과. dismissed=1 이면 재스캔해도 부활하지 않습니다.
  post_day_scan  : 글별 처리 캐시(이미지 목록·옵션 서명이 그대로면 다음 실행에서 건너뜀)

프라이버시 원칙
  - 매칭 대상에서 photo_flags.sensitive=1 · hidden=1 사진과 missing=1 파일(살아 있는 파일 없음)은 제외합니다.
  - matched_photo_ids(근거 사진 id)는 관리자 응답에만 내려줍니다. 비관리자 응답에는 사진 id·민감 사진
    정보가 전혀 나가지 않으며, 매칭에 쓴 사진이 나중에 민감/숨김/누락으로 바뀐 링크는 비관리자에게
    자동으로 숨겨집니다.
  - archive_index.db 는 읽기 전용(mode=ro)으로만 조회합니다.
  - photo_index.db 쓰기는 글 묶음 단위의 짧은 트랜잭션(BEGIN IMMEDIATE + busy_timeout)으로만 합니다.

사용법
    python tools/post_day_linker.py --dry-run                 # DB 쓰기 없이 미리보기
    python tools/post_day_linker.py --limit 50 --max-distance 8
    python tools/post_day_linker.py --force                   # 캐시 무시하고 다시 계산
    python tools/post_day_linker.py --platform NaverBlog --max-days 10 --min-count 1
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
_CONTENT_CRAWLER_DIR = PROJECT_ROOT / "content-crawler"
if str(_CONTENT_CRAWLER_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTENT_CRAWLER_DIR))

import photo_index as pix  # noqa: E402  (pHash 계산·DB 연결 설정 공용 헬퍼)
import image_store as ims  # noqa: E402  (로컬 에셋 경로·스티커/프로필 제외 규칙 재사용)

# ⚠️ ImageFile.LOAD_TRUNCATED_IMAGES 전역 설정은 건드리지 않습니다 (기본 False 유지).

DEFAULT_PLATFORM = "NaverBlog"
DEFAULT_MAX_DISTANCE = 8
DEFAULT_MAX_DAYS = 10
DEFAULT_MIN_COUNT = 1
DEFAULT_MATCHED_ID_LIMIT = 10
MAX_IMAGES_PER_POST = 300
DOWNLOAD_TIMEOUT = 10
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
DB_BUSY_TIMEOUT_MS = 60000
DB_CONNECT_TIMEOUT = 60.0
BATCH_COMMIT = 10
JOB_LOCK_PATH = PROJECT_ROOT / ".runtime" / "post_day_links.lock"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".gif", ".webp", ".heic", ".bmp", ".psd"}
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS post_day_links (
    post_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'NaverBlog',
    post_title TEXT,
    post_url TEXT,
    published_at TEXT,
    source TEXT NOT NULL DEFAULT 'auto_phash',
    match_count INTEGER NOT NULL DEFAULT 0,
    best_distance INTEGER,
    matched_photo_ids TEXT NOT NULL DEFAULT '[]',
    all_photo_ids TEXT NOT NULL DEFAULT '[]',
    dismissed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (post_id, day)
);

CREATE INDEX IF NOT EXISTS idx_post_day_links_day ON post_day_links(day, dismissed);
CREATE INDEX IF NOT EXISTS idx_post_day_links_post ON post_day_links(post_id);

CREATE TABLE IF NOT EXISTS post_day_scan (
    post_id INTEGER PRIMARY KEY,
    post_url TEXT,
    platform TEXT,
    signature TEXT,
    status TEXT NOT NULL DEFAULT 'done',     -- done | empty | error
    image_count INTEGER NOT NULL DEFAULT 0,
    hashed_count INTEGER NOT NULL DEFAULT 0,
    matched_days INTEGER NOT NULL DEFAULT 0,
    matched_photos INTEGER NOT NULL DEFAULT 0,
    best_distance INTEGER,
    error TEXT,
    scanned_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_post_day_scan_status ON post_day_scan(status);
"""

SCHEMA_REQUIRED_TABLES = ("post_day_links", "post_day_scan")


class AlreadyRunningError(RuntimeError):
    """다른 실행(대시보드 백그라운드 또는 CLI)이 이미 매칭을 돌리고 있을 때."""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 경로·연결


def _config_json():
    for name in ("config.json",):
        try:
            return json.loads((PROJECT_ROOT / name).read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def archive_root_path():
    env = (os.getenv("MYAGENT_ARCHIVE_ROOT") or "").strip()
    if env:
        p = Path(env)
        return p.resolve() if p.is_absolute() else (PROJECT_ROOT / p).resolve()
    raw = _config_json().get("archive_root") or "./archive"
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def load_paths():
    """기본 경로: photo_index.db(photo_index 설정) · archive_root(config.json) · archive_index.db."""
    try:
        photo_db = Path(pix.load_config()["db_path"])
    except Exception:
        photo_db = PROJECT_ROOT / "archive" / "photo_index.db"
    root = archive_root_path()
    return {"photo_db": photo_db, "archive_root": root, "archive_db": root / "archive_index.db"}


def _connect_ro(db_path):
    """읽기 전용 연결 (없으면 None). archive_index.db · 조회 API 에서 쓰기·마이그레이션을 하지 않습니다."""
    db_path = Path(db_path)
    if not db_path.exists():
        return None
    uri = f"file:{quote(str(db_path))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=DB_CONNECT_TIMEOUT)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}")
    except sqlite3.Error:
        pass
    return conn


def _migrate_schema(conn):
    """구 DB 마이그레이션: post_day_links 에 수동/자동 구분 source 컬럼이 없으면 추가합니다."""
    if not _table_exists(conn, "post_day_links"):
        return
    if "source" not in _columns(conn, "post_day_links"):
        conn.execute("ALTER TABLE post_day_links ADD COLUMN source TEXT NOT NULL DEFAULT 'auto_phash'")


def ensure_schema(conn):
    def _do():
        conn.executescript(SCHEMA)
        _migrate_schema(conn)
        if conn.in_transaction:
            conn.commit()
    pix.with_db_retry(conn, _do)


def _connect_rw(db_path):
    """photo_index.db 쓰기 연결. photo_index.connect 의 잠금 대응(BEGIN IMMEDIATE · 재시도)을 그대로 씁니다."""
    conn = pix.connect(db_path)
    ensure_schema(conn)
    return conn


def _table_exists(conn, name):
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _columns(conn, table):
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


# ---------------------------------------------------------------- 잡 잠금 (중복 실행 방지)


def acquire_job_lock(job="post-day-links"):
    """같은 매칭 작업이 두 번 돌지 않도록 파일 잠금을 잡습니다. 이미 실행 중이면 None.
    fcntl 이 없는 환경(Windows)에서는 잠금 없이 열린 핸들을 돌려줍니다."""
    try:
        JOB_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = open(JOB_LOCK_PATH, "a+")
    except OSError:
        return None
    try:
        import fcntl
    except ImportError:
        return fh
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()} {now_iso()} {job}\n")
        fh.flush()
    except OSError:
        pass
    return fh


def release_job_lock(fh):
    if fh is None:
        return
    try:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except OSError:
        pass


# ---------------------------------------------------------------- 사진 해시 인덱스


def _day_from_taken(value):
    """taken_at 의 앞 10자리 YYYY-MM-DD 를 실제 날짜일 때만 돌려줍니다."""
    if not value:
        return None
    day = str(value).strip()[:10]
    if not _DAY_RE.match(day):
        return None
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def _hex_to_int(value):
    text = str(value or "").strip().lower()
    if len(text) != 16:
        return None
    try:
        return int(text, 16)
    except ValueError:
        return None


def _parse_int_list(value):
    if isinstance(value, (list, tuple)):
        raw = value
    else:
        text = str(value or "").strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            return []
    out = []
    for x in raw if isinstance(raw, list) else []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v not in out:
            out.append(v)
    return out


ELIGIBLE_PHOTOS_SQL = """
SELECT p.id, p.sha256, p.phash, p.phash_variants, p.taken_at
FROM photos p
WHERE p.phash IS NOT NULL AND TRIM(p.phash) <> ''
  AND p.taken_at IS NOT NULL AND TRIM(p.taken_at) <> ''
  AND COALESCE(p.media_type, 'image') = 'image'
  AND EXISTS (
      SELECT 1 FROM photo_files f
      WHERE f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
  )
  AND NOT EXISTS (
      SELECT 1 FROM photo_flags fl
      WHERE fl.sha256 = p.sha256
        AND (COALESCE(fl.sensitive, 0) = 1 OR COALESCE(fl.hidden, 0) = 1)
  )
ORDER BY p.id
"""


def load_eligible_photos(conn):
    """매칭에 쓸 수 있는 로컬 사진: 살아 있는 파일(missing=0)이 있고, 민감·숨김·촬영일 없음이 아닌 사진."""
    if conn is None or not _table_exists(conn, "photos"):
        return []
    try:
        return conn.execute(ELIGIBLE_PHOTOS_SQL).fetchall()
    except sqlite3.OperationalError:
        return []


class PhotoHashIndex:
    """로컬 사진의 pHash(기본 + 회전·반전 변형)를 numpy 배열로 들고 해밍 거리를 계산합니다."""

    def __init__(self, rows):
        import numpy as np
        self._np = np
        self.photo_ids = []
        self.photo_days = []
        values = []
        owners = []
        for row in rows:
            day = _day_from_taken(row["taken_at"] if not isinstance(row, tuple) else row[4])
            if not day:
                continue
            pid = int(row["id"] if not isinstance(row, tuple) else row[0])
            phash_raw = row["phash"] if not isinstance(row, tuple) else row[2]
            variants_raw = row["phash_variants"] if not isinstance(row, tuple) else row[3]
            hashes = []
            for text in [phash_raw] + str(variants_raw or "").split(","):
                v = _hex_to_int(text)
                if v is not None and v not in hashes:
                    hashes.append(v)
            if not hashes:
                continue
            owner = len(self.photo_ids)
            self.photo_ids.append(pid)
            self.photo_days.append(day)
            for v in hashes:
                values.append(v)
                owners.append(owner)
        self.values = np.array(values, dtype=np.uint64)
        self.owners = np.array(owners, dtype=np.int64)

    def __len__(self):
        return len(self.photo_ids)

    def match(self, phash, variants, max_distance):
        """글 사진 1장의 pHash/변형과 로컬 사진을 비교해 {로컬 owner_idx: 최소 거리}."""
        if not len(self.values):
            return {}
        np = self._np
        q = []
        for text in [phash] + str(variants or "").split(","):
            v = _hex_to_int(text)
            if v is not None and v not in q:
                q.append(v)
        if not q:
            return {}
        q_arr = np.array(q, dtype=np.uint64)
        best = {}
        chunk_size = 50000
        for start in range(0, len(self.values), chunk_size):
            chunk = self.values[start:start + chunk_size]
            dist = np.bitwise_count(chunk[None, :] ^ q_arr[:, None])
            qi, hi = np.nonzero(dist <= int(max_distance))
            if not len(qi):
                continue
            for d, owner in zip(dist[qi, hi], self.owners[start + hi]):
                owner = int(owner)
                d = int(d)
                if owner not in best or d < best[owner]:
                    best[owner] = d
        return best


# ---------------------------------------------------------------- 블로그 사진 → pHash


def extract_image_urls(images_raw):
    """posts.images (JSON 문자열/리스트)에서 본문 사진 URL 을 꺼내 중복을 지웁니다."""
    if images_raw is None:
        return []
    if isinstance(images_raw, str):
        text = images_raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = [text] if text.startswith(("http://", "https://")) else []
    else:
        data = images_raw
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    urls = []
    seen = set()
    for item in data:
        url = ""
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()
        elif isinstance(item, str):
            url = item.strip()
        if not url or not url.startswith(("http://", "https://")):
            continue
        if not ims.is_content_image(url):
            continue
        ident = ims.image_identity(url)
        if ident in seen:
            continue
        seen.add(ident)
        urls.append(url)
    return urls


def local_assets_for_post(archive_root, platform, media_name, post_url):
    """ImageStore 가 저장한 로컬 에셋(manifest.json → 파일)을 읽습니다. 없으면 폴더의 이미지 파일을 씁니다."""
    try:
        store = ims.ImageStore(str(archive_root))
        folder = store.post_dir(platform or "", media_name or "", post_url or "")
    except Exception:
        return [], []
    manifest = {}
    manifest_path = folder / "manifest.json"
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = {str(k): str(v) for k, v in loaded.items() if isinstance(v, str)}
        except Exception:
            manifest = {}
    assets = []
    for ident, name in manifest.items():
        if Path(name).name != name:
            continue
        path = folder / name
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
            assets.append((ident, path))
    if not assets and folder.is_dir():
        try:
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
                    assets.append((None, path))
        except OSError:
            pass
    return folder, assets


def _hash_pil_image(img):
    import numpy as np
    try:
        img.draft("L", (pix.QUALITY_SIZE, pix.QUALITY_SIZE))   # photo_index 스캔과 같은 축소 디코딩 크기
    except Exception:
        pass
    return pix.perceptual_hashes(img, np)


def hash_image_path(path):
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(path) as img:
        return _hash_pil_image(img)


def hash_image_bytes(data):
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(io.BytesIO(data)) as img:
        return _hash_pil_image(img)


def download_image_bytes(url, session, referer="", timeout=DOWNLOAD_TIMEOUT, max_bytes=MAX_DOWNLOAD_BYTES):
    """http(s) 본문 이미지를 안전하게 받아 옵니다: 스티커·프로필 제외 규칙, 후보 주소 순서, 시간·크기 상한."""
    if not ims.is_content_image(url):
        return None
    headers = {"Referer": referer} if referer else {}
    for candidate in ims.candidate_urls(url):
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https"):
            continue
        try:
            resp = session.get(candidate, headers=headers, timeout=timeout, stream=True)
        except Exception:
            continue
        try:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if resp.status_code != 200 or not ctype.startswith("image/"):
                continue
            buf = bytearray()
            too_large = False
            try:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        too_large = True
                        break
            except Exception:
                continue
            if too_large:
                continue
            if buf:
                return bytes(buf)
        finally:
            try:
                resp.close()
            except Exception:
                pass
    return None


def _new_session():
    import requests
    session = requests.Session()
    session.headers.update(ims.HEADERS)
    return session


def collect_post_image_hashes(post, archive_root, session=None, timeout=DOWNLOAD_TIMEOUT,
                              max_bytes=MAX_DOWNLOAD_BYTES, max_images=MAX_IMAGES_PER_POST):
    """글 1개의 이미지를 로컬 에셋 우선으로 읽고, 없는 것은 http(s)로 받아 pHash 를 계산합니다.

    반환: {"hashes": [(phash, variants), ...], "candidates": n, "failed": n, "local": n, "downloaded": n}
    """
    urls = extract_image_urls(post["images"] if "images" in post.keys() else "")
    platform = post["platform"] if "platform" in post.keys() and post["platform"] else DEFAULT_PLATFORM
    media_name = post["media_name"] if "media_name" in post.keys() and post["media_name"] else ""
    post_url = post["url"] if "url" in post.keys() else ""
    _, local_assets = local_assets_for_post(archive_root, platform, media_name, post_url)

    hashes = []
    seen = set()
    local_idents = set()
    candidates = 0
    failed = 0
    local_done = 0
    downloaded = 0

    for ident, path in local_assets:
        if len(hashes) >= max_images:
            break
        candidates += 1
        try:
            ph, _dh, pv = hash_image_path(path)
        except Exception:
            failed += 1
            continue
        if ident:
            local_idents.add(ident)
        if ph not in seen:
            seen.add(ph)
            hashes.append((ph, pv))
        local_done += 1

    # 로컬 manifest 가 없어 파일만으로 채운 경우에는 이미 로컬 사진이 있으므로 원격을 또 받지 않습니다.
    if any(ident is None for ident, _ in local_assets) and local_done > 0:
        return {"hashes": hashes, "candidates": candidates, "failed": failed,
                "local": local_done, "downloaded": downloaded}

    if urls and len(hashes) < max_images:
        if session is None:
            session = _new_session()
        referer = "https://blog.naver.com/" if "naver" in (post_url or "") else (post_url or "")
        for url in urls:
            if len(hashes) >= max_images:
                break
            ident = ims.image_identity(url)
            if ident in local_idents:
                continue
            candidates += 1
            data = download_image_bytes(url, session, referer=referer, timeout=timeout, max_bytes=max_bytes)
            if data is None:
                failed += 1
                continue
            try:
                ph, _dh, pv = hash_image_bytes(data)
            except Exception:
                failed += 1
                continue
            if ph not in seen:
                seen.add(ph)
                hashes.append((ph, pv))
            downloaded += 1

    return {"hashes": hashes, "candidates": candidates, "failed": failed,
            "local": local_done, "downloaded": downloaded}


# ---------------------------------------------------------------- 매칭·집계


def build_day_links(post, matched_best, index, *, max_days=DEFAULT_MAX_DAYS,
                    min_count=DEFAULT_MIN_COUNT, matched_id_limit=DEFAULT_MATCHED_ID_LIMIT):
    """사진별 최소 거리 {owner_idx: distance} → 날짜별 링크 목록(상위 max_days개)."""
    by_day = defaultdict(list)
    for owner, dist in matched_best.items():
        if owner < 0 or owner >= len(index.photo_ids):
            continue
        by_day[index.photo_days[owner]].append((int(dist), int(index.photo_ids[owner])))
    links = []
    for day, pairs in by_day.items():
        pairs.sort(key=lambda x: (x[0], x[1]))
        if len(pairs) < min_count:
            continue
        ids = [pid for _d, pid in pairs]
        links.append({
            "day": day,
            "match_count": len(pairs),
            "best_distance": pairs[0][0],
            "matched_photo_ids": ids[:matched_id_limit],
            "all_photo_ids": ids,
        })
    links.sort(key=lambda x: (x["best_distance"], -x["match_count"], x["day"]))
    return links[:max_days]


def _post_signature(post, platform, max_distance, max_days, min_count):
    payload = {
        "url": post["url"] if "url" in post.keys() else "",
        "platform": (post["platform"] if "platform" in post.keys() and post["platform"] else platform),
        "media_name": post["media_name"] if "media_name" in post.keys() else "",
        "images": post["images"] if "images" in post.keys() else "",
        "max_distance": int(max_distance),
        "max_days": int(max_days),
        "min_count": int(min_count),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _apply_updates(conn, updates, now):
    """글 묶음의 링크·처리 캐시를 한 트랜잭션 안에서 반영합니다."""
    for u in updates:
        post = u["post"]
        post_id = int(post["id"])
        platform = post["platform"] if "platform" in post.keys() and post["platform"] else DEFAULT_PLATFORM
        title = post["title"] if "title" in post.keys() else None
        url = post["url"] if "url" in post.keys() else None
        published = None
        if "published_date" in post.keys() and post["published_date"]:
            published = post["published_date"]
        elif "created_at" in post.keys():
            published = post["created_at"]

        existing = conn.execute(
            "SELECT day, source, dismissed FROM post_day_links WHERE post_id = ?", (post_id,)
        ).fetchall()
        existing_map = {r["day"]: (r["source"] or "auto_phash", int(r["dismissed"] or 0)) for r in existing}
        new_days = {l["day"] for l in u["links"]}

        for day, (source, dismissed) in existing_map.items():
            if source == "auto_phash" and not dismissed and day not in new_days:
                conn.execute("DELETE FROM post_day_links WHERE post_id = ? AND day = ?", (post_id, day))

        for link in u["links"]:
            day = link["day"]
            if existing_map.get(day, ("", 0))[0] == "manual":
                continue   # 사람이 직접 붙인 링크는 자동 매칭이 덮어쓰지 않습니다
            conn.execute(
                """INSERT INTO post_day_links
                       (post_id, day, platform, post_title, post_url, published_at, source,
                        match_count, best_distance, matched_photo_ids, all_photo_ids, dismissed, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'auto_phash', ?, ?, ?, ?, 0, ?)
                   ON CONFLICT(post_id, day) DO UPDATE SET
                       platform = excluded.platform,
                       post_title = excluded.post_title,
                       post_url = excluded.post_url,
                       published_at = excluded.published_at,
                       source = excluded.source,
                       match_count = excluded.match_count,
                       best_distance = excluded.best_distance,
                       matched_photo_ids = excluded.matched_photo_ids,
                       all_photo_ids = excluded.all_photo_ids,
                       updated_at = excluded.updated_at""",
                (post_id, day, platform, title, url, published,
                 int(link["match_count"]), int(link["best_distance"]),
                 json.dumps(link["matched_photo_ids"], ensure_ascii=False),
                 json.dumps(link["all_photo_ids"], ensure_ascii=False), now),
            )

        scan = u["scan"]
        conn.execute(
            """INSERT INTO post_day_scan
                   (post_id, post_url, platform, signature, status, image_count, hashed_count,
                    matched_days, matched_photos, best_distance, error, scanned_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(post_id) DO UPDATE SET
                   post_url = excluded.post_url,
                   platform = excluded.platform,
                   signature = excluded.signature,
                   status = excluded.status,
                   image_count = excluded.image_count,
                   hashed_count = excluded.hashed_count,
                   matched_days = excluded.matched_days,
                   matched_photos = excluded.matched_photos,
                   best_distance = excluded.best_distance,
                   error = excluded.error,
                   scanned_at = excluded.scanned_at,
                   updated_at = excluded.updated_at""",
            (post_id, url, platform, scan["signature"], scan["status"], int(scan["image_count"]),
             int(scan["hashed_count"]), int(scan["matched_days"]), int(scan["matched_photos"]),
             scan["best_distance"], scan.get("error"), scan["scanned_at"], now),
        )


def _load_archive_posts(archive_db, platform):
    conn = _connect_ro(archive_db)
    if conn is None:
        raise FileNotFoundError(f"archive_index.db 를 찾을 수 없습니다: {archive_db}")
    try:
        if not _table_exists(conn, "posts"):
            raise RuntimeError("archive_index.db 에 posts 테이블이 없습니다")
        cols = _columns(conn, "posts")
        wanted = ("id", "title", "url", "platform", "media_name", "published_date", "created_at", "images")
        select_parts = [name if name in cols else f"NULL AS {name}" for name in wanted]
        where = []
        params = []
        if "platform" in cols:
            where.append("platform = ?")
            params.append(platform)
        if "is_hidden" in cols:
            where.append("COALESCE(is_hidden, 0) = 0")
        if "title" in cols:
            where.append("title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')")
        sql = f"SELECT {', '.join(select_parts)} FROM posts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id ASC"
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def run_matching(photo_db=None, archive_db=None, archive_root=None, *,
                 platform=DEFAULT_PLATFORM, max_distance=DEFAULT_MAX_DISTANCE,
                 limit=0, force=False, max_days=DEFAULT_MAX_DAYS, min_count=DEFAULT_MIN_COUNT,
                 dry_run=False, batch_commit=BATCH_COMMIT, progress=None,
                 session=None, timeout=DOWNLOAD_TIMEOUT, max_bytes=MAX_DOWNLOAD_BYTES,
                 max_images=MAX_IMAGES_PER_POST, matched_id_limit=DEFAULT_MATCHED_ID_LIMIT,
                 use_job_lock=True, echo=True):
    """블로그 글 사진과 로컬 사진을 pHash 로 비교해 post_day_links 를 갱신합니다.

    반환: 실행 통계 dict. dry_run=True 이면 DB 를 쓰지 않고 미리보기만 합니다.
    """
    if not isinstance(max_distance, int) or isinstance(max_distance, bool) or not 0 <= max_distance <= 64:
        raise ValueError("max_distance 는 0~64 사이 정수여야 합니다")
    limit = max(0, int(limit or 0))
    max_days = max(1, min(int(max_days or DEFAULT_MAX_DAYS), 100))
    min_count = max(1, int(min_count or DEFAULT_MIN_COUNT))
    batch_commit = max(1, int(batch_commit or BATCH_COMMIT))

    if photo_db is None or archive_db is None or archive_root is None:
        defaults = load_paths()
        photo_db = photo_db or defaults["photo_db"]
        archive_db = archive_db or defaults["archive_db"]
        archive_root = archive_root or defaults["archive_root"]
    photo_db = Path(photo_db)
    archive_db = Path(archive_db)
    archive_root = Path(archive_root)

    stats = {
        "dry_run": bool(dry_run), "platform": platform, "max_distance": max_distance,
        "max_days": max_days, "min_count": min_count, "force": bool(force),
        "started_at": now_iso(), "finished_at": None,
        "candidate_total": 0, "total": 0, "processed": 0, "skipped": 0,
        "matched_links": 0, "matched_posts": 0, "error_count": 0,
        "image_count": 0, "hashed_count": 0, "downloaded_count": 0, "local_count": 0,
        "current_post_id": None, "current_title": None, "errors": [],
    }
    previews = []

    def emit(**kw):
        stats.update(kw)
        if progress is not None:
            try:
                progress(dict(stats))
            except Exception:
                pass

    def log(message):
        if echo:
            print(message, flush=True)

    posts = _load_archive_posts(archive_db, platform)
    emit(candidate_total=len(posts))

    job_lock = None
    if use_job_lock and not dry_run:
        job_lock = acquire_job_lock()
        if job_lock is None:
            raise AlreadyRunningError("블로그 사진-날짜 매칭이 이미 실행 중입니다.")
    conn = None
    try:
        if dry_run:
            conn = _connect_ro(photo_db)
            if conn is None:
                raise FileNotFoundError(f"photo_index.db 를 찾을 수 없습니다: {photo_db}")
        else:
            conn = _connect_rw(photo_db)

        if not _table_exists(conn, "photos"):
            raise RuntimeError("photo_index.db 에 photos 테이블이 없습니다")

        # 처리 캐시: 글의 이미지 목록·옵션 서명이 그대로이고 status 가 done/empty 면 건너뜁니다.
        scan_cache = {}
        if not dry_run and _table_exists(conn, "post_day_scan"):
            for r in conn.execute("SELECT post_id, signature, status FROM post_day_scan").fetchall():
                scan_cache[int(r["post_id"])] = (r["signature"], r["status"])

        pending = []
        skipped = 0
        for post in posts:
            pid = int(post["id"])
            sig = _post_signature(post, platform, max_distance, max_days, min_count)
            if not dry_run and not force:
                cached = scan_cache.get(pid)
                if cached and cached[0] == sig and cached[1] in ("done", "empty"):
                    skipped += 1
                    continue
            pending.append((post, sig))
        if limit:
            pending = pending[:limit]
        emit(total=len(pending), skipped=skipped)
        log(f"[*] {platform}: 대상 글 {len(posts)}개 · 처리 {len(pending)}개 · 건너뜀 {skipped}개"
            + (f" · 한도 {limit}" if limit else "") + (" (미리보기 — DB 쓰기 없음)" if dry_run else ""))

        index = PhotoHashIndex(load_eligible_photos(conn))
        log(f"[*] 매칭할 로컬 사진 {len(index)}장 (촬영일 있고 살아 있는 파일 · 제외 대상 제외)")
        if index is None or len(index) == 0:
            log("[!] 매칭할 로컬 사진이 없습니다.")

        session_obj = session
        if session_obj is None and any(extract_image_urls(p["images"]) for p, _ in pending):
            session_obj = _new_session()

        updates = []
        processed = 0
        for post, sig in pending:
            pid = int(post["id"])
            title = post["title"] or "(제목 없음)"
            emit(current_post_id=pid, current_title=title)
            try:
                analysis = collect_post_image_hashes(
                    post, archive_root, session=session_obj, timeout=timeout,
                    max_bytes=max_bytes, max_images=max_images,
                )
                hashes = analysis["hashes"]
                matched_best = {}
                for phash, variants in hashes:
                    hits = index.match(phash, variants, max_distance)
                    for owner, dist in hits.items():
                        if owner not in matched_best or dist < matched_best[owner]:
                            matched_best[owner] = dist
                links = build_day_links(
                    post, matched_best, index, max_days=max_days,
                    min_count=min_count, matched_id_limit=matched_id_limit,
                )

                if hashes:
                    status = "done"
                    err = None
                elif analysis["candidates"] > 0 and analysis["failed"] >= analysis["candidates"]:
                    status = "error"
                    err = "이미지를 가져오지 못했습니다"
                else:
                    status = "empty"
                    err = None

                if status == "error":
                    stats["error_count"] += 1
                    if len(stats["errors"]) < 20:
                        stats["errors"].append({"post_id": pid, "title": title, "error": err})

                processed += 1
                stats["processed"] = processed
                stats["image_count"] += int(analysis["candidates"])
                stats["hashed_count"] += len(hashes)
                stats["local_count"] += int(analysis["local"])
                stats["downloaded_count"] += int(analysis["downloaded"])
                stats["matched_links"] += len(links)
                if links:
                    stats["matched_posts"] += 1

                scan = {
                    "signature": sig, "status": status,
                    "image_count": int(analysis["candidates"]),
                    "hashed_count": len(hashes),
                    "matched_days": len(links),
                    "matched_photos": len(matched_best),
                    "best_distance": min(matched_best.values()) if matched_best else None,
                    "error": err, "scanned_at": now_iso(),
                }

                if dry_run:
                    if links:
                        day_text = ", ".join(
                            f"{l['day']}({l['match_count']}장·거리 {l['best_distance']})" for l in links
                        )
                        previews.append({"post_id": pid, "title": title, "url": post["url"], "links": links})
                        log(f"  [{processed}/{len(pending)}] #{pid} {title} → {day_text}")
                    else:
                        log(f"  [{processed}/{len(pending)}] #{pid} {title} → 매칭 없음 "
                            f"(이미지 {len(hashes)}장 해시)")
                else:
                    updates.append({"post": post, "links": links, "scan": scan})
                    if len(updates) >= batch_commit:
                        now = now_iso()
                        batch = updates
                        updates = []
                        pix.with_db_retry(conn, lambda b=batch: _apply_updates(conn, b, now),
                                          immediate=True, commit=True)
                    if processed % 25 == 0 or links:
                        day_text = ", ".join(f"{l['day']}({l['match_count']}장)" for l in links[:3])
                        if len(links) > 3:
                            day_text += " …"
                        log(f"  [{processed}/{len(pending)}] #{pid} {title} → "
                            + (day_text if links else "매칭 없음"))
                emit(processed=processed, matched_links=stats["matched_links"],
                     matched_posts=stats["matched_posts"], error_count=stats["error_count"],
                     hashed_count=stats["hashed_count"])
            except Exception as exc:   # 글 하나의 실패가 전체를 멈추지 않게
                processed += 1
                stats["processed"] = processed
                stats["error_count"] += 1
                err_text = f"{type(exc).__name__}: {exc}"[:300]
                if len(stats["errors"]) < 20:
                    stats["errors"].append({"post_id": pid, "title": title, "error": err_text})
                log(f"  [!] #{pid} {title}: {err_text}")
                if not dry_run:
                    scan = {
                        "signature": sig, "status": "error", "image_count": 0, "hashed_count": 0,
                        "matched_days": 0, "matched_photos": 0, "best_distance": None,
                        "error": err_text, "scanned_at": now_iso(),
                    }
                    updates.append({"post": post, "links": [], "scan": scan})
                emit(processed=processed, error_count=stats["error_count"])

        if not dry_run and updates:
            now = now_iso()
            batch = updates
            updates = []
            pix.with_db_retry(conn, lambda: _apply_updates(conn, batch, now),
                              immediate=True, commit=True)

        stats["finished_at"] = now_iso()
        if dry_run:
            stats["previews"] = previews
        emit(finished_at=stats["finished_at"], current_post_id=None, current_title=None)
        log(f"[+] 완료: 처리 {processed}개, 매칭 글 {stats['matched_posts']} · 링크 {stats['matched_links']}건, "
            f"오류 {stats['error_count']}개")
        return stats
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        release_job_lock(job_lock)


# ---------------------------------------------------------------- 조회·해제 API 용 공용 함수


def _photo_row_ids(row):
    ids = _parse_int_list(row["all_photo_ids"]) if "all_photo_ids" in row.keys() else []
    if not ids:
        ids = _parse_int_list(row["matched_photo_ids"]) if "matched_photo_ids" in row.keys() else []
    return ids


def _filter_safe_rows(conn, rows):
    """비관리자 응답용: 매칭 근거 사진이 지금도 살아 있고 민감·숨김 아닌 링크만 남깁니다.
    수동 링크(source='manual')는 사진 매칭이 아니므로 사진 상태와 무관하게 공개합니다."""
    all_ids = set()
    row_ids = []
    for row in rows:
        ids = _photo_row_ids(row)
        row_ids.append(ids)
        all_ids.update(ids)
    safe_ids = set()
    if all_ids and _table_exists(conn, "photos"):
        id_list = sorted(all_ids)
        try:
            for start in range(0, len(id_list), 500):
                chunk = id_list[start:start + 500]
                marks = ",".join("?" * len(chunk))
                q = (
                    "SELECT p.id FROM photos p "
                    "WHERE p.id IN (" + marks + ") "
                    "AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND COALESCE(f.missing, 0) = 0) "
                    "AND NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 "
                    "AND (COALESCE(fl.sensitive, 0) = 1 OR COALESCE(fl.hidden, 0) = 1))"
                )
                safe_ids.update(int(r[0]) for r in conn.execute(q, chunk).fetchall())
        except sqlite3.Error:
            safe_ids = set()
    out = []
    for row, ids in zip(rows, row_ids):
        source = (row["source"] or "auto_phash") if "source" in row.keys() else "auto_phash"
        if source == "manual":
            out.append(row)
        elif ids and all(pid in safe_ids for pid in ids):
            out.append(row)
    return out


def _link_dict(row, include_photo_ids=False):
    published = None
    if "published_at" in row.keys() and row["published_at"]:
        published = str(row["published_at"])[:10]
    item = {
        "post_id": int(row["post_id"]),
        "day": row["day"],
        "platform": row["platform"] or DEFAULT_PLATFORM,
        "title": row["post_title"] or "",
        "url": row["post_url"] or "",
        "published_at": published,
        "source": row["source"] or "auto_phash",
        "match_count": int(row["match_count"] or 0),
        "best_distance": int(row["best_distance"]) if row["best_distance"] is not None else None,
    }
    if include_photo_ids:
        item["matched_photo_ids"] = _parse_int_list(row["matched_photo_ids"])
    return item


def list_day_links(photo_db, day, *, include_photo_ids=False, admin_view=False):
    """날짜(YYYY-MM-DD)에 연결된 글 목록. dismissed=1 은 제외합니다.
    admin_view=False(비관리자)면 근거 사진이 지금도 공개 가능한 링크만 돌려주고 사진 id 는 넣지 않습니다."""
    conn = _connect_ro(photo_db)
    if conn is None:
        return []
    try:
        if not _table_exists(conn, "post_day_links"):
            return []
        rows = conn.execute(
            """SELECT * FROM post_day_links
               WHERE day = ? AND COALESCE(dismissed, 0) = 0
               ORDER BY COALESCE(best_distance, 999) ASC, match_count DESC, post_id ASC""",
            (day,),
        ).fetchall()
        if not rows:
            return []
        kept = rows if admin_view else _filter_safe_rows(conn, rows)
        return [_link_dict(r, include_photo_ids=bool(include_photo_ids) and bool(admin_view)) for r in kept]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def list_day_link_dates(photo_db, start_day, end_day, *, admin_view=False):
    """기간 안에 연결 글이 있는 날짜 목록과 날짜별 글 수."""
    conn = _connect_ro(photo_db)
    if conn is None:
        return {"dates": [], "counts": {}}
    try:
        if not _table_exists(conn, "post_day_links"):
            return {"dates": [], "counts": {}}
        rows = conn.execute(
            """SELECT * FROM post_day_links
               WHERE day BETWEEN ? AND ? AND COALESCE(dismissed, 0) = 0
               ORDER BY day ASC""",
            (start_day, end_day),
        ).fetchall()
        if not rows:
            return {"dates": [], "counts": {}}
        kept = rows if admin_view else _filter_safe_rows(conn, rows)
        counts = Counter(r["day"] for r in kept)
        return {"dates": sorted(counts), "counts": {d: int(counts[d]) for d in sorted(counts)}}
    except sqlite3.Error:
        return {"dates": [], "counts": {}}
    finally:
        conn.close()


def _like_escape(value):
    """LIKE 패턴에서 % · _ · \\ 를 글자 그대로 찾도록 이스케이프합니다 (ESCAPE '\\' 와 함께 사용)."""
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def naver_post_url(text):
    """검색어가 네이버 블로그 글 주소면 DB에 저장되는 형태(https://blog.naver.com/<아이디>/<글번호>)로, 아니면 ''.

    모바일(m.) 주소, PostView 주소, ?뒤 추적 값이 붙은 공유 주소, https:// 없는 주소를 모두 받습니다.
    """
    value = str(text or "").strip()
    if not value or re.search(r"\s", value):
        return ""
    if not re.match(r"https?://", value, re.I):
        value = "https://" + value
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    if host not in ("blog.naver.com", "m.blog.naver.com"):
        return ""
    path = [p for p in parts.path.split("/") if p]
    if path and path[0].lower() in ("postview.naver", "postview.nhn"):
        params = parse_qs(parts.query)
        path = [(params.get("blogId") or [""])[0], (params.get("logNo") or [""])[0]]
    if len(path) < 2 or not re.fullmatch(r"[A-Za-z0-9_-]+", path[0]) or not re.fullmatch(r"[0-9]{6,20}", path[1]):
        return ""
    return f"https://blog.naver.com/{path[0]}/{path[1]}"


def _search_tokens(query, max_tokens=6):
    """검색어를 공백 기준 토큰으로 나눕니다. 비어 있으면 [] ."""
    tokens = []
    for raw in re.split(r"\s+", str(query or "").strip()):
        token = raw.strip()
        if token and token not in tokens:
            tokens.append(token[:60])
        if len(tokens) >= max_tokens:
            break
    return tokens


def _archive_post_row(archive_db, post_id):
    """archive_index.db(읽기 전용)에서 수동 링크할 글 한 건을 찾습니다. 숨김 글과 없는 글은 None."""
    conn = _connect_ro(archive_db)
    if conn is None:
        return None
    try:
        if not _table_exists(conn, "posts"):
            return None
        cols = _columns(conn, "posts")
        wanted = ("id", "title", "url", "platform", "media_name", "published_date", "created_at")
        parts = [name if name in cols else f"NULL AS {name}" for name in wanted]
        where = ["id = ?"]
        if "is_hidden" in cols:
            where.append("COALESCE(is_hidden, 0) = 0")
        row = conn.execute(
            f"SELECT {', '.join(parts)} FROM posts WHERE {' AND '.join(where)}", (int(post_id),)
        ).fetchone()
        return row
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()


def _search_snippet(text, tokens, span=60):
    """본문에서 첫 검색어 주변만 잘라 미리보기로 돌려줍니다."""
    body = re.sub(r"\s+", " ", str(text or "")).strip()
    if not body:
        return ""
    low = body.lower()
    pos = -1
    for token in tokens:
        p = low.find(token.lower())
        if p >= 0 and (pos < 0 or p < pos):
            pos = p
    if pos < 0:
        return body[:span * 2].strip() + ("…" if len(body) > span * 2 else "")
    start = max(0, pos - span // 2)
    end = min(len(body), pos + span)
    return ("…" if start > 0 else "") + body[start:end].strip() + ("…" if end < len(body) else "")


def search_archive_posts(archive_db, photo_db, query, day, limit=25):
    """키워드로 archive_index.db 의 블로그 글·컨텐츠를 찾아, 그 날짜에 이미 연결됐는지 표시합니다.

    - 제목·키워드·태그·URL·설명(comment)·본문(post_bodies) 안에서 공백으로 나눈 모든 단어를 찾습니다 (AND).
    - 네이버 블로그 글 주소를 넣으면 그 글만 찾습니다 (본문에 그 주소를 인용한 다른 글은 제외).
    - 숨김(is_hidden=1) 글과 제목 없는 글은 제외합니다. archive_index.db 는 읽기 전용입니다.
    - 모든 값은 SQLite 파라미터 바인딩으로 넘기고, 반환 필드는 화면 표시용 값만 고릅니다.
    """
    tokens = _search_tokens(query)
    if not tokens:
        return []
    try:
        limit = max(1, min(int(limit), 30))
    except (TypeError, ValueError):
        limit = 25
    conn = _connect_ro(archive_db)
    if conn is None:
        return []
    try:
        if not _table_exists(conn, "posts"):
            return []
        cols = _columns(conn, "posts")
        if "id" not in cols:
            return []
        has_bodies = _table_exists(conn, "post_bodies") and _table_exists(conn, "posts")
        wanted = ("id", "title", "url", "platform", "media_name", "published_date", "created_at",
                  "keywords", "tags", "comment")
        parts = [f"p.{name}" if name in cols else f"NULL AS {name}" for name in wanted]
        parts.append("b.body AS body" if has_bodies else "NULL AS body")
        join = "LEFT JOIN post_bodies b ON b.url = p.url" if has_bodies else ""
        fields = [name for name in ("title", "keywords", "tags", "comment", "media_name") if name in cols]
        where = []
        params = []
        exact_url = naver_post_url(query) if "url" in cols else ""
        if exact_url:
            where.append("p.url = ?")
            params.append(exact_url)
        for token in ([] if exact_url else tokens):
            like = f"%{_like_escape(token)}%"
            ors = []
            for name in fields:
                ors.append(f"p.{name} LIKE ? ESCAPE '\\'")
                params.append(like)
            if "url" in cols:
                ors.append("p.url LIKE ? ESCAPE '\\'")
                params.append(like)
            if has_bodies:
                ors.append("b.body LIKE ? ESCAPE '\\'")
                params.append(like)
            if ors:
                where.append("(" + " OR ".join(ors) + ")")
        if "title" in cols:
            where.append("p.title IS NOT NULL AND p.title NOT IN ('', 'untitled', '제목 없음')")
        if "is_hidden" in cols:
            where.append("COALESCE(p.is_hidden, 0) = 0")
        sql = f"SELECT {', '.join(parts)} FROM posts p {join}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += (" ORDER BY datetime(COALESCE(NULLIF(p.published_date, ''), NULLIF(p.published_date, 'None'), "
                "p.created_at)) DESC, p.id DESC LIMIT ?")
        rows = conn.execute(sql, [*params, limit]).fetchall()
        if not rows:
            return []
        linked = {}
        post_ids = [int(r["id"]) for r in rows]
        pconn = _connect_ro(photo_db)
        if pconn is not None:
            try:
                if _table_exists(pconn, "post_day_links"):
                    marks = ",".join("?" * len(post_ids))
                    lrows = pconn.execute(
                        f"SELECT post_id, source FROM post_day_links WHERE day = ? AND COALESCE(dismissed, 0) = 0 "
                        f"AND post_id IN ({marks})",
                        [day, *post_ids],
                    ).fetchall()
                    linked = {int(r["post_id"]): (r["source"] or "auto_phash") for r in lrows}
            except sqlite3.Error:
                linked = {}
            finally:
                pconn.close()
        out = []
        for row in rows:
            published = row["published_date"] or row["created_at"]
            snippet = _search_snippet(row["body"], tokens)
            if not snippet:
                fallback = row["keywords"] or row["tags"] or row["comment"] or ""
                snippet = str(fallback)[:120]
            pid = int(row["id"])
            out.append({
                "post_id": pid,
                "title": row["title"] or "",
                "url": row["url"] or "",
                "platform": row["platform"] or "",
                "published_at": str(published)[:10] if published else None,
                "snippet": snippet,
                "already_linked": pid in linked,
            })
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def add_manual_day_link(photo_db, archive_db, day, post_id):
    """사람이 고른 글을 그 날짜에 수동 연결합니다 (source='manual', dismissed=0).

    이미 같은 (post_id, day) 가 있으면 수동으로 덮어씁니다(해제했던 링크도 다시 살아납니다).
    자동 재스캔은 source='manual' 행을 덮어쓰거나 지우지 않습니다.
    글을 찾지 못하면(또는 숨김 글) None.
    """
    valid_day = _day_from_taken(day)
    if not valid_day:
        return None
    try:
        post_id = int(post_id)
    except (TypeError, ValueError):
        return None
    if post_id <= 0:
        return None
    row = _archive_post_row(archive_db, post_id)
    if row is None:
        return None
    platform = (row["platform"] if "platform" in row.keys() and row["platform"] else DEFAULT_PLATFORM)
    title = row["title"] if "title" in row.keys() else ""
    url = row["url"] if "url" in row.keys() else ""
    published = None
    if "published_date" in row.keys() and row["published_date"]:
        published = row["published_date"]
    elif "created_at" in row.keys():
        published = row["created_at"]
    photo_db = Path(photo_db)
    conn = _connect_rw(photo_db)
    try:
        def _do():
            conn.execute(
                """INSERT INTO post_day_links
                       (post_id, day, platform, post_title, post_url, published_at, source,
                        match_count, best_distance, matched_photo_ids, all_photo_ids, dismissed, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'manual', 0, NULL, '[]', '[]', 0, ?)
                   ON CONFLICT(post_id, day) DO UPDATE SET
                       platform = excluded.platform,
                       post_title = excluded.post_title,
                       post_url = excluded.post_url,
                       published_at = excluded.published_at,
                       source = 'manual',
                       dismissed = 0,
                       updated_at = excluded.updated_at""",
                (post_id, valid_day, platform, title, url, published, now_iso()),
            )
            return conn.execute(
                "SELECT * FROM post_day_links WHERE post_id = ? AND day = ?", (post_id, valid_day)
            ).fetchone()
        saved = pix.with_db_retry(conn, _do, immediate=True, commit=True)
        if saved is None:
            return None
        return _link_dict(saved, include_photo_ids=False)
    finally:
        conn.close()


def dismiss_link(photo_db, post_id, day):
    """잘못 붙은 링크를 dismissed=1 로 표시합니다(재스캔해도 부활 방지). 있으면 True."""
    photo_db = Path(photo_db)
    if not photo_db.exists():
        return False
    conn = _connect_rw(photo_db)
    try:
        def _do():
            cur = conn.execute(
                "UPDATE post_day_links SET dismissed = 1, updated_at = ? WHERE post_id = ? AND day = ?",
                (now_iso(), int(post_id), day),
            )
            return cur.rowcount
        changed = pix.with_db_retry(conn, _do, immediate=True, commit=True)
        return bool(changed)
    finally:
        conn.close()


def scan_summary(photo_db):
    """마지막 스캔 요약(대시보드 상태 표시용)."""
    conn = _connect_ro(photo_db)
    if conn is None:
        return {}
    try:
        if not _table_exists(conn, "post_day_scan"):
            return {}
        row = conn.execute(
            """SELECT COUNT(*) AS scanned_posts,
                      COALESCE(SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END), 0) AS done,
                      COALESCE(SUM(CASE WHEN status = 'empty' THEN 1 ELSE 0 END), 0) AS empty,
                      COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) AS errors,
                      COALESCE(SUM(matched_days), 0) AS matched_days,
                      MAX(scanned_at) AS last_scanned_at
               FROM post_day_scan"""
        ).fetchone()
        out = {
            "scanned_posts": int(row["scanned_posts"] or 0),
            "done": int(row["done"] or 0),
            "empty": int(row["empty"] or 0),
            "errors": int(row["errors"] or 0),
            "matched_days": int(row["matched_days"] or 0),
            "last_scanned_at": row["last_scanned_at"],
        }
        if _table_exists(conn, "post_day_links"):
            lrow = conn.execute(
                """SELECT COUNT(*) AS active_links,
                          COUNT(DISTINCT CASE WHEN COALESCE(dismissed, 0) = 0 THEN day END) AS active_days,
                          SUM(CASE WHEN COALESCE(dismissed, 0) = 1 THEN 1 ELSE 0 END) AS dismissed
                   FROM post_day_links"""
            ).fetchone()
            out.update({
                "active_links": int(lrow["active_links"] or 0),
                "active_days": int(lrow["active_days"] or 0),
                "dismissed": int(lrow["dismissed"] or 0),
            })
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


# ---------------------------------------------------------------- CLI


def _build_arg_parser():
    parser = argparse.ArgumentParser(
        description="네이버 블로그 사진 ↔ 로컬 사진 pHash 자동 매칭 · 날짜별 글 링크(post_day_links)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dry-run", action="store_true", help="DB 에 쓰지 않고 매칭 결과만 미리 보기")
    parser.add_argument("--limit", type=int, default=0, help="이번 실행에서 처리할 최대 글 수 (기본 0=모두)")
    parser.add_argument("--max-distance", type=int, default=DEFAULT_MAX_DISTANCE,
                        help=f"64비트 pHash 해밍 거리 임계값 (기본 {DEFAULT_MAX_DISTANCE}, 0~64)")
    parser.add_argument("--max-days", type=int, default=DEFAULT_MAX_DAYS,
                        help=f"글 하나에서 연결할 최대 날짜 수 (기본 {DEFAULT_MAX_DAYS})")
    parser.add_argument("--min-count", type=int, default=DEFAULT_MIN_COUNT,
                        help=f"날짜별 최소 매칭 사진 수 (기본 {DEFAULT_MIN_COUNT})")
    parser.add_argument("--platform", default=DEFAULT_PLATFORM, help=f"대상 플랫폼 (기본 {DEFAULT_PLATFORM})")
    parser.add_argument("--force", action="store_true", help="이미 처리한 글도 캐시를 무시하고 다시 계산")
    parser.add_argument("--no-lock", action="store_true", help="다른 실행과 겹쳐도 파일 잠금을 잡지 않음(테스트용)")
    return parser


def main(argv=None):
    args = _build_arg_parser().parse_args(argv)
    if not 0 <= args.max_distance <= 64:
        print("[!] --max-distance 는 0~64 사이여야 합니다.", file=sys.stderr)
        return 2
    if args.limit < 0 or args.max_days < 1 or args.min_count < 1:
        print("[!] --limit 는 0 이상, --max-days·--min-count 는 1 이상이어야 합니다.", file=sys.stderr)
        return 2
    try:
        stats = run_matching(
            platform=args.platform, max_distance=args.max_distance, limit=args.limit,
            force=args.force, max_days=args.max_days, min_count=args.min_count,
            dry_run=args.dry_run, use_job_lock=not args.no_lock,
        )
        return 0 if stats.get("error_count", 0) == 0 else 1
    except AlreadyRunningError as exc:
        print(f"[i] {exc}")
        return 0
    except Exception as exc:
        print(f"[!] 실패: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
