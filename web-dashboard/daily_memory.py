# -*- coding: utf-8 -*-
"""🎬 매일 오전 8시 'N년 전 오늘' 추억 영상 (ffmpeg 전용 · 임시 저장 · LLM 불필요).

오늘의 MM-DD 와 같은 날 찍은 지난 해들의 사진·동영상을 모아 하나의 MP4 슬라이드쇼로 만듭니다.
LLM/GPU 없이 라즈베리파이의 ffmpeg 만으로 동작하고, 사진 제목·촬영 연도는 이미 photo_index.db 에
있는 값만 씁니다.

- 영구 저장 없음: `.runtime/daily_memory/today.mp4` 와 `meta.json` (+ 합성 배경 음악 캐시) 만 유지합니다.
  새로 만들면 임시 파일에 쓴 뒤 `os.replace` 로 덮어쓰고, 남은 임시 파일은 정리합니다.
- 민감·숨김 제외: photo_flags.sensitive = 1 또는 hidden = 1 인 사진·동영상은 절대 넣지 않습니다.
  `missing = 0` 이고 실제 디스크에 파일이 있는 것만 씁니다.
- 매일 08:00 (Asia/Seoul) 이후 오늘 영상이 아직 없으면 백그라운드 데몬 워처(`daily_memory_watcher`)가
  하루 1회 자동으로 만듭니다. 실패하면 5분 → 15분 → 30분 간격으로 짧게 다시 시도합니다(하루 4회까지).
- 관리자 수동 다시 만들기: POST /api/daily-memory/generate

라우트
    GET  /api/daily-memory/status   (로그인 사용자) 상태 JSON
    GET  /api/daily-memory/video    (로그인 사용자) today.mp4 Range 스트리밍 (Cache-Control: no-store)
    GET  /api/daily-memory/download (로그인 사용자) today.mp4 파일로 내려받기 (첨부)
    POST /api/daily-memory/telegram (관리자)       텔레그램으로 오늘의 추억 영상 보내기
    POST /api/daily-memory/generate (관리자)       지금 백그라운드로 다시 생성

환경변수
    DASHBOARD_DAILY_MEMORY_WATCHER=0          백그라운드 워처 끄기
    DASHBOARD_DAILY_MEMORY_WATCHER_SECONDS    워처 점검 간격(초, 기본 60)
    DASHBOARD_DAILY_MEMORY_DIR                저장 폴더(기본 .runtime/daily_memory)
    DASHBOARD_DAILY_MEMORY_FONT               연도 배지에 쓸 한글 폰트 파일 경로
    DASHBOARD_DAILY_MEMORY_MUSIC_DIR          배경 음악 폴더(기본 data/daily_memory_music).
                                              mp3·m4a·ogg·wav·flac 를 넣어 두면 날짜마다 돌아가며 한 곡을 씁니다.
                                              폴더가 비어 있으면 직접 합성한 잔잔한 피아노 루프를 씁니다.
    DASHBOARD_DAILY_MEMORY_MUSIC=0            배경 음악 끄기
    DASHBOARD_FFMPEG                          ffmpeg 실행 파일 경로(기본 PATH 의 ffmpeg)
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from array import array
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import photos  # noqa: E402  (photo_index.db 연결·원본 경로 확인은 사진 탭과 같은 규칙을 씁니다)
import photo_ai  # noqa: E402  (HEIC·EXIF 방향·보기 회전을 반영한 JPEG 준비에 씁니다)

try:
    from zoneinfo import ZoneInfo
    KST = ZoneInfo("Asia/Seoul")
except Exception:   # pragma: no cover — tzdata 가 없는 환경
    KST = timezone(timedelta(hours=9))

# 저장 위치(임시 파일 2개만 유지) — 테스트에서는 이 값을 임시 폴더로 바꿔 씁니다
RUNTIME_DIR = Path(os.environ.get("DASHBOARD_DAILY_MEMORY_DIR") or (PROJECT_ROOT / ".runtime" / "daily_memory"))
VIDEO_NAME = "today.mp4"
META_NAME = "meta.json"

OUTPUT_WIDTH = 1280
OUTPUT_HEIGHT = 720
IMAGE_PREPARE_MAX_SIDE = max(OUTPUT_WIDTH, OUTPUT_HEIGHT) * 2   # ffmpeg 에 넘기기 전 JPEG 긴 변 상한
FPS = 30
PHOTO_SECONDS = 3.5        # 사진 한 장이 화면에 머무는 시간(앞뒤 전환 포함)
VIDEO_MAX_SECONDS = 4.0
VIDEO_MIN_SECONDS = 0.2
CLIP_MIN_SECONDS = 1.6     # 아주 짧은 동영상은 마지막 프레임을 늘려 이 길이를 채웁니다(전환이 겹칠 수 있게)
FADE_SECONDS = 0.35        # 전환 없는 fallback 에서 클립마다 쓰는 짧은 페이드
XFADE_SECONDS = 0.8        # 클립 사이 디졸브(겹쳐 사라지기) 길이
INTRO_FADE_SECONDS = 0.6
OUTRO_FADE_SECONDS = 1.2
ZOOM_MAX = 1.05
ZOOM_UPSCALE = 3           # zoompan 전에 3배로 키워 정수 좌표 반올림으로 생기는 떨림을 1/3 픽셀로 줄입니다
MUSIC_FADE_IN_SECONDS = 1.0
MUSIC_FADE_OUT_SECONDS = 2.5
MUSIC_VOLUME = 1.4
MUSIC_EXTENSIONS = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac")
MUSIC_DIR = Path(os.environ.get("DASHBOARD_DAILY_MEMORY_MUSIC_DIR") or (PROJECT_ROOT / "data" / "daily_memory_music"))
SYNTH_MUSIC_NAME = "bgm_synth_v1.wav"   # 합성 배경 음악 캐시 (한 번 만들면 계속 씀)
MAX_ITEMS = 15              # 영상에 넣는 사진·동영상 최대 장수 (연도별 고르게 샘플링)
AUTO_HOUR = 8               # 매일 오전 8시 이후 첫 점검에서 오늘 영상을 만듭니다

WATCHER_ENV = "DASHBOARD_DAILY_MEMORY_WATCHER"
WATCHER_INTERVAL_ENV = "DASHBOARD_DAILY_MEMORY_WATCHER_SECONDS"
WATCHER_INITIAL_DELAY_ENV = "DASHBOARD_DAILY_MEMORY_INITIAL_DELAY"
WATCHER_INTERVAL_SECONDS = 60.0
WATCHER_INITIAL_DELAY_SECONDS = 15.0

FAIL_RETRY_DELAYS = (5 * 60, 15 * 60, 30 * 60)   # 실패 뒤 다시 시도하기까지의 간격(초)
MAX_ATTEMPTS_PER_DAY = 4                          # 하루 최대 시도 횟수(첫 시도 + 재시도 3번)
GENERATING_STALE_SECONDS = 600                    # 이보다 오래 'generating' 이면 중단된 것으로 봅니다
FFMPEG_TIMEOUT_SECONDS = 600
PREFLIGHT_TIMEOUT_SECONDS = 30

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

# 한글 폰트가 있는 곳(라즈베리파이 OS·우분투 공통 경로). 없으면 연도 숫자만(ASCII) 표시하고,
# 그마저도 못 찾으면 배지를 생략합니다 — ffmpeg drawtext 로 인한 실패를 막는 안전한 fallback 입니다.
KOREAN_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.otf",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/usr/share/fonts/truetype/nanum/NanumBarunGothic.ttf",
    "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)
FALLBACK_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)

bp = Blueprint("daily_memory", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False, "allowed_tags": lambda: []}

_meta_lock = threading.RLock()          # meta·state 보호
_generation_lock = threading.Lock()     # 한 번에 하나만 생성
_state = {"generating": False, "started_at": None, "thread": None, "reason": None}

_watcher_lock = threading.Lock()
_watcher_thread = None
_watcher_stop_event = None


class DailyMemoryError(Exception):
    """생성 실패 — 화면/상태 JSON 에 그대로 남길 한국어 사유."""


# ---------------------------------------------------------------- 시간·파일 도우미

def _now_kst(now=None):
    if now is None:
        return datetime.now(KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


def _today_str(now=None):
    return _now_kst(now).strftime("%Y-%m-%d")


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _meta_path():
    return Path(RUNTIME_DIR) / META_NAME


def _video_path():
    return Path(RUNTIME_DIR) / VIDEO_NAME


def _read_meta():
    try:
        with open(_meta_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(meta):
    """meta.json 을 임시 파일에 쓰고 원자적으로 교체합니다."""
    folder = Path(RUNTIME_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    path = _meta_path()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _prune_runtime_dir():
    """today.mp4 · meta.json 외의 남은 임시 파일을 지웁니다 (디스크가 쌓이지 않게)."""
    folder = Path(RUNTIME_DIR)
    if not folder.is_dir():
        return
    keep = {VIDEO_NAME, META_NAME, SYNTH_MUSIC_NAME}
    for entry in folder.iterdir():
        if entry.name in keep:
            continue
        try:
            if entry.is_file() or entry.is_symlink():
                entry.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 후보 사진·동영상

CANDIDATE_SQL = """
SELECT p.id, p.sha256, p.taken_at, COALESCE(p.media_type, 'image') AS media_type,
       p.duration, p.width, p.height,
       COALESCE(fl.user_title, '') AS user_title,
       COALESCE(fl.rotation, 0) AS rotation,
       COALESCE(ai.caption, '') AS caption
