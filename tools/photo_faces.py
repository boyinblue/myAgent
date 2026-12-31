#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 속 얼굴 임베딩으로 인물(사람)을 묶고 이름을 붙이는 도구 (인물 라벨링).

- llm-dashboard(PC)의 POST /v1/faces/detect (InsightFace buffalo_l, 512차원 ArcFace 임베딩)를 불러
  사진마다 얼굴 위치(정규화 bbox)와 임베딩을 photo_index.db 의 photo_faces 에 저장합니다.
- 이미 이름을 붙인 사람(people)의 **모든** 얼굴 임베딩과 비교해, 닮은 얼굴은 자동으로 같은 사람으로 잇습니다.
  한 사람에게 여러 임베딩을 허용하므로 자라는 아이들(선우·서준)도 나이대별 얼굴이 이어집니다.
- 이름이 없는 얼굴들은 순수 파이썬 Greedy centroid 클러스터링으로 비슷한 끼리 묶어 두고(cluster_id),
  관리자가 대시보드 🛠 사진 관리 → 👥 인물 라벨링에서 그룹에 이름을 한 번만 붙이면
  photo_faces.person_id 와 photo_tags(source='face') 가 연결됩니다.
- numpy/sklearn 없이 표준 라이브러리(struct, math)만으로 동작합니다 (라즈베리파이).
- 민감 사진(photo_flags.sensitive=1)은 자동 스캔에서 빼 둡니다(숨김 사진은 포함).
  (people·photo_faces 는 민감·숨김 표시와 별개입니다 — 숨김 사진에 얼굴을 붙여도 사진은 계속 숨김입니다.)
- 얼굴 검출에 쓸 사진은 photo_ai.prepare_image 로 EXIF 방향·대시보드 회전을 반영해 줄인 JPEG 로 보냅니다.
  대시보드의 얼굴 크롭(web-dashboard/faces.py)도 같은 방향으로 잘라 씁니다.

사용법:
    python tools/photo_faces.py status [--json]                     # 얼굴·인물 현황 (+ 로컬 CPU 폴백 설치 여부)
    python tools/photo_faces.py scan [--limit N] [--only-people] [--redo] [--max-side 1280] [--concurrency 2]
                                     [--local | --force-local]     # 아직 얼굴을 못 뽑은 사진을 검출해 저장
    python tools/photo_faces.py cluster [--threshold 0.45]          # 미분류 얼굴을 비슷한 끼리 묶기

로컬 CPU + 원격 PC GPU 병렬(라즈베리파이 InsightFace buffalo_l · PC llm-dashboard):
- insightface/onnxruntime 이 설치돼 있고 config.json photo_faces.local_fallback(기본 true · PHOTO_FACES_LOCAL_FALLBACK=0 으로 끔)이
  켜져 있으며 원격(PC GPU)도 쓸 수 있으면, photo_faces.parallel_local_with_remote(기본 true ·
  PHOTO_FACES_PARALLEL_LOCAL_WITH_REMOTE=0 으로 끔)에 따라 PC 원격 워커(동시 기본 2)와 Pi 로컬 CPU 워커(1개)가
  공유 큐에서 서로 다른 사진을 나눠 **동시에 병렬로** 처리합니다. 같은 모델 buffalo_l 이라 임베딩이 호환됩니다.
- 원격 연결 실패·꺼짐(FaceRemoteError fatal)이면 원격 워커만 멈추고 Pi 로컬 CPU 워커가 남은 사진을 이어서 처리합니다.
- Pi 로컬 워커(동시성 1 · onnxruntime intra_op 2 · 사진마다 local_sleep_seconds 휴식)는 동영상 변환 중에는 양보하고
  그동안에도 원격 워커는 계속 처리합니다. --local / --force-local 은 원격 없이 Pi 로컬 CPU로만 실행합니다.
- 병렬을 끄면 예전처럼 원격(PC GPU)만 쓰고 원격이 안 될 때만 Pi 로컬 CPU로 폴백합니다.

동시 처리(scan_faces concurrency, 기본 2 · PHOTO_FACES_CONCURRENCY 환경변수 · --concurrency):
- ThreadPoolExecutor 로 Pi 이미지 준비(photo_ai.prepare_image)와 원격 검출(detect)을 병렬로 미리 해 둡니다.
- SQLite 쓰기(store_detected_faces)·zero_face 상태 저장·progress 콜백·연속 실패 중단은 메인 스레드에서만 합니다.
- concurrency=1 이면 예전처럼 한 장씩 직렬로 처리합니다.
"""

import argparse
import base64
import importlib.util
import io
import json
import math
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo_index as pix  # noqa: E402
import photo_ai  # noqa: E402
import disk_detach  # noqa: E402  💾 디스크 안전 분리 — drain 중에는 새 얼굴 스캔을 시작하지 않음
import photo_system_tags as pst  # noqa: E402
import llm_health  # noqa: E402  LLM 서버 마지막 성공·끊김 기록

EMBEDDING_DIM = 512
EMBEDDING_BYTES = EMBEDDING_DIM * 4
FACE_MIN_SCORE = 0.5          # llm-dashboard 얼굴 검출 기본 최소 점수
AUTO_MATCH_THRESHOLD = 0.50   # 이미 이름 붙인 사람과 이 이상 닮으면 자동으로 같은 사람
CLUSTER_THRESHOLD = 0.45      # 이름 없는 얼굴끼리 이 이상 닮으면 같은 그룹
NO_LABEL_PREFIX = "라벨링 안 함 #"   # 이름 없이 제외한 얼굴 그룹의 표시용 사람 이름
NO_LABEL_TAG = pst.TAG_NO_FACE_LABEL   # '인물라벨링금지' — 이 태그가 붙은 사진은 얼굴·인물 라벨링 대상에서 뺍니다 (사진 단위)
NO_LABEL_LEGACY_TAG = "라벨링금지"      # 예전 이름 — 별칭으로 계속 호환합니다
IGNORED_FACE_IOU = 0.5        # 다시 검출된 얼굴이 무시한 얼굴과 이만큼 겹치면 다시 저장하지 않음 (재스캔 부활 방지)
FACE_MAX_SIDE = 1280          # 검출에 보낼 사진의 긴 변(px) — 충분히 크고 전송이 가볍게
FACE_RESCAN_TIMEOUT = 45      # 대시보드 '인물 다시 분석' 단일 사진 요청 제한(초) — 모델 첫 로드도 1분 안에 응답
FACE_SCAN_STATE = pix.PROJECT_ROOT / ".runtime" / "photo_faces_scanned.json"
NAME_MAX_LEN = 40
SCAN_DETECT_TIMEOUT = 60       # 얼굴 검출 원격 요청 읽기 제한(초) — 모델 첫 로드도 이 안에 끝나고, PC 절전 뒤엔 빨리 로컬로 전환
FACE_CONNECT_TIMEOUT = 3.0     # PC 꺼짐·절전 시 TCP 연결은 3초만 기다려 원격 워커를 빨리 내림 (WoL 은 보내지 않음)
DEFAULT_SCAN_CONCURRENCY = 2   # Pi 이미지 준비 + 원격 검출을 동시에 처리할 사진 수 (1 = 예전처럼 직렬)
MAX_SCAN_CONCURRENCY = 8       # Pi·PC 가 감당할 수 있는 상한
SCAN_CONCURRENCY_ENV = "PHOTO_FACES_CONCURRENCY"

# ---------------------------------------------------------------- 로컬 CPU 폴백 (라즈베리파이 · InsightFace buffalo_l)
# llm-dashboard(PC)가 꺼져 있거나 응답이 없을 때만 Pi 로컬 CPU로 얼굴 검출을 이어서 합니다.
# - 기존 DB의 26,144개 얼굴 임베딩(512차원 ArcFace)과 호환되도록 모델은 반드시 buffalo_l 만 씁니다.
# - insightface/onnxruntime 이 아직 설치되지 않은 환경에서도 import 오류 없이 기존 원격 전용 동작을 유지합니다.
LOCAL_ENGINE = "local_cpu"
REMOTE_ENGINE = "remote"
PARALLEL_ENGINE = "parallel"          # PC GPU(원격) + Pi CPU(로컬) 동시 병렬
LOCAL_MODEL_NAME = "buffalo_l"
LOCAL_PROVIDERS = ("CPUExecutionProvider",)
LOCAL_DET_SIZE = (640, 640)
LOCAL_INTRA_OP_THREADS = 2      # onnxruntime 세션 스레드 (Pi 보호)
LOCAL_INTER_OP_THREADS = 1
LOCAL_SLEEP_SECONDS = 0.2       # 사진 1장 처리 뒤 잠깐 쉬어 Pi 대시보드·다른 작업에 CPU를 내어 줌
LOCAL_FALLBACK_ENV = "PHOTO_FACES_LOCAL_FALLBACK"
PARALLEL_ENV = "PHOTO_FACES_PARALLEL_LOCAL_WITH_REMOTE"
LOCAL_TRANSCODE_POLL_SECONDS = 5.0
LOCAL_TRANSCODE_WAIT_SECONDS = 30.0
LOCAL_REQUIRED_PACKAGES = ("insightface", "onnxruntime", "numpy", "cv2")
LOCAL_INSTALL_PACKAGES = ("onnxruntime", "insightface")
LOCAL_INSTALL_HINT = "pip install --no-cache-dir onnxruntime insightface"
LOCAL_INSTALL_LOG_KEEP = 200    # 최근 로그를 이만큼만 메모리에 보관
LOCAL_INSTALL_LOG_TAIL = 40     # 상태 응답으로 돌려줄 최근 줄 수 (30~50줄)
FACE_SETTINGS_DEFAULTS = {
    "local_fallback": True,
    "parallel_local_with_remote": True,
    "local_sleep_seconds": LOCAL_SLEEP_SECONDS,
    "local_intra_op_num_threads": LOCAL_INTRA_OP_THREADS,
    "local_yield_transcode": True,
    "local_transcode_wait_seconds": LOCAL_TRANSCODE_WAIT_SECONDS,
    "local_transcode_poll_seconds": LOCAL_TRANSCODE_POLL_SECONDS,
}


class FaceRemoteError(Exception):
    """llm-dashboard 얼굴 검출 호출 실패. fatal=True 면 스캔을 멈춥니다 (PC 잠듦·토큰·엔진 없음)."""

    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal


# ---------------------------------------------------------------- 로컬 CPU 폴백 설정

def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _bool_setting(value, default):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "on", "yes", "y"):
        return True
    if text in ("0", "false", "off", "no", "n"):
        return False
    return default


def _num_setting(value, default, lo=0.0, hi=300.0):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(num, hi))


def load_face_settings():
    """config.json 의 photo_faces 설정(기본값 포함) + PHOTO_FACES_LOCAL_FALLBACK 환경변수 override.

    - local_fallback (기본 true): PC(llm-dashboard)가 안 될 때 Pi 로컬 CPU 폴백 사용 (병렬의 전제 조건)
    - parallel_local_with_remote (기본 true): PC GPU 원격 워커와 Pi CPU 로컬 워커를 동시에 병렬로 돌림
    - local_sleep_seconds (기본 0.2): 로컬 모드에서 사진 1장 처리 뒤 쉬는 시간
    - local_intra_op_num_threads (기본 2): onnxruntime CPU 스레드 수
    - local_yield_transcode (기본 true): 동영상 변환(TRANSCODE_LOCK) 중에는 로컬 CPU 스캔을 양보
    - local_transcode_wait_seconds / local_transcode_poll_seconds: 변환이 끝나기를 기다려 보는 시간·확인 간격
    """
    raw = {}
    try:
        with open(pix.CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("photo_faces"), dict):
            raw = data["photo_faces"]
    except (OSError, ValueError):
        raw = {}
    settings = dict(FACE_SETTINGS_DEFAULTS)
    if "local_fallback" in raw:
        settings["local_fallback"] = _bool_setting(raw.get("local_fallback"), True)
    if "parallel_local_with_remote" in raw:
        settings["parallel_local_with_remote"] = _bool_setting(raw.get("parallel_local_with_remote"), True)
    if "local_sleep_seconds" in raw:
        settings["local_sleep_seconds"] = _num_setting(raw.get("local_sleep_seconds"), LOCAL_SLEEP_SECONDS, 0.0, 5.0)
    if "local_intra_op_num_threads" in raw:
        try:
            settings["local_intra_op_num_threads"] = max(1, min(int(raw.get("local_intra_op_num_threads")), 16))
        except (TypeError, ValueError):
            pass
    if "local_yield_transcode" in raw:
        settings["local_yield_transcode"] = _bool_setting(raw.get("local_yield_transcode"), True)
    if "local_transcode_wait_seconds" in raw:
        settings["local_transcode_wait_seconds"] = _num_setting(
            raw.get("local_transcode_wait_seconds"), LOCAL_TRANSCODE_WAIT_SECONDS, 0.0, 3600.0)
    if "local_transcode_poll_seconds" in raw:
        settings["local_transcode_poll_seconds"] = _num_setting(
            raw.get("local_transcode_poll_seconds"), LOCAL_TRANSCODE_POLL_SECONDS, 0.05, 600.0)
    env_flag = str(os.environ.get(LOCAL_FALLBACK_ENV, "") or "").strip().lower()
    if env_flag in ("0", "false", "off", "no"):
        settings["local_fallback"] = False
    elif env_flag in ("1", "true", "on", "yes"):
        settings["local_fallback"] = True
    env_parallel = str(os.environ.get(PARALLEL_ENV, "") or "").strip().lower()
    if env_parallel in ("0", "false", "off", "no"):
        settings["parallel_local_with_remote"] = False
    elif env_parallel in ("1", "true", "on", "yes"):
        settings["parallel_local_with_remote"] = True
    return settings


def local_fallback_enabled(settings=None):
    settings = settings if settings is not None else load_face_settings()
    return bool(settings.get("local_fallback", True))


def parallel_local_enabled(settings=None):
    """PC GPU 원격 워커와 Pi CPU 로컬 워커를 동시에 병렬로 돌릴지 (기본 true)."""
    settings = settings if settings is not None else load_face_settings()
    return bool(settings.get("parallel_local_with_remote", True))


def _package_installed(name):
    """importlib.util.find_spec 로 설치 여부만 봅니다 (무거운 패키지를 import 하지 않음)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def local_missing_packages():
    return [name for name in LOCAL_REQUIRED_PACKAGES if not _package_installed(name)]


def local_engine_installed():
    """insightface · onnxruntime 등 로컬 CPU 얼굴 엔진 패키지가 설치돼 있는지."""
    try:
        importlib.invalidate_caches()
    except Exception:
        pass
    return not local_missing_packages()


