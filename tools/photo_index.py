#!/usr/bin/env python3
"""설정(config.json의 photo_index.media)에 등록된 매체의 사진을 DB에 인덱싱합니다.

- 같은 사진 판별: 파일 내용의 SHA-256. 여러 매체·폴더에 같은 사진이 있으면
  photos 1행 + photo_files 여러 행이 됩니다.
- 비슷한 사진 판별: 지각 해시(pHash, dHash, 64비트). 해밍 거리가 작을수록 비슷합니다.
  (크기 변경·재압축·약한 보정은 거리 0~6 정도, 연사·같은 장면은 10 안팎)
- 매체 식별: 파일시스템 UUID. 다른 경로로 마운트돼도 같은 매체로 인식합니다.
- 다시 실행하면 크기·수정시각이 그대로인 파일은 건너뜁니다. 사라진 파일은 missing=1로 표시합니다.
- 루트 디렉토리("/")와 설정에 없는 경로는 절대 스캔하지 않습니다.

사용법:
    python tools/photo_index.py media                 # 설정된 매체와 연결 상태
    python tools/photo_index.py scan [--media SSD] [--limit N]
    python tools/photo_index.py stats
    python tools/photo_index.py duplicates [--limit 20]   # 같은 사진(SHA-256)이 여러 곳에 있는 것
    python tools/photo_index.py similar [--max-distance 6] [--limit 20]
    python tools/photo_index.py rehash                # 회전·반전 변형 pHash 다시 계산
    python tools/photo_index.py quality               # 선명도·노출 점수 계산 (비슷한 사진 추천용)
"""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PHOTO_INDEX_CONFIG", PROJECT_ROOT / "config.json"))

DEFAULT_EXTENSIONS = [
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".dng", ".cr2", ".nef", ".arw", ".orf", ".rw2",
]
RAW_EXTENSIONS = {".dng", ".cr2", ".nef", ".arw", ".orf", ".rw2"}
SIMILAR_MAX_DISTANCE = 10
DEFAULT_EXCLUDES = ["$RECYCLE.BIN", "System Volume Information", ".Trash-1000", ".Trashes", "lost+found"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,          -- 설정의 이름 (예: SSD)
    fs_uuid TEXT,                       -- 파일시스템 UUID (매체 식별)
    fs_type TEXT,
    label TEXT,
    capacity_bytes INTEGER,
    last_mount_path TEXT,
    last_scan_started_at TEXT,
    last_scan_finished_at TEXT
);

-- 사진 내용 단위 (SHA-256이 같으면 같은 사진)
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT UNIQUE NOT NULL,
    size_bytes INTEGER,
    format TEXT,                        -- JPEG, PNG, HEIF ...
    mime_type TEXT,
    width INTEGER,
    height INTEGER,
    color_mode TEXT,                    -- RGB, L, RGBA ...
    bit_depth INTEGER,
    dpi_x REAL,
    dpi_y REAL,
    has_icc_profile INTEGER,
    is_animated INTEGER,
    frame_count INTEGER,
    orientation INTEGER,                -- EXIF Orientation (1~8)
    taken_at TEXT,                      -- EXIF DateTimeOriginal (+OffsetTimeOriginal)
    digitized_at TEXT,
    exif_modified_at TEXT,
    camera_make TEXT,
    camera_model TEXT,
    lens_make TEXT,
    lens_model TEXT,
    software TEXT,
    artist TEXT,
    copyright TEXT,
    image_description TEXT,
    exposure_time TEXT,                 -- 예: 1/125
    f_number REAL,
    iso INTEGER,
    focal_length REAL,
    focal_length_35mm INTEGER,
    exposure_program INTEGER,
    exposure_bias REAL,
    metering_mode INTEGER,
    flash INTEGER,
    white_balance INTEGER,
    gps_latitude REAL,
    gps_longitude REAL,
    gps_altitude REAL,
    gps_timestamp TEXT,
    phash TEXT,                         -- 64비트 지각 해시 (16진수 16자리)
    phash_variants TEXT,                -- 90/180/270도 회전·좌우반전 등 7가지 변형의 pHash (쉼표 구분)
    dhash TEXT,
    sharpness REAL,                     -- 선명도: 512px 회색조의 라플라시안 분산 (타일 상위 25% 평균)
    clipped_ratio REAL,                 -- 노출: 아주 어둡거나(≤5) 하얗게 날아간(≥250) 픽셀 비율
    brightness REAL,                    -- 평균 밝기 (0~255)
    exif_json TEXT,                     -- 위 컬럼에 없는 EXIF 전체 (태그명: 값)
    error TEXT,                         -- 이미지 해석 실패 사유
    first_indexed_at TEXT,
    analyzed_at TEXT
);

