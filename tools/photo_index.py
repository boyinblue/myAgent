#!/usr/bin/env python3
"""설정(config.json의 photo_index.media)에 등록된 매체의 사진을 DB에 인덱싱합니다.

- 같은 사진 판별: 파일 내용의 SHA-256. 여러 매체·폴더에 같은 사진이 있으면
  photos 1행 + photo_files 여러 행이 됩니다.
- 비슷한 사진 판별: 지각 해시(pHash, dHash, 64비트). 해밍 거리가 작을수록 비슷합니다.
  (크기 변경·재압축·약한 보정은 거리 0~6 정도, 연사·같은 장면은 10 안팎)
- 매체 식별: 파일시스템 UUID. 다른 경로로 마운트돼도 같은 매체로 인식합니다.
- 다시 실행하면 크기·수정시각이 그대로인 파일은 건너뜁니다. 사라진 파일은 DB에서 지웁니다.
  (휴지통 .photo_trash 에서 되돌리기를 기다리는 파일만 missing=1 로 남겨 둡니다)
- 루트 디렉토리("/")와 설정에 없는 경로는 절대 스캔하지 않습니다.

사용법:
    python tools/photo_index.py media                 # 설정된 매체와 연결 상태
    python tools/photo_index.py scan [--media SSD] [--limit N]
    python tools/photo_index.py stats
    python tools/photo_index.py duplicates [--limit 20]   # 같은 사진(SHA-256)이 여러 곳에 있는 것
    python tools/photo_index.py similar [--max-distance 6] [--limit 20]
    python tools/photo_index.py rehash                # 회전·반전 변형 pHash 다시 계산
    python tools/photo_index.py trash                 # 정리한 묶음 목록 (되돌리기는 대시보드에서)
    python tools/photo_index.py purge-trash [--days 30] [--yes]   # 오래된 정리 파일 완전 삭제
    (동영상도 함께 인덱싱합니다: ffprobe 로 길이·해상도·촬영 시각, ffmpeg 로 미리보기 장면)
    python tools/photo_index.py transcode             # HEVC·AVI 등 동영상의 브라우저용 H.264 변환본
                                                      # (scan 이 끝나면 별도 백그라운드 작업으로 자동 시작, 로그 logs/video_transcode.log)
    python tools/photo_index.py thumbs [--workers 3]   # 미리보기 썸네일 미리 만들기 (scan 끝에 자동 실행)
    python tools/photo_index.py quality               # 선명도·노출 점수 계산 (비슷한 사진 추천용)
    python tools/photo_index.py fill-exif-dates [--media SSD] [--dry-run] [--limit N]
                                                      # 파일 이름에 시각이 있는데 촬영일(EXIF)이 없는 사진의
                                                      # 원본 파일에 그 시각을 써 넣기 (JPEG·PNG·WebP, 픽셀은 그대로)
                                                      # 이름은 20190823_212041·2019-08-01-15-07-42·"2024-05-10 14-30-22" 모두 읽습니다
    python tools/photo_index.py backfill-unix-dates [--dry-run] [--limit N]
                                                      # 촬영일(taken_at)이 비어 있는 카카오톡 등 유닉스 타임스탬프
                                                      # 파일 이름(kakaotalk_1404707634212.jpg)을 KST 시각으로 DB 에 채움
                                                      # (이미 촬영일이 있는 사진은 덮어쓰지 않음)
    python tools/photo_index.py backfill-yymmdd-dates [--dry-run] [--limit N]
                                                      # 촬영일(taken_at)이 비어 있는 YYMMDD 앞자리 파일 이름
                                                      # (230615_어쩌고.jpg)을 날짜만(YYYY-MM-DD, 시각 없음)으로 DB 에 채움
                                                      # (이미 촬영일이 있는 사진은 덮어쓰지 않음)
    python tools/photo_index.py backfill-filename-time-dates [--dry-run] [--limit N]
                                                      # 촬영일(taken_at)이 비어 있는 파일 이름의 시각(4자리 연도·
                                                      # 유닉스·_YYMMDD_HHMMSS_mmm·YY-MM-DD-HH-MM-SS-mmm·
                                                      # Untitled_DDMMYYYY_HHMMSS·YYMMDDHHMMSS 앞자리)을
                                                      # 시각까지(ISO)로 DB 에 채움 (이미 촬영일이 있는 사진은 덮어쓰지 않음)
    python tools/photo_index.py backfill-exif-modified-dates [--dry-run] [--limit N]
                                                      # 촬영일(taken_at)이 비어 있는 사진의 EXIF 수정시각
                                                      # (exif_modified_at, DateTime 306)으로 시각까지 채움
                                                      # (1970·0000 등 시계 미설정 값은 건너뜀)
    python tools/photo_index.py backfill-pokemon-tags [--dry-run] [--limit N]
                                                      # 파일 경로·AI 분석 결과에 포켓몬고 흔적이 있는 사진에 '포켓몬고' 태그 붙이기
    python tools/photo_index.py scan-codes [--dry-run] [--limit N] [--recheck]
                                                      # OpenCV·zxing-cpp 로 바코드·QR 검출 + text_in_image 쿠폰 문구 판정 → 시스템 태그
                                                      # (검사 결과는 photo_code_scan 에 캐시, 기본은 후보 우선·증분)
    python tools/photo_index.py reprocess-raw [--dry-run] [--limit N]
                                                      # 오류로 남은 RAW 사진을 짝 JPG(없으면 내장 미리보기로 생성)·
                                                      # 내장 미리보기로 다시 해석하고, 새로 만든 짝 JPG 도 인덱싱
                                                      # (RAW 는 짝 JPG 가 없으면 인덱싱 때 자동 생성: tools/raw_preview.py)
    python tools/photo_index.py mark-old [--apply]    # 설정한 해(hide_until_year, 예전 이름 sensitive_until_year)까지의 사진을 모두 숨김 사진으로
    python tools/photo_index.py hide-rules list       # 폴더 키워드 자동 숨김 규칙 목록 (로컬 DB 전용)
    python tools/photo_index.py hide-rules add <키워드> [--tag <태그>]
    python tools/photo_index.py hide-rules apply [--dry-run]
    python tools/photo_index.py hide-rules remove <키워드>

스캔이 사람 손 없이 처리한 일(위의 EXIF 채우기, 오래된 사진 숨김 지정, 사진이 없어져 DB에서 지운 파일)은
photo_auto_log 표와 logs/photo_auto.log 에 남습니다 (대시보드 🛠 사진 관리 → 📜 자동 처리 히스토리).
"""

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from collections import deque
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import disks
import photo_date_tags as pdt
import photo_system_tags as pst
import raw_preview
import staff_hold
import disk_detach  # 💾 디스크 안전 분리 — drain(draining/unmounting) 중에는 새 작업을 멈춥니다

# ⚠️ ImageFile.LOAD_TRUNCATED_IMAGES 는 기본값(False) 그대로 둡니다 — 잘린 사진은 분석 때 OSError 로 잡혀
#    photos.error·파일손상 태그가 붙어야 손상 감지가 흐려지지 않습니다.
#    잘린 사진의 썸네일만 make_thumbnail 이 allow_truncated_images() 로 잠깐 허용해 보이는 부분을 복구합니다.

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PHOTO_INDEX_CONFIG", PROJECT_ROOT / "config.json"))
SCAN_LOCK = PROJECT_ROOT / ".runtime" / "photo_scan.lock"
THUMB_DIR = PROJECT_ROOT / ".runtime" / "photo_thumbs"
THUMB_SIZES = {"s": 320, "l": 1600, "x": 4096}   # x: 상세보기에서 확대할 때만 만듦
THUMB_QUALITY = {"s": 82, "l": 88, "x": 90}
VIDEO_COMPAT_DIR = PROJECT_ROOT / ".runtime" / "video_compat"   # 브라우저용 H.264 변환본
VIDEO_COMPAT_MAX_BYTES = 20 * 1024 ** 3                           # 변환본 캐시 상한 (넘으면 오래 안 본 것부터 삭제)
SCAN_LOG = PROJECT_ROOT / "logs" / "photo_scan.log"
# 동영상 변환은 몇 시간 걸릴 수 있어 스캔과 따로 잠급니다 (변환은 DB를 바꾸지 않고 .runtime/video_compat 에 파일만 씀)
TRANSCODE_LOCK = PROJECT_ROOT / ".runtime" / "video_transcode.lock"
TRANSCODE_LOG = PROJECT_ROOT / "logs" / "video_transcode.log"
TRANSCODE_UNIT = "myagent-video-transcode"


def acquire_scan_lock(job="scan"):
    """스캔·재계산이 동시에 두 번 돌지 않도록 하는 잠금. 잡으면 파일 핸들, 이미 실행 중이면 None.
    잠금 파일에는 "pid 시작시각 작업" 을 적어, 화면이 어떤 작업(scan·thumbs 등)이 도는지 알 수 있게 합니다.
    (fcntl 이 없는 Windows 에서는 잠금 없이 진행)"""
    return _acquire_lock(SCAN_LOCK, job)


def acquire_transcode_lock():
    """동영상 변환이 동시에 두 번 돌지 않도록 하는 잠금 (스캔 잠금과 별개)."""
    return _acquire_lock(TRANSCODE_LOCK, "transcode")


def _acquire_lock(path, job):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        import fcntl
    except ImportError:
        return fh
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')} {job}\n")
    fh.flush()
    return fh


def scan_job():
    """다른 프로세스가 스캔 잠금을 잡고 있으면 {"job": 작업, "since": 시작시각}, 아니면 None.
    (작업 이름이 없는 예전 잠금 파일은 프로세스 명령줄에서 찾고, 못 찾으면 scan 으로 봅니다)"""
    return _lock_holder(SCAN_LOCK)


def transcode_job():
    """동영상 변환이 실행 중이면 {"job": "transcode", "since": 시작시각, "progress": 마지막 진행 줄}, 아니면 None."""
    job = _lock_holder(TRANSCODE_LOCK)
    if job is not None:
        job["progress"] = _last_progress_line(TRANSCODE_LOG)
    return job


def _last_progress_line(log_path):
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4096))
            lines = [l for l in fh.read().decode("utf-8", "replace").splitlines() if l.startswith("[")]
    except OSError:
        return None
    return lines[-1] if lines else None


def _lock_holder(path):
    if not path.exists():
        return None
    try:
        import fcntl
    except ImportError:
        return None
    with open(path, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            fh.seek(0)
            parts = fh.read().split()
            job = parts[2] if len(parts) > 2 else _job_from_cmdline(parts[0] if parts else None)
            return {"job": job, "since": parts[1] if len(parts) > 1 else None}
        fcntl.flock(fh, fcntl.LOCK_UN)
    return None


def _job_from_cmdline(pid):
    """photo_index.py 프로세스의 하위 명령(scan·transcode 등). 알 수 없으면 scan."""
    try:
        args = Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        i = next(i for i, a in enumerate(args) if a.endswith("photo_index.py"))
        return args[i + 1] or "scan"
    except (OSError, ValueError, TypeError, StopIteration, IndexError):
        return "scan"


def scan_running():
    """다른 프로세스가 스캔 잠금을 잡고 있으면 True."""
    return scan_job() is not None


DEFAULT_EXTENSIONS = [
    ".jpg", ".jpeg", ".jfif", ".png", ".heic", ".heif", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".psd",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2",
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm",
]
RAW_EXTENSIONS = set(raw_preview.RAW_EXTENSIONS)
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm"}
SIMILAR_MAX_DISTANCE = 10
# 휴지통의 '유사한 사진 있음' 기준. 완전 삭제해도 되는지 판단하는 근거라서 엄격하게 봅니다
# (실제 휴지통에서 거리 6 이상은 거의 다 회전·반전 비교에서 우연히 맞은 무관한 사진이었음)
TRASH_SIMILAR_MAX_DISTANCE = 4
DEFAULT_EXCLUDES = ["$RECYCLE.BIN", "System Volume Information", ".Trash-1000", ".Trashes", "lost+found"]
# OpenCV 바코드·QR 검사 대상 확장자 (동영상·GIF·RAW·PSD 는 이번 기능에서 제외)
CODE_SCAN_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff"}
CODE_SCAN_DEFAULT_MAX_DIM = 1600
CODE_SCAN_DEFAULT_AFTER_SCAN_LIMIT = 1200
CODE_SCAN_DEFAULT_AFTER_SCAN_BUDGET_SECONDS = 300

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
    media_type TEXT DEFAULT 'image',   -- image | video
    duration REAL,                      -- 동영상 길이(초)
    video_codec TEXT,                   -- 동영상 코덱 (h264, hevc ...)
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
    sensitive INTEGER DEFAULT 0,        -- 1이면 대시보드 목록·썸네일에서 숨김 (2차 비밀번호로만 보기)
    hidden INTEGER DEFAULT 0,           -- 1이면 일반 목록에서 숨김 (민감 사진 sensitive 와 별개 — 2차 비밀번호 없음)
    rotation INTEGER DEFAULT 0,         -- 보여줄 때 시계 방향으로 더 돌릴 각도 (0/90/180/270). 원본 파일은 그대로
    liked INTEGER DEFAULT 0,            -- 좋아요(👍 엄지척)
    disliked INTEGER DEFAULT 0,         -- 비추천(👎). liked 와 서로 배타적 (한쪽을 누르면 다른 쪽은 0)
    low_priority INTEGER DEFAULT 0,     -- 1이면 노출 우선순위 낮춤 (폴더 키워드 규칙 low_priority · 숨김과 별개)
    note TEXT,                          -- 사람이 쓴 설명 (대시보드 사진 보기에서 입력)
    user_title TEXT,                    -- 사람이 직접 붙인 사진 제목 (목록·뷰어에서 가장 먼저 표시, AI 재분석에도 유지)
    crop_json TEXT,                     -- ✂️ 비파괴 크롭: {x,y,w,h} 0~1 정규화 (회전 적용 후 이미지 기준). NULL 이면 크롭 없음. 원본 파일은 그대로
    highlights_json TEXT,               -- 🔲 비파괴 강조 박스: [{id,x,y,w,h,color,label}] 정규화 배열. NULL/빈 배열이면 없음. 원본 파일은 그대로
    view_count INTEGER DEFAULT 0,       -- 사진 목록에서 노출된 횟수 (선호도 가중치)
    click_count INTEGER DEFAULT 0,      -- 상세보기를 연 횟수 (선호도 가중치)
    updated_at TEXT
);

-- pHash 해밍 거리가 SIMILAR_MAX_DISTANCE 이하인 사진 쌍 (회전·반전 변형 포함 최소 거리). a < b.
CREATE TABLE IF NOT EXISTS photo_similar_pairs (
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    distance INTEGER NOT NULL,
    PRIMARY KEY (a, b)
);

-- 사진 인덱스 계산 상태 (key → value). 예: similar_pairs_signature = 마지막 photo_similar_pairs 계산 때의 phash 보유 사진 지문.
-- 폰 업로드처럼 scan_medium 이 '변경 없음'으로 넘어가는 경로에서도 쌍 계산이 뒤처졌는지 알아보는 데 씁니다.
CREATE TABLE IF NOT EXISTS photo_index_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- HEIC·JPG 짝의 실제 그림 비교 결과 (tools/photo_heic_pairs.py). 내용(sha256)이 같으면 다시 비교하지 않습니다.
CREATE TABLE IF NOT EXISTS photo_pair_checks (
    heic_sha256 TEXT NOT NULL,
    jpg_sha256 TEXT NOT NULL,
    version INTEGER NOT NULL,           -- 비교 방법 (바뀌면 다시 비교)
    turn INTEGER,                       -- JPG 를 반시계로 이만큼 돌리면 HEIC 와 가장 비슷함 (비율이 다르면 NULL)
    diff REAL,                          -- 밝기 차이 평균 (0~255)
    local_diff REAL,                    -- 25x25 칸 중 가장 많이 다른 칸의 차이
    error TEXT,                         -- 비교하지 못한 이유 (잠시 뒤 다시 시도)
    checked_at TEXT NOT NULL,
    PRIMARY KEY (heic_sha256, jpg_sha256)
);

-- 정리(삭제)한 파일 기록. 파일은 지우지 않고 매체 안 .photo_trash/<batch>/ 로 옮기며, 되돌릴 수 있습니다.
-- sha256 기준이라 나중에 다른 매체에서 같은 사진을 찾아 함께 정리하는 데도 씁니다.
CREATE TABLE IF NOT EXISTS photo_trash (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch TEXT NOT NULL,                -- 한 번에 정리한 묶음 (예: 20261214-010203-similar)
    reason TEXT NOT NULL,               -- similar | duplicate | heic(HEIC 와 짝인 JPG) | gif(연속 사진 GIF 변환) | manual(대시보드에서 직접 삭제)
    sha256 TEXT NOT NULL,
    photo_id INTEGER,
    media_id INTEGER NOT NULL,
    rel_path TEXT NOT NULL,             -- 원래 위치 (매체 루트 기준)
    trash_rel_path TEXT NOT NULL,       -- 옮긴 위치 (매체 루트 기준)
    size_bytes INTEGER,
    kept_photo_id INTEGER,              -- 대신 남긴 사진
    kept_rel_path TEXT,
    moved_at TEXT NOT NULL,
    restored_at TEXT,
    purged_at TEXT                      -- 정리함에서 완전히 지운 시각
);

-- 3원칙(화질·위치·병합) 중 '화질 좋은 이미지(A)를 위치 좋은 폴더(B)로 옮겨 남김' 기록.
-- 정리 묶음(batch)을 되돌릴 때 이 기록으로 A 파일을 원래 자리로 돌리고 B 의 휴지통 파일을 복원합니다.
CREATE TABLE IF NOT EXISTS photo_relocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch TEXT,                         -- photo_trash.batch 와 같은 정리 묶음
    media_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,           -- 옮긴 photo_files.id (남긴 사진의 파일)
    keep_photo_id INTEGER NOT NULL,
    keep_sha256 TEXT,
    drop_photo_id INTEGER,              -- 위치를 내준(휴지통으로 간) 사진
    drop_sha256 TEXT,
    from_rel TEXT NOT NULL,             -- 이미지가 원래 있던 상대 경로
    to_rel TEXT NOT NULL,               -- 옮겨 남긴 상대 경로 (위치 좋은 폴더)
    deleted_row_json TEXT,              -- to_rel 에 있던 missing photo_files 행 (되돌릴 때 복원)
    moved_at TEXT NOT NULL,
    undone_at TEXT
);

-- LLM(비전 모델) 분석 결과 (tools/photo_ai.py). 사진 내용(sha256) 기준이라 재인덱싱·다른 매체 사본에도 그대로 적용됩니다.
CREATE TABLE IF NOT EXISTS photo_ai (
    sha256 TEXT PRIMARY KEY,
    model TEXT,                         -- 분석한 모델 (예: gemma3:4b)
    caption TEXT,                       -- 사진 내용 설명 (한국어)
    text_in_image TEXT,                 -- 사진 속에 보이는 글자
    raw TEXT,                           -- 모델 응답 원문
    error TEXT,                         -- 분석 실패 사유 (있으면 caption 없음)
    analyzed_at TEXT,
    hints TEXT,                         -- 함께 보낸 참고 정보 (폴더·파일 이름, 사람이 쓴 설명 등)
    comment TEXT,                       -- 다시 분석시킬 때 사용자가 준 의견
    location TEXT,                      -- 모델이 알려 준 촬영 위치 (지명). EXIF GPS 는 photos 에 따로 있음
    locked INTEGER NOT NULL DEFAULT 0   -- 1 = 사람이 수동 교정한 행 — AI 재분석(todo·save_result)이 덮어쓰지 않습니다
);

-- 사진 키워드 레이블. source: ai(LLM 분석) | user(사람이 붙임) | system(자동 판정)
CREATE TABLE IF NOT EXISTS photo_tags (
    sha256 TEXT NOT NULL,
    tag TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'ai',
    PRIMARY KEY (sha256, tag)
);

-- OpenCV·zxing-cpp 바코드·QR 검출 캐시 (tools/photo_index.py scan-codes). 디코드 원문·URL·번호는 저장하지 않고
-- 검출 여부(불리언)와 처리 상태만 남깁니다. version 이 바뀌면 전체를 다시 검사할 수 있습니다.
CREATE TABLE IF NOT EXISTS photo_code_scan (
    sha256 TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'ok',      -- ok | error
    barcode INTEGER NOT NULL DEFAULT 0,
    qr INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    checked_at TEXT NOT NULL,
    elapsed_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_photo_code_scan_version ON photo_code_scan(version, status);

-- 사진과 관련된 콘텐츠 링크 (블로그 글·영상 등, 사람이 붙임). 사진 내용(sha256) 기준.
CREATE TABLE IF NOT EXISTS photo_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    url TEXT NOT NULL,                  -- http(s) 주소만
    title TEXT,                         -- 보여줄 이름 (없으면 주소)
    created_at TEXT
);

-- 날짜 태그: 그날 찍은 사진 모두에 붙이는 태그 (대시보드 날짜 페이지에서 입력).
-- 저장할 때 그날 사진에 사람이 붙인 태그(source=user)로 넣고, 스캔으로 새로 들어온 사진에도 붙입니다.
CREATE TABLE IF NOT EXISTS day_tags (
    date TEXT NOT NULL,                 -- YYYY-MM-DD (촬영일, 없으면 파일 수정일)
    tag TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (date, tag)
);

-- 하루 요약(AI): 날짜 페이지의 '그날의 요약(AI)'. 그날 사진(민감 사진 제외)의 설명·태그·시각·위치를 모아
-- LLM 이 쓴 한국어 요약을 날짜마다 하나씩 저장해 둡니다 (매번 다시 부르지 않게).
CREATE TABLE IF NOT EXISTS day_summaries (
    date TEXT PRIMARY KEY,              -- YYYY-MM-DD
    summary TEXT NOT NULL,              -- 한국어 요약 (2~4문장)
    photo_count INTEGER NOT NULL DEFAULT 0,   -- 요약에 쓴 사진 수 (민감 사진 제외)
    updated_at TEXT NOT NULL,
    model TEXT
);

-- 자동으로 처리한 일의 기록 (EXIF 촬영일 채우기, 오래된 사진 숨김 지정, 사진이 없어져 DB에서 지운 파일,
-- AI 분석이 붙이거나 푼 민감 표시). 사람이 직접 한 일은 여기에 남기지 않습니다.
-- 대시보드 🛠 사진 관리 → 📜 자동 처리 히스토리에서 봅니다 (logs/photo_auto.log 에도 같은 내용이 한 줄씩 쌓입니다).
CREATE TABLE IF NOT EXISTS photo_auto_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,           -- 실행 시각 (UTC ISO, now_iso())
    action TEXT NOT NULL,               -- exif_fill | old_mark_hidden | old_mark_sensitive(예전 기록) | missing_delete
                                        -- | auto_mark_sensitive | auto_unmark_sensitive | restore_sensitive
                                        -- | manual_approve_unmark_sensitive
    photo_id INTEGER,                   -- 그때의 photos.id (사진이 지워졌으면 남는 값일 뿐 가리키는 행은 없음)
    sha256 TEXT,
    target TEXT,                        -- 파일 경로 ("매체:상대경로") 또는 사진 설명
    detail TEXT NOT NULL DEFAULT ''
);

-- 🏷 폴더 키워드 규칙 (관리자 전용 · 이 기기의 로컬 DB 에만 저장, Git 에 올리지 않음).
-- photo_files.rel_path 의 폴더 부분(파일 이름 제외)에 keyword 가 들어 있으면
-- 태그(tag 가 없으면 keyword 그대로, source='user')를 붙이고 action 에 따라 처리합니다.
-- action: hide(숨김) | low_priority(노출 우선순위 낮춤) | tag_only(태그만 등록)
CREATE TABLE IF NOT EXISTS hidden_folder_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT UNIQUE NOT NULL,
    tag TEXT,                           -- NULL 이면 keyword 그대로 태그로 사용
    action TEXT NOT NULL DEFAULT 'hide',  -- hide | low_priority | tag_only
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 📅 양력 기념일 자동 태그 규칙 (tools/photo_date_tags.py · 관리자 전용 · 이 기기의 로컬 DB 에만 저장, Git 에 올리지 않음).
-- 사진의 촬영일(photos.taken_at)의 월·일(MM-DD)이 맞으면 tag 를 photo_tags(source='date_auto')로 붙입니다.
-- 기본값은 공용 양력 기념일 11개이고, 가족 생일 같은 개인 날짜는 대시보드에서 자유롭게 추가·삭제·토글합니다.
CREATE TABLE IF NOT EXISTS date_tag_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month INTEGER NOT NULL,             -- 1~12
    day INTEGER NOT NULL,               -- 1~31 (달력에 있는 날짜만)
    tag TEXT NOT NULL,                  -- 붙일 태그 (다른 태그와 같게 소문자로 보관)
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(month, day, tag)
);

-- 민감 해제 추천에서 '유지(추천 제외)'를 고른 사진. 민감 표시(photo_flags.sensitive = 1)는 그대로 두고
-- 관리자 추천 목록(non_people_sensitive)에서만 뺍니다. 사진 내용(sha256) 기준.
CREATE TABLE IF NOT EXISTS sensitive_review_dismissed (
    sha256 TEXT PRIMARY KEY,
    dismissed_at TEXT NOT NULL
);

-- 예전에 자동으로 풀린 민감 사진 복구 목록에서 '검토 완료'로 뺀 사진. 민감 표시는 풀린 상태(sensitive != 1)
-- 그대로 두고 관리자 복구 목록(auto_unmarked_photos)에서만 영구히 뺍니다. 사진 내용(sha256) 기준.
CREATE TABLE IF NOT EXISTS auto_unmarked_dismissed (
    sha256 TEXT PRIMARY KEY,
    dismissed_at TEXT NOT NULL
);

-- 인물 라벨링 (tools/photo_faces.py): 이름 붙인 사람과 사진 속 얼굴 임베딩.
-- 사진 내용(sha256) 기준이고, 한 사람에게 여러 얼굴 임베딩을 연결할 수 있습니다 (자라는 아이들 등).
-- 민감(photo_flags.sensitive)·숨김(photo_flags.hidden)과는 별개입니다.
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    note TEXT DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,    -- 1이면 사람 목록·인물 태그에서 빼고, 그 사람이 나온 사진도 숨김
    no_label INTEGER NOT NULL DEFAULT 0,  -- 1이면 라벨링 안 함: 얼굴은 계속 알아보되 이름·태그를 붙이지 않음
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 숨긴 사람(people.hidden = 1) 때문에 숨김 대상이 된 사진. 사람 숨김을 풀 때 이 기록으로 되돌립니다.
CREATE TABLE IF NOT EXISTS photo_person_hidden (
    sha256 TEXT NOT NULL,
    person_id INTEGER NOT NULL,
    applied INTEGER NOT NULL DEFAULT 1,   -- 1이면 이 기능이 숨긴 사진, 0이면 원래 숨겨져 있던 사진 (풀어도 숨김 유지)
    PRIMARY KEY (sha256, person_id)
);

CREATE TABLE IF NOT EXISTS photo_faces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    bbox_x REAL NOT NULL,           -- 정규화 좌표 0..1 (x, y, w, h)
    bbox_y REAL NOT NULL,
    bbox_w REAL NOT NULL,
    bbox_h REAL NOT NULL,
    score REAL DEFAULT 0,
    embedding BLOB,                 -- L2-정규화 float32 벡터 (512차원 = 2048바이트)
    person_id INTEGER,
    cluster_id INTEGER,
    source TEXT DEFAULT 'auto',     -- auto | manual
    ignored INTEGER NOT NULL DEFAULT 0,   -- 1이면 얼굴 아님(무시) — 클러스터·인물 목록·통계에서 제외, 행은 남겨 재스캔에 다시 나오지 않게 함
    cluster_excluded INTEGER NOT NULL DEFAULT 0,   -- 1이면 사용자가 이 얼굴을 그룹에서 제외 — 자동 묶기·다시 스캔에서도 다시 묶지 않음
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Gemini API 호출 기록 (tools/gemini_usage.py): 기능별 사용량·토큰·지연·상태만 남깁니다.
-- API 키·프롬프트·이미지 데이터는 저장하지 않습니다. 대시보드 Settings → 📊 Gemini API 사용 히스토리.
CREATE TABLE IF NOT EXISTS gemini_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,           -- 호출 시각 (UTC ISO)
    feature TEXT NOT NULL,              -- photo_analyze | day_summary | post_hide | photo_dedupe | chatbot | text | other
    model TEXT NOT NULL,
    status TEXT NOT NULL,               -- ok | error | rate_limit | auth_error
    prompt_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    ref TEXT DEFAULT '',                -- 짧은 참조 (사진 id·날짜 등, 비밀 정보 금지)
    error TEXT DEFAULT ''
);

-- 사진별 상세 히스토리 (🕒 이 사진의 기록): 언제 등록됐고, 언제 돌렸고, 어떤 모델이 AI 분석·얼굴 인식을 했고,
-- 이름·태그·민감·숨김·촬영일이 언제 어떻게 바뀌었는지 한 장마다 시간순으로 쌓습니다.
-- actor: 관리자 | 스캔 | iPhone 업로드 | AI | 자동 등 · model: AI 모델/얼굴 엔진 (예: gemma3:4b, PC GPU · buffalo_l)
-- created_at: epoch 초 (실수). 지나간 사진의 옛 기록을 억지로 채우지 않고 앞으로 일어나는 일만 남깁니다.
CREATE TABLE IF NOT EXISTS photo_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL,
    sha256 TEXT,                        -- 사진 내용(sha256). photo_id 가 갈라져도 같은 사진의 기록을 잇습니다
    event_type TEXT NOT NULL,
    actor TEXT,
    model TEXT,
    detail TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photo_history_photo_id ON photo_history(photo_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_photo_history_sha256 ON photo_history(sha256);

-- 사진별 음성 메모 (사진 뷰어에서 녹음·재생·수동 텍스트 변환).
-- 파일 이동·이름 변경에도 사진에 그대로 붙어 있도록 사진 내용(sha256) 기준입니다.
-- filename 은 uuid+확장자만 저장하고 실제 파일은 .runtime/photo_voice_notes/<sha256>/ 아래에 둡니다.
-- stt_status: none(변환 안 함) | done | error — 업로드 때는 절대 자동 전사하지 않습니다.
CREATE TABLE IF NOT EXISTS photo_voice_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    duration_sec REAL,
    transcript TEXT,
    stt_status TEXT NOT NULL DEFAULT 'none',
    stt_error TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photo_voice_notes_sha256 ON photo_voice_notes(sha256, id DESC);

CREATE INDEX IF NOT EXISTS idx_photo_auto_log_created ON photo_auto_log(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_gemini_usage_created ON gemini_usage_log(created_at);
CREATE INDEX IF NOT EXISTS idx_gemini_usage_feature ON gemini_usage_log(feature);
CREATE INDEX IF NOT EXISTS idx_photo_faces_sha ON photo_faces(sha256);
CREATE INDEX IF NOT EXISTS idx_photo_faces_person ON photo_faces(person_id);
CREATE INDEX IF NOT EXISTS idx_photo_faces_cluster ON photo_faces(cluster_id);
CREATE INDEX IF NOT EXISTS idx_photo_tags_tag ON photo_tags(tag);
-- 태그 필터(p.sha256 IN (SELECT sha256 FROM photo_tags WHERE tag = ?))와 태그별 보기 집계를 커버링 인덱스로 처리
CREATE INDEX IF NOT EXISTS idx_photo_tags_tag_sha ON photo_tags(tag, sha256);
-- 대소문자 무시 태그 필터 (LOWER(tag) IN (...) · 사람 이름 태그): 표현 인덱스라 985k행 전체를 훑지 않고
-- sha256 까지 인덱스만으로(커버링) 뽑습니다. 예전 DB 에는 migrate() 가 빠진 인덱스를 채웁니다.
CREATE INDEX IF NOT EXISTS idx_photo_tags_lower_tag_sha ON photo_tags(LOWER(tag), sha256);
CREATE INDEX IF NOT EXISTS idx_photo_links_sha ON photo_links(sha256);
CREATE INDEX IF NOT EXISTS idx_photo_trash_batch ON photo_trash(batch);
CREATE INDEX IF NOT EXISTS idx_photo_trash_sha ON photo_trash(sha256);
-- 대시보드 Disconnected(사라진 파일) 필터·사진 요약이 정리함 파일을 가려낼 때 쓰는 조회: 사진·매체·원래 경로
CREATE INDEX IF NOT EXISTS idx_photo_trash_photo ON photo_trash(photo_id, media_id, rel_path);
CREATE INDEX IF NOT EXISTS idx_photo_files_photo ON photo_files(photo_id);
CREATE INDEX IF NOT EXISTS idx_photos_phash ON photos(phash);
CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_at);
CREATE INDEX IF NOT EXISTS idx_similar_b ON photo_similar_pairs(b);
"""

# 예전 스키마(새 컬럼이 없는 표)에서도 안전하게 나중에(migrate 에서 컬럼을 보탠 뒤) 만드는 성능용 커버링 인덱스.
# SCHEMA 에 넣으면 새 컬럼이 없는 예전 DB 에서 CREATE INDEX 가 실패하므로 따로 둡니다.
PERF_INDEXES = """
-- 태그별 보기(표지·내 태그 여부)·사진 요약의 태그 조회까지 인덱스만으로 읽는 커버링 인덱스
CREATE INDEX IF NOT EXISTS idx_photo_tags_tag_sha_src ON photo_tags(tag, sha256, source);
CREATE INDEX IF NOT EXISTS idx_photo_tags_sha_cover ON photo_tags(sha256, tag, source);
CREATE INDEX IF NOT EXISTS idx_date_tag_rules_md ON date_tag_rules(month, day);
-- 표시(민감·숨김·좋아요·우선순위) 확인을 행 조회 없이 인덱스만으로 (disliked 는 예전 DB 에서 빠질 수 있어 넣지 않음)
CREATE INDEX IF NOT EXISTS idx_photo_flags_cov ON photo_flags(sha256, sensitive, hidden, liked, low_priority);
-- 살아 있는 파일(missing = 0)·매체 확인을 행 조회 없이 인덱스만으로
CREATE INDEX IF NOT EXISTS idx_photo_files_live_cov ON photo_files(photo_id, missing, media_id);
CREATE INDEX IF NOT EXISTS idx_photo_ai_caption ON photo_ai(sha256) WHERE caption IS NOT NULL;
"""

# SCHEMA·PERF_INDEXES 가 보장하는 인덱스 이름 — 예전 DB 에 빠진 인덱스가 있으면 migrate() 가 다시 만듭니다.
SCHEMA_INDEXES = (
    "idx_photo_auto_log_created", "idx_gemini_usage_created", "idx_gemini_usage_feature",
    "idx_photo_faces_sha", "idx_photo_faces_person", "idx_photo_faces_cluster",
    "idx_photo_tags_tag", "idx_photo_tags_tag_sha", "idx_photo_tags_tag_sha_src", "idx_photo_tags_sha_cover",
    "idx_photo_tags_lower_tag_sha",
    "idx_photo_flags_cov", "idx_photo_links_sha", "idx_photo_trash_batch", "idx_photo_trash_sha",
    "idx_photo_trash_photo",
    "idx_photo_files_photo", "idx_photo_files_live_cov", "idx_photos_phash", "idx_photos_taken",
    "idx_similar_b", "idx_photo_ai_caption", "idx_photo_history_photo_id", "idx_photo_history_sha256",
    "idx_date_tag_rules_md", "idx_photo_voice_notes_sha256",
)

# ---------------------------------------------------------------- 사진별 상세 히스토리 (photo_history)
# event_type → (화면에 보여 줄 이름, 아이콘)
PHOTO_HISTORY_LABELS = {
    "registered": ("등록", "📥"),
    "scanned": ("스캔", "🔎"),
    "moved": ("이동", "📁"),
    "renamed": ("이름 변경", "✏️"),
    "rotated": ("회전", "🔄"),
    "cropped": ("크롭", "✂️"),
    "highlighted": ("강조 박스", "🔲"),
    "date_changed": ("촬영일 수정", "📅"),
    "memo_updated": ("메모·제목 수정", "✏️"),
    "tag_updated": ("태그 수정", "🏷"),
    "auto_tagged": ("태그 자동 부여", "🏷"),
    "sensitive_changed": ("민감 설정", "🔒"),
    "hidden_changed": ("숨김 설정", "🙈"),
    "ai_analyzed": ("AI 분석", "🤖"),
    "ai_corrected": ("AI 설명·태그 수동 교정", "✏️"),
    "face_scanned": ("얼굴 인식", "👥"),
    "face_labeled": ("인물 이름 지정", "🪪"),
    "face_excluded": ("인물 제외", "🚫"),
    "day_linked": ("블로그 연결", "🔗"),
    "voice_added": ("음성 메모 추가", "🎤"),
    "voice_transcribed": ("음성 메모 텍스트 변환", "📝"),
    "voice_deleted": ("음성 메모 삭제", "🗑"),
    "gif_created": ("연속 사진 GIF", "🎞"),
    "duplicate_cleanup": ("중복 사본 정리", "♻️"),
    "trimmed": ("동영상 자르기", "✂️"),
    "reuploaded": ("무손상 재전송", "🔁"),
    "replaced": ("손상본 대체", "♻️"),
}


def record_photo_history(conn, photo_id, event_type, *, actor=None, model=None, detail=None, created_at=None,
                         sha256=None):
    """사진 한 장의 이력 한 건을 photo_history 에 남깁니다.

    sha256: 사진 내용(해시). 안 넘기면 photo_id 로 photos.sha256 을 찾아 함께 저장합니다
            (나중에 photo_id 가 바뀌어도 같은 사진의 기록을 sha256 으로 이어 볼 수 있게).
    커밋은 부르는 쪽에서 합니다 (그 작업이 들어가는 같은 트랜잭션에 기록이 함께 남도록).
    이력 기록이 실패해도 본 작업(등록·회전·저장)을 깨뜨리지 않도록 예외를 삼키고 False 를 돌려줍니다.
    """
    try:
        if photo_id is None:
            return False
        ts = time.time() if created_at is None else float(created_at)
        if sha256 is None:
            try:
                got = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (int(photo_id),)).fetchone()
                sha256 = got[0] if got else None
            except sqlite3.Error:
                sha256 = None
        conn.execute(
            "INSERT INTO photo_history (photo_id, sha256, event_type, actor, model, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (int(photo_id), sha256, str(event_type), actor, model, detail, ts))
        return True
    except Exception:
        return False


def record_photo_history_by_sha(conn, sha256, event_type, *, actor=None, model=None, detail=None):
    """sha256 으로 photos.id 를 찾아 이력을 남깁니다 (AI 분석·얼굴처럼 sha256 기준으로 동작하는 곳용)."""
    try:
        row = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (sha256,)).fetchone()
        if row is None:
            return False
        return record_photo_history(conn, row[0], event_type, actor=actor, model=model, detail=detail,
                                    sha256=sha256)
    except Exception:
        return False


def list_photo_history(conn, photo_id, limit=200, *, sha256=None):
    """사진 한 장의 이력 목록 (최신순). 화면용 이름·아이콘·시각 문자열을 함께 돌려줍니다.

    photo_id 가 같은 기록뿐 아니라 같은 내용(sha256)의 기록도 함께 보여 줍니다
    (예전에 photo_id 가 갈라졌거나 DB 를 다시 만들었어도 같은 사진의 이력이 끊기지 않게).
    """
    if sha256 is None:
        try:
            got = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (int(photo_id),)).fetchone()
            sha256 = got[0] if got else None
        except (sqlite3.Error, TypeError, ValueError):
            sha256 = None
    try:
        rows = conn.execute(
            "SELECT id, event_type, actor, model, detail, created_at FROM photo_history "
            "WHERE photo_id = ? OR (sha256 IS NOT NULL AND sha256 = ?) "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (photo_id, sha256, int(limit))).fetchall()
    except sqlite3.Error:
        # sha256 컬럼이 없는 아주 예전 DB — photo_id 기준으로만 보여 줍니다
        try:
            rows = conn.execute(
                "SELECT id, event_type, actor, model, detail, created_at FROM photo_history "
                "WHERE photo_id = ? ORDER BY created_at DESC, id DESC LIMIT ?", (photo_id, int(limit))).fetchall()
        except sqlite3.Error:
            return []
    out = []
    for r in rows:
        event_type = r["event_type"]
        label, icon = PHOTO_HISTORY_LABELS.get(event_type, (event_type, "•"))
        try:
            ts = float(r["created_at"])
        except (TypeError, ValueError):
            ts = 0.0
        out.append({
            "id": r["id"], "event_type": event_type, "label": label, "icon": icon,
            "actor": r["actor"], "model": r["model"], "detail": r["detail"], "ts": ts,
            "ts_text": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "",
        })
    return out

PROMOTED_EXIF = {
    "DateTimeOriginal", "DateTimeDigitized", "DateTime", "OffsetTimeOriginal", "Make", "Model",
    "LensMake", "LensModel", "Software", "Artist", "Copyright", "ImageDescription", "ExposureTime",
    "FNumber", "ISOSpeedRatings", "PhotographicSensitivity", "FocalLength", "FocalLengthIn35mmFilm",
    "ExposureProgram", "ExposureBiasValue", "MeteringMode", "Flash", "WhiteBalance", "Orientation",
    "MakerNote", "UserComment",
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 자동 처리 기록 (DB + logs/photo_auto.log)
# 스캔·AI 분석이 사람 손 없이 처리한 일을 남깁니다. 나중에 "이 사진 왜 민감으로 잠겼지?"·"파일이 언제
# DB에서 빠졌지?" 를 되짚어 볼 수 있게 하는 기록입니다.
AUTO_LOG_PATH = PROJECT_ROOT / "logs" / "photo_auto.log"
AUTO_LOG_MAX_BYTES = 5 * 1024 ** 2      # 이보다 커지면 .1 로 한 번 돌려 둡니다 (계속 쌓여도 열어 보기 좋게)


def _auto_log_line(created_at, action, target, detail):
    """로그 파일 한 줄: `2026-12-18 09:12:33 [exif_fill] SSD:/Pictures/a.jpg — 파일명 시각 기록 (2026-05-01T12:00:00)`
    DB 에는 UTC(now_iso)로 넣고, 사람이 여는 파일에는 이 기기 시각으로 적습니다."""
    try:
        stamp = datetime.fromisoformat(created_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        stamp = str(created_at).replace("T", " ")[:19]
    line = f"{stamp} [{action}] {target or '-'}"
    return line + (f" — {detail}" if detail else "")


def _append_auto_log(lines):
    """자동 처리 기록을 logs/photo_auto.log 에 덧붙입니다. 로그 파일을 못 써도 DB 기록은 그대로 둡니다."""
    if not lines:
        return
    try:
        AUTO_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            if AUTO_LOG_PATH.stat().st_size > AUTO_LOG_MAX_BYTES:
                os.replace(AUTO_LOG_PATH, AUTO_LOG_PATH.with_name(AUTO_LOG_PATH.name + ".1"))
        except OSError:
            pass
        with open(AUTO_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write("".join(line + "\n" for line in lines))
    except OSError:
        pass


def record_auto_log(conn, action, target=None, detail="", photo_id=None, sha256=None, created_at=None):
    """자동으로 처리한 일 한 건을 photo_auto_log 와 logs/photo_auto.log 에 남깁니다.

    action: exif_fill | old_mark_hidden | old_mark_sensitive(예전 기록) | missing_delete | auto_mark_sensitive
            | auto_unmark_sensitive | restore_sensitive | manual_approve_unmark_sensitive | sensitive_to_hidden
            | auto_hide_folder_rule | auto_low_priority_folder_rule | auto_tag_folder_rule | same_copy_found
    target: 파일 경로("매체:상대경로")나 사진 설명 — 화면에서 무엇에 대한 기록인지 보여 줍니다.

    커밋은 부르는 쪽에서 합니다. 그 처리가 들어가는 같은 트랜잭션에 기록이 함께 남도록 일부러 여기서
    commit 하지 않습니다 (예: EXIF 를 쓴 파일 행 갱신과 같은 커밋). 파일 로그는 바로 씁니다."""
    return record_auto_log_many(conn, [(action, photo_id, sha256, target, detail)], created_at=created_at)


def record_auto_log_many(conn, entries, created_at=None):
    """자동 처리 기록 여러 건을 한꺼번에 남깁니다 (수만 개 파일이 한 스캔에 빠질 때 줄마다 INSERT·파일 열기를
    하지 않도록). entries: [(action, photo_id, sha256, target, detail), ...] — 커밋은 부르는 쪽에서."""
    ts = created_at or now_iso()
    rows = [(ts, str(action), photo_id, sha256, target, detail or "") for action, photo_id, sha256, target, detail in entries]
    if not rows:
        return 0
    conn.executemany("INSERT INTO photo_auto_log (created_at, action, photo_id, sha256, target, detail) "
                     "VALUES (?, ?, ?, ?, ?, ?)", rows)
    _append_auto_log([_auto_log_line(t, a, target, d) for t, a, _, _, target, d in rows])
    return len(rows)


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
    for col, typ in (("phash_variants", "TEXT"), ("sharpness", "REAL"), ("clipped_ratio", "REAL"), ("brightness", "REAL"),
                     ("media_type", "TEXT DEFAULT 'image'"), ("duration", "REAL"), ("video_codec", "TEXT"),
                     # 동영상 음성 인식 (photo_stt.py): "시작 --> 끝 내용" 줄들. NULL 은 아직, 빈 문자열은 말소리 없음
                     ("subtitle", "TEXT"), ("subtitle_model", "TEXT"), ("subtitle_error", "TEXT"), ("subtitle_at", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE photos ADD COLUMN {col} {typ}")
    flag_cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
    for col in ("rotation", "liked", "disliked", "view_count", "click_count", "hidden", "low_priority"):
        if flag_cols and col not in flag_cols:
            conn.execute(f"ALTER TABLE photo_flags ADD COLUMN {col} INTEGER DEFAULT 0")
    # 사람이 직접 붙인 사진 제목 (빈 문자열·NULL 이면 설명·폴더·태그에서 만든 기본 제목을 씁니다)
    if flag_cols and "user_title" not in flag_cols:
        conn.execute("ALTER TABLE photo_flags ADD COLUMN user_title TEXT")
    # ✂️ 비파괴 크롭·🔲 강조 박스 (정규화 좌표 JSON — 원본 파일·sha256 은 바꾸지 않습니다)
    for col in ("crop_json", "highlights_json"):
        if flag_cols and col not in flag_cols:
            conn.execute(f"ALTER TABLE photo_flags ADD COLUMN {col} TEXT")
    ai_cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_ai)")}
    for col in ("hints", "comment", "location"):
        if ai_cols and col not in ai_cols:
            conn.execute(f"ALTER TABLE photo_ai ADD COLUMN {col} TEXT")
    # 🔒 수동 교정 잠금 — 1 이면 photo_ai.todo() 와 save_result() 가 그 행을 건드리지 않습니다.
    if ai_cols and "locked" not in ai_cols:
        conn.execute("ALTER TABLE photo_ai ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")
    # 자동 처리 기록·하루 요약·민감 해제 추천 제외·자동 해제 복구 제외·인물 라벨링(people·photo_faces)·
    # Gemini 사용 기록(gemini_usage_log)·OpenCV 코드 검출 캐시는 새 테이블이라 SCHEMA 의 IF NOT EXISTS 로 이미 만들어집니다.
    # 예전 SCHEMA 로 만들어진 DB 를 만나도 여기서 한 번 더 확인합니다 (기존 DB 도 손대지 않고 그대로 쓰게).
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    pst.ensure_code_scan_table(conn)
    if not {'photo_auto_log', 'day_summaries', 'sensitive_review_dismissed', 'auto_unmarked_dismissed',
            'people', 'photo_faces', 'gemini_usage_log', 'hidden_folder_rules', 'photo_history',
            'photo_person_hidden', 'date_tag_rules', 'photo_voice_notes', 'photo_index_state',
            'photo_code_scan'} <= tables:
        conn.executescript(SCHEMA)
    # 📅 기념일 자동 태그 규칙 표가 없으면 만들고, 한 번도 쓴 적이 없을 때만 기본 양력 기념일 11개를 넣습니다.
    try:
        pdt.ensure_date_tag_rules(conn)
    except sqlite3.Error:
        pass
    people_cols = {r[1] for r in conn.execute("PRAGMA table_info(people)")}
    for col in ("hidden", "no_label"):
        if people_cols and col not in people_cols:
            conn.execute(f"ALTER TABLE people ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    # 예전 hidden_folder_rules 테이블에는 동작(action) 컬럼이 없으므로 기본값 'hide' 로 추가합니다.
    rule_cols = {r[1] for r in conn.execute("PRAGMA table_info(hidden_folder_rules)")}
    if rule_cols and "action" not in rule_cols:
        conn.execute("ALTER TABLE hidden_folder_rules ADD COLUMN action TEXT NOT NULL DEFAULT 'hide'")
    # 예전 photo_faces 테이블에는 무시(ignored)·source·updated_at 컬럼이 없을 수 있으므로 보탭니다.
    # (얼굴 라벨 되돌리기·이동·무시 저장이 이 컬럼들을 씁니다 — 없으면 OperationalError 가 납니다)
    face_cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")}
    if face_cols and "ignored" not in face_cols:
        conn.execute("ALTER TABLE photo_faces ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")
    if face_cols and "source" not in face_cols:
        conn.execute("ALTER TABLE photo_faces ADD COLUMN source TEXT DEFAULT 'auto'")
    if face_cols and "cluster_excluded" not in face_cols:
        conn.execute("ALTER TABLE photo_faces ADD COLUMN cluster_excluded INTEGER NOT NULL DEFAULT 0")
    if face_cols and "updated_at" not in face_cols:
        conn.execute("ALTER TABLE photo_faces ADD COLUMN updated_at TEXT")
        conn.execute("UPDATE photo_faces SET updated_at = COALESCE(created_at, ?) WHERE updated_at IS NULL",
                     (now_iso(),))
    # 예전 photo_history 테이블에는 사진 내용(sha256) 컬럼이 없으므로 보탭니다.
    # 기존 행은 photo_id 로 photos 와 조인해 sha256 을 한 번 채워 둡니다 (이미 컬럼이 있으면 건드리지 않음).
    hist_cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_history)")}
    if hist_cols and "sha256" not in hist_cols:
        conn.execute("ALTER TABLE photo_history ADD COLUMN sha256 TEXT")
        backfill_photo_history_sha256(conn)
    # 예전 DB 에 빠진 인덱스(커버링 인덱스 포함)를 만듭니다. 새 컬럼이 없는 표가 있을 수 있으니
    # 컬럼을 모두 보탠 뒤에 PERF_INDEXES 를 실행합니다.
    index_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    if not set(SCHEMA_INDEXES) <= index_names:
        conn.executescript(SCHEMA)
        conn.executescript(PERF_INDEXES)
    conn.commit()


def backfill_photo_history_sha256(conn):
    """photo_history.sha256 이 비어 있는 행을 photo_id 로 photos 와 조인해 채웁니다.
    채울 수 있는 행(같은 photo_id 의 photos 행이 남아 있는 행)만 고칩니다. 커밋은 부르는 쪽에서."""
    try:
        cur = conn.execute(
            "UPDATE photo_history SET sha256 = (SELECT p.sha256 FROM photos p WHERE p.id = photo_history.photo_id) "
            "WHERE sha256 IS NULL AND EXISTS (SELECT 1 FROM photos p WHERE p.id = photo_history.photo_id)")
        return cur.rowcount
    except sqlite3.Error:
        return 0


# ---------------------------------------------------------------- SQLite 연결·락 대응 공용 설정
# 사진 DB(photo_index.db)는 스캐너·AI 분석·얼굴 스캔·음성 인식·대시보드가 함께 씁니다.
# 모든 연결에 busy_timeout 60초·WAL·synchronous=NORMAL 을 걸고, 잠김(locked/busy)은 긴
# 지수 백오프(0.2·0.5·1·2·3·5·5·10·10·15·20·30초, 총 약 97초 추가 대기)로 다시 시도합니다.
# 쓰기 트랜잭션은 BEGIN IMMEDIATE 로 시작해 WAL 에서 읽기→쓰기 승격(upgrade) 중
# busy_timeout 이 무시되는 즉시 SQLITE_BUSY 를 피합니다.
DB_BUSY_TIMEOUT_MS = 60000
DB_CONNECT_TIMEOUT = 60.0
# 정리·배치 쓰기 경로처럼 오래 걸릴 수 있는 작업의 상한 (연결을 새로 열 때 선택적으로 사용)
DB_WRITE_BUSY_TIMEOUT_MS = 120000
DB_WRITE_CONNECT_TIMEOUT = 120.0
DB_LOCK_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0, 3.0, 5.0, 5.0, 10.0, 10.0, 15.0, 20.0, 30.0)
DB_PURGE_BATCH_SIZE = 150      # 대량 정리(purge) 때 한 트랜잭션에 커밋하는 행 수


def is_db_locked(exc):
    """SQLite 잠김 오류(database is locked / database is busy)인지."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def tune_connection(conn, db_path=None, busy_timeout_ms=None):
    """모든 사진 DB 연결에 적용하는 PRAGMA: busy_timeout 60초·synchronous=NORMAL·WAL."""
    timeout_ms = DB_BUSY_TIMEOUT_MS if busy_timeout_ms is None else int(busy_timeout_ms)
    conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
    try:
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error:
        pass
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        pass


def begin_immediate(conn):
    """쓰기 트랜잭션을 BEGIN IMMEDIATE 로 바로 시작합니다 (이미 트랜잭션 안이면 그대로)."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def with_db_retry(conn, fn, *, immediate=False, commit=False, delays=None, sleep_fn=None):
    """fn() 을 실행하다 SQLite 잠김(database is locked/busy)이 나면 잠깐 쉬었다 다시 시도합니다.

    - immediate=True: 트랜잭션 밖이면 BEGIN IMMEDIATE 로 먼저 쓰기 잠금을 잡습니다.
      (WAL 에서 DEFERRED 로 읽은 뒤 쓰기로 넘어갈 때의 즉시 SQLITE_BUSY 데드락을 막습니다)
    - commit=True: fn 이 성공한 뒤 아직 트랜잭션이 열려 있으면 커밋합니다.
    - 잠김이 아닌 OperationalError·다른 예외는 그대로 올리고, 남은 트랜잭션은 rollback 합니다.
    - 기본값: DB_LOCK_RETRY_DELAYS (0.2·0.5·1·2·3·5·5·10·10·15·20·30초, 12회 재시도)
      + 매 시도마다 연결의 busy_timeout(기본 60초) 만큼 기다립니다.
    - 단위 테스트에서는 delays=(...) 작은 값이나 sleep_fn=lambda _: None 으로 빠르게 주입할 수 있습니다.
    """
    delays = DB_LOCK_RETRY_DELAYS if delays is None else tuple(delays)
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    attempts = len(delays) + 1
    for attempt in range(attempts):
        try:
            if immediate:
                begin_immediate(conn)
            result = fn()
            if commit and conn.in_transaction:
                conn.commit()
            return result
        except sqlite3.OperationalError as exc:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            if not is_db_locked(exc) or attempt >= attempts - 1:
                raise
            sleeper(delays[attempt])


def _init_schema(conn):
    """스키마·인덱스를 확인하고 빠진 것만 만듭니다 (이미 갖춰진 DB 에 매 연결마다 DDL 을 쓰지 않음)."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not set(SCHEMA_REQUIRED_TABLES) <= tables:
        conn.executescript(SCHEMA)
    migrate(conn)
    # 위 migrate 에서 새 인덱스까지 확인하지만, 새로 만든 DB 에서는 SCHEMA_INDEXES 가 이미 다 있어
    # PERF_INDEXES 가 건너뛰어질 수 있으므로 여기서 한 번 더 보장합니다 (전부 IF NOT EXISTS).
    index_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    if not set(SCHEMA_INDEXES) <= index_names:
        conn.executescript(PERF_INDEXES)
    if conn.in_transaction:
        conn.commit()


SCHEMA_REQUIRED_TABLES = ("media", "photos", "photo_files", "photo_flags", "photo_similar_pairs", "photo_trash",
                          "photo_ai", "photo_tags", "photo_links", "day_tags", "day_summaries", "photo_auto_log",
                          "hidden_folder_rules", "sensitive_review_dismissed", "auto_unmarked_dismissed",
                          "people", "photo_faces", "gemini_usage_log", "photo_history", "photo_person_hidden",
                          "date_tag_rules", "photo_voice_notes", "photo_index_state", "photo_code_scan")


def connect(db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=DB_CONNECT_TIMEOUT)
    conn.row_factory = sqlite3.Row
    tune_connection(conn, db_path)
    with_db_retry(conn, lambda: _init_schema(conn))
    register_functions(conn)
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
    # 필요할 때만 켜지는 디스크: 경로를 건드리지 않고 봅니다 (건드리면 켜지거나 꺼지는 시간이 미뤄짐).
    # 꺼져 있어도(standby) 쓸 수 있는 것으로 치고, 실제로 파일을 열 때 켜집니다
    state, mount = disks.state(m)
    if mount["auto"]:
        info = {"target": raw, "fs_type": mount["fs_type"], "uuid": m.get("fs_uuid"), "label": None}
        if state in ("on", "standby"):
            return True, "", info
        return False, f"연결되어 있지 않습니다 ({path})", info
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


def roomiest_medium(media):
    """쓸 수 있는 매체 중 여유 공간이 가장 많은 것 → (매체 설정, 루트 Path, 오류 메시지). 하나도 없으면 (None, None, 사유).
    여유가 같으면 config.json 에 먼저 적힌 매체를 고릅니다."""
    best, best_root, best_free, error = None, None, -1, None
    for m in media:
        ok, reason, _ = check_medium(m)
        if ok:
            root = Path(m["path"]).resolve()
            try:
                free = shutil.disk_usage(root).free
            except OSError as exc:
                ok, reason = False, str(exc)
        if not ok:
            error = error or f"{m.get('name')}: {reason}"
        elif free > best_free:
            best, best_root, best_free = m, root, free
    if best is None:
        return None, None, error or "config.json photo_index.media 에 매체가 없습니다"
    return best, best_root, None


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
             fs_type=COALESCE(excluded.fs_type, fs_type), label=COALESCE(excluded.label, label), capacity_bytes=excluded.capacity_bytes,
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


def _rgb_for_analysis(img):
    """해시·품질 계산 전 이미지 색상 모드를 안전하게 RGB 로 맞춥니다.

    .psd(Photoshop) 합성 이미지는 CMYK·LAB·팔레트 같은 특수 모드일 수 있습니다. Pillow 는 LAB→L 변환을
    지원하지 않아(예: 'conversion from LAB to RGB not supported') 그대로 convert("L") 하면 실패하므로,
    PSD 이거나 CMYK·LAB 이면 먼저 RGB 로 바꿉니다. 원본 파일은 건드리지 않고 메모리의 이미지만 바꿉니다.
    변환도 못 하면 예외가 그대로 올라가 호출부가 error 를 기록합니다 (파일 자체는 보존).
    """
    fmt = str(getattr(img, "format", "") or "").upper()
    if img.mode == "RGB":
        return img
    if fmt == "PSD" or img.mode in ("CMYK", "LAB"):
        return img.convert("RGB")
    return img


def _analyze_image_source(source):
    """Pillow 로 열 수 있는 이미지(경로 또는 파일 같은 객체)에서 정보를 읽어 dict 로. 실패하면 error 에 사유."""
    from PIL import Image, ExifTags
    import numpy as np
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass

    r = {}
    try:
        with Image.open(source) as img:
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
            if str(img.format or "").upper() == "PSD":
                # .psd 의 레이어는 장면(frame)이 아니고, 레이어 정보를 파싱하다 실패하면 합성 이미지를 못 쓰게 됩니다 — 합성 이미지만으로 봅니다
                r["is_animated"] = 0
                r["frame_count"] = 1
            else:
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
            work = _rgb_for_analysis(img)   # .psd 합성 이미지(CMYK·LAB 등)는 해시·품질 전에 RGB 로
            r["phash"], r["dhash"], r["phash_variants"] = perceptual_hashes(work, np)
            r["sharpness"], r["clipped_ratio"], r["brightness"] = image_quality(work, np)
    except Exception as exc:
        r["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return r


def analyze_image(path, ext):
    """파일에서 읽을 수 있는 이미지 정보를 dict로. 실패하면 error에 사유.

    RAW 파일(.arw .cr2 .cr3 .nef .dng .orf .rw2)은 같은 폴더의 짝 JPG(.jpg/.jpeg, 대소문자 무시)를 쓰고,
    없으면 내장 미리보기 JPEG 을 `{stem}.jpg` 로 만들어 그 JPG 를 분석합니다. 원본 RAW 는 건드리지 않습니다.
    """
    if ext in RAW_EXTENSIONS:
        return analyze_raw_image(path, ext)
    return _analyze_image_source(path)


def analyze_raw_image(path, ext):
    """RAW 파일을 짝 JPG(없으면 내장 미리보기로 자동 생성)에서 분석합니다.

    짝 JPG 를 만들지 못하거나 읽을 수 없으면 내장 미리보기 JPEG 을 메모리에서 바로 읽어 분석하고,
    그것도 안 되면 error 를 돌려줍니다 (해시만 저장).
    """
    path = Path(path)
    pair = raw_preview.find_paired_jpeg(path)
    pair_error = None
    if pair is None:
        try:
            pair = raw_preview.ensure_paired_jpeg(path)
        except raw_preview.RawPreviewError as exc:
            return {"error": f"RAW 파일: 내장 미리보기를 찾지 못했습니다 ({exc})"[:300]}
        except Exception as exc:   # 폴더 쓰기 권한 등 — 짝 JPG 는 못 만들어도 메모리에서 읽어 봅니다
            pair_error = f"{type(exc).__name__}: {exc}"
    if pair is not None:
        meta = _analyze_image_source(pair)
        if not meta.get("error"):
            return _raw_meta_identity(meta, ext)
        pair_error = meta.get("error") or pair_error
    try:
        blob = raw_preview.extract_preview_jpeg(path, with_exif=True)
        meta = _analyze_image_source(io.BytesIO(blob))
        if not meta.get("error"):
            return _raw_meta_identity(meta, ext)
        pair_error = meta.get("error") or pair_error
    except Exception as exc:
        pair_error = pair_error or f"{type(exc).__name__}: {exc}"
    detail = f" ({pair_error})" if pair_error else ""
    return {"error": f"RAW 파일: 미리보기를 읽지 못했습니다{detail}"[:300]}


def _raw_meta_identity(meta, ext):
    """미리보기 JPG 에서 읽은 정보에 RAW 파일 자체의 형식 표기를 되돌립니다 (예: ARW)."""
    out = dict(meta)
    out["format"] = (ext or "").lstrip(".").upper() or "RAW"
    return out


def open_image_for_read(src):
    """PIL Image 열기 — RAW 파일은 같은 폴더의 짝 JPG, 없으면 내장 미리보기 JPEG 을 씁니다."""
    from PIL import Image
    if Path(src).suffix.lower() in RAW_EXTENSIONS:
        return raw_preview.open_preview_image(src)
    return Image.open(src)


def _photo_is_raw_error(conn, photo_id):
    """예전 버전에서 'RAW 파일: 해시만 저장' 오류로만 남은 사진인지."""
    got = conn.execute("SELECT error FROM photos WHERE id = ?", (photo_id,)).fetchone()
    return bool(got is not None and (got["error"] or "").startswith("RAW 파일"))


def _apply_photo_analysis(conn, photo_id, meta, ts=None):
    """analyze_image 결과(meta)로 기존 photos 행을 갱신합니다. 오류가 없으면 이전 error 도 지웁니다."""
    existing = conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
    data = {col: meta[col] for col in PHOTO_COLUMNS if col in meta}
    if not meta.get("error"):
        data["error"] = None
    if data.get("taken_at") is None and existing is not None and existing["taken_at"]:
        data.pop("taken_at", None)   # 새 분석에 촬영일이 없으면 기존에 채워 둔 값을 유지
    if not data:
        return
    sets = ", ".join(f"{c} = ?" for c in data) + ", analyzed_at = ?"
    conn.execute(f"UPDATE photos SET {sets} WHERE id = ?", list(data.values()) + [ts or now_iso(), photo_id])
    # 🏷️ 파일손상: photos.error 가 새로 생기거나 오류가 없어지면 정형 태그 '파일손상'(source='system')을 맞춥니다
    try:
        pst.sync_damaged_tag(conn, photo_id)
    except Exception:
        pass   # 태그 동기화 실패가 사진 분석 저장을 깨뜨리지 않게


# 파일 이름의 날짜·시각: 20190823_212041 · 2019-08-01-15-07-42 · "2024-05-10 14-30-22" · 2024-05-10T14:30:22
# 날짜와 시각 사이는 -, _, ., 공백, T 중 하나나 둘(공백이 두 개인 이름도 있음)까지 받습니다.
_NAME_DATETIME = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_ .T]{0,2}(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})(?!\d)")
# 카카오톡 등이 붙이는 파일 이름의 유닉스 타임스탬프: kakaotalk_1404707634212.jpg · 1404707634212.jpg · 1404707634_1.jpg
# 13자리 밀리초 또는 10자리 초 — 한국 시간(KST, UTC+9)으로 읽습니다.
UNIX_FILENAME_TZ = timezone(timedelta(hours=9))
UNIX_FILENAME_MIN = datetime(2010, 1, 1, 0, 0, 0, tzinfo=UNIX_FILENAME_TZ)
_UNIX_NAME_MS = re.compile(r"(?<!\d)(1\d{12})(?!\d)")
_UNIX_NAME_SEC = re.compile(r"(?<!\d)(1\d{9})(?!\d)")
DATE_SOURCE_FILENAME = "filename"
DATE_SOURCE_FILENAME_UNIX = "filename_unix"
DATE_SOURCE_FILENAME_YYMMDD = "filename_yymmdd"
DATE_SOURCE_FILENAME_YMD = "filename_ymd"            # 앞자리 YYYY-MM-DD · YYYY_MM_DD (시각 없음)
DATE_SOURCE_FILENAME_MS = "filename_ms"
DATE_SOURCE_FILENAME_YY_HMS = "filename_yymmdd_hms"        # _210213_163653_425 · 21-03-14-21-01-17-956_deco
DATE_SOURCE_FILENAME_DMY_HMS = "filename_ddmmyyyy_hms"     # Untitled_31012018_081523_002
DATE_SOURCE_FILENAME_YY_COMPACT = "filename_yymmddhhmmss"  # 0406161702513010852612 (앞 12자리 YYMMDDHHMMSS)
DATE_SOURCE_EXIF_MODIFIED = "exif_modified"           # EXIF DateTime(306) — DateTimeOriginal 이 사라진 사본용
DATE_ONLY_SOURCES = (DATE_SOURCE_FILENAME_MS, DATE_SOURCE_FILENAME_YYMMDD, DATE_SOURCE_FILENAME_YMD)   # 시각 없이 날짜만 쓰는 출처 — 원본 EXIF 에는 쓰지 않습니다
# 파일 이름의 시각을 믿기 어려운 출처 — 원본 EXIF 는 그대로 두고 DB 촬영일(taken_at)에만 씁니다.
#  · filename_unix: 카카오톡 등이 붙인 유닉스 타임스탬프(1404707634212.jpg) — 받은·저장한 때일 수 있음
#  · 두 자리 연도 시각 이름 — 저장·전송한 때일 수 있음
FILENAME_TIME_NO_EXIF_SOURCES = (DATE_SOURCE_FILENAME_UNIX, DATE_SOURCE_FILENAME_YY_HMS,
                                 DATE_SOURCE_FILENAME_DMY_HMS, DATE_SOURCE_FILENAME_YY_COMPACT)
_ISO6709 = re.compile(r"^([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)?")


def _unix_ref_now(now=None):
    if now is None:
        return datetime.now(UNIX_FILENAME_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=UNIX_FILENAME_TZ)
    return now.astimezone(UNIX_FILENAME_TZ)


def unix_filename_datetime(name, now=None):
    """파일 이름 속 유닉스 타임스탬프(13자리 ms 또는 10자리 초)를 KST 시각(ISO)으로 돌려줍니다.
    안전 범위(2010-01-01 00:00:00 KST ~ 현재 시각+1일)를 벗어나면 None — 숫자 ID·1970년 오인식을 막습니다."""
    text = str(name or "")
    m = _UNIX_NAME_MS.search(text)
    if m:
        seconds = int(m.group(1)) / 1000.0
    else:
        m = _UNIX_NAME_SEC.search(text)
        if not m:
            return None
        seconds = int(m.group(1))
    try:
        dt = datetime.fromtimestamp(seconds, UNIX_FILENAME_TZ)
    except (OverflowError, OSError, ValueError):
        return None
    if dt < UNIX_FILENAME_MIN or dt > _unix_ref_now(now) + timedelta(days=1):
        return None
    return dt.replace(tzinfo=None).isoformat(timespec="seconds")


# 파일 이름 앞자리 6자리 YYMMDD 날짜: 230615_어쩌고.jpg · 230615-여행.png · 230615 사진.jpeg
# 시각은 없이 날짜만 있는 이름이라, 촬영일(taken_at)도 시간을 지어 붙이지 않고 날짜만 YYYY-MM-DD 로 채웁니다.
# 2000+YY 로만 읽습니다 (1900년대 오인식 없음). 맨 앞에서만 보고, 달력에 없는 날짜·미래 날짜는 거부합니다.
_YYMMDD_NAME = re.compile(r"^\s*(\d{2})(\d{2})(\d{2})(?=[\s_\-.])")
YYMMDD_FILENAME_YEAR_BASE = 2000


def _yymmdd_ref_date(now=None):
    """YYMMDD 해석의 기준 날짜 (기본: 지금 KST 날짜)."""
    if now is None:
        return datetime.now(UNIX_FILENAME_TZ).date()
    if isinstance(now, datetime):
        if now.tzinfo is not None:
            now = now.astimezone(UNIX_FILENAME_TZ)
        return now.date()
    return now


def yymmdd_filename_date(name, now=None):
    """파일 이름 앞자리 6자리 YYMMDD(`230615_어쩌고.jpg`)를 날짜(YYYY-MM-DD)로 돌려줍니다.
    - 시각은 없습니다 — 시간(00:00:00 등)을 지어 붙이지 않습니다.
    - 2000+YY 로 읽고, 현재 날짜+1일보다 뒤(미래)거나 달력에 없는 날짜(991345·230230)는 None.
    - 파일 이름(경로의 마지막 조각) 맨 앞에서만 봅니다 — IMG_230615.jpg · 20230615_123456.jpg 는 해당 없음."""
    text = str(name or "")
    base = text.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    m = _YYMMDD_NAME.match(base)
    if not m:
        return None
    yy, mo, dd = (int(g) for g in m.groups())
    try:
        day = datetime(YYMMDD_FILENAME_YEAR_BASE + yy, mo, dd).date()
    except ValueError:
        return None
    if day > _yymmdd_ref_date(now) + timedelta(days=1):
        return None
    return day.isoformat()


# 밀리초까지 붙은 이름: img_20230324180337012.jpg · 20201023144626975.jpg · KakaoTalk_20160425_104122847.jpg
# 이 시각은 찍은 때가 아니라 편집·저장·전송한 때입니다. EXIF 가 남은 같은 형식 25장과 견주면 시각은 모두 3시간 이상
# 늦었고 날짜는 23장이 같았습니다. 그래서 시각은 버리고 날짜만 촬영일로 씁니다.
_NAME_DATETIME_MS = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})[-_]?(\d{2})(\d{2})(\d{2})\d{3}(?!\d)")


def ms_filename_date(name, now=None):
    """밀리초까지 붙은 파일 이름(YYYYMMDDHHMMSSmmm)의 날짜(YYYY-MM-DD). 시각은 돌려주지 않습니다.
    달력·시계에 없는 값이거나 현재 날짜+1일보다 뒤(미래)면 None — 긴 숫자 ID 오인식을 막습니다."""
    m = _NAME_DATETIME_MS.search(str(name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
    if not m:
        return None
    try:
        day = datetime(*map(int, m.groups())).date()
    except ValueError:
        return None
    if day > _yymmdd_ref_date(now) + timedelta(days=1):
        return None
    return day.isoformat()


# 두 자리 연도를 앞세운 시각이 붙은 이름 — 시각(초)까지 촬영일로 씁니다. 밀리초 3자리는 버립니다.
#   _210213_163653_425.jpg           → 2021-02-13T16:36:53  (이름 앞 _YYMMDD_HHMMSS_mmm)
#   21-03-14-21-01-17-956_deco.jpg   → 2021-03-14T21:01:17  (YY-MM-DD-HH-MM-SS-mmm)
#   Untitled_31012018_081523_002.jpg → 2018-01-31T08:15:23  (Untitled_일월년_시분초 — 날짜가 일·월·년 순)
#   0406161702513010852612.jpeg      → 2004-06-16T17:02:51  (숫자만 있는 긴 이름의 앞 12자리 YYMMDDHHMMSS, 뒤는 일련번호)
# 어느 것이나 달력·시계에 없는 값·2000년 미만·지금(KST)+1일보다 뒤(미래)는 버리고, 숫자열의 일부만 잘라 읽지 않도록
# 앞뒤 경계를 막습니다.
_YY_HMS_US_RE = re.compile(r"(?<!\d)_(\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_(\d{3})(?!\d)")
_YY_HMS_DASH_RE = re.compile(r"(?<!\d)(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{3})(?!\d)")
_UNTITLED_DMY_HMS_RE = re.compile(
    r"^\s*Untitled_(\d{2})(\d{2})(\d{4})_(\d{2})(\d{2})(\d{2})(?:_\d{3})?(?=\.[^.]+$|$)")
_YY_COMPACT_HMS_RE = re.compile(r"^\s*(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\d*$")


def _filename_ref_now(now=None):
    """파일 이름 시각이 허용하는 기준 시각 (KST). now 는 datetime/None."""
    if now is None:
        return datetime.now(UNIX_FILENAME_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=UNIX_FILENAME_TZ)
    return now.astimezone(UNIX_FILENAME_TZ)


def _filename_dt_iso(dt, now=None):
    """2000-01-01 ~ 지금(KST)+1일 사이의 달력·시계 값이면 ISO(초까지), 아니면 None."""
    limit = _filename_ref_now(now).replace(tzinfo=None) + timedelta(days=1)
    if dt < datetime(2000, 1, 1) or dt > limit:
        return None
    return dt.isoformat(timespec="seconds")


def _yy_hms_iso(yy, mo, dd, hh, mi, ss, now=None):
    """2000+YY년 시각 — 범위 밖·달력에 없는 값이면 None."""
    try:
        dt = datetime(2000 + int(yy), int(mo), int(dd), int(hh), int(mi), int(ss))
    except ValueError:
        return None
    return _filename_dt_iso(dt, now)


def yytime_filename_datetime(name, now=None):
    """파일 이름에 두 자리 연도와 시각이 붙은 형식을 읽어 (ISO 시각, date_source) 로 돌려줍니다.

    - `_210213_163653_425.jpg` · `21-03-14-21-01-17-956_deco.jpg` → filename_yymmdd_hms (밀리초는 버림)
    - `Untitled_31012018_081523_002.jpg` → filename_ddmmyyyy_hms (일·월·년 순)
    - `0406161702513010852612.jpeg` → filename_yymmddhhmmss (숫자만 있는 이름의 앞 12자리, 뒤는 일련번호)
    없으면 (None, None).
    """
    text = str(name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    m = _YY_HMS_US_RE.search(text)
    if m:
        value = _yy_hms_iso(*m.groups()[:6], now=now)
        if value:
            return value, DATE_SOURCE_FILENAME_YY_HMS
    m = _YY_HMS_DASH_RE.search(text)
    if m:
        value = _yy_hms_iso(*m.groups()[:6], now=now)
        if value:
            return value, DATE_SOURCE_FILENAME_YY_HMS
    m = _UNTITLED_DMY_HMS_RE.match(text)
    if m:
        dd, mo, yyyy, hh, mi, ss = m.groups()
        try:
            dt = datetime(int(yyyy), int(mo), int(dd), int(hh), int(mi), int(ss))
        except ValueError:
            dt = None
        if dt is not None:
            value = _filename_dt_iso(dt, now)
            if value:
                return value, DATE_SOURCE_FILENAME_DMY_HMS
    stem = text.rsplit(".", 1)[0] if "." in text else text
    m = _YY_COMPACT_HMS_RE.match(stem)
    if m:
        value = _yy_hms_iso(*m.groups(), now=now)
        if value:
            return value, DATE_SOURCE_FILENAME_YY_COMPACT
    return None, None


def exif_modified_datetime(value, now=None):
    """EXIF DateTime(태그 306, exif_modified_at)을 taken_at 대체 시각으로 쓸 수 있으면 ISO(초까지) 로 돌려줍니다.
    - DateTimeOriginal(촬영일)이 사라진 리사이즈 사본(DSC04266 등)에서 남는 마지막 시각입니다.
    - YYYY-MM-DDTHH:MM:SS (뒤에 오프셋이 붙어 있으면 시간 부분만) — 2000-01-01 ~ 지금(KST)+1일 범위 밖
      (1970·0000 같은 시계 미설정 값, 미래 값)이거나 형식이 깨졌으면 None.
    """
    text = str(value or "").strip()
    if len(text) < 19:
        return None
    try:
        dt = datetime.fromisoformat(text[:19])
    except ValueError:
        return None
    return _filename_dt_iso(dt, now)


def date_only_from_filename(name, now=None):
    """날짜만 믿을 수 있는 파일 이름의 (날짜, date_source). 밀리초 이름 → 앞자리 YYMMDD 순. 없으면 (None, None)."""
    day = ms_filename_date(name, now=now)
    if day:
        return day, DATE_SOURCE_FILENAME_MS
    day = yymmdd_filename_date(name, now=now)
    return (day, DATE_SOURCE_FILENAME_YYMMDD) if day else (None, None)


# ---------------------------------------------------------------- 파일명·폴더명 자동 날짜 추정
# EXIF 촬영일(taken_at)이 비어 있는 사진의 촬영일을 파일명 → 폴더명(안쪽부터) 순으로 추정합니다.
#  · YYYYMMDD · YYYY-MM-DD / YYYY.MM.DD / YYYY_MM_DD · YYMMDD(2000+YY)
#  · 앞뒤가 숫자인 숫자열(7~8자리 이상 ID)·미래 날짜·달력에 없는 날짜·2000-01-01 미만은 제외
#  · 이미 EXIF 촬영일이 있는 사진은 절대 덮어쓰지 않습니다 (index_file 에서 taken_at 이 빈 경우에만 부름)
AUTO_DATE_MIN = datetime(2000, 1, 1).date()
_AUTO_DATE_TZ = timezone(timedelta(hours=9))
_AUTO_DATE_COMPACT_RE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")            # 20261220
_AUTO_DATE_SEP_RE = re.compile(r"(?<!\d)(20\d{2})([._-])(\d{2})\2(\d{2})(?!\d)")   # 2023-09-22 · 2021_05_23
_AUTO_DATE_YYMMDD_START_RE = re.compile(r"^\s*(\d{2})(\d{2})(\d{2})(?=[\s_\-~.(]|$)")  # 050117~050201 · 080211-15
_AUTO_DATE_YYMMDD_TOKEN_RE = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)")
_AUTO_DATE_ALPHA_PREFIX_RE = re.compile(r"^[A-Za-z]{2,4}$")


def _auto_date_ref_day(now=None):
    """자동 추정이 허용하는 마지막 날짜 (오늘, KST). now 는 datetime/date/None."""
    if now is None:
        return datetime.now(_AUTO_DATE_TZ).date()
    if isinstance(now, datetime):
        if now.tzinfo is not None:
            now = now.astimezone(_AUTO_DATE_TZ)
        return now.date()
    return now


def _auto_date_valid(year, month, day, now=None):
    """2000-01-01 ~ 오늘(+1일 여유) 사이의 달력 날짜면 YYYY-MM-DD, 아니면 None."""
    try:
        value = datetime(int(year), int(month), int(day)).date()
    except (TypeError, ValueError):
        return None
    if value < AUTO_DATE_MIN or value > _auto_date_ref_day(now) + timedelta(days=1):
        return None
    return value.isoformat()


# 파일 이름 맨 앞의 명시적 날짜 YYYY-MM-DD · YYYY_MM_DD (시각 없음): 2021-02-04_알림장_001_1507808687.jpg
# 끝의 10자리 숫자를 유닉스 초로 읽는 unix_filename_datetime 보다 이 앞자리 날짜를 우선합니다.
# 키즈노트 첨부 ID(1507808687 등)를 유닉스 초로 오인해 촬영일이 2017-10-12 처럼 바뀌는 것을 막습니다.
_YMD_PREFIX_NAME = re.compile(r"^\s*((?:19|20)\d{2})([-_])(\d{2})\2(\d{2})(?!\d)")


def ymd_prefix_filename_date(name, now=None):
    """파일 이름 맨 앞의 YYYY-MM-DD · YYYY_MM_DD 날짜를 YYYY-MM-DD 로 돌려줍니다 (시각 없음).
    달력에 없는 날짜·2000-01-01 미만·미래 날짜(오늘+1일 초과)는 None. 맨 앞에서만 봅니다 — IMG_2021-02-04.jpg 는 해당 없음."""
    base = str(name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    m = _YMD_PREFIX_NAME.match(base)
    if not m:
        return None
    return _auto_date_valid(m.group(1), m.group(3), m.group(4), now)


def auto_date_from_name(name, now=None):
    """파일명·폴더명 한 조각에서 촬영일로 확실한 날짜(YYYY-MM-DD)만 뽑습니다. 없으면 None.

    - YYYY-MM-DD · YYYY.MM.DD · YYYY_MM_DD · YYYYMMDD (앞뒤가 숫자가 아닌 것만)
    - 앞자리 YYMMDD (뒤가 구분자 또는 끝: 050117~050201·080211-15 는 시작일)
    - 'Me_041227'처럼 2~4자 영문 접두어 + 구분자 뒤의 YYMMDD (숫자 ID 뒤 6자리 851439459_120807 은 제외)
    - 달력에 없는 날짜·미래 날짜·2000-01-01 미만은 버립니다.
    """
    text = str(name or "")
    if not text.strip():
        return None
    for m in _AUTO_DATE_SEP_RE.finditer(text):
        day = _auto_date_valid(m.group(1), m.group(3), m.group(4), now)
        if day:
            return day
    for m in _AUTO_DATE_COMPACT_RE.finditer(text):
        day = _auto_date_valid(m.group(1), m.group(2), m.group(3), now)
        if day:
            return day
    m = _AUTO_DATE_YYMMDD_START_RE.match(text)
    if m:
        day = _auto_date_valid(2000 + int(m.group(1)), m.group(2), m.group(3), now)
        if day:
            return day
    for m in _AUTO_DATE_YYMMDD_TOKEN_RE.finditer(text):
        if m.start() == 0:
            continue                      # 맨 앞은 위에서 이미 봤습니다
        prev_ch = text[m.start() - 1]
        if prev_ch not in "_-~.( ":
            continue                      # 숫자열에 붙은 6자리(예: 851439459)·글자에 붙은 숫자는 제외
        prefix = text[:m.start() - 1].strip()
        if not _AUTO_DATE_ALPHA_PREFIX_RE.match(prefix):
            continue                      # 숫자 ID·긴 낱말 뒤의 6자리는 날짜로 보지 않습니다 (Me_041227 만 허용)
        day = _auto_date_valid(2000 + int(m.group(1)), m.group(2), m.group(3), now)
        if day:
            return day
    return None


def estimate_taken_at_from_path(file_name, rel_path="", now=None):
    """EXIF 촬영일이 비어 있는 사진의 촬영일을 파일명 → 폴더명(안쪽 폴더부터 역순) 순으로 추정합니다. 없으면 None.
    반환: {"taken_at", "source": "filename"|"folder", "matched", "detail"} — detail 은 photo_history 에 남길 문구.
    """
    name = str(file_name or "")
    rel = str(rel_path or "").replace("\\", "/")
    if not name and rel:
        name = rel.rsplit("/", 1)[-1]
    when, date_source = filename_datetime_with_source(name, now=now)
    if when:
        return {"taken_at": when, "source": "filename", "matched": name, "date_source": date_source,
                "detail": f"파일명에서 촬영일 자동 추정 ({name} → {when})"}
    day = auto_date_from_name(name, now=now)
    if day:
        return {"taken_at": day, "source": "filename", "matched": name,
                "detail": f"파일명에서 촬영일 자동 추정 ({name} → {day})"}
    dirname = rel.rsplit("/", 1)[0] if "/" in rel else ""
    for seg in reversed([p for p in dirname.split("/") if p]):
        day = auto_date_from_name(seg, now=now)
        if day:
            return {"taken_at": day, "source": "folder", "matched": seg,
                    "detail": f"폴더명에서 촬영일 자동 추정 ({seg} → {day})"}
    return None


# ---------------------------------------------------------------- 촬영일 후보 추출 (AI 텍스트·파일명·폴더명)
# EXIF 촬영일(taken_at)이 없는 사진의 이미 저장된 글(photo_ai.text_in_image · photo_ai.caption)과
# 파일 이름·폴더 이름에서 날짜 후보만 뽑습니다. 원본 파일·EXIF 는 건드리지 않고, 새 모델도 부르지 않습니다.
# 허용 범위: 2000-01-01 ~ 오늘(KST). 미래 날짜·달력에 없는 날짜·주민번호/전화번호 안의 숫자는 제외합니다.
DATE_CANDIDATE_SOURCE_LABELS = {
    "text_in_image": "사진 속 글자",
    "caption": "AI 설명",
    "filename": "파일명",
    "folder": "폴더명",
}
DATE_CANDIDATE_SOURCE_PRIORITY = ("text_in_image", "caption", "filename", "folder")
DATE_CANDIDATE_MIN = datetime(2000, 1, 1).date()
DATE_CANDIDATE_TZ = timezone(timedelta(hours=9))
_CONFIDENCE_HIGH = "높음"
_CONFIDENCE_MEDIUM = "보통"

_FULL_DATE_SEP_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})([-./])(\d{1,2})\2(\d{1,2})(?!\d)")
_FULL_DATE_KO_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_COMPACT_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?!\d)")
_SHORT_DATE_APOSTROPHE_RE = re.compile(
    r"['’‘]\s?(\d{2})\s*([-./])\s*(\d{2})\s*\2\s*(\d{2})(?!\d)")
_SHORT_DATE_APOSTROPHE_SPACE_RE = re.compile(r"['’‘]\s?(\d{2})\s+(\d{2})\s+(\d{2})(?!\d)")
# 2자리 연도 — 명확한 구분자(- . /)가 있는 형식만. 전화번호·번호 나열 안의 숫자 조각은 양옆을 막아 걸러냅니다.
_SHORT_DATE_RE = re.compile(r"(?<!\d)(?<!\d[-./])(\d{2})([-./])(\d{2})\2(\d{2})(?!\d)(?![-./]\d)")
_RESIDENT_NUMBER_RE = re.compile(r"(?<!\d)\d{6}\s?[-.]?\s?\d{7}(?!\d)")
_PHONE_NUMBER_RE = re.compile(r"(?<!\d)0\d{1,2}[-.\s]\d{3,4}[-.\s]\d{4}(?!\d)")


def date_candidate_today(now=None):
    """촬영일 후보로 허용하는 마지막 날짜 (오늘, KST)."""
    if now is None:
        return datetime.now(DATE_CANDIDATE_TZ).date()
    if isinstance(now, datetime):
        if now.tzinfo is not None:
            now = now.astimezone(DATE_CANDIDATE_TZ)
        return now.date()
    return now


def _valid_date_candidate(year, month, day, now=None):
    """2000-01-01 ~ 오늘 범위의 달력 날짜면 date 를, 아니면 None."""
    try:
        value = datetime(int(year), int(month), int(day)).date()
    except (TypeError, ValueError):
        return None
    if value < DATE_CANDIDATE_MIN or value > date_candidate_today(now):
        return None
    return value


def _date_candidate_snippet(text, start, end, radius=30):
    raw = str(text or "")[max(0, start - radius):min(len(str(text or "")), end + radius)]
    flat = re.sub(r"\s+", " ", raw).strip()
    if len(flat) > 100:
        flat = flat[:99].rstrip() + "…"
    prefix = "…" if start > radius else ""
    suffix = "…" if end + radius < len(str(text or "")) else ""
    return prefix + flat + suffix


def extract_date_candidates_from_text(text, *, now=None, allow_compact=False):
    """글 속에서 촬영일 후보 날짜(YYYY-MM-DD)를 모두 찾습니다.

    - YYYY-MM-DD · YYYY.MM.DD · YYYY/MM/DD · YYYY년 M월 D일 (높음)
    - 'YY MM DD · 'YY.MM.DD · YY-MM-DD 처럼 구분자가 명확한 2자리 연도 (보통) — 2000+YY
    - allow_compact=True 이면 파일명·폴더명의 YYYYMMDD 도 (높음)
    - 2000-01-01 ~ 오늘 범위 밖(미래·옛날)이거나 달력에 없는 날짜는 버립니다.
    - 주민번호·전화번호 안에 우연히 들어간 숫자는 버립니다.
    반환: [{candidate_date, confidence, kind, matched, snippet, start, end}, ...] (글에 나온 순서)
    """
    text = str(text or "")
    if not text.strip():
        return []
    excluded = [m.span() for m in _RESIDENT_NUMBER_RE.finditer(text)]
    excluded += [m.span() for m in _PHONE_NUMBER_RE.finditer(text)]

    found = []

    def add(m, year, month, day, kind, confidence):
        start, end = m.span()
        if any(start < eb and end > ea for ea, eb in excluded):
            return
        value = _valid_date_candidate(year, month, day, now)
        if value is None:
            return
        found.append({
            "candidate_date": value.isoformat(), "confidence": confidence, "kind": kind,
            "matched": m.group(0).strip(), "snippet": _date_candidate_snippet(text, start, end),
            "start": start, "end": end,
        })

    for m in _FULL_DATE_SEP_RE.finditer(text):
        add(m, m.group(1), m.group(3), m.group(4), "full", _CONFIDENCE_HIGH)
    for m in _FULL_DATE_KO_RE.finditer(text):
        add(m, m.group(1), m.group(2), m.group(3), "full", _CONFIDENCE_HIGH)
    if allow_compact:
        for m in _COMPACT_DATE_RE.finditer(text):
            add(m, m.group(1), m.group(2), m.group(3), "compact", _CONFIDENCE_HIGH)
    for m in _SHORT_DATE_APOSTROPHE_RE.finditer(text):
        add(m, 2000 + int(m.group(1)), m.group(3), m.group(4), "short", _CONFIDENCE_MEDIUM)
    for m in _SHORT_DATE_APOSTROPHE_SPACE_RE.finditer(text):
        add(m, 2000 + int(m.group(1)), m.group(2), m.group(3), "short", _CONFIDENCE_MEDIUM)
    for m in _SHORT_DATE_RE.finditer(text):
        add(m, 2000 + int(m.group(1)), m.group(3), m.group(4), "short", _CONFIDENCE_MEDIUM)

    # 겹치는 매치(예: 2023-06-15 안의 23-06-15)는 더 긴 것을 남기고, 같은 날짜가 여러 번 나오면 처음 것만 남깁니다
    found.sort(key=lambda c: (c["start"], -(c["end"] - c["start"])))
    kept, seen_dates = [], set()
    for cand in found:
        if any(cand["start"] < k["end"] and cand["end"] > k["start"] for k in kept):
            continue
        if cand["candidate_date"] in seen_dates:
            continue
        seen_dates.add(cand["candidate_date"])
        kept.append(cand)
    return kept


def pick_date_candidate(source_texts, now=None):
    """출처별 글에서 사진 한 장의 대표 날짜 후보 하나를 고릅니다.

    source_texts: {"text_in_image": str|list, "caption": ..., "filename": ..., "folder": ...}
    우선순위: text_in_image(사진 속 글자) → caption(AI 설명) → filename(파일명) → folder(폴더명).
    한 출처 안에서는 신뢰도 높음 → 앞에 나온 것을 고르고, caption 은 설명 기반이라 보통으로 낮춥니다.
    돌려줌: {candidate_date, source, source_label, confidence, kind, matched, snippet} 또는 None.
    """
    if not isinstance(source_texts, dict):
        return None
    for source in DATE_CANDIDATE_SOURCE_PRIORITY:
        texts = source_texts.get(source)
        if texts is None:
            continue
        if isinstance(texts, str):
            texts = [texts]
        matched = []
        for idx, text in enumerate(texts):
            if not text:
                continue
            cands = extract_date_candidates_from_text(
                text, now=now, allow_compact=source in ("filename", "folder"))
            for cand in cands:
                item = dict(cand)
                if source == "caption":
                    item["confidence"] = _CONFIDENCE_MEDIUM
                matched.append((0 if item["confidence"] == _CONFIDENCE_HIGH else 1, idx, item["start"], item))
        if not matched:
            continue
        matched.sort(key=lambda t: (t[0], t[1], t[2]))
        best = matched[0][3]
        best.pop("start", None)
        best.pop("end", None)
        best.update(source=source, source_label=DATE_CANDIDATE_SOURCE_LABELS[source])
        return best
    return None


def filename_datetime_with_source(name, now=None):
    """파일 이름의 날짜·시각과 그 출처(date_source).
    우선순위: 이름의 날짜+시각(_NAME_DATETIME) → 'filename', 맨 앞의 날짜 YYYY-MM-DD·YYYY_MM_DD(날짜만) → 'filename_ymd',
    유닉스 타임스탬프 → 'filename_unix',
    두 자리 연도 시각(_YYMMDD_HHMMSS_mmm·YY-MM-DD-HH-MM-SS-mmm·Untitled_DDMMYYYY_HHMMSS·YYMMDDHHMMSS 앞자리)
    → 'filename_yymmdd_hms'·'filename_ddmmyyyy_hms'·'filename_yymmddhhmmss',
    밀리초까지 붙은 이름(날짜만) → 'filename_ms', 앞자리 YYMMDD(날짜만, 시각 없음) → 'filename_yymmdd'."""
    text = str(name or "")
    for m in _NAME_DATETIME.finditer(text):
        try:
            return datetime(*map(int, m.groups())).isoformat(), DATE_SOURCE_FILENAME
        except ValueError:
            continue        # 앞쪽 숫자열이 잘못된 시각이어도 뒤의 정상 시각(…_20130624181902)을 계속 봅니다
    # 맨 앞 날짜(2021-02-04_알림장_001_1507808687.jpg)는 끝의 10자리 숫자(키즈노트 첨부 ID)를 유닉스 초로 읽기 전에 씁니다
    day = ymd_prefix_filename_date(text, now=now)
    if day:
        return day, DATE_SOURCE_FILENAME_YMD
    value = unix_filename_datetime(text, now=now)
    if value:
        return value, DATE_SOURCE_FILENAME_UNIX
    value, source = yytime_filename_datetime(text, now=now)
    if value:
        return value, source
    return date_only_from_filename(text, now=now)


def _name_datetime(name, now=None):
    """파일 이름의 날짜·시각 (예: 20190823_212041, 2019-08-01-15-07-42, kakaotalk_1404707634212,
    YYMMDD 날짜만 230615_어쩌고.jpg → '2023-06-15'). 휴대폰·카메라·카카오톡은 현지 시각(KST)으로 붙입니다."""
    return filename_datetime_with_source(name, now=now)[0]


# ---------------------------------------------------------------- 파일 이름 시각 → EXIF 촬영일
# 편집 도구·메신저를 거치며 촬영일(EXIF DateTimeOriginal)이 사라져도 파일 이름에는 찍은 시각이 남아 있는
# 사진이 많습니다 (예: 2019-08-01-15-07-42.jpg). 그 시각을 원본 파일의 EXIF 에 넣습니다.
#
# 화질 손실 없이 쓰려고 이미지를 다시 압축하지 않고 메타데이터만 바꿔 끼웁니다.
#   JPEG : EXIF(APP1) 세그먼트만 새 TIFF 로 바꿈 (없으면 SOI 뒤에 추가). SOS 뒤 픽셀 데이터는 바이트 그대로
#   PNG  : eXIf 청크만 새 TIFF 로 바꿈 (없으면 IDAT 앞에 추가). IDAT 는 그대로
#   WebP : EXIF 청크가 이미 있을 때만 그 내용을 바꿈 (없는 파일에 새로 넣으려면 구조를 크게 고쳐야 해 건너뜀)
#   그 밖(HEIC·TIFF·RAW·GIF 등): 건너뛰고 사유를 알립니다
# 기존 EXIF(제조사·회전·GPS·MakerNote·썸네일)는 값 그대로 옮기고 위치(오프셋)만 다시 계산합니다.
# ⚠️ .psd(Photoshop)는 절대 여기에 넣지 않습니다 — PSD 는 EXIF APP1/eXIf 를 끼워 넣는 컨테이너가 아니라 파일이 손상됩니다
EXIF_DATE_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".webp"}
EXIF_DATE_FORMAT = "%Y:%m:%d %H:%M:%S"
TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
TAG_IFD_EXIF, TAG_IFD_GPS, TAG_IFD_INTEROP = 0x8769, 0x8825, 0xA005
TAG_DATETIME_ORIGINAL, TAG_OFFSET_TIME_ORIGINAL = 0x9003, 0x9011
TAG_THUMB_OFFSET, TAG_THUMB_LENGTH = 0x0201, 0x0202
_POINTER_TAGS = {TAG_IFD_EXIF, TAG_IFD_GPS, TAG_IFD_INTEROP, TAG_THUMB_OFFSET, TAG_THUMB_LENGTH}


def exif_taken_at(path):
    """파일 EXIF 의 DateTimeOriginal. {"has": 태그가 있는지, "raw": 값, "taken_at": ISO(+오프셋), "error": 사유}.
    읽는 데는 Pillow 를 씁니다 (JPEG·PNG·WebP·HEIC 모두)."""
    from PIL import Image, ExifTags
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    out = {"has": False, "raw": None, "taken_at": None, "error": None}
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            try:
                ifd = exif.get_ifd(ExifTags.IFD.Exif) if exif else {}
            except Exception:
                ifd = {}
            root = exif if exif else {}
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out
    # analyze_image 와 같게 Exif IFD 를 먼저, 없으면 IFD0 의 값도 봅니다 (도구에 따라 IFD0 에 넣기도 합니다)
    raw = ifd.get(TAG_DATETIME_ORIGINAL)
    offset = ifd.get(TAG_OFFSET_TIME_ORIGINAL)
    if raw in (None, b"", ""):
        raw = root.get(TAG_DATETIME_ORIGINAL)
    if raw in (None, b"", ""):
        return out
    out["has"] = True
    out["raw"] = _text(raw)
    out["taken_at"] = _exif_date(raw, offset)
    return out


def _tiff_entries(raw, endian, offset):
    """TIFF 의 IFD 하나를 읽어 ([{tag, type, count, value(바이트)}], 다음 IFD 오프셋) 을 돌려줍니다."""
    if offset <= 0 or offset + 2 > len(raw):
        return [], 0
    n = struct.unpack_from(endian + "H", raw, offset)[0]
    entries = []
    for i in range(n):
        pos = offset + 2 + 12 * i
        if pos + 12 > len(raw):
            break
        tag, typ, count = struct.unpack_from(endian + "HHI", raw, pos)
        if typ not in TIFF_TYPE_SIZES or count > (1 << 24):
            continue  # 알 수 없는 형식의 태그는 옮기지 않습니다
        size = TIFF_TYPE_SIZES[typ] * count
        if size <= 4:
            value = raw[pos + 8:pos + 8 + size]
        else:
            voff = struct.unpack_from(endian + "I", raw, pos + 8)[0]
            value = raw[voff:voff + size] if 0 < voff < len(raw) else b""
        entries.append({"tag": tag, "type": typ, "count": count, "value": value.ljust(size, b"\x00")})
    nxt_pos = offset + 2 + 12 * n
    nxt = struct.unpack_from(endian + "I", raw, nxt_pos)[0] if nxt_pos + 4 <= len(raw) else 0
    return entries, nxt


def _ifd_pointer(entries, tag, endian):
    """IFD 항목 중 다른 IFD 를 가리키는 태그(0x8769 등)의 오프셋. 없으면 0."""
    for e in entries:
        if e["tag"] == tag and e["type"] in (4, 13) and len(e["value"]) >= 4:
            return struct.unpack(endian + "I", e["value"][:4])[0]
    return 0


def _tiff_tag_map(tiff):
    """TIFF 의 태그를 {(IFD 이름, 태그): 값 바이트} 로. EXIF 를 다시 만들 때 값이 그대로인지 확인하는 데 씁니다."""
    if not tiff or tiff[:2] not in (b"II", b"MM"):
        return {}
    endian = "<" if tiff[:2] == b"II" else ">"
    try:
        if struct.unpack_from(endian + "H", tiff, 2)[0] != 42:
            return {}
        ifd0, nxt = _tiff_entries(tiff, endian, struct.unpack_from(endian + "I", tiff, 4)[0])
        out = {("ifd0", e["tag"]): e["value"] for e in ifd0}
        exif_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(ifd0, TAG_IFD_EXIF, endian))
        out.update({("exif", e["tag"]): e["value"] for e in exif_ifd})
        gps_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(ifd0, TAG_IFD_GPS, endian))
        out.update({("gps", e["tag"]): e["value"] for e in gps_ifd})
        interop_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(exif_ifd, TAG_IFD_INTEROP, endian))
        out.update({("interop", e["tag"]): e["value"] for e in interop_ifd})
        ifd1, _ = _tiff_entries(tiff, endian, nxt)
        out.update({("ifd1", e["tag"]): e["value"] for e in ifd1})
        return out
    except (struct.error, IndexError, ValueError):
        return {}


def _compose_tiff(endian, ifd0, exif_ifd, gps_ifd, interop_ifd, ifd1, thumb):
    """IFD 들을 TIFF 바이트로 다시 씁니다. 값이 4바이트보다 긴 태그와 썸네일은 IFD 뒤에 모으고,
    가리키는 태그(Exif/GPS/Interop IFD, 썸네일)의 오프셋은 새 위치로 채웁니다."""
    def u32(v):
        return struct.pack(endian + "I", v)

    ifds = {
        "ifd0": [e for e in ifd0 if e["tag"] not in (TAG_IFD_EXIF, TAG_IFD_GPS)],
        "exif": [e for e in exif_ifd if e["tag"] != TAG_IFD_INTEROP],
        "gps": list(gps_ifd),
        "interop": list(interop_ifd),
        "ifd1": [e for e in ifd1 if e["tag"] not in (TAG_THUMB_OFFSET, TAG_THUMB_LENGTH)],
    }
    if thumb:
        ifds["ifd1"].append({"tag": TAG_THUMB_OFFSET, "type": 4, "count": 1, "value": u32(0)})
        ifds["ifd1"].append({"tag": TAG_THUMB_LENGTH, "type": 4, "count": 1, "value": u32(len(thumb))})
    if ifds["exif"]:
        ifds["ifd0"].append({"tag": TAG_IFD_EXIF, "type": 4, "count": 1, "value": u32(0)})
    if ifds["gps"]:
        ifds["ifd0"].append({"tag": TAG_IFD_GPS, "type": 4, "count": 1, "value": u32(0)})
    if ifds["interop"]:
        ifds["exif"].append({"tag": TAG_IFD_INTEROP, "type": 4, "count": 1, "value": u32(0)})
    order = ["ifd0", "exif", "gps", "interop", "ifd1"]
    for key in order:
        ifds[key].sort(key=lambda e: e["tag"])
    offsets, pos = {}, 8
    for key in order:
        if key != "ifd0" and not ifds[key]:
            offsets[key] = 0
            continue
        offsets[key] = pos
        pos += 2 + 12 * len(ifds[key]) + 4

    def set_pointer(entries, tag, target):
        for e in entries:
            if e["tag"] == tag:
                e["value"] = u32(target)

    if ifds["exif"]:
        set_pointer(ifds["ifd0"], TAG_IFD_EXIF, offsets["exif"])
    if ifds["gps"]:
        set_pointer(ifds["ifd0"], TAG_IFD_GPS, offsets["gps"])
    if ifds["interop"]:
        set_pointer(ifds["exif"], TAG_IFD_INTEROP, offsets["interop"])
    data = bytearray()
    data_start = pos
    for key in order:
        for e in ifds[key]:
            if len(e["value"]) > 4:
                e["offset"] = pos
                data.extend(e["value"])
                if len(e["value"]) % 2:
                    data.extend(b"\x00")
                pos += len(e["value"]) + len(e["value"]) % 2
    if thumb:
        set_pointer(ifds["ifd1"], TAG_THUMB_OFFSET, data_start + len(data))
        data.extend(thumb)
    out = bytearray(b"II" if endian == "<" else b"MM")
    out.extend(struct.pack(endian + "H", 42))
    out.extend(u32(offsets["ifd0"]))
    for key in order:
        entries = ifds[key]
        if key != "ifd0" and not entries:
            continue
        out.extend(struct.pack(endian + "H", len(entries)))
        for e in entries:
            out.extend(struct.pack(endian + "HHI", e["tag"], e["type"], e["count"]))
            if len(e["value"]) <= 4:
                out.extend(e["value"] + b"\x00" * (4 - len(e["value"])))
            else:
                out.extend(u32(e["offset"]))
        out.extend(u32(offsets["ifd1"] if key == "ifd0" and ifds["ifd1"] else 0))
    if len(out) != data_start:
        raise ValueError("EXIF 구조를 다시 만드는 데 실패했습니다")
    out.extend(data)
    return bytes(out)


def _tiff_with_date(tiff, value):
    """TIFF(APP1 의 'Exif\\0\\0' 뒤) 에 DateTimeOriginal(value: 'YYYY:MM:DD HH:MM:SS')을 넣은 새 TIFF.
    tiff 가 비어 있으면 최소 EXIF 를 새로 만듭니다."""
    if tiff[:2] == b"MM":
        endian = ">"
    elif tiff[:2] == b"II":
        endian = "<"
    else:
        endian, tiff = "<", b""
    thumb = b""
    if tiff:
        if struct.unpack_from(endian + "H", tiff, 2)[0] != 42:
            raise ValueError("EXIF 구조를 이해하지 못했습니다 (TIFF 헤더)")
        ifd0, nxt = _tiff_entries(tiff, endian, struct.unpack_from(endian + "I", tiff, 4)[0])
        exif_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(ifd0, TAG_IFD_EXIF, endian))
        gps_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(ifd0, TAG_IFD_GPS, endian))
        interop_ifd, _ = _tiff_entries(tiff, endian, _ifd_pointer(exif_ifd, TAG_IFD_INTEROP, endian))
        ifd1, _ = _tiff_entries(tiff, endian, nxt)
        t_off = _ifd_pointer(ifd1, TAG_THUMB_OFFSET, endian)
        t_len = _ifd_pointer(ifd1, TAG_THUMB_LENGTH, endian)
        if t_off and t_len and t_off + t_len <= len(tiff):
            thumb = tiff[t_off:t_off + t_len]
        else:
            ifd1 = []   # 썸네일이 없으면 IFD1 도 필요 없습니다
    else:
        ifd0, exif_ifd, gps_ifd, interop_ifd, ifd1 = [], [], [], [], []
    exif_ifd = [e for e in exif_ifd if e["tag"] != TAG_DATETIME_ORIGINAL]
    exif_ifd.append({"tag": TAG_DATETIME_ORIGINAL, "type": 2, "count": len(value) + 1,
                     "value": value.encode("ascii", "replace") + b"\x00"})
    return _compose_tiff(endian, ifd0, exif_ifd, gps_ifd, interop_ifd, ifd1, thumb)


def _jpeg_segments(data):
    """JPEG 의 마커 세그먼트 [(marker, 시작, 끝)] 과 픽셀 데이터(SOS) 시작 위치. SOS 는 마커+길이 바이트부터."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("JPEG 파일이 아닙니다")
    segs, i, sos = [], 2, None
    while i < len(data):
        if data[i] != 0xFF:
            raise ValueError("JPEG 구조를 이해하지 못했습니다")
        start = i
        while i < len(data) and data[i] == 0xFF:
            i += 1
        if i >= len(data):
            break
        marker = data[i]
        i += 1
        if marker == 0xDA:      # SOS: 여기서부터 압축된 픽셀 데이터
            sos = start
            break
        if marker == 0xD9:      # EOI
            segs.append((marker, start, i))
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            segs.append((marker, start, i))
            continue
        if i + 2 > len(data):
            raise ValueError("JPEG 세그먼트가 잘렸습니다")
        ln = struct.unpack_from(">H", data, i)[0]
        end = i + ln
        if ln < 2 or end > len(data):
            raise ValueError("JPEG 세그먼트 길이가 잘못되었습니다")
        segs.append((marker, start, end))
        i = end
    if sos is None:
        raise ValueError("JPEG 픽셀 데이터(SOS)를 찾지 못했습니다")
    return segs, sos


def _jpeg_exif_tiff(data):
    """JPEG 의 EXIF(APP1) 세그먼트에서 TIFF 부분. 없으면 b""."""
    segs, _ = _jpeg_segments(data)
    for marker, start, end in segs:
        if marker == 0xE1 and data[start + 4:start + 10] == b"Exif\x00\x00":
            return data[start + 10:end]
    return b""


def _jpeg_with_exif(data, tiff):
    """JPEG 의 EXIF(APP1) 세그먼트만 새 TIFF 로 바꿔 끼운 새 바이트. SOS 뒤 픽셀 데이터는 그대로입니다."""
    segs, sos = _jpeg_segments(data)
    payload = b"Exif\x00\x00" + tiff
    if len(payload) + 2 > 0xFFFF:
        raise ValueError("EXIF 가 너무 커서 JPEG 에 넣을 수 없습니다")
    seg = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    old = [i for i, (marker, start, end) in enumerate(segs)
           if marker == 0xE1 and data[start + 4:start + 10] == b"Exif\x00\x00"]
    out = bytearray(data[:2])
    if old:
        first = old[0]
        for idx, (marker, start, end) in enumerate(segs):
            if idx == first:
                out.extend(seg)
            elif idx not in old:
                out.extend(data[start:end])
            # EXIF 세그먼트가 여럿이면 첫 자리에만 새로 씁니다
    else:
        insert_at = 0
        for idx, (marker, start, end) in enumerate(segs):
            if marker == 0xE0:      # JFIF(APP0) 바로 뒤가 EXIF 의 자리
                insert_at = idx + 1
                break
        placed = False
        if insert_at >= len(segs):
            out.extend(seg)
            placed = True
        for idx, (marker, start, end) in enumerate(segs):
            if not placed and idx == insert_at:
                out.extend(seg)
                placed = True
            out.extend(data[start:end])
    out.extend(data[sos:])
    return bytes(out)


def _png_chunks(data):
    """PNG 청크 [(종류, 시작, 끝, 본문 시작, 본문 끝)]. 시그니처가 아니면 ValueError."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("PNG 파일이 아닙니다")
    chunks, pos = [], 8
    while pos + 8 <= len(data):
        ln = struct.unpack_from(">I", data, pos)[0]
        typ = data[pos + 4:pos + 8]
        end = pos + 8 + ln + 4
        if end > len(data):
            raise ValueError("PNG 청크가 잘렸습니다")
        chunks.append((typ, pos, end, pos + 8, pos + 8 + ln))
        if typ == b"IEND":
            break
        pos = end
    if not chunks:
        raise ValueError("PNG 청크를 찾지 못했습니다")
    return chunks


def _png_exif_tiff(data):
    for typ, start, end, ds, de in _png_chunks(data):
        if typ == b"eXIf":
            return data[ds:de]
    return b""


def _png_with_exif(data, tiff):
    """PNG 의 eXIf 청크만 새 TIFF 로 바꿔 끼운 새 바이트. IDAT(픽셀)는 그대로입니다."""
    chunks = _png_chunks(data)

    def chunk(typ, body):
        return struct.pack(">I", len(body)) + typ + body + struct.pack(">I", zlib.crc32(typ + body) & 0xFFFFFFFF)

    exif_at = next((i for i, c in enumerate(chunks) if c[0] == b"eXIf"), None)
    out = bytearray(data[:8])
    placed = False
    if exif_at is not None:
        for i, (typ, start, end, ds, de) in enumerate(chunks):
            out.extend(chunk(b"eXIf", tiff) if i == exif_at else data[start:end])
        placed = True
    else:
        for typ, start, end, ds, de in chunks:
            if not placed and typ == b"IDAT":
                out.extend(chunk(b"eXIf", tiff))
                placed = True
            out.extend(data[start:end])
        if not placed:
            out.extend(chunk(b"eXIf", tiff))
    out.extend(data[chunks[-1][2]:])   # IEND 뒤에 남은 바이트
    return bytes(out)


def _webp_chunks(data):
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("WebP 파일이 아닙니다")
    chunks, pos = [], 12
    while pos + 8 <= len(data):
        fourcc = data[pos:pos + 4]
        ln = struct.unpack_from("<I", data, pos + 4)[0]
        end = pos + 8 + ln + (ln & 1)
        if end > len(data):
            raise ValueError("WebP 청크가 잘렸습니다")
        chunks.append((fourcc, pos, end, pos + 8, pos + 8 + ln))
        pos = end
    return chunks


def _webp_exif_tiff(data):
    for fourcc, start, end, ds, de in _webp_chunks(data):
        if fourcc == b"EXIF":
            return data[ds:de]
    return b""


def _webp_with_exif(data, tiff):
    """WebP 의 EXIF 청크를 새 TIFF 로 바꿉니다 (이미 EXIF 가 있는 파일만 — 없으면 구조를 새로 만들어야 함)."""
    chunks = _webp_chunks(data)
    if not any(c[0] == b"EXIF" for c in chunks):
        raise ValueError("WebP 에는 EXIF 를 새로 넣지 않습니다 (이미 있는 파일만 고칩니다)")
    out = bytearray(data[:12])
    for fourcc, start, end, ds, de in chunks:
        if fourcc == b"EXIF":
            out.extend(b"EXIF" + struct.pack("<I", len(tiff)) + tiff + (b"\x00" if len(tiff) & 1 else b""))
        else:
            out.extend(data[start:end])
    out[4:8] = struct.pack("<I", len(out) - 8)
    return bytes(out)


def _image_format(data):
    """파일 내용으로 본 형식 (jpeg · png · webp). 확장자가 틀린 파일도 바로 잡습니다."""
    if data[:2] == b"\xff\xd8":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("JPEG·PNG·WebP 파일이 아닙니다")


def _exif_tiff(data):
    fmt = _image_format(data)
    if fmt == "jpeg":
        return _jpeg_exif_tiff(data)
    if fmt == "png":
        return _png_exif_tiff(data)
    return _webp_exif_tiff(data)


def _pixel_fingerprint(data):
    """픽셀(압축) 데이터만 골라낸 지문. EXIF 를 넣은 뒤 이 값이 같으면 화질 손실이 없습니다."""
    h = hashlib.sha256()
    fmt = _image_format(data)
    if fmt == "jpeg":
        _, sos = _jpeg_segments(data)
        h.update(data[sos:])
    elif fmt == "png":
        for typ, start, end, ds, de in _png_chunks(data):
            if typ == b"IDAT":
                h.update(data[ds:de])
    else:
        for fourcc, start, end, ds, de in _webp_chunks(data):
            if fourcc != b"EXIF":
                h.update(data[start:end])
    return h.hexdigest()


def write_datetime_original(path, taken_at):
    """원본 사진 파일의 EXIF DateTimeOriginal 을 taken_at(ISO)으로 씁니다. 픽셀은 다시 압축하지 않습니다.
    쓰기 전에 확인하고(값 보존·픽셀 동일·다시 읽기) 통과할 때만 임시 파일에서 바꿔 끼웁니다(os.replace).
    성공하면 {"format", "size", "mtime", "ctime", "taken_at"} — 실패는 ValueError(사유)."""
    import io as _io
    from PIL import Image, ExifTags
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in EXIF_DATE_EXTENSIONS:
        raise ValueError(f"{ext or '확장자 없음'} 형식에는 EXIF 를 직접 쓸 수 없습니다")
    try:
        dt = datetime.fromisoformat(taken_at)
    except ValueError:
        raise ValueError(f"쓸 수 없는 촬영일입니다: {taken_at}") from None
    value = dt.strftime(EXIF_DATE_FORMAT)
    st = path.stat()
    data = path.read_bytes()
    fmt = _image_format(data)
    before = _pixel_fingerprint(data)
    tiff = _exif_tiff(data)
    old_tags = _tiff_tag_map(tiff)
    new_tiff = _tiff_with_date(tiff, value)
    if fmt == "jpeg":
        new_data = _jpeg_with_exif(data, new_tiff)
    elif fmt == "png":
        new_data = _png_with_exif(data, new_tiff)
    else:
        new_data = _webp_with_exif(data, new_tiff)
    if _pixel_fingerprint(new_data) != before:
        raise ValueError("픽셀 데이터가 달라져 쓰지 않았습니다")
    new_tags = _tiff_tag_map(new_tiff)
    lost = [k for k, v in old_tags.items() if k[1] not in _POINTER_TAGS and new_tags.get(k) != v]
    if lost:
        raise ValueError("EXIF 태그를 그대로 옮기지 못해 쓰지 않았습니다: "
                         + ", ".join(f"0x{t:04x}" for _, t in lost[:5]))
    try:
        with Image.open(path) as img:
            orig = (img.size, img.mode)
        with Image.open(_io.BytesIO(new_data)) as img:
            after = (img.size, img.mode)
            got = _text(img.getexif().get_ifd(ExifTags.IFD.Exif).get(TAG_DATETIME_ORIGINAL))
    except Exception as exc:
        raise ValueError(f"EXIF 를 넣은 파일을 다시 읽지 못해 쓰지 않았습니다 ({type(exc).__name__}: {exc})"[:200]) from None
    if orig != after:
        raise ValueError("EXIF 를 넣은 뒤 이미지 크기·색상 모드가 달라져 쓰지 않았습니다")
    if got != value:
        raise ValueError(f"EXIF 를 넣었지만 촬영일이 {got or '없음'} 으로 읽혀 쓰지 않았습니다")
    tmp = path.with_name(path.name + ".exif-tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(new_data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, st.st_mode & 0o7777)   # FAT 처럼 권한이 없는 매체는 그대로 둡니다
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    mtime = time.time()
    os.utime(path, (st.st_atime, mtime))   # 읽은 시각은 그대로, 수정 시각은 내용이 바뀐 지금
    st2 = path.stat()
    return {"format": fmt.upper(), "size": st2.st_size,
            "mtime": datetime.fromtimestamp(st2.st_mtime, timezone.utc).isoformat(timespec="seconds"),
            "ctime": datetime.fromtimestamp(st2.st_ctime, timezone.utc).isoformat(timespec="seconds"),
            "taken_at": dt.isoformat()}


def _move_content_rows(conn, old_sha, new_sha, copy_only=False):
    """사진 내용(sha256)에 딸린 기록(태그·AI 분석·좋아요·민감·설명·회전·링크)을 새 내용으로 옮깁니다.
    copy_only=True 면 옛 기록을 지우지 않습니다 (옛 내용이 다른 사본에도 남아 있을 때). 커밋은 부르는 쪽에서."""
    if old_sha == new_sha:
        return
    old = conn.execute(
        "SELECT sensitive, hidden, low_priority, rotation, liked, disliked, note, user_title, view_count, click_count FROM photo_flags WHERE sha256 = ?",
        (old_sha,)).fetchone()
    if old:
        keep_row = conn.execute("SELECT hidden FROM photo_flags WHERE sha256 = ?", (new_sha,)).fetchone()
        keep_hidden = (keep_row[0] if keep_row is not None else 0) or 0
        hidden, hidden_action = merged_hidden(conn, new_sha, keep_hidden, old_sha, old["hidden"])
        conn.execute(
            """INSERT INTO photo_flags (sha256, sensitive, hidden, low_priority, rotation, liked, disliked, note, user_title, view_count, click_count, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(sha256) DO UPDATE SET
                   sensitive = MAX(COALESCE(photo_flags.sensitive, 0), COALESCE(excluded.sensitive, 0)),
                   hidden = excluded.hidden,
                   low_priority = MAX(COALESCE(photo_flags.low_priority, 0), COALESCE(excluded.low_priority, 0)),
                   rotation = COALESCE(photo_flags.rotation, excluded.rotation),
                   liked = MAX(COALESCE(photo_flags.liked, 0), COALESCE(excluded.liked, 0)),
                   disliked = MAX(COALESCE(photo_flags.disliked, 0), COALESCE(excluded.disliked, 0)),
                   note = COALESCE(photo_flags.note, excluded.note),
                   user_title = COALESCE(photo_flags.user_title, excluded.user_title),
                   view_count = COALESCE(photo_flags.view_count, 0) + COALESCE(excluded.view_count, 0),
                   click_count = COALESCE(photo_flags.click_count, 0) + COALESCE(excluded.click_count, 0),
                   updated_at = excluded.updated_at""",
            (new_sha, old["sensitive"] or 0, hidden, old["low_priority"] or 0, old["rotation"] or 0,
             old["liked"] or 0, old["disliked"] or 0, old["note"], old["user_title"], old["view_count"] or 0,
             old["click_count"] or 0, now_iso()))
        record_carried_unhide(conn, new_sha, hidden_action)
    conn.execute(
        """INSERT INTO photo_tags (sha256, tag, source) SELECT ?, tag, source FROM photo_tags WHERE sha256 = ?
           ON CONFLICT(sha256, tag) DO UPDATE SET source =
               CASE WHEN excluded.source = 'user' THEN 'user' ELSE photo_tags.source END""",
        (new_sha, old_sha))
    ai_cols = [r[1] for r in conn.execute("PRAGMA table_info(photo_ai)") if r[1] != "sha256"]
    conn.execute(
        f"""INSERT INTO photo_ai (sha256, {', '.join(ai_cols)})
            SELECT ?, {', '.join(ai_cols)} FROM photo_ai WHERE sha256 = ? ON CONFLICT(sha256) DO NOTHING""",
        (new_sha, old_sha))
    conn.execute(
        """INSERT INTO photo_links (sha256, url, title, created_at)
           SELECT ?, url, title, created_at FROM photo_links o WHERE o.sha256 = ?
             AND NOT EXISTS (SELECT 1 FROM photo_links n WHERE n.sha256 = ? AND n.url = o.url) ORDER BY o.id""",
        (new_sha, old_sha, new_sha))
    conn.execute("""INSERT OR IGNORE INTO photo_person_hidden (sha256, person_id, applied)
                    SELECT ?, person_id, applied FROM photo_person_hidden WHERE sha256 = ?""", (new_sha, old_sha))
    if not copy_only:
        for table in ("photo_ai", "photo_flags", "photo_tags", "photo_links", "photo_person_hidden"):
            conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (old_sha,))


def _clone_photo_row(conn, src_id, **overrides):
    """photos 행을 그대로 복사해 새 행을 만듭니다 (overrides 의 컬럼만 바꿈). 새 id 를 돌려줍니다."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(photos)") if r[1] != "id"]
    exprs, params = [], []
    for c in cols:
        if c in overrides:
            exprs.append("?")
            params.append(overrides[c])
        else:
            exprs.append(c)
    cur = conn.execute(f"INSERT INTO photos ({', '.join(cols)}) SELECT {', '.join(exprs)} FROM photos WHERE id = ?",
                       params + [src_id])
    return cur.lastrowid


def _drop_photo_if_unreferenced(conn, photo_id):
    """그 사진을 가리키는 파일 위치가 하나도 없으면 photos 행과 딸린 기록을 지웁니다 (지웠으면 True).
    같은 내용이 정리함에서 되돌려질 수 있으면 기록은 남겨 둡니다 (지운 사진의 태그·메모는 되돌릴 수 없으므로)."""
    row = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if row is None:
        return False
    if conn.execute("SELECT 1 FROM photo_files WHERE photo_id = ? LIMIT 1", (photo_id,)).fetchone():
        return False
    sha = row["sha256"]
    conn.execute("DELETE FROM photo_similar_pairs WHERE a = ? OR b = ?", (photo_id, photo_id))
    conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
    if not conn.execute("SELECT 1 FROM photo_trash WHERE sha256 = ? AND restored_at IS NULL AND purged_at IS NULL",
                        (sha,)).fetchone():
        for table in ("photo_ai", "photo_flags", "photo_tags", "photo_links"):
            conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (sha,))
    return True


def migrate_content(conn, old_photo_id, new_photo_id):
    """내용이 바뀐 사진(픽셀은 같고 EXIF 만 바뀐 경우 등)의 기록을 새 내용으로 옮기고,
    옛 사진 행을 아무 파일도 쓰지 않으면 지웁니다. 커밋은 부르는 쪽에서. 지웠으면 True."""
    old = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (old_photo_id,)).fetchone()
    new = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (new_photo_id,)).fetchone()
    if not old or not new:
        return False
    _move_content_rows(conn, old["sha256"], new["sha256"], copy_only=True)
    return _drop_photo_if_unreferenced(conn, old_photo_id)


def sync_exif_change(conn, row, new_sha, size, mtime, ctime, taken_at):
    """EXIF 를 써서 파일 내용(sha256)이 바뀐 뒤 photos·photo_files 와 내용 기준 표를 맞춥니다 (커밋함).
    row: photo_files 행(id=file_id, photo_id, sha256). 반환 {"photos": updated|split|merged, "pairs_dirty": bool}

    - 이 파일이 그 내용의 유일한 사본이면 photos 행의 내용·촬영일만 바꿉니다 (사진 id·비슷한 사진 쌍 유지)
    - 같은 내용의 사진이 이미 DB 에 있으면 그 사진으로 합칩니다 (태그·좋아요·설명은 합쳐서)
    - 옛 내용이 다른 사본(정리함·연결 안 된 매체)에도 있으면 그 사본의 사진 행은 그대로 두고 이 파일만 새 행으로 뺍니다
    """
    old_photo_id, old_sha, fid = row["photo_id"], row["sha256"], row["file_id"]
    ts = now_iso()
    same = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (new_sha,)).fetchone()
    others = conn.execute("SELECT 1 FROM photo_files WHERE photo_id = ? AND id != ? LIMIT 1",
                          (old_photo_id, fid)).fetchone() is not None
    pairs_dirty = False
    if same is not None and same["id"] != old_photo_id:
        target = same["id"]
        conn.execute("UPDATE photos SET taken_at = COALESCE(taken_at, ?) WHERE id = ?", (taken_at, target))
        _move_content_rows(conn, old_sha, new_sha, copy_only=True)
        new_photo_id, action, pairs_dirty = target, "merged", True
    elif others:
        new_photo_id = _clone_photo_row(conn, old_photo_id, sha256=new_sha, size_bytes=size, taken_at=taken_at)
        _move_content_rows(conn, old_sha, new_sha, copy_only=True)
        action, pairs_dirty = "split", True
    else:
        conn.execute("UPDATE photos SET sha256 = ?, size_bytes = ?, taken_at = ? WHERE id = ?",
                     (new_sha, size, taken_at, old_photo_id))
        _move_content_rows(conn, old_sha, new_sha, copy_only=False)
        new_photo_id, action = old_photo_id, "updated"
    conn.execute("""UPDATE photo_files SET photo_id = ?, size_bytes = ?, modified_at = ?, changed_at = ?, last_seen_at = ?
                    WHERE id = ?""", (new_photo_id, size, mtime, ctime, ts, fid))
    if action == "merged":
        _drop_photo_if_unreferenced(conn, old_photo_id)   # 합친 뒤 남은 옛 사진 행 정리 (파일 행을 옮긴 뒤에)
    try:   # 📅 양력 기념일 자동 태그: 촬영일이 바뀐 사진에 맞게 source='date_auto' 태그를 맞춥니다
        pdt.sync_photo_date_tags(conn, new_photo_id, taken_at, new_sha, actor="자동")
    except Exception as exc:
        print(f"[!] 기념일 자동 태그를 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)
    conn.commit()
    return {"photos": action, "pairs_dirty": pairs_dirty}


def _fill_exif_before_hash(path, ext, db_taken_at=None):
    """스캔 중 새 파일·바뀐 파일: 촬영일(EXIF)이 없고 이름에 날짜·시각이 있으면 그 시각을 EXIF 로 씁니다.
    채웠으면 write_datetime_original 결과(+date_source), 아니면 None.
    - YYMMDD(230615_…)·밀리초 이름처럼 날짜만 쓰는 이름은 원본 EXIF 를 고치지 않습니다.
    - 카카오톡 등 유닉스 타임스탬프·두 자리 연도 시각 이름(FILENAME_TIME_NO_EXIF_SOURCES)은 저장·전송 시각일 수
      있어 원본 EXIF 는 그대로 두고 DB taken_at 추정값으로만 씁니다."""
    name_dt, date_source = filename_datetime_with_source(path.name)
    if not name_dt:
        return None
    if date_source in DATE_ONLY_SOURCES:
        return None         # 날짜만 있는 이름 — 시간을 지어 EXIF 에 쓰지 않고 DB taken_at 만 날짜로 채웁니다
    if date_source in FILENAME_TIME_NO_EXIF_SOURCES:
        return None         # 유닉스 타임스탬프·두 자리 연도 시각 이름 — 저장 시각일 수 있어 원본 EXIF 는 그대로 둡니다
    if db_taken_at and db_taken_at[:19] != name_dt:
        return None         # DB 에 다른 촬영일이 있으면(사람이 고친 값 등) 파일을 건드리지 않습니다
    cur = exif_taken_at(path)
    if cur["error"] or cur["taken_at"]:
        return None         # 이미 EXIF 촬영일이 있는 사진은 절대 덮어쓰지 않습니다
    try:
        res = write_datetime_original(path, name_dt)
    except ValueError as exc:
        if ext == ".webp" and "EXIF 를 새로 넣지 않습니다" in str(exc):
            return None     # WebP 는 EXIF 가 이미 있는 파일만 고칩니다 (스캔 로그를 채우지 않게 조용히 건너뜀)
        print(f"[!] {path.name}: EXIF 촬영일을 쓰지 못했습니다 — {exc}", flush=True)
        return None
    except OSError as exc:
        print(f"[!] {path.name}: EXIF 촬영일을 쓰지 못했습니다 — {exc}", flush=True)
        return None
    if isinstance(res, dict):
        res["date_source"] = date_source
    return res


def fill_exif_file(conn, roots, file_id, dry_run=False):
    """photo_files 한 행의 파일에 파일 이름의 시각을 EXIF 로 채우고 DB 를 맞춥니다.
    roots: {매체 이름: 연결된 루트 경로}. 반환 {"status", "reason", "media", "rel_path", "taken_at"}.
    status: filled | planned | db_only | skipped (사유는 reason)"""
    row = conn.execute(
        """SELECT f.id AS file_id, f.photo_id, f.rel_path, f.file_name, f.size_bytes, m.name AS media,
                  p.sha256, p.taken_at
           FROM photo_files f JOIN media m ON m.id = f.media_id JOIN photos p ON p.id = f.photo_id
           WHERE f.id = ?""", (file_id,)).fetchone()
    if row is None:
        return {"status": "skipped", "reason": "파일 기록이 없습니다"}
    out = {"media": row["media"], "rel_path": row["rel_path"]}
    name = row["file_name"] or row["rel_path"].rsplit("/", 1)[-1]
    name_dt, date_source = filename_datetime_with_source(name)
    if not name_dt:
        return {**out, "status": "skipped", "reason": "파일 이름에 날짜·시각이 없습니다"}
    if date_source in DATE_ONLY_SOURCES:
        return {**out, "status": "skipped", "reason": "파일 이름에서 날짜만 쓸 수 있어 EXIF 시각을 쓸 수 없습니다"}
    if date_source in FILENAME_TIME_NO_EXIF_SOURCES:
        return {**out, "status": "skipped", "reason": "파일 이름의 시각은 저장 시각일 수 있어 원본 EXIF 에 쓰지 않습니다"}
    if row["taken_at"]:
        return {**out, "status": "skipped", "reason": "이미 촬영일이 있습니다"}
    root = roots.get(row["media"])
    if root is None:
        return {**out, "status": "skipped", "reason": "매체가 연결되어 있지 않습니다"}
    path = (root / row["rel_path"]).resolve()
    if not _inside(root, path) or not path.is_file():
        return {**out, "status": "skipped", "reason": "파일이 없습니다"}
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {**out, "status": "skipped", "reason": f"파일을 읽지 못했습니다: {exc}"}
    if row["size_bytes"] is not None and size != row["size_bytes"]:
        return {**out, "status": "skipped", "reason": "인덱싱 후 파일이 바뀌었습니다 (다시 스캔 필요)"}
    ext = path.suffix.lower()
    if ext not in EXIF_DATE_EXTENSIONS:
        return {**out, "status": "skipped", "reason": f"{ext or '확장자 없음'} 형식에는 EXIF 를 쓸 수 없습니다"}
    cur = exif_taken_at(path)
    if cur["error"]:
        return {**out, "status": "skipped", "reason": f"EXIF 를 읽지 못했습니다 ({cur['error']})"}
    if cur["taken_at"]:
        # 파일에는 촬영일이 있는데 DB 에만 없습니다 → 파일은 두고 DB 만 고칩니다
        if not dry_run:
            conn.execute("UPDATE photos SET taken_at = ? WHERE id = ?", (cur["taken_at"], row["photo_id"]))
            conn.commit()
        return {**out, "status": "db_only", "taken_at": cur["taken_at"]}
    if dry_run:
        return {**out, "status": "planned", "taken_at": name_dt}
    try:
        res = write_datetime_original(path, name_dt)
    except (ValueError, OSError) as exc:
        return {**out, "status": "skipped", "reason": str(exc)[:200]}
    # 자동 처리 기록은 아래 sync_exif_change 의 커밋에 함께 들어갑니다 (파일을 고쳤으니 기록도 남김)
    record_auto_log(conn, "exif_fill", target=f"{row['media']}:{row['rel_path']}", photo_id=row["photo_id"],
                    sha256=row["sha256"], detail=f"파일명 시각 기록 ({res['taken_at']}, date_source={date_source})")
    new_sha = sha256_file(path)
    sync = sync_exif_change(conn, row, new_sha, res["size"], res["mtime"], res["ctime"], res["taken_at"])
    return {**out, "status": "filled", "taken_at": res["taken_at"], "format": res["format"],
            "pairs_dirty": sync["pairs_dirty"]}


def cmd_fill_exif_dates(conn, cfg, media_names=None, dry_run=False, limit=0):
    """촬영일(EXIF DateTimeOriginal)이 없는데 파일 이름에 시각이 있는 사진에 그 시각을 원본 파일에 씁니다.
    이미 색인된 사진을 대상으로 하며, 원본 파일을 고치므로 --dry-run 으로 먼저 확인하는 것이 좋습니다."""
    roots = _connected_roots(cfg)
    if media_names:
        roots = {name: path for name, path in roots.items() if name in media_names}
    if not roots:
        print("[!] 연결된 매체가 없습니다 (config.json 의 photo_index.media 와 연결 상태를 확인하세요)")
        return 0
    if disk_detach.active():
        print("[i] 디스크 분리 준비 중이라 원본 EXIF 쓰기를 건너뜁니다.")
        return 0
    rows = conn.execute(
        """SELECT f.id AS file_id FROM photos p JOIN photo_files f ON f.photo_id = p.id
           JOIN media m ON m.id = f.media_id
           WHERE p.taken_at IS NULL AND COALESCE(p.media_type, 'image') = 'image' AND f.missing = 0
           ORDER BY p.id, f.id""").fetchall()
    print(f"[*] 촬영일 없는 사진의 파일 {len(rows):,}개를 봅니다 (매체: {', '.join(sorted(roots))})"
          + (" — 미리보기" if dry_run else ""))
    stats, reasons = Counter(), Counter()
    dirty = False       # 사진 행이 새로 생기거나 합쳐졌으면 비슷한 사진 쌍을 다시 계산합니다
    t0 = time.time()
    for r in rows:
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 원본 EXIF 쓰기를 중단합니다.")
            break
        if limit and stats["filled"] + stats["planned"] + stats["db_only"] >= limit:
            break
        res = fill_exif_file(conn, roots, r["file_id"], dry_run=dry_run)
        stats[res["status"]] += 1
        dirty = dirty or bool(res.get("pairs_dirty"))
        if res["status"] in ("filled", "planned", "db_only"):
            print(f"  [{res['status']}] {res.get('media')}:{res.get('rel_path')} → {res.get('taken_at')}", flush=True)
        else:
            reasons[res.get("reason") or "?"] += 1
            if sum(reasons.values()) <= 15:
                print(f"  [건너뜀] {res.get('media')}:{res.get('rel_path')} — {res.get('reason')}", flush=True)
    print(f"[+] {'미리보기' if dry_run else '완료'} ({time.time() - t0:.0f}초): "
          + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    for reason, n in reasons.most_common(6):
        print(f"    건너뜀 {n:,}개 — {reason}")
    if dirty:
        compute_similar_pairs(conn)   # 내용이 바뀌어 사진 행이 나뉘거나 합쳐졌습니다
    return 0


def backfill_unix_filename_dates(conn, dry_run=False, limit=0, now=None):
    """DB 에 촬영일(taken_at)이 비어 있는 사진 가운데 파일 이름이 카카오톡 등 유닉스 타임스탬프
    (`kakaotalk_1404707634212.jpg` · `1404707634_1.jpg`)인 것의 taken_at 을 KST 시각으로 채웁니다.

    - 이미 촬영일이 있는 사진(taken_at IS NOT NULL)은 절대 덮어쓰지 않습니다.
    - 원본 파일·EXIF 는 건드리지 않고 DB 의 photos.taken_at 만 채웁니다.
    - 처리한 사진은 photo_auto_log(action='exif_fill')에 date_source=filename_unix 로 기록합니다.
    반환: {"candidates": 후보 수, "updated": 채운 수, "items": [...]}
    """
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, f.rel_path, f.file_name, m.name AS media
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
                JOIN media m ON m.id = f.media_id
           WHERE p.taken_at IS NULL OR TRIM(p.taken_at) = ''
           ORDER BY p.id, f.id""").fetchall()
    items, seen = [], set()
    for r in rows:
        photo_id = r["photo_id"]
        if photo_id in seen:
            continue
        name = r["file_name"] or str(r["rel_path"] or "").rsplit("/", 1)[-1]
        when = unix_filename_datetime(name, now=now)
        if not when:
            continue
        seen.add(photo_id)
        items.append({"photo_id": photo_id, "sha256": r["sha256"], "media": r["media"],
                      "rel_path": r["rel_path"], "taken_at": when,
                      "date_source": DATE_SOURCE_FILENAME_UNIX})
        if limit and len(items) >= limit:
            break
    if dry_run:
        return {"candidates": len(items), "updated": 0, "items": items}
    updated = 0
    for item in items:
        cur = conn.execute(
            "UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
            (item["taken_at"], item["photo_id"]))
        if not cur.rowcount:
            continue            # 그사이 다른 작업이 촬영일을 채웠으면 그대로 둡니다
        updated += 1
        record_auto_log(conn, "exif_fill", target=f"{item['media']}:{item['rel_path']}",
                        photo_id=item["photo_id"], sha256=item["sha256"],
                        detail=f"파일명 유닉스 타임스탬프 기록 ({item['taken_at']}, date_source={DATE_SOURCE_FILENAME_UNIX})")
        try:   # 📅 양력 기념일 자동 태그
            pdt.sync_photo_date_tags(conn, item["photo_id"], item["taken_at"], item["sha256"], actor="자동")
        except Exception:
            pass
    conn.commit()
    return {"candidates": len(items), "updated": updated, "items": items}


def backfill_unix_after_scan(conn):
    """스캔이 끝난 뒤 자동으로: 촬영일이 빈 사진 중 파일 이름이 유닉스 타임스탬프인 것을 DB 에 채웁니다.
    실패해도(잠김 등) 스캔은 성공으로 두고 경고만 남깁니다. 채운 수를 돌려줍니다 (실패 시 0)."""
    try:
        res = with_db_retry(conn, lambda: backfill_unix_filename_dates(conn))
    except sqlite3.Error as exc:
        print(f"[!] 유닉스 타임스탬프 촬영일 채우기 실패 — 다음 스캔에서 다시 시도합니다: {exc}", flush=True)
        return 0
    if res["updated"]:
        print(f"[+] 파일 이름 유닉스 타임스탬프로 촬영일 {res['updated']:,}장 채움 (KST)", flush=True)
    return res["updated"]


def cmd_backfill_unix_dates(conn, dry_run=False, limit=0, now=None):
    """`backfill-unix-dates` — taken_at 이 비어 있는 카카오톡 등 유닉스 타임스탬프 파일 이름 사진의 촬영일을 채웁니다."""
    res = backfill_unix_filename_dates(conn, dry_run=dry_run, limit=limit, now=now)
    print(f"[*] 파일 이름 유닉스 타임스탬프 후보 {res['candidates']:,}장" + (" — 미리보기" if dry_run else ""))
    for item in res["items"][:20]:
        print(f"  [{'planned' if dry_run else 'filled'}] {item['media']}:{item['rel_path']} → {item['taken_at']}")
    if res["candidates"] > 20:
        print(f"  … 외 {res['candidates'] - 20:,}장")
    print(f"[+] {'미리보기' if dry_run else '완료'}: "
          + (f"{res['candidates']:,}장" if dry_run else f"{res['updated']:,}장 채움"))
    return res


def backfill_yymmdd_filename_dates(conn, dry_run=False, limit=0, now=None):
    """DB 에 촬영일(taken_at)이 비어 있는 사진 가운데 파일 이름 앞자리가 YYMMDD
    (`230615_어쩌고 저쩌고.jpg` · `230615-x.png`)이거나 밀리초까지 붙은 이름(`img_20230324180337012.jpg`)인 것의 taken_at 을 날짜만(YYYY-MM-DD) 채웁니다.

    - 이미 촬영일이 있는 사진(taken_at IS NOT NULL)은 절대 덮어쓰지 않습니다.
    - 이름에 시각이 없거나 찍은 시각이 아니므로(밀리초 이름은 저장한 때) 00:00:00 같은 시간을 지어 붙이지 않고 날짜만 넣습니다.
    - 원본 파일·EXIF 는 건드리지 않고 DB 의 photos.taken_at 만 채웁니다.
    - 처리한 사진은 photo_auto_log(action='exif_fill')에 date_source=filename_yymmdd · filename_ms 로 기록합니다.
    반환: {"candidates": 후보 수, "updated": 채운 수, "items": [...]}
    """
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, f.rel_path, f.file_name, m.name AS media
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
                JOIN media m ON m.id = f.media_id
           WHERE p.taken_at IS NULL OR TRIM(p.taken_at) = ''
           ORDER BY p.id, f.id""").fetchall()
    items, seen = [], set()
    for r in rows:
        photo_id = r["photo_id"]
        if photo_id in seen:
            continue
        name = r["file_name"] or str(r["rel_path"] or "").rsplit("/", 1)[-1]
        day, date_source = date_only_from_filename(name, now=now)
        if not day:
            continue
        seen.add(photo_id)
        items.append({"photo_id": photo_id, "sha256": r["sha256"], "media": r["media"],
                      "rel_path": r["rel_path"], "taken_at": day,
                      "date_source": date_source})
        if limit and len(items) >= limit:
            break
    if dry_run:
        return {"candidates": len(items), "updated": 0, "items": items}
    updated = 0
    for item in items:
        cur = conn.execute(
            "UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
            (item["taken_at"], item["photo_id"]))
        if not cur.rowcount:
            continue            # 그사이 다른 작업이 촬영일을 채웠으면 그대로 둡니다
        updated += 1
        record_auto_log(conn, "exif_fill", target=f"{item['media']}:{item['rel_path']}",
                        photo_id=item["photo_id"], sha256=item["sha256"],
                        detail=f"파일명 {'날짜' if item['date_source'] == DATE_SOURCE_FILENAME_MS else 'YYMMDD 날짜'} 기록 "
                               f"({item['taken_at']}, date_source={item['date_source']})")
        try:   # 📅 양력 기념일 자동 태그
            pdt.sync_photo_date_tags(conn, item["photo_id"], item["taken_at"], item["sha256"], actor="자동")
        except Exception:
            pass
    conn.commit()
    return {"candidates": len(items), "updated": updated, "items": items}


def backfill_yymmdd_after_scan(conn):
    """스캔이 끝난 뒤 자동으로: 촬영일이 빈 사진 중 파일 이름이 YYMMDD(230615_…)로 시작하거나 밀리초까지 붙은 것의 taken_at 을
    날짜만(YYYY-MM-DD) 채웁니다. 실패해도(잠김 등) 스캔은 성공으로 두고 경고만 남깁니다.
    채운 수를 돌려줍니다 (실패 시 0)."""
    try:
        res = with_db_retry(conn, lambda: backfill_yymmdd_filename_dates(conn))
    except sqlite3.Error as exc:
        print(f"[!] 파일명 날짜(YYMMDD·밀리초) 채우기 실패 — 다음 스캔에서 다시 시도합니다: {exc}", flush=True)
        return 0
    if res["updated"]:
        print(f"[+] 파일 이름(YYMMDD·밀리초)으로 촬영일 날짜만 {res['updated']:,}장 채움", flush=True)
    return res["updated"]


def cmd_backfill_yymmdd_dates(conn, dry_run=False, limit=0, now=None):
    """`backfill-yymmdd-dates` — taken_at 이 비어 있는 YYMMDD(230615_…)·밀리초 파일 이름 사진의 촬영일을 날짜만 채웁니다."""
    res = backfill_yymmdd_filename_dates(conn, dry_run=dry_run, limit=limit, now=now)
    print(f"[*] 파일 이름 날짜(YYMMDD·밀리초) 후보 {res['candidates']:,}장" + (" — 미리보기" if dry_run else ""))
    for item in res["items"][:20]:
        print(f"  [{'planned' if dry_run else 'filled'}] {item['media']}:{item['rel_path']} → {item['taken_at']}")
    if res["candidates"] > 20:
        print(f"  … 외 {res['candidates'] - 20:,}장")
    print(f"[+] {'미리보기' if dry_run else '완료'}: "
          + (f"{res['candidates']:,}장" if dry_run else f"{res['updated']:,}장 채움"))
    return res


def backfill_filename_time_dates(conn, dry_run=False, limit=0, now=None):
    """DB 에 촬영일(taken_at)이 비어 있는 사진 가운데 파일 이름에 날짜와 시각이 함께 있는 사진
    (`_210213_163653_425.jpg` · `21-03-14-21-01-17-956_deco.jpg` · `Untitled_31012018_081523_002.jpg` ·
    `0406161702513010852612.jpeg` · `20190823_212041.jpg` · `kakaotalk_1404707634212.jpg` 등)의
    taken_at 을 시각까지(ISO, 초까지) 채웁니다. 파일 이름에서 날짜만 읽는 이름(filename_ms·filename_yymmdd)은
    다른 백필(backfill-yymmdd-dates)이 맡으므로 건너뜁니다.

    - 이미 촬영일이 있는 사진(taken_at IS NOT NULL)은 절대 덮어쓰지 않습니다.
    - 원본 파일·EXIF 는 건드리지 않고 DB 의 photos.taken_at 만 채웁니다.
    - 처리한 사진은 photo_auto_log(action='exif_fill', date_source=…) 와 사진별 히스토리
      photo_history(event_type='date_changed', actor='자동') 에 남깁니다.
    반환: {"candidates", "updated", "by_source": {date_source: 수}, "items": [...]}
    """
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, f.rel_path, f.file_name, m.name AS media
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
                JOIN media m ON m.id = f.media_id
           WHERE p.taken_at IS NULL OR TRIM(p.taken_at) = ''
           ORDER BY p.id, f.id""").fetchall()
    items, seen = [], set()
    for r in rows:
        photo_id = r["photo_id"]
        if photo_id in seen:
            continue
        name = r["file_name"] or str(r["rel_path"] or "").rsplit("/", 1)[-1]
        when, date_source = filename_datetime_with_source(name, now=now)
        if not when or date_source in DATE_ONLY_SOURCES:
            continue
        seen.add(photo_id)
        items.append({"photo_id": photo_id, "sha256": r["sha256"], "media": r["media"],
                      "rel_path": r["rel_path"], "file_name": name, "taken_at": when,
                      "date_source": date_source})
        if limit and len(items) >= limit:
            break
    if dry_run:
        return {"candidates": len(items), "updated": 0, "by_source": {}, "items": items}
    updated = 0
    by_source = Counter()
    for item in items:
        cur = conn.execute(
            "UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
            (item["taken_at"], item["photo_id"]))
        if not cur.rowcount:
            continue            # 그사이 다른 작업이 촬영일을 채웠으면 그대로 둡니다
        updated += 1
        by_source[item["date_source"]] += 1
        record_auto_log(conn, "exif_fill", target=f"{item['media']}:{item['rel_path']}",
                        photo_id=item["photo_id"], sha256=item["sha256"],
                        detail=f"파일명 시각 기록 ({item['taken_at']}, date_source={item['date_source']})")
        record_photo_history(conn, item["photo_id"], "date_changed", actor="자동",
                             detail=f"파일명에서 촬영일 자동 추정 ({item['file_name']} → {item['taken_at']})",
                             sha256=item["sha256"])
        try:   # 📅 양력 기념일 자동 태그
            pdt.sync_photo_date_tags(conn, item["photo_id"], item["taken_at"], item["sha256"], actor="자동")
        except Exception:
            pass
    conn.commit()
    return {"candidates": len(items), "updated": updated, "by_source": dict(by_source), "items": items}


def backfill_filename_time_after_scan(conn):
    """스캔이 끝난 뒤 자동으로: 촬영일이 빈 사진 중 파일 이름에 날짜와 시각이 함께 있는 것의 taken_at 을
    시각까지 채웁니다. 실패해도(잠김 등) 스캔은 성공으로 두고 경고만 남깁니다.
    채운 수를 돌려줍니다 (실패 시 0)."""
    try:
        res = with_db_retry(conn, lambda: backfill_filename_time_dates(conn))
    except sqlite3.Error as exc:
        print(f"[!] 파일명 시각 채우기 실패 — 다음 스캔에서 다시 시도합니다: {exc}", flush=True)
        return 0
    if res["updated"]:
        print(f"[+] 파일 이름 시각으로 촬영일 {res['updated']:,}장 채움", flush=True)
    return res["updated"]


def cmd_backfill_filename_time_dates(conn, dry_run=False, limit=0, now=None):
    """`backfill-filename-time-dates` — taken_at 이 비어 있는 _YYMMDD_HHMMSS_mmm · YY-MM-DD-HH-MM-SS-mmm ·
    Untitled_DDMMYYYY_HHMMSS · YYMMDDHHMMSS 앞자리 · 4자리 연도 시각 · 유닉스 타임스탬프 이름 사진의 촬영일을 시각까지 채웁니다."""
    res = backfill_filename_time_dates(conn, dry_run=dry_run, limit=limit, now=now)
    print(f"[*] 파일 이름 시각 후보 {res['candidates']:,}장" + (" — 미리보기" if dry_run else ""))
    for item in res["items"][:20]:
        print(f"  [{'planned' if dry_run else 'filled'}] {item['media']}:{item['rel_path']} → {item['taken_at']}"
              f" ({item['date_source']})")
    if res["candidates"] > 20:
        print(f"  … 외 {res['candidates'] - 20:,}장")
    print(f"[+] {'미리보기' if dry_run else '완료'}: "
          + (f"{res['candidates']:,}장" if dry_run else f"{res['updated']:,}장 채움")
          + ('' if dry_run or not res.get('by_source') else ' (' + ', '.join(f"{k} {v}" for k, v in sorted(res['by_source'].items())) + ')'))
    return res


def backfill_exif_modified_dates(conn, dry_run=False, limit=0, now=None):
    """taken_at 이 비어 있는 사진 가운데 EXIF DateTime(태그 306, exif_modified_at)이 남아 있는 사진의
    taken_at 을 그 시각(ISO, 초까지)으로 채웁니다 — DateTimeOriginal 이 사라진 리사이즈 사본
    (`Pictures/자동 올리기/DSC04266.JPG` 등)을 살리는 마지막 수단입니다.

    - 이미 촬영일이 있는 사진(taken_at IS NOT NULL)은 절대 덮어쓰지 않습니다.
    - 원본 파일·EXIF 는 건드리지 않고 DB 의 photos.taken_at 만 채웁니다.
    - 1970·0000 같은 시계 미설정 값·2000년 미만·지금(KST)+1일보다 뒤(미래)는 건너뜁니다.
    - 처리한 사진은 photo_auto_log(action='exif_fill', date_source=exif_modified) 와 사진별 히스토리
      photo_history(event_type='date_changed', actor='자동') 에 남깁니다.
    반환: {"candidates", "updated", "skipped_invalid", "items": [...]}
    """
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, p.exif_modified_at, f.rel_path, f.file_name, m.name AS media
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
                JOIN media m ON m.id = f.media_id
           WHERE (p.taken_at IS NULL OR TRIM(p.taken_at) = '')
             AND TRIM(COALESCE(p.exif_modified_at, '')) != ''
           ORDER BY p.id, f.id""").fetchall()
    items, seen, skipped = [], set(), 0
    for r in rows:
        photo_id = r["photo_id"]
        if photo_id in seen:
            continue
        when = exif_modified_datetime(r["exif_modified_at"], now=now)
        if not when:
            skipped += 1
            continue
        seen.add(photo_id)
        items.append({"photo_id": photo_id, "sha256": r["sha256"], "media": r["media"],
                      "rel_path": r["rel_path"], "file_name": r["file_name"], "taken_at": when,
                      "date_source": DATE_SOURCE_EXIF_MODIFIED})
        if limit and len(items) >= limit:
            break
    if dry_run:
        return {"candidates": len(items), "updated": 0, "skipped_invalid": skipped, "items": items}
    updated = 0
    for item in items:
        cur = conn.execute(
            "UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
            (item["taken_at"], item["photo_id"]))
        if not cur.rowcount:
            continue            # 그사이 다른 작업이 촬영일을 채웠으면 그대로 둡니다
        updated += 1
        record_auto_log(conn, "exif_fill", target=f"{item['media']}:{item['rel_path']}",
                        photo_id=item["photo_id"], sha256=item["sha256"],
                        detail=f"EXIF 수정시각 기록 ({item['taken_at']}, date_source={DATE_SOURCE_EXIF_MODIFIED})")
        record_photo_history(conn, item["photo_id"], "date_changed", actor="자동",
                             detail=f"EXIF 수정시각(DateTime)에서 촬영일 자동 추정 ({item['taken_at']})",
                             sha256=item["sha256"])
        try:   # 📅 양력 기념일 자동 태그
            pdt.sync_photo_date_tags(conn, item["photo_id"], item["taken_at"], item["sha256"], actor="자동")
        except Exception:
            pass
    conn.commit()
    return {"candidates": len(items), "updated": updated, "skipped_invalid": skipped, "items": items}


def cmd_backfill_exif_modified_dates(conn, dry_run=False, limit=0, now=None):
    """`backfill-exif-modified-dates` — taken_at 이 비어 있는 사진의 EXIF DateTime(306, exif_modified_at)으로 taken_at 을 채웁니다."""
    res = backfill_exif_modified_dates(conn, dry_run=dry_run, limit=limit, now=now)
    print(f"[*] EXIF 수정시각(DateTime) 후보 {res['candidates']:,}장 (유효하지 않아 건너뜀 {res['skipped_invalid']:,}장)"
          + (" — 미리보기" if dry_run else ""))
    for item in res["items"][:20]:
        print(f"  [{'planned' if dry_run else 'filled'}] {item['media']}:{item['rel_path']} → {item['taken_at']}")
    if res["candidates"] > 20:
        print(f"  … 외 {res['candidates'] - 20:,}장")
    print(f"[+] {'미리보기' if dry_run else '완료'}: "
          + (f"{res['candidates']:,}장" if dry_run else f"{res['updated']:,}장 채움"))
    return res


def ffprobe(path):
    """ffprobe 결과(dict). ffprobe 가 없거나 실패하면 None."""
    import shutil
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                             capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def analyze_video(path, ext):
    """동영상 정보: 길이, 해상도(회전 반영), 코덱, 촬영 시각, 기기, GPS. 지각 해시는 만들지 않아 '비슷한 사진'에서는 빠집니다."""
    r = {"media_type": "video", "format": ext.lstrip(".").upper(),
         "mime_type": {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
                       ".3gp": "video/3gpp", ".avi": "video/x-msvideo", ".mkv": "video/x-matroska", ".wmv": "video/x-ms-wmv",
                       ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".mts": "video/mp2t", ".m2ts": "video/mp2t"}.get(ext)}
    info = ffprobe(path)
    name_dt = _name_datetime(Path(path).name)
    if info is None:
        r["taken_at"] = name_dt  # ffprobe 가 없거나 못 읽는 파일: 해시·이름 날짜만
        if _ffprobe_available():
            r["error"] = "동영상을 읽을 수 없습니다 (손상되었거나 지원하지 않는 형식)"
        return r
    fmt = info.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    try:
        r["duration"] = round(float(fmt.get("duration")), 2)
    except (TypeError, ValueError):
        pass
    if video:
        r["video_codec"] = video.get("codec_name")
        w, h = video.get("width"), video.get("height")
        rot = 0
        for sd in video.get("side_data_list") or []:
            if "rotation" in sd:
                rot = int(sd["rotation"])
        rot = rot or int((video.get("tags") or {}).get("rotate", 0) or 0)
        if abs(rot) % 180 == 90:
            w, h = h, w
        r["width"], r["height"] = w, h
        if r.get("duration") is None:
            try:
                r["duration"] = round(float(video.get("duration")), 2)
            except (TypeError, ValueError):
                pass
    else:
        r["error"] = "동영상 스트림 없음"
    # 촬영 시각: 애플의 현지 시각 > 파일 이름의 시각 > UTC creation_time 을 이 기기 시간대로
    apple = tags.get("com.apple.quicktime.creationdate")
    taken = None
    if apple:
        try:
            taken = datetime.fromisoformat(apple.replace("Z", "+00:00")).isoformat()
        except ValueError:
            taken = None
    taken = taken or name_dt
    if not taken and tags.get("creation_time"):
        try:
            utc = datetime.fromisoformat(tags["creation_time"].replace("Z", "+00:00"))
            if utc.year > 1971:
                taken = utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
        except ValueError:
            pass
    r["taken_at"] = taken
    r["camera_make"] = _text(tags.get("com.apple.quicktime.make") or tags.get("make"))
    r["camera_model"] = _text(tags.get("com.apple.quicktime.model") or tags.get("model"))
    r["software"] = _text(tags.get("com.apple.quicktime.software") or tags.get("encoder"))
    loc = tags.get("com.apple.quicktime.location.iso6709") or tags.get("location")
    if loc:
        m = _ISO6709.match(loc)
        if m:
            r["gps_latitude"], r["gps_longitude"] = float(m.group(1)), float(m.group(2))
            if m.group(3):
                r["gps_altitude"] = float(m.group(3))
    extra = {k: v for k, v in tags.items()}
    r["exif_json"] = json.dumps(extra, ensure_ascii=False) if extra else None
    return r


def _ffprobe_available():
    import shutil
    return bool(shutil.which("ffprobe"))


def video_frame(path, max_side, seek="1"):
    """동영상의 장면 하나(PIL 이미지). seek(기본: 앞쪽 1초, 짧으면 맨 앞) 지점의 장면을 ffmpeg 로 뽑습니다. 회전은 ffmpeg 가 반영."""
    from PIL import Image
    import io as _io
    scale = f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'"
    try:
        first = f"{max(0.0, float(seek)):.3f}"
    except (TypeError, ValueError):
        first = "1.000"
    candidates = [first]
    if first not in ("0.000", "-0.000"):
        candidates.append("0.000")   # 요청한 시각에서 못 뽑으면 맨 앞 장면으로 폴백
    for pos in candidates:
        try:
            out = subprocess.run(["ffmpeg", "-v", "error", "-ss", pos, "-i", str(path), "-frames:v", "1", "-vf", scale,
                                  "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "-"],
                                 capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            break
        if out.returncode == 0 and out.stdout:
            img = Image.open(_io.BytesIO(out.stdout))
            img.load()
            return img
    raise RuntimeError("동영상 장면을 뽑지 못했습니다")


VIDEO_COLLAGE_POINTS = (0.2, 0.5, 0.8)   # 동영상 AI 분석 콜라주 장면 위치 (초반 20% · 중반 50% · 후반 80%)
VIDEO_COLLAGE_MIN_DURATION = 3.0          # 이보다 긴 영상만 3장 콜라주를 만듭니다


def video_duration(path):
    """ffprobe 로 동영상 길이(초)를 확인합니다. 못 읽으면 None."""
    info = ffprobe(str(path))
    if not info:
        return None
    video = next((s for s in (info.get("streams") or []) if s.get("codec_type") == "video"), None)
    cands = [(info.get("format") or {}).get("duration")]
    if video is not None:
        cands.append(video.get("duration"))
    for cand in cands:
        try:
            val = float(cand)
        except (TypeError, ValueError):
            continue
        if val > 0 and math.isfinite(val):
            return val
    return None


def video_collage(path, max_side, duration=None):
    """동영상 AI 분석용 대표 이미지(PIL 이미지).
    길이가 3초보다 길면 초반(20%)·중반(50%)·후반(80%) 3개 장면을 뽑아 콜라주 1장으로 합칩니다
    (가로 영상은 가로 3분할, 세로 영상은 세로 3분할). 짧은 영상(<=3초)이거나 길이를 모르면
    기존처럼 1초 지점(짧으면 맨 앞) 장면 1장을 돌려줍니다. 콜라주를 못 만들면 단일 장면으로 폴백합니다."""
    from PIL import Image
    dur = None
    if duration is not None:
        try:
            dur = float(duration)
        except (TypeError, ValueError):
            dur = None
    if dur is None or not math.isfinite(dur) or dur <= 0:
        dur = video_duration(path)
    if not dur or dur <= VIDEO_COLLAGE_MIN_DURATION:
        return video_frame(path, max_side)
    frames = []
    try:
        for point in VIDEO_COLLAGE_POINTS:
            frames.append(video_frame(path, max_side, seek=f"{dur * point:.3f}"))
        if len(frames) != 3:
            raise RuntimeError("콜라주 장면이 부족합니다")
        panel_side = max(1, int(max_side) // 3)
        if frames[0].width >= frames[0].height:   # 가로 영상 → 가로 3분할
            panels = []
            for fr in frames:
                w = panel_side
                h = max(1, round(fr.height * w / fr.width))
                panels.append(fr.convert("RGB").resize((w, h), Image.LANCZOS))
            canvas = Image.new("RGB", (panel_side * 3, max(p.height for p in panels)), (0, 0, 0))
            for i, panel in enumerate(panels):
                canvas.paste(panel, (i * panel_side, 0))
            return canvas
        panels = []                                            # 세로 영상 → 세로 3분할
        for fr in frames:
            h = panel_side
            w = max(1, round(fr.width * h / fr.height))
            panels.append(fr.convert("RGB").resize((w, h), Image.LANCZOS))
        canvas = Image.new("RGB", (max(p.width for p in panels), panel_side * 3), (0, 0, 0))
        for i, panel in enumerate(panels):
            canvas.paste(panel, (0, i * panel_side))
        return canvas
    except Exception:
        return video_frame(path, max_side)   # 콜라주 실패 시 단일 장면으로 안전하게 폴백
    finally:
        for fr in frames:
            try:
                fr.close()
            except Exception:
                pass


PHOTO_COLUMNS = [
    "format", "mime_type", "width", "height", "color_mode", "bit_depth", "dpi_x", "dpi_y",
    "has_icc_profile", "is_animated", "frame_count", "orientation", "taken_at", "digitized_at",
    "exif_modified_at", "camera_make", "camera_model", "lens_make", "lens_model", "software", "artist",
    "copyright", "image_description", "exposure_time", "f_number", "iso", "focal_length",
    "focal_length_35mm", "exposure_program", "exposure_bias", "metering_mode", "flash", "white_balance",
    "gps_latitude", "gps_longitude", "gps_altitude", "gps_timestamp", "phash", "phash_variants", "dhash",
    "sharpness", "clipped_ratio", "brightness", "media_type", "duration", "video_codec", "exif_json", "error",
]


# ---------------------------------------------------------------- 스캔

def iter_files(root, excludes, extensions, errors=None):
    """root 아래의 사진·동영상 파일을 (경로, 확장자)로 하나씩 돌려줍니다.
    errors 리스트를 주면 폴더를 열지 못한 오류를 모읍니다 (그 폴더의 사진을 못 본 것일 뿐일 수 있어,
    부른 쪽에서 '사라진 파일' 정리를 미루는 데 씁니다)."""
    exclude_set = {e.lower() for e in excludes}

    def on_error(exc):
        print(f"[!] 접근 실패: {exc}")
        if errors is not None:
            # 어느 폴더인지 (매체 루트 기준 상대 경로, 알 수 없으면 "" = 매체 전체)
            name = getattr(exc, "filename", None)
            try:
                errors.append(str(Path(name).relative_to(root)) if name else "")
            except (TypeError, ValueError):
                errors.append("")

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        dirnames[:] = [d for d in dirnames if d.lower() not in exclude_set and not d.startswith(".")]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            # .trimtmp- 는 대시보드 동영상 자르기가 쓰는 임시 파일 — 스캔이 사진으로 집어가지 않게 건너뜁니다
            if ext in extensions and not fn.startswith("._") and ".trimtmp-" not in fn:
                yield Path(dirpath) / fn, ext


_NAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:[0-2]\d|3[01])(?!\d)")
_NAME_DAY = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?([0-2]\d|3[01])(?!\d)")
_YEAR_FOLDER = re.compile(r"(?:^|/)(\d{2})년도")           # Pictures/15년도/...
_YEAR_MONTH_FOLDER = re.compile(r"(?:^|/)((?:19|20)\d{2})/(0[1-9]|1[0-2])/")   # iPhone/<기기>/2026/12/ (아이폰 앱이 만드는 폴더)


def name_day(name):
    """파일 이름에 있는 날짜(YYYY-MM-DD). 없으면 None.
    카카오톡 등의 유닉스 타임스탬프(13자리 ms·10자리 초)는 KST 날짜로 읽고,
    앞자리 YYMMDD(230615_…)도 날짜로 읽습니다."""
    m = _NAME_DAY.search(name)
    if m:
        try:
            return datetime(*map(int, m.groups())).date().isoformat()
        except ValueError:
            pass
    value = unix_filename_datetime(name)
    if value:
        return value[:10]
    value, _source = yytime_filename_datetime(name)
    if value:
        return value[:10]
    return date_only_from_filename(name)[0]


def folder_year_month(folder):
    """폴더 이름이 알려주는 (연, 월). 22년도/2211/, 22년도/221105_여행/, iPhone/2026/12/ 형식. 모르는 값은 None."""
    m = _YEAR_FOLDER.search(folder)
    if m:
        month = re.search(rf"/(?:20)?{m[1]}(0[1-9]|1[0-2])(?:\d\d)?(?!\d)", folder)
        return 2000 + int(m[1]), int(month[1]) if month else None
    m = _YEAR_MONTH_FOLDER.search(folder)
    if m:
        return int(m[1]), int(m[2])
    return None, None


def file_day(rel_path, modified_at):
    """촬영일(EXIF)이 없는 파일의 날짜(YYYY-MM-DD). 파일 이름의 날짜 → 파일 수정일(이 기기 시간대) 순으로 봅니다.
    수정일이 폴더 이름의 연·월과 맞지 않으면 한꺼번에 복사한 날이므로 None (날짜 모름)."""
    name = rel_path.rsplit("/", 1)[-1]
    named = name_day(name)
    if named or not modified_at:
        return named
    day = datetime.fromisoformat(modified_at).astimezone().date()
    year, month = folder_year_month(rel_path[:-len(name)])
    if month:  # 그달이나 다음 달 (월말에 찍고 며칠 뒤 옮긴 경우) 까지만 믿습니다
        if not 0 <= (day.year - year) * 12 + day.month - month <= 1:
            return None
    elif year and day.year != year:
        return None
    return day.isoformat()


BULK_MIN = 20          # 수정일이 같은 1분 안에 이만큼 몰리면 찍은 날이 아니라 복사한 날로 의심
BULK_RECENT_DAYS = 7   # 새로 들어온 지 이만큼 지난 파일은 더 알리지 않음


def bulk_date_warnings(conn, days=BULK_RECENT_DAYS):
    """최근 들어온 사진 가운데 날짜를 수정일로만 짐작했고 폴더 이름으로 확인할 수도 없는데, 수정일이 한꺼번에 몰린 것.
    [{"day", "count", "folders": [많은 순 3개]}] (많은 순)."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    minutes = defaultdict(list)
    for r in conn.execute("""SELECT f.photo_id, f.rel_path, f.modified_at FROM photo_files f JOIN photos p ON p.id = f.photo_id
                             WHERE p.taken_at IS NULL AND f.missing = 0 AND f.modified_at IS NOT NULL AND f.first_seen_at >= ?""",
                          (since,)):
        folder, _, name = r["rel_path"].rpartition("/")
        if not name_day(name) and folder_year_month(folder + "/")[0] is None:
            minutes[r["modified_at"][:16]].append((r["photo_id"], folder, file_day(r["rel_path"], r["modified_at"])))
    found = defaultdict(lambda: (set(), Counter()))
    for files in minutes.values():
        if len({f[0] for f in files}) >= BULK_MIN:
            for photo_id, folder, day in files:
                found[day][0].add(photo_id)
                found[day][1][folder] += 1
    return sorted(({"day": day, "count": len(ids), "folders": [f for f, _ in folders.most_common(3)]}
                   for day, (ids, folders) in found.items()), key=lambda w: -w["count"])


_NATURAL_RUN = re.compile(r"(\d+)")


def natural_key(value):
    """파일 이름 자연 숫자 정렬 키 (SQL ORDER BY 용): 숫자 묶음을 24자리 0 채움으로 바꿔
    'IMG_99' < 'IMG_100', 'IMG_4664' < 'IMG_4665_1' < 'IMG_4666_1' < 'IMG_4669' 처럼 숫자 값 순서로 비교합니다.
    대소문자는 무시하고, None 은 빈 문자열입니다."""
    text = str(value or "").lower()
    if not text:
        return ""
    out = []
    for i, part in enumerate(_NATURAL_RUN.split(text)):
        if i % 2:
            digits = part.lstrip("0")
            out.append(("0" * (24 - len(digits)) + digits) if digits else "0" * 24)
        else:
            out.append(part)
    return "".join(out)


def register_functions(conn):
    """PHOTO_DAY_SQL · 목록 정렬이 쓰는 SQL 함수를 연결에 등록합니다."""
    conn.create_function("file_day", 2, file_day)
    conn.create_function("natural_key", 1, natural_key, deterministic=True)


def is_old_photo(taken_at, files, until_year):
    """until_year 년까지 찍은 사진인지. 촬영일이 없으면 파일 이름·폴더·수정일 중 하나라도 그때를 가리키면 그렇게 봅니다.
    files: [(rel_path, modified_at), ...]"""
    if taken_at:
        return int(taken_at[:4]) <= until_year
    years = []
    for rel, modified in files:
        name = rel.rsplit("/", 1)[-1]
        years += [int(y) for y in _NAME_DATE.findall(name)]
        unix_dt = unix_filename_datetime(name)
        if unix_dt:
            years.append(int(unix_dt[:4]))
        yy_day = date_only_from_filename(name)[0]
        if yy_day:
            years.append(int(yy_day[:4]))
        years += [2000 + int(y) for y in _YEAR_FOLDER.findall(rel)]
        if modified:
            years.append(int(modified[:4]))
    return bool(years) and min(years) <= until_year


def old_photo_until_year(cfg):
    """오래된 사진 자동 숨김 기준 해. config.json 의 photo_index.hide_until_year 를 먼저 보고, 없으면
    예전 이름인 sensitive_until_year 를 그대로 읽습니다 (값이 있어도 민감이 아니라 숨김으로 지정합니다).
    hide_until_year 가 비어 있으면(0·null) 예전 이름이 남아 있어도 적용하지 않습니다."""
    value = cfg.get("hide_until_year") if "hide_until_year" in cfg else cfg.get("sensitive_until_year")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def mark_sensitive(conn, shas):
    ts = now_iso()
    conn.executemany("""INSERT INTO photo_flags (sha256, sensitive, updated_at) VALUES (?, 1, ?)
                        ON CONFLICT(sha256) DO UPDATE SET sensitive = 1, updated_at = excluded.updated_at""",
                     [(s, ts) for s in shas])


UNMARK_CHUNK = 500      # 한 번에 UPDATE 할 sha256 개수 (SQLite 문장 길이·변수 개수 제한을 피함)


def unmark_sensitive(conn, shas):
    """민감 표시를 풉니다 (AI 분석에서 사람이 안 찍힌 사진이라고 나왔을 때 등). 실제로 푼 사진 수를 돌려줍니다.
    표시가 없던 사진에는 행을 만들지 않고, 커밋은 부르는 쪽에서 합니다 (mark_sensitive 와 같습니다)."""
    ts = now_iso()
    done = 0
    shas = list(dict.fromkeys(s for s in shas if s))
    for i in range(0, len(shas), UNMARK_CHUNK):
        chunk = shas[i:i + UNMARK_CHUNK]
        cur = conn.execute(f"UPDATE photo_flags SET sensitive = 0, updated_at = ? "
                           f"WHERE sensitive = 1 AND sha256 IN ({','.join('?' * len(chunk))})", (ts, *chunk))
        done += max(cur.rowcount, 0)
    return done


def mark_hidden(conn, shas):
    """숨김 사진으로 지정합니다 (대시보드 목록·검색·개수에서 빠짐). 민감 사진(sensitive)과는 별개라
    sensitive 값은 건드리지 않고, 2차 비밀번호도 필요 없습니다. 커밋은 부르는 쪽에서 합니다."""
    ts = now_iso()
    conn.executemany("""INSERT INTO photo_flags (sha256, hidden, updated_at) VALUES (?, 1, ?)
                        ON CONFLICT(sha256) DO UPDATE SET hidden = 1, updated_at = excluded.updated_at""",
                     [(s, ts) for s in shas])


def unmark_hidden(conn, shas):
    """숨김 표시를 풉니다. 실제로 푼 사진 수를 돌려줍니다. 표시가 없던 사진에는 행을 만들지 않고,
    sensitive 값은 그대로 둡니다. 커밋은 부르는 쪽에서 합니다 (unmark_sensitive 와 같습니다)."""
    ts = now_iso()
    done = 0
    shas = list(dict.fromkeys(s for s in shas if s))
    for i in range(0, len(shas), UNMARK_CHUNK):
        chunk = shas[i:i + UNMARK_CHUNK]
        cur = conn.execute(f"UPDATE photo_flags SET hidden = 0, updated_at = ? "
                           f"WHERE hidden = 1 AND sha256 IN ({','.join('?' * len(chunk))})", (ts, *chunk))
        done += max(cur.rowcount, 0)
    return done


def mark_hidden_if_unset(conn, shas):
    """photo_flags 에 행이 없는 사진에만 hidden = 1 을 넣습니다. 이미 photo_flags 행이 있는 사진(사람이 직접 바꾼
    숨김 해제·민감·좋아요 등이나 이전 자동 지정)은 그대로 두고 sensitive 는 건드리지 않습니다.
    실제로 숨김 표시한 사진 수를 돌려줍니다. 커밋은 부르는 쪽에서 합니다."""
    ts = now_iso()
    before = conn.total_changes
    conn.executemany("INSERT OR IGNORE INTO photo_flags (sha256, hidden, updated_at) VALUES (?, 1, ?)",
                     [(s, ts) for s in dict.fromkeys(shas) if s])
    return conn.total_changes - before


# ---------------------------------------------------------------- 🙈 숨김 승계 규칙 (중복 정리·내용 이관)
# 사진을 정리하며 버려지는 사본(drop)의 숨김을 남길 사진(keep)에 합칠 때의 규칙.
# 사람이 대시보드에서 직접 누른 숨김/해제(actor='관리자')를 자동 병합이 덮지 않게 합니다.
HIDDEN_MANUAL_ACTOR = "관리자"
HIDDEN_UNHIDE_PREFIX = "숨김 해제"
HIDDEN_HIDE_PREFIX = "숨김 지정"
HIDDEN_CARRIED_UNHIDE_DETAIL = "숨김 해제 (수동 해제한 중복 사본에서 넘겨받음)"


def _latest_hidden_change(conn, sha256):
    """그 사진(내용 sha256 또는 그 내용을 가진 사진 id)의 가장 최근 hidden_changed 이력 (actor, detail) — 없으면 None.
    파일 내용이 바뀌어(EXIF 수정 등) sha256 이 갈라진 뒤에도 예전 이력을 이어 봅니다."""
    try:
        return conn.execute(
            "SELECT actor, detail FROM photo_history WHERE event_type = 'hidden_changed' "
            "AND (sha256 = ? OR photo_id IN (SELECT id FROM photos WHERE sha256 = ?)) "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (sha256, sha256)).fetchone()
    except sqlite3.Error:
        return None


def manual_hidden_intent(conn, sha256):
    """관리자가 직접 남긴 숨김 결정 — 'hide' | 'unhide' | None.
    가장 최근 hidden_changed 이력이 관리자의 '숨김 지정'/'숨김 해제' 일 때만 그 결정을 돌려줍니다.
    자동 규칙(옛 사진·폴더 키워드·숨긴 사람)이나 중복 정리가 남긴 이력은 None 입니다."""
    row = _latest_hidden_change(conn, sha256)
    if row is None or (row[0] or "") != HIDDEN_MANUAL_ACTOR:
        return None
    detail = row[1] or ""
    if detail.startswith(HIDDEN_UNHIDE_PREFIX):
        return "unhide"
    if detail.startswith(HIDDEN_HIDE_PREFIX):
        return "hide"
    return None


def merged_hidden(conn, keep_sha, keep_hidden, drop_sha, drop_hidden):
    """버려지는 사본(drop)의 hidden 을 남길 사진(keep)에 합칠 때 keep 에 둘 hidden 값.
    반환: (hidden, action) — action 은 keep 의 hidden 이 바뀌는 경우 'hide' | 'unhide', 그대로면 None.

      1. keep 을 사람이 직접 숨김 해제해 둔 사진(가장 최근 hidden_changed = 관리자 '숨김 해제')이면
         drop 의 hidden=1 을 절대 덮어쓰지 않습니다. keep 이 그 사이에 자동으로 다시 숨겨져 hidden=1 이
         되어 있어도 사람의 해제를 되살려 hidden=0 으로 돌려놓습니다.
      2. drop 이 사람이 직접 숨김 해제한 사본이고 keep 이 자동 숨김(관리자의 '숨김 지정' 이력이 없음)
         이면 keep 도 hidden=0 으로 맞춰 해제 의도를 존중합니다. keep 에 관리자의 '숨김 지정' 이력이
         있으면 keep 의 결정을 우선합니다.
      3. 그 밖에는 기존처럼 OR 병합 — drop 이 hidden=1 이고 keep 이 hidden=0 이면 hidden=1 승계."""
    if keep_sha == drop_sha:
        return (1 if keep_hidden else 0), None
    keep_hidden = 1 if keep_hidden else 0
    drop_hidden = 1 if drop_hidden else 0
    keep_intent = manual_hidden_intent(conn, keep_sha)
    drop_intent = manual_hidden_intent(conn, drop_sha)
    if keep_intent == "unhide":
        return 0, ("unhide" if keep_hidden else None)
    if drop_intent == "unhide" and keep_hidden == 1 and keep_intent != "hide":
        return 0, "unhide"
    if drop_hidden == 1 and keep_hidden == 0:
        return 1, "hide"
    return keep_hidden, None


def record_carried_unhide(conn, keep_sha, action):
    """중복 정리·내용 이관으로 keep 의 hidden 이 사람의 해제 결정을 넘겨받아 0 이 되었을 때 사진 이력에 남깁니다.
    actor 를 관리자로 남겨, 뒤에 다른 자동 숨김 사본을 정리할 때도 같은 해제 의도가 이어지게 합니다.
    (그 밖의 action 은 기록하지 않습니다.)"""
    if action != "unhide":
        return False
    row = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (keep_sha,)).fetchone()
    if row is None:
        return False
    return record_photo_history(conn, row[0], "hidden_changed", actor=HIDDEN_MANUAL_ACTOR,
                                detail=HIDDEN_CARRIED_UNHIDE_DETAIL, sha256=keep_sha)


def cmd_mark_old(conn, cfg, apply):
    """설정한 해까지의 사진을 모두 숨김 사진으로 지정합니다. 이미 photo_flags 에 표시가 있는 사진(민감·숨김·
    사람이 직접 바꾼 값)은 건드리지 않으므로 자동으로 실행하지 않습니다."""
    until = old_photo_until_year(cfg)
    if not until:
        print("[!] config.json 의 photo_index.hide_until_year(또는 예전 이름 sensitive_until_year) 가 없습니다.")
        return
    files = defaultdict(list)
    for r in conn.execute("""SELECT f.photo_id, f.rel_path, f.modified_at FROM photo_files f
                             JOIN photos p ON p.id = f.photo_id WHERE p.taken_at IS NULL"""):
        files[r["photo_id"]].append((r["rel_path"], r["modified_at"]))
    rows = conn.execute("""SELECT p.id, p.sha256, p.taken_at FROM photos p WHERE NOT EXISTS
                           (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256)""").fetchall()
    shas = [r["sha256"] for r in rows if is_old_photo(r["taken_at"], files[r["id"]], until)]
    if apply:
        done = mark_hidden_if_unset(conn, shas)
        conn.commit()
        print(f"[+] {until}년까지의 사진 {done:,}장을 숨김 사진으로 지정했습니다.")
    else:
        print(f"[i] {until}년까지의 사진 {len(shas):,}장을 숨김 사진으로 지정할 예정입니다 (--apply 로 실행).")


def carry_flags(conn, old_photo_id, new_photo_id):
    """같은 경로의 파일 내용이 바뀌었을 때(다른 프로그램에서 회전·편집 등) 예전 사진의 민감 표시·좋아요·설명과
    사람이 붙인 태그·관련 링크를 새 사진으로 옮깁니다. 보기 회전(rotation)은 파일 자체가 바뀌었으니 옮기지 않습니다.
    옮겼으면 True."""
    old_sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (old_photo_id,)).fetchone()[0]
    new_sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (new_photo_id,)).fetchone()[0]
    moved = False
    if conn.execute("SELECT 1 FROM photo_tags WHERE sha256 = ? AND source = 'user'", (old_sha,)).fetchone():
        conn.execute("""INSERT INTO photo_tags (sha256, tag, source) SELECT ?, tag, 'user' FROM photo_tags
                        WHERE sha256 = ? AND source = 'user' ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'""",
                     (new_sha, old_sha))
        moved = True
    if conn.execute("SELECT 1 FROM photo_links WHERE sha256 = ?", (old_sha,)).fetchone():
        conn.execute("""INSERT INTO photo_links (sha256, url, title, created_at) SELECT ?, url, title, created_at
                        FROM photo_links o WHERE o.sha256 = ?
                        AND NOT EXISTS (SELECT 1 FROM photo_links n WHERE n.sha256 = ? AND n.url = o.url) ORDER BY o.id""",
                     (new_sha, old_sha, new_sha))
        moved = True
    old = conn.execute(
        """SELECT sensitive, hidden, low_priority, liked, disliked, note, user_title, view_count, click_count FROM photo_flags
           WHERE sha256 = ?""", (old_sha,)).fetchone()
    if not old:
        return moved
    keep_row = conn.execute("SELECT hidden FROM photo_flags WHERE sha256 = ?", (new_sha,)).fetchone()
    keep_hidden = (keep_row[0] if keep_row is not None else 0) or 0
    hidden, hidden_action = merged_hidden(conn, new_sha, keep_hidden, old_sha, old["hidden"])
    has_flags = bool(old["sensitive"] or old["low_priority"] or old["liked"] or old["disliked"]
                     or old["note"] or old["user_title"] or old["view_count"] or old["click_count"])
    if not has_flags and hidden == keep_hidden:
        return moved       # 옮길 표시가 없고 숨김도 그대로면 예전처럼 아무것도 하지 않음
    conn.execute(
        """INSERT INTO photo_flags (sha256, sensitive, hidden, low_priority, liked, disliked, note, user_title, view_count, click_count, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(sha256) DO UPDATE SET sensitive = MAX(COALESCE(photo_flags.sensitive, 0), excluded.sensitive),
               hidden = excluded.hidden,
               low_priority = MAX(COALESCE(photo_flags.low_priority, 0), excluded.low_priority),
               liked = MAX(COALESCE(photo_flags.liked, 0), excluded.liked),
               disliked = MAX(COALESCE(photo_flags.disliked, 0), excluded.disliked),
               note = COALESCE(photo_flags.note, excluded.note),
               user_title = COALESCE(photo_flags.user_title, excluded.user_title),
               view_count = COALESCE(photo_flags.view_count, 0) + COALESCE(excluded.view_count, 0),
               click_count = COALESCE(photo_flags.click_count, 0) + COALESCE(excluded.click_count, 0),
               updated_at = excluded.updated_at""",
        (new_sha, old["sensitive"] or 0, hidden, old["low_priority"] or 0, old["liked"] or 0,
         old["disliked"] or 0, old["note"], old["user_title"], old["view_count"] or 0, old["click_count"] or 0,
         now_iso()))
    record_carried_unhide(conn, new_sha, hidden_action)
    return True


# 매체에서 파일을 하나도 찾지 못했는데 DB 에는 파일이 남아 있을 때(마운트가 잘못됐거나 공유 폴더가 비었을 때)
# DB 정리를 미룹니다. 지운 사진에 딸린 표시·메모·태그는 되돌릴 수 없으므로, 그냥 지우지 않고 missing=1 로만 두고
# 다음 스캔에서 다시 봅니다.
DELETE_GONE_GUARD_MIN = 50      # DB 에 이만큼 이상 있는데 한 개도 못 찾으면 삭제를 미룸


def _purge_orphan_photos(conn, photo_ids, *, include_faces=True):
    """파일 행이 모두 사라진 사진(photos)과 그 내용(sha256)에 딸린 표를 정리합니다.

    현재 열린 트랜잭션 안에서 실행하며 커밋은 부르는 쪽(with_db_retry 의 fn)이 합니다.
    남은 파일 행(다른 위치·연결되지 않은 매체 포함)이 있는 사진은 그대로 둡니다.
    반환: (지운 사진 수, 지운 부속 행 수)
    """
    ids = sorted({int(pid) for pid in photo_ids if pid is not None})
    if not ids:
        return 0, 0
    orphans = []
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        alive = {r[0] for r in conn.execute(
            f"SELECT DISTINCT photo_id FROM photo_files WHERE photo_id IN ({marks})", chunk)}
        orphans += [pid for pid in chunk if pid not in alive]
    if not orphans:
        return 0, 0
    deleted_photos = extras = 0
    shas = []
    for i in range(0, len(orphans), 400):
        chunk = orphans[i:i + 400]
        marks = ",".join("?" * len(chunk))
        shas += [r[0] for r in conn.execute(f"SELECT sha256 FROM photos WHERE id IN ({marks})", chunk)]
        extras += conn.execute(f"DELETE FROM photo_similar_pairs WHERE a IN ({marks}) OR b IN ({marks})",
                               chunk + chunk).rowcount
        deleted_photos += conn.execute(f"DELETE FROM photos WHERE id IN ({marks})", chunk).rowcount
    # 사진 내용에 딸린 정보는 같은 사진이 나중에 다시 들어올 수도 있으므로, 같은 sha 가 DB에 없고
    # 되돌릴 수 있는 정리함 기록도 없을 때만 지웁니다 (스캔 정리와 같은 기준)
    has_faces = include_faces and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_faces'").fetchone()
    for sha in dict.fromkeys(shas):
        if conn.execute("SELECT 1 FROM photos WHERE sha256 = ? LIMIT 1", (sha,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM photo_trash WHERE sha256 = ? AND restored_at IS NULL AND purged_at IS NULL LIMIT 1",
                        (sha,)).fetchone():
            continue
        for table in ("photo_ai", "photo_flags", "photo_tags", "photo_links", "photo_person_hidden"):
            extras += conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (sha,)).rowcount
        if has_faces:
            extras += conn.execute("DELETE FROM photo_faces WHERE sha256 = ?", (sha,)).rowcount
    return deleted_photos, extras


def _delete_gone_photo_files(conn, media_id, rels):
    """이 매체에서 사라진 파일의 photo_files 행을 지우고, 남은 위치가 하나도 없어진 사진(photos)을 정리합니다.

    같은 사진(sha256)이 다른 매체(연결되지 않은 매체 포함)에 남아 있으면 photos 행은 그대로 둡니다.
    사진이 DB에서 완전히 사라졌을 때만 사진 내용(sha256)에 딸린 photo_similar_pairs·photo_ai·photo_tags·
    photo_flags·photo_links 도 지웁니다.
    대량 정리도 스캐너·대시보드가 끼어들 수 있도록 150건 안팎의 짧은 배치로 나눠 커밋하고,
    잠기면 지수 백오프로 다시 시도합니다.
    지운 파일은 자동 처리 기록(photo_auto_log, action="missing_delete")에 남깁니다.
    반환: {"deleted_missing": 지운 파일 행, "deleted_photos": 지운 사진, "deleted_extras": 지운 부속 행}
    """
    rels = list(rels)
    media_name = conn.execute("SELECT name FROM media WHERE id = ?", (media_id,)).fetchone()
    media_name = media_name[0] if media_name else str(media_id)
    files = deleted_photos = extras = 0
    for start in range(0, len(rels), DB_PURGE_BATCH_SIZE):
        batch = rels[start:start + DB_PURGE_BATCH_SIZE]

        def work(batch=batch):
            gone = []       # 기록에 남길 (rel_path, photo_id, sha256)
            photo_ids = set()
            count = 0
            for i in range(0, len(batch), 400):
                chunk = batch[i:i + 400]
                marks = ",".join("?" * len(chunk))
                gone += [(r["rel_path"], r["photo_id"], r["sha256"]) for r in conn.execute(
                    f"SELECT f.rel_path, f.photo_id, p.sha256 FROM photo_files f LEFT JOIN photos p ON p.id = f.photo_id "
                    f"WHERE f.media_id = ? AND f.rel_path IN ({marks})", [media_id, *chunk])]
                photo_ids.update(r[0] for r in conn.execute(
                    f"SELECT DISTINCT photo_id FROM photo_files WHERE media_id = ? AND rel_path IN ({marks}) "
                    "AND photo_id IS NOT NULL", [media_id, *chunk]))
                count += conn.execute(f"DELETE FROM photo_files WHERE media_id = ? AND rel_path IN ({marks})",
                                      [media_id, *chunk]).rowcount
            if gone:
                record_auto_log_many(conn, [("missing_delete", pid, sha, f"{media_name}:{rel}",
                                             "스캔에서 파일이 보이지 않아 DB에서 지움")
                                            for rel, pid, sha in gone])
            dp, ex = _purge_orphan_photos(conn, photo_ids, include_faces=False)
            conn.commit()
            return count, dp, ex

        count, dp, ex = with_db_retry(conn, work, immediate=True)
        files += count
        deleted_photos += dp
        extras += ex
    return {"deleted_missing": files, "deleted_photos": deleted_photos, "deleted_extras": extras}


def purge_missing_photo_files(conn, file_ids=None, batch_size=None):
    """사라짐(missing = 1) 표시된 photo_files 행을 DB 에서 정리합니다 (대시보드 사진 관리의 수동 정리).

    file_ids 가 비어 있으면 missing = 1 인 행을 모두 정리합니다.
    missing = 0 인 살아 있는 파일 행은 절대 지우지 않습니다.
    남은 파일 행이 하나도 없어진 사진(photos)은 photo_similar_pairs 와 함께 지우고,
    같은 내용(sha256)이 DB 에 남아 있지 않고 되돌릴 수 있는 정리함 기록도 없을 때만
    사진 내용에 딸린 표(photo_ai·photo_flags·photo_tags·photo_links·photo_faces)도 지웁니다.
    디스크의 원본 파일은 건드리지 않습니다.
    다른 스캐너·대시보드가 끼어들 수 있도록 150건 안팎의 짧은 배치마다 BEGIN IMMEDIATE 로
    커밋하고, 잠기면 지수 백오프로 다시 시도합니다.
    반환: {"deleted_files": 지운 파일 행, "deleted_photos": 지운 사진, "deleted_extras": 지운 부속 행}
    """
    batch_size = max(1, int(batch_size or DB_PURGE_BATCH_SIZE))
    targets = []
    if file_ids:
        ids = sorted({int(i) for i in file_ids})
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            targets += [(r[0], r[1]) for r in conn.execute(
                f"SELECT id, photo_id FROM photo_files WHERE missing = 1 AND id IN ({marks})", chunk)]
    else:
        targets = [(r[0], r[1]) for r in conn.execute(
            "SELECT id, photo_id FROM photo_files WHERE missing = 1 ORDER BY id")]
    if not targets:
        return {"deleted_files": 0, "deleted_photos": 0, "deleted_extras": 0}
    files = deleted_photos = extras = 0
    for start in range(0, len(targets), batch_size):
        batch = targets[start:start + batch_size]
        fids = [fid for fid, _ in batch]

        def work(fids=fids):
            # 트랜잭션 안에서 다시 확인합니다 (그사이 다른 정리가 먼저 지웠을 수 있음)
            rows = []
            for i in range(0, len(fids), 400):
                chunk = fids[i:i + 400]
                marks = ",".join("?" * len(chunk))
                rows += conn.execute(
                    f"SELECT id, photo_id FROM photo_files WHERE missing = 1 AND id IN ({marks})", chunk).fetchall()
            if not rows:
                conn.commit()
                return 0, 0, 0
            real_ids = [r[0] for r in rows]
            photo_ids = {r[1] for r in rows if r[1] is not None}
            n = 0
            for i in range(0, len(real_ids), 400):
                chunk = real_ids[i:i + 400]
                marks = ",".join("?" * len(chunk))
                n += conn.execute(
                    f"DELETE FROM photo_files WHERE missing = 1 AND id IN ({marks})", chunk).rowcount
            dp, ex = _purge_orphan_photos(conn, photo_ids, include_faces=True)
            conn.commit()
            return n, dp, ex

        n, dp, ex = with_db_retry(conn, work, immediate=True)
        files += n
        deleted_photos += dp
        extras += ex
    return {"deleted_files": files, "deleted_photos": deleted_photos, "deleted_extras": extras}


def _take_move_candidate(conn, photo_id, sha256, move_candidates):
    """이번 스캔에서 사라진 경로 중 같은 sha256 의 이동/이름 변경 후보 중 아직 안 쓰인 photo_files 행 하나.

    후보 행이 DB 에 그대로(같은 rel_path·photo_id 로) 남아 있을 때만 돌려줍니다.
    이미 다른 새 경로가 가져갔으면(rel_path 가 바뀌었으면) 건너뜁니다 — 재시도·롤백 뒤에도 안전합니다."""
    for cand in (move_candidates.get(sha256) or ()):
        row = conn.execute("SELECT id, rel_path, photo_id FROM photo_files WHERE id = ?", (cand["id"],)).fetchone()
        if row is None or row["photo_id"] != photo_id or row["rel_path"] != cand["rel_path"]:
            continue
        return row
    return None


def index_file(conn, cfg, m, root, media_id, path, prev=None, stats=None, actor=None, move_candidates=None):
    """파일 하나를 photos·photo_files 에 반영합니다 (스캔과 아이폰 업로드 접수에서 함께 씁니다).

    prev: 이 경로의 이전 photo_files 기록 (size_bytes, modified_at, photo_id) 또는 None.
    stats: scan_medium 이 모으는 결과 딕셔너리 (없으면 이 파일 결과만 새로 담습니다).
    actor: 새로 등록한 주체를 photo_history 에 남길 이름 (없으면 '스캔').
    move_candidates: scan_medium 이 넘기는 {sha256: [이번 스캔에서 사라진 photo_files 행, ...]}. 이 중 같은
        내용(sha256)의 파일이 새 경로에서 발견되면 새 행을 만들지 않고 그 행의 경로만 옮기고
        photo_history 에 moved(폴더 변경·둘 다 변경) / renamed(파일명만 변경) 를 남깁니다.
    반환: photos.id. 파일을 읽지 못해 반영하지 못했으면 None.
    """
    stats = stats if stats is not None else defaultdict(int)
    root, path = Path(root), Path(path)
    rel = str(path.relative_to(root))
    ext = path.suffix.lower()
    try:
        st = path.stat()
    except OSError as exc:
        print(f"[!] {rel}: {exc}")
        stats["errors"] += 1
        return None
    mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")
    ctime = datetime.fromtimestamp(st.st_ctime, timezone.utc).isoformat(timespec="seconds")
    ts = now_iso()
    if prev and prev[0] == st.st_size and prev[1] == mtime and prev[2]:
        # 예전 버전에서 'RAW 파일: 해시만 저장' 오류로만 남은 RAW 는 짝 JPG(없으면 생성)·내장 미리보기로 다시 해석합니다
        if not (ext in RAW_EXTENSIONS and _photo_is_raw_error(conn, prev[2])):
            conn.execute("UPDATE photo_files SET last_seen_at = ?, missing = 0 WHERE media_id = ? AND rel_path = ?",
                         (ts, media_id, rel))
            stats["unchanged"] += 1
            return prev[2]
    conn.commit()  # 해시·분석(큰 동영상은 수십 초) 동안 쓰기 잠금을 잡지 않게 → 대시보드의 좋아요·정리가 막히지 않음
    # 촬영일(EXIF)이 없는데 파일 이름에 시각이 있으면 원본에 그 시각을 먼저 써 넣고 해시합니다
    # (픽셀은 그대로라 다시 분석할 필요 없이 analyze_image 가 촬영일을 읽어 갑니다)
    filled = None
    if ext in EXIF_DATE_EXTENSIONS and cfg.get("fill_exif_dates", True):
        db_taken = None
        if prev and prev[2]:
            got = conn.execute("SELECT taken_at FROM photos WHERE id = ?", (prev[2],)).fetchone()
            db_taken = got["taken_at"] if got else None
        filled = _fill_exif_before_hash(path, ext, db_taken)
        if filled:
            stats["exif_filled"] += 1
            st = path.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")
            ctime = datetime.fromtimestamp(st.st_ctime, timezone.utc).isoformat(timespec="seconds")
    try:
        digest = sha256_file(path)
    except OSError as exc:
        print(f"[!] {rel}: {exc}")
        if filled:   # EXIF 는 썼는데 파일을 다시 읽지 못했습니다 — 쓴 사실은 남겨 둡니다
            record_auto_log(conn, "exif_fill", target=f"{m['name']}:{rel}",
                            detail=f"파일명 시각 기록 ({filled['taken_at']}, date_source={filled.get('date_source', DATE_SOURCE_FILENAME)}) — 파일을 다시 읽지 못해 DB 반영은 못함")
        stats["errors"] += 1
        return None
    row = conn.execute("SELECT id, error FROM photos WHERE sha256 = ?", (digest,)).fetchone()
    new_photo = row is None
    auto_date = None   # 파일명·폴더명에서 자동 추정한 촬영일 (photo_history date_changed 로 남김)
    if row:
        photo_id = row["id"]
        stats["duplicate_content"] += 1
        # RAW 미리보기 지원 전에 오류로만 남은 RAW 행은 짝 JPG(없으면 내장 미리보기로 자동 생성)에서 다시 해석합니다
        if ext in RAW_EXTENSIONS and (row["error"] or "").startswith("RAW 파일"):
            meta = analyze_image(path, ext)
            _apply_photo_analysis(conn, photo_id, meta, ts)
            if meta.get("error"):
                stats["analyze_errors"] += 1
            else:
                stats["raw_reanalyzed"] += 1
        # 이미 아는 사진의 촬영일이 비어 있으면 이 경로의 파일명 → 폴더명 순으로 채워 봅니다 (있는 값은 절대 덮어쓰지 않음)
        got = conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if got is not None and not (got["taken_at"] or "").strip():
            est = estimate_taken_at_from_path(path.name, rel)
            if est:
                cur = conn.execute(
                    "UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
                    (est["taken_at"], photo_id))
                if cur.rowcount:
                    auto_date = est
    else:
        meta = analyze_video(path, ext) if ext in VIDEO_EXTENSIONS else analyze_image(path, ext)
        if not meta.get("taken_at"):
            # EXIF 촬영일이 비어 있으면 파일명의 유닉스 타임스탬프(카카오톡 등, KST) → 밀리초 이름·앞자리 YYMMDD 날짜(시간 없이) →
            # 그 밖의 파일명 날짜(YYYYMMDD·YYYY-MM-DD·YYMMDD) → 폴더명(안쪽부터) 순으로 채웁니다.
            # (EXIF 를 쓸 수 없는 형식이거나 EXIF 쓰기를 건너뛴 경우에도 taken_at 이 비지 않게)
            est = estimate_taken_at_from_path(path.name, rel)
            if est:
                meta["taken_at"] = est["taken_at"]
                auto_date = est
        cols = ["sha256", "size_bytes", "first_indexed_at", "analyzed_at"] + [c for c in PHOTO_COLUMNS if c in meta]
        vals = [digest, st.st_size, ts, ts] + [meta[c] for c in PHOTO_COLUMNS if c in meta]
        try:
            cur = conn.execute(f"INSERT INTO photos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
        except sqlite3.IntegrityError:   # 그사이 다른 스캔·업로드가 같은 사진을 먼저 넣은 경우
            row = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (digest,)).fetchone()
            if row is None:
                raise
            photo_id = row["id"]
            new_photo = False
            stats["duplicate_content"] += 1
        else:
            photo_id = cur.lastrowid
            stats["new_photos"] += 1
            if meta.get("error"):
                stats["analyze_errors"] += 1
                try:   # 🏷️ 파일손상: 읽지 못한 새 사진에 정형 태그(별칭 '파일손상', source='system')
                    pst.sync_damaged_tag(conn, photo_id)
                except Exception:
                    pass
            # 새로 들어온 사진만 봅니다. 나중에 사람이 숨김을 풀면 다음 스캔에도 그대로 둡니다.
            # 오래된 사진은 민감이 아니라 숨김으로 지정하고, 이미 photo_flags 행이 있는 사진은 건드리지 않습니다.
            until = old_photo_until_year(cfg)
            if until and is_old_photo(meta.get("taken_at"), [(rel, mtime)], until):
                if mark_hidden_if_unset(conn, [digest]):
                    record_photo_history(conn, photo_id, "hidden_changed", actor="자동",
                                         detail=f"숨김 지정 ({until}년까지 찍은 사진)")
                    record_auto_log(conn, "old_mark_hidden", target=f"{m['name']}:{rel}",
                                    photo_id=photo_id, sha256=digest,
                                    detail=f"{until}년까지 찍은 사진이라 숨김 지정")
                    stats["marked_hidden"] += 1
    # 이동·이름 변경 감지 — 이번 스캔에서 사라진 옛 경로 중 같은 내용(sha256)의 행이 있으면
    # 새 photo_files 행을 만들지 않고 그 행의 경로만 옮깁니다 (photo_id·first_seen_at·다른 기록 유지).
    # 같은 내용이 옛 경로에도 그대로 살아 있는 진짜 복사본이면 옛 경로가 사라진 목록에 없으므로 해당 없음.
    moved = None
    if not new_photo and prev is None and move_candidates:
        cand = _take_move_candidate(conn, photo_id, digest, move_candidates)
        if cand is not None:
            old_rel = cand["rel_path"]
            try:
                conn.execute(
                    "UPDATE photo_files SET rel_path = ?, file_name = ?, extension = ?, size_bytes = ?, "
                    "modified_at = ?, changed_at = ?, missing = 0, last_seen_at = ? WHERE id = ?",
                    (rel, path.name, ext, st.st_size, mtime, ctime, ts, cand["id"]))
            except sqlite3.IntegrityError:
                moved = None   # 새 경로 행이 다른 데서 먼저 생겼음 — 아래 일반 추가 경로로
            else:
                old_dir, _, old_name = old_rel.rpartition("/")
                new_dir, _, new_name = rel.rpartition("/")
                event_type = "renamed" if (old_dir == new_dir and old_name != new_name) else "moved"
                moved = {"event_type": event_type, "detail": f"{m['name']}:{old_rel} → {rel}"}
                stats[event_type] += 1
    if moved is None:
        conn.execute(
            """INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes,
                   modified_at, changed_at, missing, first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
               ON CONFLICT(media_id, rel_path) DO UPDATE SET photo_id=excluded.photo_id,
                   size_bytes=excluded.size_bytes, modified_at=excluded.modified_at,
                   changed_at=excluded.changed_at, missing=0, last_seen_at=excluded.last_seen_at""",
            (photo_id, media_id, rel, path.name, ext, st.st_size, mtime, ctime, ts, ts),
        )
    # photo_history — 새 사진은 '등록', 이동/이름 변경은 moved/renamed, 이미 아는 사진이 새 위치에서 발견되면 '스캔'
    # (지나간 사진의 옛 기록은 억지로 지어 넣지 않고 앞으로 일어나는 일만 기록합니다)
    if new_photo:
        record_photo_history(conn, photo_id, "registered", actor=actor or "스캔", detail=f"{m['name']}:{rel}",
                             sha256=digest)
        # 🏷️ 새 사진은 바코드·QR 검출 + 쿠폰 문구 판정을 바로 해 둡니다 (AI 글은 나중에 photo_ai 가 다시 판정).
        if not meta.get("error"):
            _auto_code_scan_new_photo(conn, cfg, photo_id, digest, path, ext, stats)
    elif moved:
        record_photo_history(conn, photo_id, moved["event_type"], actor=actor or "스캔", detail=moved["detail"],
                             sha256=digest)
    elif prev is None:
        record_photo_history(conn, photo_id, "scanned", actor=actor or "스캔",
                             detail=f"새 위치에서 발견: {m['name']}:{rel}", sha256=digest)
    if auto_date:   # 파일명·폴더명에서 자동 추정한 촬영일 — actor='scanner' 로 남깁니다
        record_photo_history(conn, photo_id, "date_changed", actor="scanner",
                             detail=auto_date["detail"], sha256=digest)
        stats["date_estimated"] = stats.get("date_estimated", 0) + 1
    # 파일 이름·폴더 경로에 포켓몬고 흔적이 있으면 '포켓몬고' 태그를 자동으로 붙입니다 (이미 있으면 그대로)
    if pokemon_go_path_evidence([rel]) and ensure_pokemon_go_tag(conn, digest):
        stats["pokemon_tagged"] = stats.get("pokemon_tagged", 0) + 1
        record_photo_history(conn, photo_id, "auto_tagged", actor="스캔", detail=f"#{POKEMON_GO_TAG} (파일 경로 근거)")
    # 💬 카톡사진 · 🧒 키즈노트: 파일 이름이 카카오톡·키즈노트 형식이면 정형 시스템 태그(source='system')를 붙입니다
    try:
        ftag = pst.tag_filename_system_tag(conn, digest, path.name)
        if ftag["added"] or ftag["upgraded"]:
            stats["filename_tagged"] = stats.get("filename_tagged", 0) + 1
            record_photo_history(conn, photo_id, "auto_tagged", actor=actor or "스캔",
                                 detail=f"#{ftag['tag']} (파일 이름 근거)", sha256=digest)
    except Exception as exc:
        print(f"[!] 파일 이름 시스템 태그를 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)
    if filled:   # 자동으로 EXIF 촬영일을 쓴 사실을 사진 id·sha256 과 함께 남깁니다 (아래 커밋에 같이)
        record_auto_log(conn, "exif_fill", target=f"{m['name']}:{rel}", photo_id=photo_id, sha256=digest,
                        detail=f"파일명 시각 기록 ({filled['taken_at']}, date_source={filled.get('date_source', DATE_SOURCE_FILENAME)})")
    if prev and prev[2] and prev[2] != photo_id:
        if filled:
            # 픽셀은 그대로고 EXIF 만 바뀐 경우: 태그·AI 분석·좋아요·설명·회전까지 새 내용으로 옮깁니다
            if migrate_content(conn, prev[2], photo_id):
                stats["restructured"] += 1
            # 같은 내용이 이미 있던 사진에 합쳐진 경우 그 사진의 촬영일도 채워 둡니다
            conn.execute("UPDATE photos SET taken_at = COALESCE(taken_at, ?) WHERE id = ?",
                         (filled["taken_at"], photo_id))
        elif carry_flags(conn, prev[2], photo_id):
            stats["flags_carried"] += 1
    # 📅 양력 기념일 자동 태그: 새 사진이나 촬영일이 채워진 사진의 촬영일(MM-DD)에 맞는 규칙 태그를 붙입니다.
    # 기존 태그·다른 표시는 건드리지 않고, 실패해도 사진 인덱싱 자체는 끝까지 마칩니다.
    if new_photo or filled or auto_date:
        try:
            got = conn.execute("SELECT sha256, taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
            if got is not None:
                res = pdt.sync_photo_date_tags(conn, photo_id, got["taken_at"], got["sha256"],
                                               actor=actor or "스캔")
                if res["added"]:
                    stats["date_tagged"] = stats.get("date_tagged", 0) + len(res["added"])
        except Exception as exc:
            print(f"[!] 기념일 자동 태그를 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)
    conn.commit()
    stats["processed"] += 1
    return photo_id


def index_file_retry(conn, cfg, m, root, media_id, path, prev=None, stats=None, *, delays=None, sleep_fn=None,
                     actor=None, move_candidates=None):
    """index_file 을 실행하다 SQLite 잠김(database is locked/busy)이 나면 이 파일의 변경만 되돌리고
    잠깐 쉬었다 다시 시도합니다 (DB_LOCK_RETRY_DELAYS). 다른 작업(AI 분석·얼굴·대시보드)이 쓰기 잠금을
    busy_timeout 보다 오래 잡아도 스캔 전체가 멈추지 않게 합니다.
    - 되돌린 시도에서 올린 stats 는 원래대로 돌립니다 (새 사진 수가 두 번 세지지 않게).
    - 잠김이 아닌 오류나 재시도를 다 써도 잠겨 있으면 그대로 올립니다.
    - EXIF 를 먼저 써 둔 파일은 다시 시도할 때 EXIF 촬영일을 읽어 가므로 결과가 같습니다."""
    delays = DB_LOCK_RETRY_DELAYS if delays is None else tuple(delays)
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    stats = stats if stats is not None else defaultdict(int)
    for attempt in range(len(delays) + 1):
        before = dict(stats)
        try:
            extra = {}
            if actor is not None:
                extra["actor"] = actor
            if move_candidates is not None:
                extra["move_candidates"] = move_candidates
            return index_file(conn, cfg, m, root, media_id, path, prev=prev, stats=stats, **extra)
        except sqlite3.OperationalError as exc:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            stats.clear()
            stats.update(before)
            if not is_db_locked(exc) or attempt >= len(delays):
                raise
            print(f"[!] {Path(path).name}: DB 잠김 — {delays[attempt]}초 뒤 다시 시도 ({attempt + 1}/{len(delays)})",
                  flush=True)
            sleeper(delays[attempt])


def _move_candidates(conn, media_id, rels):
    """이번 스캔에서 사라진 경로(rels) 중 이동·이름 변경 후보가 될 photo_files 행을 sha256 별로 모읍니다.

    같은 내용(sha256)의 옛 행이 사라졌고 새 경로에서 같은 내용이 나타나면 index_file 이 그 옛 행의 경로만
    옮기고 moved/renamed 를 기록합니다. 반환: {sha256: [ {id, rel_path, photo_id}, ... ]} (rel_path 순).
    """
    out = {}
    rels = list(rels)
    for i in range(0, len(rels), 400):
        chunk = rels[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT f.id, f.rel_path, f.photo_id, p.sha256 AS sha256 FROM photo_files f "
                f"JOIN photos p ON p.id = f.photo_id "
                f"WHERE f.media_id = ? AND f.rel_path IN ({marks})", [media_id, *chunk]):
            out.setdefault(r["sha256"], []).append({"id": r["id"], "rel_path": r["rel_path"],
                                                    "photo_id": r["photo_id"]})
    for items in out.values():
        items.sort(key=lambda x: x["rel_path"])
    return out


def scan_medium(conn, m, cfg, limit=0, force=False):
    if disk_detach.active():
        print(f"[i] {m.get('name')}: 디스크 분리 준비 중이라 스캔을 건너뜁니다", flush=True)
        return False
    ok, reason, info = check_medium(m)
    if not ok:
        print(f"[i] {m.get('name')}: 건너뜀 — {reason}")
        return
    if disks.state(m)[0] == "standby":
        every = m.get("scan_every_days")
        last = conn.execute("SELECT last_scan_finished_at FROM media WHERE name = ?", (m["name"],)).fetchone()
        if every and not force and last and last[0]:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(last[0])
            if age < timedelta(days=every, hours=-12):   # 매일 같은 시각에 도는 스캔이 조금 일찍 시작해도 거르지 않게
                print(f"[i] {m['name']}: 꺼져 있어 건너뜀 ({every}일마다 스캔, 마지막 {last[0][:10]})")
                return
        # 켜지 못한 채 훑으면 모든 파일이 사라진 것으로 기록되므로 반드시 확인합니다
        if not disks.wake(m):
            print(f"[!] {m['name']}: 디스크를 켜지 못해 건너뜁니다")
            return
        info = check_medium(m)[2]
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
    walk_errors = []   # 폴더를 열지 못한 오류 (이때는 사진이 사라진 것인지 못 본 것인지 알 수 없음)
    stats = defaultdict(int)
    t0 = time.time()
    # 이동·이름 변경 감지용 — 파일을 처리하기 전에 이번 스캔에서 보이는 파일 목록과 사라진 경로를 먼저
    # 계산합니다. 사라진 옛 경로 중 같은 내용(sha256)이 새 경로에서 나타나면 index_file 이 새 행을 만들지
    # 않고 그 옛 행의 경로만 옮기며 moved/renamed 를 남깁니다 (진짜 복사본은 옛 경로가 살아 있어 해당 없음).
    files = None
    in_trash = hidden = cleared = None
    move_candidates = {}
    if not limit:
        files = list(iter_files(root, excludes, cfg["extensions"], walk_errors))
        present = {str(path.relative_to(root)) for path, _ in files}
        gone = [rel for rel in known if rel not in present]
        # .photo_trash 에서 되돌리기를 기다리는 파일은 restore_batch 가 photo_files 행을 되살리므로 남겨 둡니다
        held = {r[0] for r in conn.execute(
            "SELECT rel_path FROM photo_trash WHERE media_id = ? AND restored_at IS NULL AND purged_at IS NULL",
            (media_id,))}
        in_trash = [rel for rel in gone if rel in held]
        # 폴더를 읽지 못한 곳(권한·I/O 오류)은 사진이 있는데 못 본 것일 수 있으니 그 아래 파일은 지우지 않습니다
        hidden = [rel for rel in gone if rel not in held
                  and ("" in walk_errors or any(rel.startswith(d + os.sep) for d in walk_errors))]
        hidden_set = set(hidden)
        cleared = [rel for rel in gone if rel not in held and rel not in hidden_set]
        move_candidates = _move_candidates(conn, media_id, cleared)
    iterator = files if files is not None else iter_files(root, excludes, cfg["extensions"], walk_errors)
    aborted = False
    for n, (path, ext) in enumerate(iterator, 1):
        if limit and stats["processed"] >= limit:
            break
        if n % 25 == 0 and disk_detach.active():
            aborted = True
            break
        rel = str(path.relative_to(root))
        seen.add(rel)
        if index_file_retry(conn, cfg, m, root, media_id, path, prev=known.get(rel), stats=stats,
                            move_candidates=move_candidates or None) is None:
            continue
        if n % 200 == 0:
            conn.commit()
            rate = n / max(time.time() - t0, 1e-6)
            print(f"[*] {n}개 확인 ({rate:.1f}/초) — 새 사진 {stats['new_photos']}, 같은 내용 {stats['duplicate_content']}, "
                  f"이동 {stats['moved']}, 이름 변경 {stats['renamed']}, 변경없음 {stats['unchanged']}, "
                  f"오류 {stats['errors']}", flush=True)

    if not limit:
        if not aborted and disk_detach.active():
            aborted = True
        if aborted:
            # 💾 파일을 끝까지 다 보기 전에 멈췄습니다 — 아직 안 살펴본 파일을 '사라짐' 으로 표시하면 안 되므로
            # gone/cleared 계산·missing 표시·_delete_gone_photo_files()·last_scan_finished_at 갱신을 모두 건너뜁니다.
            stats["aborted"] = 1
            print(f"[i] {m['name']}: 디스크 분리 준비 중이라 스캔을 중단합니다 — 지금까지 처리한 내용만 저장하고 "
                  f"사라진 파일 정리·마지막 스캔 시각 갱신은 건너뜁니다", flush=True)
        else:
            newly = 0
            for rel in in_trash + hidden:
                newly += conn.execute("UPDATE photo_files SET missing = 1 WHERE media_id = ? AND rel_path = ? AND missing = 0",
                                      (media_id, rel)).rowcount
            conn.commit()   # 아래 배치 정리(_delete_gone_photo_files)가 자기 트랜잭션을 열 수 있게 먼저 커밋
            stats["missing"] = len(gone)
            stats["newly_missing"] = newly
            stats["kept_in_trash"] = len(in_trash)
            stats["kept_unreadable"] = len(hidden)
            if hidden:
                print(f"[!] {m['name']}: 읽지 못한 폴더가 있어 그 아래 사진 {len(hidden):,}개는 지우지 않았습니다: "
                      + ", ".join(walk_errors[:5]), flush=True)
            # 아무것도 찾지 못했는데 DB 에는 파일이 있으니(마운트가 잘못됐거나 공유 폴더가 빈 경우) 정리를 미룹니다
            if cleared and not seen and len(known) >= DELETE_GONE_GUARD_MIN:
                for rel in cleared:
                    newly += conn.execute("UPDATE photo_files SET missing = 1 WHERE media_id = ? AND rel_path = ? AND missing = 0",
                                          (media_id, rel)).rowcount
                stats["newly_missing"] = newly
                stats["delete_deferred"] = len(cleared)
                print(f"[!] {m['name']}: 파일을 하나도 찾지 못했는데 DB 에는 {len(known):,}개가 있습니다 — "
                      f"DB 정리를 미루고 사라짐으로만 표시했습니다 (매체 연결 상태를 확인하세요: {root})", flush=True)
            elif cleared:
                stats.update(_delete_gone_photo_files(conn, media_id, cleared))
            conn.execute("UPDATE media SET last_scan_finished_at = ? WHERE id = ?", (now_iso(), media_id))
    conn.commit()
    print(f"[+] {m['name']} 완료 ({time.time() - t0:.0f}초): " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    # 새로 들어오거나 바뀐 사진이 있으면 폴더 키워드 자동 숨김 규칙을 적용합니다.
    # 규칙 처리 오류가 나도 스캔 자체는 끝까지 성공해야 하므로 여기서 모두 잡아 건너뜁니다.
    if stats.get("processed"):
        try:
            if conn.execute("SELECT 1 FROM hidden_folder_rules WHERE enabled = 1 LIMIT 1").fetchone():
                res = apply_hidden_folder_rules(conn)
                if res["matched_photos"] or res["tagged"] or res["hidden"] or res["deprioritized"]:
                    print(f"[+] 폴더 키워드 규칙: 일치 {res['matched_photos']}장 · 태그 {res['tagged']}개 추가 · "
                          f"숨김 {res['hidden']}장 처리 · 우선순위 낮춤 {res['deprioritized']}장 처리 · "
                          f"이미 처리 {res['already_done']}장", flush=True)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            print(f"[!] 폴더 키워드 자동 숨김 규칙을 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)
    # 비슷한 사진 쌍은 사진이 새로 생기거나 없어졌을 때만 다시 계산
    if aborted:
        return False
    return (stats["new_photos"] > 0 or stats.get("newly_missing", 0) > 0 or stats.get("deleted_photos", 0) > 0
            or stats.get("restructured", 0) > 0)


# ---------------------------------------------------------------- 정리 (격리 폴더로 이동 / 되돌리기)

TRASH_DIR = ".photo_trash"
_JUNK_NAME = re.compile(r"\(\d+\)|copy|복사본|사본", re.IGNORECASE)


def linked_roots(cfg):
    """매체 밖(예: MyPassport) 아카이브를 가리키는 심볼릭 링크에 허용된 외부 루트.
    config.json photo_index.linked_roots 에 적은 경로만 인정합니다 (기본은 없음 = 외부 링크 불허)."""
    roots = []
    raw = (cfg or {}).get("linked_roots")
    if isinstance(raw, str):
        raw = [raw]
    for item in raw or []:
        try:
            if str(item).strip():
                roots.append(Path(item).resolve())
        except (OSError, ValueError):
            continue
    return roots


def trash_bases(cfg, root):
    """정리함 파일을 찾을 기준 루트 목록 — 매체 루트 먼저, 매체 밖 심볼릭 링크 원본의 정리함은 linked_roots 안에 있습니다."""
    bases = [Path(root)]
    for lr in linked_roots(cfg):
        if lr not in bases:
            bases.append(lr)
    return bases


def resolve_trash_path(cfg, root, trash_rel_path):
    """trash_rel_path 가 가리키는 실제 정리함 파일 경로. 각 기준 루트의 .photo_trash 안일 때만 인정합니다 (없으면 None)."""
    if not trash_rel_path:
        return None
    for base in trash_bases(cfg, root):
        try:
            path = (base / trash_rel_path).resolve()
        except (OSError, ValueError):
            continue
        if _inside(base / TRASH_DIR, path) and path.is_file():
            return path
    return None
_JUNK_DIR = re.compile(r"kakaotalk|카카오톡|download|다운로드|backup|백업|temp|tmp|cache", re.IGNORECASE)


def new_batch(reason):
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + reason


def _media_roots(conn, cfg, media_ids):
    """media_id -> 연결·UUID 확인된 루트 경로 (연결 안 됐으면 None)."""
    roots = {}
    for mid in set(media_ids):
        row = conn.execute("SELECT name FROM media WHERE id = ?", (mid,)).fetchone()
        roots[mid] = None
        for m in cfg["media"]:
            if row and m.get("name") == row["name"]:
                ok, _, _ = check_medium(m)
                roots[mid] = Path(m["path"]).resolve() if ok else None
    return roots


def _inside(root, path):
    return root in path.parents


def keeper_rank(f):
    """중복 파일 중 남길 파일을 고르는 순서 (작을수록 남김): 사본 같은 이름·임시 폴더 아님,
    오래된 수정일, 짧은 경로. f: rel_path, modified_at 을 가진 행."""
    rel = f["rel_path"]
    stem = os.path.splitext(rel.rsplit("/", 1)[-1])[0]
    return (1 if _JUNK_NAME.search(stem) else 0,
            1 if _JUNK_DIR.search(rel.rsplit("/", 1)[0] if "/" in rel else "") else 0,
            f["modified_at"] or "9999",
            rel.count("/"), len(rel), rel)


def trash_files(conn, cfg, file_ids, reason, batch, kept=None):
    """photo_files id 들을 각 매체의 .photo_trash/<batch>/ 로 옮기고 기록합니다.

    연결 안 된 매체의 파일, 경로가 매체 밖이거나 크기가 DB와 다른(바뀐) 파일은 건너뜁니다.
    kept: {photo_id: (kept_photo_id, kept_rel_path)}. 반환: {"moved": n, "skipped": [(경로, 사유)]}
    """
    rows = conn.execute(
        f"""SELECT f.id, f.photo_id, f.media_id, f.rel_path, f.size_bytes, p.sha256, m.name AS media
            FROM photo_files f JOIN photos p ON p.id = f.photo_id JOIN media m ON m.id = f.media_id
            WHERE f.missing = 0 AND f.id IN ({','.join('?' * len(file_ids))})""", list(file_ids)).fetchall()
    roots = _media_roots(conn, cfg, [r["media_id"] for r in rows])
    moved, skipped = 0, []
    now = now_iso()
    for r in rows:
        label = f"{r['media']}:{r['rel_path']}"
        root = roots.get(r["media_id"])
        if root is None:
            skipped.append((label, "매체가 연결되어 있지 않음"))
            continue
        src = (root / r["rel_path"]).resolve()
        if not _inside(root, src) or not src.is_file():
            skipped.append((label, "파일이 없음"))
            continue
        if r["size_bytes"] is not None and src.stat().st_size != r["size_bytes"]:
            skipped.append((label, "인덱싱 후 파일이 바뀜 (다시 스캔 필요)"))
            continue
        trash_rel = f"{TRASH_DIR}/{batch}/{r['rel_path']}"
        dest = root / trash_rel
        if dest.exists():
            skipped.append((label, "정리함에 같은 이름이 있음"))
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dest)  # 같은 매체 안 이동이라 복사 없이 즉시
        except OSError as exc:
            skipped.append((label, f"이동 실패: {exc}"))
            continue
        k = (kept or {}).get(r["photo_id"], (None, None))

        def record_move(r=r, k=k, trash_rel=trash_rel):
            conn.execute(
                """INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path,
                       size_bytes, kept_photo_id, kept_rel_path, moved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (batch, reason, r["sha256"], r["photo_id"], r["media_id"], r["rel_path"], trash_rel,
                 r["size_bytes"], k[0], k[1], now))
            conn.execute("UPDATE photo_files SET missing = 1, last_seen_at = ? WHERE id = ?", (now, r["id"]))
            conn.commit()  # 파일 하나 옮길 때마다 기록 (중간에 멈춰도 되돌릴 수 있게)

        with_db_retry(conn, record_move, immediate=True)
        moved += 1
    return {"moved": moved, "skipped": skipped}


# 사진의 날짜: 촬영일, 없으면 (사라지지 않은) 파일의 이름·수정일로 짐작한 날 중 가장 이른 날 (file_day), 모르면 NULL.
# 대시보드의 기간 필터·달력·하루씩 보기도 이것을 씁니다. register_functions 를 부른 연결에서만 동작합니다
PHOTO_DAY_SQL = ("COALESCE(substr(p.taken_at, 1, 10), (SELECT MIN(file_day(f3.rel_path, f3.modified_at)) "
                 "FROM photo_files f3 WHERE f3.photo_id = p.id AND f3.missing = 0))")


def apply_day_tags(conn, date=None, actor=None):
    """day_tags 의 태그를 그날 사진에 사람이 붙인 태그로 넣습니다 (이미 있으면 그대로). 넣은 수를 돌려줍니다.
    새로 붙는 태그는 사진별 히스토리(photo_history)에도 tag_updated 로 남깁니다."""
    where, params = ("WHERE d.date = ?", [date]) if date else ("WHERE 1", [])  # upsert 앞 SELECT 에는 WHERE 가 필요
    try:
        newly_tagged = conn.execute(
            f"""SELECT p.id AS photo_id, d.tag AS tag FROM day_tags d JOIN photos p ON {PHOTO_DAY_SQL} = d.date {where}
                AND NOT EXISTS (SELECT 1 FROM photo_tags pt
                                WHERE pt.sha256 = p.sha256 AND pt.tag = d.tag AND pt.source = 'user')""",
            params).fetchall()
    except sqlite3.Error:
        newly_tagged = []
    before = conn.total_changes
    conn.execute(
        f"""INSERT INTO photo_tags (sha256, tag, source)
            SELECT p.sha256, d.tag, 'user' FROM day_tags d JOIN photos p ON {PHOTO_DAY_SQL} = d.date {where}
            ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'""", params)
    conn.commit()
    changed = conn.total_changes - before
    if newly_tagged:
        for r in newly_tagged:
            record_photo_history(conn, r["photo_id"], "tag_updated", actor=actor or "그날 태그",
                                 detail=f"#{r['tag']} (그날 태그)")
        conn.commit()
    return changed


# ---------------------------------------------------------------- 🎮 포켓몬고 태그
# 파일 이름·폴더 경로나 AI 분석 결과(설명·사진 속 글자·태그)에 포켓몬고 흔적이 보이면 사진에 '포켓몬고' 태그를 붙입니다.
# 'pogo'·'포고' 는 낱말 경계만 인정해 다른 낱말 속 글자(예: apogee, 포고문)를 걸러 냅니다.
POKEMON_GO_TAG = "포켓몬고"
_POKEMON_GO_PATH_RE = re.compile(
    r"pok[eé]mon|pokego|(?<![a-z0-9])poke\s*go(?![a-z0-9])|(?<![a-z0-9])pogo(?![a-z0-9])"
    r"|niantic|포켓몬|포켓\s*스톱|pok[eé]\s*stop|(?<![가-힣])포고(?![가-힣])",
    re.IGNORECASE)
_POKEMON_GO_TEXT_RE = re.compile(
    r"포켓몬\s*고|포켓몬\s*go|포켓몬|pok[eé]mon\s*go|pokego|pok[eé]mon|pok[eé]\s*stop|포켓\s*스톱"
    r"|niantic|(?<![가-힣])포고(?![가-힣])",
    re.IGNORECASE)
# '체육관' 만으로는 다른 운동 사진이 걸리므로, 레이드·포켓스톱·포켓볼 같은 포켓몬고 맥락 낱말과 함께일 때만 인정합니다
_POKEMON_GO_GYM_RE = re.compile(r"체육관|(?<![a-z0-9])gym(?![a-z0-9])", re.IGNORECASE)
_POKEMON_GO_GYM_CONTEXT_RE = re.compile(
    r"포켓|레이드|필드\s*리서치"
    r"|(?<![a-z0-9])(?:raid|pokestop|pok[eé]\s*stop|pokeball|valor|mystic|instinct)(?![a-z0-9])",
    re.IGNORECASE)


def pokemon_go_path_evidence(rel_paths):
    """파일 경로(폴더 + 파일 이름)에 포켓몬고 흔적이 있으면 근거 문자열을, 없으면 None."""
    for rel in rel_paths or ():
        text = unicodedata.normalize("NFC", str(rel or "").replace("\\", "/"))
        m = _POKEMON_GO_PATH_RE.search(text)
        if m:
            return f"파일 경로: {m.group(0)}"
    return None


def pokemon_go_text_evidence(texts=(), tags=()):
    """AI 설명·사진 속 글자·태그 같은 글에 포켓몬고 흔적이 있으면 근거 문자열을, 없으면 None.
    '체육관' 은 레이드·포켓스톱·포켓볼 같은 포켓몬고 맥락 낱말이 함께일 때만 인정합니다."""
    parts = [str(t) for t in list(texts or ()) + list(tags or ()) if t]
    blob = unicodedata.normalize("NFC", "\n".join(parts))
    if not blob.strip():
        return None
    m = _POKEMON_GO_TEXT_RE.search(blob)
    if m:
        return f"설명·태그: {m.group(0)}"
    if _POKEMON_GO_GYM_RE.search(blob) and _POKEMON_GO_GYM_CONTEXT_RE.search(blob):
        return "체육관+포켓몬 맥락"
    return None


def pokemon_go_evidence_for_photo(conn, sha256, *, photo_id=None, extra_texts=(), extra_tags=(),
                                  include_db_ai=True):
    """사진 한 장(경로·사진 저장 설명·AI 분석 결과·태그)에서 포켓몬고 근거를 찾습니다. 근거 문자열 또는 None.
    include_db_ai=False 면 저장된 photo_ai 행(이전 분석 결과)은 보지 않고 extra_texts 만 봅니다 (새 분석 결과 저장용)."""
    if photo_id:
        paths = [r[0] for r in conn.execute(
            "SELECT rel_path FROM photo_files WHERE photo_id = ? ORDER BY id", (photo_id,))]
    else:
        paths = [r[0] for r in conn.execute(
            "SELECT f.rel_path FROM photo_files f JOIN photos p ON p.id = f.photo_id "
            "WHERE p.sha256 = ? ORDER BY f.id", (sha256,))]
    evidence = pokemon_go_path_evidence(paths)
    if evidence:
        return evidence
    texts = list(extra_texts or ())
    tags = list(extra_tags or ())
    row = conn.execute("SELECT image_description FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1",
                       (sha256,)).fetchone()
    if row and row[0]:
        texts.append(row[0])
    if include_db_ai:
        ai = conn.execute("SELECT caption, text_in_image, raw FROM photo_ai WHERE sha256 = ?",
                          (sha256,)).fetchone()
        if ai:
            texts.extend([ai["caption"], ai["text_in_image"], ai["raw"]])
    tags.extend(r[0] for r in conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (sha256,)))
    return pokemon_go_text_evidence(texts, tags)


def ensure_pokemon_go_tag(conn, sha256, source="ai"):
    """photo_tags 에 '포켓몬고' 가 없으면 넣습니다. 이미 있으면(사용자 태그 포함) 그대로 두고 False."""
    if conn.execute("SELECT 1 FROM photo_tags WHERE sha256 = ? AND tag = ?",
                    (sha256, POKEMON_GO_TAG)).fetchone():
        return False
    conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                 (sha256, POKEMON_GO_TAG, source))
    return True


def with_pokemon_go_tag(tags, evidence, max_tags=None):
    """포켓몬고 근거가 있으면 태그 목록 맨 앞에 '포켓몬고' 를 넣습니다 (이미 있으면 중복으로 넣지 않음).
    max_tags 를 주면 그 개수까지만 남깁니다."""
    out = [t for t in (tags or []) if isinstance(t, str)]
    if evidence and POKEMON_GO_TAG not in out:
        out = [POKEMON_GO_TAG] + out
    if max_tags is not None:
        out = out[:max_tags]
    return out


def backfill_pokemon_go_tags(conn, *, dry_run=False, limit=0):
    """이미 DB에 저장된 사진 중 경로·AI 분석 결과에 포켓몬고 흔적이 있는데 '포켓몬고' 태그가 없는 사진에
    photo_tags(source='ai') 태그를 붙입니다. 이미 있으면(사용자 태그 포함) 건드리지 않습니다.
    dry_run=True 면 DB 를 바꾸지 않고 숫자·예시만 돌려줍니다.
    반환: {checked, matched, tagged, already, samples}"""
    result = {"checked": 0, "matched": 0, "tagged": 0, "already": 0, "samples": []}
    rows = conn.execute("SELECT id, sha256 FROM photos ORDER BY id").fetchall()
    pending = 0
    for r in rows:
        if limit and result["checked"] >= limit:
            break
        result["checked"] += 1
        evidence = pokemon_go_evidence_for_photo(conn, r["sha256"], photo_id=r["id"])
        if not evidence:
            continue
        result["matched"] += 1
        has = conn.execute("SELECT 1 FROM photo_tags WHERE sha256 = ? AND tag = ?",
                           (r["sha256"], POKEMON_GO_TAG)).fetchone()
        if has:
            result["already"] += 1
            continue
        result["tagged"] += 1
        if len(result["samples"]) < 20:
            got = conn.execute(
                """SELECT m.name AS media, f.rel_path FROM photo_files f
                   LEFT JOIN media m ON m.id = f.media_id WHERE f.photo_id = ? ORDER BY f.id LIMIT 1""",
                (r["id"],)).fetchone()
            target = f"{got['media']}:{got['rel_path']}" if got and got["media"] else (got["rel_path"] if got else f"사진 #{r['id']}")
            result["samples"].append({"photo_id": r["id"], "target": target, "evidence": evidence})
        if not dry_run:
            conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                         (r["sha256"], POKEMON_GO_TAG))
            pending += 1
            if pending >= 200:
                conn.commit()
                pending = 0
    if not dry_run:
        conn.commit()
    return result


def cmd_backfill_pokemon_tags(conn, dry_run=False, limit=0):
    res = backfill_pokemon_go_tags(conn, dry_run=dry_run, limit=limit)
    if dry_run:
        print(f"[i] 포켓몬고 태그 (미리보기 — DB 는 그대로): {res['checked']:,}장 확인 · 대상 {res['matched']:,}장 · "
              f"새로 붙일 {res['tagged']:,}장 · 이미 있음 {res['already']:,}장")
    else:
        print(f"[+] 포켓몬고 태그: {res['checked']:,}장 확인 · 대상 {res['matched']:,}장 · "
              f"{res['tagged']:,}장에 붙였습니다 · 이미 있음 {res['already']:,}장")
    for s in res["samples"]:
        print(f"  - #{s['photo_id']} {s['target']}  ← {s['evidence']}")
    return res


# ---------------------------------------------------------------- 🏷 폴더 키워드 규칙 (태그 + 동작 선택)
# 사용자가 정한 키워드가 사진의 폴더 경로(파일 이름 제외)에 들어 있으면 그 키워드를 사용자 태그로 붙이고
# 규칙마다 고른 동작(hide=숨김 · low_priority=노출 우선순위 낮춤 · tag_only=태그만)을 적용합니다.
# 규칙은 이 기기의 로컬 DB 에만 저장됩니다.

HIDDEN_RULE_ACTIONS = ("hide", "low_priority", "tag_only")
HIDDEN_RULE_ACTION_LABELS = {"hide": "숨김", "low_priority": "우선순위 낮춤", "tag_only": "태그만"}
_HIDDEN_RULE_LOG_ACTIONS = {
    "hide": ("auto_hide_folder_rule", "폴더 규칙: {keyword}"),
    "low_priority": ("auto_low_priority_folder_rule", "폴더 규칙(우선순위 낮춤): {keyword}"),
    "tag_only": ("auto_tag_folder_rule", "폴더 규칙(태그만): {keyword}"),
}
_UNSET = object()


def normalize_hidden_keyword(raw):
    """규칙 키워드 하나를 다듬습니다. 비었거나 제어 문자가 있으면 ValueError."""
    if not isinstance(raw, str):
        raise ValueError("키워드는 글자여야 합니다")
    keyword = raw.strip()
    if not keyword:
        raise ValueError("키워드가 비어 있습니다")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in keyword):
        raise ValueError("키워드에 제어 문자를 쓸 수 없습니다")
    if len(keyword) > 200:
        raise ValueError("키워드는 200자 이하로 입력하세요")
    return keyword


def normalize_hidden_tag(raw):
    """규칙에 붙일 태그를 다듬습니다. None·빈 값이면 None (키워드 그대로 태그로 사용)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("태그는 글자여야 합니다")
    tag = raw.strip()
    if not tag:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
        raise ValueError("태그에 제어 문자를 쓸 수 없습니다")
    if len(tag) > 100:
        raise ValueError("태그는 100자 이하로 입력하세요")
    return tag


def normalize_hidden_action(raw, *, default=None):
    """규칙 동작을 다듬습니다: hide(숨김) | low_priority(노출 우선순위 낮춤) | tag_only(태그만).
    None·빈 값이면 default 를 돌려주고, default 도 없으면 ValueError."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if default is not None:
            return default
        raise ValueError("규칙 동작을 골라야 합니다")
    if not isinstance(raw, str):
        raise ValueError("규칙 동작은 글자여야 합니다")
    action = raw.strip().lower()
    if action not in HIDDEN_RULE_ACTIONS:
        raise ValueError("규칙 동작은 hide(숨김) · low_priority(우선순위 낮춤) · tag_only(태그만) 중 하나여야 합니다")
    return action


def parse_hidden_keywords(raw):
    """쉼표로 구분된 문자열 또는 문자열 목록을 정리된 키워드 목록으로 (중복 제거, 입력 순서 유지)."""
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError("키워드는 글자여야 합니다")
            items.extend(entry.split(","))
    else:
        raise ValueError("키워드는 쉼표로 구분한 글자 또는 목록이어야 합니다")
    out, seen = [], set()
    for item in items:
        keyword = normalize_hidden_keyword(item)
        key = keyword.lower()
        if key not in seen:
            seen.add(key)
            out.append(keyword)
    if not out:
        raise ValueError("키워드를 하나 이상 입력하세요")
    return out


def _folder_dir_lower(rel_path):
    """rel_path 의 폴더 부분만 소문자로 (파일 이름은 제외 — 파일 이름만 키워드와 같으면 일치하지 않음)."""
    return posixpath.dirname(str(rel_path or "").replace("\\", "/")).lower()


def _hidden_rule_files(conn):
    """인덱싱된(live) 파일마다 폴더 일치 확인에 필요한 값."""
    return conn.execute("""SELECT f.rel_path, p.sha256, p.id AS photo_id, COALESCE(m.name, '') AS media
                            FROM photo_files f
                            JOIN photos p ON p.id = f.photo_id
                            LEFT JOIN media m ON m.id = f.media_id
                            WHERE f.missing = 0
                            ORDER BY f.id""").fetchall()


def list_hidden_folder_rules(conn):
    """hidden_folder_rules 목록과 규칙별 현재 일치 사진 수(고유 사진)."""
    rules = conn.execute("SELECT id, keyword, tag, action, enabled, created_at FROM hidden_folder_rules ORDER BY id").fetchall()
    files = _hidden_rule_files(conn) if rules else []
    dirs = [(f["sha256"], _folder_dir_lower(f["rel_path"])) for f in files]
    out = []
    for rule in rules:
        needle = rule["keyword"].lower()
        matched = {sha for sha, folder in dirs if needle in folder}
        action = normalize_hidden_action(rule["action"], default="hide")
        out.append({
            "id": rule["id"],
            "keyword": rule["keyword"],
            "tag": rule["tag"],
            "effective_tag": (rule["tag"] or "").strip() or rule["keyword"],
            "action": action,
            "action_label": HIDDEN_RULE_ACTION_LABELS[action],
            "enabled": int(rule["enabled"] or 0),
            "created_at": rule["created_at"],
            "matched_photos": len(matched),
        })
    return out


def add_hidden_folder_rule(conn, keyword, tag=None, *, update_existing_tag=False, action=None):
    """규칙을 추가합니다. 같은 키워드(대소문자 무시)가 이미 있으면 그 행을 씁니다.
    action 이 None 이면 새 규칙은 'hide'(예전 동작)이고, 기존 규칙은 원래 동작을 그대로 둡니다.
    반환: ("added" | "updated", rule_id, 저장된 keyword). 커밋은 여기서 합니다."""
    keyword = normalize_hidden_keyword(keyword)
    tag = normalize_hidden_tag(tag)
    if action is not None:
        action = normalize_hidden_action(action)
    row = conn.execute("SELECT id, keyword, tag, action FROM hidden_folder_rules WHERE keyword = ? COLLATE NOCASE",
                       (keyword,)).fetchone()
    if row:
        sets, params = [], []
        if update_existing_tag:
            sets.append("tag = ?")
            params.append(tag)
        if action is not None:
            sets.append("action = ?")
            params.append(action)
        if sets:
            conn.execute(f"UPDATE hidden_folder_rules SET {', '.join(sets)} WHERE id = ?", (*params, row["id"]))
        conn.commit()
        return "updated", row["id"], row["keyword"]
    cur = conn.execute(
        "INSERT INTO hidden_folder_rules (keyword, tag, action, enabled, created_at) VALUES (?, ?, ?, 1, ?)",
        (keyword, tag, action or "hide", now_iso()))
    conn.commit()
    return "added", cur.lastrowid, keyword


def update_hidden_folder_rule(conn, rule_id, *, action=None, tag=_UNSET, enabled=None):
    """규칙의 동작·태그·켜짐을 바꿉니다. 없는 규칙이면 None. 커밋은 여기서 합니다."""
    row = conn.execute("SELECT id, keyword, tag, action, enabled, created_at FROM hidden_folder_rules WHERE id = ?",
                       (rule_id,)).fetchone()
    if row is None:
        return None
    sets, params = [], []
    if action is not None:
        sets.append("action = ?")
        params.append(normalize_hidden_action(action))
    if tag is not _UNSET:
        sets.append("tag = ?")
        params.append(normalize_hidden_tag(tag))
    if enabled is not None:
        sets.append("enabled = ?")
        params.append(1 if enabled else 0)
    if sets:
        conn.execute(f"UPDATE hidden_folder_rules SET {', '.join(sets)} WHERE id = ?", (*params, rule_id))
        conn.commit()
    new = conn.execute("SELECT id, keyword, tag, action, enabled, created_at FROM hidden_folder_rules WHERE id = ?",
                       (rule_id,)).fetchone()
    action_now = normalize_hidden_action(new["action"], default="hide")
    return {"id": new["id"], "keyword": new["keyword"], "tag": new["tag"], "action": action_now,
            "action_label": HIDDEN_RULE_ACTION_LABELS[action_now], "enabled": int(new["enabled"] or 0),
            "created_at": new["created_at"]}


def apply_hidden_folder_rules(conn, *, keyword=None, dry_run=False):
    """hidden_folder_rules 의 켜진 규칙을 지금 인덱싱된 사진 전체에 적용합니다.

    rel_path 의 폴더 부분(파일 이름 제외)에 keyword 가 대소문자 구분 없이 들어 있으면 그 규칙의
    태그(없으면 keyword)를 photo_tags(source='user')에 넣고, 규칙 동작(action)에 따라 처리합니다.
      - hide: photo_flags.hidden = 1 (숨김)
      - low_priority: photo_flags.low_priority = 1 (숨김은 그대로 두고 노출 우선순위만 낮춤)
      - tag_only: 태그만 붙이고 사진 상태는 그대로
    민감 표시(sensitive)·회전·좋아요·메모·조회수는 건드리지 않습니다.
    이미 태그와 그 동작이 적용된 사진은 already_done 으로 세고 기록을 다시 남기지 않습니다 (idempotent).
    dry_run=True 면 DB 를 바꾸지 않고 처리될 숫자만 돌려줍니다.
    반환: {rules_checked, matched_photos, tagged, hidden, deprioritized, already_done, samples}"""
    sql = "SELECT id, keyword, tag, action FROM hidden_folder_rules WHERE enabled = 1"
    params = []
    if keyword is not None:
        sql += " AND keyword = ? COLLATE NOCASE"
        params.append(normalize_hidden_keyword(keyword))
    rules = conn.execute(sql + " ORDER BY id", params).fetchall()
    result = {"rules_checked": len(rules), "matched_photos": 0, "tagged": 0,
              "hidden": 0, "deprioritized": 0, "already_done": 0, "samples": []}
    if not rules:
        return result
    files = _hidden_rule_files(conn)
    hidden_shas = {r[0] for r in conn.execute("SELECT sha256 FROM photo_flags WHERE hidden = 1")}
    low_priority_shas = {r[0] for r in conn.execute("SELECT sha256 FROM photo_flags WHERE low_priority = 1")}
    tag_sources = {}
    matched_all = set()
    log_entries = []
    ts = now_iso()
    pending_changes = 0
    for rule in rules:
        action = normalize_hidden_action(rule["action"], default="hide")
        log_action, detail_tpl = _HIDDEN_RULE_LOG_ACTIONS[action]
        needle = rule["keyword"].lower()
        tag = (rule["tag"] or "").strip() or rule["keyword"]
        matched = {}
        for f in files:
            sha = f["sha256"]
            if sha not in matched and needle in _folder_dir_lower(f["rel_path"]):
                matched[sha] = f
        matched_all.update(matched)
        for sha, f in matched.items():
            key = (sha, tag)
            if key not in tag_sources:
                row = conn.execute("SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?", (sha, tag)).fetchone()
                tag_sources[key] = row["source"] if row else ""
            tag_ok = tag_sources[key] == "user"
            hidden_ok = sha in hidden_shas
            low_ok = sha in low_priority_shas
            action_ok = hidden_ok if action == "hide" else (low_ok if action == "low_priority" else True)
            if tag_ok and action_ok:
                result["already_done"] += 1
                continue
            if len(result["samples"]) < 20:
                result["samples"].append({
                    "photo_id": f["photo_id"], "media": f["media"], "rel_path": f["rel_path"],
                    "keyword": rule["keyword"], "tag": tag, "action": action,
                    "would_tag": not tag_ok,
                    "would_hide": action == "hide" and not hidden_ok,
                    "would_deprioritize": action == "low_priority" and not low_ok,
                })
            if dry_run:
                if not tag_ok:
                    result["tagged"] += 1
                if action == "hide" and not hidden_ok:
                    result["hidden"] += 1
                elif action == "low_priority" and not low_ok:
                    result["deprioritized"] += 1
                continue
            changed = False
            if not tag_ok:
                conn.execute("""INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')
                                ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'""", (sha, tag))
                tag_sources[key] = "user"
                result["tagged"] += 1
                changed = True
            if action == "hide" and not hidden_ok:
                conn.execute("""INSERT INTO photo_flags (sha256, hidden, updated_at) VALUES (?, 1, ?)
                                ON CONFLICT(sha256) DO UPDATE SET hidden = 1, updated_at = excluded.updated_at""",
                             (sha, ts))
                hidden_shas.add(sha)
                result["hidden"] += 1
                changed = True
            elif action == "low_priority" and not low_ok:
                conn.execute("""INSERT INTO photo_flags (sha256, low_priority, updated_at) VALUES (?, 1, ?)
                                ON CONFLICT(sha256) DO UPDATE SET low_priority = 1, updated_at = excluded.updated_at""",
                             (sha, ts))
                low_priority_shas.add(sha)
                result["deprioritized"] += 1
                changed = True
            if changed:
                if not tag_ok:
                    record_photo_history(conn, f["photo_id"], "auto_tagged", actor="자동",
                                         detail=f"#{tag} (폴더 규칙: {rule['keyword']})")
                if action == "hide" and not hidden_ok:
                    record_photo_history(conn, f["photo_id"], "hidden_changed", actor="자동",
                                         detail=f"숨김 (폴더 규칙: {rule['keyword']})")
                target = f"{f['media']}:{f['rel_path']}" if f["media"] else f["rel_path"]
                log_entries.append((log_action, f["photo_id"], sha, target,
                                    detail_tpl.format(keyword=rule["keyword"])))
                pending_changes += 1
                if pending_changes >= DB_PURGE_BATCH_SIZE:   # 대량 변경은 짧은 배치로 나눠 커밋 (락 장기 점유 방지)
                    record_auto_log_many(conn, log_entries, created_at=ts)
                    log_entries.clear()
                    conn.commit()
                    pending_changes = 0
    result["matched_photos"] = len(matched_all)
    if not dry_run:
        if log_entries:
            record_auto_log_many(conn, log_entries, created_at=ts)
        conn.commit()
    return result


def revert_hidden_rule_action(conn, rule_id, keyword, old_action, new_action):
    """규칙의 동작이 바뀌었을 때 그 규칙이 예전에 자동으로 적용했던 효과만 되돌립니다.
      - hide → 다른 동작: 이 규칙이 auto_hide_folder_rule 로 숨긴 사진 중 다른 켜진 숨김 규칙이
        일치하지 않는 사진의 hidden 을 0 으로.
      - low_priority → 다른 동작: 이 규칙이 auto_low_priority_folder_rule 로 낮춘 사진 중 다른 켜진
        우선순위 낮춤 규칙이 일치하지 않는 사진의 low_priority 를 0 으로.
    반환: {"unhidden": n, "restored_priority": n}"""
    out = {"unhidden": 0, "restored_priority": 0}
    old_action = normalize_hidden_action(old_action, default="hide")
    new_action = normalize_hidden_action(new_action, default="hide")
    if old_action == new_action:
        return out
    if old_action == "hide" and new_action != "hide":
        flag = "hidden"
        log_action, detail_tpl, other_action = "auto_hide_folder_rule", "폴더 규칙: {keyword}", "hide"
        out_key = "unhidden"
    elif old_action == "low_priority" and new_action != "low_priority":
        flag = "low_priority"
        log_action = "auto_low_priority_folder_rule"
        detail_tpl, other_action = "폴더 규칙(우선순위 낮춤): {keyword}", "low_priority"
        out_key = "restored_priority"
    else:
        return out
    needle = str(keyword or "").lower()
    if not needle:
        return out
    folders = {}
    for f in _hidden_rule_files(conn):
        folders.setdefault(f["sha256"], set()).add(_folder_dir_lower(f["rel_path"]))
    other_needles = [r["keyword"].lower() for r in conn.execute(
        "SELECT keyword FROM hidden_folder_rules WHERE enabled = 1 AND id != ? AND COALESCE(action, 'hide') = ?",
        (rule_id, other_action))]
    logged = {r[0] for r in conn.execute(
        "SELECT DISTINCT sha256 FROM photo_auto_log WHERE action = ? AND detail = ? AND sha256 IS NOT NULL",
        (log_action, detail_tpl.format(keyword=keyword)))}
    flagged = {r[0] for r in conn.execute(f"SELECT sha256 FROM photo_flags WHERE {flag} = 1")}
    ts = now_iso()
    changed = 0
    for sha in logged & flagged:
        dirs = folders.get(sha, set())
        if not any(needle in d for d in dirs):
            continue
        if any(any(n in d for d in dirs) for n in other_needles):
            continue
        conn.execute(f"UPDATE photo_flags SET {flag} = 0, updated_at = ? WHERE sha256 = ?", (ts, sha))
        changed += 1
    if changed:
        conn.commit()
    out[out_key] = changed
    return out


def cmd_hide_rules(conn, args):
    """python tools/photo_index.py hide-rules list|add|apply|remove"""
    action = getattr(args, "hr_cmd", None)
    if action == "list":
        rules = list_hidden_folder_rules(conn)
        if not rules:
            print("[i] 폴더 키워드 규칙이 없습니다.")
            return 0
        print(f"[*] 폴더 키워드 규칙 {len(rules)}개")
        for r in rules:
            state = "" if r["enabled"] else " (꺼짐)"
            print(f"- [{r['id']}] '{r['keyword']}' → {r['action_label']} · 태그 '{r['effective_tag']}' · "
                  f"일치 {r['matched_photos']}장{state}")
        return 0
    if action == "add":
        try:
            keywords = parse_hidden_keywords(args.keyword)
            tag = normalize_hidden_tag(args.tag)
            rule_action = normalize_hidden_action(args.action) if getattr(args, "action", None) else None
        except ValueError as exc:
            print(f"[!] {exc}")
            return 1
        for kw in keywords:
            status, rid, saved = add_hidden_folder_rule(
                conn, kw, tag, update_existing_tag=args.tag is not None, action=rule_action)
            row = conn.execute("SELECT action FROM hidden_folder_rules WHERE id = ?", (rid,)).fetchone()
            act = normalize_hidden_action(row["action"] if row else None, default="hide")
            print(f"[+] 규칙 {'추가' if status == 'added' else '수정'} [{rid}] '{saved}' → "
                  f"{HIDDEN_RULE_ACTION_LABELS[act]} · 태그 '{(tag or saved)}'")
        print("[i] 적용: python tools/photo_index.py hide-rules apply")
        return 0
    if action == "apply":
        try:
            res = apply_hidden_folder_rules(conn, dry_run=args.dry_run)
        except Exception as exc:
            print(f"[!] 규칙 적용 실패: {type(exc).__name__}: {exc}")
            return 1
        if not res["rules_checked"]:
            print("[i] 적용할 폴더 키워드 규칙이 없습니다.")
            return 0
        head = "[*] 미리보기 (DB 는 그대로)" if args.dry_run else "[+] 적용 완료"
        print(f"{head}: 규칙 {res['rules_checked']}개 · 일치 {res['matched_photos']}장 · "
              f"태그 {res['tagged']}개 추가 · 숨김 {res['hidden']}장 처리 · "
              f"우선순위 낮춤 {res['deprioritized']}장 처리 · 이미 처리 {res['already_done']}장")
        for s in res["samples"]:
            flags = []
            if s.get("would_tag"):
                flags.append("태그")
            if s.get("would_hide"):
                flags.append("숨김")
            if s.get("would_deprioritize"):
                flags.append("우선순위 낮춤")
            target = f"{s['media']}:{s['rel_path']}" if s.get("media") else s["rel_path"]
            print(f"    - {target} ({s['keyword']} · {'+'.join(flags) or '유지'})")
        if args.dry_run:
            print("[i] 실제로 적용하려면: python tools/photo_index.py hide-rules apply")
        return 0
    if action == "remove":
        try:
            keyword = normalize_hidden_keyword(args.keyword)
        except ValueError as exc:
            print(f"[!] {exc}")
            return 1
        row = conn.execute("SELECT id, keyword FROM hidden_folder_rules WHERE keyword = ? COLLATE NOCASE",
                           (keyword,)).fetchone()
        if row is None:
            print(f"[!] 규칙을 찾을 수 없습니다: '{keyword}'")
            return 1
        conn.execute("DELETE FROM hidden_folder_rules WHERE id = ?", (row["id"],))
        conn.commit()
        print(f"[-] 규칙 삭제 [{row['id']}] '{row['keyword']}' (이미 붙은 태그·숨김은 그대로 남습니다)")
        return 0
    print("[!] hide-rules 하위 명령을 알 수 없습니다")
    return 1


_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def rename_file(conn, cfg, file_id, new_name):
    """파일 이름 바꾸기 (같은 폴더 안). 확장자는 원래대로 유지합니다 (안 쓰면 붙여 줌).
    성공하면 새 상대 경로, 실패하면 ValueError(사유)."""
    row = conn.execute(
        """SELECT f.id, f.photo_id, f.media_id, f.rel_path, f.size_bytes, f.extension, m.name AS media
           FROM photo_files f JOIN media m ON m.id = f.media_id WHERE f.id = ? AND f.missing = 0""", (file_id,)).fetchone()
    if row is None:
        raise ValueError("파일을 찾을 수 없습니다")
    name = " ".join(str(new_name or "").split()).strip(". ")
    old_dir, _, old_name = row["rel_path"].rpartition("/")
    ext = os.path.splitext(old_name)[1]
    if name and not name.lower().endswith(ext.lower()):
        if os.path.splitext(name)[1].lower() in {e.lower() for e in cfg["extensions"]}:
            raise ValueError(f"확장자는 바꿀 수 없습니다 ({ext})")
        name += ext
    stem = os.path.splitext(name)[0]
    if not stem or _BAD_NAME.search(name) or name.startswith(".") or len(name.encode("utf-8")) > 240:
        raise ValueError("쓸 수 없는 파일 이름입니다 (/ \\ : * ? \" < > | 문자, 점으로 시작하는 이름은 안 됨)")
    if name == old_name:
        return row["rel_path"]
    root = _media_roots(conn, cfg, [row["media_id"]]).get(row["media_id"])
    if root is None:
        raise ValueError("매체가 연결되어 있지 않습니다")
    src = (root / row["rel_path"]).resolve()
    new_rel = f"{old_dir}/{name}" if old_dir else name
    dest = (root / new_rel).resolve()
    if not (_inside(root, src) and _inside(root, dest)) or not src.is_file():
        raise ValueError("파일이 없습니다")
    if row["size_bytes"] is not None and src.stat().st_size != row["size_bytes"]:
        raise ValueError("인덱싱 후 파일이 바뀌었습니다 (다시 스캔 필요)")
    if dest.exists() or conn.execute("SELECT 1 FROM photo_files WHERE media_id = ? AND rel_path = ?",
                                     (row["media_id"], new_rel)).fetchone():
        raise ValueError("같은 이름의 파일이 이미 있습니다")
    os.rename(src, dest)

    def record_rename():
        conn.execute("UPDATE photo_files SET rel_path = ?, file_name = ?, changed_at = ? WHERE id = ?",
                     (new_rel, name, now_iso(), file_id))
        record_photo_history(conn, row["photo_id"], "renamed", actor="관리자",
                             detail=f"{row['media']}:{row['rel_path']} → {new_rel}")
        conn.commit()

    with_db_retry(conn, record_rename, immediate=True)
    return new_rel


def move_file(conn, cfg, file_id, new_dir):
    """파일을 같은 매체의 다른 폴더로 옮깁니다 (이름은 그대로). new_dir: 매체 루트 기준 폴더 ("" 이면 최상위).
    폴더가 없으면 만듭니다. 옮긴 뒤 원래 폴더가 비면 지웁니다. 성공하면 새 상대 경로, 실패하면 ValueError(사유)."""
    row = conn.execute(
        """SELECT f.id, f.photo_id, f.media_id, f.rel_path, f.size_bytes, m.name AS media
           FROM photo_files f JOIN media m ON m.id = f.media_id
           WHERE f.id = ? AND f.missing = 0""", (file_id,)).fetchone()
    if row is None:
        raise ValueError("파일을 찾을 수 없습니다")
    parts = [" ".join(p.split()).strip() for p in str(new_dir or "").replace("\\", "/").split("/")]
    parts = [p for p in parts if p]
    for p in parts:
        if p in (".", "..") or p.startswith(".") or _BAD_NAME.search(p) or len(p.encode("utf-8")) > 240:
            raise ValueError(f"쓸 수 없는 폴더 이름입니다: {p} (: * ? \" < > | 문자, 점으로 시작하는 이름은 안 됨)")
    target_dir = "/".join(parts)
    old_dir, _, name = row["rel_path"].rpartition("/")
    if target_dir == old_dir:
        return row["rel_path"]
    root = _media_roots(conn, cfg, [row["media_id"]]).get(row["media_id"])
    if root is None:
        raise ValueError("매체가 연결되어 있지 않습니다")
    src = (root / row["rel_path"]).resolve()
    new_rel = f"{target_dir}/{name}" if target_dir else name
    dest = (root / new_rel).resolve()
    if not (_inside(root, src) and _inside(root, dest)) or not src.is_file():
        raise ValueError("파일이 없습니다")
    if _inside(root / TRASH_DIR, dest):
        raise ValueError("정리함 폴더로는 옮길 수 없습니다 (삭제 버튼을 쓰세요)")
    if row["size_bytes"] is not None and src.stat().st_size != row["size_bytes"]:
        raise ValueError("인덱싱 후 파일이 바뀌었습니다 (다시 스캔 필요)")
    if dest.exists() or conn.execute("SELECT 1 FROM photo_files WHERE media_id = ? AND rel_path = ?",
                                     (row["media_id"], new_rel)).fetchone():
        raise ValueError("옮길 폴더에 같은 이름의 파일이 이미 있습니다")
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dest)

    def record_move_path():
        conn.execute("UPDATE photo_files SET rel_path = ?, changed_at = ? WHERE id = ?",
                     (new_rel, now_iso(), file_id))
        record_photo_history(conn, row["photo_id"], "moved", actor="관리자",
                             detail=f"{row['media']}:{row['rel_path']} → {new_rel}")
        conn.commit()

    with_db_retry(conn, record_move_path, immediate=True)
    if old_dir:
        old = (root / old_dir).resolve()
        try:
            if _inside(root, old) and old != root.resolve() and not any(old.iterdir()):
                old.rmdir()
        except OSError:
            pass
    return new_rel


# ---------------------------------------------------------------- 🏷 원본 파일명 동기화
# 아이폰 앱이 보낸 (내용 SHA-256, 아이폰 원본 파일 이름) 목록으로 서버에 이미 있는 사진 파일 이름을
# 카메라 기본 이름(IMG_1234.JPG)에서 아이폰 원래 이름으로 바꿉니다 (사진을 다시 올리지 않음).

CAMERA_FILENAME_RE = re.compile(r"^IMG_\d+(\.[A-Za-z0-9]+)$", re.IGNORECASE)
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
ORIGINAL_NAME_MAX_BYTES = 240
_sync_names_lock = threading.Lock()


def is_camera_filename(name):
    """IMG_1234.JPG 처럼 카메라 기본 이름뿐인지. IMG_6861_지스타치킨.JPG 처럼 사람이 붙인 말이 더해진 이름은 False."""
    return bool(name) and CAMERA_FILENAME_RE.match(str(name)) is not None


def normalize_original_filename(raw, current_name):
    """아이폰 원본 파일 이름을 파일 이름으로 쓸 수 있는지 확인해 (ok, 정리된 이름) 을 돌려줍니다.
    경로 구분자(/ \\)·상위 경로(..)·점으로 시작하는 이름·금지 문자·제어문자·너무 긴 이름·확장자 불일치는 쓰지 않습니다.
    한글은 NFC 로 맞춥니다 (아이폰이 보내는 분해형 한글도 같은 이름으로 비교)."""
    if raw is None:
        return False, ""
    text = unicodedata.normalize("NFC", " ".join(str(raw).split()))
    if not text or text.startswith(".") or ".." in text or _UNSAFE_FILENAME_RE.search(text):
        return False, ""
    if len(text.encode("utf-8")) > ORIGINAL_NAME_MAX_BYTES:
        return False, ""
    cur_ext = os.path.splitext(str(current_name or ""))[1].lower()
    if not cur_ext or os.path.splitext(text)[1].lower() != cur_ext:
        return False, ""
    if not os.path.splitext(text)[0].strip(". "):
        return False, ""
    return True, text


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _photo_is_flagged(conn, digest):
    """민감·숨김 사진인지 (응답에 경로·이름을 노출하지 않기 위해)."""
    if not _table_exists(conn, "photo_flags"):
        return False
    row = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (digest,)).fetchone()
    return bool(row and ((row[0] or 0) or (row[1] or 0)))


def _row_file_name(row):
    return row["file_name"] or os.path.basename(row["rel_path"])


def sync_original_filenames(conn, items, *, actor="iPhone 앱", dry_run=False):
    """(sha256, 아이폰 원본 파일 이름) 목록으로 카메라 기본 이름(IMG_1234.JPG) 파일을 원래 이름으로 바꿉니다.

    바꾸는 조건(모두 만족해야 함):
      · 서버에 같은 내용(sha256)의 살아 있는 사진 파일(missing=0)이 있음
      · 지금 파일 이름이 카메라 기본 이름뿐 — 장소·내용을 붙인 이름(IMG_6861_지스타치킨.JPG)은 그대로 둠
      · 새 이름이 안전한 파일 이름이고 확장자가 같으며 지금 이름과 다름
      · 같은 폴더에 같은 이름의 파일이 이미 있으면 덮어쓰지 않고 건너뜀
    바꾼 파일은 photo_files.rel_path·file_name, phone_uploads.rel_path·file_name 을 함께 고치고
    photo_history 에 renamed 이벤트(sha256 포함)를 남깁니다.
    돌려줍니다: (summary, details). dry_run=True 이면 파일·DB 는 그대로 두고 결과만 냅니다.
    summary: renamed · skipped_custom · skipped_same · skipped_conflict · skipped_invalid · not_found
    """
    summary = {"renamed": 0, "skipped_custom": 0, "skipped_same": 0, "skipped_conflict": 0,
               "skipped_invalid": 0, "not_found": 0}
    details = []
    items = list(items or [])
    if not items:
        return summary, details
    if not _table_exists(conn, "photos") or not _table_exists(conn, "photo_files"):
        summary["not_found"] = len(items)
        details.extend({"sha256": digest, "result": "not_found"} for digest, _ in items)
        return summary, details
    cfg = load_config()
    with _sync_names_lock:
        for digest, raw_name in items:
            rows = conn.execute(
                """SELECT f.id, f.photo_id, f.media_id, f.rel_path, f.file_name, f.size_bytes, m.name AS media
                   FROM photo_files f JOIN photos p ON p.id = f.photo_id
                   LEFT JOIN media m ON m.id = f.media_id
                   WHERE p.sha256 = ? AND f.missing = 0 ORDER BY f.id""", (digest,)).fetchall()
            if not rows:
                summary["not_found"] += 1
                details.append({"sha256": digest, "result": "not_found"})
                continue
            flagged = _photo_is_flagged(conn, digest)
            camera_rows = [r for r in rows if is_camera_filename(_row_file_name(r))]
            if not camera_rows:
                # 사용자가 붙인 이름(장소·내용) 또는 카메라 이름이 아닌 파일 — 절대 건드리지 않습니다
                summary["skipped_custom"] += 1
                details.append({"sha256": digest, "result": "skipped_custom"})
                continue
            ok, name = normalize_original_filename(raw_name, _row_file_name(camera_rows[0]))
            if not ok:
                summary["skipped_invalid"] += 1
                details.append({"sha256": digest, "result": "skipped_invalid"})
                continue
            if not dry_run:
                def remember_name():
                    conn.execute("UPDATE phone_uploads SET file_name = ? WHERE sha256 = ? AND COALESCE(file_name, '') != ?",
                                 (name, digest, name))
                    conn.commit()
                with_db_retry(conn, remember_name, immediate=True)
            roots = _media_roots(conn, cfg, [r["media_id"] for r in camera_rows])
            renamed_files, conflicts = [], []
            invalid_here = 0
            for r in camera_rows:
                cur = _row_file_name(r)
                if cur == name:
                    continue
                root = roots.get(r["media_id"])
                if root is None:
                    invalid_here += 1
                    continue
                old_dir = folder_of(r["rel_path"])
                new_rel = f"{old_dir}/{name}" if old_dir else name
                src = (root / r["rel_path"]).resolve()
                dest = (root / new_rel).resolve()
                if not (_inside(root, src) and _inside(root, dest)) or not src.is_file():
                    invalid_here += 1
                    continue
                if r["size_bytes"] is not None and src.stat().st_size != r["size_bytes"]:
                    invalid_here += 1
                    continue
                if dest.exists() or dest.is_symlink() or conn.execute(
                        "SELECT 1 FROM photo_files WHERE media_id = ? AND rel_path = ? AND id != ?",
                        (r["media_id"], new_rel, r["id"])).fetchone():
                    conflicts.append(new_rel)   # 절대 덮어쓰지 않습니다
                    continue
                if not dry_run:
                    os.rename(src, dest)
                    old_rel = r["rel_path"]

                    def record(row=r, old_rel=old_rel, new_rel=new_rel):
                        conn.execute("UPDATE photo_files SET rel_path = ?, file_name = ?, changed_at = ? WHERE id = ?",
                                     (new_rel, name, now_iso(), row["id"]))
                        record_photo_history(conn, row["photo_id"], "renamed", actor=actor,
                                             detail=f"{row['media']}:{old_rel} → {new_rel}", sha256=digest)
                        conn.execute("UPDATE phone_uploads SET rel_path = ? WHERE sha256 = ? AND rel_path = ?",
                                     (new_rel, digest, old_rel))
                        conn.commit()

                    try:
                        with_db_retry(conn, record, immediate=True)
                    except Exception:
                        try:   # DB 기록이 실패하면 파일 이름을 되돌립니다
                            os.rename(dest, src)
                        except OSError:
                            pass
                        raise
                renamed_files.append({"from": r["rel_path"], "to": new_rel})
            if renamed_files:
                summary["renamed"] += 1
                item = {"sha256": digest, "result": "renamed"}
                if not flagged:
                    item["files"] = renamed_files
                details.append(item)
            elif conflicts:
                summary["skipped_conflict"] += 1
                item = {"sha256": digest, "result": "skipped_conflict"}
                if not flagged:
                    item["files"] = [{"to": p} for p in conflicts]
                details.append(item)
            elif invalid_here:
                summary["skipped_invalid"] += 1
                details.append({"sha256": digest, "result": "skipped_invalid"})
            else:
                summary["skipped_same"] += 1
                details.append({"sha256": digest, "result": "skipped_same"})
    return summary, details


def ensure_relocations_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS photo_relocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT, media_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
        keep_photo_id INTEGER NOT NULL, keep_sha256 TEXT, drop_photo_id INTEGER, drop_sha256 TEXT,
        from_rel TEXT NOT NULL, to_rel TEXT NOT NULL, deleted_row_json TEXT, moved_at TEXT NOT NULL, undone_at TEXT)""")


def _ext_of(rel):
    return os.path.splitext(rel or "")[1].lower()


def relocate_file(conn, cfg, file_id, target_rel, *, actor=None, batch=None, keep_photo_id=None, keep_sha256=None,
                  drop_photo_id=None, drop_sha256=None, detail=None):
    """3원칙: 화질 좋은 이미지(A)의 파일을 위치로 고른 폴더(B)의 경로로 옮기고 DB(photo_files.rel_path)를 고칩니다.
    B 경로의 옛 파일은 이미 휴지통으로 옮겨져 missing=1 행만 남아 있어야 하며(drop_photo_id), 그 행은 지우고
    내용을 photo_relocations 에 남깁니다 — 정리 묶음을 되돌리면 이 파일을 원래 자리로 돌립니다.
    같은 매체 안 os.rename 만 씁니다. 실패하면 파일·DB 를 원상태로 되돌리고 ValueError/sqlite3.Error 를 올립니다.
    반환: {rel_path, old_rel, deleted_row, relocation_id, already}"""
    ensure_relocations_table(conn)
    row = conn.execute("""SELECT f.id, f.photo_id, f.media_id, f.rel_path, f.file_name, f.extension, f.size_bytes, f.missing,
                               m.name AS media
                        FROM photo_files f JOIN media m ON m.id = f.media_id WHERE f.id = ?""", (file_id,)).fetchone()
    if row is None:
        raise ValueError("파일을 찾을 수 없습니다")
    old_rel = row["rel_path"]
    if old_rel == target_rel:
        return {"rel_path": target_rel, "old_rel": old_rel, "deleted_row": None, "relocation_id": None, "already": True}
    if row["missing"]:
        raise ValueError("이미 정리된 파일입니다")
    root = _media_roots(conn, cfg, [row["media_id"]]).get(row["media_id"])
    if root is None:
        raise ValueError("매체가 연결되어 있지 않습니다")
    src, dest = (root / old_rel).resolve(), (root / target_rel).resolve()
    if not (_inside(root, src) and _inside(root, dest)) or _inside(root / TRASH_DIR, dest):
        raise ValueError("옮길 수 없는 경로입니다")
    conflict = conn.execute(
        """SELECT * FROM photo_files WHERE media_id = ? AND rel_path = ? AND id != ?""",
        (row["media_id"], target_rel, file_id)).fetchone()
    if conflict is not None:
        if not conflict["missing"] or (drop_photo_id is not None and conflict["photo_id"] != drop_photo_id):
            raise ValueError("옮길 위치에 다른 파일이 있습니다")
    # 파일 이동 — 이전 시도가 파일만 옮기고 DB 를 못 마쳤을 수 있어 두 경우 모두 받아 줍니다(재시도 안전)
    moved = False
    if src.is_file():
        if row["size_bytes"] is not None and src.stat().st_size != row["size_bytes"]:
            raise ValueError("인덱싱 후 파일이 바뀌었습니다 (다시 스캔 필요)")
        if dest.exists():
            raise ValueError("옮길 위치에 파일이 이미 있습니다")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dest)
        moved = True
    elif dest.is_file() and not src.exists():
        if row["size_bytes"] is not None and dest.stat().st_size != row["size_bytes"]:
            raise ValueError("옮길 위치의 파일 크기가 다릅니다")
        moved = True
    else:
        raise ValueError("원본 파일이 없습니다")
    deleted = dict(conflict) if conflict is not None else None
    now = now_iso()
    try:
        if conflict is not None:
            conn.execute("DELETE FROM photo_files WHERE id = ?", (conflict["id"],))
        conn.execute(
            """UPDATE photo_files SET rel_path = ?, file_name = ?, extension = ?, missing = 0, changed_at = ?, last_seen_at = ?
               WHERE id = ?""",
            (target_rel, os.path.basename(target_rel), _ext_of(target_rel), now, now, file_id))
        rid = conn.execute(
            """INSERT INTO photo_relocations (batch, media_id, file_id, keep_photo_id, keep_sha256, drop_photo_id, drop_sha256,
                   from_rel, to_rel, deleted_row_json, moved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (batch, row["media_id"], file_id, keep_photo_id or row["photo_id"], keep_sha256, drop_photo_id, drop_sha256,
             old_rel, target_rel, json.dumps(deleted, ensure_ascii=False) if deleted else None, now)).lastrowid
        record_photo_history(conn, keep_photo_id or row["photo_id"], "moved", actor=actor,
                             detail=detail or f"{row['media']}:{old_rel} → {target_rel}", sha256=keep_sha256)
        conn.commit()
    except Exception:
        conn.rollback()
        if moved and dest.exists() and not src.exists():
            try:
                os.rename(dest, src)   # DB 기록이 실패하면 파일을 원래 자리로 되돌립니다
            except OSError:
                pass
        raise
    return {"rel_path": old_rel, "old_rel": old_rel, "deleted_row": deleted, "relocation_id": rid, "already": False}


def undo_relocation(conn, cfg, relocation_id, *, actor=None):
    """photo_relocations 한 건을 되돌립니다 — 남긴 사진 파일을 원래 자리(from_rel)로 돌리고
    옮길 때 지운 위치 사진의 photo_files 행(deleted_row_json)을 되살립니다. 묶음 되돌리기(restore) 전에 부릅니다."""
    ensure_relocations_table(conn)
    row = conn.execute("SELECT * FROM photo_relocations WHERE id = ? AND undone_at IS NULL", (relocation_id,)).fetchone()
    if row is None:
        return False
    root = _media_roots(conn, cfg, [row["media_id"]]).get(row["media_id"])
    if root is None:
        return False
    src, dest = (root / row["to_rel"]).resolve(), (root / row["from_rel"]).resolve()
    if not (_inside(root, src) and _inside(root, dest)):
        return False
    moved = False
    if src.is_file():
        if dest.exists():
            return False            # 원래 자리에 다른 파일이 생겼음
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dest)
        moved = True
    elif not dest.is_file():
        return False
    now = now_iso()
    try:
        def work():
            conn.execute("UPDATE photo_files SET rel_path = ?, file_name = ?, extension = ?, changed_at = ? WHERE id = ?",
                         (row["from_rel"], os.path.basename(row["from_rel"]), _ext_of(row["from_rel"]), now, row["file_id"]))
            if row["deleted_row_json"]:
                deleted = json.loads(row["deleted_row_json"])
                cols = list(deleted)
                conn.execute(f"INSERT OR IGNORE INTO photo_files ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             [deleted[c] for c in cols])
            conn.execute("UPDATE photo_relocations SET undone_at = ? WHERE id = ?", (now, relocation_id))
            record_photo_history(conn, row["keep_photo_id"], "moved", actor=actor or "되돌리기",
                                 detail=f"위치 이동 되돌림: {row['to_rel']} → {row['from_rel']}", sha256=row["keep_sha256"])
            conn.commit()
        with_db_retry(conn, work, immediate=True)
    except Exception:
        if moved and dest.exists() and not src.exists():
            try:
                os.rename(dest, src)
            except OSError:
                pass
        raise
    return True


def _undo_relocations_for_restore(conn, cfg, trash_row):
    """복원할 휴지통 행에 딸린 위치 이동(photo_relocations)을 먼저 되돌립니다."""
    try:
        relocs = [r[0] for r in conn.execute(
            "SELECT id FROM photo_relocations WHERE batch = ? AND drop_photo_id = ? AND undone_at IS NULL ORDER BY id",
            (trash_row["batch"], trash_row["photo_id"]))]
    except sqlite3.Error:
        return 0
    done = 0
    for rid in relocs:
        if undo_relocation(conn, cfg, rid, actor="되돌리기"):
            done += 1
    return done


def restore_batch(conn, cfg, batch):
    """정리 묶음을 원래 위치로 되돌립니다. 원래 위치에 이미 파일이 있으면 건너뜁니다."""
    rows = conn.execute("""SELECT t.*, m.name AS media FROM photo_trash t JOIN media m ON m.id = t.media_id
                           WHERE t.batch = ? AND t.restored_at IS NULL AND t.purged_at IS NULL""", (batch,)).fetchall()
    return _restore_rows(conn, cfg, rows)


def restore_trash_files(conn, cfg, trash_ids):
    """정리함 파일(photo_trash.id)을 골라서 원래 위치로 되돌립니다. 묶음의 나머지 파일은 정리함에 그대로 둡니다."""
    ids = list(trash_ids)
    if not ids:
        return {"restored": 0, "unindexed": 0, "skipped": []}
    rows = conn.execute(f"""SELECT t.*, m.name AS media FROM photo_trash t JOIN media m ON m.id = t.media_id
                            WHERE t.id IN ({','.join('?' * len(ids))})
                              AND t.restored_at IS NULL AND t.purged_at IS NULL""", ids).fetchall()
    return _restore_rows(conn, cfg, rows)


def _restore_rows(conn, cfg, rows):
    """반환: restored(되돌린 수), unindexed(되돌렸지만 사진 기록이 지워져 다음 스캔 뒤에 보이는 수), skipped."""
    roots = _media_roots(conn, cfg, [r["media_id"] for r in rows])
    restored, unindexed, skipped = 0, 0, []
    for r in rows:
        label = f"{r['media']}:{r['rel_path']}"
        root = roots.get(r["media_id"])
        if root is None:
            skipped.append((label, "매체가 연결되어 있지 않음"))
            continue
        _undo_relocations_for_restore(conn, cfg, r)   # 위치 이동을 먼저 되돌려 원래 자리를 비웁니다
        src, dest = resolve_trash_path(cfg, root, r["trash_rel_path"]), (root / r["rel_path"]).resolve()
        dest_ok = _inside(root, dest) or any(_inside(lr, dest) for lr in linked_roots(cfg))
        if src is None or not dest_ok:
            skipped.append((label, "정리함에 파일이 없음"))
            continue
        if dest.exists():
            skipped.append((label, "원래 위치에 이미 파일이 있음"))
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dest)
        except OSError as exc:
            skipped.append((label, f"이동 실패: {exc}"))
            continue
        now = now_iso()

        def record_restore(r=r, now=now):
            conn.execute("UPDATE photo_trash SET restored_at = ? WHERE id = ?", (now, r["id"]))
            revived = conn.execute(
                "UPDATE photo_files SET missing = 0, last_seen_at = ? WHERE media_id = ? AND rel_path = ?",
                (now, r["media_id"], r["rel_path"])).rowcount
            conn.commit()
            return revived

        if not with_db_retry(conn, record_restore, immediate=True):
            unindexed += 1
        restored += 1
    for root, batch in {(roots.get(r["media_id"]), r["batch"]) for r in rows}:
        if root:
            for base in trash_bases(cfg, root):
                _remove_empty_dirs(base / TRASH_DIR / batch)
    return {"restored": restored, "unindexed": unindexed, "skipped": skipped}


def _remove_empty_dirs(top):
    if not top.is_dir():
        return
    for dirpath, _, _ in sorted(os.walk(top), key=lambda x: -len(x[0])):
        try:
            os.rmdir(dirpath)  # 비어 있을 때만 지워짐
        except OSError:
            pass


def folder_of(rel_path):
    return rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""


def shuffle_key(photo_id, seed):
    """seed 마다 다른 순서를 만드는 32비트 섞기 값 (같은 seed 면 항상 같은 순서라 '더 보기'가 이어짐)."""
    x = (int(photo_id) * 0x9E3779B1 + int(seed)) & 0xFFFFFFFF
    x ^= x >> 16
    x = (x * 0x85EBCA6B) & 0xFFFFFFFF
    x ^= x >> 13
    x = (x * 0xC2B2AE35) & 0xFFFFFFFF
    return x ^ (x >> 16)


def folder_overlaps(conn, allowed_ids=None, limit=50):
    """같은 사진(SHA-256)을 함께 가진 폴더 쌍을 공유 사진 수가 많은 순으로.
    같은 매체 안만 셉니다 (다른 매체 사본은 백업). a == b 면 한 폴더 안에 사본이 있는 경우."""
    rows = conn.execute("""SELECT f.photo_id, f.media_id, m.name, f.rel_path FROM photo_files f
                           JOIN media m ON m.id = f.media_id WHERE f.missing = 0""").fetchall()
    counts = defaultdict(int)
    by_photo = defaultdict(list)
    names = {}
    for r in rows:
        if allowed_ids is not None and r["photo_id"] not in allowed_ids:
            continue
        d = folder_of(r["rel_path"])
        counts[(r["media_id"], d)] += 1
        by_photo[(r["photo_id"], r["media_id"])].append(d)
        names[r["media_id"]] = r["name"]
    pairs = defaultdict(int)
    for (pid, mid), dirs in by_photo.items():
        if len(dirs) < 2:
            continue
        uniq = sorted(set(dirs))
        for d in uniq:
            if dirs.count(d) > 1:
                pairs[(mid, d, d)] += dirs.count(d) - 1
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                pairs[(mid, uniq[i], uniq[j])] += 1
    out = [{"media_id": mid, "media": names[mid], "a": a, "b": b, "shared": n,
            "a_count": counts[(mid, a)], "b_count": counts[(mid, b)]}
           for (mid, a, b), n in pairs.items()]
    out.sort(key=lambda x: (-x["shared"], x["a"], x["b"]))
    return out[:limit]


# ---------------------------------------------------------------- 비파괴 편집(크롭 · 강조 박스)
# 원본 파일과 sha256 은 절대 바꾸지 않고, photo_flags 에 정규화 좌표(0~1)만 저장합니다.
#  - crop_json: 회전 적용 후 '전체' 이미지 기준 {x,y,w,h}
#  - highlights_json: 크롭까지 적용한 '보여 주는' 이미지 기준 사각형 배열 (최대 20개)
EDIT_MIN_CROP = 0.02          # 크롭 최소 크기 (가로·세로 각각 2%)
EDIT_MIN_HIGHLIGHT = 0.005    # 강조 박스 최소 크기 (0.5%)
EDIT_MAX_HIGHLIGHTS = 20
EDIT_LABEL_MAX = 80
EDIT_COLORS = ("#ef4444", "#facc15", "#22c55e", "#3b82f6")   # 빨강 · 노랑 · 초록 · 파랑


def _finite_float(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def parse_crop(raw):
    """crop_json(문자열/객체)을 정규화 dict 로 돌려줍니다. 잘못된 값이면 None.
    x,y 는 0~1 로 클램핑, w,h 는 최소 EDIT_MIN_CROP 이상으로 클램핑하며 이미지 밖으로 나가지 않게 맞춥니다."""
    if not raw:
        return None
    try:
        d = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    vals = [_finite_float(d.get(k)) for k in ("x", "y", "w", "h")]
    if any(v is None for v in vals):
        return None
    x, y, w, h = vals
    if w <= 0 or h <= 0:
        return None
    w = min(max(w, EDIT_MIN_CROP), 1.0)
    h = min(max(h, EDIT_MIN_CROP), 1.0)
    x = min(max(x, 0.0), 1.0 - w)
    y = min(max(y, 0.0), 1.0 - h)
    return {"x": round(x, 6), "y": round(y, 6), "w": round(w, 6), "h": round(h, 6)}


def parse_highlights(raw):
    """highlights_json(문자열/리스트)을 정규화 목록으로 돌려줍니다. 잘못된 항목은 건너뛰고 최대 EDIT_MAX_HIGHLIGHTS 개."""
    if not raw:
        return []
    try:
        arr = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for i, b in enumerate(arr[:EDIT_MAX_HIGHLIGHTS]):
        if not isinstance(b, dict):
            continue
        vals = [_finite_float(b.get(k)) for k in ("x", "y", "w", "h")]
        if any(v is None for v in vals):
            continue
        x, y, w, h = vals
        if w <= 0 or h <= 0:
            continue
        w = min(max(w, EDIT_MIN_HIGHLIGHT), 1.0)
        h = min(max(h, EDIT_MIN_HIGHLIGHT), 1.0)
        x = min(max(x, 0.0), 1.0 - w)
        y = min(max(y, 0.0), 1.0 - h)
        color = str(b.get("color") or EDIT_COLORS[0]).strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            color = EDIT_COLORS[0]
        label = b.get("label") if isinstance(b.get("label"), str) else ""
        bid = b.get("id")
        bid = str(bid).strip()[:64] if bid is not None and str(bid).strip() else f"hl-{i + 1}"
        out.append({"id": bid, "x": round(x, 6), "y": round(y, 6), "w": round(w, 6), "h": round(h, 6),
                    "color": color, "label": label.strip()[:EDIT_LABEL_MAX]})
    return out


def edit_signature(crop=None, highlights=None):
    """썸네일 캐시 파일 이름에 붙일 짧은 편집 서명. 크롭·강조가 모두 없으면 '' (기존 캐시 파일 이름 유지)."""
    c = parse_crop(crop)
    hl = parse_highlights(highlights)
    if not c and not hl:
        return ""
    a = json.dumps(c, sort_keys=True, separators=(",", ":")) if c else ""
    b = json.dumps(hl, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if hl else ""
    return hashlib.sha256((a + "|" + b).encode("utf-8")).hexdigest()[:10]


def _hex_rgb(color):
    try:
        c = str(color).strip().lower()
        if re.fullmatch(r"#[0-9a-f]{6}", c):
            return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    except (ValueError, TypeError):
        pass
    return 239, 68, 68


_HIGHLIGHT_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.otf",
)


def _highlight_font(size):
    """한글 메모를 그릴 수 있는 글꼴 (없으면 None → 라벨 없이 박스만 그립니다)."""
    from PIL import ImageFont
    for path in _HIGHLIGHT_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return None


def _apply_crop(img, crop=None):
    crop = parse_crop(crop)
    if not crop:
        return img
    W, H = img.size
    left = int(round(crop["x"] * W))
    top = int(round(crop["y"] * H))
    right = int(round((crop["x"] + crop["w"]) * W))
    bottom = int(round((crop["y"] + crop["h"]) * H))
    left = max(0, min(W - 1, left))
    top = max(0, min(H - 1, top))
    right = max(left + 1, min(W, right))
    bottom = max(top + 1, min(H, bottom))
    return img.crop((left, top, right, bottom))


def _draw_highlights(img, highlights=None):
    highlights = parse_highlights(highlights)
    if not highlights:
        return img
    from PIL import ImageDraw
    W, H = img.size
    draw = ImageDraw.Draw(img)
    lw = max(2, int(round(min(W, H) * 0.006)))
    font_size = max(11, int(round(min(W, H) * 0.035)))
    font = None
    for b in highlights:
        rgb = _hex_rgb(b.get("color"))
        x0 = max(0, min(W - 1, int(round(b["x"] * W))))
        y0 = max(0, min(H - 1, int(round(b["y"] * H))))
        x1 = max(x0 + 1, min(W - 1, int(round((b["x"] + b["w"]) * W)) - 1))
        y1 = max(y0 + 1, min(H - 1, int(round((b["y"] + b["h"]) * H)) - 1))
        draw.rectangle([x0, y0, x1, y1], outline=rgb, width=lw)
        label = (b.get("label") or "").strip()
        if not label:
            continue
        if font is None:
            font = _highlight_font(font_size)
        if font is None:
            continue
        try:
            while len(label) > 1:
                tb = draw.textbbox((0, 0), label, font=font)
                if tb[2] - tb[0] <= max(40, int(W * 0.6)):
                    break
                label = label[:-1]
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            pad = max(2, lw)
            bx = max(0, min(W - tw - 2 * pad, x0))
            by = y0 - th - 2 * pad
            if by < 0:
                by = min(max(0, H - th - 2 * pad), y0 + lw)
            lum = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
            txt = (0, 0, 0) if lum > 150 else (255, 255, 255)
            draw.rectangle([bx, by, bx + tw + 2 * pad, by + th + 2 * pad], fill=rgb)
            draw.text((bx + pad - tb[0], by + pad - tb[1]), label, font=font, fill=txt)
        except Exception:
            pass   # 글꼴·그리기 문제로 본체 미리보기를 깨뜨리지 않습니다
    return img


def apply_thumbnail_edits(img, crop=None, highlights=None):
    """이미 만들어진 미리보기(PIL Image)에 크롭·강조를 적용합니다 (원본이 연결 안 됐을 때의 폴백용)."""
    img = _apply_crop(img, crop)
    img = _draw_highlights(img, highlights)
    return img


# ---------------------------------------------------------------- 미리보기(썸네일)

def thumb_path(sha256, size_key, rotation=0, sig=""):
    """썸네일 캐시 경로. 편집 서명(sig)이 없으면 예전과 똑같은 파일 이름을 그대로 씁니다.
    (crop=null·highlights=null 인 기존 사진은 수만 장의 캐시를 다시 만들지 않게 하기 위함입니다)"""
    rotation = (rotation or 0) % 360
    name = f"{sha256}"
    if rotation:
        name += f"_r{rotation}"
    if sig:
        name += f"_c{sig}"
    return THUMB_DIR / size_key / f"{name}.jpg"


# 썸네일 폴백용 잠금 — LOAD_TRUNCATED_IMAGES 는 프로세스 전역 설정이라 켜고 끄는 동안 다른 스레드가
# 꼬이지 않게 직렬화합니다.
_TRUNCATED_FLAG_LOCK = threading.RLock()


@contextlib.contextmanager
def allow_truncated_images():
    """Pillow 의 ImageFile.LOAD_TRUNCATED_IMAGES 를 잠깐 True 로 켰다가 끝나면 원래 값으로 되돌립니다.
    잘린 이미지(전송이 끊겨 끝부분이 없는 파일)의 썸네일을 만들 때만 씁니다 — 분석·AI 준비 경로는 기본값(False) 그대로."""
    try:
        from PIL import ImageFile
    except ImportError:   # pragma: no cover
        yield
        return
    with _TRUNCATED_FLAG_LOCK:
        prev = ImageFile.LOAD_TRUNCATED_IMAGES
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            yield
        finally:
            ImageFile.LOAD_TRUNCATED_IMAGES = prev


def _is_truncated_error(exc):
    """잘린 이미지를 기본 설정(LOAD_TRUNCATED_IMAGES=False)으로 열다 낸 오류인지."""
    return isinstance(exc, (OSError, SyntaxError)) and "truncated" in str(exc).lower()


def make_thumbnail(src, dest, size_key, rotation=0, crop=None, highlights=None):
    """원본에서 미리보기 JPEG 를 만들어 dest 에 저장 (EXIF 방향 + 보기 회전 + 비파괴 크롭·강조 반영).
    원본 파일은 읽기만 하며 동시에 만들어도 안전하게 임시 파일 후 교체합니다.
    잘린 이미지(image file is truncated)는 이 썸네일을 만드는 동안만 Pillow 의 잘린 이미지 허용을
    잠깐 켜서 보이는 부분만 복구해 저장합니다 (photos.error·파일손상 태그는 그대로 유지)."""
    try:
        return _make_thumbnail(src, dest, size_key, rotation, crop, highlights)
    except (OSError, SyntaxError) as exc:
        if not _is_truncated_error(exc):
            raise
        with allow_truncated_images():
            return _make_thumbnail(src, dest, size_key, rotation, crop, highlights)


def _make_thumbnail(src, dest, size_key, rotation=0, crop=None, highlights=None):
    """make_thumbnail 본체 — 기본 설정(LOAD_TRUNCATED_IMAGES=False)으로 한 번 시도합니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    target = THUMB_SIZES[size_key]
    if Path(src).suffix.lower() in VIDEO_EXTENSIONS:
        opened = video_frame(src, target)
    else:
        opened = open_image_for_read(src)
    with opened as img:
        img.draft("RGB", (target, target))  # JPEG 은 축소 디코딩
        is_psd = str(getattr(img, "format", "") or "").upper() == "PSD"
        if is_psd and img.mode != "RGB":
            # .psd 합성 이미지(CMYK·LAB·팔레트 등)는 RGB 로 바꿔야 회전·축소·저장이 안전합니다
            img = img.convert("RGB")
        img = ImageOps.exif_transpose(img)
        if img.mode in ("CMYK", "LAB"):
            img = img.convert("RGB")
        if rotation:
            img = img.rotate(-rotation, expand=True)  # rotate()는 반시계 방향
        img = _apply_crop(img, crop)
        img.thumbnail((target, target))
        img = img.convert("RGB")
        img = _draw_highlights(img, highlights)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        img.save(tmp, "JPEG", quality=THUMB_QUALITY[size_key])
    os.replace(tmp, dest)
    return dest


THUMB_JOB_ABORTED = "__disk_detaching__"


def _thumb_job(args):
    src, dest, size_key, rotation, crop, highlights = args
    if disk_detach.active():   # 💾 디스크 분리 준비 중 — 새 썸네일을 만들지 않습니다
        return THUMB_JOB_ABORTED
    try:
        os.nice(5)
    except (AttributeError, OSError):
        pass
    try:
        make_thumbnail(src, dest, size_key, rotation, crop, highlights)
        return None
    except Exception as exc:
        return f"{src}: {type(exc).__name__}: {exc}"


def cmd_thumbs(conn, cfg, workers=3, limit=0, quiet=False):
    """미리보기(작은 썸네일)가 없는 사진을 미리 만들어 둡니다. 대시보드에서 처음 볼 때 기다리지 않게."""
    from concurrent.futures import ProcessPoolExecutor
    if disk_detach.active():
        if not quiet:
            print("[i] 디스크 분리 준비 중이라 미리보기 만들기를 건너뜁니다.", flush=True)
        return 0
    roots = _connected_roots(cfg)
    rows = conn.execute(
        """SELECT p.id, p.sha256, COALESCE(fl.rotation, 0) AS rotation, fl.crop_json, fl.highlights_json FROM photos p
           LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
           WHERE p.error IS NULL AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
           ORDER BY p.taken_at DESC""").fetchall()
    jobs, no_source = [], 0
    for r in rows:
        crop = parse_crop(r["crop_json"])
        highlights = parse_highlights(r["highlights_json"])
        sig = edit_signature(crop, highlights)
        dest = thumb_path(r["sha256"], "s", r["rotation"], sig)
        if dest.exists():
            continue
        src = _find_source(conn, roots, r["id"])
        if src is None:
            no_source += 1
            continue
        jobs.append((str(src), str(dest), "s", r["rotation"], crop, highlights))
        if limit and len(jobs) >= limit:
            break
    if not jobs:
        if not quiet:
            print("[i] 만들 미리보기가 없습니다.")
        return 0
    print(f"[*] 미리보기 {len(jobs)}장 만들기 (작업자 {workers}개, 매체 없음 {no_source})", flush=True)
    t0 = time.time()
    done = failed = aborted = 0
    ex = ProcessPoolExecutor(max_workers=max(1, workers))
    try:
        for n, err in enumerate(ex.map(_thumb_job, jobs, chunksize=16), 1):
            if err == THUMB_JOB_ABORTED:
                aborted = 1
                # 아직 시작하지 않은 썸네일 작업은 취소해 빨리 멈춥니다
                ex.shutdown(wait=False, cancel_futures=True)
                break
            if err:
                failed += 1
                if failed <= 20:
                    print(f"[!] {err}")
            else:
                done += 1
            if n % 1000 == 0:
                print(f"[*] {n}/{len(jobs)} ({n / max(time.time() - t0, 1e-6):.1f}/초)", flush=True)
    finally:
        ex.shutdown(wait=True)
    if aborted:
        print(f"[i] 디스크 분리 준비 중이라 미리보기 만들기를 중단했습니다 ({done}장 만듦)", flush=True)
        return done
    print(f"[+] 미리보기 완료 ({time.time() - t0:.0f}초): {done}장, 실패 {failed}")
    return done


# ---------------------------------------------------------------- 동영상 호환 변환 (HEVC·AVI 등 → H.264 MP4)

def needs_compat(fmt, codec):
    """브라우저 대부분이 그대로 재생하는 것은 MP4/MOV/M4V 의 H.264 와 WebM. 나머지(HEVC, AVI, WMV, MPG ...)는 변환본을 씁니다."""
    fmt = (fmt or "").upper()
    if fmt == "WEBM":
        return False
    return not (fmt in ("MP4", "MOV", "M4V") and codec == "h264")


def compat_path(sha256):
    return VIDEO_COMPAT_DIR / f"{sha256}.mp4"


class TranscodeStopped(Exception):
    """should_stop 이 True 를 돌려줘 변환을 그만둠 (만들던 파일은 지움)."""


COMPAT_AV_SYNC_EPSILON = 0.001   # 이보다 작은 스트림 시작 시각 차이는 무시 (컨테이너 반올림 수준)


def _compat_av_offset(src):
    """입력 비디오 첫 스트림(v:0)과 첫 오디오 스트림(a:0)의 시작 시각 차이(초) = video_start - audio_start.

    양수면 오디오가 먼저 시작한 것(오디오 머리를 그만큼 잘라야 비디오 첫 프레임과 싱크가 맞음),
    음수면 오디오가 늦게 시작한 것(그만큼 지연해야 함). 오디오가 없거나 잴 수 없으면 0.0.
    """
    info = ffprobe(str(src))
    if not info:
        return 0.0
    video = audio = None
    for s in info.get("streams") or []:
        if s.get("codec_type") == "video" and video is None:
            video = s
        elif s.get("codec_type") == "audio" and audio is None:
            audio = s
    if video is None or audio is None:
        return 0.0
    try:
        offset = float(video.get("start_time")) - float(audio.get("start_time"))
    except (TypeError, ValueError):
        return 0.0
    return offset if math.isfinite(offset) else 0.0


def _compat_audio_filter(audio_offset):
    """호환 변환의 -af 필터 문자열 (audio_offset = video_start - audio_start).

    오디오가 비디오보다 먼저 시작하면(양수) 그만큼 오디오 머리를 atrim 으로 잘라 비디오 첫 프레임에 맞춥니다.
    atrim=start 는 필터에 들어오는 PTS 기준이고, 넣은 값이 실제로 잘리려면 먼저 asetpts=PTS-STARTPTS 로
    스트림 첫 시점을 0으로 다시 매긴 뒤 그 차이만큼 잘라야 합니다 (원본 PTS 기준 값이면 아무것도 안 잘림).
    자르고 나면 남은 오디오의 첫 PTS 가 0 이 아니므로 뒤에 asetpts=PTS-STARTPTS 를 한 번 더 붙입니다
    (없으면 출력에 빈 edit(elst)와 start_time>0 이 생깁니다).
    반대로 오디오가 늦게 시작하면(음수) adelay 로 앞에 무음을 넣어 비디오에 맞추고,
    차이가 거의 없으면 기존처럼 asetpts 만 합니다.
    """
    if audio_offset > COMPAT_AV_SYNC_EPSILON:
        return f"asetpts=PTS-STARTPTS,atrim=start={audio_offset:.6f},asetpts=PTS-STARTPTS"
    if audio_offset < -COMPAT_AV_SYNC_EPSILON:
        return f"asetpts=PTS-STARTPTS,adelay={int(round(-audio_offset * 1000))}:all=1"
    return "asetpts=PTS-STARTPTS"


def _compat_ffmpeg_cmd(src, dst, audio_offset=None):
    """브라우저 호환 H.264/AAC MP4 변환 명령 (인자 리스트만).

    시작 타임스탬프를 0으로 정규화합니다(setpts/asetpts). 아이폰에서 자른 영상처럼 스트림마다 시작 시각이
    밀린 입력(예: 비디오 1.466초·AAC 1.280초)을 그대로 변환하면 출력 MP4 에 빈 edit(elst)가 생기고
    start_time>0 이 되어 브라우저가 첫 프레임까지 기다리거나 재생 중 길이가 바뀌는 문제가 있었습니다.
    여기에 더해 스트림별 0 정규화만 하면 먼저 시작한 오디오가 그 차이(0.17~0.19초)만큼 늦게 들리므로,
    입력의 스트림 시작 시각 차이를 재서(_compat_av_offset) 오디오 머리를 잘라(또는 지연해) 싱크를 맞춥니다.
    setpts 는 기존 스케일 필터 앞에 붙이고, 오디오가 없는 영상도 있으므로 -af 는 -map 0:a:0? 와 함께 둡니다
    (출력 오디오 스트림이 없으면 ffmpeg 가 이 옵션을 그냥 무시합니다).
    audio_offset 을 직접 넘기면 ffprobe 없이 그 값으로 명령을 만듭니다 (테스트용).
    """
    if audio_offset is None:
        audio_offset = _compat_av_offset(src)
    scale = "scale='if(gt(iw,ih),min(1280,iw),-2)':'if(gt(iw,ih),-2,min(1280,ih))',format=yuv420p"
    return ["nice", "-n", "10", "ffmpeg", "-v", "error", "-nostats", "-progress", "pipe:1", "-y", "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?", "-vf", f"setpts=PTS-STARTPTS,{scale}",
            "-af", _compat_audio_filter(audio_offset),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-movflags", "+faststart", str(dst)]


def transcode_compat(src, dest, duration=None, progress=None, should_stop=None):
    """긴 변 1280px H.264(CRF 23)·AAC MP4 로 변환. 라즈베리파이 5에서 1080p 기준 실제 길이의 약 0.75배 시간.
    progress(0~1) 콜백. 임시 파일에 쓰고 끝나면 교체하므로 중간에 멈춰도 반쪽 파일이 남지 않습니다."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4")
    cmd = _compat_ffmpeg_cmd(src, tmp)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    # 손상된 동영상은 오류 메시지가 파이프 크기(64KB)를 넘게 나옵니다. 변환이 끝난 뒤에 읽으면 ffmpeg 가 쓰다가 막혀
    # 영원히 끝나지 않으므로, 나오는 대로 따로 읽고 마지막 몇 줄만 남깁니다.
    errors = deque(maxlen=20)
    reader = threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)
    reader.start()
    try:
        for line in proc.stdout:   # -progress 가 0.5초마다 줄을 냅니다
            if should_stop and should_stop():
                raise TranscodeStopped()
            if progress and duration and line.startswith("out_time_us="):
                try:
                    progress(min(0.99, int(line.split("=", 1)[1]) / 1e6 / duration))
                except ValueError:
                    pass
        code = proc.wait()
        reader.join(timeout=5)
        if code != 0 or not tmp.exists():
            raise RuntimeError("".join(errors).strip()[-300:] or "ffmpeg 실패")
        os.replace(tmp, dest)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        tmp.unlink(missing_ok=True)
    if progress:
        progress(1.0)
    prune_compat_cache()
    return dest


def prune_compat_cache(max_bytes=VIDEO_COMPAT_MAX_BYTES):
    """변환본 캐시가 상한을 넘으면 가장 오래 안 본(접근 시각) 파일부터 지웁니다."""
    if not VIDEO_COMPAT_DIR.is_dir():
        return
    for f in VIDEO_COMPAT_DIR.glob("*.tmp.mp4"):  # 중간에 멈춘 변환의 찌꺼기 (2시간 지난 것)
        try:
            if time.time() - f.stat().st_mtime > 7200:
                f.unlink()
        except OSError:
            pass
    files = [(f.stat(), f) for f in VIDEO_COMPAT_DIR.glob("*.mp4") if not f.name.endswith(".tmp.mp4")]
    total = sum(st.st_size for st, _ in files)
    for st, f in sorted(files, key=lambda x: max(x[0].st_atime, x[0].st_mtime)):
        if total <= max_bytes:
            break
        f.unlink(missing_ok=True)
        total -= st.st_size


def _transcode_candidates(conn):
    """브라우저 호환 변환이 필요한 동영상 전체 (변환본 유무와 무관, 짧은 것부터).

    transcode_todo 와 transcode_progress 가 같은 대상 조건을 쓰도록 한 곳에 모읍니다."""
    rows = conn.execute(
        """SELECT p.id, p.sha256, p.format, p.video_codec, p.duration FROM photos p
           WHERE p.media_type = 'video' AND p.error IS NULL
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
           ORDER BY p.duration""").fetchall()
    return [r for r in rows if needs_compat(r["format"], r["video_codec"])]


def transcode_todo(conn):
    """변환본이 필요한데 아직 없는 동영상 (짧은 것부터)."""
    return [r for r in _transcode_candidates(conn) if not compat_path(r["sha256"]).exists()]


def transcode_progress(conn):
    """동영상 H.264 변환 전체 진행률용 숫자 (Reel 팝업의 '전체 진행').

    - eligible_total: 변환이 필요한 전체 동영상 (transcode_todo 와 같은 대상 조건, 변환본 유무 무관)
    - remaining: 아직 변환본이 없는 남은 동영상 수 (len(transcode_todo(conn)) 와 같음)
    - done_total: 변환본이 이미 있는 동영상 수 (eligible_total - remaining, 0 이상)
    - overall_pct: 0~100 진행률 (소수점 첫째 자리, 대상 0개면 0.0)

    동영상이 많으면 변환본 파일 존재 확인이 많으므로 부르는 쪽(office)에서 짧게 캐시해 씁니다.
    """
    eligible_total = len(_transcode_candidates(conn))
    remaining = len(transcode_todo(conn))
    done_total = max(0, eligible_total - remaining)
    overall_pct = round(done_total * 100.0 / eligible_total, 1) if eligible_total > 0 else 0.0
    return {"done_total": done_total, "eligible_total": eligible_total,
            "remaining": remaining, "overall_pct": overall_pct}


def start_transcode_background():
    """동영상 변환을 스캔과 별개의 백그라운드 작업으로 띄웁니다. 이미 실행 중이면 띄우지 않습니다.

    systemd 사용자 서비스로 띄워, 스캔 서비스(oneshot)가 끝날 때 함께 종료되지 않게 합니다.
    systemd 를 못 쓰면 분리된 프로세스로 띄웁니다. 반환: "systemd" | "process" | None(이미 실행 중)"""
    if transcode_job() is not None:
        return None
    return run_background(TRANSCODE_UNIT, TRANSCODE_LOG, [sys.executable, "-u", str(Path(__file__).resolve()), "transcode"])


def run_background(unit, log_path, command):
    """명령을 부른 쪽(스캔·대시보드)이 끝나거나 재시작해도 계속 도는 백그라운드 작업으로 띄웁니다.
    systemd 를 못 쓰면 분리된 프로세스로 띄웁니다. 반환: "systemd" | "process" | None(같은 작업이 이미 실행 중)"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            ["systemd-run", "--user", "--no-block", "--collect", f"--unit={unit}",
             "--property=Nice=10", "--property=IOSchedulingClass=idle",
             f"--property=StandardOutput=append:{log_path}", f"--property=StandardError=append:{log_path}",
             f"--working-directory={PROJECT_ROOT}", *command],
            capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return "systemd"
        if "already" in (r.stderr or "") or "exists" in (r.stderr or ""):
            return None
    except (OSError, subprocess.SubprocessError):
        pass
    with open(log_path, "a") as log:
        subprocess.Popen(command, cwd=str(PROJECT_ROOT), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    return "process"


def _duration_text(seconds):
    """동영상 길이를 상태 줄에 짧게 적습니다 (0:42, 1분 12초). 모르면 빈 문자열."""
    if not seconds or seconds <= 0:
        return ""
    sec = int(round(seconds))
    if sec < 60:
        return f"0:{sec:02d}"
    return f"{sec // 60}분 {sec % 60}초"


def cmd_transcode(conn, cfg, limit=0, quiet=False):
    """브라우저가 바로 못 여는 동영상(HEVC·AVI 등)의 H.264 변환본을 미리 만듭니다 (짧은 것부터, 한 번에 하나)."""
    if staff_hold.held("reel"):
        print("[i] Reel 이 쉬는 중이라 변환하지 않습니다 (사무실에서 부르면 다시 시작)", flush=True)
        return 0
    if disk_detach.active():
        print("[i] 디스크 분리 준비 중이라 동영상 변환을 건너뜁니다", flush=True)
        return 0
    roots = _connected_roots(cfg)
    todo = transcode_todo(conn)
    if limit:
        todo = todo[:limit]
    if not todo:
        if not quiet:
            print("[i] 변환할 동영상이 없습니다.")
        return 0
    total_sec = sum(r["duration"] or 0 for r in todo)
    print(f"[*] 동영상 {len(todo)}개 H.264 변환 (합계 {total_sec / 60:.0f}분 분량)", flush=True)
    t0 = time.time()
    done = failed = 0
    for n, r in enumerate(todo, 1):
        src = _find_source(conn, roots, r["id"])
        if src is None:
            continue
        dur = _duration_text(r["duration"])
        print(f"[*] [{n}/{len(todo)}] 변환 중: {src.name}" + (f" ({dur})" if dur else ""), flush=True)
        t_one = time.time()
        try:
            transcode_compat(src, compat_path(r["sha256"]), r["duration"],
                             should_stop=lambda: staff_hold.held("reel") or disk_detach.active())
            done += 1
            print(f"[+] [{n}/{len(todo)}] 완료: {src.name} ({time.time() - t_one:.1f}초)", flush=True)
        except TranscodeStopped:
            print("[i] 사무실에서 쉬게 해서 멈춥니다. 남은 동영상은 다음에 이어서 합니다", flush=True)
            break
        except Exception as exc:
            failed += 1
            print(f"[!] {src}: {exc}", flush=True)
        if n % 20 == 0:
            print(f"[*] {n}/{len(todo)} ({time.time() - t0:.0f}초)", flush=True)
    print(f"[+] 동영상 변환 완료 ({time.time() - t0:.0f}초): {done}개, 실패 {failed}")
    return done


def cmd_trash(conn):
    rows = conn.execute(
        """SELECT batch, reason, COUNT(*) AS n, SUM(size_bytes) AS bytes, MIN(moved_at) AS at,
                  SUM(restored_at IS NOT NULL) AS restored, SUM(purged_at IS NOT NULL) AS purged
           FROM photo_trash GROUP BY batch ORDER BY batch DESC LIMIT 50""").fetchall()
    if not rows:
        print("[i] 정리한 사진이 없습니다.")
    for r in rows:
        print(f"- {r['batch']}: {r['n']}개 {(r['bytes'] or 0) / 1e6:.1f}MB (되돌림 {r['restored']}, 완전 삭제 {r['purged']})")


# 정리함 파일(t)과 그 사진 기록(p, 없을 수 있음)에 대한 판정. LEFT JOIN photos p ON p.sha256 = t.sha256 와 함께 씁니다
# 사본: 같은 내용(sha256)의 파일이 사진 목록에 살아 있음 (그중 한 경로, 없으면 NULL)
TRASH_COPY_SQL = "(SELECT cf.rel_path FROM photo_files cf WHERE cf.photo_id = p.id AND cf.missing = 0 ORDER BY cf.id LIMIT 1)"
# 유사: 살아 있는 비슷한 사진의 id (없으면 NULL). 정리할 때 대신 남긴 사진이 먼저이고, 없으면 pHash 거리가 TRASH_SIMILAR_MAX_DISTANCE 이하인 가장 가까운 사진.
# GIF 로 묶은 파일의 kept_photo_id 는 새로 만든 GIF 라서 비슷한 사진으로 치지 않습니다
TRASH_SIMILAR_SQL = f"""COALESCE(
    (SELECT k.id FROM photos k WHERE t.reason != 'gif' AND k.id = t.kept_photo_id AND k.sha256 != t.sha256
        AND EXISTS (SELECT 1 FROM photo_files kf WHERE kf.photo_id = k.id AND kf.missing = 0)),
    (SELECT s.o FROM (SELECT b AS o, distance FROM photo_similar_pairs WHERE a = p.id
                      UNION ALL SELECT a, distance FROM photo_similar_pairs WHERE b = p.id) s
        WHERE s.distance <= {TRASH_SIMILAR_MAX_DISTANCE} AND EXISTS (SELECT 1 FROM photo_files sf WHERE sf.photo_id = s.o AND sf.missing = 0)
        ORDER BY s.distance, s.o LIMIT 1))"""


def trash_purge_plan(conn, cfg, days=0, ids=None):
    """정리함 파일을 완전히 지우면 어떻게 되는지. 아무것도 바꾸지 않습니다.
    ids 를 주면 그 파일만, 아니면 정리한 지 days 일이 지난 파일(0 이면 전부)이 대상입니다.

    count·bytes 는 연결된 매체에서 지울 파일, disconnected 는 매체가 빠져 건너뛸 파일,
    no_copy 는 같은 내용(sha256)의 사본이 사진 목록에 없는 파일, unique 는 그중 비슷한 사진도 찾지 못한 파일 수입니다.
    cutoff·max_id 를 purge_trash 에 그대로 주면 확인한 뒤에 새로 버린 파일은 지우지 않습니다."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    if ids is None:
        where, params = "t.moved_at <= ?", [cutoff]
    else:
        where, params = f"t.id IN ({','.join('?' * len(ids))})", list(ids)
    rows = conn.execute(
        f"""SELECT t.id, t.media_id, t.size_bytes, {TRASH_COPY_SQL} IS NULL AS no_copy, {TRASH_SIMILAR_SQL} IS NULL AS no_similar
            FROM photo_trash t LEFT JOIN photos p ON p.sha256 = t.sha256
            WHERE t.restored_at IS NULL AND t.purged_at IS NULL AND {where}""", params).fetchall()
    roots = _media_roots(conn, cfg, [r["media_id"] for r in rows])
    ready = [r for r in rows if roots.get(r["media_id"]) is not None]
    return {"count": len(ready), "bytes": sum(r["size_bytes"] or 0 for r in ready),
            "no_copy": sum(r["no_copy"] for r in ready),
            "unique": sum(r["no_copy"] and r["no_similar"] for r in ready),
            "disconnected": len(rows) - len(ready),
            "cutoff": cutoff, "max_id": max((r["id"] for r in rows), default=0)}


def purge_trash(conn, cfg, cutoff=None, max_id=None, ids=None, chunk=100):
    """정리함 파일을 완전히 지웁니다 (되돌릴 수 없음). ids 를 주면 그 파일만, 아니면 cutoff 까지 버린 파일(id <= max_id).

    정리함 기록은 purged_at 을 적어 남기므로 지운 사진의 재업로드 차단은 이어집니다. 연결 안 된 매체의 파일과
    지우지 못한 파일은 정리함에 그대로 둡니다. 반환: {"purged", "bytes", "disconnected", "failed": [(경로, 사유)]}"""
    active = "restored_at IS NULL AND purged_at IS NULL"
    if ids is None:
        where, params = "moved_at <= ? AND id <= ?", [cutoff, max_id]
    else:
        where, params = f"id IN ({','.join('?' * len(ids))})", list(ids)
    rows = conn.execute(f"SELECT id, media_id, batch FROM photo_trash WHERE {active} AND {where} ORDER BY id", params).fetchall()
    roots = _media_roots(conn, cfg, [r["media_id"] for r in rows])
    ready = [r for r in rows if roots.get(r["media_id"]) is not None]
    purged, size, failed = 0, 0, []
    for i in range(0, len(ready), chunk):
        part = [r["id"] for r in ready[i:i + chunk]]

        def purge_chunk(ids=part):
            done, done_bytes, errors = 0, 0, []
            # 그 사이 되돌린 파일은 빠지도록 쓰기 잠금을 잡고 다시 읽습니다
            for r in conn.execute(f"SELECT * FROM photo_trash WHERE {active} AND id IN ({','.join('?' * len(ids))})", ids).fetchall():
                root = roots[r["media_id"]]
                try:
                    path = None
                    for base in trash_bases(cfg, root):
                        cand = (base / r["trash_rel_path"]).resolve()
                        if _inside(base / TRASH_DIR, cand):
                            path = cand
                            break
                    if path is None:
                        raise OSError("정리함 밖의 경로")
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    errors.append((r["rel_path"], str(exc)))
                    continue
                conn.execute("UPDATE photo_trash SET purged_at = ? WHERE id = ?", (now_iso(), r["id"]))
                done += 1
                done_bytes += r["size_bytes"] or 0
            conn.commit()
            return done, done_bytes, errors

        done, done_bytes, errors = with_db_retry(conn, purge_chunk, immediate=True)
        purged += done
        size += done_bytes
        failed += errors
    for root, batch in {(roots[r["media_id"]], r["batch"]) for r in ready}:
        for base in trash_bases(cfg, root):
            _remove_empty_dirs(base / TRASH_DIR / batch)
    return {"purged": purged, "bytes": size, "disconnected": len(rows) - len(ready), "failed": failed}


def cmd_purge_trash(conn, cfg, days, yes):
    """정리한 지 days 일이 지난 파일을 정리함에서 완전히 지웁니다 (되돌릴 수 없음)."""
    plan = trash_purge_plan(conn, cfg, days)
    print(f"[*] {days}일 지난 정리 파일 {plan['count']}개 ({plan['bytes'] / 1e6:.1f}MB), "
          f"다른 사본이 없는 파일 {plan['no_copy']}개, 연결 안 된 매체 {plan['disconnected']}개")
    if not plan["count"] or not yes:
        if plan["count"]:
            print("[i] 실제로 지우려면 --yes 를 붙이세요.")
        return
    res = purge_trash(conn, cfg, plan["cutoff"], plan["max_id"])
    print(f"[+] {res['purged']}개 완전히 삭제 (연결 안 된 매체 {res['disconnected']}개, 실패 {len(res['failed'])}개는 건너뜀)")


def cmd_reprocess_raw(conn, cfg, dry_run=False, limit=0):
    """오류로만 남은 RAW 사진을 짝 JPG(없으면 내장 미리보기에서 생성)·내장 미리보기로 다시 해석합니다.

    - 기존 짝 JPG(.jpg/.jpeg)는 덮어쓰지 않습니다.
    - 새로 만든 짝 JPG 는 일반 사진처럼 바로 인덱싱해 대시보드에 정상 사진으로 보이게 합니다.
    - 원본 RAW 파일은 읽기만 합니다.
    """
    rows = conn.execute(
        """SELECT p.id AS photo_id, p.sha256, p.taken_at, p.error,
                  f.media_id, f.rel_path, f.file_name, f.extension, m.name AS media_name
           FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
           JOIN media m ON m.id = f.media_id
           WHERE p.error IS NOT NULL AND p.error != ''
           ORDER BY f.rel_path""").fetchall()
    targets = []
    for r in rows:
        ext = (r["extension"] or os.path.splitext(r["rel_path"])[1]).lower()
        if ext in RAW_EXTENSIONS:
            targets.append(r)
    if limit:
        targets = targets[:limit]
    print(f"[*] 다시 해석할 RAW 오류 사진 {len(targets)}장")
    if not targets or disk_detach.active():
        if targets:
            print("[i] 디스크 분리 준비 중이라 RAW 다시 해석을 건너뜁니다.")
        return 0
    roots = _connected_roots(cfg)
    by_name = {m.get("name"): m for m in cfg["media"]}
    done = failed = no_source = created_pairs = indexed_pairs = 0
    for r in targets:
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 RAW 다시 해석을 중단합니다.")
            break
        root = roots.get(r["media_name"])
        if root is None:
            no_source += 1
            continue
        path = root / r["rel_path"]
        if not path.is_file():
            no_source += 1
            continue
        ext = path.suffix.lower()
        pair_before = raw_preview.find_paired_jpeg(path)
        if dry_run:
            note = f"기존 짝 JPG 사용: {pair_before.name}" if pair_before else "짝 JPG 없음 (내장 미리보기로 생성 예정)"
            print(f"  {r['media_name']}:{r['rel_path']} — {note}")
            continue
        meta = analyze_image(path, ext)
        _apply_photo_analysis(conn, r["photo_id"], meta, now_iso())
        conn.commit()
        if meta.get("error"):
            failed += 1
            print(f"[!] {r['media_name']}:{r['rel_path']} — {meta['error']}")
            continue
        done += 1
        if pair_before is None:
            pair_after = raw_preview.find_paired_jpeg(path)
            if pair_after is not None:
                created_pairs += 1
                m = by_name.get(r["media_name"])
                if m is not None:
                    try:
                        new_id = index_file_retry(conn, cfg, m, root, r["media_id"], pair_after, prev=None)
                        if new_id is not None:
                            indexed_pairs += 1
                    except Exception as exc:
                        print(f"[!] 짝 JPG 인덱싱 실패 {pair_after.name}: {type(exc).__name__}: {exc}")
        print(f"[+] {r['media_name']}:{r['rel_path']} — {meta.get('width')}x{meta.get('height')}, "
              f"{meta.get('taken_at') or '촬영일 없음'}, {meta.get('camera_model') or '-'}")
    conn.commit()
    print(f"[+] 완료: 다시 해석 {done}, 실패 {failed}, 매체 없음 {no_source}, "
          f"새 짝 JPG {created_pairs}장, 새 짝 JPG 인덱싱 {indexed_pairs}장")
    return done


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


SIMILAR_PAIRS_SIG_KEY = "similar_pairs_signature"   # photo_index_state: 마지막 쌍 계산 때의 사진 지문


def similar_pairs_signature(conn):
    """photo_similar_pairs 계산 대상(phash 가 있는 사진)의 지금 상태 — 사진이 새로 생기거나 빠지면 값이 달라집니다."""
    n, max_id, id_sum = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(id), 0) FROM photos WHERE phash IS NOT NULL").fetchone()
    return f"{n}:{max_id}:{id_sum}"


def _photo_index_state(conn, key):
    try:
        row = conn.execute("SELECT value FROM photo_index_state WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:   # 예전 DB 에 아직 표가 없으면 '모름'
        return None
    return row[0] if row else None


def set_photo_index_state(conn, key, value):
    conn.execute("CREATE TABLE IF NOT EXISTS photo_index_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO photo_index_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def similar_pairs_stale(conn):
    """마지막 compute_similar_pairs 뒤에 phash 가 있는 사진이 새로 들어오거나 빠졌으면 True.
    폰 업로드는 파일을 바로 인덱싱해 두므로 scan_medium 이 '변경 없음(changed=False)'으로 보지만,
    photos 행은 이미 늘어 있어 photo_similar_pairs 가 뒤처진 상태를 여기서 잡습니다."""
    try:
        sig = similar_pairs_signature(conn)
        if sig == "0:0:0":   # phash 사진이 없는 DB 는 계산할 쌍도 없음
            return False
        return _photo_index_state(conn, SIMILAR_PAIRS_SIG_KEY) != sig
    except sqlite3.Error:
        return False


def refresh_similar_pairs_if_needed(conn, changed=False):
    """스캔 뒤 비슷한 사진 쌍 갱신 — 사진 구성이 바뀌었으면(changed) 또는 마지막 계산 뒤 사진이 달라졌으면 다시 계산합니다.
    바뀐 게 없으면 건너뛰고, 실패해도 스캔은 계속 진행합니다 (다음 스캔에서 다시)."""
    if not changed and not similar_pairs_stale(conn):
        return None
    try:
        return compute_similar_pairs(conn)
    except Exception as exc:
        print(f"[!] 비슷한 사진 쌍을 다시 계산하지 못했습니다: {type(exc).__name__}: {exc}", flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
        return None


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
    set_photo_index_state(conn, SIMILAR_PAIRS_SIG_KEY, similar_pairs_signature(conn))   # 다음 스캔의 '뒤처졌나' 비교 기준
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


def awake_first(files, media):
    """같은 사진이 여러 디스크에 있으면 켜져 있는 디스크의 파일부터 (꺼진 HDD 를 괜히 깨우지 않게). files: name 을 가진 행."""
    files = list(files)
    if len({f["name"] for f in files}) < 2:
        return files
    by_name = {m.get("name"): m for m in media}
    # 저절로 꺼지는 디스크는 켜져 있어도 뒤로 (계속 쓰면 꺼지지 않음)
    return sorted(files, key=lambda f: f["name"] in by_name and disks.state(by_name[f["name"]])[1]["auto"])


def _find_source(conn, roots, photo_id):
    files = conn.execute("""SELECT m.name, f.rel_path FROM photo_files f JOIN media m ON m.id = f.media_id
                            WHERE f.photo_id = ? AND f.missing = 0""", (photo_id,)).fetchall()
    for f in awake_first(files, [{"name": n, "path": str(r)} for n, r in roots.items()]):
        root = roots.get(f["name"])
        if root and (root / f["rel_path"]).is_file():
            return root / f["rel_path"]
    return None


def code_scan_settings(cfg):
    """config.json photo_index.code_scan 설정과 기본값을 읽습니다.
    enabled(기본 true) · max_dim(1600) · after_scan_limit(1200) · after_scan_budget_seconds(300)."""
    raw = (cfg or {}).get("code_scan")
    if isinstance(raw, bool):
        opts = {"enabled": raw}
    elif isinstance(raw, dict):
        opts = dict(raw)
    else:
        opts = {}

    def _int(name, default, minimum=0):
        try:
            return max(minimum, int(opts.get(name, default)))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": bool(opts.get("enabled", True)),
        "max_dim": _int("max_dim", CODE_SCAN_DEFAULT_MAX_DIM, 320),
        "after_scan_limit": _int("after_scan_limit", CODE_SCAN_DEFAULT_AFTER_SCAN_LIMIT, 0),
        "after_scan_budget_seconds": _int("after_scan_budget_seconds",
                                          CODE_SCAN_DEFAULT_AFTER_SCAN_BUDGET_SECONDS, 0),
    }


def _code_scan_candidates(conn, cfg, roots, *, limit=0, recheck=False, prioritize=True):
    """아직 photo_code_scan 에 없는(또는 recheck) 이미지 사진 후보를 고릅니다.
    우선순위: 바코드·QR·쿠폰·회원증·기프티콘 태그(사용자/AI 포함) · 쿠폰성 OCR 글 → PNG →
    작은 이미지(≤1600) → 최근 5,000장 → 나머지."""
    names = sorted(roots or {})
    if not names:
        return []
    exts = sorted(CODE_SCAN_IMAGE_EXTENSIONS)
    media_marks = ", ".join("?" * len(names))
    ext_marks = ", ".join("?" * len(exts))
    kw_likes = ["%쿠폰%", "%QR%", "%바코드%", "%교환처%", "%교환권%", "%유효기간%",
                "%사용기간%", "%상품권%", "%기프티콘%", "%할인권%", "%금액권%",
                "%회원증%", "%회원카드%", "%멤버십%"]
    kw_sql = " OR ".join("a.text_in_image LIKE ?" for _ in kw_likes)
    # 사용자·AI 태그도 우선 후보로: 바코드 · QR · 쿠폰 · 회원증 · 기프티콘 (부분 일치, 소문자 비교)
    tag_likes = ["%바코드%", "%qr%", "%쿠폰%", "%회원증%", "%기프티콘%"]
    tag_sql = " OR ".join("lower(t.tag) LIKE ?" for _ in tag_likes)
    priority_sql = f"""CASE
        WHEN EXISTS (SELECT 1 FROM photo_tags t WHERE t.sha256 = p.sha256 AND ({tag_sql})) THEN 0
        WHEN EXISTS (SELECT 1 FROM photo_ai a WHERE a.sha256 = p.sha256 AND ({kw_sql})) THEN 0
        WHEN EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0
                     AND lower(COALESCE(f2.extension, '')) = '.png') THEN 1
        WHEN COALESCE(p.width, 0) BETWEEN 1 AND 1600 AND COALESCE(p.height, 0) BETWEEN 1 AND 1600 THEN 2
        WHEN p.id > (SELECT COALESCE(MAX(id), 0) - 5000 FROM photos) THEN 3
        ELSE 4 END"""
    cache_sql = "" if recheck else (
        "AND NOT EXISTS (SELECT 1 FROM photo_code_scan s "
        "WHERE s.sha256 = p.sha256 AND s.version = ?)")
    limit_sql = "LIMIT ?" if limit else ""
    sql = f"""SELECT p.id, p.sha256
              FROM photos p
              WHERE COALESCE(p.media_type, 'image') = 'image'
                AND COALESCE(TRIM(p.error), '') = ''
                AND EXISTS (
                    SELECT 1 FROM photo_files f JOIN media m ON m.id = f.media_id
                    WHERE f.photo_id = p.id AND f.missing = 0
                      AND m.name IN ({media_marks})
                      AND lower(COALESCE(f.extension, '')) IN ({ext_marks})
                )
                {cache_sql}
              ORDER BY {priority_sql if prioritize else 'p.id DESC'}, p.id DESC
              {limit_sql}"""
    params = [*names, *exts]
    if not recheck:
        params.append(pst.CODE_SCAN_VERSION)
    if prioritize:
        params.extend(tag_likes)   # ORDER BY 안의 photo_tags LIKE 자리표시자
        params.extend(kw_likes)    # ORDER BY 안의 photo_ai LIKE 자리표시자
    if limit:
        params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def scan_codes(conn, cfg, *, limit=0, dry_run=False, recheck=False, prioritize=True,
               budget_seconds=0, quiet=False):
    """zxing-cpp 보조 디코더·OpenCV 로 이미지의 바코드·QR 을 검출하고 쿠폰 문구를 판정해 시스템 태그를 붙입니다 (증분·캐시).
    - photo_code_scan 에 검출 여부만 캐시해 같은 사진을 매번 다시 열지 않습니다.
    - dry_run 은 이미지만 읽어 검출하고 DB(캐시·태그·히스토리)는 바꾸지 않습니다.
    - budget_seconds 가 있으면 그 시간이 지난 뒤 중단하고, 남은 사진은 다음 실행에서 이어 갑니다.
    돌려줌: dict(Counter) — scanned, barcode_detected, qr_detected, code_photos, tags_added,
            tags_upgraded, errors, no_source, budget_stopped."""
    stats = Counter({"scanned": 0, "barcode_detected": 0, "qr_detected": 0,
                     "code_photos": 0, "tags_added": 0, "tags_upgraded": 0,
                     "errors": 0, "no_source": 0, "budget_stopped": 0, "aborted": 0})
    if disk_detach.active():   # 💾 디스크 분리 준비 중 — 새 검사를 시작하지 않습니다
        if not quiet:
            print("[i] 디스크 분리 준비 중이라 바코드·QR 검사를 건너뜁니다.", flush=True)
        return stats
    pst.ensure_code_scan_table(conn)
    settings = code_scan_settings(cfg)
    roots = _connected_roots(cfg)
    if not roots:
        if not quiet:
            print("[!] 연결된 사진 매체가 없어 바코드·QR 검사를 건너뜁니다.", flush=True)
        return stats
    rows = _code_scan_candidates(conn, cfg, roots, limit=limit, recheck=recheck,
                                 prioritize=prioritize)
    if not quiet:
        print(f"[*] 바코드·QR 검사: 대상 {len(rows):,}장 (dry_run={bool(dry_run)}, recheck={bool(recheck)})", flush=True)
    t0 = time.time()
    tag_names = {"barcode": pst.TAG_BARCODE, "qr": pst.TAG_QR, "coupon": pst.TAG_COUPON}
    for n, row in enumerate(rows, 1):
        if disk_detach.active():
            stats["aborted"] = 1
            break
        if budget_seconds and (time.time() - t0) >= budget_seconds:
            stats["budget_stopped"] = 1
            break
        pid, sha = int(row[0]), row[1]
        path = _find_source(conn, roots, pid)
        if path is None:
            stats["no_source"] += 1
            continue
        res = pst.detect_codes_in_image(path, max_dim=settings["max_dim"])
        if not res.get("ok"):
            stats["errors"] += 1
            if not dry_run:
                pst.save_code_scan_result(conn, sha, False, False, status="error",
                                          error=res.get("error"), elapsed_ms=res.get("elapsed_ms"))
                conn.commit()
            continue
        stats["scanned"] += 1
        if res.get("barcode"):
            stats["barcode_detected"] += 1
        if res.get("qr"):
            stats["qr_detected"] += 1
        if res.get("barcode") or res.get("qr"):
            stats["code_photos"] += 1
        if dry_run:
            if n % 100 == 0 and not quiet:
                print(f"[*] {n}/{len(rows)} ({n / max(time.time() - t0, 1e-6):.1f}/초) 바코드 {stats['barcode_detected']}, "
                      f"QR {stats['qr_detected']}", flush=True)
            continue
        try:
            pst.save_code_scan_result(conn, sha, res["barcode"], res["qr"], status="ok",
                                      error=None, elapsed_ms=res.get("elapsed_ms"))
            trow = conn.execute("SELECT text_in_image FROM photo_ai WHERE sha256 = ?", (sha,)).fetchone()
            text = trow[0] if trow else None
            tagged = pst.tag_visual_codes_for_sha(conn, sha, res["barcode"], res["qr"], text)
            added = [tag_names[key] for key, val in tagged.items() if val.get("added")]
            upgraded = [tag_names[key] for key, val in tagged.items() if val.get("upgraded")]
            if added:
                stats["tags_added"] += len(added)
            if upgraded:
                stats["tags_upgraded"] += len(upgraded)
            if added or upgraded:
                parts = []
                if added:
                    parts.append("추가 " + " ".join(f"#{t}" for t in added))
                if upgraded:
                    parts.append("시스템 승격 " + " ".join(f"#{t}" for t in upgraded))
                record_photo_history(conn, pid, "auto_tagged", actor="자동",
                                     detail=" · ".join(parts) + " (바코드·QR·쿠폰 자동 판정)", sha256=sha)
            if n % 25 == 0:
                conn.commit()
        except Exception as exc:
            conn.rollback()
            stats["errors"] += 1
            print(f"[!] {pid}: 태그 기록 실패 — {type(exc).__name__}: {exc}", flush=True)
        if n % 100 == 0 and not quiet:
            print(f"[*] {n}/{len(rows)} ({n / max(time.time() - t0, 1e-6):.1f}/초) 검사 {stats['scanned']}, "
                  f"바코드 {stats['barcode_detected']}, QR {stats['qr_detected']}, 태그 추가 {stats['tags_added']}",
                  flush=True)
    if not dry_run:
        conn.commit()
    if not quiet:
        print(f"[+] 바코드·QR 검사 완료 ({time.time() - t0:.0f}초): "
              + ", ".join(f"{k} {v}" for k, v in sorted(stats.items()) if v), flush=True)
    return stats


def _auto_code_scan_new_photo(conn, cfg, photo_id, sha256, path, ext, stats=None):
    """새로 인덱싱한 사진 한 장에 바코드·QR·쿠폰 시스템 태그를 자동으로 붙입니다 (실패해도 인덱싱은 계속)."""
    settings = code_scan_settings(cfg)
    if not settings["enabled"] or str(ext or "").lower() not in CODE_SCAN_IMAGE_EXTENSIONS:
        return
    try:
        res = pst.detect_codes_in_image(path, max_dim=settings["max_dim"])
        pst.save_code_scan_result(conn, sha256, res.get("barcode", False), res.get("qr", False),
                                  status="ok" if res.get("ok") else "error", error=res.get("error"),
                                  elapsed_ms=res.get("elapsed_ms"))
        if not res.get("ok"):
            if stats is not None:
                stats["code_errors"] = stats.get("code_errors", 0) + 1
            return
        trow = conn.execute("SELECT text_in_image FROM photo_ai WHERE sha256 = ?", (sha256,)).fetchone()
        text = trow[0] if trow else None
        tagged = pst.tag_visual_codes_for_sha(conn, sha256, res["barcode"], res["qr"], text)
        tag_names = {"barcode": pst.TAG_BARCODE, "qr": pst.TAG_QR, "coupon": pst.TAG_COUPON}
        added = [tag_names[key] for key, val in tagged.items() if val.get("added")]
        upgraded = [tag_names[key] for key, val in tagged.items() if val.get("upgraded")]
        if added or upgraded:
            detail = " ".join(f"#{t}" for t in added + upgraded) + " (바코드·QR·쿠폰 자동 판정)"
            record_photo_history(conn, photo_id, "auto_tagged", actor="스캔", detail=detail, sha256=sha256)
        if stats is not None:
            stats["code_scanned"] = stats.get("code_scanned", 0) + 1
            if res["barcode"]:
                stats["barcode_detected"] = stats.get("barcode_detected", 0) + 1
            if res["qr"]:
                stats["qr_detected"] = stats.get("qr_detected", 0) + 1
            stats["code_tags"] = stats.get("code_tags", 0) + len(added)
    except Exception as exc:
        if stats is not None:
            stats["code_errors"] = stats.get("code_errors", 0) + 1
        print(f"[!] 새 사진 코드 검출을 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)


def scan_codes_after_scan(conn, cfg):
    """매일 스캔 끝에 photo_code_scan 캐시가 없는 사진을 예산 안에서 조금씩 이어 검사합니다."""
    if disk_detach.active():
        return
    settings = code_scan_settings(cfg)
    if not settings["enabled"]:
        return
    try:
        stats = scan_codes(conn, cfg, limit=settings["after_scan_limit"], prioritize=True,
                           budget_seconds=settings["after_scan_budget_seconds"], quiet=True)
        if stats.get("scanned") or stats.get("errors"):
            print("[i] 바코드·QR 자동 태그 이어보기: "
                  + ", ".join(f"{k} {v}" for k, v in sorted(stats.items()) if v), flush=True)
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[!] 바코드·QR 이어보기를 건너뜁니다: {type(exc).__name__}: {exc}", flush=True)


def find_same_copies_after_scan(conn, cfg):
    """새로 들어온 사진 가운데 크기와 그림이 같고 파일만 다른 사본을 찾아 기록합니다. 사진은 옮기지 않습니다.
    실패해도 스캔은 성공으로 둡니다 (다음 스캔에서 다시 합니다).
    이어서 config.json photo_index.auto_dedupe 가 켜져 있으면 자동 중복 정리(HEIC·JPG / 크기 다른 사본 / 크기 같은 JPG 사본)를 돌립니다."""
    if disk_detach.active():
        print("[i] 디스크 분리 준비 중이라 사본 찾기·자동 중복 정리를 건너뜁니다.", flush=True)
        return
    try:
        import photo_diff
        roots = _connected_roots(cfg)
        done, found, left = photo_diff.find_new_copies(conn, lambda pid: _find_source(conn, roots, pid))
        if done:
            print(f"[i] 그림이 같은 사본 찾기: {done}쌍 비교, {found}쌍 찾음"
                  + (f", {left}쌍은 다음 스캔에서" if left else ""), flush=True)
    except Exception as exc:
        print(f"[!] 그림이 같은 사본을 찾지 못했습니다: {type(exc).__name__}: {exc}", flush=True)
    try:
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 자동 중복 정리를 건너뜁니다.", flush=True)
            return
        import photo_auto_dedupe
        # 비교 예산 기본 600초(config photo_index.auto_dedupe_budget 로 바꿀 수 있음) — 대기 중인 짝이 다음 날 04:30 으로 밀리지 않게
        summary = photo_auto_dedupe.after_scan(conn, cfg)
        if summary is not None:
            print(f"[i] 자동 중복 정리: 자동 대상 {summary['auto']}건 중 {summary['moved']}장 휴지통, "
                  f"확인 필요 {summary['conflict']}건(알림 {summary['conflict_logged']}), "
                  f"비교 대기 {summary['pending']}쌍 · 비교 {summary['compared']}쌍", flush=True)
    except Exception as exc:
        print(f"[!] 자동 중복 정리를 하지 못했습니다: {type(exc).__name__}: {exc}", flush=True)


def _backfill(conn, cfg, limit, where, label, compute):
    """where 조건에 맞는 사진을 연결된 매체에서 다시 읽어 compute(img, np) -> {컬럼: 값} 으로 채웁니다."""
    import numpy as np
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    if disk_detach.active():
        print(f"[i] 디스크 분리 준비 중이라 {label} 계산을 건너뜁니다.", flush=True)
        return 0
    roots = _connected_roots(cfg)
    rows = conn.execute(f"SELECT p.id FROM photos p WHERE {where} AND p.error IS NULL ORDER BY p.id").fetchall()
    if limit:
        rows = rows[:limit]
    print(f"[*] {label}: 계산할 사진 {len(rows)}장")
    done = failed = no_source = aborted = 0
    t0 = time.time()
    for n, r in enumerate(rows, 1):
        if disk_detach.active():
            aborted = 1
            break
        path = _find_source(conn, roots, r["id"])
        if path is None:
            no_source += 1
            continue
        try:
            with Image.open(path) as img:
                values = compute(img, np)
            conn.execute(f"UPDATE photos SET {', '.join(k + ' = ?' for k in values)} WHERE id = ?",
                         list(values.values()) + [r["id"]])
            conn.commit()  # 다음 사진을 읽는 동안 쓰기 잠금을 잡지 않게
            done += 1
        except Exception as exc:
            failed += 1
            print(f"[!] {path}: {type(exc).__name__}: {exc}")
        if n % 500 == 0:
            conn.commit()
            print(f"[*] {n}/{len(rows)} ({n / max(time.time() - t0, 1e-6):.1f}/초) 완료 {done}, 실패 {failed}, 매체 없음 {no_source}", flush=True)
    conn.commit()
    if aborted:
        print(f"[i] 디스크 분리 준비 중이라 {label} 계산을 중단했습니다 ({done}장 계산)", flush=True)
    else:
        print(f"[+] 완료 ({time.time() - t0:.0f}초): 계산 {done}, 실패 {failed}, 매체 없음 {no_source}")
    return done


def cmd_rehash(conn, cfg, limit):
    """phash_variants 가 없는 사진만 다시 읽어 pHash/dHash/변형 pHash 를 계산합니다."""
    def compute(img, np):
        img.draft("L", (64, 64))
        ph, dh, pv = perceptual_hashes(img, np)
        return {"phash": ph, "dhash": dh, "phash_variants": pv}
    if _backfill(conn, cfg, limit, "p.phash_variants IS NULL AND COALESCE(p.media_type, 'image') = 'image'", "pHash", compute):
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
    p_scan.add_argument("--limit", type=int, default=0, help="새로 처리할 최대 파일 수 (테스트용, 사라진 파일 정리·표시는 생략)")
    sub.add_parser("stats")
    p_dup = sub.add_parser("duplicates")
    p_dup.add_argument("--limit", type=int, default=20)
    p_re = sub.add_parser("rehash", help="회전·반전 변형 pHash 가 없는 사진을 다시 계산")
    p_re.add_argument("--limit", type=int, default=0)
    p_t = sub.add_parser("thumbs", help="미리보기가 없는 사진의 썸네일을 미리 만들기")
    p_t.add_argument("--workers", type=int, default=3)
    p_t.add_argument("--limit", type=int, default=0)
    p_v = sub.add_parser("transcode", help="브라우저가 못 여는 동영상(HEVC·AVI 등)의 H.264 변환본을 미리 만들기")
    p_v.add_argument("--limit", type=int, default=0)
    p_q = sub.add_parser("quality", help="선명도·노출 점수가 없는 사진을 계산 (비슷한 사진 추천용)")
    p_q.add_argument("--limit", type=int, default=0)
    p_fill = sub.add_parser("fill-exif-dates", help="파일 이름의 시각을 원본 사진 EXIF(DateTimeOriginal)로 채우기")
    p_fill.add_argument("--media", action="append", help="이 이름의 매체만 (여러 번 가능)")
    p_fill.add_argument("--dry-run", action="store_true", help="바꿀 파일만 보여 주고 원본은 건드리지 않음")
    p_fill.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_unix = sub.add_parser("backfill-unix-dates",
                            help="비어 있는 촬영일을 파일 이름의 유닉스 타임스탬프(카카오톡 등, KST)로 채우기")
    p_unix.add_argument("--dry-run", action="store_true", help="채울 사진만 보여 주고 DB 는 그대로")
    p_unix.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_yy = sub.add_parser("backfill-yymmdd-dates",
                          help="비어 있는 촬영일을 파일 이름 앞자리 YYMMDD(230615_…)나 밀리초 이름(img_20230324180337012)의 날짜만(YYYY-MM-DD)으로 채우기")
    p_yy.add_argument("--dry-run", action="store_true", help="채울 사진만 보여 주고 DB 는 그대로")
    p_yy.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_yyt = sub.add_parser("backfill-filename-time-dates",
                           help="비어 있는 촬영일을 파일 이름의 시각(4자리 연도·유닉스·_YYMMDD_HHMMSS_mmm·YY-MM-DD-HH-MM-SS-mmm·Untitled_DDMMYYYY_HHMMSS·YYMMDDHHMMSS 앞자리)으로 채우기")
    p_yyt.add_argument("--dry-run", action="store_true", help="채울 사진만 보여 주고 DB 는 그대로")
    p_yyt.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_exm = sub.add_parser("backfill-exif-modified-dates",
                           help="비어 있는 촬영일을 EXIF 수정시각(exif_modified_at, DateTime 306)으로 채우기 (1970·0000·미래 값은 건너뜀)")
    p_exm.add_argument("--dry-run", action="store_true", help="채울 사진만 보여 주고 DB 는 그대로")
    p_exm.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_raw = sub.add_parser("reprocess-raw",
                           help="오류로 남은 RAW 사진을 짝 JPG(없으면 내장 미리보기로 생성)로 다시 해석")
    p_raw.add_argument("--dry-run", action="store_true", help="생성·갱신 없이 대상만 확인")
    p_raw.add_argument("--limit", type=int, default=0, help="최대 처리 수 (테스트용)")
    p_pk = sub.add_parser("backfill-pokemon-tags",
                          help="파일 경로·AI 분석 결과에 포켓몬고 흔적이 있는 사진에 '포켓몬고' 태그 붙이기")
    p_pk.add_argument("--dry-run", action="store_true", help="붙일 사진만 보여 주고 DB 는 그대로")
    p_pk.add_argument("--limit", type=int, default=0, help="최대 확인 사진 수 (테스트용)")
    p_code = sub.add_parser("scan-codes",
                            help="zxing-cpp·OpenCV 로 바코드·QR 검출 + text_in_image 쿠폰 문구 판정 → 시스템 태그 (증분 캐시)")
    p_code.add_argument("--limit", type=int, default=0, help="최대 검사 사진 수 (0=대상 전체)")
    p_code.add_argument("--dry-run", action="store_true", help="검출 결과만 세고 DB(캐시·태그)는 바꾸지 않음")
    p_code.add_argument("--recheck", action="store_true", help="이미 캐시가 있어도 다시 검사")
    p_code.add_argument("--no-priority", action="store_true", help="우선순위 없이 최신 사진부터 검사")
    p_code.add_argument("--budget-seconds", type=int, default=0, help="이 시간(초)이 지나면 중단 (0=제한 없음)")
    p_sim = sub.add_parser("similar")
    p_sim.add_argument("--max-distance", type=int, default=6)
    p_sim.add_argument("--limit", type=int, default=20)
    sub.add_parser("pairs", help="비슷한 사진 쌍 다시 계산")
    p_old = sub.add_parser("mark-old", help="설정한 해까지의 사진을 모두 숨김 사진으로 지정 (기존 표시는 유지)")
    p_old.add_argument("--apply", action="store_true", help="몇 장인지만 보지 않고 실제로 지정")
    p_hr = sub.add_parser("hide-rules", help="폴더 키워드 규칙 — 태그와 동작(숨김·우선순위 낮춤·태그만) (로컬 DB 전용)")
    hr_sub = p_hr.add_subparsers(dest="hr_cmd", required=True)
    hr_sub.add_parser("list", help="규칙 목록과 규칙별 일치 사진 수")
    p_hr_add = hr_sub.add_parser("add", help="규칙 추가 (쉼표로 여러 개)")
    p_hr_add.add_argument("keyword", help="폴더 이름에 들어가면 적용할 키워드 (쉼표로 여러 개)")
    p_hr_add.add_argument("--tag", default=None, help="붙일 태그 (없으면 키워드 그대로)")
    p_hr_add.add_argument("--action", choices=HIDDEN_RULE_ACTIONS, default=None,
                          help="hide(숨김) · low_priority(우선순위 낮춤) · tag_only(태그만). 없으면 hide")
    p_hr_apply = hr_sub.add_parser("apply", help="인덱싱된 사진 전체에 지금 적용")
    p_hr_apply.add_argument("--dry-run", action="store_true", help="바꿀 사진 수만 보여 주고 적용하지 않음")
    p_hr_remove = hr_sub.add_parser("remove", help="규칙 삭제 (이미 붙은 태그·숨김은 유지)")
    p_hr_remove.add_argument("keyword")
    sub.add_parser("trash", help="정리(격리 폴더로 이동)한 묶음 목록")
    p_purge = sub.add_parser("purge-trash", help="오래된 정리 파일을 완전히 삭제 (되돌릴 수 없음)")
    p_purge.add_argument("--days", type=int, default=30)
    p_purge.add_argument("--yes", action="store_true", help="목록만 보지 않고 실제로 삭제")
    args = parser.parse_args()

    cfg = load_config()
    lock = None
    if args.cmd == "transcode":
        lock = acquire_transcode_lock()
        if lock is None:
            print(f"[i] 동영상 변환이 이미 실행 중이라 건너뜁니다 ({TRANSCODE_LOCK})")
            return 0
        print(f"[*] {datetime.now().isoformat(timespec='seconds')} {args.cmd} 시작", flush=True)
    elif args.cmd in ("scan", "rehash", "quality", "pairs", "thumbs") or (args.cmd in ("fill-exif-dates", "backfill-unix-dates", "backfill-yymmdd-dates", "backfill-filename-time-dates", "backfill-exif-modified-dates", "reprocess-raw", "scan-codes") and not args.dry_run):
        lock = acquire_scan_lock({"fill-exif-dates": "fill-exif", "backfill-unix-dates": "unix-dates",
                                  "backfill-yymmdd-dates": "yymmdd-dates", "backfill-filename-time-dates": "filename-time-dates",
                                  "backfill-exif-modified-dates": "exif-modified-dates",
                                  "reprocess-raw": "raw"}.get(args.cmd, args.cmd))
        if lock is None:
            print(f"[i] 다른 사진 스캔이 실행 중이라 건너뜁니다 ({SCAN_LOCK})")
            return 0
        print(f"[*] {datetime.now().isoformat(timespec='seconds')} {args.cmd} 시작", flush=True)
    conn = connect(cfg["db_path"])
    if args.cmd == "media":
        cmd_media(conn, cfg)
    elif args.cmd == "scan":
        targets = [m for m in cfg["media"] if not args.media or m.get("name") in args.media]
        if not targets:
            print("[!] 스캔할 매체가 없습니다. config.json의 photo_index.media를 확인하세요.")
            return 1
        if disk_detach.active():   # 💾 디스크 분리 준비 중 — 스캔 자체를 시작하지 않습니다
            print("[i] 디스크 분리 준비 중이라 사진 스캔을 건너뜁니다", flush=True)
            conn.close()
            return 0
        changed = False
        for m in targets:
            if disk_detach.active():
                break
            changed = bool(scan_medium(conn, m, cfg, args.limit, force=bool(args.media))) or changed
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 스캔 후 정리(썸네일·백그라운드 시작·사본 찾기·코드 검사)를 건너뜁니다", flush=True)
            conn.close()
            return 0
        # 새 사진·삭제가 없어도(changed=False) 폰 업로드처럼 photos 가 이미 늘어났을 수 있으니 지문으로 한 번 더 확인
        refresh_similar_pairs_if_needed(conn, changed)
        backfill_unix_after_scan(conn)  # 촬영일이 빈 카카오톡 등 유닉스 타임스탬프 이름 사진 (날짜 태그보다 먼저)
        backfill_yymmdd_after_scan(conn)  # 촬영일이 빈 YYMMDD(230615_…) 앞자리·밀리초 이름 사진 — 날짜만 (유닉스 타임스탬프 다음)
        backfill_filename_time_after_scan(conn)  # 촬영일이 빈 파일 이름 시각(_YYMMDD_HHMMSS_mmm·YY-MM-DD-HH-MM-SS-mmm 등) 사진 — 시각까지
        apply_day_tags(conn)  # 날짜 태그를 새로 들어온 그날 사진에도 붙임
        cmd_thumbs(conn, cfg, quiet=True)  # 새 사진의 미리보기를 미리 만들어 둠 (분리 준비 중이면 안에서 건너뜀)
        if disk_detach.active():
            print("[i] 디스크 분리 준비 중이라 남은 스캔 후 작업을 건너뜁니다", flush=True)
            conn.close()
            return 0
        for w in bulk_date_warnings(conn):
            print(f"[!] 촬영일 없는 사진 {w['count']:,}장의 수정일이 {w['day']} 에 몰려 있습니다 (복사한 날일 수 있음): "
                  + ", ".join(w["folders"]), flush=True)
        # 새 HEVC·AVI 동영상의 브라우저용 변환본은 오래 걸리니 스캔과 따로 백그라운드에서 (스캔 잠금을 잡지 않음)
        todo = len(transcode_todo(conn))
        if todo and not disk_detach.active():
            how = start_transcode_background()
            print(f"[i] 변환할 동영상 {todo}개: " + (f"백그라운드 변환 시작 ({how}, 로그 {TRANSCODE_LOG})" if how
                                                   else "이미 변환 중입니다"), flush=True)
        # 새 사진의 AI 분석과 새 동영상의 음성 인식 (각자 잠금이 있어 이미 돌고 있으면 겹치지 않음)
        import photo_ai
        import photo_stt
        if not disk_detach.active() and photo_ai.todo(conn, photo_ai.load_ai_config()):
            print(f"[i] 새 사진 AI 분석 시작 ({photo_ai.start_background()})", flush=True)
        if not disk_detach.active() and photo_stt.todo(conn, photo_stt.load_stt_config()):
            print(f"[i] 새 동영상 음성 인식 시작 ({photo_stt.start_background()})", flush=True)
        find_same_copies_after_scan(conn, cfg)  # 그림이 같은 사본 찾기 (대시보드 관리자 알림) — 1분쯤 걸릴 수 있어 마지막에
        scan_codes_after_scan(conn, cfg)        # 바코드·QR 증분 검사 (photo_code_scan 캐시, 예산 안에서)
    elif args.cmd == "stats":
        cmd_stats(conn)
    elif args.cmd == "duplicates":
        cmd_duplicates(conn, args.limit)
    elif args.cmd == "rehash":
        cmd_rehash(conn, cfg, args.limit)
    elif args.cmd == "quality":
        cmd_quality(conn, cfg, args.limit)
    elif args.cmd == "fill-exif-dates":
        cmd_fill_exif_dates(conn, cfg, args.media, args.dry_run, args.limit)
    elif args.cmd == "backfill-unix-dates":
        cmd_backfill_unix_dates(conn, args.dry_run, args.limit)
    elif args.cmd == "backfill-yymmdd-dates":
        cmd_backfill_yymmdd_dates(conn, args.dry_run, args.limit)
    elif args.cmd == "backfill-filename-time-dates":
        cmd_backfill_filename_time_dates(conn, args.dry_run, args.limit)
    elif args.cmd == "backfill-exif-modified-dates":
        cmd_backfill_exif_modified_dates(conn, args.dry_run, args.limit)
    elif args.cmd == "reprocess-raw":
        cmd_reprocess_raw(conn, cfg, args.dry_run, args.limit)
    elif args.cmd == "backfill-pokemon-tags":
        cmd_backfill_pokemon_tags(conn, args.dry_run, args.limit)
    elif args.cmd == "scan-codes":
        stats = scan_codes(conn, cfg, limit=args.limit, dry_run=args.dry_run, recheck=args.recheck,
                           prioritize=not args.no_priority, budget_seconds=args.budget_seconds)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        if not args.dry_run:
            print("quick_check:", conn.execute("PRAGMA quick_check").fetchone()[0])
    elif args.cmd == "thumbs":
        cmd_thumbs(conn, cfg, args.workers, args.limit)
    elif args.cmd == "transcode":
        cmd_transcode(conn, cfg, args.limit)
    elif args.cmd == "pairs":
        compute_similar_pairs(conn)
    elif args.cmd == "similar":
        cmd_similar(conn, args.max_distance, args.limit)
    elif args.cmd == "mark-old":
        cmd_mark_old(conn, cfg, args.apply)
    elif args.cmd == "trash":
        cmd_trash(conn)
    elif args.cmd == "purge-trash":
        cmd_purge_trash(conn, cfg, args.days, args.yes)
    elif args.cmd == "hide-rules":
        rc = cmd_hide_rules(conn, args)
        conn.close()
        return rc
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