def local_model_dir():
    """InsightFace buffalo_l 모델 디렉터리 (기본 ~/.insightface/models/buffalo_l)."""
    env_dir = str(os.environ.get("PHOTO_FACES_MODEL_DIR", "") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".insightface" / "models" / LOCAL_MODEL_NAME


def local_model_cached():
    """buffalo_l 모델 파일(.onnx)이 이미 내려받아져 있는지."""
    folder = local_model_dir()
    try:
        return folder.is_dir() and any(folder.glob("*.onnx"))
    except OSError:
        return False


def local_engine_status(settings=None):
    """로컬 CPU 폴백 상태 dict. 패키지가 없어도 절대 예외를 내지 않습니다."""
    settings = settings if settings is not None else load_face_settings()
    enabled = bool(settings.get("local_fallback", True))
    missing = local_missing_packages()
    installed = not missing
    return {
        "engine": LOCAL_ENGINE,
        "model": LOCAL_MODEL_NAME,
        "installed": installed,
        "available": bool(installed and enabled),
        "enabled": enabled,
        "parallel_with_remote": parallel_local_enabled(settings) if installed and enabled else False,
        "providers": list(LOCAL_PROVIDERS) if installed else [],
        "missing": missing,
        "model_cached": local_model_cached(),
        "intra_op_num_threads": int(settings.get("local_intra_op_num_threads") or LOCAL_INTRA_OP_THREADS),
        "sleep_seconds": float(settings.get("local_sleep_seconds") or 0.0),
    }


def local_engine_available(settings=None):
    """자동 폴백으로 로컬 CPU를 쓸 수 있는지: 패키지 설치 + 설정 활성화(local_fallback)."""
    try:
        return bool(local_engine_status(settings).get("available"))
    except Exception:
        return False


def _local_unavailable_message(settings=None):
    settings = settings if settings is not None else load_face_settings()
    if not local_engine_installed():
        missing = ", ".join(local_missing_packages()) or "insightface, onnxruntime"
        return (f"로컬 CPU 얼굴 엔진(InsightFace {LOCAL_MODEL_NAME})이 설치되어 있지 않습니다 ({missing}) — "
                f"{LOCAL_INSTALL_HINT}")
    if not settings.get("local_fallback", True):
        return ("로컬 CPU 얼굴 폴백이 설정에서 꺼져 있습니다 "
                f"(photo_faces.local_fallback=false 또는 {LOCAL_FALLBACK_ENV}=0)")
    return f"로컬 CPU 얼굴 엔진(InsightFace {LOCAL_MODEL_NAME})을 사용할 수 없습니다"


def _transcode_running():
    """동영상 변환(TRANSCODE_LOCK)이 실행 중인지 (Pi 과열·스왑 방지를 위해 로컬 CPU 스캔을 양보)."""
    try:
        return pix._lock_holder(pix.TRANSCODE_LOCK) is not None
    except Exception:
        return False


# ---------------------------------------------------------------- 로컬 CPU 엔진 (InsightFace buffalo_l)

_local_engine_lock = threading.RLock()
_local_infer_lock = threading.Lock()
_local_engine_state = {"app": None, "loaded": False, "injected": False, "error": None}


def reset_local_engine():
    """테스트용: 로드해 둔 로컬 CPU 엔진 싱글턴을 비웁니다."""
    with _local_engine_lock:
        _local_engine_state.update({"app": None, "loaded": False, "injected": False, "error": None})


def set_local_engine(app):
    """테스트·시험용: 로컬 CPU 엔진 자리에 가짜/외부 엔진을 꽂습니다 (get(bgr) 만 구현하면 됨)."""
    with _local_engine_lock:
        _local_engine_state.update({"app": app, "loaded": True, "injected": True, "error": None})


def _make_local_session_options(intra_threads):
    opts = None
    try:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = int(intra_threads)
        opts.inter_op_num_threads = LOCAL_INTER_OP_THREADS
    except Exception:
        return None
    return opts


def _load_local_engine(settings=None):
    """InsightFace FaceAnalysis(buffalo_l)를 CPU 전용·스레드 제한(det_size 640)으로 만듭니다."""
    settings = settings or {}
    try:
        threads = int(settings.get("local_intra_op_num_threads") or LOCAL_INTRA_OP_THREADS)
    except (TypeError, ValueError):
        threads = LOCAL_INTRA_OP_THREADS
    threads = max(1, min(threads, 16))
    from insightface.app import FaceAnalysis
    ses = _make_local_session_options(threads)
    kwargs = {"name": LOCAL_MODEL_NAME, "providers": list(LOCAL_PROVIDERS)}
    if ses is not None:
        kwargs["sess_options"] = ses
    try:
        app = FaceAnalysis(**kwargs)
    except TypeError:
        kwargs.pop("sess_options", None)
        app = FaceAnalysis(**kwargs)
    try:
        app.prepare(ctx_id=-1, det_thresh=FACE_MIN_SCORE, det_size=LOCAL_DET_SIZE)
    except TypeError:
        app.prepare(ctx_id=-1, det_size=LOCAL_DET_SIZE)
    return app


def get_local_engine(settings=None, require_enabled=True, loader=None):
    """로컬 CPU 엔진 싱글턴을 지연 로드합니다(스레드 안전).

    require_enabled=True 면 설정(local_fallback)이 켜져 있을 때만 씁니다.
    실패하면 FaceRemoteError(fatal=True).
    """
    settings = settings if settings is not None else load_face_settings()
    with _local_engine_lock:
        app = _local_engine_state.get("app")
        if app is not None:
            return app
        if not local_engine_installed():
            raise FaceRemoteError(_local_unavailable_message(settings), fatal=True)
        if require_enabled and not settings.get("local_fallback", True):
            raise FaceRemoteError(_local_unavailable_message(settings), fatal=True)
        try:
            app = (loader or _load_local_engine)(settings)
        except FaceRemoteError:
            raise
        except Exception as exc:
            _local_engine_state["error"] = f"{type(exc).__name__}: {exc}"
            raise FaceRemoteError(f"로컬 CPU 얼굴 엔진({LOCAL_MODEL_NAME})을 불러오지 못했습니다: {type(exc).__name__}: {exc}",
                                  fatal=True)
        _local_engine_state.update({"app": app, "loaded": True, "error": None})
        return app


def _face_attr(face, name, default=None):
    value = getattr(face, name, None)
    if value is None and isinstance(face, dict):
        value = face.get(name, default)
    return default if value is None else value


def _normalize_embedding_list(vector):
    """임베딩을 L2 정규화(단위 길이)해 float 목록으로 (llm-dashboard 응답과 같은 반올림)."""
    if vector is None:
        return None
    try:
        import numpy as np
        arr = np.asarray(vector, dtype=np.float64).reshape(-1)
        if arr.size == 0:
            return None
        norm = float(np.linalg.norm(arr))
        if not math.isfinite(norm) or norm <= 0.0:
            return None
        arr = arr / norm
        return [round(float(x), 6) for x in arr]
    except Exception:
        try:
            values = [float(v) for v in list(vector)]
        except (TypeError, ValueError):
            return None
        norm = math.sqrt(sum(v * v for v in values))
        if not values or not math.isfinite(norm) or norm <= 0.0:
            return None
        return [round(v / norm, 6) for v in values]


def _local_gender(face):
    raw = _face_attr(face, "sex")
    if raw is None:
        raw = _face_attr(face, "gender")
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8", "ignore")
        except Exception:
            return None
    if isinstance(raw, str):
        text = raw.strip().upper()
        if text.startswith("M"):
            return "M"
        if text.startswith("F"):
            return "F"
    return None


def _local_age(face):
    raw = _face_attr(face, "age")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return int(round(value))


def _local_face_to_dict(face, width, height):
    """InsightFace Face → llm-dashboard /v1/faces/detect 응답과 같은 dict 로 변환."""
    bbox = _face_attr(face, "bbox")
    if bbox is None:
        return None
    try:
        values = [float(v) for v in list(bbox)[:4]]
    except (TypeError, ValueError):
        return None
    if len(values) < 4 or not all(math.isfinite(v) for v in values):
        return None
    x1, y1, x2, y2 = values
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    x1 = min(max(x1, 0.0), float(width))
    x2 = min(max(x2, 0.0), float(width))
    y1 = min(max(y1, 0.0), float(height))
    y2 = min(max(y2, 0.0), float(height))
    try:
        score = float(_face_attr(face, "det_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    if not math.isfinite(score):
        score = 0.0
    embedding_vector = _face_attr(face, "normed_embedding")
    if embedding_vector is None:
        embedding_vector = _face_attr(face, "embedding")
    embedding = _normalize_embedding_list(embedding_vector)
    return {
        "bbox": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
        "norm_bbox": [
            round(x1 / width, 6),
            round(y1 / height, 6),
            round((x2 - x1) / width, 6),
            round((y2 - y1) / height, 6),
        ],
        "score": round(score, 6),
        "embedding": embedding,
        "age": _local_age(face),
        "gender": _local_gender(face),
    }


def _decode_local_bgr(image_bytes):
    """사진 바이트 → (width, height, BGR numpy 배열). EXIF 회전을 바로잡습니다."""
    if not image_bytes:
        raise FaceRemoteError("이미지가 비어 있습니다.", fatal=False)
    try:
        import numpy as np
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise FaceRemoteError(f"이미지 해석에 필요한 패키지가 없습니다: {exc}", fatal=True)
    try:
        with Image.open(io.BytesIO(image_bytes)) as original:
            original.load()
            try:
                im = ImageOps.exif_transpose(original)
            except Exception:
                im = original
            if im.mode != "RGB":
                converted = im.convert("RGB")
                if converted is not im:
                    im = converted
            width, height = im.size
            rgb = np.asarray(im, dtype=np.uint8)
    except Exception as exc:
        raise FaceRemoteError(f"이미지를 해석할 수 없습니다: {exc}", fatal=False)
    if width <= 0 or height <= 0 or rgb.ndim != 3 or rgb.shape[0] != height or rgb.shape[1] != width:
        raise FaceRemoteError("이미지 크기가 올바르지 않습니다.", fatal=False)
    bgr = np.ascontiguousarray(rgb[:, :, ::-1])
    return int(width), int(height), bgr


def detect_faces_local(image_bytes, min_score=FACE_MIN_SCORE, max_faces=30, engine=None,
                       settings=None, require_enabled=True):
    """라즈베리파이 로컬 CPU InsightFace buffalo_l 로 얼굴을 검출합니다.

    detect_faces_remote() 와 완전히 같은 모양의 dict 를 돌려줍니다:
    {"ok": True, "width": W, "height": H, "count": N,
     "faces": [{"bbox", "norm_bbox", "score", "embedding": [512 floats], "age", "gender"}, ...],
     "engine": "local_cpu"}
    패키지 미설치·모델 로드 실패는 FaceRemoteError(fatal=True), 사진 해석 실패는 fatal=False.
    """
    settings = settings if settings is not None else load_face_settings()
    width, height, bgr = _decode_local_bgr(image_bytes)
    if engine is None:
        engine = get_local_engine(settings, require_enabled=require_enabled)
    with _local_infer_lock:   # 로컬 CPU 추론은 한 번에 하나만 (동시성 1 · Pi 보호)
        try:
            raw_faces = engine.get(bgr)
        except FaceRemoteError:
            raise
        except Exception as exc:
            raise FaceRemoteError(f"로컬 CPU 얼굴 검출 중 오류: {type(exc).__name__}: {exc}", fatal=False)
    faces = []
    for face in raw_faces or []:
        item = _local_face_to_dict(face, width, height)
        if item is None:
            continue
        if item["score"] < float(min_score):
            continue
        faces.append(item)
    faces.sort(key=lambda f: f["score"], reverse=True)
    limit = int(max_faces)
    if limit >= 0:
        faces = faces[:limit]
    return {"ok": True, "width": width, "height": height, "count": len(faces), "faces": faces,
            "engine": LOCAL_ENGINE}


# ---------------------------------------------------------------- 로컬 엔진 설치 (관리자 버튼 · 백그라운드 pip)

_local_install_lock = threading.Lock()
_local_install = {
    "status": "idle",   # idle | installing | done | failed
    "log": deque(maxlen=LOCAL_INSTALL_LOG_KEEP),
    "error": None,
    "started_at": None,
    "finished_at": None,
    "returncode": None,
    "pid": None,
    "thread": None,
}


def reset_local_install_state():
    """테스트용: 설치 상태를 처음으로 되돌립니다 (설치 중이 아니면)."""
    with _local_install_lock:
        if _local_install.get("status") == "installing":
            return False
        _local_install.update({"status": "idle", "log": deque(maxlen=LOCAL_INSTALL_LOG_KEEP),
                               "error": None, "started_at": None, "finished_at": None,
                               "returncode": None, "pid": None, "thread": None})
        return True


def _append_install_log(line):
    text = str(line if line is not None else "").rstrip("\r\n")
    with _local_install_lock:
        _local_install["log"].append(text)


def local_install_command():
    """대시보드 '설치' 버튼이 실행하는 pip 명령. 서비스와 같은 인터프리터(sys.executable, 운영은 .venv)를 씁니다."""
    python = sys.executable or "python3"
    return [python, "-m", "pip", "install", "--no-cache-dir", *LOCAL_INSTALL_PACKAGES]


def _install_argv(cmd=None):
    """Pi 보호: POSIX 에서는 nice -n 10 으로 낮은 우선순위에서 실행합니다."""
    base = list(cmd or local_install_command())
    if os.name == "posix":
        nice = shutil.which("nice")
        if nice:
            return [nice, "-n", "10", *base]
    return base


def _run_local_engine_install(cmd=None):
    """백그라운드 스레드: pip install 실행, 출력 한 줄씩 로그 버퍼에, 끝나면 status=done/failed."""
    argv = _install_argv(cmd)
    _append_install_log("$ " + " ".join(argv))
    rc = None
    error = None
    try:
        env = dict(os.environ)
        env.setdefault("PIP_NO_INPUT", "1")
        env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, env=env)
        try:
            with _local_install_lock:
                _local_install["pid"] = getattr(proc, "pid", None)
            stream = getattr(proc, "stdout", None)
            if stream is not None:
                for line in stream:
                    _append_install_log(line)
            rc = proc.wait()
        finally:
            try:
                if getattr(proc, "stdout", None) is not None:
                    proc.stdout.close()
            except Exception:
                pass
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        _append_install_log(f"[!] 설치 실행 오류: {error}")
    if not error and rc not in (0, None):
        error = f"pip install 실패 (종료 코드 {rc})"
    if not error:
        try:
            importlib.invalidate_caches()
        except Exception:
            pass
        if not local_engine_installed():
            error = "설치 명령이 끝났지만 insightface/onnxruntime 패키지를 찾지 못했습니다"
    with _local_install_lock:
        _local_install["returncode"] = rc
        _local_install["error"] = error
        _local_install["status"] = "failed" if error else "done"
        _local_install["finished_at"] = _now_iso()
    if error:
        _append_install_log(f"[!] {error}")
    else:
        _append_install_log("[+] 로컬 CPU 얼굴 엔진 설치 완료")


def start_local_engine_install():
    """로컬 CPU 얼굴 엔진 설치를 백그라운드로 시작합니다 (단일 작업 · 중복 실행 방지).

    돌려줌: "installed" (이미 설치됨) | "installing" (이미 설치 중) | "started" (새로 시작)
    """
    try:
        importlib.invalidate_caches()
    except Exception:
        pass
    if local_engine_installed():
        return "installed"
    with _local_install_lock:
        if _local_install.get("status") == "installing":
            return "installing"
        _local_install.update({"status": "installing", "log": deque(maxlen=LOCAL_INSTALL_LOG_KEEP),
                               "error": None, "started_at": _now_iso(), "finished_at": None,
                               "returncode": None, "pid": None})
        worker = threading.Thread(target=_run_local_engine_install, name="face-local-install", daemon=True)
        _local_install["thread"] = worker
        worker.start()
        return "started"


def local_install_status():
    """GET /api/faces/local-engine/status 응답: 설치 여부·상태·최근 로그(30~50줄)·모델 캐시 여부."""
    try:
        settings = load_face_settings()
        local = local_engine_status(settings)
    except Exception:
        local = {"installed": False, "available": False, "enabled": False, "model": LOCAL_MODEL_NAME,
                 "missing": list(LOCAL_REQUIRED_PACKAGES), "model_cached": False}
    with _local_install_lock:
        status = _local_install.get("status") or "idle"
        log_tail = list(_local_install.get("log") or [])[-LOCAL_INSTALL_LOG_TAIL:]
        error = _local_install.get("error")
        started_at = _local_install.get("started_at")
        finished_at = _local_install.get("finished_at")
        returncode = _local_install.get("returncode")
    return {
        "engine": LOCAL_ENGINE,
        "model": LOCAL_MODEL_NAME,
        "installed": bool(local.get("installed")),
        "available": bool(local.get("available")),
        "enabled": bool(local.get("enabled")),
        "status": status,
        "log_tail": log_tail,
        "error": error,
        "model_cached": bool(local.get("model_cached")),
        "missing": list(local.get("missing") or []),
        "started_at": started_at,
        "finished_at": finished_at,
        "returncode": returncode,
    }


# ---------------------------------------------------------------- 벡터 도우미 (표준 라이브러리만)

def pack_embedding(vec):
    """float 목록을 little-endian float32 BLOB 으로 (512차원 = 2048바이트)."""
    values = [float(v) for v in (vec or [])]
    if not values:
        return b""
    return struct.pack(f"<{len(values)}f", *values)


def unpack_embedding(blob):
    """pack_embedding 으로 만든 BLOB 을 float 목록으로."""
    if not blob:
        return []
    if isinstance(blob, memoryview):
        blob = bytes(blob)
    if len(blob) % 4:
        return []
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def normalize_vec(vec):
    """L2 정규화한 새 float 목록. 영벡터면 같은 길이의 0 목록."""
    values = [float(v) for v in (vec or [])]
    norm = math.sqrt(sum(v * v for v in values))
    if not norm or not math.isfinite(norm):
        return [0.0] * len(values)
    return [v / norm for v in values]


def cosine_similarity(a, b):
    """두 벡터의 코사인 유사도(-1..1). 길이가 다르거나 영벡터면 0."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        x = float(x)
        y = float(y)
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    sim = dot / math.sqrt(na * nb)
    return max(-1.0, min(1.0, sim))


# ---------------------------------------------------------------- 사람·얼굴 DB

def _clean_name(name):
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("이름을 입력하세요")
    if len(clean) > NAME_MAX_LEN:
        raise ValueError(f"이름은 {NAME_MAX_LEN}자까지 쓸 수 있습니다")
    return clean


def _extract_bbox(face):
    """검출 결과에서 정규화 bbox (x, y, w, h) 0..1 을 꺼냅니다."""
    nb = face.get("norm_bbox")
    if isinstance(nb, (list, tuple)) and len(nb) >= 4:
        x, y, w, h = (float(v) for v in nb[:4])
    else:
        bb = face.get("bbox") or [0, 0, 0, 0]
        width = float(face.get("width") or 0)
        height = float(face.get("height") or 0)
        x1, y1, x2, y2 = (float(v) for v in list(bb)[:4])
        if width > 0 and height > 0:
            x, y, w, h = x1 / width, y1 / height, (x2 - x1) / width, (y2 - y1) / height
        else:
            x, y, w, h = x1, y1, x2 - x1, y2 - y1
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(max(w, 0.0), 1.0 - x)
    h = min(max(h, 0.0), 1.0 - y)
    return x, y, w, h


def rotate_bbox_cw(x, y, w, h, degrees):
    """정규화 bbox (x, y, w, h) 를 사진을 시계 방향으로 degrees 만큼 돌렸을 때의 좌표로 옮깁니다.

    대시보드 보기 회전(photo_flags.rotation)과 같은 방향(시계)입니다: rotation 이 k 이면
    prepare_image/make_thumbnail 이 img.rotate(-k) 로 시계 방향 k° 돌립니다.
      90°  (시계):  (1 - y - h, x, h, w)
      180°:        (1 - x - w, 1 - y - h, w, h)
      270° (반시계 90°): (y, 1 - x - w, h, w)
    """
    deg = int(degrees) % 360
    if deg == 0:
        nx, ny, nw, nh = x, y, w, h
    elif deg == 90:
        nx, ny, nw, nh = 1.0 - y - h, x, h, w
    elif deg == 180:
        nx, ny, nw, nh = 1.0 - x - w, 1.0 - y - h, w, h
    elif deg == 270:
        nx, ny, nw, nh = y, 1.0 - x - w, h, w
    else:
        raise ValueError("degrees 는 90° 단위여야 합니다: %r" % (degrees,))
    # 소수 오차·테두리 넘침을 정리하고 photo_faces 저장 정밀도(소수 6자리)에 맞춥니다
    nx = round(min(max(nx, 0.0), 1.0), 6)
    ny = round(min(max(ny, 0.0), 1.0), 6)
    nw = round(min(max(nw, 0.0), 1.0 - nx), 6)
    nh = round(min(max(nh, 0.0), 1.0 - ny), 6)
    return nx, ny, nw, nh


def rotate_face_boxes(conn, sha256, degrees):
    """사진(sha256)을 시계 방향 degrees 만큼 더 돌릴 때 그 사진의 photo_faces bbox 를 함께 돌립니다.

    photo_faces 의 bbox 는 검출 당시 사진이 보이던 방향(EXIF 회전 + 그때의 보기 회전) 기준
    정규화 좌표입니다. 사진을 돌릴 때 bbox 도 같이 돌려야 뷰어의 얼굴 박스, 얼굴 크롭,
    다시 스캔 때 ignored/cluster_excluded 박스와의 IoU 비교가 모두 같은 방향을 봅니다.
    무시(ignored)·제외(cluster_excluded) 얼굴도 자리를 지켜야 하므로 모두 돌립니다.
    트랜잭션 커밋은 부르는 쪽이 합니다. 돌린 얼굴 수를 돌려줍니다.
    """
    deg = int(degrees) % 360
    if deg == 0:
        return 0
    rows = conn.execute(
        "SELECT id, bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE sha256 = ?", (sha256,)).fetchall()
    if not rows:
        return 0
    now = pix.now_iso()
    for r in rows:
        nx, ny, nw, nh = rotate_bbox_cw(float(r[1]), float(r[2]), float(r[3]), float(r[4]), deg)
        conn.execute(
            "UPDATE photo_faces SET bbox_x = ?, bbox_y = ?, bbox_w = ?, bbox_h = ?, updated_at = ? WHERE id = ?",
            (nx, ny, nw, nh, now, int(r[0])))
    return len(rows)


def _bbox_iou(a, b):
    """두 정규화 bbox (x, y, w, h) 의 IoU (0..1)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def normalize_tag(tag):
    """photo_tags 에 저장되는 태그 모양(앞 #·공백 정리·소문자)으로 맞춥니다 (web-dashboard.photos._clean_tags 와 같은 규칙)."""
    return pst.clean_tag(tag)


def is_no_label_tag(tag):
    """이 태그가 사진 단위 '인물라벨링금지' 표시인지 (공백·# 정규화 후 정식 이름, 예전 이름 '라벨링금지' 포함)."""
    return pst.normalize_tag(tag) == NO_LABEL_TAG


def no_label_tag_variants():
    """'인물라벨링금지' 로 취급하는 저장 표기들 (정식 이름 + 예전 별칭 '라벨링금지')."""
    return pst.no_label_tag_variants()


def no_label_tag_in_sql():
    return pst.no_label_tag_in_sql()


def no_label_sql(alias):
    """alias(사진 sha256 컬럼을 가진 표)에 '인물라벨링금지'(+별칭) 태그가 없는 조건 — 얼굴 라벨링 쿼리 공통 필터."""
    return (f"NOT EXISTS (SELECT 1 FROM photo_tags nlt WHERE nlt.sha256 = {alias}.sha256 "
            f"AND nlt.tag IN ({no_label_tag_in_sql()}))")


def photo_has_no_label_tag(conn, sha256):
    """이 사진(sha256)에 '인물라벨링금지'(+예전 이름 '라벨링금지') 태그가 붙어 있나."""
    variants = no_label_tag_variants()
    marks = ",".join("?" * len(variants))
    return conn.execute(
        f"SELECT 1 FROM photo_tags WHERE sha256 = ? AND tag IN ({marks}) LIMIT 1",
        (sha256, *variants)).fetchone() is not None


def _people_embeddings_sql():
    return ("SELECT person_id, embedding FROM photo_faces "
            "WHERE person_id IS NOT NULL AND embedding IS NOT NULL AND COALESCE(ignored, 0) = 0 "
            f"AND {no_label_sql('photo_faces')}")


def _load_people_embeddings(conn):
    """이름이 붙은 얼굴들의 임베딩을 사람별로 모읍니다 {person_id: [vec, ...]}.
    '라벨링금지' 태그가 붙은 사진의 얼굴은 자동 일치·인물 추천 후보에서 뺍니다."""
    out = {}
    for row in conn.execute(_people_embeddings_sql()):
        pid = int(row[0])
        vec = normalize_vec(unpack_embedding(row[1]))
        if vec:
            out.setdefault(pid, []).append(vec)
    return out


def _refresh_face_tags(conn, sha256):
    """이 사진(sha256)의 source='face' 태그를 지금 연결된 사람 이름으로 다시 맞춥니다.
    다른 사람이 붙인 태그(source='user'/'ai')는 그대로 둡니다. 무시한 얼굴(ignored=1)은 빼고 셉니다."""
    names = [r[0] for r in conn.execute(
        """SELECT DISTINCT pe.name FROM photo_faces pf
           JOIN people pe ON pe.id = pf.person_id
           WHERE pf.sha256 = ? AND COALESCE(pf.ignored, 0) = 0 AND pe.hidden = 0 AND pe.no_label = 0""", (sha256,))]
    conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND source = 'face'", (sha256,))
    if names:
        conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'face')",
                         [(sha256, n) for n in names])
    _sync_person_hidden(conn, sha256)