FROM photos p
LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
LEFT JOIN photo_ai ai ON ai.sha256 = p.sha256
WHERE p.taken_at IS NOT NULL
  AND substr(p.taken_at, 6, 5) = ?
  AND CAST(substr(p.taken_at, 1, 4) AS INTEGER) < ?
  AND COALESCE(fl.sensitive, 0) = 0
  AND COALESCE(fl.hidden, 0) = 0
  AND (p.error IS NULL OR p.error = '')
  AND EXISTS (SELECT 1 FROM photo_files f
              WHERE f.photo_id = p.id AND COALESCE(f.missing, 0) = 0)
ORDER BY p.taken_at ASC, p.id ASC
"""


def _spread(items, count):
    """`items` 에서 시간순으로 고르게 `count` 장을 고릅니다 (맨 앞·맨 뒤 포함)."""
    n = len(items)
    if count <= 0 or n == 0:
        return []
    if count >= n:
        return list(items)
    if count == 1:
        return [items[n // 2]]
    idxs = sorted({int(round(i * (n - 1) / (count - 1))) for i in range(count)})
    return [items[i] for i in idxs]


def sample_items(items, limit=MAX_ITEMS):
    """연도별로 고르게 최대 `limit` 장을 고르고, 오래된 → 최신(촬영일) 순으로 돌려줍니다.

    - 연도를 번갈아 가며 한 장씩 채워 특정 해에 쏠리지 않게 합니다.
    - 한 해 안에서는 하루 시간순으로 고르게 퍼진 사진을 뽑습니다.
    """
    valid = [it for it in (items or []) if it.get("taken_at")]
    if not valid or limit <= 0:
        return []
    by_year = defaultdict(list)
    for it in valid:
        try:
            year = int(str(it["taken_at"])[:4])
        except (TypeError, ValueError):
            continue
        item = dict(it)
        item["year"] = year
        by_year[year].append(item)
    for year in by_year:
        by_year[year].sort(key=lambda it: (str(it.get("taken_at") or ""), int(it.get("id") or 0)))

    years_sorted = sorted(by_year)
    total_avail = sum(len(by_year[y]) for y in years_sorted)
    target = min(limit, total_avail)
    # 연도를 번갈아 한 장씩 몫을 나눠 주고(오래된 해부터), 부족한 해는 건너뜁니다.
    alloc = {y: 0 for y in years_sorted}
    remaining = target
    while remaining > 0:
        progressed = False
        for year in years_sorted:
            if remaining <= 0:
                break
            if alloc[year] < len(by_year[year]):
                alloc[year] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    # 정해진 몫을 그 해의 하루 시간선 안에서 고르게 펼쳐 뽑습니다.
    picked = []
    for year in years_sorted:
        picked.extend(_spread(by_year[year], alloc[year]))
    picked.sort(key=lambda it: (str(it.get("taken_at") or ""), int(it.get("id") or 0)))
    return picked


def collect_candidates(today=None, limit=MAX_ITEMS):
    """오늘(MM-DD)과 같은 날 찍은 지난 해들의 사진·동영상 후보.

    민감·숨김·missing 파일은 제외하고, 실제 디스크에 파일이 있는 것만 골라
    연도별로 고르게 `limit` 장까지 돌려줍니다.
    """
    day = today.date() if isinstance(today, datetime) else (today or _now_kst().date())
    conn, cfg = photos._db()
    if conn is None:
        return []
    try:
        rows = conn.execute(CANDIDATE_SQL, (day.strftime("%m-%d"), day.year)).fetchall()
        valid = []
        for row in rows:
            pid = int(row["id"])
            try:
                path = photos._source_path(conn, cfg, pid)
            except Exception:
                path = None
            if path is None or not Path(path).is_file():
                continue   # 매체 연결 끊김·파일 없음 — 영상에 넣을 수 없습니다
            media_type = str(row["media_type"] or "image").lower()
            if media_type not in ("image", "video"):
                media_type = "image"
            valid.append({
                "id": pid,
                "sha256": row["sha256"],
                "taken_at": str(row["taken_at"] or ""),
                "year": int(str(row["taken_at"])[:4]),
                "media_type": media_type,
                "duration": row["duration"],
                "width": row["width"],
                "height": row["height"],
                "rotation": int(row["rotation"] or 0),
                "path": str(path),
                "user_title": str(row["user_title"] or "").strip(),
                "caption": str(row["caption"] or "").strip(),
            })
        return sample_items(valid, limit=limit)
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------- ffmpeg

FFMPEG_BIN = "ffmpeg"
FFPROBE_BIN = "ffprobe"


def _ffmpeg_exe():
    """ffmpeg 실행 파일 경로. 환경변수 DASHBOARD_FFMPEG 로 바꿀 수 있습니다."""
    return os.environ.get("DASHBOARD_FFMPEG") or FFMPEG_BIN


def ffmpeg_available():
    return bool(shutil.which(_ffmpeg_exe()))


def find_font():
    """연도 배지용 폰트 (경로, 한글지원여부). 없으면 (None, False)."""
    env = (os.environ.get("DASHBOARD_DAILY_MEMORY_FONT") or "").strip()
    if env and Path(env).is_file():
        return env, True
    for cand in KOREAN_FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand, True
    if shutil.which("fc-match"):
        try:
            out = subprocess.run(["fc-match", "-f", "%{file}", ":lang=ko"], capture_output=True,
                                 text=True, timeout=5)
            found = out.stdout.strip()
            if out.returncode == 0 and found and Path(found).is_file():
                return found, True
        except (OSError, subprocess.SubprocessError):
            pass
    for cand in FALLBACK_FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand, False
    return None, False


def _filter_quote(value):
    """ffmpeg filtergraph 에 넣을 경로: 백슬래시를 / 로, 따옴표·콜론을 escape."""
    text = str(value).replace("\\", "/")
    return text.replace(":", "\\:").replace("'", "\\'")


def _escape_text(value):
    """drawtext text='...' 안에 넣을 문자열 escape."""
    return str(value).replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")


def video_clip_seconds(item):
    """동영상은 앞부분 최대 4초 (아주 짧으면 있는 만큼)."""
    try:
        dur = float(item.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0:
        return VIDEO_MAX_SECONDS
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, dur))


def _normalized_rotation(value):
    """시계 방향 보기 회전(0/90/180/270). 그 밖의 값은 0."""
    try:
        rot = int(value or 0) % 360
    except (TypeError, ValueError):
        return 0
    return rot if rot in (90, 180, 270) else 0


def video_rotation_filter(item):
    """동영상에 적용할 ffmpeg 회전 필터 (rotation 은 시계 방향 각도)."""
    rot = _normalized_rotation(item.get("rotation"))
    if rot == 90:
        return "transpose=1"      # 시계 방향 90°
    if rot == 180:
        return "hflip,vflip"
    if rot == 270:
        return "transpose=2"      # 시계 반대 방향 90° = 시계 방향 270°
    return ""


def prepare_image_items(items, folder):
    """이미지 항목을 HEIC 타일 깨짐·EXIF 방향·DB 보기 회전을 반영한 JPEG 임시 파일로 바꿔 돌려줍니다.

    - `.HEIC`/`.HEIF` 원본을 ffmpeg 에 그대로 넘기면 완성된 사진이 아니라 타일 한 조각이 들어가므로
      photo_ai.prepare_image(pillow_heif · ImageOps.exif_transpose · rotate(-rotation))로 먼저 JPEG 로 만듭니다.
      이때 EXIF 방향까지 반영되므로 ffmpeg 이중 회전은 일어나지 않습니다(임시 JPEG 에는 EXIF 방향이 없습니다).
    - 동영상 항목은 그대로 두고 회전은 build_ffmpeg_command 의 filter(transpose/hflip)에서 적용합니다.
    - 이미지를 준비하지 못하면 경고를 남기고 그 항목은 건너뜁니다.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    prepared_list = []
    for idx, item in enumerate(items or []):
        kind = "video" if str(item.get("media_type") or "image").lower() == "video" else "image"
        if kind == "video":
            prepared_list.append(dict(item))
            continue
        src = str(item.get("path") or "")
        rotation = _normalized_rotation(item.get("rotation"))
        try:
            jpeg = photo_ai.prepare_image(src, IMAGE_PREPARE_MAX_SIDE, rotation=rotation)
            if not jpeg:
                raise ValueError("빈 이미지")
            dest = folder / f"img_{idx:02d}_{int(item.get('id') or idx)}.jpg"
            dest.write_bytes(jpeg)
        except Exception as exc:
            print(f"[!] daily_memory: 이미지 준비 실패 — 건너뜁니다 (id={item.get('id')}, "
                  f"{Path(src).name}): {type(exc).__name__}: {exc}", flush=True)
            continue
        prepared = dict(item)
        prepared["source_path"] = src
        prepared["path"] = str(dest)
        prepared_list.append(prepared)
    return prepared_list