-- 파일 위치 단위 (같은 사진이 여러 곳에 있으면 여러 행)
CREATE TABLE IF NOT EXISTS photo_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER REFERENCES photos(id),
    media_id INTEGER NOT NULL REFERENCES media(id),
    rel_path TEXT NOT NULL,             -- 매체 루트 기준 상대 경로
    file_name TEXT,
    extension TEXT,
    size_bytes INTEGER,
    modified_at TEXT,                   -- 파일시스템 수정 시각 (UTC)
    changed_at TEXT,                    -- 파일시스템 ctime (UTC)
    missing INTEGER DEFAULT 0,          -- 마지막 스캔에서 없으면 1
    first_seen_at TEXT,
    last_seen_at TEXT,
    UNIQUE(media_id, rel_path)
);

-- 사람이 정하는 표시. 사진 내용(sha256) 기준이라 재인덱싱·다른 매체 사본에도 그대로 적용됩니다.
CREATE TABLE IF NOT EXISTS photo_flags (
    sha256 TEXT PRIMARY KEY,
    sensitive INTEGER DEFAULT 0,        -- 1이면 대시보드 목록·썸네일에서 숨김
    note TEXT,
    updated_at TEXT
);

-- pHash 해밍 거리가 SIMILAR_MAX_DISTANCE 이하인 사진 쌍 (회전·반전 변형 포함 최소 거리). a < b.
CREATE TABLE IF NOT EXISTS photo_similar_pairs (
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    distance INTEGER NOT NULL,
    PRIMARY KEY (a, b)
);

CREATE INDEX IF NOT EXISTS idx_photo_files_photo ON photo_files(photo_id);
CREATE INDEX IF NOT EXISTS idx_photos_phash ON photos(phash);
CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_at);
"""

PROMOTED_EXIF = {
    "DateTimeOriginal", "DateTimeDigitized", "DateTime", "OffsetTimeOriginal", "Make", "Model",
    "LensMake", "LensModel", "Software", "Artist", "Copyright", "ImageDescription", "ExposureTime",
    "FNumber", "ISOSpeedRatings", "PhotographicSensitivity", "FocalLength", "FocalLengthIn35mmFilm",
    "ExposureProgram", "ExposureBiasValue", "MeteringMode", "Flash", "WhiteBalance", "Orientation",
    "MakerNote", "UserComment",
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f).get("photo_index", {})
    db = cfg.get("db", "./archive/photo_index.db")
    cfg["db_path"] = (PROJECT_ROOT / db).resolve() if not os.path.isabs(db) else Path(db)
    cfg.setdefault("media", [])
    cfg["extensions"] = {e.lower() for e in cfg.get("extensions", DEFAULT_EXTENSIONS)}
    return cfg


def migrate(conn):
    """예전 DB에 새 컬럼을 추가합니다."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(photos)")}
    for col, typ in (("phash_variants", "TEXT"), ("sharpness", "REAL"), ("clipped_ratio", "REAL"), ("brightness", "REAL")):
        if col not in cols:
            conn.execute(f"ALTER TABLE photos ADD COLUMN {col} {typ}")
    conn.commit()