def _sync_person_hidden(conn, sha256):
    """이 사진에 숨긴 사람이 있으면 숨기고, 더는 없으면 이 기능이 숨긴 사진만 되돌립니다.
    기록이 이미 있는 사진은 다시 숨기지 않아, 관리자가 사진 하나만 직접 숨김 해제한 결정이 유지됩니다."""
    want = {r[0] for r in conn.execute(
        """SELECT DISTINCT pe.id FROM photo_faces pf JOIN people pe ON pe.id = pf.person_id
           WHERE pf.sha256 = ? AND COALESCE(pf.ignored, 0) = 0 AND pe.hidden = 1""", (sha256,))}
    have = {r[0]: r[1] for r in conn.execute(
        "SELECT person_id, applied FROM photo_person_hidden WHERE sha256 = ?", (sha256,))}
    if want == set(have):
        return
    if have:
        applied = next(iter(have.values()))
    else:
        row = conn.execute("SELECT hidden FROM photo_flags WHERE sha256 = ?", (sha256,)).fetchone()
        applied = 0 if row and row[0] else 1
        if applied:
            pix.mark_hidden(conn, [sha256])
            pix.record_photo_history_by_sha(conn, sha256, "hidden_changed", actor="자동",
                                            detail="숨긴 사람이 나온 사진이라 숨김")
    conn.executemany("INSERT INTO photo_person_hidden (sha256, person_id, applied) VALUES (?, ?, ?)",
                     [(sha256, pid, applied) for pid in want - set(have)])
    conn.executemany("DELETE FROM photo_person_hidden WHERE sha256 = ? AND person_id = ?",
                     [(sha256, pid) for pid in set(have) - want])
    if not want and applied and pix.unmark_hidden(conn, [sha256]):
        pix.record_photo_history_by_sha(conn, sha256, "hidden_changed", actor="자동",
                                        detail="사람 숨김이 풀려 숨김 해제")


def _get_or_create_person(conn, name):
    clean = _clean_name(name)
    row = conn.execute("SELECT id, no_label FROM people WHERE name = ?", (clean,)).fetchone()
    if row is not None:
        if row[1]:
            raise ValueError(f"'{clean}' 은(는) 라벨링 안 함으로 둔 사람입니다. 먼저 되돌려 주세요")
        return int(row[0]), False
    now = pix.now_iso()
    cur = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES (?, '', ?, ?)",
                       (clean, now, now))
    return int(cur.lastrowid), True


def _people_matcher_numpy(conn):
    """이름 붙은 얼굴 전체를 numpy 행렬로 읽어 match(vec) -> (person_id, 유사도) 함수를 돌려줍니다.

    순수 파이썬으로는 이름 붙은 얼굴이 4만 개면 사진마다 읽기 6초 + 얼굴 하나당 4초가 걸리고 메모리도 1GB 가까이
    써서 대시보드 프로세스의 GIL 을 잡고 있었습니다. numpy 가 없거나 임베딩 길이가 섞여 있으면 None (→ 순수 파이썬으로).
    """
    try:
        import numpy as np
    except ImportError:
        return None
    pids, blobs = [], []
    for pid, blob in conn.execute(_people_embeddings_sql()):
        if not blob or len(blob) % 4:
            continue
        if blobs and len(blob) != len(blobs[0]):
            return None
        pids.append(int(pid))
        blobs.append(bytes(blob))
    if not blobs:
        return lambda vec: (None, -1.0)
    mat = np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), -1)
    del blobs
    norms = np.sqrt(np.einsum("ij,ij->i", mat, mat, dtype=np.float64))
    norms[~np.isfinite(norms) | (norms == 0)] = np.inf   # 영벡터·깨진 벡터는 유사도 0

    def match(vec):
        query = np.asarray(vec, dtype=np.float32)
        if query.shape[0] != mat.shape[1]:
            return None, -1.0
        sims = np.nan_to_num((mat @ query) / norms, nan=0.0)
        best = int(np.argmax(sims))
        return pids[best], float(sims[best])

    return match


def _people_matcher_python(conn):
    """_people_matcher_numpy 와 같은 일을 순수 파이썬으로 (numpy 가 없을 때)."""
    people_vecs = _load_people_embeddings(conn)

    def match(vec):
        best_pid, best_sim = None, -1.0
        for pid, vecs in people_vecs.items():
            sim = max(cosine_similarity(vec, ref) for ref in vecs)
            if sim > best_sim:
                best_pid, best_sim = pid, sim
        return best_pid, best_sim

    return match