def _photo_chain(idx, dur, use_zoom):
    """사진 한 장 → (입력 옵션, 필터 목록). 줌은 프레임 번호에 비례하는 일정한 속도로 아주 약하게."""
    w, h, fps = OUTPUT_WIDTH, OUTPUT_HEIGHT, FPS
    fit = [
        f"scale={w}:{h}:force_original_aspect_ratio=decrease",
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x111111",
        "setsar=1",
    ]
    if not use_zoom:
        return ["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}"], fit + [f"fps={fps}"]
    frames = max(2, int(round(dur * fps)))
    amount = ZOOM_MAX - 1.0
    # 짝수 번째는 천천히 다가가고, 홀수 번째는 천천히 물러나 장면마다 같은 움직임이 반복되지 않게 합니다
    if idx % 2 == 0:
        zoom = f"1+{amount:.4f}*on/{frames - 1}"
    else:
        zoom = f"{ZOOM_MAX:.4f}-{amount:.4f}*on/{frames - 1}"
    up = ZOOM_UPSCALE
    return [], fit + [
        f"scale={w * up}:{h * up}:flags=bicubic",
        f"zoompan=z='{zoom}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2'"
        f":d={frames}:s={w}x{h}:fps={fps}",
    ]


def build_ffmpeg_command(items, output_path, use_zoom=True, badge=True, font=None,
                         music=None, transition=True):
    """사진·동영상을 1280x720 30fps H.264(yuv420p) +faststart 슬라이드쇼로 만드는 ffmpeg 명령.

    transition=True 면 클립 사이를 xfade 디졸브로 겹쳐 잇고, music 이 있으면 AAC 배경 음악을 넣습니다.
    반환: (cmd 리스트, 예상 길이(초))
    """
    w, h, fps = OUTPUT_WIDTH, OUTPUT_HEIGHT, FPS
    inputs = []
    chains = []
    durations = []
    for idx, item in enumerate(items):
        kind = "video" if str(item.get("media_type") or "image").lower() == "video" else "image"
        if kind == "video":
            src = video_clip_seconds(item)
            dur = max(src, CLIP_MIN_SECONDS) if transition else src
            inputs += ["-t", f"{src:.3f}", "-i", str(item["path"])]
            chain = []
            rotation_filter = video_rotation_filter(item)
            if rotation_filter:
                chain.append(rotation_filter)
            chain += [
                f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x111111",
                "setsar=1",
                f"fps={fps}",
            ]
            if dur > src:
                chain.append(f"tpad=stop_mode=clone:stop_duration={dur - src + 0.1:.3f}")
        else:
            dur = PHOTO_SECONDS
            opts, chain = _photo_chain(idx, dur, use_zoom)
            inputs += [*opts, "-i", str(item["path"])]
        chain.append("format=yuv420p")
        if not transition:
            fade = min(FADE_SECONDS, max(0.08, dur / 4.0))
            chain.append(f"fade=t=in:st=0:d={fade:.3f}")
            chain.append(f"fade=t=out:st={max(0.0, dur - fade):.3f}:d={fade:.3f}")
        if badge and font and font[0]:
            korean = bool(font[1]) if isinstance(font, (tuple, list)) else True
            font_path = font[0] if isinstance(font, (tuple, list)) else font
            year = item.get("year") or str(item.get("taken_at") or "")[:4]
            text = f"{year}년 오늘" if korean else f"{year}"
            chain.append(
                f"drawtext=fontfile='{_filter_quote(font_path)}':text='{_escape_text(text)}'"
                f":expansion=none:fontcolor=white:fontsize=34:box=1:boxcolor=black@0.55:boxborderw=12"
                f":x=28:y=h-th-28"
            )
        chain += [f"trim=duration={dur:.3f}", "setpts=PTS-STARTPTS", f"fps={fps}", "settb=AVTB",
                  "format=yuv420p", "setparams=range=limited"]
        chains.append(f"[{idx}:v]" + ",".join(chain) + f"[v{idx}]")
        durations.append(dur)

    n = len(items)
    if transition and n > 1:
        xf = min(XFADE_SECONDS, min(durations) / 2.0)
        prev = "[v0]"
        elapsed = durations[0]
        for idx in range(1, n):
            offset = elapsed - xf
            out = f"[x{idx}]"
            chains.append(f"{prev}[v{idx}]xfade=transition=fade:duration={xf:.3f}:offset={offset:.3f}{out}")
            prev = out
            elapsed = offset + durations[idx]
        total = elapsed
        joined = prev
    else:
        total = sum(durations)
        if n > 1:
            chains.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[cat]")
            joined = "[cat]"
        else:
            joined = "[v0]"
    if transition:
        intro = min(INTRO_FADE_SECONDS, total / 4.0)
        outro = min(OUTRO_FADE_SECONDS, total / 4.0)
        chains.append(f"{joined}fade=t=in:st=0:d={intro:.3f},"
                      f"fade=t=out:st={max(0.0, total - outro):.3f}:d={outro:.3f}[vout]")
    else:
        chains.append(f"{joined}null[vout]")

    audio_args = ["-an"]
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        fin = min(MUSIC_FADE_IN_SECONDS, total / 4.0)
        fout = min(MUSIC_FADE_OUT_SECONDS, total / 3.0)
        chains.append(
            f"[{n}:a]atrim=duration={total:.3f},asetpts=PTS-STARTPTS,"
            f"aformat=sample_rates=44100:channel_layouts=stereo,volume={MUSIC_VOLUME},"
            f"afade=t=in:st=0:d={fin:.3f},afade=t=out:st={max(0.0, total - fout):.3f}:d={fout:.3f}[aout]"
        )
        audio_args = ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"]

    graph = ";".join(chains)
    cmd = [
        _ffmpeg_exe(), "-y", "-v", "error", "-nostats", *inputs,
        "-filter_complex", graph, "-map", "[vout]", *audio_args,
        "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-t", f"{total:.3f}",
        str(output_path),
    ]
    return cmd, round(total, 3)