def connect(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


# ---------------------------------------------------------------- 매체

def device_info(path):
    """경로가 들어 있는 파일시스템의 마운트 지점, UUID, 종류, 라벨."""
    try:
        out = subprocess.run(
            ["findmnt", "-n", "-J", "-o", "TARGET,SOURCE,FSTYPE,UUID,LABEL,SIZE", "--target", str(path)],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        fs = json.loads(out)["filesystems"][0]
        uuid, label = fs.get("uuid"), fs.get("label")
        if not uuid and fs.get("source", "").startswith("/dev/"):
            blk = subprocess.run(["lsblk", "-n", "-o", "UUID,LABEL", fs["source"]],
                                 capture_output=True, text=True, timeout=10).stdout.split()
            uuid = blk[0] if blk else None
            label = label or (blk[1] if len(blk) > 1 else None)
        return {"target": fs.get("target"), "fs_type": fs.get("fstype"), "uuid": uuid, "label": label}
    except Exception:
        return {"target": None, "fs_type": None, "uuid": None, "label": None}


def check_medium(m):
    """매체 설정을 검사해 (스캔 가능 여부, 사유, 장치 정보)를 돌려줍니다."""
    raw = (m.get("path") or "").strip()
    if not raw:
        return False, "path가 비어 있습니다", {}
    path = Path(raw).resolve()
    if str(path) == "/" or path == Path(path.anchor):
        return False, "루트 디렉토리는 인덱싱하지 않습니다", {}
    if not path.is_dir():
        return False, f"연결되어 있지 않습니다 ({path} 없음)", {}
    info = device_info(path)
    if info["target"] == "/" and m.get("allow_root_filesystem") is not True:
        return False, ("이 경로는 루트 파일시스템(SD카드)에 있습니다. 매체가 마운트되지 않은 빈 폴더일 수 있어 "
                       "건너뜁니다 (의도한 것이면 allow_root_filesystem: true)"), info
    want = (m.get("fs_uuid") or "").strip()
    if want and (info["uuid"] or "").lower() != want.lower():
        return False, f"다른 매체가 연결되어 있습니다 (UUID {info['uuid']} ≠ {want})", info
    return True, "", info


def upsert_medium(conn, m, info, path):
    capacity = None
    try:
        st = os.statvfs(path)
        capacity = st.f_blocks * st.f_frsize
    except OSError:
        pass
    conn.execute(
        """INSERT INTO media (name, fs_uuid, fs_type, label, capacity_bytes, last_mount_path)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET fs_uuid=COALESCE(excluded.fs_uuid, fs_uuid),
             fs_type=excluded.fs_type, label=excluded.label, capacity_bytes=excluded.capacity_bytes,
             last_mount_path=excluded.last_mount_path""",
        (m["name"], info.get("uuid") or m.get("fs_uuid"), info.get("fs_type"), info.get("label"), capacity, str(path)),
    )
    return conn.execute("SELECT id FROM media WHERE name = ?", (m["name"],)).fetchone()["id"]


# ---------------------------------------------------------------- 이미지 분석

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _num(v):
    try:
        if isinstance(v, tuple) and len(v) == 2:
            return float(v[0]) / float(v[1]) if v[1] else None
        return float(v)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _text(v):
    if v is None:
        return None
    if isinstance(v, bytes):
        v = v.decode("utf-8", "ignore")
    return str(v).strip("\x00 ").strip() or None


def _exif_date(v, offset=None):
    s = _text(v)
    if not s or s.startswith("0000"):
        return None
    try:
        dt = datetime.strptime(s[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None  # 깨진 값(제어문자 등)은 저장하지 않습니다
    iso = dt.isoformat()
    off = _text(offset)
    if off and len(off) == 6 and off[0] in "+-":
        iso += off
    return iso


def _gps_coord(values, ref):
    try:
        d, m, s = (_num(x) for x in values)
        val = d + m / 60 + s / 3600
        return -val if _text(ref) in ("S", "W") else val
    except Exception:
        return None


def _json_safe(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "ignore")[:200] if len(v) <= 400 else f"<{len(v)} bytes>"
    if isinstance(v, (tuple, list)):
        return [_json_safe(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _json_safe(x) for k, x in v.items()}
    if isinstance(v, Fraction) or type(v).__name__ == "IFDRational":
        return _num(v)
    if isinstance(v, (int, float, str)) or v is None:
        return v
    return str(v)


def _hash_bits_to_hex(bits):
    value = 0
    for b in bits:
        value = (value << 1) | int(b)
    return f"{value:016x}"


_DCT_CACHE = {}


def _phash_of(a, np):
    """32x32 흑백 배열의 pHash: DCT 왼쪽 위 8x8 을 (DC 제외) 중앙값과 비교한 64비트."""
    m = _DCT_CACHE.get(32)
    if m is None:
        k = np.arange(32)
        m = _DCT_CACHE[32] = np.cos(np.pi * (2 * k[None, :] + 1) * k[:, None] / 64)
    low = (m @ a @ m.T)[:8, :8].flatten()
    return _hash_bits_to_hex(low > np.median(low[1:]))


def perceptual_hashes(img, np):
    """(pHash, dHash, 변형 pHash 7개 쉼표 구분).

    변형: 90/180/270도 회전, 좌우반전, 좌우반전+90/180/270도.
    픽셀을 돌려 다시 저장한 사본도 비슷한 사진으로 찾기 위해 씁니다.
    """
    from PIL import Image
    gray = img.convert("L")
    # dHash: 9x8 축소 후 가로로 이웃 비교
    d = np.asarray(gray.resize((9, 8), Image.LANCZOS), dtype=np.int16)
    dhash = _hash_bits_to_hex((d[:, 1:] > d[:, :-1]).flatten())
    a = np.asarray(gray.resize((32, 32), Image.LANCZOS), dtype=np.float64)
    phash = _phash_of(a, np)
    mirrored = np.fliplr(a)
    variants = [np.rot90(a, 1), np.rot90(a, 2), np.rot90(a, 3),
                mirrored, np.rot90(mirrored, 1), np.rot90(mirrored, 2), np.rot90(mirrored, 3)]
    phash_variants = ",".join(_phash_of(np.ascontiguousarray(v), np) for v in variants)
    return phash, dhash, phash_variants


QUALITY_SIZE = 512


def image_quality(img, np):
    """(선명도, 노출 클리핑 비율, 평균 밝기). LLM 없이 계산하는 기술적 품질 지표입니다.

    긴 변을 QUALITY_SIZE 로 맞춘 회색조 이미지에서 라플라시안(이웃 픽셀과의 차이)의 분산을 4x4 타일별로 구해
    상위 25% 타일의 평균을 선명도로 씁니다. 배경이 흐린(아웃포커스) 사진도 초점 맞은 부분 기준으로 평가되고,
    해상도가 다른 사진끼리도 비교할 수 있습니다. 흔들리거나 초점이 나간 사진은 값이 낮습니다.
    """
    from PIL import Image
    gray = img.convert("L")
    w, h = gray.size
    scale = QUALITY_SIZE / max(w, h)
    if scale < 1:
        gray = gray.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
    a = np.asarray(gray, dtype=np.float32)
    clipped = float(((a <= 5) | (a >= 250)).mean())
    brightness = float(a.mean())
    if a.shape[0] < 8 or a.shape[1] < 8:
        return None, clipped, brightness
    lap = (a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:] - 4 * a[1:-1, 1:-1])
    tiles = [t.var() for rows in np.array_split(lap, 4, axis=0) for t in np.array_split(rows, 4, axis=1) if t.size]
    tiles.sort(reverse=True)
    top = tiles[:max(1, len(tiles) // 4)]
    return round(float(sum(top) / len(top)), 2), round(clipped, 4), round(brightness, 1)


def analyze_image(path, ext):
    """파일에서 읽을 수 있는 이미지 정보를 dict로. 실패하면 error에 사유."""
    from PIL import Image, ExifTags
    import numpy as np
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass

    r = {}
    if ext in RAW_EXTENSIONS:
        r["error"] = "RAW 파일: 해시만 저장 (이미지 해석 미지원)"
        return r
    try:
        with Image.open(path) as img:
            r["format"] = img.format
            r["mime_type"] = Image.MIME.get(img.format) if img.format else None
            r["width"], r["height"] = img.size
            r["color_mode"] = img.mode
            r["bit_depth"] = {"1": 1, "L": 8, "P": 8, "RGB": 8, "RGBA": 8, "CMYK": 8, "YCbCr": 8,
                              "I;16": 16, "I": 32, "F": 32}.get(img.mode)
            dpi = img.info.get("dpi")
            if dpi:
                r["dpi_x"], r["dpi_y"] = _num(dpi[0]), _num(dpi[1])
            r["has_icc_profile"] = 1 if img.info.get("icc_profile") else 0
            r["is_animated"] = 1 if getattr(img, "is_animated", False) else 0
            r["frame_count"] = getattr(img, "n_frames", 1)

            exif = img.getexif()
            tags = {}
            for tag_id, val in exif.items():
                tags[ExifTags.TAGS.get(tag_id, f"Tag{tag_id}")] = val
            for ifd_id in (ExifTags.IFD.Exif, ExifTags.IFD.Interop):
                try:
                    for tag_id, val in exif.get_ifd(ifd_id).items():
                        tags[ExifTags.TAGS.get(tag_id, f"Tag{tag_id}")] = val
                except Exception:
                    pass
            gps = {}
            try:
                for tag_id, val in exif.get_ifd(ExifTags.IFD.GPSInfo).items():
                    gps[ExifTags.GPSTAGS.get(tag_id, f"GPS{tag_id}")] = val
            except Exception:
                pass

            r["orientation"] = tags.get("Orientation")
            r["taken_at"] = _exif_date(tags.get("DateTimeOriginal"), tags.get("OffsetTimeOriginal"))
            r["digitized_at"] = _exif_date(tags.get("DateTimeDigitized"), tags.get("OffsetTimeDigitized"))
            r["exif_modified_at"] = _exif_date(tags.get("DateTime"), tags.get("OffsetTime"))
            r["camera_make"] = _text(tags.get("Make"))
            r["camera_model"] = _text(tags.get("Model"))
            r["lens_make"] = _text(tags.get("LensMake"))
            r["lens_model"] = _text(tags.get("LensModel"))
            r["software"] = _text(tags.get("Software"))
            r["artist"] = _text(tags.get("Artist"))
            r["copyright"] = _text(tags.get("Copyright"))
            r["image_description"] = _text(tags.get("ImageDescription"))
            et = tags.get("ExposureTime")
            if et is not None:
                v = _num(et)
                r["exposure_time"] = (f"1/{round(1 / v)}" if v and v < 1 else (f"{v:g}" if v else None))
            r["f_number"] = _num(tags.get("FNumber"))
            iso = tags.get("ISOSpeedRatings", tags.get("PhotographicSensitivity"))
            if isinstance(iso, (tuple, list)):
                iso = iso[0] if iso else None
            r["iso"] = int(iso) if isinstance(iso, (int, float)) else None
            r["focal_length"] = _num(tags.get("FocalLength"))
            r["focal_length_35mm"] = tags.get("FocalLengthIn35mmFilm")
            r["exposure_program"] = tags.get("ExposureProgram")
            r["exposure_bias"] = _num(tags.get("ExposureBiasValue"))
            r["metering_mode"] = tags.get("MeteringMode")
            r["flash"] = tags.get("Flash")
            r["white_balance"] = tags.get("WhiteBalance")
            if gps:
                if "GPSLatitude" in gps:
                    r["gps_latitude"] = _gps_coord(gps["GPSLatitude"], gps.get("GPSLatitudeRef"))
                if "GPSLongitude" in gps:
                    r["gps_longitude"] = _gps_coord(gps["GPSLongitude"], gps.get("GPSLongitudeRef"))
                if "GPSAltitude" in gps:
                    alt = _num(gps["GPSAltitude"])
                    if alt is not None and gps.get("GPSAltitudeRef") in (1, b"\x01"):
                        alt = -alt
                    r["gps_altitude"] = alt
                if "GPSDateStamp" in gps:
                    r["gps_timestamp"] = _text(gps.get("GPSDateStamp"))
            for key in ("orientation", "focal_length_35mm", "exposure_program", "metering_mode", "flash", "white_balance"):
                if not isinstance(r.get(key), int):
                    r[key] = None

            extra = {k: _json_safe(v) for k, v in tags.items() if k not in PROMOTED_EXIF and k != "GPSInfo" and k != "ExifOffset"}
            if gps:
                extra["GPS"] = _json_safe(gps)
            r["exif_json"] = json.dumps(extra, ensure_ascii=False) if extra else None

            img.draft("L", (QUALITY_SIZE, QUALITY_SIZE))  # JPEG은 축소 디코딩으로 훨씬 빠름
            img.load()
            r["phash"], r["dhash"], r["phash_variants"] = perceptual_hashes(img, np)
            r["sharpness"], r["clipped_ratio"], r["brightness"] = image_quality(img, np)
    except Exception as exc:
        r["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return r


PHOTO_COLUMNS = [
    "format", "mime_type", "width", "height", "color_mode", "bit_depth", "dpi_x", "dpi_y",
    "has_icc_profile", "is_animated", "frame_count", "orientation", "taken_at", "digitized_at",
    "exif_modified_at", "camera_make", "camera_model", "lens_make", "lens_model", "software", "artist",
    "copyright", "image_description", "exposure_time", "f_number", "iso", "focal_length",
    "focal_length_35mm", "exposure_program", "exposure_bias", "metering_mode", "flash", "white_balance",
    "gps_latitude", "gps_longitude", "gps_altitude", "gps_timestamp", "phash", "phash_variants", "dhash",
    "sharpness", "clipped_ratio", "brightness", "exif_json", "error",
]


# ---------------------------------------------------------------- 스캔

def iter_files(root, excludes, extensions):
    exclude_set = {e.lower() for e in excludes}
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: print(f"[!] 접근 실패: {e}")):
        dirnames[:] = [d for d in dirnames if d.lower() not in exclude_set and not d.startswith(".")]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext in extensions and not fn.startswith("._"):
                yield Path(dirpath) / fn, ext


def scan_medium(conn, m, cfg, limit=0):
    ok, reason, info = check_medium(m)
    if not ok:
        print(f"[i] {m.get('name')}: 건너뜀 — {reason}")
        return
    root = Path(m["path"]).resolve()
    media_id = upsert_medium(conn, m, info, root)
    started = now_iso()
    conn.execute("UPDATE media SET last_scan_started_at = ? WHERE id = ?", (started, media_id))
    conn.commit()
    excludes = DEFAULT_EXCLUDES + list(m.get("exclude", []))
    print(f"[*] {m['name']} ({root}, UUID {info.get('uuid')}) 스캔 시작")

    known = {
        r["rel_path"]: (r["size_bytes"], r["modified_at"], r["photo_id"])
        for r in conn.execute("SELECT rel_path, size_bytes, modified_at, photo_id FROM photo_files WHERE media_id = ?", (media_id,))
    }
    seen = set()
    stats = defaultdict(int)
    t0 = time.time()
    for n, (path, ext) in enumerate(iter_files(root, excludes, cfg["extensions"]), 1):
        if limit and stats["processed"] >= limit:
            break
        rel = str(path.relative_to(root))
        seen.add(rel)
        try:
            st = path.stat()
        except OSError as exc:
            print(f"[!] {rel}: {exc}")
            stats["errors"] += 1
            continue
        mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")
        ctime = datetime.fromtimestamp(st.st_ctime, timezone.utc).isoformat(timespec="seconds")
        ts = now_iso()
        prev = known.get(rel)
        if prev and prev[0] == st.st_size and prev[1] == mtime and prev[2]:
            conn.execute("UPDATE photo_files SET last_seen_at = ?, missing = 0 WHERE media_id = ? AND rel_path = ?",
                         (ts, media_id, rel))
            stats["unchanged"] += 1
        else:
            try:
                digest = sha256_file(path)
            except OSError as exc:
                print(f"[!] {rel}: {exc}")
                stats["errors"] += 1
                continue
            row = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (digest,)).fetchone()
            if row:
                photo_id = row["id"]
                stats["duplicate_content"] += 1
            else:
                meta = analyze_image(path, ext)
                cols = ["sha256", "size_bytes", "first_indexed_at", "analyzed_at"] + [c for c in PHOTO_COLUMNS if c in meta]
                vals = [digest, st.st_size, ts, ts] + [meta[c] for c in PHOTO_COLUMNS if c in meta]
                cur = conn.execute(f"INSERT INTO photos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
                photo_id = cur.lastrowid
                stats["new_photos"] += 1
                if meta.get("error"):
                    stats["analyze_errors"] += 1
            conn.execute(
                """INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes,
                       modified_at, changed_at, missing, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                   ON CONFLICT(media_id, rel_path) DO UPDATE SET photo_id=excluded.photo_id,
                       size_bytes=excluded.size_bytes, modified_at=excluded.modified_at,
                       changed_at=excluded.changed_at, missing=0, last_seen_at=excluded.last_seen_at""",
                (photo_id, media_id, rel, path.name, ext, st.st_size, mtime, ctime, ts, ts),
            )
            stats["processed"] += 1
        if n % 200 == 0:
            conn.commit()
            rate = n / max(time.time() - t0, 1e-6)
            print(f"[*] {n}개 확인 ({rate:.1f}/초) — 새 사진 {stats['new_photos']}, 같은 내용 {stats['duplicate_content']}, "
                  f"변경없음 {stats['unchanged']}, 오류 {stats['errors']}", flush=True)

    if not limit:
        gone = [rel for rel in known if rel not in seen]
        for rel in gone:
            conn.execute("UPDATE photo_files SET missing = 1 WHERE media_id = ? AND rel_path = ?", (media_id, rel))
        stats["missing"] = len(gone)
        conn.execute("UPDATE media SET last_scan_finished_at = ? WHERE id = ?", (now_iso(), media_id))
    conn.commit()
    print(f"[+] {m['name']} 완료 ({time.time() - t0:.0f}초): " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    return stats["new_photos"] > 0 or stats.get("missing", 0) > 0


# ---------------------------------------------------------------- 조회

def cmd_media(conn, cfg):
    if not cfg["media"]:
        print("[i] config.json의 photo_index.media에 등록된 매체가 없습니다.")
    for m in cfg["media"]:
        ok, reason, info = check_medium(m)
        print(f"- {m.get('name')}: {m.get('path')} UUID={info.get('uuid')} {'연결됨' if ok else '건너뜀: ' + reason}")
    for r in conn.execute("SELECT * FROM media"):
        n = conn.execute("SELECT COUNT(*) FROM photo_files WHERE media_id = ? AND missing = 0", (r["id"],)).fetchone()[0]
        print(f"  DB: {r['name']} 파일 {n}개, 마지막 스캔 완료 {r['last_scan_finished_at']}")


def cmd_stats(conn):
    q = lambda sql: conn.execute(sql).fetchone()[0]
    print(f"사진(고유 내용): {q('SELECT COUNT(*) FROM photos')}")
    print(f"파일: {q('SELECT COUNT(*) FROM photo_files WHERE missing = 0')} (사라짐 {q('SELECT COUNT(*) FROM photo_files WHERE missing = 1')})")
    print(f"여러 곳에 있는 사진: {q('SELECT COUNT(*) FROM (SELECT photo_id FROM photo_files WHERE missing = 0 GROUP BY photo_id HAVING COUNT(*) > 1)')}")
    print(f"촬영일 있음: {q('SELECT COUNT(*) FROM photos WHERE taken_at IS NOT NULL')}, GPS 있음: {q('SELECT COUNT(*) FROM photos WHERE gps_latitude IS NOT NULL')}")
    print(f"해석 실패: {q('SELECT COUNT(*) FROM photos WHERE error IS NOT NULL')}")


def cmd_duplicates(conn, limit):
    rows = conn.execute(
        """SELECT p.id, p.sha256, p.size_bytes, COUNT(*) AS n FROM photos p JOIN photo_files f ON f.photo_id = p.id
           WHERE f.missing = 0 GROUP BY p.id HAVING n > 1 ORDER BY p.size_bytes * (n - 1) DESC LIMIT ?""", (limit,)).fetchall()
    for r in rows:
        print(f"[{r['n']}곳, {r['size_bytes'] / 1e6:.1f}MB] {r['sha256'][:12]}")
        for f in conn.execute("""SELECT m.name, f.rel_path FROM photo_files f JOIN media m ON m.id = f.media_id
                                 WHERE f.photo_id = ? AND f.missing = 0""", (r["id"],)):
            print(f"    {f['name']}:{f['rel_path']}")


def compute_similar_pairs(conn, max_distance=SIMILAR_MAX_DISTANCE):
    """모든 사진 쌍의 pHash 거리(한쪽의 회전·반전 변형 포함 최소값)를 numpy로 비교해
    거리 ≤ max_distance 인 쌍을 photo_similar_pairs 에 다시 채웁니다. (2만 장 기준 약 30초)"""
    import numpy as np
    rows = conn.execute("SELECT id, phash, phash_variants FROM photos WHERE phash IS NOT NULL").fetchall()
    t0 = time.time()
    ids = np.array([r["id"] for r in rows], dtype=np.int64)
    base = np.array([int(r["phash"], 16) for r in rows], dtype=np.uint64)
    q_vals, q_idx = [], []
    for i, r in enumerate(rows):
        for h in [r["phash"]] + (r["phash_variants"] or "").split(","):
            if h:
                q_vals.append(int(h, 16))
                q_idx.append(i)
    q_vals = np.array(q_vals, dtype=np.uint64)
    q_idx = np.array(q_idx, dtype=np.int64)
    best = {}
    for start in range(0, len(q_vals), 1024):
        dist = np.bitwise_count(q_vals[start:start + 1024, None] ^ base[None, :])
        qi, bj = np.nonzero(dist <= max_distance)
        for x, j, dval in zip(q_idx[start + qi], bj, dist[qi, bj]):
            if x == j:
                continue
            a, b = (int(ids[x]), int(ids[j])) if ids[x] < ids[j] else (int(ids[j]), int(ids[x]))
            dval = int(dval)
            if dval < best.get((a, b), 99):
                best[(a, b)] = dval
    conn.execute("DELETE FROM photo_similar_pairs")
    conn.executemany("INSERT INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, ?)",
                     [(a, b, d) for (a, b), d in best.items()])
    conn.commit()
    print(f"[+] 비슷한 사진 쌍 {len(best)}개 계산 ({time.time() - t0:.0f}초, 거리 ≤ {max_distance})")
    return len(best)


def similar_groups(conn, max_distance, allowed_ids=None):
    """photo_similar_pairs 에서 거리 ≤ max_distance 인 쌍으로 묶음 목록(큰 묶음부터).
    allowed_ids 를 주면 그 사진들만 사용합니다 (예: 민감 사진 제외)."""
    if not conn.execute("SELECT 1 FROM photo_similar_pairs LIMIT 1").fetchone():
        if conn.execute("SELECT 1 FROM photos WHERE phash IS NOT NULL LIMIT 1").fetchone():
            compute_similar_pairs(conn)
    parent = {}

    def find(x):
        root = x
        while parent.get(root, root) != root:
            root = parent[root]
        while parent.get(x, x) != root:
            parent[x], x = root, parent[x]
        return root

    linked = set()
    for a, b in conn.execute("SELECT a, b FROM photo_similar_pairs WHERE distance <= ?", (max_distance,)):
        if allowed_ids is not None and (a not in allowed_ids or b not in allowed_ids):
            continue
        linked.add(a)
        linked.add(b)
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    groups = defaultdict(list)
    for pid in linked:
        groups[find(pid)].append(pid)
    return sorted(groups.values(), key=len, reverse=True)


def cmd_similar(conn, max_distance, limit):
    ordered = similar_groups(conn, max_distance)
    print(f"[*] 비슷한 사진 묶음 {len(ordered)}개 (pHash 거리 ≤ {max_distance})")
    for g in ordered[:limit]:
        print(f"- {len(g)}장")
        for pid in g[:10]:
            f = conn.execute("""SELECT m.name, f.rel_path, p.width, p.height, p.taken_at FROM photo_files f
                                JOIN media m ON m.id = f.media_id JOIN photos p ON p.id = f.photo_id
                                WHERE f.photo_id = ? AND f.missing = 0 LIMIT 1""", (pid,)).fetchone()
            if f:
                print(f"    {f['name']}:{f['rel_path']} ({f['width']}x{f['height']}, {f['taken_at'] or '촬영일 없음'})")


def _connected_roots(cfg):
    roots = {}
    for m in cfg["media"]:
        ok, reason, _ = check_medium(m)
        if ok:
            roots[m["name"]] = Path(m["path"]).resolve()
        else:
            print(f"[i] {m.get('name')}: 건너뜀 — {reason}")
    return roots


def _find_source(conn, roots, photo_id):
    for f in conn.execute("""SELECT m.name, f.rel_path FROM photo_files f JOIN media m ON m.id = f.media_id
                             WHERE f.photo_id = ? AND f.missing = 0""", (photo_id,)):
        root = roots.get(f["name"])
        if root and (root / f["rel_path"]).is_file():
            return root / f["rel_path"]
    return None


def _backfill(conn, cfg, limit, where, label, compute):
    """where 조건에 맞는 사진을 연결된 매체에서 다시 읽어 compute(img, np) -> {컬럼: 값} 으로 채웁니다."""
    import numpy as np
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    roots = _connected_roots(cfg)
    rows = conn.execute(f"SELECT p.id FROM photos p WHERE {where} AND p.error IS NULL ORDER BY p.id").fetchall()
    if limit:
        rows = rows[:limit]
    print(f"[*] {label}: 계산할 사진 {len(rows)}장")
    done = failed = no_source = 0
    t0 = time.time()
    for n, r in enumerate(rows, 1):
        path = _find_source(conn, roots, r["id"])
        if path is None:
            no_source += 1
            continue
        try:
            with Image.open(path) as img:
                values = compute(img, np)
            conn.execute(f"UPDATE photos SET {', '.join(k + ' = ?' for k in values)} WHERE id = ?",
                         list(values.values()) + [r["id"]])
            done += 1
        except Exception as exc:
            failed += 1
            print(f"[!] {path}: {type(exc).__name__}: {exc}")
        if n % 500 == 0:
            conn.commit()
            print(f"[*] {n}/{len(rows)} ({n / max(time.time() - t0, 1e-6):.1f}/초) 완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
    conn.commit()
    print(f"[+] 완료 ({time.time() - t0:.0f}초): 계산 {done}, 실패 {failed}, 매체 없음 {no_source}")
    return done


def cmd_rehash(conn, cfg, limit):
    """phash_variants 가 없는 사진만 다시 읽어 pHash/dHash/변형 pHash 를 계산합니다."""
    def compute(img, np):
        img.draft("L", (64, 64))
        ph, dh, pv = perceptual_hashes(img, np)
        return {"phash": ph, "dhash": dh, "phash_variants": pv}
    if _backfill(conn, cfg, limit, "p.phash_variants IS NULL", "pHash", compute):
        compute_similar_pairs(conn)


def cmd_quality(conn, cfg, limit):
    """선명도·노출 점수가 없는 사진만 다시 읽어 계산합니다 (비슷한 사진 추천에 사용)."""
    def compute(img, np):
        img.draft("L", (QUALITY_SIZE, QUALITY_SIZE))
        sharp, clipped, bright = image_quality(img, np)
        return {"sharpness": sharp, "clipped_ratio": clipped, "brightness": bright}
    _backfill(conn, cfg, limit, "p.sharpness IS NULL AND p.phash IS NOT NULL", "선명도", compute)


def best_in_group(rows):
    """비슷한 사진 묶음에서 가장 괜찮은 사진 id (선명도 우선, 노출 클리핑 감점, 해상도 가산).
    점수를 가진 사진이 2장 미만이면 None. rows: id, sharpness, clipped_ratio, width, height 를 가진 행들."""
    scored = [r for r in rows if r["sharpness"] is not None]
    if len(scored) < 2:
        return None
    max_sharp = max(r["sharpness"] for r in scored) or 1.0
    max_px = max((r["width"] or 0) * (r["height"] or 0) for r in scored) or 1

    def score(r):
        return (r["sharpness"] / max_sharp
                - 1.5 * (r["clipped_ratio"] or 0)
                + 0.15 * ((r["width"] or 0) * (r["height"] or 0)) / max_px)
    return max(scored, key=score)["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("media")
    p_scan = sub.add_parser("scan")
    p_scan.add_argument("--media", action="append", help="이 이름의 매체만 (여러 번 가능)")
    p_scan.add_argument("--limit", type=int, default=0, help="새로 처리할 최대 파일 수 (테스트용, 사라진 파일 표시는 생략)")
    sub.add_parser("stats")
    p_dup = sub.add_parser("duplicates")
    p_dup.add_argument("--limit", type=int, default=20)
    p_re = sub.add_parser("rehash", help="회전·반전 변형 pHash 가 없는 사진을 다시 계산")
    p_re.add_argument("--limit", type=int, default=0)
    p_q = sub.add_parser("quality", help="선명도·노출 점수가 없는 사진을 계산 (비슷한 사진 추천용)")
    p_q.add_argument("--limit", type=int, default=0)
    p_sim = sub.add_parser("similar")
    p_sim.add_argument("--max-distance", type=int, default=6)
    p_sim.add_argument("--limit", type=int, default=20)
    sub.add_parser("pairs", help="비슷한 사진 쌍 다시 계산")
    args = parser.parse_args()

    cfg = load_config()
    conn = connect(cfg["db_path"])
    if args.cmd == "media":
        cmd_media(conn, cfg)
    elif args.cmd == "scan":
        targets = [m for m in cfg["media"] if not args.media or m.get("name") in args.media]
        if not targets:
            print("[!] 스캔할 매체가 없습니다. config.json의 photo_index.media를 확인하세요.")
            return 1
        changed = False
        for m in targets:
            changed = bool(scan_medium(conn, m, cfg, args.limit)) or changed
        if changed:
            compute_similar_pairs(conn)
    elif args.cmd == "stats":
        cmd_stats(conn)
    elif args.cmd == "duplicates":
        cmd_duplicates(conn, args.limit)
    elif args.cmd == "rehash":
        cmd_rehash(conn, cfg, args.limit)
    elif args.cmd == "quality":
        cmd_quality(conn, cfg, args.limit)
    elif args.cmd == "pairs":
        compute_similar_pairs(conn)
    elif args.cmd == "similar":
        cmd_similar(conn, args.max_distance, args.limit)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