def store_detected_faces(conn, sha256, faces, auto_match_threshold=AUTO_MATCH_THRESHOLD, rotation=0):
    """한 사진(sha256)의 얼굴 검출 결과를 photo_faces 에 저장합니다.
    rotation: 검출에 쓴 보기 회전(photo_ai.prepare_image 에 넘긴 시계 방향 각도). 저장 시점의
    photo_flags.rotation 과 다르면(검출 중에 사진을 돌린 경우) bbox 를 그 차이만큼 돌려 저장합니다.

    - 이 사진에 있던 source='auto' 얼굴은 새 결과로 바꿉니다. 사람이 직접 붙인 source='manual' 얼굴은 그대로 둡니다.
    - 각 얼굴을 이미 이름 붙인 사람들의 모든 임베딩과 비교해, 가장 닮은 사람과의 코사인 유사도가
      auto_match_threshold 이상이면 person_id 를 자동으로 잇습니다 (한 사람에 여러 임베딩 허용).
    - 끝나면 이 사진의 source='face' 태그를 지금 연결된 사람 이름으로 다시 맞춥니다.

    faces: llm-dashboard /v1/faces/detect 응답의 faces 목록 (또는 응답 dict 전체).
    돌려줌: {"stored", "matched", "auto_removed"}
    """
    if isinstance(faces, dict):
        faces = faces.get("faces") or []
    if photo_has_no_label_tag(conn, sha256):
        # '라벨링금지' 태그가 붙은 사진은 얼굴을 저장하지 않습니다 (기존 photo_faces 도 그대로 둡니다)
        return {"stored": 0, "matched": 0, "auto_removed": 0, "blocked": True}
    now = pix.now_iso()
    # 무시한(ignored=1) 얼굴은 지우지 않고 남깁니다 — 다시 스캔해도 같은 오검출이 되살아나지 않게
    #   같은 위치(bbox IoU >= IGNORED_FACE_IOU)의 검출은 건너뜁니다.
    # 읽기·임베딩 비교(느린 계산)는 쓰기 트랜잭션 밖에서 먼저 끝냅니다.
    ignored_boxes = [(float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in conn.execute(
        "SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces "
        "WHERE sha256 = ? AND COALESCE(ignored, 0) = 1", (sha256,))]
    # 사용자가 그룹에서 제외한 얼굴(cluster_excluded=1)도 같은 자리를 다시 검출해도 되살리지 않고 그대로 둡니다
    excluded_boxes = [(float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in conn.execute(
        "SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces "
        "WHERE sha256 = ? AND COALESCE(cluster_excluded, 0) = 1 AND COALESCE(ignored, 0) = 0", (sha256,))]
    match_person = None   # 비교할 얼굴이 있을 때만 읽습니다 (얼굴 0개 사진은 DB 를 훑지 않음)
    # 검출에 쓴 회전과 지금 보기 회전이 다르면(검출 도중 사진을 돌린 경우) bbox 를 지금 방향으로 돌립니다
    rot_row = conn.execute("SELECT COALESCE(rotation, 0) FROM photo_flags WHERE sha256 = ?", (sha256,)).fetchone()
    current_rotation = int(rot_row[0] or 0) if rot_row else 0
    rotation_delta = (current_rotation - int(rotation or 0)) % 360
    prepared = []
    for face in faces or []:
        if not isinstance(face, dict):
            continue
        x, y, w, h = _extract_bbox(face)
        if rotation_delta:
            x, y, w, h = rotate_bbox_cw(x, y, w, h, rotation_delta)
        if any(_bbox_iou((x, y, w, h), box) >= IGNORED_FACE_IOU for box in ignored_boxes):
            continue   # 사용자가 '얼굴 아님'으로 지운 자리 — 다시 넣지 않습니다
        if any(_bbox_iou((x, y, w, h), box) >= IGNORED_FACE_IOU for box in excluded_boxes):
            continue   # 사용자가 그룹에서 제외한 얼굴 자리 — 다시 넣지 않습니다
        try:
            score = float(face.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        emb = face.get("embedding")
        vec = normalize_vec(emb) if isinstance(emb, (list, tuple)) and emb else []
        blob = pack_embedding(vec) if vec else None
        person_id = None
        if vec:
            if match_person is None:
                match_person = _people_matcher_numpy(conn) or _people_matcher_python(conn)
            best_pid, best_sim = match_person(vec)
            if best_pid is not None and best_sim >= auto_match_threshold:
                person_id = best_pid
        prepared.append((x, y, w, h, score, blob, person_id))

    def write():
        removed = conn.execute("DELETE FROM photo_faces WHERE sha256 = ? AND source = 'auto' "
                               "AND COALESCE(ignored, 0) = 0 AND COALESCE(cluster_excluded, 0) = 0",
                               (sha256,)).rowcount
        for x, y, w, h, score, blob, person_id in prepared:
            conn.execute(
                """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                            person_id, cluster_id, source, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'auto', ?, ?)""",
                (sha256, x, y, w, h, score, blob, person_id, now, now))
        _refresh_face_tags(conn, sha256)
        conn.commit()
        return int(removed or 0)

    removed = pix.with_db_retry(conn, write, immediate=True)
    return {"stored": len(prepared), "matched": sum(1 for row in prepared if row[6] is not None),
            "auto_removed": removed}


def _record_face_scan_history(conn, sha256, stored, matched, engine):
    """🕒 이 사진의 기록 — 얼굴 인식 스캔 1장: 검출된 얼굴 수와 엔진/모델(PC GPU · buffalo_l / Pi CPU · buffalo_l).
    이력 기록이 실패해도 얼굴 저장 결과는 그대로 돌려줍니다."""
    try:
        detail = f"얼굴 {int(stored or 0)}개 검출" + (f" · 자동 일치 {int(matched or 0)}" if matched else "")
        pix.record_photo_history_by_sha(conn, sha256, "face_scanned", actor="자동",
                                        model=face_history_model(engine), detail=detail)
        conn.commit()
    except Exception:
        pass


def _cluster_python(rows, threshold):
    """순수 파이썬 군집 (numpy 가 없을 때). 돌려줌: [{"members": [face_id...]}...]"""
    clusters = []   # [{"members": [face_id...], "sum": [float...]}]
    for row in rows:
        vec = normalize_vec(unpack_embedding(row[2]))
        if not vec or not any(vec):
            continue
        best_i, best_sim = -1, -1.0
        for i, cluster in enumerate(clusters):
            sim = cosine_similarity(vec, cluster["sum"])
            if sim > best_sim:
                best_sim, best_i = sim, i
        if best_i >= 0 and best_sim >= threshold:
            cluster = clusters[best_i]
            cluster["members"].append(int(row[0]))
            cluster["sum"] = [a + b for a, b in zip(cluster["sum"], vec)]
        else:
            clusters.append({"members": [int(row[0])], "sum": list(vec)})
    return clusters


def _cluster_numpy(rows, threshold):
    """_cluster_python 과 같은 순서·규칙을 numpy 행렬 연산으로 (미분류 얼굴 수천 개도 몇 초).

    순수 파이썬으로는 10분 넘게 걸려 대시보드 프로세스의 GIL 을 잡고 있었습니다.
    numpy 가 없거나 임베딩 길이가 섞여 있으면 None (→ 순수 파이썬으로).
    """
    try:
        import numpy as np
    except ImportError:
        return None
    ids, vecs, dim = [], [], None
    for row in rows:
        blob = row[2]
        if not blob:
            continue
        if isinstance(blob, memoryview):
            blob = bytes(blob)
        if len(blob) % 4:
            continue
        vec = np.frombuffer(blob, dtype="<f4").astype(np.float64)
        if dim is None:
            dim = vec.shape[0]
        elif vec.shape[0] != dim:
            return None
        norm = float(np.sqrt(np.dot(vec, vec)))
        if not norm or not math.isfinite(norm):
            continue
        ids.append(int(row[0]))
        vecs.append(vec / norm)
    if not vecs:
        return []
    mat = np.vstack(vecs)
    sums = np.zeros_like(mat)            # 그룹 수는 얼굴 수를 넘지 않음
    norms = np.zeros(len(vecs))
    members = []
    k = 0
    for i in range(len(vecs)):
        vec = mat[i]
        if k:
            sims = (sums[:k] @ vec) / norms[:k]
            best = int(np.argmax(sims))          # 같은 값이면 앞쪽 그룹 (파이썬 판의 '>' 와 같음)
            if sims[best] >= threshold:
                sums[best] += vec
                norms[best] = float(np.sqrt(np.dot(sums[best], sums[best])))
                members[best].append(ids[i])
                continue
        sums[k] = vec
        norms[k] = 1.0
        members.append([ids[i]])
        k += 1
    return [{"members": m} for m in members]


def cluster_unassigned_faces(conn, threshold=CLUSTER_THRESHOLD):
    """이름이 없는 얼굴(person_id IS NULL, embedding 있음)을 비슷한 끼리 묶습니다.

    점수(score) 높은 얼굴부터(같으면 id 오름차순) 하나씩 가져와, 지금까지 만든 그룹의
    중심(centroid)과 코사인 유사도가 가장 큰 그룹에 넣고 중심을 다시 평균 냅니다.
    어느 그룹과도 threshold 미만이면 새 그룹을 만듭니다 (순수 파이썬, 결정적 순서).
    미분류 얼굴의 예전 cluster_id 는 먼저 모두 비우고 1..K 로 새로 매깁니다.

    돌려줌: {"clustered", "cluster_count", "singleton_count"}
    """
    threshold = float(threshold)
    now = pix.now_iso()
    # 읽기와 무거운 군집 계산(순수 파이썬)은 쓰기 트랜잭션 밖에서 먼저 합니다.
    rows = conn.execute(
        f"""SELECT pf.id, pf.score, pf.embedding FROM photo_faces pf
           WHERE pf.person_id IS NULL AND pf.embedding IS NOT NULL AND COALESCE(pf.ignored, 0) = 0
             AND COALESCE(pf.cluster_excluded, 0) = 0 AND {no_label_sql('pf')}
           ORDER BY COALESCE(pf.score, 0) DESC, pf.id ASC""").fetchall()
    clusters = _cluster_numpy(rows, threshold)
    if clusters is None:
        clusters = _cluster_python(rows, threshold)
    updates = []
    singleton = 0
    for idx, cluster in enumerate(clusters, 1):
        if len(cluster["members"]) == 1:
            singleton += 1
        updates += [(idx, now, face_id) for face_id in cluster["members"]]

    def write():
        conn.execute("UPDATE photo_faces SET cluster_id = NULL "
                     "WHERE person_id IS NULL AND cluster_id IS NOT NULL AND COALESCE(ignored, 0) = 0 "
                     "AND COALESCE(cluster_excluded, 0) = 0")
        for i in range(0, len(updates), 500):
            conn.executemany("UPDATE photo_faces SET cluster_id = ?, updated_at = ? WHERE id = ?",
                             updates[i:i + 500])
        conn.commit()

    pix.with_db_retry(conn, write, immediate=True)
    return {"clustered": len(updates), "cluster_count": len(clusters), "singleton_count": singleton}


def assign_cluster_to_person(conn, cluster_id, name, tag_photos=True):
    """묶인 얼굴 그룹(cluster_id)에 이름을 붙입니다. 사람이 없으면 people 에 새로 만듭니다.
    그 그룹의 얼굴 전부를 person_id 로 잇고 cluster_id = NULL, source = 'manual' 로 바꿉니다.
    """
    try:
        cid = int(cluster_id)
    except (TypeError, ValueError):
        raise ValueError("cluster_id 가 올바르지 않습니다")
    clean = _clean_name(name)
    rows = conn.execute(
        "SELECT id, sha256 FROM photo_faces WHERE cluster_id = ? AND COALESCE(ignored, 0) = 0 "
        f"AND {no_label_sql('photo_faces')}", (cid,)).fetchall()
    if not rows:
        any_row = conn.execute(
            "SELECT 1 FROM photo_faces WHERE cluster_id = ? AND COALESCE(ignored, 0) = 0 LIMIT 1",
            (cid,)).fetchone()
        if any_row is not None:
            raise ValueError(f"'{NO_LABEL_TAG}' 태그가 붙은 사진뿐이라 이름을 붙일 수 없습니다")
        raise LookupError("해당 얼굴 그룹이 없습니다")
    pid, created = _get_or_create_person(conn, clean)
    now = pix.now_iso()
    conn.execute(
        "UPDATE photo_faces SET person_id = ?, cluster_id = NULL, cluster_excluded = 0, source = 'manual', "
        "updated_at = ? WHERE cluster_id = ? AND COALESCE(ignored, 0) = 0 "
        f"AND {no_label_sql('photo_faces')}", (pid, now, cid))
    shas = sorted({r[1] for r in rows})
    for sha in shas:
        _refresh_face_tags(conn, sha) if tag_photos else _sync_person_hidden(conn, sha)
    # 🕒 이 사진의 기록 — 인물 이름 지정
    for sha in shas:
        pix.record_photo_history_by_sha(conn, sha, "face_labeled", actor="관리자",
                                        detail=f"'{clean}' 이름 지정")
    conn.commit()
    person_faces, person_photos = _person_totals(conn, pid)
    return {"person_id": pid, "name": clean, "created": created, "updated": len(rows), "photo_count": len(shas),
            "person_face_count": person_faces, "person_photo_count": person_photos}


def _person_totals(conn, person_id):
    """사람 하나의 지금 얼굴 수·사진 수(무시한 얼굴 제외) — 제자리 갱신이 사람 카드 장수를 맞출 때 씁니다."""
    row = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT sha256) FROM photo_faces WHERE person_id = ? "
        f"AND COALESCE(ignored, 0) = 0 AND {no_label_sql('photo_faces')}",
        (int(person_id),)).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def assign_faces_to_person(conn, face_ids, name, tag_photos=True):
    """고른 얼굴들(face_ids)에 이름을 붙입니다 (그룹에 묶이지 않은 얼굴을 직접 지정할 때)."""
    ids = []
    for value in face_ids or []:
        try:
            i = int(value)
        except (TypeError, ValueError):
            continue
        if i not in ids:
            ids.append(i)
    if not ids:
        raise ValueError("face_ids 가 필요합니다")
    clean = _clean_name(name)
    rows = []
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows += conn.execute(
            f"SELECT id, sha256 FROM photo_faces WHERE id IN ({','.join('?' * len(chunk))}) "
            f"AND COALESCE(ignored, 0) = 0 AND {no_label_sql('photo_faces')}", chunk).fetchall()
    if not rows:
        any_row = None
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            any_row = conn.execute(
                f"SELECT 1 FROM photo_faces WHERE id IN ({','.join('?' * len(chunk))}) "
                "AND COALESCE(ignored, 0) = 0 LIMIT 1", chunk).fetchone()
            if any_row is not None:
                break
        if any_row is not None:
            raise ValueError(f"'{NO_LABEL_TAG}' 태그가 붙은 사진의 얼굴은 라벨링할 수 없습니다")
        raise LookupError("해당 얼굴이 없습니다")
    pid, created = _get_or_create_person(conn, clean)
    now = pix.now_iso()
    conn.executemany(
        "UPDATE photo_faces SET person_id = ?, cluster_id = NULL, cluster_excluded = 0, source = 'manual', "
        "updated_at = ? WHERE id = ?",
        [(pid, now, int(r[0])) for r in rows])
    shas = sorted({r[1] for r in rows})
    for sha in shas:
        _refresh_face_tags(conn, sha) if tag_photos else _sync_person_hidden(conn, sha)
    for sha in shas:
        pix.record_photo_history_by_sha(conn, sha, "face_labeled", actor="관리자",
                                        detail=f"'{clean}' 이름 지정")
    conn.commit()
    person_faces, person_photos = _person_totals(conn, pid)
    return {"person_id": pid, "name": clean, "created": created, "updated": len(rows), "photo_count": len(shas),
            "person_face_count": person_faces, "person_photo_count": person_photos}


def _person_row(conn, person_id):
    try:
        pid = int(person_id)
    except (TypeError, ValueError):
        raise ValueError("person_id 가 올바르지 않습니다")
    row = conn.execute("SELECT id, name, hidden, no_label FROM people WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise LookupError("그런 사람이 없습니다")
    return row


def _person_shas(conn, pid):
    # 파일 내용이 바뀌어 얼굴 기록이 끊긴 사진도 숨김 기록으로 함께 찾습니다
    return [r[0] for r in conn.execute(
        """SELECT sha256 FROM photo_faces WHERE person_id = ?
           UNION SELECT sha256 FROM photo_person_hidden WHERE person_id = ?""", (pid, pid))]


def set_person_hidden(conn, person_id, hidden):
    """사람을 숨기거나 숨김을 풉니다. 이름·얼굴 연결은 그대로 두고, 그 사람이 나온 사진(함께 찍은 사진 포함)도 같이 숨깁니다."""
    pid, name, was, no_label = _person_row(conn, person_id)
    if hidden and no_label:
        raise ValueError("라벨링 안 함으로 둔 사람은 숨길 수 없습니다. 먼저 되돌려 주세요")
    shas = _person_shas(conn, pid)
    conn.execute("UPDATE people SET hidden = ?, updated_at = ? WHERE id = ?", (int(bool(hidden)), pix.now_iso(), pid))
    for sha in shas:
        _refresh_face_tags(conn, sha)
    conn.commit()
    return {"person_id": pid, "name": name, "hidden": bool(hidden), "photo_count": len(shas)}


def exclude_cluster_from_labeling(conn, cluster_id):
    """얼굴 그룹을 '라벨링 안 함'으로 둡니다. 이름 대신 표시용 사람을 만들어 이어 두므로,
    앞으로 스캔한 사진에 같은 얼굴이 나와도 미분류로 다시 나타나지 않습니다."""
    try:
        cid = int(cluster_id)
    except (TypeError, ValueError):
        raise ValueError("cluster_id 가 올바르지 않습니다")
    rows = conn.execute("SELECT id, sha256 FROM photo_faces WHERE cluster_id = ? AND person_id IS NULL "
                        f"AND COALESCE(ignored, 0) = 0 AND {no_label_sql('photo_faces')}", (cid,)).fetchall()
    if not rows:
        raise LookupError("해당 얼굴 그룹이 없습니다")
    now = pix.now_iso()
    pid = int(conn.execute("INSERT INTO people (name, note, no_label, created_at, updated_at) VALUES (?, '', 1, ?, ?)",
                           (f"{NO_LABEL_PREFIX}{uuid.uuid4().hex}", now, now)).lastrowid)
    conn.execute("UPDATE people SET name = ? WHERE id = ?", (f"{NO_LABEL_PREFIX}{pid}", pid))
    conn.executemany("UPDATE photo_faces SET person_id = ?, cluster_id = NULL, source = 'manual', updated_at = ? WHERE id = ?",
                     [(pid, now, r[0]) for r in rows])
    shas = sorted({r[1] for r in rows})
    for sha in shas:
        _refresh_face_tags(conn, sha)
        pix.record_photo_history_by_sha(conn, sha, "face_excluded", actor="관리자", detail="라벨링 안 함")
    conn.commit()
    return {"person_id": pid, "no_label": True, "updated": len(rows), "photo_count": len(shas)}


def set_person_no_label(conn, person_id, no_label):
    """등록된 사람을 라벨링 안 함으로 바꾸거나 되돌립니다. 이름 없이 제외했던 그룹은 되돌리면 미분류 그룹이 됩니다."""
    pid, name, hidden, _was = _person_row(conn, person_id)
    if no_label and hidden:
        raise ValueError("숨긴 사람입니다. 먼저 숨김을 해제해 주세요")
    shas = _person_shas(conn, pid)
    now = pix.now_iso()
    cluster_id = None
    if not no_label and name == f"{NO_LABEL_PREFIX}{pid}":
        cluster_id = int(conn.execute("SELECT COALESCE(MAX(cluster_id), 0) + 1 FROM photo_faces").fetchone()[0])
        conn.execute("UPDATE photo_faces SET person_id = NULL, cluster_id = ?, source = 'auto', updated_at = ? "
                     "WHERE person_id = ?", (cluster_id, now, pid))
        conn.execute("DELETE FROM people WHERE id = ?", (pid,))
    else:
        conn.execute("UPDATE people SET no_label = ?, updated_at = ? WHERE id = ?", (int(bool(no_label)), now, pid))
    for sha in shas:
        _refresh_face_tags(conn, sha)
    conn.commit()
    return {"person_id": pid, "no_label": bool(no_label), "cluster_id": cluster_id, "photo_count": len(shas)}


def photo_face_counts(conn, sha256):
    """이 사진의 라벨링 대상 얼굴 수 (무시 제외) — (전체, 이름 붙은 얼굴, 이름 없는 얼굴)."""
    row = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN person_id IS NOT NULL THEN 1 ELSE 0 END) "
        "FROM photo_faces WHERE sha256 = ? AND COALESCE(ignored, 0) = 0", (sha256,)).fetchone()
    total = int(row[0] or 0)
    labeled = int(row[1] or 0)
    return total, labeled, max(0, total - labeled)


def sync_photo_label_tag(conn, sha256):
    """사진에 '라벨링금지' 태그가 붙으면 아직 이름 없는 얼굴(cluster_id 있는 미분류 얼굴)을 즉시 미분류 그룹에서 뺍니다.
    이름이 붙은 얼굴(person_id)은 그대로 두고, 얼굴 행은 지우지 않습니다. 태그가 없으면 막는 것도 없습니다
    (태그를 떼면 쿼리 필터가 풀려 다음 묶기·스캔에서 다시 대상이 됩니다). 돌려줌: {"blocked", "cleared"}."""
    if not photo_has_no_label_tag(conn, sha256):
        return {"blocked": False, "cleared": 0}
    cleared = conn.execute(
        "UPDATE photo_faces SET cluster_id = NULL, updated_at = ? "
        "WHERE sha256 = ? AND person_id IS NULL AND COALESCE(ignored, 0) = 0 AND cluster_id IS NOT NULL",
        (pix.now_iso(), sha256)).rowcount
    return {"blocked": True, "cleared": int(cleared or 0)}


def block_photo_labeling(conn, sha256, actor="관리자"):
    """🚫 이 사진 라벨링 안 함 — 이 사진에 '인물라벨링금지' 태그(source='user')를 붙이고
    이름 없는 얼굴을 미분류 그룹에서 뺍니다. 다른 사진의 얼굴·그룹은 건드리지 않습니다.
    예전 이름 '라벨링금지' 행이 있으면 정식 이름으로 흡수합니다.
    커밋까지 하고 돌려줌: {"tag", "blocked", "cleared", "face_count", "labeled_count", "unassigned_count"}. """
    now = pix.now_iso()
    legacy = [v for v in no_label_tag_variants() if v != NO_LABEL_TAG]
    if legacy:
        conn.execute(
            f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({','.join('?' * len(legacy))})",
            (sha256, *legacy))
    conn.execute(
        "INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user') "
        "ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'",
        (sha256, NO_LABEL_TAG))
    cleared = conn.execute(
        "UPDATE photo_faces SET cluster_id = NULL, updated_at = ? "
        "WHERE sha256 = ? AND person_id IS NULL AND COALESCE(ignored, 0) = 0 AND cluster_id IS NOT NULL",
        (now, sha256)).rowcount
    pix.record_photo_history_by_sha(conn, sha256, "face_excluded", actor=actor,
                                    detail=f"이 사진 라벨링 안 함 (#{NO_LABEL_TAG})")
    conn.commit()
    face_count, labeled, unassigned = photo_face_counts(conn, sha256)
    return {"tag": NO_LABEL_TAG, "blocked": True, "cleared": int(cleared or 0),
            "face_count": face_count, "labeled_count": labeled, "unassigned_count": unassigned}


def unblock_photo_labeling(conn, sha256, actor="관리자"):
    """'인물라벨링금지' 태그(예전 이름 '라벨링금지' 포함)를 뗍니다 — 이제 이 사진의 얼굴이 다시 라벨링 대상(다음 묶기·스캔·조회)에 들어옵니다."""
    variants = no_label_tag_variants()
    removed = conn.execute(
        f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({','.join('?' * len(variants))})",
        (sha256, *variants)).rowcount
    if removed:
        pix.record_photo_history_by_sha(conn, sha256, "face_excluded", actor=actor,
                                        detail=f"인물라벨링금지 해제 (#{NO_LABEL_TAG})")
    conn.commit()
    face_count, labeled, unassigned = photo_face_counts(conn, sha256)
    return {"tag": NO_LABEL_TAG, "blocked": False, "tag_removed": bool(removed),
            "face_count": face_count, "labeled_count": labeled, "unassigned_count": unassigned}