# ---------------------------------------------------------------- 배경 음악

def music_enabled():
    return _env_flag("DASHBOARD_DAILY_MEMORY_MUSIC", True)


def _music_files():
    folder = Path(MUSIC_DIR)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir()
                  if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS and not p.name.startswith("."))


# 다장조 C – G – Am – Em – F – C – F – G (한 마디 4박, 72bpm). 각 화음: (베이스, 아르페지오 음들) — MIDI 번호
_SYNTH_BPM = 72
_SYNTH_CHORDS = (
    (48, (60, 64, 67, 72)), (43, (59, 62, 67, 71)), (45, (60, 64, 69, 72)), (40, (59, 64, 67, 71)),
    (41, (60, 65, 69, 72)), (48, (60, 64, 67, 76)), (41, (60, 65, 69, 77)), (43, (59, 62, 67, 74)),
)
_SYNTH_RATE = 22050


def _midi_hz(note):
    return 440.0 * (2.0 ** ((note - 69) / 12.0))


def synthesize_music(path):
    """저작권 걱정 없는 잔잔한 피아노풍 루프(약 27초, 이어 붙여도 끊김 없음)를 WAV 로 만듭니다."""
    rate = _SYNTH_RATE
    beat = 60.0 / _SYNTH_BPM
    bar = beat * 4
    length = int(round(bar * len(_SYNTH_CHORDS) * rate))
    buf = [0.0] * length

    def add_note(start_sec, midi, amp, decay, ring):
        f = _midi_hz(midi)
        start = int(start_sec * rate)
        count = int(ring * rate)
        attack = int(0.012 * rate)
        w1 = 2.0 * math.pi * f / rate
        k = -1.0 / (decay * rate)
        for i in range(count):
            env = math.exp(k * i)
            if i < attack:
                env *= i / attack
            ph = w1 * i
            v = math.sin(ph) + 0.28 * math.sin(2 * ph) + 0.08 * math.sin(3 * ph)
            buf[(start + i) % length] += amp * env * v   # 끝에서 넘치는 여운은 앞쪽으로 감아 루프를 매끄럽게

    # 아르페지오 순서: 1-2-3-4-3-2-3-4 (8분음표)
    pattern = (0, 1, 2, 3, 2, 1, 2, 3)
    for b, (bass, notes) in enumerate(_SYNTH_CHORDS):
        t0 = b * bar
        add_note(t0, bass, 0.30, 1.8, 3.2)
        add_note(t0 + 2 * beat, bass + 12, 0.10, 1.2, 2.0)
        for j, pick in enumerate(pattern):
            amp = 0.15 if j % 2 == 0 else 0.11
            add_note(t0 + j * beat / 2, notes[pick], amp, 0.9, 1.8)

    # 아주 짧은 잔향 (두 개의 피드백 지연, 루프 감기 포함)
    for delay_sec, gain in ((0.113, 0.22), (0.171, 0.16)):
        d = int(delay_sec * rate)
        for _ in range(2):
            for i in range(length):
                buf[i] += gain * buf[i - d] * 0.5

    peak = max(1e-6, max(abs(v) for v in buf))
    scale = 0.55 * 32767 / peak
    pcm = array("h", (int(max(-32767, min(32767, v * scale))) for v in buf))
    tmp = Path(path).with_suffix(".tmp.wav")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    os.replace(tmp, path)
    return Path(path)


def pick_music(day=None):
    """오늘 쓸 배경 음악 (경로, 이름). 음악 폴더의 곡을 날짜마다 돌아가며, 없으면 합성 루프. 끄면 (None, None)."""
    if not music_enabled():
        return None, None
    files = _music_files()
    if files:
        day = day or _now_kst().date()
        chosen = files[day.toordinal() % len(files)]
        return chosen, chosen.name
    synth = Path(RUNTIME_DIR) / SYNTH_MUSIC_NAME
    try:
        if not (synth.is_file() and synth.stat().st_size > 1000):
            Path(RUNTIME_DIR).mkdir(parents=True, exist_ok=True)
            synthesize_music(synth)
        return synth, "synth"
    except (OSError, wave.Error, ValueError):
        return None, None


def _probe_item(item):
    """이 사진/동영상을 ffmpeg 가 실제로 열 수 있는지 짧게 확인합니다 (깨진 파일 하나로 전체가 실패하지 않게)."""
    try:
        if str(item.get("media_type") or "image") == "video":
            cmd = [_ffmpeg_exe(), "-v", "error", "-nostats", "-t", "0.5", "-i", str(item["path"]), "-f", "null", "-"]
        else:
            cmd = [_ffmpeg_exe(), "-v", "error", "-nostats", "-i", str(item["path"]), "-frames:v", "1", "-f", "null", "-"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=PREFLIGHT_TIMEOUT_SECONDS)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_duration(path):
    """만들어진 영상의 실제 길이(초). ffprobe 가 없으면 None."""
    if not shutil.which(FFPROBE_BIN):
        return None
    try:
        res = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=15)
        raw = (res.stdout or "").strip()
        if res.returncode == 0 and raw:
            value = float(raw)
            return round(value, 2) if value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _render_video(items, out_path, font=None, music=None):
    """여러 필터 구성을 차례로 시도해 MP4 를 만듭니다. (성공여부, 예상길이, 오류문, 음악포함여부)"""
    has_font = bool(font and font[0])
    plans = []   # (items, use_zoom, badge, transition, music)
    if has_font:
        plans.append((items, True, True, True, music))       # 1) 부드러운 줌 + 디졸브 + 배지 + 음악
    plans.append((items, True, False, True, music))           # 2) 배지(drawtext·폰트)가 문제면 배지 없이
    plans.append((items, False, False, True, music))          # 3) zoompan 이 문제면 정지 프레임으로
    plans.append((items, False, False, False, music))         # 4) xfade 가 문제면 이어 붙이기로
    plans.append((items, False, False, False, None))          # 5) 음악이 문제면 소리 없이
    images_only = [it for it in items if str(it.get("media_type") or "image") != "video"]
    if images_only and len(images_only) != len(items):
        plans.append((images_only, False, False, False, None))   # 6) 동영상 디코딩이 문제면 사진만으로

    seen = set()
    last_err = ""
    for plan_items, use_zoom, badge, transition, plan_music in plans:
        if not plan_items:
            continue
        key = (tuple(it.get("id") for it in plan_items), use_zoom, badge, transition, str(plan_music))
        if key in seen:
            continue
        seen.add(key)
        cmd, total = build_ffmpeg_command(plan_items, out_path, use_zoom=use_zoom, badge=badge, font=font,
                                          music=plan_music, transition=transition)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
        except FileNotFoundError:
            return False, 0.0, "ffmpeg 명령을 찾을 수 없습니다", False
        except subprocess.TimeoutExpired:
            last_err = "ffmpeg 시간이 너무 오래 걸립니다"
            out_path.unlink(missing_ok=True)
            continue
        except OSError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            out_path.unlink(missing_ok=True)
            continue
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return True, total, "", bool(plan_music)
        last_err = (res.stderr or "").strip()[-400:] or f"ffmpeg 종료 코드 {res.returncode}"
        out_path.unlink(missing_ok=True)
    return False, 0.0, last_err, False