def rename_person(conn, person_id, new_name):
    """사람 이름을 바꿉니다. source='face' 태그도 새 이름으로 함께 바꿉니다."""
    try:
        pid = int(person_id)
    except (TypeError, ValueError):
        raise ValueError("person_id 가 올바르지 않습니다")
    clean = _clean_name(new_name)
    row = conn.execute("SELECT name FROM people WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise LookupError("그런 사람이 없습니다")
    old = row[0]
    if old == clean:
        return {"person_id": pid, "name": clean, "old_name": old, "updated": 0}
    dup = conn.execute("SELECT id FROM people WHERE name = ? AND id <> ?", (clean, pid)).fetchone()
    if dup is not None:
        raise ValueError(f"이미 '{clean}' 이름의 사람이 있습니다. 합치려면 합치기를 쓰세요")
    shas = [r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM photo_faces WHERE person_id = ?", (pid,))]
    conn.execute("UPDATE people SET name = ?, updated_at = ? WHERE id = ?", (clean, pix.now_iso(), pid))
    for sha in shas:
        _refresh_face_tags(conn, sha)
    conn.commit()
    return {"person_id": pid, "name": clean, "old_name": old, "updated": len(shas)}


def delete_person(conn, person_id):
    """사람을 지웁니다. 그 사람의 얼굴은 person_id = NULL 로 풀어 다시 묶을 수 있게 남겨 둡니다."""
    try:
        pid = int(person_id)
    except (TypeError, ValueError):
        raise ValueError("person_id 가 올바르지 않습니다")
    row = conn.execute("SELECT name, hidden FROM people WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise LookupError("그런 사람이 없습니다")
    if row[1]:   # 지우면 숨겨 둔 사진이 모두 다시 보이게 됩니다
        raise ValueError("숨긴 사람입니다. 먼저 숨김을 해제한 뒤 삭제해 주세요")
    old = row[0]
    shas = [r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM photo_faces WHERE person_id = ?", (pid,))]
    cur = conn.execute(
        "UPDATE photo_faces SET person_id = NULL, cluster_id = NULL, cluster_excluded = 0, updated_at = ? "
        "WHERE person_id = ?", (pix.now_iso(), pid))
    unlinked = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    conn.execute("DELETE FROM people WHERE id = ?", (pid,))
    for sha in shas:
        _refresh_face_tags(conn, sha)
    conn.commit()
    return {"deleted": pid, "name": old, "unlinked": int(unlinked), "photo_count": len(shas)}


def merge_people(conn, from_id, to_id):
    """from_id 사람을 to_id 사람으로 합칩니다. 얼굴·태그가 to_id 로 옮겨지고 from_id 사람은 지워집니다."""
    try:
        src_id, dst_id = int(from_id), int(to_id)
    except (TypeError, ValueError):
        raise ValueError("person_id 가 올바르지 않습니다")
    if src_id == dst_id:
        raise ValueError("같은 사람끼리는 합칠 수 없습니다")
    src = conn.execute("SELECT id, name, note FROM people WHERE id = ?", (src_id,)).fetchone()
    dst = conn.execute("SELECT id, name, note FROM people WHERE id = ?", (dst_id,)).fetchone()
    if src is None or dst is None:
        raise LookupError("합칠 사람을 찾을 수 없습니다")
    if _person_row(conn, src_id)[2] and not _person_row(conn, dst_id)[2]:
        raise ValueError("숨긴 사람을 숨기지 않은 사람과 합치면 사진이 다시 보입니다. 먼저 숨김을 해제해 주세요")
    shas = [r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM photo_faces WHERE person_id = ?", (src_id,))]
    cur = conn.execute("UPDATE photo_faces SET person_id = ?, updated_at = ? WHERE person_id = ?",
                       (dst_id, pix.now_iso(), src_id))
    merged = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    # note: to 쪽이 비어 있고 from 쪽에 메모가 있으면 옮겨 둡니다
    if not (dst[2] or "").strip() and (src[2] or "").strip():
        conn.execute("UPDATE people SET note = ?, updated_at = ? WHERE id = ?",
                     (src[2], pix.now_iso(), dst_id))
    conn.execute("DELETE FROM people WHERE id = ?", (src_id,))
    for sha in shas:
        _refresh_face_tags(conn, sha)
    conn.commit()
    return {"from_id": src_id, "to_id": dst_id, "name": dst[1], "merged": int(merged), "photo_count": len(shas)}


def face_stats(conn):
    """대시보드 상태 막대에 쓸 숫자 (무시한 얼굴 ignored=1 · '라벨링금지' 태그가 붙은 사진의 얼굴은 모든 개수에서 제외)."""
    vis = f"COALESCE(ignored, 0) = 0 AND {no_label_sql('photo_faces')}"
    face_count = conn.execute(f"SELECT COUNT(*) FROM photo_faces WHERE {vis}").fetchone()[0]
    labeled = conn.execute(
        f"SELECT COUNT(*) FROM photo_faces WHERE {vis} AND person_id IS NOT NULL").fetchone()[0]
    unassigned = conn.execute(
        f"SELECT COUNT(*) FROM photo_faces WHERE {vis} AND person_id IS NULL").fetchone()[0]
    clusters = conn.execute(
        f"SELECT COUNT(DISTINCT cluster_id) FROM photo_faces "
        f"WHERE {vis} AND person_id IS NULL AND cluster_id IS NOT NULL").fetchone()[0]
    people = conn.execute("SELECT COUNT(*) FROM people WHERE hidden = 0 AND no_label = 0").fetchone()[0]
    return {"face_count": int(face_count), "labeled_count": int(labeled),
            "unassigned_count": int(unassigned), "people_count": int(people),
            "cluster_count": int(clusters)}


def _face_by_id(conn, face_id):
    try:
        fid = int(face_id)
    except (TypeError, ValueError):
        raise ValueError("face_id 가 올바르지 않습니다")
    row = conn.execute(
        "SELECT id, sha256, person_id, cluster_id, COALESCE(ignored, 0) FROM photo_faces WHERE id = ?",
        (fid,)).fetchone()
    if row is None:
        raise LookupError("해당 얼굴이 없습니다")
    return fid, row[1], row[2], row[3], int(row[4] or 0)


def unassign_face(conn, face_id):
    """이 얼굴을 지금 붙은 사람·그룹에서 떼어 미분류로 돌립니다 (person_id·cluster_id NULL, ignored=0)."""
    fid, sha, prev_person, prev_cluster, _ignored = _face_by_id(conn, face_id)
    prev_name = _person_name(conn, prev_person)
    now = pix.now_iso()
    conn.execute(
        "UPDATE photo_faces SET person_id = NULL, cluster_id = NULL, ignored = 0, cluster_excluded = 0, "
        "updated_at = ? WHERE id = ?", (now, fid))
    _refresh_face_tags(conn, sha)
    detail = f"'{prev_name}' 이름 해제 (미분류로)" if prev_name else "그룹에서 빼 미분류로"
    pix.record_photo_history_by_sha(conn, sha, "face_excluded", actor="관리자", detail=detail)
    conn.commit()
    return {"face_id": fid, "sha256": sha, "person_id": None, "cluster_id": None, "ignored": 0,
            "previous_person_id": prev_person, "previous_cluster_id": prev_cluster}


def _person_name(conn, person_id):
    if person_id is None:
        return None
    try:
        row = conn.execute("SELECT name FROM people WHERE id = ?", (int(person_id),)).fetchone()
    except Exception:
        return None
    return row[0] if row else None


def move_face_to_person(conn, face_id, person_id):
    """이 얼굴 하나를 이미 있는 사람(person_id)으로 옮깁니다 (cluster_id NULL, source='manual', ignored=0)."""
    fid, sha, prev_person, prev_cluster, _ignored = _face_by_id(conn, face_id)
    if photo_has_no_label_tag(conn, sha):
        raise ValueError(f"'{NO_LABEL_TAG}' 태그가 붙은 사진의 얼굴은 라벨링할 수 없습니다")
    try:
        pid = int(person_id)
    except (TypeError, ValueError):
        raise ValueError("person_id 가 올바르지 않습니다")
    if isinstance(person_id, bool):
        raise ValueError("person_id 가 올바르지 않습니다")
    prow = conn.execute("SELECT id, name FROM people WHERE id = ?", (pid,)).fetchone()
    if prow is None:
        raise LookupError("옮길 사람을 찾을 수 없습니다")
    prev_name = _person_name(conn, prev_person)
    now = pix.now_iso()
    conn.execute(
        "UPDATE photo_faces SET person_id = ?, cluster_id = NULL, ignored = 0, cluster_excluded = 0, "
        "source = 'manual', updated_at = ? WHERE id = ?", (pid, now, fid))
    _refresh_face_tags(conn, sha)
    detail = f"'{prev_name}' → '{prow[1]}' 이름 이동" if prev_name else f"'{prow[1]}' 이름 지정"
    pix.record_photo_history_by_sha(conn, sha, "face_labeled", actor="관리자", detail=detail)
    conn.commit()
    person_faces, person_photos = _person_totals(conn, pid)
    return {"face_id": fid, "sha256": sha, "person_id": pid, "person_name": prow[1],
            "cluster_id": None, "ignored": 0, "previous_person_id": prev_person,
            "previous_cluster_id": prev_cluster,
            "person_face_count": person_faces, "person_photo_count": person_photos}


def ignore_face(conn, face_id):
    """이 얼굴을 '얼굴 아님'으로 무시합니다 (ignored=1, person_id NULL, cluster_id NULL).
    행은 남겨 두어 다시 스캔해도 같은 자리의 오검출이 되살아나지 않게 합니다."""
    fid, sha, prev_person, prev_cluster, _ignored = _face_by_id(conn, face_id)
    now = pix.now_iso()
    conn.execute(
        "UPDATE photo_faces SET person_id = NULL, cluster_id = NULL, ignored = 1, cluster_excluded = 0, "
        "updated_at = ? WHERE id = ?", (now, fid))
    _refresh_face_tags(conn, sha)
    pix.record_photo_history_by_sha(conn, sha, "face_excluded", actor="관리자", detail="얼굴 아님(무시)")
    conn.commit()
    return {"face_id": fid, "sha256": sha, "ignored": 1, "person_id": None, "cluster_id": None,
            "previous_person_id": prev_person, "previous_cluster_id": prev_cluster}


def exclude_face_from_group(conn, face_id):
    """이 얼굴을 지금 붙은 그룹(cluster_id) 또는 사람(person_id)에서 떼어 '그룹 제외'로 표시합니다.
    person_id·cluster_id NULL, ignored=0, cluster_excluded=1 — 미분류 상태로 남지만 자동 묶기
    (cluster_unassigned_faces)와 다시 스캔(store_detected_faces)에서도 다시 같은 그룹으로 묶지 않습니다.
    얼굴 자체('얼굴 아님' 무시)는 아니라서 통계·미분류 개수에는 그대로 남습니다.
    그 사진의 source='face' 태그도 다시 맞춥니다."""
    try:
        fid = int(face_id)
    except (TypeError, ValueError):
        raise ValueError("face_id 가 올바르지 않습니다")
    row = conn.execute(
        "SELECT id, sha256, person_id, cluster_id, COALESCE(ignored, 0) FROM photo_faces WHERE id = ?",
        (fid,)).fetchone()
    if row is None:
        raise LookupError("해당 얼굴이 없습니다")
    sha, prev_person, prev_cluster = row[1], row[2], row[3]
    now = pix.now_iso()
    conn.execute(
        "UPDATE photo_faces SET person_id = NULL, cluster_id = NULL, ignored = 0, cluster_excluded = 1, "
        "updated_at = ? WHERE id = ?", (now, fid))
    _refresh_face_tags(conn, sha)
    prev_name = _person_name(conn, prev_person)
    detail = f"그룹에서 제외 ('{prev_name}')" if prev_name else "그룹에서 제외"
    pix.record_photo_history_by_sha(conn, sha, "face_excluded", actor="관리자", detail=detail)
    conn.commit()
    return {"face_id": fid, "sha256": sha, "person_id": None, "cluster_id": None, "ignored": 0,
            "cluster_excluded": 1, "previous_person_id": prev_person, "previous_cluster_id": prev_cluster}


# ---------------------------------------------------------------- llm-dashboard 얼굴 검출 호출

def _token(token=None):
    if token is not None:
        return str(token).strip()
    return os.environ.get("LLM_DASHBOARD_TOKEN", "").strip()


def _api_base(base_url):
    """http://host:8770/v1 → http://host:8770 (끝의 /v1 만 떼어 냄)."""
    base = str(base_url or "").strip().rstrip("/")
    if base.endswith("/v1"):
        return base[:-3]
    return base


def faces_detect_url(base_url):
    """photo_ai.base_url(보통 .../v1)에서 /v1/faces/detect 주소를 만듭니다."""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise FaceRemoteError("photo_ai.base_url 이 설정되지 않았습니다 (config.json photo_ai.base_url)", fatal=True)
    if base.endswith("/v1"):
        return base + "/faces/detect"
    return base + "/v1/faces/detect"


def faces_status_url(base_url):
    base = _api_base(base_url)
    if not base:
        return ""
    return base + "/api/faces/status"


def _requests_timeout(timeout, connect_timeout=FACE_CONNECT_TIMEOUT):
    """requests 용 (연결, 읽기) 타임아웃 — 연결은 짧게(PC 꺼짐·절전 시 빨리 실패), 읽기는 timeout(초).
    이미 (연결, 읽기) 튜플을 주면 그대로 돌려줍니다."""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (max(float(timeout[0]), 0.1), max(float(timeout[1]), 1.0))
    read = max(float(timeout), 1.0)
    return (min(float(connect_timeout), read), read)


def detect_faces_remote(image_bytes, base_url, timeout=120, token=None, min_score=FACE_MIN_SCORE):
    """llm-dashboard 의 POST /v1/faces/detect 를 불러 얼굴 검출 결과 dict 를 돌려줍니다.

    돌려줌: {"ok": True, "width": W, "height": H, "count": N,
             "faces": [{"bbox", "norm_bbox", "score", "embedding": [512 floats], "age", "gender"}, ...]}
    연결 실패·토큰 거부·엔진(InsightFace) 없음은 FaceRemoteError(fatal=True),
    그 밖의 요청 오류는 FaceRemoteError(fatal=False).
    얼굴 인식 경로는 Wake-on-LAN 을 보내지 않습니다 — PC 가 꺼져/절전 중이면 연결 타임아웃(기본 3초)으로
    빨리 실패해 로컬 CPU 폴백으로 전환합니다.
    """
    url = faces_detect_url(base_url)
    try:
        import requests
    except ImportError:   # requests 는 이미 쓰고 있지만, 없으면 표준 라이브러리로
        urllib_timeout = timeout[1] if isinstance(timeout, (tuple, list)) and len(timeout) == 2 else timeout
        return _detect_faces_urllib(image_bytes, url, urllib_timeout, token, min_score)
    headers = {"Content-Type": "application/json"}
    tok = _token(token)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    payload = {"image_base64": base64.b64encode(image_bytes).decode("ascii"), "min_score": float(min_score)}
    started = time.monotonic()
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=_requests_timeout(timeout))
    except requests.RequestException as exc:
        llm_health.record_disconnect("faces", f"{type(exc).__name__}: {exc}")
        raise FaceRemoteError(f"LLM Dashboard 에 연결하지 못했습니다 ({url}): {type(exc).__name__}", fatal=True)
    if resp.status_code >= 500:
        llm_health.record_disconnect("faces", f"HTTP {resp.status_code}: {resp.text[:160]}")
    result = _parse_detect_response(resp.status_code, resp.text)
    llm_health.record_success("faces", latency_ms=(time.monotonic() - started) * 1000)
    return result


def _detect_faces_urllib(image_bytes, url, timeout, token, min_score):
    import urllib.error
    import urllib.request
    payload = json.dumps({"image_base64": base64.b64encode(image_bytes).decode("ascii"),
                          "min_score": float(min_score)}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    tok = _token(token)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = _parse_detect_response(resp.status, resp.read().decode("utf-8", "replace"))
            llm_health.record_success("faces", latency_ms=(time.monotonic() - started) * 1000)
            return result
    except urllib.error.HTTPError as exc:
        if exc.code >= 500:
            llm_health.record_disconnect("faces", f"HTTP {exc.code}")
        result = _parse_detect_response(exc.code, exc.read().decode("utf-8", "replace"))
        llm_health.record_success("faces", latency_ms=(time.monotonic() - started) * 1000)
        return result
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        llm_health.record_disconnect("faces", f"{type(exc).__name__}: {exc}")
        raise FaceRemoteError(f"LLM Dashboard 에 연결하지 못했습니다 ({url}): {type(exc).__name__}", fatal=True)


def _parse_detect_response(status_code, text):
    data = None
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    if status_code >= 400:
        message = text[:300] if text else f"HTTP {status_code}"
        hint = ""
        if isinstance(data, dict):
            message = data.get("error") or data.get("detail") or message
            hint = data.get("install_hint") or ""
        fatal = status_code in (401, 403, 503)
        raise FaceRemoteError(f"얼굴 검출 요청 오류 {status_code}: {message}" + (f" — {hint}" if hint else ""),
                              fatal=fatal)
    if not isinstance(data, dict):
        raise FaceRemoteError("얼굴 검출 응답을 해석하지 못했습니다 (JSON 아님)", fatal=True)
    return data


DETECT_PROBE_TIMEOUT = 30.0       # 상태 주소가 막혔을 때 검출 주소로 확인 (모델을 처음 올리면 10초 남짓)
DETECT_PROBE_CACHE_SECONDS = 120.0
_detect_probe_cache = {"key": None, "at": 0.0, "result": None}


def _blank_jpeg():
    """얼굴 없는 64x64 회색 JPEG (검출 주소가 살아 있는지 확인용)."""
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (128, 128, 128)).save(buf, format="JPEG")
    return buf.getvalue()


def _probe_detect_engine(base_url, token=None, timeout=DETECT_PROBE_TIMEOUT, reason=""):
    """llm-dashboard 가 /api/faces/status 를 허용된 PC 에만 열어 둔 경우(403) 등,
    /v1/faces/detect 에 빈 이미지를 보내 엔진이 실제로 동작하는지 확인합니다. 결과는 잠시 캐시합니다."""
    key = (str(base_url or ""), bool(token))
    now = time.time()
    cached = _detect_probe_cache
    if cached["key"] == key and cached["result"] is not None and now - cached["at"] < DETECT_PROBE_CACHE_SECONDS:
        return dict(cached["result"])
    try:
        res = detect_faces_remote(_blank_jpeg(), base_url, timeout=max(float(timeout), 1.0), token=token)
        ok = bool(isinstance(res, dict) and res.get("ok", True))
        out = {"reachable": ok, "available": ok, "loaded": ok, "via": "detect_probe"}
        if not ok:
            out["error"] = "얼굴 검출 응답을 해석하지 못했습니다"
    except FaceRemoteError as exc:
        out = {"reachable": False, "available": False, "loaded": False, "via": "detect_probe",
               "error": f"{reason} → 검출 확인 실패: {exc}"[:300]}
    except Exception as exc:
        out = {"reachable": False, "available": False, "loaded": False, "via": "detect_probe",
               "error": f"{reason} → 검출 확인 실패: {type(exc).__name__}"[:300]}
    cached.update(key=key, at=now, result=dict(out))
    return out


def _with_local_engine_info(status):
    """원격 엔진 상태 dict 에 로컬 CPU 폴백 가능 여부(local_engine · local_fallback_available · effective)를 붙입니다."""
    out = dict(status) if isinstance(status, dict) else {"reachable": False, "available": False, "loaded": False,
                                                       "error": "상태 응답을 해석하지 못했습니다"}
    try:
        local = local_engine_status()
    except Exception as exc:
        local = {"engine": LOCAL_ENGINE, "model": LOCAL_MODEL_NAME, "installed": False,
                 "available": False, "enabled": False, "missing": list(LOCAL_REQUIRED_PACKAGES),
                 "error": f"{type(exc).__name__}: {exc}"}
    out["local_engine"] = local
    out["local_fallback_available"] = bool(local.get("available"))
    remote_ok = bool(out.get("reachable") and out.get("available")
                     and not (not out.get("loaded") and out.get("error")))
    if remote_ok:
        out["effective"] = REMOTE_ENGINE
    elif out["local_fallback_available"]:
        out["effective"] = LOCAL_ENGINE
    else:
        out["effective"] = None
    # PC GPU 와 Pi CPU 를 동시에 병렬로 쓸 수 있는 상태인지 (원격 정상 + 로컬 설치·활성 + 병렬 설정 on)
    out["parallel_with_remote"] = bool(remote_ok and out["local_fallback_available"]
                                       and parallel_local_enabled())
    return out


def remote_engine_status(base_url, timeout=1.5, token=None):
    """llm-dashboard 의 GET /api/faces/status 를 짧게 확인합니다 (PC 가 잠들어 있으면 실패해도 그만).

    돌려줌: llm-dashboard 의 {available, loaded, model, providers, error?, install_hint?} + reachable
           + local_engine(로컬 CPU 폴백 상태) · local_fallback_available · effective("remote"|"local_cpu"|None)
    연결하지 못하면 {"reachable": False, "available": False, "loaded": False, "error": ...} + 로컬 폴백 정보
    """
    url = faces_status_url(base_url)
    if not url:
        return _with_local_engine_info({"reachable": False, "available": False, "loaded": False,
                                        "error": "photo_ai.base_url 이 설정되지 않았습니다"})
    headers = {}
    tok = _token(token)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    try:
        import requests
        resp = requests.get(url, headers=headers, timeout=timeout)
        status, text = resp.status_code, resp.text
    except Exception as exc:
        llm_health.record_disconnect("faces_status", f"{type(exc).__name__}: {exc}")
        return _with_local_engine_info({"reachable": False, "available": False, "loaded": False,
                                        "error": f"연결하지 못했습니다: {type(exc).__name__}"})
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = None
    if status >= 400:
        if status >= 500:
            llm_health.record_disconnect("faces_status", f"HTTP {status}")
        detail = text[:200] if text else f"HTTP {status}"
        if isinstance(data, dict):
            detail = data.get("detail") or data.get("error") or detail
        if status in (403, 404):
            # 상태 주소만 막혔거나 없어진 경우 — 실제 검출 주소(/v1/faces/detect)로 확인합니다
            return _with_local_engine_info(_probe_detect_engine(base_url, token=token,
                                                                reason=f"HTTP {status}: {detail}"[:200]))
        return _with_local_engine_info({"reachable": False, "available": False, "loaded": False,
                                        "error": f"HTTP {status}: {detail}"[:300]})
    if not isinstance(data, dict):
        return _with_local_engine_info({"reachable": False, "available": False, "loaded": False,
                                        "error": "상태 응답을 해석하지 못했습니다"})
    out = dict(data)
    out["reachable"] = True
    return _with_local_engine_info(out)


# ---------------------------------------------------------------- 명령

def _load_scan_state():
    try:
        data = json.loads(FACE_SCAN_STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_scan_state(state):
    try:
        FACE_SCAN_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FACE_SCAN_STATE.with_name(FACE_SCAN_STATE.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, FACE_SCAN_STATE)
    except OSError:
        pass


def _people_shas(conn, shas):
    """AI 분석·태그를 보고 사람이 찍힌 사진의 sha256 집합을 고릅니다 (--only-people)."""
    found = set()
    shas = list(dict.fromkeys(shas))
    for start in range(0, len(shas), 500):
        chunk = shas[start:start + 500]
        marks = ','.join('?' * len(chunk))
        for sha, tag in conn.execute(f"SELECT sha256, tag FROM photo_tags WHERE sha256 IN ({marks})", chunk):
            if sha not in found and photo_ai._has_person_tag([tag]):
                found.add(sha)
        for sha, caption, raw in conn.execute(
                f"SELECT sha256, caption, raw FROM photo_ai WHERE sha256 IN ({marks})", chunk):
            if sha in found:
                continue
            parsed = photo_ai._extract_json(raw) if raw else None
            if photo_ai._raw_has_person(parsed) or photo_ai._caption_has_person(caption):
                found.add(sha)
    return found


def scan_candidates(conn, only_people=False):
    """아직 얼굴을 저장하지 않은 사진(민감 제외 · 숨김 포함, 이미지)을 최근 순으로 돌려줍니다.
    민감 사진(photo_flags.sensitive=1)만 자동 스캔에서 빼고, 숨김 사진(photo_flags.hidden=1)은
    얼굴 라벨링에 포함합니다. 무시된 얼굴(ignored=1)도 '이미 검토한 사진'으로 남겨 두어
    같은 사진을 다시 스캔·부활시키지 않습니다."""
    rows = conn.execute(
        """SELECT p.id, p.sha256, COALESCE(fl.rotation, 0) AS rotation
           FROM photos p
           LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
           WHERE p.error IS NULL
             AND COALESCE(p.media_type, 'image') = 'image'
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
             AND NOT EXISTS (SELECT 1 FROM photo_faces pf WHERE pf.sha256 = p.sha256)
             AND NOT EXISTS (SELECT 1 FROM photo_flags fls WHERE fls.sha256 = p.sha256 AND fls.sensitive = 1)
             AND NOT EXISTS (SELECT 1 FROM photo_tags nlt WHERE nlt.sha256 = p.sha256 AND nlt.tag IN ({nl_variants}))
           ORDER BY p.taken_at IS NULL, p.taken_at DESC, p.id DESC""".format(nl_variants=no_label_tag_in_sql())).fetchall()
    if only_people:
        people = _people_shas(conn, [r[1] for r in rows])
        rows = [r for r in rows if r[1] in people]
    return rows


def pending_scan_candidates(conn, only_people=False, redo=False):
    """아직 얼굴을 저장하지 않은 사진 중, 이번 스캔에서 실제로 살펴볼 후보.

    얼굴이 하나도 없어 .runtime/photo_faces_scanned.json(zero_face)에 적어 둔 사진은 뺍니다
    (--redo 면 그 기록을 무시). 사무실 자동 출근 워처가 '스캔할 대기 사진 수'를 셀 때도
    scan_faces 와 같은 기준을 쓰도록 이 함수를 함께 씁니다.
    """
    rows = scan_candidates(conn, only_people=only_people)
    if redo:
        return rows
    zero_face = _load_scan_state().get("zero_face")
    if not isinstance(zero_face, dict) or not zero_face:
        return rows
    return [r for r in rows if r[1] not in zero_face]


def scan_scope_count(conn):
    """얼굴 스캔 대상 사진의 전체 수 — scan_candidates 와 같은 조건(민감 제외·숨김 포함·원본 있는 이미지·오류 없음)."""
    row = conn.execute(
        """SELECT COUNT(*) FROM photos p
           WHERE p.error IS NULL
             AND COALESCE(p.media_type, 'image') = 'image'
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
             AND NOT EXISTS (SELECT 1 FROM photo_flags fls WHERE fls.sha256 = p.sha256 AND fls.sensitive = 1)
             AND NOT EXISTS (SELECT 1 FROM photo_tags nlt WHERE nlt.sha256 = p.sha256 AND nlt.tag IN ({nl_variants}))""".format(nl_variants=no_label_tag_in_sql())).fetchone()
    return int(row[0] if row else 0)


def face_scan_progress(conn):
    """얼굴 스캔 전체 진행률용 사진 수 (Face 팝업의 '전체 진행').

    - eligible_total: 스캔 대상 사진 전체 (scan_candidates 와 같은 기준)
    - remaining: 아직 얼굴을 살펴보지 않은 사진 수 (pending_scan_candidates 와 같은 기준 — zero_face 기록 제외)
    - scanned_total: 스캔을 마친 사진 수 (얼굴 저장 또는 zero_face 기록)
    - overall_pct: 0~100 진행률 (소수점 첫째 자리)

    사진이 많으면 집계가 무거우므로 부르는 쪽(office)에서 짧게 캐시해 씁니다.
    """
    eligible_total = scan_scope_count(conn)
    remaining = min(len(pending_scan_candidates(conn, only_people=False, redo=False)), eligible_total)
    scanned_total = max(0, eligible_total - remaining)
    overall_pct = round(scanned_total * 100.0 / eligible_total, 1) if eligible_total > 0 else 0.0
    return {"scanned_total": scanned_total, "eligible_total": eligible_total,
            "remaining": remaining, "overall_pct": overall_pct}


def scan_concurrency(value=None):
    """얼굴 스캔 동시 처리 수. 우선순위: 인자(--concurrency) → 환경변수 PHOTO_FACES_CONCURRENCY → 기본 2.
    1 이면 예전처럼 한 장씩 직렬로, 그보다 크면 준비·원격 검출을 병렬로 미리 해 둡니다."""
    raw = value if value is not None else os.environ.get(SCAN_CONCURRENCY_ENV, "")
    text = str(raw if raw is not None else "").strip()
    if not text:
        return DEFAULT_SCAN_CONCURRENCY
    try:
        num = int(text)
    except (TypeError, ValueError):
        return DEFAULT_SCAN_CONCURRENCY
    return max(1, min(num, MAX_SCAN_CONCURRENCY))


def _detect_one(photo_id, src, rotation, max_side, base_url, token, detect):
    """워커 스레드: Pi 이미지 준비(리사이즈)와 원격 얼굴 검출만 합니다.
    SQLite·zero_face 상태·progress 콜백·로그는 건드리지 않습니다 (메인 스레드 담당).
    돌려줌: {"photo_id", "result": detect 응답} 또는 {"photo_id", "error", "kind": image|fatal|remote|unexpected}"""
    try:
        jpeg = photo_ai.prepare_image(src, int(max_side), int(rotation or 0))
    except Exception as exc:
        return {"photo_id": photo_id, "kind": "image",
                "error": f"이미지를 읽지 못했습니다 — {type(exc).__name__}: {exc}"}
    try:
        result = detect(jpeg, base_url, timeout=SCAN_DETECT_TIMEOUT, token=token)
    except FaceRemoteError as exc:
        return {"photo_id": photo_id, "kind": "fatal" if exc.fatal else "remote", "error": str(exc)}
    except Exception as exc:   # 예상 밖 오류도 한 장 때문에 멈추지 않게
        return {"photo_id": photo_id, "kind": "unexpected", "error": f"{type(exc).__name__}: {exc}"}
    return {"photo_id": photo_id, "result": result,
            "engine": (result.get("engine") if isinstance(result, dict) else None) or REMOTE_ENGINE}


def _engine_label(engine):
    if engine == LOCAL_ENGINE:
        return "Pi CPU 폴백"
    if engine == PARALLEL_ENGINE:
        return "PC GPU + Pi CPU 병렬"
    return "PC GPU"


def face_history_model(engine):
    """photo_history.model 에 남길 얼굴 인식 엔진·모델 이름 (예: PC GPU · buffalo_l, Pi CPU · buffalo_l)."""
    if engine == LOCAL_ENGINE:
        return f"Pi CPU · {LOCAL_MODEL_NAME}"
    if engine == PARALLEL_ENGINE:
        return f"PC GPU + Pi CPU · {LOCAL_MODEL_NAME}"
    return f"PC GPU · {LOCAL_MODEL_NAME}"


def scan_faces(conn, pcfg, ai_cfg, limit=0, only_people=False, redo=False,
               max_side=FACE_MAX_SIDE, auto_match_threshold=AUTO_MATCH_THRESHOLD, log=print,
               detect_fn=None, progress=None, concurrency=None, should_stop=None,
               local_only=False, force_local=False):
    """아직 얼굴을 저장하지 않은 사진을 검출해 photo_faces 에 저장합니다.

    - 원격(llm-dashboard PC)을 먼저 쓰고, 원격이 연결 실패·꺼짐(FaceRemoteError fatal)이면
      로컬 폴백이 가능할 때(local_engine_available — 패키지 설치 + photo_faces.local_fallback 활성)
      라즈베리파이 로컬 CPU InsightFace buffalo_l 로 이어서 검출합니다.
    - 로컬 CPU 폴백 모드에서는 동시성을 1로 강제하고, 사진 1장 처리 뒤 local_sleep_seconds 만큼 쉽니다.
      동영상 변환(TRANSCODE_LOCK) 중에는 잠깐 기다렸다가 양보합니다(--force-local 은 예외).
    - 얼굴이 하나도 없는 사진은 .runtime/photo_faces_scanned.json 에 적어 두어 다음 스캔에서 또 부르지 않습니다
      (--redo 면 그 기록도 무시하고 다시 검출).
    - concurrency: 준비+검출을 동시에 할 사진 수 (기본 2, 1 이면 예전처럼 직렬 · 로컬 CPU는 항상 1).
                  병렬이어도 DB 쓰기(store_detected_faces)·zero_face 저장·progress·연속 실패 중단은 메인 스레드에서만 합니다.
    - progress: 사진 한 장마다 {"done", "total", "scanned", "faces", "matched", "failed", "no_source",
                "stopped", "yielded", "engine"} 를 받습니다.
    - should_stop: True 를 돌려주면 새 사진을 시작하지 않고, 하던 것만 저장한 뒤 끝냅니다 (결과에 "held": True).
    - local_only: 이번 스캔은 원격을 시도하지 않고 로컬 CPU로만 (동영상 변환 중이면 양보).
    - force_local: 로컬 CPU 강제 (동영상 변환 중이어도 양보하지 않음 · 수동 CLI --force-local).
    돌려줌: {"scanned", "faces", "matched", "failed", "no_source", "stopped", "yielded", "engine"}
    """
    detect = detect_fn or detect_faces_remote
    _inner_stop = should_stop
    should_stop = (lambda: bool(_inner_stop() or disk_detach.active())) if _inner_stop else disk_detach.active
    settings = load_face_settings()
    force_local = bool(force_local)
    local_only = bool(local_only)
    force_engine_local = force_local or local_only
    local_ok = local_engine_available(settings)
    engine_mode = LOCAL_ENGINE if force_engine_local else REMOTE_ENGINE
    if force_engine_local and not local_engine_installed():
        raise FaceRemoteError(_local_unavailable_message(settings), fatal=True)
    state = _load_scan_state()
    zero_face = state.setdefault("zero_face", {})
    rows = pending_scan_candidates(conn, only_people=only_people, redo=redo)
    if limit and limit > 0:
        rows = rows[:limit]

    stats = {"scanned": 0, "faces": 0, "matched": 0, "failed": 0, "no_source": 0, "stopped": False,
             "yielded": False, "engine": None, "workers": {"remote": 0, "local": 0}}

    def notify(n_done):
        if progress is None:
            return
        try:
            progress({"done": n_done, "total": len(rows), "scanned": stats["scanned"],
                      "faces": stats["faces"], "matched": stats["matched"], "failed": stats["failed"],
                      "no_source": stats["no_source"], "stopped": stats["stopped"],
                      "yielded": stats["yielded"], "engine": stats["engine"] or engine_mode,
                      "workers": dict(stats["workers"])})
        except Exception:
            pass

    if not rows:
        log("[i] 새로 얼굴을 검출할 사진이 없습니다.")
        stats["engine"] = engine_mode
        notify(0)
        return stats
    roots = pix._connected_roots(pcfg)
    t0 = time.time()
    base_url = ai_cfg.get("base_url") or ""
    token = ai_cfg.get("token") or None
    streak = 0

    def apply_success(r, result, engine=None):
        """메인 스레드: 검출 결과를 DB 에 저장하고 zero_face 상태를 맞춥니다."""
        nonlocal streak
        faces = (result or {}).get("faces") or []
        res = store_detected_faces(conn, r["sha256"], faces, auto_match_threshold=auto_match_threshold,
                                   rotation=int(r["rotation"] or 0))
        _record_face_scan_history(conn, r["sha256"], res.get("stored"), res.get("matched"),
                                  engine or stats["engine"] or engine_mode)
        stats["scanned"] += 1
        stats["faces"] += res["stored"]
        stats["matched"] += res["matched"]
        streak = 0
        if faces:
            zero_face.pop(r["sha256"], None)
        else:
            zero_face[r["sha256"]] = pix.now_iso()
            _save_scan_state(state)

    def switch_to_local(reason):
        """원격이 fatal 로 실패하면 로컬 CPU 폴백으로 전환 (가능할 때만)."""
        nonlocal engine_mode
        if engine_mode == LOCAL_ENGINE:
            return True
        if force_engine_local or not local_ok:
            return False
        engine_mode = LOCAL_ENGINE
        stats["engine"] = LOCAL_ENGINE
        log(f"[i] llm-dashboard 얼굴 엔진을 쓸 수 없어 라즈베리파이 로컬 CPU({LOCAL_MODEL_NAME}) 폴백으로 전환합니다 "
            f"— {reason}")
        return True

    def local_yield_gate():
        """로컬 CPU 모드에서 동영상 변환(TRANSCODE_LOCK) 중이면 잠깐 기다리거나 양보합니다. True = 계속."""
        if engine_mode != LOCAL_ENGINE or force_local:
            return True
        if not settings.get("local_yield_transcode", True):
            return True
        if not _transcode_running():
            return True
        wait = max(0.0, float(settings.get("local_transcode_wait_seconds") or 0.0))
        poll = max(0.05, float(settings.get("local_transcode_poll_seconds") or LOCAL_TRANSCODE_POLL_SECONDS))
        log("[i] 동영상 변환이 실행 중이라 로컬 CPU 얼굴 인식을 잠시 기다립니다 (과열·스왑 방지).")
        deadline = time.monotonic() + wait
        while True:
            if should_stop and should_stop():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll, remaining))
            if not _transcode_running():
                log("[i] 동영상 변환이 끝나 로컬 CPU 얼굴 인식을 이어서 시작합니다.")
                return True
        stats["yielded"] = True
        log("[i] 동영상 변환이 계속되고 있어 로컬 CPU 얼굴 인식을 이번 스캔에서는 양보합니다. (수동 강제: --force-local)")
        return False

    def detect_local_safe(jpeg):
        return detect_faces_local(jpeg, min_score=FACE_MIN_SCORE, settings=settings,
                                  require_enabled=not force_engine_local)

    def run_serial(start_index):
        """rows[start_index:] 를 한 장씩 처리 (원격 모드면 fatal 시 로컬 CPU 폴백으로 전환)."""
        nonlocal streak, engine_mode
        for idx in range(start_index, len(rows)):
            r = rows[idx]
            n = idx + 1
            if should_stop and should_stop():
                stats["held"] = True
                break
            if engine_mode == LOCAL_ENGINE and not local_yield_gate():
                break   # 동영상 변환 중 — 이번 스캔 양보
            try:
                src = pix._find_source(conn, roots, r["id"])
                if src is None:
                    stats["no_source"] += 1
                    continue
                try:
                    jpeg = photo_ai.prepare_image(src, int(max_side), int(r["rotation"] or 0))
                except Exception as exc:
                    stats["failed"] += 1
                    streak += 1
                    log(f"[!] {r['id']} ({src.name}): 이미지를 읽지 못했습니다 — {type(exc).__name__}: {exc}")
                    if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                        stats["stopped"] = True
                        break
                    continue
                if engine_mode == LOCAL_ENGINE:
                    try:
                        result = detect_local_safe(jpeg)
                    except FaceRemoteError as exc:
                        if exc.fatal:
                            log(f"[!] 중단: {exc}")
                            stats["stopped"] = True
                            break
                        stats["failed"] += 1
                        streak += 1
                        log(f"[!] {r['id']} ({src.name}): {exc}")
                        if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                            stats["stopped"] = True
                            break
                        continue
                    except Exception as exc:   # 예상 밖 오류도 한 장 때문에 멈추지 않게
                        stats["failed"] += 1
                        streak += 1
                        log(f"[!] {r['id']} ({src.name}): {type(exc).__name__}: {exc}")
                        if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                            stats["stopped"] = True
                            break
                        continue
                    stats["engine"] = LOCAL_ENGINE
                else:
                    try:
                        result = detect(jpeg, base_url, timeout=SCAN_DETECT_TIMEOUT, token=token)
                    except FaceRemoteError as exc:
                        if exc.fatal and switch_to_local(str(exc)):
                            # 원격이 죽었을 때 이 사진부터 로컬 CPU로 다시 시도
                            if not local_yield_gate():
                                break
                            try:
                                result = detect_local_safe(jpeg)
                            except FaceRemoteError as lexc:
                                if lexc.fatal:
                                    log(f"[!] 중단: {lexc}")
                                    stats["stopped"] = True
                                    break
                                stats["failed"] += 1
                                streak += 1
                                log(f"[!] {r['id']} ({src.name}): {lexc}")
                                if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                                    stats["stopped"] = True
                                    break
                                continue
                            except Exception as exc:
                                stats["failed"] += 1
                                streak += 1
                                log(f"[!] {r['id']} ({src.name}): {type(exc).__name__}: {exc}")
                                if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                                    stats["stopped"] = True
                                    break
                                continue
                            stats["engine"] = LOCAL_ENGINE
                        elif exc.fatal:
                            log(f"[!] 중단: {exc}")
                            stats["stopped"] = True
                            break
                        else:
                            stats["failed"] += 1
                            streak += 1
                            log(f"[!] {r['id']} ({src.name}): {exc}")
                            if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                                stats["stopped"] = True
                                break
                            continue
                    except Exception as exc:   # 예상 밖 오류도 한 장 때문에 멈추지 않게
                        stats["failed"] += 1
                        streak += 1
                        log(f"[!] {r['id']} ({src.name}): {type(exc).__name__}: {exc}")
                        if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                            stats["stopped"] = True
                            break
                        continue
                    else:
                        stats["engine"] = (result.get("engine") if isinstance(result, dict) else None) \
                            or REMOTE_ENGINE
                apply_success(r, result, stats["engine"] or engine_mode)
                if engine_mode == LOCAL_ENGINE:
                    sleep_s = float(settings.get("local_sleep_seconds") or 0.0)
                    if sleep_s > 0:
                        time.sleep(sleep_s)
                if n % 20 == 0:
                    el = time.time() - t0
                    eng_label = _engine_label(stats["engine"] or engine_mode)
                    log(f"[*] {n}/{len(rows)} ({eng_label}, {el / n:.1f}초/장): 얼굴 {stats['faces']}, "
                        f"자동 일치 {stats['matched']}, 실패 {stats['failed']}, 매체 없음 {stats['no_source']}")
            finally:
                notify(n)

    def run_parallel(remote_workers):
        """PC GPU 원격 워커(remote_workers) + Pi 로컬 CPU 워커(1)가 공유 큐에서 서로 다른 사진을 나눠 병렬 처리.

        - 원격 워커: 사진 준비(prepare_image) + 원격 검출(detect). fatal 오류(PC 꺼짐·연결 끊김)면 자기 사진을
          큐 앞으로 되돌리고 원격 워커들을 멈춥니다 — 남은 사진은 Pi 로컬 워커가 이어서 처리합니다(기존 폴백 유지).
        - Pi 로컬 워커(1개·onnxruntime intra_op 2): 동영상 변환 중에는 양보하고, 그동안에도 원격 워커는 계속 돕니다.
        - 결과 처리(SQLite 쓰기·zero_face·progress·연속 실패 중단)는 기존처럼 전부 메인 스레드에서만 합니다.
        """
        nonlocal streak, engine_mode
        stats["engine"] = PARALLEL_ENGINE
        stats["workers"] = {"remote": 0, "local": 0}
        sources = [pix._find_source(conn, roots, r["id"]) for r in rows]   # 원본 조회는 메인 스레드에서만 (SQLite)

        work_cond = threading.Condition()
        work_items = deque(range(len(rows)))
        remote_active = [0]            # 살아 있는 원격 워커 수 (로컬 워커는 이들이 끝날 때까지 큐가 비어도 기다림)
        active = [0]                   # 살아 있는 워커 전체 수
        stop_new = threading.Event()   # 일시 정지(should_stop)·연속 실패 중단 — 새 사진을 꺼내지 않음
        remote_stop = threading.Event()  # 원격 fatal — 원격 워커 중단
        local_stop = threading.Event()   # 로컬 fatal·양보 — 로컬 워커 중단
        local_yielded = [False]
        held_seen = threading.Event()   # 워커가 should_stop(일시 정지)을 보고 새 사진 꺼내기를 멈춤
        results = queue.Queue()
        done_count = 0

        def take_work(is_local):
            with work_cond:
                while True:
                    if stop_new.is_set():
                        return None
                    if is_local and local_stop.is_set():
                        return None
                    if not is_local and remote_stop.is_set():
                        return None
                    if work_items:
                        return work_items.popleft()
                    if not is_local:
                        return None
                    if remote_active[0] <= 0:
                        return None   # 원격 워커가 모두 끝나고 큐도 비었음
                    work_cond.wait(timeout=0.2)   # 원격이 fatal 로 사진을 되돌릴 수도 있어 조금 더 기다림

        def requeue_front(idx):
            with work_cond:
                work_items.appendleft(idx)
                work_cond.notify_all()

        def finish_worker(is_local):
            with work_cond:
                if not is_local:
                    remote_active[0] -= 1
                active[0] -= 1
                work_cond.notify_all()

        def alive_count():
            with work_cond:
                return active[0]

        def remote_alive():
            with work_cond:
                return remote_active[0] > 0

        def should_stop_now():
            if not should_stop:
                return False
            try:
                return bool(should_stop())
            except Exception:
                return False

        def prepare_one(idx, src, r):
            return photo_ai.prepare_image(src, int(max_side), int(r["rotation"] or 0))

        def remote_worker():
            try:
                while True:
                    if stop_new.is_set():
                        break
                    if should_stop_now():   # 일시 정지 — 새 사진은 꺼내지 않고 하던 것만 마칩니다
                        held_seen.set()
                        break
                    idx = take_work(False)
                    if idx is None:
                        break
                    if stop_new.is_set():
                        requeue_front(idx)
                        break
                    if should_stop_now():
                        held_seen.set()
                        requeue_front(idx)
                        break
                    r = rows[idx]
                    src = sources[idx]
                    if src is None:
                        results.put({"idx": idx, "kind": "no_source"})
                        continue
                    try:
                        jpeg = prepare_one(idx, src, r)
                    except Exception as exc:
                        results.put({"idx": idx, "kind": "image",
                                     "error": f"이미지를 읽지 못했습니다 — {type(exc).__name__}: {exc}"})
                        continue
                    if remote_stop.is_set():
                        requeue_front(idx)   # 다른 원격 워커가 fatal 로 멈춘 뒤 — 이 사진은 Pi 로컬이 처리
                        break
                    try:
                        result = detect(jpeg, base_url, timeout=SCAN_DETECT_TIMEOUT, token=token)
                    except FaceRemoteError as exc:
                        if exc.fatal:
                            remote_stop.set()
                            requeue_front(idx)
                            results.put({"idx": idx, "kind": "remote_fatal", "error": str(exc)})
                            break
                        results.put({"idx": idx, "kind": "remote", "error": str(exc)})
                        continue
                    except Exception as exc:   # 예상 밖 오류도 한 장 때문에 멈추지 않게
                        results.put({"idx": idx, "kind": "unexpected", "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    eng = (result.get("engine") if isinstance(result, dict) else None) or REMOTE_ENGINE
                    results.put({"idx": idx, "kind": "ok", "engine": eng, "result": result})
            finally:
                finish_worker(False)

        def parallel_local_gate():
            """병렬 모드의 Pi 로컬 워커용 양보 규칙. True = 로컬 계속, False = 이번 스캔은 로컬 양보(원격은 계속)."""
            if force_local:
                return True
            if not settings.get("local_yield_transcode", True):
                return True
            if not _transcode_running():
                return True
            wait = max(0.0, float(settings.get("local_transcode_wait_seconds") or 0.0))
            poll = max(0.05, float(settings.get("local_transcode_poll_seconds") or LOCAL_TRANSCODE_POLL_SECONDS))
            log("[i] 동영상 변환이 실행 중이라 Pi 로컬 CPU 얼굴 인식만 잠시 기다립니다 (PC GPU 는 계속).")
            deadline = time.monotonic() + wait
            while True:
                if stop_new.is_set() or local_stop.is_set():
                    return False
                if should_stop_now():
                    held_seen.set()
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(poll, remaining))
                if not _transcode_running():
                    log("[i] 동영상 변환이 끝나 Pi 로컬 CPU 얼굴 인식을 이어서 시작합니다.")
                    return True
            local_yielded[0] = True
            local_stop.set()
            log("[i] 동영상 변환이 계속되고 있어 Pi 로컬 CPU 얼굴 인식만 이번 스캔에서 양보합니다. (PC GPU 는 계속)")
            return False

        def local_worker():
            try:
                while True:
                    if stop_new.is_set() or local_stop.is_set():
                        break
                    if should_stop_now():
                        held_seen.set()
                        break
                    if not parallel_local_gate():
                        break
                    idx = take_work(True)
                    if idx is None:
                        break
                    if stop_new.is_set():
                        requeue_front(idx)
                        break
                    if should_stop_now():
                        held_seen.set()
                        requeue_front(idx)
                        break
                    r = rows[idx]
                    src = sources[idx]
                    if src is None:
                        results.put({"idx": idx, "kind": "no_source"})
                        continue
                    try:
                        jpeg = prepare_one(idx, src, r)
                    except Exception as exc:
                        results.put({"idx": idx, "kind": "image",
                                     "error": f"이미지를 읽지 못했습니다 — {type(exc).__name__}: {exc}"})
                        continue
                    if local_stop.is_set() or stop_new.is_set():
                        requeue_front(idx)
                        break
                    try:
                        result = detect_local_safe(jpeg)
                    except FaceRemoteError as exc:
                        if exc.fatal:
                            local_stop.set()
                            requeue_front(idx)
                            results.put({"idx": idx, "kind": "local_fatal", "error": str(exc)})
                            break
                        results.put({"idx": idx, "kind": "local", "error": str(exc)})
                        continue
                    except Exception as exc:   # 예상 밖 오류도 한 장 때문에 멈추지 않게
                        results.put({"idx": idx, "kind": "unexpected", "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    results.put({"idx": idx, "kind": "ok", "engine": LOCAL_ENGINE, "result": result})
                    sleep_s = float(settings.get("local_sleep_seconds") or 0.0)
                    if sleep_s > 0:
                        time.sleep(sleep_s)   # Pi 보호: 한 장 처리 뒤 쉬어 줌
            finally:
                finish_worker(True)

        def update_parallel_engine():
            if engine_mode == LOCAL_ENGINE:
                stats["engine"] = LOCAL_ENGINE
            elif local_stop.is_set() and not remote_stop.is_set():
                stats["engine"] = REMOTE_ENGINE
            elif remote_stop.is_set() and not local_stop.is_set():
                stats["engine"] = LOCAL_ENGINE
            else:
                stats["engine"] = PARALLEL_ENGINE

        def record_result(outcome):
            nonlocal streak, done_count
            idx = outcome.get("idx")
            r = rows[idx] if isinstance(idx, int) and 0 <= idx < len(rows) else None
            kind = outcome.get("kind")
            if kind == "ok":
                eng = outcome.get("engine") or REMOTE_ENGINE
                key = "local" if eng == LOCAL_ENGINE else "remote"
                stats["workers"][key] = int(stats["workers"].get(key) or 0) + 1
                apply_success(r, outcome.get("result"), eng)
                done_count += 1
                if done_count % 20 == 0:
                    el = time.time() - t0
                    log(f"[*] {done_count}/{len(rows)} ({_engine_label(stats['engine'] or engine_mode)}, {el / done_count:.1f}초/장): "
                        f"얼굴 {stats['faces']}, 자동 일치 {stats['matched']}, 실패 {stats['failed']}, 매체 없음 {stats['no_source']}")
                return
            if kind == "no_source":
                stats["no_source"] += 1
                done_count += 1
                return
            if kind == "remote_fatal":
                # 원격 워커가 사진을 큐 앞으로 되돌렸습니다 — Pi 로컬 워커가 이어서 처리합니다
                switch_to_local(str(outcome.get("error") or ""))
                return
            if kind == "local_fatal":
                # Pi 로컬 엔진만 멈춥니다. 원격이 살아 있으면 원격으로 계속 처리합니다
                log(f"[!] Pi 로컬 CPU 얼굴 엔진을 쓸 수 없어 이번 스캔에서 제외합니다: {outcome.get('error')}")
                local_stop.set()
                if remote_stop.is_set() or not remote_alive():
                    stats["stopped"] = True
                    stop_new.set()
                return
            stats["failed"] += 1
            streak += 1
            if r is not None:
                src = sources[idx]
                src_name = src.name if src is not None else r["id"]
                log(f"[!] {r['id']} ({src_name}): {outcome.get('error')}")
            else:
                log(f"[!] {outcome.get('error')}")
            done_count += 1
            if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                stats["stopped"] = True
                stop_new.set()

        remote_threads = [threading.Thread(target=remote_worker, name=f"face-remote-{i}", daemon=True)
                          for i in range(max(1, int(remote_workers)))]
        local_thread = threading.Thread(target=local_worker, name="face-local", daemon=True)
        with work_cond:
            active[0] = len(remote_threads) + 1
            remote_active[0] = len(remote_threads)
        try:
            for t in remote_threads:
                t.start()
            local_thread.start()
            while True:
                if not stop_new.is_set() and should_stop_now():
                    held_seen.set()
                    stop_new.set()
                    with work_cond:
                        work_cond.notify_all()
                try:
                    outcome = results.get(timeout=0.1)
                except queue.Empty:
                    if alive_count() <= 0 and results.empty():
                        break
                    continue
                record_result(outcome)
                update_parallel_engine()
                if stats.get("stopped"):
                    stop_new.set()
                notify(done_count)
        finally:
            stop_new.set()
            with work_cond:
                work_cond.notify_all()
            for t in remote_threads:
                t.join(timeout=SCAN_DETECT_TIMEOUT + 5)
            local_thread.join(timeout=SCAN_DETECT_TIMEOUT + 5)

        if held_seen.is_set():
            stats["held"] = True
        with work_cond:
            remaining_work = len(work_items)
        if remaining_work > 0 and not stats.get("held") and not stats.get("stopped"):
            if local_yielded[0]:
                stats["yielded"] = True   # 원격도 없고 Pi 가 동영상 변환 중이라 양보 — 다음에 이어서
            else:
                stats["stopped"] = True
        update_parallel_engine()

    mode = scan_concurrency(concurrency)
    parallel_ok = bool(not force_engine_local and local_ok
                       and settings.get("parallel_local_with_remote", True))
    if engine_mode == LOCAL_ENGINE:
        mode = 1   # 로컬 CPU 폴백은 항상 단일 작업(Pi 보호)
    if engine_mode == LOCAL_ENGINE:
        log(f"[*] {len(rows)}장에서 얼굴을 검출합니다 (Pi CPU 폴백 · {LOCAL_MODEL_NAME}, 동시 1)")
        if local_yield_gate():
            run_serial(0)
        else:
            stats["engine"] = LOCAL_ENGINE
    elif parallel_ok:
        log(f"[*] {len(rows)}장에서 얼굴을 검출합니다 ({ai_cfg.get('base_url') or '?'} + Pi CPU 병렬, PC 동시 {mode} + Pi 1)")
        run_parallel(mode)
    elif mode <= 1:
        # 예전과 같은 직렬 경로 (concurrency=1)
        log(f"[*] {len(rows)}장에서 얼굴을 검출합니다 ({ai_cfg.get('base_url') or '?'})")
        run_serial(0)
    else:
        # 병렬 경로: 창(mode)만큼 미리 제출해 다음 사진 준비·검출을 겹칩니다. 결과 처리는 제출 순서대로 메인 스레드에서.
        log(f"[*] {len(rows)}장에서 얼굴을 검출합니다 ({ai_cfg.get('base_url') or '?'}, 동시 {mode})")
        fallback_at = None
        with ThreadPoolExecutor(max_workers=mode, thread_name_prefix="face-scan") as pool:
            pending = deque()   # (n, row, src, future|None) — future 가 None 이면 원본 없음
            next_pos = 0
            stop = False
            while True:
                while not stop and len(pending) < mode and next_pos < len(rows):
                    if should_stop and should_stop():
                        stats["held"] = True
                        next_pos = len(rows)
                        break
                    next_pos += 1
                    r = rows[next_pos - 1]
                    src = pix._find_source(conn, roots, r["id"])
                    if src is None:
                        pending.append((next_pos, r, None, None))
                        continue
                    fut = pool.submit(_detect_one, r["id"], src, int(r["rotation"] or 0), int(max_side),
                                      base_url, token, detect)
                    pending.append((next_pos, r, src, fut))
                if not pending:
                    break
                n, r, src, fut = pending.popleft()
                try:
                    if fut is None:
                        stats["no_source"] += 1
                        continue
                    outcome = fut.result()
                    if "error" in outcome:
                        kind = outcome["kind"]
                        if kind == "fatal":
                            if switch_to_local(outcome["error"]):
                                # 남은 원격 대기 결과는 버리고, 실패한 사진(n)부터 로컬 CPU로 이어 갑니다
                                for _, _, _, f in pending:
                                    if f is not None:
                                        f.cancel()
                                pending.clear()
                                stop = True
                                fallback_at = n - 1
                                break
                            log(f"[!] 중단: {outcome['error']}")
                            stats["stopped"] = True
                            stop = True
                            break
                        stats["failed"] += 1
                        streak += 1
                        log(f"[!] {r['id']} ({src.name}): {outcome['error']}")
                        if streak >= photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES:
                            stats["stopped"] = True
                            stop = True
                            break
                        continue
                    stats["engine"] = outcome.get("engine") or REMOTE_ENGINE
                    apply_success(r, outcome["result"], stats["engine"])
                    if n % 20 == 0:
                        el = time.time() - t0
                        log(f"[*] {n}/{len(rows)} ({_engine_label(stats['engine'])}, {el / n:.1f}초/장): "
                            f"얼굴 {stats['faces']}, 자동 일치 {stats['matched']}, 실패 {stats['failed']}, "
                            f"매체 없음 {stats['no_source']}")
                finally:
                    notify(n)
            if stop and fallback_at is None:
                # 새 작업 제출 중단: 아직 시작하지 않은 대기는 취소하고 이미 도는 것만 마저 정리합니다
                for _, _, _, f in pending:
                    if f is not None:
                        f.cancel()
                pending.clear()
        if fallback_at is not None:
            engine_mode = LOCAL_ENGINE
            stats["engine"] = LOCAL_ENGINE
            if local_yield_gate():
                run_serial(fallback_at)
    _save_scan_state(state)
    eng_label = _engine_label(stats["engine"] or engine_mode)
    wr = int(stats["workers"].get("remote") or 0)
    wl = int(stats["workers"].get("local") or 0)
    worker_note = f" · PC GPU {wr}장 · Pi CPU {wl}장" if (wr or wl) else ""
    log(f"[+] 얼굴 검출 끝 ({eng_label} · {time.time() - t0:.0f}초): 사진 {stats['scanned']}장, 얼굴 {stats['faces']}개, "
        f"자동 일치 {stats['matched']}, 실패 {stats['failed']}, 매체 없음 {stats['no_source']}{worker_note}"
        + (" · 동영상 변환 중이라 양보" if stats.get("yielded") else ""))
    return stats


def rescan_photo(conn, pcfg, ai_cfg, photo_id, max_side=FACE_MAX_SIDE,
                 auto_match_threshold=AUTO_MATCH_THRESHOLD, detect_fn=None, log=print,
                 timeout=FACE_RESCAN_TIMEOUT, local_only=False, force_local=False,
                 run_cluster=True):
    """한 사진만 지금 얼굴 검출해 photo_faces 를 갱신합니다 (대시보드 '👥 인물 다시 분석').

    - 원격(llm-dashboard) 우선. 원격이 fatal 로 실패하면 로컬 폴백이 가능할 때 Pi CPU buffalo_l 로 다시 분석합니다.
    - 기존 source='auto' 얼굴은 새 결과로 바뀝니다. source='manual'(사람이 이름 붙인 얼굴)과
      ignored=1(얼굴 아님으로 무시)은 store_detected_faces 가 그대로 보존합니다.
    - run_cluster=True(기본) 이면 검출 뒤 이름 없는 얼굴을 cluster_unassigned_faces 로 다시 묶습니다.
      미분류 얼굴 전체를 다시 묶는 무거운 작업(수만 개면 몇 분)이라, 대시보드 API 처럼 바로 응답해야
      하는 곳은 run_cluster=False 로 넘기고 묶기는 배경 스레드(faces._schedule_background_cluster)에
      맡깁니다. 이때 돌려주는 "cluster" 는 None 입니다.
    - 원본 파일은 바꾸지 않습니다.
    돌려줌: {"scanned": 1, "faces": 저장된 얼굴 수, "matched": 자동 일치 수, "auto_removed": ... ,
             "cluster": cluster_unassigned_faces 결과 또는 None(run_cluster=False), "engine": "remote"|"local_cpu"}
    """
    detect = detect_fn or detect_faces_remote
    settings = load_face_settings()
    force_local = bool(force_local)
    local_only = bool(local_only)
    row = conn.execute(
        """SELECT p.id, p.sha256, COALESCE(p.media_type, 'image') AS media_type,
                  COALESCE((SELECT fl.rotation FROM photo_flags fl WHERE fl.sha256 = p.sha256), 0) AS rotation
           FROM photos p WHERE p.id = ?""", (photo_id,)).fetchone()
    if row is None:
        raise LookupError("사진을 찾을 수 없습니다")
    if row["media_type"] != "image":
        raise ValueError("동영상은 얼굴 스캔 대상이 아닙니다")
    if photo_has_no_label_tag(conn, row["sha256"]):
        raise ValueError(f"'{NO_LABEL_TAG}' 태그가 붙은 사진은 얼굴 라벨링 대상이 아닙니다. 태그를 빼고 다시 시도해 주세요")
    roots = pix._connected_roots(pcfg)
    src = pix._find_source(conn, roots, photo_id)
    if src is None:
        raise FileNotFoundError("원본이 있는 매체가 연결되어 있지 않습니다")
    try:
        jpeg = photo_ai.prepare_image(src, int(max_side), int(row["rotation"] or 0))
    except Exception as exc:
        raise ValueError(f"이미지를 읽지 못했습니다: {type(exc).__name__}: {exc}")
    engine = REMOTE_ENGINE
    if force_local or local_only:
        if not local_engine_installed():
            raise FaceRemoteError(_local_unavailable_message(settings), fatal=True)
        result = detect_faces_local(jpeg, min_score=FACE_MIN_SCORE, settings=settings, require_enabled=False)
        engine = LOCAL_ENGINE
    else:
        try:
            result = detect(jpeg, ai_cfg.get("base_url") or "", timeout=timeout, token=ai_cfg.get("token") or None)
            if isinstance(result, dict) and result.get("engine"):
                engine = result.get("engine")
        except FaceRemoteError as exc:
            if exc.fatal and local_engine_available(settings):
                log(f"[i] llm-dashboard 얼굴 엔진 연결 실패 ({exc}) — Pi 로컬 CPU({LOCAL_MODEL_NAME}) 폴백으로 다시 분석합니다")
                result = detect_faces_local(jpeg, min_score=FACE_MIN_SCORE, settings=settings)
                engine = LOCAL_ENGINE
            else:
                raise
    faces = (result or {}).get("faces") or []
    res = store_detected_faces(conn, row["sha256"], faces, auto_match_threshold=auto_match_threshold,
                               rotation=int(row["rotation"] or 0))
    _record_face_scan_history(conn, row["sha256"], res.get("stored"), res.get("matched"), engine)
    # 얼굴이 없다고 기록해 둔 상태(zero_face)도 새 결과에 맞춥니다
    state = _load_scan_state()
    zero_face = state.setdefault("zero_face", {})
    if faces:
        zero_face.pop(row["sha256"], None)
    else:
        zero_face[row["sha256"]] = pix.now_iso()
    _save_scan_state(state)
    cluster = None
    if run_cluster:
        try:
            cluster = cluster_unassigned_faces(conn)
        except Exception:
            cluster = None
    log(f"[*] 사진 #{photo_id} 얼굴 다시 분석 ({_engine_label(engine)}): {res['stored']}개 (자동 일치 {res['matched']})")
    return {"scanned": 1, "faces": res["stored"], "matched": res["matched"],
            "auto_removed": res["auto_removed"], "cluster": cluster, "engine": engine}


def cmd_status(conn, as_json=False):
    st = face_stats(conn)
    if as_json:
        print(json.dumps(st, ensure_ascii=False))
        return st
    print(f"얼굴 {st['face_count']:,}개 · 분류됨 {st['labeled_count']:,}개 · 미분류 {st['unassigned_count']:,}개 "
          f"(그룹 {st['cluster_count']:,}개) · 등록 인물 {st['people_count']:,}명")
    try:
        local = local_engine_status()
    except Exception:
        local = {"installed": False, "available": False, "enabled": False, "missing": list(LOCAL_REQUIRED_PACKAGES),
                 "model_cached": False}
    if local.get("available"):
        model_note = "모델 캐시됨" if local.get("model_cached") else "모델은 첫 실행 때 내려받음"
        print(f"로컬 CPU 폴백({LOCAL_MODEL_NAME}): 설치됨 · 사용 가능 · {model_note}")
    elif local.get("installed"):
        print(f"로컬 CPU 폴백({LOCAL_MODEL_NAME}): 설치됨 · 꺼짐 "
              f"(photo_faces.local_fallback=false 또는 {LOCAL_FALLBACK_ENV}=0)")
    else:
        missing = ", ".join(local.get("missing") or []) or "insightface, onnxruntime"
        print(f"로컬 CPU 폴백({LOCAL_MODEL_NAME}): 미설치 ({missing}) — {LOCAL_INSTALL_HINT}")
    for row in conn.execute(
            """SELECT pe.id, pe.name, COUNT(pf.id) AS faces, COUNT(DISTINCT pf.sha256) AS photos
               FROM people pe LEFT JOIN photo_faces pf ON pf.person_id = pe.id AND COALESCE(pf.ignored, 0) = 0
               GROUP BY pe.id ORDER BY faces DESC, pe.name"""):
        print(f"  #{row[0]} {row[1]}: 얼굴 {row[2]}개 · 사진 {row[3]}장")
    return st


def cmd_cluster(conn, threshold=CLUSTER_THRESHOLD):
    res = cluster_unassigned_faces(conn, threshold)
    print(f"미분류 얼굴 {res['clustered']}개를 {res['cluster_count']}개 그룹으로 묶었습니다 "
          f"(1개짜리 그룹 {res['singleton_count']}개)")
    return res


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_st = sub.add_parser("status", help="얼굴·인물 현황")
    p_st.add_argument("--json", action="store_true")
    p_sc = sub.add_parser("scan", help="아직 얼굴을 저장하지 않은 사진을 얼굴 검출해 저장")
    p_sc.add_argument("--limit", type=int, default=0)
    p_sc.add_argument("--only-people", action="store_true", help="AI 분석·태그상 사람이 찍힌 사진만")
    p_sc.add_argument("--redo", action="store_true", help="얼굴 없는 사진 기록도 무시하고 다시 검출")
    p_sc.add_argument("--max-side", type=int, default=FACE_MAX_SIDE)
    p_sc.add_argument("--concurrency", type=int, default=None,
                      help=f"동시에 준비·검출할 사진 수 (기본 {DEFAULT_SCAN_CONCURRENCY}, 1 이면 한 장씩)")
    p_sc.add_argument("--local", action="store_true",
                      help="이번 스캔은 PC 원격 없이 라즈베리파이 로컬 CPU(buffalo_l)로만 (동영상 변환 중이면 양보)")
    p_sc.add_argument("--force-local", action="store_true",
                      help="로컬 CPU로 강제 실행 (동영상 변환 중이어도 양보하지 않음)")
    p_cl = sub.add_parser("cluster", help="이름 없는 얼굴을 비슷한 끼리 묶기")
    p_cl.add_argument("--threshold", type=float, default=CLUSTER_THRESHOLD)
    args = parser.parse_args(argv)

    pcfg = pix.load_config()
    conn = pix.connect(pcfg["db_path"])
    conn.execute("PRAGMA busy_timeout = 60000")
    try:
        if args.cmd == "status":
            cmd_status(conn, as_json=args.json)
        elif args.cmd == "cluster":
            cmd_cluster(conn, args.threshold)
        elif args.cmd == "scan":
            if disk_detach.active():
                print("[i] 디스크 분리 준비 중이라 얼굴 스캔을 건너뜁니다")
                return 0
            ai_cfg = photo_ai.load_ai_config()
            scan_faces(conn, pcfg, ai_cfg, limit=args.limit, only_people=args.only_people,
                       redo=args.redo, max_side=args.max_side, concurrency=args.concurrency,
                       local_only=args.local, force_local=args.force_local)
    except FaceRemoteError as exc:
        print(f"[!] {exc}")
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