# ---------------------------------------------------------------- 상태·생성

def status_payload(now=None):
    """화면·API 가 읽는 현재 상태.

    status: ready | generating | no_memories | failed | ffmpeg_missing
    """
    today = _today_str(now)
    with _meta_lock:
        meta = _read_meta()
        generating = bool(_state.get("generating"))
    out = {
        "status": "no_memories", "date": today, "item_count": 0, "years": [],
        "duration_sec": 0.0, "generated_at": None, "size_bytes": 0, "error": None,
        "attempts": 0, "last_attempt_at": None, "stale": False, "today": today,
        "scheduled_hour": AUTO_HOUR,
    }
    if generating:
        out["status"] = "generating"
        out["date"] = meta.get("date") if meta.get("date") == today else today
        out["attempts"] = int(meta.get("attempts") or 0) if meta.get("date") == today else 0
        out["last_attempt_at"] = meta.get("last_attempt_at")
        out["generated_at"] = meta.get("generated_at")
        return out
    if not meta:
        return out
    for key in ("status", "date", "item_count", "years", "duration_sec", "generated_at", "size_bytes",
                "error", "attempts", "last_attempt_at"):
        if key in meta:
            out[key] = meta[key]
    if out.get("status") == "generating":
        # 이 프로세스에서 도는 중이 아니다 — 시작 시각이 오래됐으면 중단된 것으로 안내
        out["status"] = "failed"
        out["error"] = out.get("error") or "영상 생성이 중단되었습니다"
    if out.get("status") == "ready":
        video = _video_path()
        if not video.is_file():
            out["status"] = "failed"
            out["error"] = "영상 파일이 없습니다"
            out["size_bytes"] = 0
        else:
            try:
                out["size_bytes"] = video.stat().st_size
            except OSError:
                out["size_bytes"] = 0
    out["today"] = today
    out["stale"] = out.get("date") != today
    out["scheduled_hour"] = AUTO_HOUR
    out["attempts"] = int(out.get("attempts") or 0)
    if out.get("years") is None:
        out["years"] = []
    return out


def _base_meta(today, status, *, attempts, now_iso, reason=None, **extra):
    meta = {
        "date": today, "status": status, "item_count": 0, "years": [],
        "duration_sec": 0.0, "generated_at": None, "size_bytes": 0, "error": None,
        "attempts": attempts, "started_at": now_iso, "last_attempt_at": now_iso,
        "reason": reason,
    }
    meta.update(extra)
    return meta


def _finish_meta(meta):
    with _meta_lock:
        _write_meta(meta)
    return meta


def _generate_locked(now=None, reason="auto"):
    """실제 생성 작업 (호출 쪽이 _generation_lock 을 잡고 _state['generating'] = True 로 둔 상태)."""
    now_kst = _now_kst(now)
    today = now_kst.strftime("%Y-%m-%d")
    now_iso = now_kst.isoformat(timespec="seconds")
    day = now_kst.date()

    folder = Path(RUNTIME_DIR)
    folder.mkdir(parents=True, exist_ok=True)

    with _meta_lock:
        old = _read_meta()
        attempts = (int(old.get("attempts") or 0) + 1) if old.get("date") == today else 1
        _write_meta(_base_meta(today, "generating", attempts=attempts, now_iso=now_iso, reason=reason))

    tmp = folder / f"{Path(VIDEO_NAME).stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
    try:
        items = collect_candidates(day)
        if not items:
            meta = _base_meta(today, "no_memories", attempts=attempts, now_iso=now_iso, reason=reason)
            return _finish_meta(meta)

        if not ffmpeg_available():
            meta = _base_meta(today, "ffmpeg_missing", attempts=attempts, now_iso=now_iso, reason=reason,
                              error="ffmpeg 명령을 찾을 수 없습니다")
            return _finish_meta(meta)

        # ffmpeg 전에 이미지를 준비(HEIC·EXIF 방향·DB 회전 반영 JPEG)한 뒤,
        # 깨진 파일 하나가 전체 생성을 막지 않도록 열 수 있는 것만 남깁니다.
        # 임시 JPEG 폴더는 with 블록을 벗어날 때(성공·실패 모두) 반드시 지워집니다.
        playable = []
        with tempfile.TemporaryDirectory(prefix="daily-memory-") as prep_dir:
            for item in prepare_image_items(items, prep_dir):
                if _probe_item(item):
                    playable.append(item)
            if not playable:
                meta = _base_meta(today, "no_memories", attempts=attempts, now_iso=now_iso, reason=reason,
                                  error="읽을 수 있는 사진·동영상이 없습니다")
                return _finish_meta(meta)

            font = find_font()
            music, music_name = pick_music(day)
            ok, planned, err, with_music = _render_video(playable, tmp, font=font, music=music)
            if not ok:
                raise DailyMemoryError(err or "ffmpeg 가 영상을 만들지 못했습니다")

        os.replace(tmp, _video_path())
        size_bytes = _video_path().stat().st_size
        duration = _probe_duration(_video_path())
        if duration is None or duration <= 0:
            duration = float(planned or 0.0)
        years = sorted({int(it["year"]) for it in playable}, reverse=True)
        meta = _base_meta(today, "ready", attempts=attempts, now_iso=now_iso, reason=reason,
                          item_count=len(playable), years=years,
                          duration_sec=round(float(duration), 2), generated_at=now_iso,
                          size_bytes=int(size_bytes), error=None,
                          music=music_name if with_music else None,
                          items=[{"id": int(it["id"]), "year": int(it["year"]),
                                  "media_type": it.get("media_type") or "image",
                                  "taken_at": it.get("taken_at")} for it in playable])
        return _finish_meta(meta)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}".strip()[:400]
        meta = _base_meta(today, "failed", attempts=attempts, now_iso=now_iso, reason=reason, error=err)
        return _finish_meta(meta)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        _prune_runtime_dir()


def _begin_generation(now=None, reason="auto"):
    """생성 잠금을 잡고 상태를 generating 으로 바꿉니다. 이미 도는 중이면 False."""
    if not _generation_lock.acquire(blocking=False):
        return False
    with _meta_lock:
        _state["generating"] = True
        _state["started_at"] = _now_kst(now).isoformat(timespec="seconds")
        _state["reason"] = reason
    return True


def _end_generation():
    with _meta_lock:
        _state["generating"] = False
        _state["started_at"] = None
        _state["reason"] = None
        _state["thread"] = None
    try:
        _generation_lock.release()
    except RuntimeError:
        pass


def generate(now=None, reason="manual"):
    """오늘의 추억 영상을 지금 동기로 만듭니다. 이미 만들고 있으면 None. 예외를 밖으로 던지지 않습니다."""
    if not _begin_generation(now=now, reason=reason):
        return None
    try:
        return _generate_locked(now=now, reason=reason)
    finally:
        _end_generation()


def _run_generation_in_thread(now, reason):
    try:
        _generate_locked(now=now, reason=reason)
    except Exception:
        pass   # _generate_locked 가 스스로 실패 meta 를 남깁니다
    finally:
        _end_generation()


def start_generation(now=None, reason="manual"):
    """백그라운드 스레드로 생성을 시작합니다. 이미 도는 중이면 started=False."""
    if not _begin_generation(now=now, reason=reason):
        return {"started": False, "status": "generating"}
    thread = threading.Thread(target=_run_generation_in_thread, args=(now, reason),
                              name="daily-memory-generate", daemon=True)
    with _meta_lock:
        _state["thread"] = thread
    thread.start()
    return {"started": True, "status": "generating"}


# ---------------------------------------------------------------- 08:00 워처 (하루 1회)

def is_due(now=None):
    """지금 자동 생성할 때인가 — 매일 08:00(KST) 이후, 오늘 영상이 아직 없을 때만.

    실패했으면 5분 → 15분 → 30분 간격으로 다시 시도하고 하루 MAX_ATTEMPTS_PER_DAY 번에서 멈춥니다.
    """
    now_kst = _now_kst(now)
    if now_kst.hour < AUTO_HOUR:
        return False
    today = now_kst.strftime("%Y-%m-%d")
    with _meta_lock:
        if _state.get("generating"):
            return False
        meta = _read_meta()
    if not meta or meta.get("date") != today:
        return True   # 오늘은 아직 시도하지 않았습니다
    status = meta.get("status")
    if status == "ready":
        return not _video_path().is_file()
    if status in ("no_memories", "ffmpeg_missing"):
        return False   # 오늘은 이미 판정을 마쳤습니다
    if status == "generating":
        # 이 프로세스가 도는 중이 아니다 — 시작한 지 얼마 안 됐으면 조금 더 기다리고,
        # 오래됐으면(중단) 다시 시도합니다.
        started = _parse_iso(meta.get("started_at"))
        if started is not None and (now_kst - started).total_seconds() < GENERATING_STALE_SECONDS:
            return False
        return True
    if status == "failed":
        attempts = int(meta.get("attempts") or 0)
        if attempts >= MAX_ATTEMPTS_PER_DAY:
            return False
        last = _parse_iso(meta.get("last_attempt_at") or meta.get("started_at"))
        delay = FAIL_RETRY_DELAYS[min(max(attempts - 1, 0), len(FAIL_RETRY_DELAYS) - 1)]
        if last is not None and (now_kst - last).total_seconds() < delay:
            return False
        return True
    return True


def run_watcher_tick(now=None):
    """워처가 한 번 점검합니다. 조건이 맞으면 자동 생성을 시작합니다."""
    if not is_due(now):
        return {"started": False, "reason": "not_due"}
    result = start_generation(now=now, reason="auto")
    result["reason"] = "due" if result.get("started") else "already_generating"
    return result


def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 워처 스레드를 띄우지 않습니다."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None)
    if str(getattr(spec, "name", "") or "").split(".")[0] in ("unittest", "pytest"):
        return True
    main_file = os.path.basename(getattr(main_mod, "__file__", "") or "")
    if main_file.startswith("test_") or main_file.endswith("_test.py") or main_file in ("pytest", "py.test"):
        return True
    return False


def _env_flag(name, default=True):
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_float(name, default, minimum):
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    return max(minimum, value)


def watcher_enabled(app=None):
    if not _env_flag(WATCHER_ENV, True):
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def watcher_interval():
    return _env_float(WATCHER_INTERVAL_ENV, WATCHER_INTERVAL_SECONDS, 1.0)


def watcher_initial_delay():
    return _env_float(WATCHER_INITIAL_DELAY_ENV, WATCHER_INITIAL_DELAY_SECONDS, 0.0)


def _watcher_loop(stop_event, interval, initial_delay):
    if initial_delay > 0 and stop_event.wait(initial_delay):
        return
    while not stop_event.is_set():
        try:
            run_watcher_tick()
        except Exception:
            pass   # 워처 스레드는 어떤 오류에도 죽지 않습니다
        if stop_event.wait(interval):
            break


def start_watcher(app=None):
    """매일 08:00 이후 오늘 영상을 만드는 데몬 스레드 하나만 띄웁니다."""
    global _watcher_thread, _watcher_stop_event
    if not watcher_enabled(app):
        return None
    with _watcher_lock:
        if _watcher_thread is not None and _watcher_thread.is_alive():
            return _watcher_thread
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_watcher_loop,
            args=(stop_event, watcher_interval(), watcher_initial_delay()),
            name="daily_memory_watcher", daemon=True,
        )
        _watcher_stop_event = stop_event
        _watcher_thread = thread
        thread.start()
        return thread


def stop_watcher(timeout=2.0):
    global _watcher_thread, _watcher_stop_event
    with _watcher_lock:
        thread, event = _watcher_thread, _watcher_stop_event
        _watcher_thread = None
        _watcher_stop_event = None
    if event is not None:
        event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    return thread is None or not thread.is_alive()


# ---------------------------------------------------------------- 라우트

def _unauthorized():
    return jsonify({"error": "Unauthorized"}), 403


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


@bp.before_request
def _require_login():
    if not _auth["is_authenticated"]():
        return _unauthorized()
    if request.method not in ("GET", "HEAD") and not _auth["is_admin"]():
        return _admin_required()
    # 🔖 허용 사진 태그가 설정된 비관리자에게는 전체 사진으로 만드는 'N년 전 오늘' 영상을 보여 주지 않습니다
    # (사진 열람 제한을 우회해 영상으로 다른 사진을 보게 되는 것을 막습니다)
    if request.method in ("GET", "HEAD") and not _auth["is_admin"]() and _allowed_tags_restricted():
        return jsonify({"error": "허용 사진 태그가 설정된 계정은 오늘의 추억 영상을 볼 수 없습니다",
                        "code": "tag_restricted", "allowed_tags_only": True}), 403
    return None


def _allowed_tags_restricted() -> bool:
    try:
        raw = _auth.get("allowed_tags", lambda: [])() or []
    except Exception:
        return True   # 확인하지 못하면 막습니다
    return any(str(t or "").strip() for t in raw)


@bp.route("/api/daily-memory/status", methods=["GET"])
def api_daily_memory_status():
    return jsonify(status_payload())


@bp.route("/api/daily-memory/video", methods=["GET"])
def api_daily_memory_video():
    payload = status_payload()
    path = _video_path()
    if payload.get("status") != "ready" or payload.get("stale") or not path.is_file():
        return jsonify({"error": "오늘의 추억 영상이 아직 없습니다", "code": "not_ready",
                        "status": payload.get("status")}), 404
    try:
        resp = send_file(path, mimetype="video/mp4", conditional=True)
    except OSError:
        return jsonify({"error": "영상 파일을 읽지 못했습니다"}), 404
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _ready_video():
    """오늘의 영상이 만들어져 있고 오늘이면 (path, payload), 아니면 (None, payload)."""
    payload = status_payload()
    path = _video_path()
    if payload.get("status") != "ready" or payload.get("stale") or not path.is_file():
        return None, payload
    return path, payload


def _not_ready(payload):
    return jsonify({"error": "오늘의 추억 영상이 아직 없습니다", "code": "not_ready",
                    "status": payload.get("status")}), 404


@bp.route("/api/daily-memory/download", methods=["GET"])
def api_daily_memory_download():
    path, payload = _ready_video()
    if path is None:
        return _not_ready(payload)
    day = payload.get("date") or _now_kst().strftime("%Y-%m-%d")
    try:
        resp = send_file(path, mimetype="video/mp4", as_attachment=True,
                         download_name=f"N년전오늘_{day}.mp4", conditional=True)
    except OSError:
        return jsonify({"error": "영상 파일을 읽지 못했습니다"}), 404
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/api/daily-memory/telegram", methods=["POST"])
def api_daily_memory_telegram():
    """body: {to: [chat_id], caption}. 오늘의 추억 영상을 텔레그램으로 보냅니다 (관리자)."""
    path, payload = _ready_video()
    if path is None:
        return _not_ready(payload)
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    try:
        chat_ids = [int(c) for c in (body.get("to") or [])]
    except (TypeError, ValueError):
        return jsonify({"error": "받는 사람을 목록에서 고르세요"}), 400
    if not chat_ids:
        return jsonify({"error": "받는 사람을 목록에서 고르세요"}), 400
    import photo_share
    conn, _ = photos._db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        day = payload.get("date") or _now_kst().strftime("%Y-%m-%d")
        result = photo_share.send_video_file(conn, path, chat_ids, str(body.get("caption") or ""),
                                              name=f"N년전오늘_{day}.mp4")
        return jsonify(result), (200 if result.get("sent") else 502)
    except photo_share.ShareError as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.close()


@bp.route("/api/daily-memory/generate", methods=["POST"])
def api_daily_memory_generate():
    result = start_generation(reason="manual")
    payload = status_payload()
    payload["started"] = bool(result.get("started"))
    return jsonify(payload), (202 if result.get("started") else 200)


def register_daily_memory_routes(app, is_authenticated, is_admin, allowed_tags=None):
    """Blueprint 를 붙이고 백그라운드 워처(매일 08:00)를 시작합니다."""
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    _auth["allowed_tags"] = allowed_tags or (lambda: [])
    app.register_blueprint(bp)
    start_watcher(app)
