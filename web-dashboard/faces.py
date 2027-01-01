# -*- coding: utf-8 -*-
"""대시보드 👥 인물 라벨링(얼굴) API — 관리자 전용.

- 사진 속 얼굴(photo_faces)과 이름 붙인 사람(people)을 관리합니다.
- 모든 /api/faces/* 요청은 관리자(is_admin)만 쓸 수 있습니다 (비관리자·익명은 403 admin_required).
  민감 사진(photo_flags.sensitive=1)은 자동 얼굴 스캔에서 제외하고, 숨김 사진(hidden=1)은 포함합니다.
- 얼굴 크롭은 원본 사진(photo_files → 연결된 매체)에서 Pillow 로 잘라 160×160 JPEG 로 돌려줍니다.
  얼굴 검출 때 쓴 사진 방향(EXIF 회전 + 대시보드 보기 회전)과 같은 방향으로 잘라 bbox 를 맞춥니다.
  `?size=480` 처럼 더 큰 크롭을 요청할 수 있습니다 (64~800px 로 제한).
- GET /api/faces/group?cluster_id=… | person_id=… 은 얼굴 확대·원본 보기 모달이 쓰는 그룹·사람의
  얼굴 전체 목록(bbox·사진 번호·촬영일·파일·검출 점수·사진 방향 크기)을 돌려줍니다.
- 클러스터링·임베딩 계산은 tools/photo_faces.py 의 순수 파이썬 구현을 그대로 씁니다.
- Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 /internal/faces/auto-scan(로컬 전용)을 불러
  Face 가 스스로 출근합니다 (auto_trigger_face_scan · 쿨다운 60초 · DASHBOARD_FACE_AUTO_SCAN=0 이면 꺼짐).
"""

import io
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime

from flask import Blueprint, Response, current_app, jsonify, request, send_file

import photo_ai
import photo_faces as pf
import photos as photos_api
import staff_hold
import disk_detach   # 💾 디스크 안전 분리 — drain 중에는 얼굴 스캔을 시작하지 않음
import photo_index as pix
import swr_cache

# ⚠️ ImageFile.LOAD_TRUNCATED_IMAGES 전역 설정은 건드리지 않습니다 (기본 False 유지 — 손상 감지 보존).

bp = Blueprint("faces", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
REMOTE_STATUS_TIMEOUT = 1.5     # PC 가 잠들어 있으면 빨리 포기 (대시보드가 멈추지 않게)
RESCAN_TIMEOUT_SECONDS = 45     # 단일 사진 '인물 다시 분석' LLM 응답 제한(초)
RESCAN_DB_BUSY_TIMEOUT_MS = 5000  # 단일 재스캔은 DB 잠김을 길게 기다리지 않고 503 db_busy 로 빠르게 응답
FACE_CROP_SIZE = 160            # 얼굴 미리보기 한 변(px)
FACE_CROP_MIN_SIZE = 64         # ?size= 로 요청할 수 있는 최소·최대 크기
FACE_CROP_MAX_SIZE = 800
FACE_CROP_PREVIEW_SIZE = 480    # 얼굴 확대 모달의 기본 크롭 크기
FACE_CROP_PADDING = 0.25        # bbox 둘레에 25% 여유
FACE_CROP_QUALITY = 84
FACES_GROUP_DEFAULT_LIMIT = 200
FACES_GROUP_MAX_LIMIT = 500
CLUSTERS_MAX_LIMIT = 200
CLUSTERS_SAMPLE_COUNT = 4
CROP_CACHE_DIR = pix.THUMB_DIR.parent / "face_crops"
SCAN_DEFAULT_LIMIT = 50         # 대시보드 🔍 얼굴 스캔 기본 사진 수 (0 = 전체)
SCAN_MAX_LIMIT = 50000

# ---- /api/faces/people · /api/faces/status 캐시 (TTL + stale-while-revalidate) ----
# 이름 붙인 사람 목록(2.1MB JSON, 646명이면 5~29초)과 상태 숫자(175k개 COUNT(*) 4번, 5~9초)는
# 무거워서 잠깐 재사용합니다. 캐시가 있으면 TTL 이 지나도 그 값을 바로 돌려주고 백그라운드
# 스레드 하나로 새 값을 계산해 바꿔 끼웁니다. 얼굴 변경 API(지정·병합·제외·무시 등)는
# _invalidate() 로 캐시를 바로 비워, 다음 요청이 새 값을 동기 계산으로 돌려줍니다 (바로 반영).
FACE_PEOPLE_TTL = 60            # 초
FACE_STATUS_TTL = 30            # 초
_face_people_cache = {}         # db_path -> (만료 시각, 사람 목록 JSON 문자열)
_face_people_lock = threading.Lock()
_face_people_inflight = {}
_face_people_failed = {}
_face_stats_cache = {}          # db_path -> (만료 시각, face_stats 숫자)
_face_stats_lock = threading.Lock()
_face_stats_inflight = {}
_face_stats_failed = {}

# Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 Face 가 스스로 출근합니다.
# - DASHBOARD_FACE_AUTO_SCAN=0 으로 끌 수 있고, TESTING·단위 테스트 실행 중에는 스레드를 띄우지 않습니다.
# - 자동 출근 사이의 쿨다운(기본 60초)은 실패·건너뜀 뒤 잠깐 쉬는 용도입니다.
#   연속 처리(기본 켬)로 한 묶음이 잘 끝나면 쿨다운을 풀고 바로 다음 묶음으로 이어 갑니다.
AUTO_SCAN_ENV = "DASHBOARD_FACE_AUTO_SCAN"
AUTO_SCAN_COOLDOWN_ENV = "DASHBOARD_FACE_AUTO_SCAN_COOLDOWN"
AUTO_SCAN_COOLDOWN_SECONDS = 60
AUTO_SCAN_CONTINUOUS_ENV = "DASHBOARD_FACE_AUTO_CONTINUOUS"   # 0 이면 자동 스캔 한 묶음 뒤 쿨다운만큼 쉼
# 연속 처리 중에는 무거운 자동 묶기(순수 파이썬, 미분류 얼굴 수천 개면 10분 이상)를 묶음마다 하지 않고
# 배경 스레드에서 이 간격마다 한 번만 합니다 (대기 사진을 다 처리하면 바로 한 번).
AUTO_CLUSTER_INTERVAL_SECONDS = 600
_cluster_lock = threading.Lock()
_cluster_state = {"running": False, "last_at": 0.0, "thread": None}
AUTO_SCAN_SOURCE = "pixel"
INTERNAL_AUTO_SCAN_PATH = "/internal/faces/auto-scan"
_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP")
_INTERNAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 배경 얼굴 스캔의 진행 상태 (GET /api/faces/status 의 scan 필드로 나갑니다)
_SCAN_LOCK = threading.Lock()
_scan_thread = None
_AUTO_LOCK = threading.Lock()
_auto_scan_state = {"last_attempt_at": 0.0, "last_started_at": 0.0, "last_reason": None, "last_message": ""}


def _default_scan_state():
    return {
        "running": False, "done": 0, "total": 0, "faces_found": 0, "matched": 0,
        "errors": 0, "last_error": None, "started_at": None, "finished_at": None,
        "last_message": "", "limit": SCAN_DEFAULT_LIMIT, "only_people": True,
        "redo": False, "stopped": False, "engine": None,
        "workers": {"remote": 0, "local": 0},   # 병렬 모드 워커별 처리 건수 (PC GPU · Pi CPU)
    }


_scan_state = _default_scan_state()


def _scan_snapshot_locked():
    return dict(_scan_state)


def get_scan_state():
    """지금 얼굴 스캔 상태의 복사본."""
    with _SCAN_LOCK:
        return _scan_snapshot_locked()


def get_face_scan_state():
    """사무실 직원 Face 가 읽는 가벼운 스캔 상태 스냅샷 (스레드 안전한 복사본).

    돌려주는 필드: running, done, total, faces_found, matched, errors, last_error,
    started_at, finished_at, last_message, stopped (그 밖의 limit·only_people·redo 포함).
    """
    return get_scan_state()


def _scan_update(**changes):
    with _SCAN_LOCK:
        _scan_state.update(changes)


def _reset_scan_state():
    """테스트용: 스캔 상태를 처음으로 되돌립니다 (진행 중이 아닐 때만)."""
    global _scan_thread
    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return False
        _scan_state.clear()
        _scan_state.update(_default_scan_state())
        _scan_thread = None
        return True


def reset_auto_scan_state():
    """테스트용: 자동 출근 쿨다운·마지막 결과 기록을 처음으로 되돌립니다."""
    with _AUTO_LOCK:
        _auto_scan_state.update({"last_attempt_at": 0.0, "last_started_at": 0.0,
                                 "last_reason": None, "last_message": ""})
    with _cluster_lock:
        thread = _cluster_state.get("thread")
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=5)
    with _cluster_lock:
        _cluster_state.update({"running": False, "last_at": 0.0, "thread": None})


def _on_scan_progress(info):
    """tools/photo_faces.py scan_faces 가 사진마다 부르는 진행 콜백."""
    info = info if isinstance(info, dict) else {}
    done = int(info.get("done") or 0)
    total = int(info.get("total") or 0)
    faces = int(info.get("faces") or 0)
    if total > 0:
        msg = f"스캔 중 · {done}/{total}장 · 얼굴 {faces}개 발견"
    elif done > 0:
        msg = f"스캔 중 · {done}장 · 얼굴 {faces}개 발견"
    else:
        msg = "스캔 중…"
    workers = info.get("workers")
    extra = {}
    if info.get("engine"):
        extra["engine"] = info.get("engine")
    if isinstance(workers, dict):
        extra["workers"] = {"remote": int(workers.get("remote") or 0),
                            "local": int(workers.get("local") or 0)}
    _scan_update(done=done, total=total, faces_found=faces,
                 matched=int(info.get("matched") or 0),
                 errors=int(info.get("failed") or 0),
                 stopped=bool(info.get("stopped")), last_message=msg, **extra)


def _scan_log(msg):
    """scan_faces 의 log 출력을 받아 마지막 오류·메시지를 상태에 남깁니다."""
    text = str(msg or "")
    if text.startswith("[!]"):
        _scan_update(last_error=text[3:].strip() or text, last_message=text)
    elif text.startswith("[+]"):
        _scan_update(last_message=text)


def _execute_scan(limit, only_people, redo, progress, log):
    """배경 스레드에서 실제 얼굴 스캔을 실행합니다 (테스트에서는 이 함수를 바꿔 끼웁니다).

    시작할 때의 엔진(_scan_state["engine"])이 Pi 로컬 CPU(local_cpu)면 이번 스캔은 원격(PC)을 시도하지 않고
    local_only 로 실행합니다 — PC 가 꺼져/절전 중일 때 깨우거나 타임아웃을 기다리지 않고 바로 로컬에서 끝까지 돕니다.
    """
    with _SCAN_LOCK:
        initial_engine = _scan_state.get("engine")
    local_only = initial_engine == pf.LOCAL_ENGINE
    conn, cfg = _db()
    if conn is None:
        raise RuntimeError("photo index DB가 없습니다")
    try:
        try:
            conn.execute("PRAGMA busy_timeout = 60000")
        except sqlite3.Error:
            pass
        ai_cfg = photo_ai.load_ai_config()
        return pf.scan_faces(conn, cfg, ai_cfg, limit=limit, only_people=only_people, redo=redo,
                             log=log, progress=progress,
                             should_stop=lambda: staff_hold.held("face") or disk_detach.active(),
                             local_only=local_only)
    finally:
        conn.close()


def _auto_cluster_after_scan(faces_found):
    """얼굴 스캔이 끝난 뒤 이름 없는 얼굴을 비슷한 끼리 자동으로 묶습니다.

    새 얼굴이 발견됐거나(faces_found > 0) cluster_id 가 비어 있는 미분류 얼굴이 있을 때만
    pf.cluster_unassigned_faces(conn) 를 부르고 그 결과를 돌려줍니다.
    """
    conn, _ = _db()
    if conn is None:
        return None
    try:
        try:
            conn.execute("PRAGMA busy_timeout = 60000")
        except sqlite3.Error:
            pass
        if int(faces_found or 0) <= 0:
            row = conn.execute(
                "SELECT 1 FROM photo_faces WHERE person_id IS NULL AND cluster_id IS NULL "
                "AND COALESCE(ignored, 0) = 0 "
                f"AND {pf.no_label_sql('photo_faces')} LIMIT 1"
            ).fetchone()
            if row is None:
                return None
        return pf.cluster_unassigned_faces(conn)
    finally:
        conn.close()


def _schedule_background_cluster(faces_found, force=False, outcome=None):
    """자동 묶기를 배경 스레드로 돌립니다 (스캔은 기다리지 않고 다음 묶음으로). 상태 문구 꼬리를 돌려줍니다.

    outcome(dict)을 넘기면 이번 호출이 실제로 배경 작업을 시작했는지 돌려 넣습니다:
    {"scheduled": bool, "reason": "started"|"running"|"cooldown"}.
    """
    def _mark(scheduled, reason):
        if outcome is not None:
            outcome["scheduled"] = bool(scheduled)
            outcome["reason"] = reason

    now = time.time()
    with _cluster_lock:
        if _cluster_state["running"]:
            _mark(False, "running")
            return " · 그룹 묶기는 배경에서 진행 중"
        last = float(_cluster_state.get("last_at") or 0.0)
        if not force and last and now - last < AUTO_CLUSTER_INTERVAL_SECONDS:
            _mark(False, "cooldown")
            return " · 그룹 묶기는 나중에 한꺼번에"
        _cluster_state["running"] = True

    def run():
        try:
            _auto_cluster_after_scan(faces_found)
        except Exception:
            pass
        finally:
            with _cluster_lock:
                _cluster_state["running"] = False
                _cluster_state["last_at"] = time.time()
            _invalidate()

    worker = threading.Thread(target=run, name="face-cluster", daemon=True)
    with _cluster_lock:
        _cluster_state["thread"] = worker
    worker.start()
    _mark(True, "started")
    return " · 그룹 묶기는 배경에서 진행 중"


def auto_scan_continuous():
    """자동 출근으로 시작한 스캔이 정상으로 끝나면 쉬지 않고 바로 다음 묶음을 이어 갈지 (기본 켬)."""
    raw = str(os.environ.get(AUTO_SCAN_CONTINUOUS_ENV, "") or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _continue_auto_scan():
    """사무실 자동 출근 워처에 지금 바로 한 번 더 점검하라고 알립니다 (쿨다운은 워커가 이미 풀어 둠)."""
    try:
        import office   # office 는 faces 를 import 하므로 함수 안에서 가져옴
        office.request_auto_dispatch_tick()
    except Exception:
        pass


def _scan_worker(limit, only_people, redo, auto=False):
    chain = False
    try:
        res = _execute_scan(limit=limit, only_people=only_people, redo=redo,
                            progress=_on_scan_progress, log=_scan_log)
        res = res if isinstance(res, dict) else {}
        scanned = int(res.get("scanned") or 0)
        faces = int(res.get("faces") or 0)
        matched = int(res.get("matched") or 0)
        failed = int(res.get("failed") or 0)
        stopped = bool(res.get("stopped"))
        yielded = bool(res.get("yielded"))
        with _SCAN_LOCK:
            last_error = _scan_state.get("last_error")
            total = int(_scan_state.get("total") or 0)
        total = total or scanned
        if res.get("held"):   # 사무실에서 일시 정지·퇴근: 오류가 아니고, 다음 묶음으로 이어 가지도 않습니다
            _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                         faces_found=faces, matched=matched, errors=failed, stopped=False,
                         last_error=None, last_message=f"쉬는 중 · {scanned}장까지 스캔함")
        elif yielded and not stopped:   # 동영상 변환 중 — 로컬 CPU 스캔을 양보 (오류 아님, 쿨다운 뒤 다시)
            _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                         faces_found=faces, matched=matched, errors=failed, stopped=False,
                         last_error=None,
                         last_message="동영상 변환 중이라 로컬 CPU 얼굴 인식을 잠시 양보했습니다.")
        elif stopped:
            err = last_error or "스캔이 중간에 멈췄습니다."
            message = f"중단됨 · {err}"
            _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                         faces_found=faces, matched=matched, errors=failed, stopped=True,
                         last_error=err, last_message=message)
        else:
            if auto and auto_scan_continuous():
                # 연속 처리: 묶기는 배경에서 가끔만, 대기분을 다 끝냈으면(묶음을 다 못 채움) 바로 한 번
                cluster_note = _schedule_background_cluster(faces, force=(limit <= 0 or scanned < limit))
            else:
                cluster_res = None
                try:
                    cluster_res = _auto_cluster_after_scan(faces)
                except Exception:
                    cluster_res = None   # 자동 묶기 실패는 스캔 결과를 망치지 않습니다
                clusters = int((cluster_res or {}).get("cluster_count") or 0)
                cluster_note = f" · {clusters}개 그룹으로 묶음" if clusters > 0 else ""
            if scanned == 0 and failed == 0:
                if only_people:
                    message = "새로 스캔할 사진이 없습니다. '인물 사진 우선'을 끄고 다시 시도해 보세요."
                else:
                    message = "새로 스캔할 사진이 없습니다. (이미 얼굴을 스캔한 사진이거나 민감 사진뿐이에요)"
                message += cluster_note
                _scan_update(running=False, finished_at=pix.now_iso(), done=0, total=total,
                             faces_found=0, matched=0, errors=0, stopped=False,
                             last_error=None, last_message=message)
            else:
                message = f"완료 · {scanned}장 중 얼굴 {faces}개 발견"
                if matched:
                    message += f" (자동 일치 {matched}개)"
                with _SCAN_LOCK:
                    scan_engine = _scan_state.get("engine")
                    scan_workers = dict(_scan_state.get("workers") or {})
                if scan_engine == pf.PARALLEL_ENGINE:
                    message += " · PC GPU + Pi CPU 병렬"
                elif scan_engine == pf.LOCAL_ENGINE:
                    message += " · Pi CPU 폴백"
                if scan_engine == pf.PARALLEL_ENGINE:
                    wr = int(scan_workers.get("remote") or 0)
                    wl = int(scan_workers.get("local") or 0)
                    if wr or wl:
                        message += f" (PC {wr}장 · Pi {wl}장)"
                message += cluster_note
                # 자동 출근 스캔이 (전부 실패하지 않고) 잘 끝났으면 쉬지 않고 다음 묶음으로 —
                # '끝남' 으로 바꾸기 전에 쿨다운부터 풀어, 그 사이 점검이 쿨다운에 걸리지 않게 합니다
                chain = bool(auto and not yielded and scanned > 0 and failed < scanned and auto_scan_continuous())
                if chain:
                    with _AUTO_LOCK:
                        _auto_scan_state["last_attempt_at"] = 0.0
                _scan_update(running=False, finished_at=pix.now_iso(), done=scanned, total=total,
                             faces_found=faces, matched=matched, errors=failed, stopped=False,
                             last_error=None, last_message=message)
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        _scan_update(running=False, finished_at=pix.now_iso(), stopped=True,
                     last_error=message, last_message=f"스캔 오류 · {message}")
    finally:
        _invalidate()
    if chain:
        _continue_auto_scan()


def _remote_engine_state(ai_cfg=None):
    """원격 얼굴 엔진 상태(+ 로컬 CPU 폴백 가능 여부). 설정 오류도 dict 로 돌려줍니다."""
    try:
        if ai_cfg is None:
            ai_cfg = photo_ai.load_ai_config()
        engine = pf.remote_engine_status(ai_cfg.get("base_url") or "", timeout=REMOTE_STATUS_TIMEOUT,
                                         token=ai_cfg.get("token") or None)
    except Exception as exc:
        engine = {"reachable": False, "available": False, "loaded": False,
                  "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(engine, dict):
        engine = {"reachable": False, "available": False, "loaded": False,
                  "error": "상태 응답을 해석하지 못했습니다"}
    engine = dict(engine)
    if "local_engine" not in engine:
        engine["local_engine"] = {}
    if "local_fallback_available" not in engine:
        # 실제 pf.remote_engine_status 는 로컬 폴백 가능 여부를 함께 붙여 줍니다.
        # 시험에서 원격 상태만 꽂아 넣었을 때는 로컬 폴백 없음으로 둡니다.
        engine["local_fallback_available"] = False
    if "effective" not in engine:
        engine["effective"] = _effective_engine(engine)
    return engine


def _effective_engine(engine):
    """지금 쓸 수 있는 얼굴 검출 엔진: 'remote'(PC GPU) | 'local_cpu'(Pi CPU 폴백) | None."""
    engine = engine or {}
    if engine.get("reachable") and engine.get("available") and not (not engine.get("loaded") and engine.get("error")):
        return pf.REMOTE_ENGINE
    if engine.get("local_fallback_available"):
        return pf.LOCAL_ENGINE
    return None


def _initial_engine(engine):
    """스캔 시작 시 표시할 엔진: PC GPU + Pi CPU 를 동시에 쓸 수 있으면 'parallel'."""
    eff = (engine or {}).get("effective") or pf.REMOTE_ENGINE
    if eff == pf.REMOTE_ENGINE and (engine or {}).get("parallel_with_remote"):
        return pf.PARALLEL_ENGINE
    return eff


def get_face_engine_state():
    """사무실 Face 상태용: 지금(또는 마지막으로) 쓴 엔진과 로컬 CPU 폴백 가능 여부."""
    with _SCAN_LOCK:
        engine = _scan_state.get("engine")
    if engine not in (pf.LOCAL_ENGINE, pf.REMOTE_ENGINE, pf.PARALLEL_ENGINE):
        engine = None
    try:
        local = pf.local_engine_status()
    except Exception:
        local = {"installed": False, "available": False, "enabled": False, "model": pf.LOCAL_MODEL_NAME}
    label = {pf.LOCAL_ENGINE: "Pi CPU 폴백", pf.REMOTE_ENGINE: "PC GPU",
             pf.PARALLEL_ENGINE: "PC GPU + Pi CPU 병렬"}.get(engine, "")
    return {"engine": engine, "label": label,
            "local_fallback_available": bool(local.get("available")),
            "parallel_with_remote": bool(local.get("parallel_with_remote")),
            "local_engine": local}


def _scan_engine_error(engine):
    """얼굴 스캔을 시작할 수 없는 엔진 상태면 (code, 안내 문구), 시작할 수 있으면 None."""
    engine = engine or {}
    if engine.get("local_fallback_available"):
        return None   # PC가 꺼져 있어도 Pi 로컬 CPU 폴백으로 얼굴 스캔을 진행할 수 있습니다
    if not engine.get("reachable"):
        return ("engine_unreachable",
                "얼굴 검출 엔진(llm-dashboard PC)에 연결하지 못했습니다. PC가 켜져 있고 llm-dashboard가 실행 중인지 확인해 주세요.")
    if not engine.get("available"):
        hint = engine.get("install_hint") or ""
        return ("engine_unavailable",
                "얼굴 검출 엔진(InsightFace)이 설치되어 있지 않습니다." + (f" {hint}" if hint else ""))
    if not engine.get("loaded") and engine.get("error"):
        return "engine_error", f"얼굴 검출 엔진 로드 오류: {engine.get('error')}"
    return None


def register_face_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    """관리자가 아니면 403 admin_required 응답을, 관리자면 None 을 돌려줍니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _db():
    """사진 DB 연결. photos.py 와 같은 연결(_db)을 써서 테스트·설정이 한곳에서 맞춰집니다."""
    return photos_api._db()


DB_BUSY_TIMEOUT_MS = 60000     # 다른 작업(스캔·AI 분석)과 겹쳐도 잠김을 잠깐 기다립니다
DB_LOCK_RETRIES = 3
DB_LOCK_RETRY_DELAY = 0.35      # 초 — 잠김 시 0.35 → 0.7 → 1.05초 간격으로 다시 시도


def _db_busy(timeout_ms=DB_BUSY_TIMEOUT_MS):
    """얼굴 쓰기용 DB 연결: busy_timeout(기본 60초)을 걸고 돌려줍니다.
    단일 사진 재스캔처럼 오래 기다리면 화면이 멈춘 것처럼 보이는 곳은 timeout_ms 를 짧게 넘깁니다."""
    conn, cfg = _db()
    if conn is not None:
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")
        except sqlite3.Error:
            pass
    return conn, cfg


def _is_db_locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _retry_locked(conn, fn, attempts=DB_LOCK_RETRIES):
    """DB 잠김(database is locked/busy) OperationalError 는 잠깐 쉬었다 다시 시도합니다."""
    for i in range(max(1, attempts)):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_db_locked(exc) or i >= attempts - 1:
                raise
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            time.sleep(DB_LOCK_RETRY_DELAY * (i + 1))


def _db_busy_response(exc):
    """DB 잠김·잠시 사용할 수 없음 → HTML 500 이 아닌 JSON 503."""
    return jsonify({
        "error": f"DB가 사용 중입니다. 잠시 후 다시 시도해 주세요. ({exc})",
        "code": "db_busy",
    }), 503


@bp.errorhandler(sqlite3.OperationalError)
def _handle_sqlite_operational(exc):
    """얼굴 API 어디서든 DB 잠김·SQLite 오류가 나면 HTML 500 대신 JSON 503."""
    if _is_db_locked(exc):
        return _db_busy_response(exc)
    return jsonify({"error": f"사진 DB 오류가 발생했습니다. 잠시 후 다시 시도해 주세요. ({exc})",
                    "code": "db_error"}), 503


@bp.errorhandler(sqlite3.DatabaseError)
def _handle_sqlite_error(exc):
    return jsonify({"error": f"사진 DB 오류가 발생했습니다. 잠시 후 다시 시도해 주세요. ({exc})",
                    "code": "db_error"}), 503


@bp.errorhandler(OSError)
def _handle_os_error(exc):
    return jsonify({"error": "사진 저장소에 접근하지 못했습니다. 매체 연결을 확인해 주세요.",
                    "code": "storage_error"}), 503


def _invalidate_face_caches():
    """얼굴 목록·상태 캐시를 비우고 진행 중이던 계산 결과도 버립니다."""
    swr_cache.invalidate(_face_people_cache, _face_people_lock, _face_people_inflight, _face_people_failed)
    swr_cache.invalidate(_face_stats_cache, _face_stats_lock, _face_stats_inflight, _face_stats_failed)


def _invalidate():
    _invalidate_face_caches()
    try:
        photos_api._invalidate_caches()
    except Exception:
        pass


# 사진 쪽 변경 API 가 photos._invalidate_caches() 를 부를 때 얼굴 캐시도 함께 비웁니다.
photos_api.register_invalidate_hook(_invalidate_face_caches)


def _crop_url(face_id, size=None):
    url = f"/api/faces/crop/{int(face_id)}"
    if size is not None:
        url += f"?size={int(size)}"
    return url


def _parse_crop_size(raw):
    """?size= 값을 64~800 사이로 안전하게 맞춥니다. 비었거나 숫자가 아니면 기본 160px."""
    if raw is None or str(raw).strip() == "":
        return FACE_CROP_SIZE
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return FACE_CROP_SIZE
    return min(max(value, FACE_CROP_MIN_SIZE), FACE_CROP_MAX_SIZE)


def _oriented_size(width, height, orientation, rotation):
    """대시보드에 보이는 방향(EXIF 회전 + 보기 회전) 기준 사진의 가로·세로 길이."""
    try:
        w, h = int(width or 0), int(height or 0)
        rot = int(rotation or 0) % 360
        orient = int(orientation or 1)
    except (TypeError, ValueError):
        return None, None
    if w <= 0 or h <= 0:
        return None, None
    if orient in (5, 6, 7, 8):     # EXIF Orientation 90° 회전 계열
        w, h = h, w
    if rot in (90, 270):
        w, h = h, w
    return w, h


def _file_info_map(conn, photo_ids):
    """photo_id → 대표 파일 위치(media/rel_path/file_name). 사진마다 살아 있는 첫 파일."""
    ids = sorted({int(p) for p in photo_ids if p is not None})
    out = {}
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT f.photo_id, f.rel_path, f.file_name, m.name AS media
            FROM photo_files f JOIN media m ON m.id = f.media_id
            WHERE f.photo_id IN ({marks})
            ORDER BY f.missing, m.id, f.id""", ids).fetchall()
    for r in rows:
        out.setdefault(int(r["photo_id"]), {
            "rel_path": r["rel_path"],
            "file_name": r["file_name"] or (os.path.basename(r["rel_path"]) if r["rel_path"] else None),
            "media": r["media"],
        })
    return out


def _face_select_sql(where_sql):
    """photo_faces + 사진(방향·크기·촬영일) + 표시(회전·민감·숨김) + 사람 이름."""
    return f"""SELECT pf.id AS face_id, pf.sha256, pf.bbox_x, pf.bbox_y, pf.bbox_w, pf.bbox_h,
                      COALESCE(pf.score, 0) AS score, pf.person_id, pf.cluster_id,
                      COALESCE(pf.source, 'auto') AS source,
                      p.id AS photo_id, p.taken_at, p.width AS img_w, p.height AS img_h,
                      p.orientation AS orientation, {pix.PHOTO_DAY_SQL} AS day,
                      COALESCE(fl.rotation, 0) AS rotation,
                      COALESCE(fl.sensitive, 0) AS sensitive, COALESCE(fl.hidden, 0) AS hidden,
                      CASE WHEN pe.no_label = 1 THEN '라벨링 안 함' ELSE pe.name END AS person_name
               FROM photo_faces pf
               LEFT JOIN photos p ON p.id = (SELECT id FROM photos WHERE sha256 = pf.sha256 ORDER BY id LIMIT 1)
               LEFT JOIN photo_flags fl ON fl.sha256 = pf.sha256
               LEFT JOIN people pe ON pe.id = pf.person_id
               WHERE ({where_sql}) AND COALESCE(pf.ignored, 0) = 0 AND {pf.no_label_sql('pf')}
               ORDER BY COALESCE(pf.score, 0) DESC, pf.id ASC"""


def _fetch_face_rows(conn, where_sql, params, limit=None, offset=0):
    sql = _face_select_sql(where_sql)
    args = list(params)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        args += [int(limit), max(int(offset or 0), 0)]
    return conn.execute(sql, args).fetchall()


def _face_payload(row, file_info=None):
    """얼굴 한 개의 확대·원본 보기용 정보. bbox 는 사진 안의 정규화 좌표(0..1)."""
    fid = int(row["face_id"])
    bx, by, bw, bh = (float(row["bbox_x"]), float(row["bbox_y"]),
                      float(row["bbox_w"]), float(row["bbox_h"]))
    score = float(row["score"] or 0)
    rotation = int(row["rotation"] or 0)
    w, h = _oriented_size(row["img_w"], row["img_h"], row["orientation"], rotation)
    info = file_info or {}
    rel_path = info.get("rel_path")
    filename = info.get("file_name") or (os.path.basename(rel_path) if rel_path else None)
    photo_id = row["photo_id"]
    return {
        "face_id": fid,
        "id": fid,
        "sha256": row["sha256"],
        "photo_id": int(photo_id) if photo_id is not None else None,
        "bbox": {"x": round(bx, 6), "y": round(by, 6), "w": round(bw, 6), "h": round(bh, 6)},
        "bbox_x": bx, "bbox_y": by, "bbox_w": bw, "bbox_h": bh,
        "score": score,
        "det_score": score,
        "source": row["source"],
        "taken_at": row["taken_at"],
        "day": row["day"],
        "filename": filename,
        "file_name": filename,
        "rel_path": rel_path,
        "media": info.get("media"),
        "img_w": w,
        "img_h": h,
        "orientation": int(row["orientation"] or 1),
        "rotation": rotation,
        "sensitive": bool(row["sensitive"]),
        "hidden": bool(row["hidden"]),
        "person_id": int(row["person_id"]) if row["person_id"] is not None else None,
        "person_name": row["person_name"],
        "cluster_id": int(row["cluster_id"]) if row["cluster_id"] is not None else None,
        "crop_url": _crop_url(fid),
        "crop_url_large": _crop_url(fid, FACE_CROP_PREVIEW_SIZE),
        "url": _crop_url(fid),
    }


def _face_payload_map(conn, face_ids):
    ids = [int(i) for i in face_ids if i is not None]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = _fetch_face_rows(conn, f"pf.id IN ({marks})", ids)
    files = _file_info_map(conn, [r["photo_id"] for r in rows])
    out = {}
    for r in rows:
        fid = int(r["face_id"])
        pid = r["photo_id"]
        out[fid] = _face_payload(r, files.get(int(pid)) if pid is not None else None)
    return out


def _samples(conn, where_sql, params, limit=CLUSTERS_SAMPLE_COUNT):
    rows = conn.execute(
        f"SELECT id FROM photo_faces WHERE ({where_sql}) AND COALESCE(ignored, 0) = 0 "
        f"AND {pf.no_label_sql('photo_faces')} "
        f"ORDER BY COALESCE(score, 0) DESC, id ASC LIMIT ?",
        (*params, int(limit))).fetchall()
    return [int(r[0]) for r in rows]


def _samples_payload(conn, ids):
    metas = _face_payload_map(conn, ids)
    samples = []
    for i in ids:
        item = {"face_id": i, "url": _crop_url(i)}
        item.update(metas.get(int(i), {}))
        item["face_id"] = int(i)
        item["url"] = _crop_url(i)
        samples.append(item)
    return {
        "sample_face_ids": ids,
        "sample_face_id": ids[0] if ids else None,
        "crop_urls": [_crop_url(i) for i in ids],
        "crop_url": _crop_url(ids[0]) if ids else None,
        "samples": samples,
    }


# ---------------------------------------------------------------- 상태·목록

def _face_stats_fresh():
    """얼굴/사람 숫자(face_stats)를 새 DB 연결로 셉니다 — 캐시 갱신이 요청 연결과 무관하게 돌도록."""
    conn, _ = _db()
    if conn is None:
        raise RuntimeError("photo index DB가 없습니다")
    try:
        return pf.face_stats(conn)
    finally:
        conn.close()


@bp.route("/api/faces/status")
def api_faces_status():
    """얼굴/사람 숫자와 llm-dashboard 얼굴 엔진 상태(짧게 확인, PC 가 잠들면 실패해도 그만)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    conn.close()
    # 무거운 COUNT(*) 들은 TTL + stale-while-revalidate 캐시로 (얼굴 변경 API 는 바로 비웁니다)
    stats = swr_cache.get_or_compute_swr(_face_stats_cache, _face_stats_lock, _face_stats_inflight,
                                         _face_stats_failed, str(cfg.get("db_path")), FACE_STATUS_TTL, 2,
                                         _face_stats_fresh)
    data = dict(stats)   # 캐시 원본을 건드리지 않게 복사한 뒤 요청마다 달라지는 상태를 담습니다
    try:
        engine = _remote_engine_state()
    except Exception as exc:   # 설정 파일 문제 등도 상태 확인을 막지 않게
        engine = {"reachable": False, "available": False, "loaded": False,
                  "error": f"{type(exc).__name__}: {exc}"}
    data["remote_engine"] = engine
    data["local_engine"] = engine.get("local_engine") or {}
    data["scan"] = get_scan_state()
    data["auto_scan"] = auto_scan_status(current_app._get_current_object())
    return jsonify(data)


@bp.route("/api/faces/local-engine/status")
def api_faces_local_engine_status():
    """Pi 로컬 CPU 폴백 엔진(InsightFace buffalo_l) 설치·사용 가능 상태 (관리자 전용).

    돌려줌: {installed, available, enabled, status: idle|installing|done|failed, log_tail, error, model_cached, ...}
    """
    denied = _require_admin()
    if denied:
        return denied
    try:
        data = pf.local_install_status()
    except Exception as exc:
        return jsonify({"error": f"로컬 엔진 상태를 확인하지 못했습니다: {type(exc).__name__}: {exc}",
                        "code": "local_engine_status_error"}), 500
    data["engine"] = pf.LOCAL_ENGINE
    return jsonify(data)


@bp.route("/api/faces/local-engine/install", methods=["POST"])
def api_faces_local_engine_install():
    """Pi 로컬 CPU 엔진(onnxruntime · insightface) 설치를 백그라운드로 시작합니다 (관리자 전용).

    - 이미 설치돼 있으면 {ok: true, status: "installed"}
    - 이미 설치 중이면 중복 실행하지 않고 {ok: true, status: "installing"}
    - 새로 시작하면 백그라운드 pip install 을 돌리고 {ok: true, status: "installing", started: true}
    진행 상태·최근 로그는 GET /api/faces/local-engine/status 로 확인합니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    try:
        result = pf.start_local_engine_install()
        data = pf.local_install_status()
    except Exception as exc:
        return jsonify({"error": f"로컬 엔진 설치를 시작하지 못했습니다: {type(exc).__name__}: {exc}",
                        "code": "local_engine_install_error"}), 500
    if result == "installed":
        return jsonify({"ok": True, "status": "installed", "started": False, "local_engine": data})
    if result == "installing":
        return jsonify({"ok": True, "status": "installing", "started": False, "local_engine": data})
    return jsonify({"ok": True, "status": "installing", "started": True, "local_engine": data})


@bp.route("/api/faces/clusters")
def api_faces_clusters():
    """미분류 얼굴 그룹(cluster_id)들을 사진 수 많은 순으로. 그룹마다 미리보기 얼굴 최대 4개."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit", 40))
    except (TypeError, ValueError):
        limit = 40
    limit = min(max(limit, 1), CLUSTERS_MAX_LIMIT)
    try:
        min_size = int(request.args.get("min_size", 1))
    except (TypeError, ValueError):
        min_size = 1
    min_size = max(min_size, 1)
    # keep=<id,id,…>: 화면에 이미 떠 있는 그룹 — 장수가 줄어 상위 limit 밖으로 밀려도 함께 돌려줍니다
    keep = [int(x) for x in str(request.args.get("keep") or "").split(",")
            if x.strip().isascii() and x.strip().isdigit() and len(x.strip()) <= 18][:CLUSTERS_MAX_LIMIT]
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        rows = conn.execute(
            f"""SELECT cluster_id, COUNT(*) AS face_count, COUNT(DISTINCT sha256) AS photo_count
               FROM photo_faces
               WHERE person_id IS NULL AND cluster_id IS NOT NULL AND COALESCE(ignored, 0) = 0
                 AND {pf.no_label_sql('photo_faces')}
               GROUP BY cluster_id
               HAVING COUNT(DISTINCT sha256) >= ?
               ORDER BY photo_count DESC, face_count DESC, cluster_id ASC
               LIMIT ?""", (min_size, limit)).fetchall()
        have = {int(r["cluster_id"]) for r in rows}
        missing = [cid for cid in dict.fromkeys(keep) if cid not in have]
        if missing:
            rows += conn.execute(
                f"""SELECT cluster_id, COUNT(*) AS face_count, COUNT(DISTINCT sha256) AS photo_count
                   FROM photo_faces
                   WHERE person_id IS NULL AND cluster_id IN ({",".join("?" * len(missing))})
                     AND COALESCE(ignored, 0) = 0 AND {pf.no_label_sql('photo_faces')}
                   GROUP BY cluster_id
                   ORDER BY photo_count DESC, face_count DESC, cluster_id ASC""", missing).fetchall()
        clusters = []
        for row in rows:
            cid = int(row["cluster_id"])
            ids = _samples(conn, "cluster_id = ? AND person_id IS NULL", (cid,))
            clusters.append({
                "cluster_id": cid,
                "count": int(row["photo_count"]),
                "photo_count": int(row["photo_count"]),
                "face_count": int(row["face_count"]),
                **_samples_payload(conn, ids),
            })
    finally:
        conn.close()
    return jsonify({"clusters": clusters, "count": len(clusters)})


def _faces_people_json():
    """이름 붙인 사람 목록(+ 미리보기 얼굴)을 JSON 문자열로 만듭니다 (새 DB 연결, 캐시 갱신용).
    무거운 응답이라 직렬화한 문자열까지 캐시해서 요청마다 다시 만들지 않습니다."""
    conn, _ = _db()
    if conn is None:
        raise RuntimeError("photo index DB가 없습니다")
    try:
        rows = conn.execute(
            f"""SELECT pe.id, pe.name, pe.note, pe.hidden, pe.no_label, pe.created_at, pe.updated_at,
                      COUNT(pf.id) AS face_count, COUNT(DISTINCT pf.sha256) AS photo_count
               FROM people pe LEFT JOIN photo_faces pf ON pf.person_id = pe.id AND COALESCE(pf.ignored, 0) = 0
                    AND {pf.no_label_sql('pf')}
               GROUP BY pe.id
               ORDER BY photo_count DESC, face_count DESC, pe.name ASC""").fetchall()
        people, hidden, no_label = [], [], []
        for row in rows:
            pid = int(row["id"])
            ids = _samples(conn, "person_id = ?", (pid,))
            (no_label if row["no_label"] else hidden if row["hidden"] else people).append({
                "id": pid,
                "person_id": pid,
                "name": row["name"],
                "note": row["note"] or "",
                "count": int(row["photo_count"]),
                "photo_count": int(row["photo_count"]),
                "face_count": int(row["face_count"]),
                "tag": row["name"],
                **_samples_payload(conn, ids),
            })
    finally:
        conn.close()
    payload = {"people": people, "count": len(people), "hidden": hidden, "no_label": no_label}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@bp.route("/api/faces/people")
def api_faces_people():
    """이름 붙인 사람들을 사진 수 많은 순으로. 사람마다 미리보기 얼굴(최대 4개)과 태그 이름.
    숨긴 사람은 hidden, 라벨링 안 함으로 둔 사람은 no_label 목록으로 따로 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    conn.close()
    # 646명·2.1MB 응답을 매 요청 다시 만들지 않도록 TTL + stale-while-revalidate 캐시로
    # (얼굴 변경 API 는 _invalidate() 로 바로 비워 다음 요청이 새 값을 돌려줍니다)
    body = swr_cache.get_or_compute_swr(_face_people_cache, _face_people_lock, _face_people_inflight,
                                        _face_people_failed, str(cfg.get("db_path")), FACE_PEOPLE_TTL, 2,
                                        _faces_people_json)
    return current_app.response_class(body, mimetype="application/json")


@bp.route("/api/faces/group")
def api_faces_group():
    """한 미분류 그룹(cluster_id) 또는 한 사람(person_id)의 얼굴 전체 — 얼굴 확대·원본 보기 모달용.

    query: cluster_id=<id> 또는 person_id=<id> 중 하나, limit(기본 200·최대 500), offset(기본 0)
    face_id=<id> 를 함께 보내면 그 그룹 안에서 그 얼굴이 몇 번째(0부터)인지 찾아, 그 얼굴이 들어 있는
    페이지(offset 을 limit 경계로 맞춤)를 돌려줍니다. 500개를 넘는 큰 그룹에서 500위 밖 얼굴을 클릭해도
    그 얼굴이 정확히 들어오게 하기 위한 것입니다. 그 그룹에 없는 얼굴이면 404(code=face_not_in_group).
    응답에는 요청한 face_id 와 face_position(그룹 전체에서의 0-based 순서, 없으면 null)도 들어갑니다.
    각 얼굴에 face_id·photo_id·bbox(정규화 x/y/w/h)·det_score·taken_at·day·filename·rel_path·media·
    img_w·img_h(보이는 방향 기준)·rotation·sensitive·hidden·person_id·person_name·crop_url·
    crop_url_large(480px) 가 들어갑니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    raw_cluster = request.args.get("cluster_id")
    raw_person = request.args.get("person_id")
    if raw_cluster is None and raw_person is None:
        return jsonify({"error": "cluster_id 또는 person_id 가 필요합니다"}), 400
    if raw_cluster is not None and raw_person is not None:
        return jsonify({"error": "cluster_id 와 person_id 는 하나만 보내 주세요"}), 400
    try:
        cluster_id = int(raw_cluster) if raw_cluster is not None else None
        person_id = int(raw_person) if raw_person is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "cluster_id·person_id 는 숫자여야 합니다"}), 400
    try:
        limit = int(request.args.get("limit", FACES_GROUP_DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = FACES_GROUP_DEFAULT_LIMIT
    limit = min(max(limit, 1), FACES_GROUP_MAX_LIMIT)
    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    offset = max(offset, 0)
    raw_face = request.args.get("face_id")
    locate_face_id = None
    if raw_face is not None and str(raw_face).strip() != "":
        try:
            locate_face_id = int(raw_face)
        except (TypeError, ValueError):
            return jsonify({"error": "face_id 는 숫자여야 합니다"}), 400
        if locate_face_id <= 0:
            return jsonify({"error": "face_id 는 1 이상이어야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    face_position = None
    try:
        if cluster_id is not None:
            row = conn.execute(
                f"""SELECT COUNT(*) AS face_count, COUNT(DISTINCT sha256) AS photo_count
                   FROM photo_faces WHERE cluster_id = ? AND person_id IS NULL AND COALESCE(ignored, 0) = 0
                     AND {pf.no_label_sql('photo_faces')}""",
                (cluster_id,)).fetchone()
            total = int(row["face_count"] or 0)
            if total == 0:
                return jsonify({"error": "그룹을 찾을 수 없습니다"}), 404
            kind = "cluster"
            label = f"미분류 그룹 #{cluster_id}"
            person_name = None
            photo_count = int(row["photo_count"] or 0)
            where_sql, where_args = "pf.cluster_id = ? AND pf.person_id IS NULL", (cluster_id,)
        else:
            prow = conn.execute("SELECT id, name FROM people WHERE id = ?", (person_id,)).fetchone()
            if prow is None:
                return jsonify({"error": "사람을 찾을 수 없습니다"}), 404
            person_name = prow["name"]
            total = int(conn.execute(
                "SELECT COUNT(*) FROM photo_faces WHERE person_id = ? AND COALESCE(ignored, 0) = 0 "
                f"AND {pf.no_label_sql('photo_faces')}",
                (person_id,)).fetchone()[0] or 0)
            kind = "person"
            label = f"등록 인물 · {person_name}"
            photo_count = int(conn.execute(
                "SELECT COUNT(DISTINCT sha256) FROM photo_faces WHERE person_id = ? "
                "AND COALESCE(ignored, 0) = 0 "
                f"AND {pf.no_label_sql('photo_faces')}",
                (person_id,)).fetchone()[0] or 0)
            where_sql, where_args = "pf.person_id = ?", (person_id,)
        if locate_face_id is not None:
            # 클릭한 얼굴이 이 그룹에 있는지 확인하고, 목록(점수 내림차순·id 오름차순)에서 몇 번째인지 셉니다
            target = conn.execute(
                f"SELECT pf.id, COALESCE(pf.score, 0) AS score FROM photo_faces pf "
                f"WHERE ({where_sql}) AND pf.id = ? AND COALESCE(pf.ignored, 0) = 0 "
                f"AND {pf.no_label_sql('pf')}",
                (*where_args, locate_face_id)).fetchone()
            if target is None:
                return jsonify({"error": "이 그룹에서 해당 얼굴을 찾을 수 없습니다",
                                "code": "face_not_in_group"}), 404
            face_position = int(conn.execute(
                f"SELECT COUNT(*) FROM photo_faces pf WHERE ({where_sql}) "
                f"AND COALESCE(pf.ignored, 0) = 0 AND {pf.no_label_sql('pf')} "
                f"AND (COALESCE(pf.score, 0) > ? OR (COALESCE(pf.score, 0) = ? AND pf.id < ?))",
                (*where_args, target["score"], target["score"], locate_face_id)).fetchone()[0] or 0)
            # 그 얼굴이 들어 있는 페이지를 돌려줍니다 (offset 을 limit 경계에 맞춤)
            offset = (face_position // limit) * limit
        rows = _fetch_face_rows(conn, where_sql, where_args, limit=limit, offset=offset)
        files = _file_info_map(conn, [r["photo_id"] for r in rows])
        faces = [_face_payload(r, files.get(int(r["photo_id"])) if r["photo_id"] is not None else None)
                 for r in rows]
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "kind": kind,
        "cluster_id": cluster_id,
        "person_id": person_id,
        "person_name": person_name,
        "label": label,
        "total": total,
        "photo_count": photo_count,
        "count": len(faces),
        "offset": offset,
        "limit": limit,
        "face_id": locate_face_id,
        "face_position": face_position,
        "faces": faces,
    })


def _photo_faces_payload(conn, photo_id, prow):
    """한 사진의 얼굴 목록 응답 (GET /api/faces/photo · POST /api/faces/rescan 이 함께 씁니다).
    photo_faces.ignored = 1 은 제외합니다. bbox 는 사진이 보이는 방향(EXIF 회전 + 대시보드 보기 회전)을
    반영한 정규화 좌표(0..1)이고, width·height 는 그 방향 기준 사진 크기(img_w·img_h 와 같음)입니다."""
    sha = prow["sha256"]
    rotation = int(prow["rotation"] or 0) % 360
    orientation = int(prow["orientation"] or 1)
    w, h = _oriented_size(prow["width"], prow["height"], orientation, rotation)
    rows = _fetch_face_rows(conn, "pf.sha256 = ?", (sha,))
    files = _file_info_map(conn, [photo_id])
    info = files.get(int(photo_id))
    faces = []
    for r in rows:
        item = _face_payload(r, info)   # bbox·person_id·person_name·cluster_id·crop_url 등
        item["photo_id"] = int(photo_id)
        item["img_w"] = w
        item["img_h"] = h
        item["orientation"] = orientation
        item["rotation"] = rotation
        item["labeled"] = bool(item.get("person_name"))
        item["ignored"] = False
        faces.append(item)
    return {
        "ok": True,
        "photo_id": int(photo_id),
        "sha256": sha,
        "width": w,
        "height": h,
        "img_w": w,
        "img_h": h,
        "raw_width": prow["width"],
        "raw_height": prow["height"],
        "orientation": orientation,
        "rotation": rotation,
        "count": len(faces),
        "faces": faces,
    }


@bp.route("/api/faces/photo/<int:photo_id>")
def api_faces_photo(photo_id):
    """사진 뷰어의 얼굴 호버 박스·인물 태그 이동용 — 한 사진에 검출·저장된 얼굴 목록 (관리자 전용).

    photo_faces.ignored = 1 은 제외합니다. bbox 는 사진이 보이는 방향(EXIF 회전 + 대시보드 보기 회전)을
    반영한 정규화 좌표(0..1)이고, width·height 는 그 방향 기준 사진 크기(img_w·img_h 와 같음)입니다
    (기존 #facePreviewModal 의 facePreviewBboxPct 와 같은 기준).
    민감·숨김 사진은 사진 상세와 같은 규칙(show_sensitive=1 등)으로 볼 수 있을 때만 돌려줍니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        prow = photos_api._get_visible_photo(conn, photo_id)
        if prow is None:
            return jsonify({"error": "not found"}), 404
        return jsonify(_photo_faces_payload(conn, photo_id, prow))
    finally:
        conn.close()


@bp.route("/api/faces/rescan", methods=["POST"])
def api_faces_rescan():
    """사진 한 장의 인물 라벨링(얼굴 검출)을 지금 다시 합니다 (관리자 전용).

    body: {photo_id: int} — 해당 사진을 llm-dashboard /v1/faces/detect 로 다시 검출하고
    - 기존 source='manual'(사람이 이름 붙인 얼굴)과 ignored=1(얼굴 아님으로 무시)은 보존한 채
      미확정(source='auto') 검출을 갱신한 뒤,
    - 이름 없는 얼굴 묶기(cluster_unassigned_faces)는 기다리지 않고 배경 스레드
      (_schedule_background_cluster)에 맡겨 2~3초 안에 응답하고(cluster_scheduled),
    - 그 사진의 최신 얼굴 박스 목록·인물 태그를 돌려줍니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    raw = body.get("photo_id")
    if raw is None or isinstance(raw, bool):
        return jsonify({"error": "photo_id 가 필요합니다"}), 400
    try:
        photo_id = int(raw)
    except (TypeError, ValueError):
        return jsonify({"error": "photo_id 는 사진 번호(숫자)여야 합니다"}), 400
    conn, cfg = _db_busy(RESCAN_DB_BUSY_TIMEOUT_MS)
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        prow = photos_api._get_visible_photo(conn, photo_id, allow_sensitive=True)
        if prow is None:
            return jsonify({"error": "not found"}), 404
        ai_cfg = photo_ai.load_ai_config()
        try:
            stats = pf.rescan_photo(conn, cfg, ai_cfg, photo_id,
                                    timeout=RESCAN_TIMEOUT_SECONDS, log=lambda *a, **k: None,
                                    run_cluster=False)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except FileNotFoundError as exc:
            return jsonify({"error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except pf.FaceRemoteError as exc:
            detail = str(exc)
            lower = detail.lower()
            if any(tok in lower for tok in ("timeout", "timed out", "시간 초과")):
                return jsonify({
                    "error": "인물 다시 분석을 하지 못했습니다: 인물 분석 응답이 지연되고 있습니다. "
                             "LLM PC(얼굴 인식 엔진) 상태를 확인해 주세요.",
                    "code": "engine_timeout",
                }), 503
            if exc.fatal:
                return jsonify({
                    "error": "인물 다시 분석을 하지 못했습니다: LLM PC(얼굴 인식 엔진)에 연결하지 못했습니다. "
                             f"LLM PC가 켜져 있는지 확인해 주세요. ({detail})",
                    "code": "engine_unreachable",
                }), 503
            return jsonify({"error": f"인물 다시 분석을 하지 못했습니다: {exc}",
                            "code": "face_detect_failed"}), 502
        _invalidate()
        payload = _photo_faces_payload(conn, photo_id, prow)
        tag_rows = conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ? ORDER BY rowid",
                                (prow["sha256"],)).fetchall()
        payload["tag_items"] = [{"tag": t["tag"], "source": t["source"] or "ai"} for t in tag_rows]
        payload["tags"] = [t["tag"] for t in tag_rows]
        payload["person_tags"] = [r[0] for r in conn.execute(
            f"""SELECT DISTINCT pe.name FROM photo_faces pf JOIN people pe ON pe.id = pf.person_id
               WHERE pf.sha256 = ? AND COALESCE(pf.ignored, 0) = 0 AND pe.hidden = 0 AND pe.no_label = 0
                 AND {pf.no_label_sql('pf')}
               ORDER BY pe.name""", (prow["sha256"],))]
        payload["rescan"] = stats
        message = (f"인물 다시 분석 완료 · 얼굴 {stats['faces']}개" +
                   (f" (자동 일치 {stats['matched']}개)" if stats.get("matched") else "") +
                   (" · Pi CPU 폴백" if stats.get("engine") == pf.LOCAL_ENGINE else ""))
        # 검출만 여기서 끝내고 바로 응답합니다. 이름 없는 얼굴을 미분류 얼굴 전체와 다시 묶는 일
        # (cluster_unassigned_faces, 수만 개면 몇 분)은 배경 스레드에 맡깁니다 — 쿨다운·동시 실행 가드는
        # _schedule_background_cluster 안에 있습니다. 새로 저장된 이름 없는 얼굴이 있을 때만 무거운 묶기를 시작합니다.
        unassigned_new = max(0, int(stats.get("faces") or 0) - int(stats.get("matched") or 0))
        outcome = {}
        try:
            cluster_note = _schedule_background_cluster(unassigned_new, outcome=outcome)
        except Exception:
            cluster_note, outcome = "", {}
        reason = outcome.get("reason")
        payload["cluster_scheduled"] = bool(outcome.get("scheduled")) or reason == "running"
        payload["cluster_state"] = reason or "off"
        payload["cluster_note"] = cluster_note.strip(" ·") if cluster_note else ""
        if reason == "started":
            message += " · 이름 없는 얼굴 그룹 묶기는 배경에서 진행 중"
        elif reason == "running":
            message += " · 그룹 묶기는 이미 배경에서 진행 중"
        payload["message"] = message
        return jsonify(payload)
    except sqlite3.OperationalError as exc:
        if _is_db_locked(exc):
            return _db_busy_response(exc)
        return jsonify({"error": f"사진 DB 오류가 발생했습니다. 잠시 후 다시 시도해 주세요. ({exc})",
                        "code": "db_error"}), 503
    finally:
        conn.close()


# ---------------------------------------------------------------- 얼굴 크롭

def _photo_source(conn, cfg, sha256):
    """사진 내용(sha256)의 원본 파일 경로 (연결된 매체에 있을 때만)."""
    row = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (sha256,)).fetchone()
    if row is None:
        return None
    return photos_api._source_path(conn, cfg, row[0])


def render_face_crop(src, bbox_x, bbox_y, bbox_w, bbox_h, rotation=0,
                     size=FACE_CROP_SIZE, padding=FACE_CROP_PADDING):
    """원본 사진에서 얼굴 bbox 둘레를 25% 여유 있게 잘라 size×size JPEG 바이트로 돌려줍니다.
    EXIF 방향(ImageOps.exif_transpose)과 대시보드 보기 회전을 얼굴 검출 때와 같은 방향으로 맞춥니다."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as opened:
        img = ImageOps.exif_transpose(opened)
        if rotation:
            img = img.rotate(-int(rotation), expand=True)   # make_thumbnail 과 같은 방향(시계)
        img = img.convert("RGB")
        width, height = img.size
        cx = (float(bbox_x) + float(bbox_w) / 2.0) * width
        cy = (float(bbox_y) + float(bbox_h) / 2.0) * height
        side = max(float(bbox_w) * width, float(bbox_h) * height) * (1.0 + 2.0 * padding)
        side = max(side, 8.0)
        half = side / 2.0
        left, top, right, bottom = cx - half, cy - half, cx + half, cy + half
        # 사진 밖으로 넘친 부분은 사진 안으로 밀어 넣습니다 (가장자리 얼굴도 잘리지 않게)
        if left < 0:
            right -= left
            left = 0.0
        if top < 0:
            bottom -= top
            top = 0.0
        if right > width:
            left -= right - width
            right = float(width)
        if bottom > height:
            top -= bottom - height
            bottom = float(height)
        left, top = max(0.0, left), max(0.0, top)
        right, bottom = min(float(width), right), min(float(height), bottom)
        if right - left < 1 or bottom - top < 1:
            raise ValueError("얼굴 영역이 사진 밖에 있습니다")
        crop = img.crop((int(round(left)), int(round(top)), int(round(right)), int(round(bottom))))
        thumb = ImageOps.fit(crop, (int(size), int(size)), method=Image.LANCZOS, centering=(0.5, 0.5))
        buf = io.BytesIO()
        thumb.save(buf, "JPEG", quality=FACE_CROP_QUALITY)
        return buf.getvalue()


@bp.route("/api/faces/crop/<int:face_id>")
def api_face_crop(face_id):
    """얼굴 미리보기 JPEG (관리자 전용, Cache-Control: no-store). 기본 160×160, ?size=480 이면 480×480."""
    denied = _require_admin()
    if denied:
        return denied
    size = _parse_crop_size(request.args.get("size"))
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute(
            "SELECT id, sha256, bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE id = ?",
            (int(face_id),)).fetchone()
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        rot_row = conn.execute("SELECT COALESCE(rotation, 0) FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        rotation = int(rot_row[0]) if rot_row else 0
        cache_name = f"{int(row['id'])}_{sha[:12]}_r{rotation}.jpg"
        if size != FACE_CROP_SIZE:
            cache_name = f"{int(row['id'])}_{sha[:12]}_r{rotation}_s{size}.jpg"
        cache = CROP_CACHE_DIR / cache_name
        if cache.exists():
            resp = send_file(cache, mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        src = _photo_source(conn, cfg, sha)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        try:
            data = render_face_crop(src, row["bbox_x"], row["bbox_y"], row["bbox_w"], row["bbox_h"], rotation,
                                    size=size)
        except Exception as exc:
            return jsonify({"error": f"이미지를 열 수 없습니다: {type(exc).__name__}"}), 415
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_name(f"{cache.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, cache)
        except OSError:
            pass
        resp = Response(data, mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


# ---------------------------------------------------------------- 묶기·이름 지정·관리

def _begin_face_scan(limit=SCAN_DEFAULT_LIMIT, only_people=True, redo=False, engine=None, auto=False):
    """얼굴 스캔을 배경 스레드로 시작하고 (HTTP 상태, 응답 본문) 을 돌려줍니다.

    POST /api/faces/scan 과 사무실 직원 Face 의 '부르기'(start_face_scan_from_office),
    Pixel 분석 뒤 자동 출근(auto_trigger_face_scan)이 같은 엔진 확인·진행 상태 초기화·
    _scan_worker 를 함께 씁니다. engine 이 주어지면 그 확인 결과를 그대로 씁니다.
    """
    global _scan_thread
    limit = min(max(int(limit), 0), SCAN_MAX_LIMIT)
    only_people = only_people is not False
    redo = redo is True

    def running_payload():
        return {"error": "이미 얼굴 스캔이 진행 중입니다. 끝난 뒤 다시 시도해 주세요.",
                "code": "scan_running", "scan": _scan_snapshot_locked()}

    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return 409, running_payload()

    conn, _ = _db()
    if conn is None:
        return 404, {"error": "photo index DB가 없습니다"}
    conn.close()

    if engine is None:
        engine = _remote_engine_state()
    err = _scan_engine_error(engine)
    if err:
        code, message = err
        return 503, {"error": message, "code": code, "remote_engine": engine}
    initial_engine = _initial_engine(engine)

    if not auto:   # 사람이 직접 시작하면 쉬는 것을 풉니다 (안 풀면 시작하자마자 멈춤)
        staff_hold.release("face")
    with _SCAN_LOCK:
        if _scan_state.get("running"):
            return 409, running_payload()
        _scan_state.clear()
        _scan_state.update(_default_scan_state())
        _scan_state.update({
            "running": True, "started_at": pix.now_iso(), "finished_at": None,
            "limit": limit, "only_people": only_people, "redo": redo, "auto": bool(auto),
            "engine": initial_engine, "last_message": "스캔 준비 중…",
        })
        snapshot = _scan_snapshot_locked()
    worker = threading.Thread(target=_scan_worker, args=(limit, only_people, redo, bool(auto)),
                              name="face-scan", daemon=True)
    _scan_thread = worker
    worker.start()
    return 202, {"ok": True, "started": True, "scan": snapshot}


def start_face_scan_from_office(limit=SCAN_DEFAULT_LIMIT, only_people=True):
    """사무실 직원 Face 의 '부르기' 에서 얼굴 스캔을 시작합니다 (관리자 확인은 office API 에서 먼저 함).

    POST /api/faces/scan 과 같은 _begin_face_scan · _scan_worker 를 씁니다.
    이미 진행 중·엔진 연결 불가·InsightFace 없음·DB 없음 모두 (False, 한국어 안내) 로 돌려주고
    어떤 경우에도 예외를 밖으로 던지지 않습니다.
    """
    try:
        if isinstance(limit, bool) or limit is None:
            raw = SCAN_DEFAULT_LIMIT
        elif isinstance(limit, str):
            key = limit.strip().lower()
            raw = 0 if key in ("", "all", "전체") else int(limit)
        else:
            raw = int(limit)
    except (TypeError, ValueError):
        raw = SCAN_DEFAULT_LIMIT
    limit = min(max(raw, 0), SCAN_MAX_LIMIT)
    try:
        status, payload = _begin_face_scan(limit, only_people is not False, False)
    except Exception as exc:   # 무슨 일이 있어도 사무실 호출이 500 으로 끊기지 않게
        return False, f"얼굴 스캔을 시작하지 못했습니다: {type(exc).__name__}: {exc}"
    if status == 202:
        scope = "전체" if limit == 0 else f"최대 {limit:,}장"
        return True, f"얼굴 스캔을 시작했습니다. ({scope})"
    if status == 409:
        return False, "이미 얼굴 스캔이 진행 중입니다. 끝나면 다시 불러 주세요."
    return False, payload.get("error") or "얼굴 스캔을 시작하지 못했습니다."


# ---------------------------------------------------------------- Pixel → Face 자동 출근

def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 자동 스레드를 띄우지 않습니다 (iphone_usb·pi_metrics 와 같은 규칙)."""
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


def auto_scan_enabled(app=None):
    """자동 얼굴 스캔 사용 여부. DASHBOARD_FACE_AUTO_SCAN=0 · TESTING · 단위 테스트 실행 중이면 꺼짐."""
    raw = str(os.environ.get(AUTO_SCAN_ENV, "1") or "1").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def auto_scan_cooldown():
    raw = str(os.environ.get(AUTO_SCAN_COOLDOWN_ENV, "") or "").strip()
    try:
        value = float(raw) if raw else float(AUTO_SCAN_COOLDOWN_SECONDS)
    except ValueError:
        value = float(AUTO_SCAN_COOLDOWN_SECONDS)
    return max(0.0, value)


def _epoch_to_iso(ts):
    try:
        value = float(ts or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return None
    return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")


def auto_scan_status(app=None):
    """GET /api/faces/status 의 auto_scan 필드: 켜져 있는지·쿨다운·마지막 시도 결과."""
    with _AUTO_LOCK:
        state = dict(_auto_scan_state)
    cooldown = auto_scan_cooldown()
    last_attempt = float(state.get("last_attempt_at") or 0.0)
    remaining = 0
    if last_attempt and cooldown > 0:
        remaining = max(0, int(cooldown - (time.time() - last_attempt)))
    return {
        "enabled": auto_scan_enabled(app),
        "cooldown_seconds": cooldown,
        "cooldown_remaining": remaining,
        "last_attempt_at": _epoch_to_iso(last_attempt),
        "last_started_at": _epoch_to_iso(state.get("last_started_at")),
        "last_reason": state.get("last_reason"),
        "last_message": state.get("last_message") or "",
    }


def _record_auto_attempt(reason, message, started=False):
    now = time.time()
    with _AUTO_LOCK:
        _auto_scan_state["last_attempt_at"] = now
        _auto_scan_state["last_reason"] = reason
        _auto_scan_state["last_message"] = str(message or "")
        if started:
            _auto_scan_state["last_started_at"] = now


def _clean_photo_ids(photo_ids):
    out = []
    for value in photo_ids or []:
        if isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            continue
        if num > 0:
            out.append(num)
    return out


def auto_trigger_face_scan(source=AUTO_SCAN_SOURCE, photo_ids=None, reason="", app=None,
                           limit=None, only_people=True):
    """Pixel 이 사람 사진 분석을 마치면 Face 를 자동으로 출근시킵니다 (스레드는 여기 한곳에서만 시작).

    PC(llm-dashboard)가 꺼져 있어도 Wake-on-LAN 으로 깨우지 않습니다 — 짧게 프로브만 해 보고
    연결되지 않으면 그대로 Pi 로컬 CPU(local_only)로 스캔합니다. PC 가 켜져 있으면 기존대로 PC GPU + Pi CPU 병렬.

    건너뛰는 경우(모두 예외 없이 결과 dict 로 돌려줍니다):
      - DASHBOARD_FACE_AUTO_SCAN=0 · TESTING · 단위 테스트 실행 중 → reason="disabled"
      - 이미 얼굴 스캔이 진행 중 → reason="already_running"
      - 쿨다운(기본 60초) 안 → reason="cooldown" (엔진에 묻지도 않고 바로 돌려줌)
      - photo index DB 없음 → reason="no_db"
      - llm-dashboard 연결 불가 / InsightFace 없음 / 모델 로드 오류 → reason=engine_unreachable·engine_unavailable·engine_error
    돌려줌: {"started": bool, "reason": str, "message": str, ...}
    """
    source = str(source or AUTO_SCAN_SOURCE)
    out = {"started": False, "reason": "", "message": "", "source": source}
    try:
        if not auto_scan_enabled(app):
            out.update(reason="disabled", message="자동 얼굴 스캔이 꺼져 있습니다.")
            return out
        if staff_hold.held("face"):
            out.update(reason="held", message="Face 가 쉬는 중입니다.")
            return out
        if disk_detach.active():
            out.update(reason="disk_detaching", message="디스크 분리 준비 중이라 얼굴 스캔을 시작하지 않습니다.")
            return out
        with _SCAN_LOCK:
            if _scan_state.get("running"):
                out.update(reason="already_running", message="이미 얼굴 스캔이 진행 중입니다.")
                return out
        cooldown = auto_scan_cooldown()
        with _AUTO_LOCK:
            last_attempt = float(_auto_scan_state.get("last_attempt_at") or 0.0)
        if cooldown > 0 and last_attempt and time.time() - last_attempt < cooldown:
            remaining = max(1, int(cooldown - (time.time() - last_attempt)) + 1)
            out.update(reason="cooldown", message=f"방금 얼굴 스캔을 확인해 잠시 쉬는 중입니다 ({remaining}초 뒤 다시).",
                       retry_after=remaining)
            return out

        conn, _ = _db()
        if conn is None:
            out.update(reason="no_db", message="photo index DB가 없습니다")
            return out
        conn.close()

        try:
            engine = _remote_engine_state()
        except Exception as exc:
            engine = {"reachable": False, "available": False, "loaded": False,
                      "error": f"{type(exc).__name__}: {exc}"}
        err = _scan_engine_error(engine)
        if err:
            code, message = err
            _record_auto_attempt(code, message)
            out.update(reason=code, message=message, remote_engine=engine)
            return out
        initial_engine = _initial_engine(engine)

        scan_limit = SCAN_DEFAULT_LIMIT if limit is None else limit
        if initial_engine == pf.LOCAL_ENGINE and (scan_limit == 0 or scan_limit > SCAN_DEFAULT_LIMIT):
            scan_limit = SCAN_DEFAULT_LIMIT   # Pi CPU 폴백은 한 묶음을 소량(50장)으로 제한해 이어서 처리
        # 시도 시각은 스캔 스레드를 띄우기 전에 남깁니다 — 스캔이 아주 빨리 끝나 연속 처리로 쿨다운을
        # 풀어 둔 뒤에 이 기록이 덮어써 다시 쿨다운이 걸리는 일이 없게
        _record_auto_attempt("starting", "얼굴 스캔을 시작하는 중")
        status, payload = _begin_face_scan(scan_limit, only_people is not False, False, engine=engine, auto=True)
        if status == 202:
            if initial_engine == pf.LOCAL_ENGINE:
                message = "PC가 꺼져 있어 Pi 로컬 CPU 폴백으로 인물 사진 얼굴 스캔을 자동으로 시작했습니다."
            else:
                message = "인물 사진이 도착해 얼굴 스캔을 자동으로 시작했습니다."
            with _AUTO_LOCK:
                _auto_scan_state["last_reason"] = "started"
                _auto_scan_state["last_message"] = message
                _auto_scan_state["last_started_at"] = time.time()
            # 3D 사무실에 Pixel → Face 전달 애니메이션을 남깁니다 (office 는 faces 를 import 하므로 함수 안에서 가져옴)
            ids = _clean_photo_ids(photo_ids)
            try:
                import office
                office.record_handoff(["face"], photo_id=(max(ids) if ids else None), kind="photo", sender=source)
            except Exception:
                pass
            out.update(started=True, reason="started", message=message, scan=payload.get("scan"),
                       engine=initial_engine)
            return out
        if status == 409:
            out.update(reason="already_running", message="이미 얼굴 스캔이 진행 중입니다.")
            return out
        code = payload.get("code") or "engine_error"
        message = payload.get("error") or "얼굴 스캔을 시작하지 못했습니다."
        _record_auto_attempt(code, message)
        out.update(reason=code, message=message, remote_engine=payload.get("remote_engine") or engine)
        return out
    except Exception as exc:   # 자동 출근 실패가 사진 분석·화면을 막지 않게
        out.update(reason="error", message=f"{type(exc).__name__}: {exc}")
        return out


def _is_internal_request():
    """라즈베리파이 자신(루프백)에서 프록시를 거치지 않고 직접 온 요청인지.
    Apache·ngrok 은 프록시 헤더를 붙이고, 집 LAN·외부에서 직접 부른 요청은 루프백이 아니라서 거부됩니다."""
    if (request.remote_addr or "").strip() not in {"127.0.0.1", "::1"}:
        return False
    if any(name in request.headers for name in _PROXY_HEADERS):
        return False
    host = (request.headers.get("Host") or "").strip().lower()
    if host.startswith("["):
        hostname = host[1:].split("]", 1)[0]
    else:
        hostname = host.split(":", 1)[0]
    return hostname in _INTERNAL_HOSTS


@bp.route(INTERNAL_AUTO_SCAN_PATH, methods=["POST"])
def api_internal_face_auto_scan():
    """Pixel(tools/photo_ai.py)이 사람 사진 분석을 마치면 부르는 내부 전용 자동 출근 요청.

    관리자 세션이 아니라 '이 라즈베리파이 자신에서 직접' 온 요청만 받습니다 (/api 밖 내부 경로).
    body: {source?: "pixel", processed?: int, person_count?: int, photo_ids?: [int]}
    """
    if not _is_internal_request():
        return jsonify({"error": "forbidden", "code": "internal_only"}), 403
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    result = auto_trigger_face_scan(source=str(body.get("source") or AUTO_SCAN_SOURCE),
                                    photo_ids=_clean_photo_ids(body.get("photo_ids")),
                                    app=current_app._get_current_object())
    return jsonify({"ok": bool(result.get("started")), **result}), (202 if result.get("started") else 200)


@bp.route("/api/faces/scan", methods=["POST"])
def api_faces_scan():
    """얼굴 스캔을 배경에서 시작합니다. body: {limit?: 50, only_people?: true, redo?: false}
    진행 상태는 GET /api/faces/status 의 scan 에서 확인합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    raw_limit = body.get("limit", SCAN_DEFAULT_LIMIT)
    if raw_limit is None:
        raw_limit = SCAN_DEFAULT_LIMIT
    if isinstance(raw_limit, str):
        key = raw_limit.strip().lower()
        raw_limit = 0 if key in ("", "all", "전체") else raw_limit
    if isinstance(raw_limit, bool):
        return jsonify({"error": "limit 은 숫자여야 합니다 (0 = 전체)"}), 400
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return jsonify({"error": "limit 은 숫자여야 합니다 (0 = 전체)"}), 400
    if limit < 0:
        return jsonify({"error": "limit 은 0 이상이어야 합니다"}), 400
    only_people = body.get("only_people", True) is not False
    redo = body.get("redo", False) is True
    status, payload = _begin_face_scan(limit, only_people, redo)
    return jsonify(payload), status


@bp.route("/api/faces/cluster", methods=["POST"])
def api_faces_cluster():
    """이름 없는 얼굴들을 비슷한 끼리 다시 묶습니다. body: {threshold?: 0.45}
    결과에 assigned(묶인 얼굴 수), clusters(그룹 수), unassigned(이름 없는 얼굴 수),
    total_faces(전체 얼굴 수), message(화면 안내 문구)를 함께 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    try:
        threshold = float(body.get("threshold", pf.CLUSTER_THRESHOLD))
    except (TypeError, ValueError):
        threshold = pf.CLUSTER_THRESHOLD
    threshold = min(max(threshold, 0.05), 0.95)
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.cluster_unassigned_faces(conn, threshold))
        total_faces = int(conn.execute(
            "SELECT COUNT(*) FROM photo_faces WHERE COALESCE(ignored, 0) = 0 "
            f"AND {pf.no_label_sql('photo_faces')}").fetchone()[0])
        unassigned = int(conn.execute(
            "SELECT COUNT(*) FROM photo_faces WHERE person_id IS NULL AND COALESCE(ignored, 0) = 0 "
            f"AND {pf.no_label_sql('photo_faces')}"
        ).fetchone()[0])
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    assigned = int(res.get("clustered") or 0)
    clusters = int(res.get("cluster_count") or 0)
    if total_faces == 0:
        message = "아직 스캔된 얼굴이 없어요. 먼저 '🔍 얼굴 스캔'을 눌러 주세요."
    elif assigned == 0:
        if unassigned == 0:
            message = f"모든 얼굴({total_faces:,}개)에 이미 이름이 붙어 있어요."
        else:
            message = f"묶을 수 있는 얼굴이 없어요 (미분류 {unassigned:,}개 · 임베딩 없음)."
    else:
        message = f"묶기 완료 · {clusters:,}개 그룹 생성 (미분류 {unassigned:,}개)"
    return jsonify({"ok": True, "success": True, "threshold": threshold, **res,
                    "assigned": assigned, "clusters": clusters, "unassigned": unassigned,
                    "total_faces": total_faces, "message": message})


@bp.route("/api/faces/assign", methods=["POST"])
def api_faces_assign():
    """얼굴 그룹이나 고른 얼굴에 이름을 붙입니다. body: {cluster_id, name} 또는 {face_ids: [...], name}"""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    name = body.get("name")
    tag_photos = body.get("tag_photos", True) is not False
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if body.get("cluster_id") is not None:
            res = _retry_locked(conn, lambda: pf.assign_cluster_to_person(
                conn, body.get("cluster_id"), name, tag_photos=tag_photos))
        elif body.get("face_ids") is not None:
            face_ids = body.get("face_ids")
            if not isinstance(face_ids, list):
                return jsonify({"error": "face_ids 는 얼굴 id 목록이어야 합니다"}), 400
            res = _retry_locked(conn, lambda: pf.assign_faces_to_person(
                conn, face_ids, name, tag_photos=tag_photos))
        else:
            return jsonify({"error": "cluster_id 또는 face_ids 가 필요합니다"}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.IntegrityError as exc:
        return jsonify({"error": f"이미 같은 이름이 있습니다: {exc}"}), 409
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/clusters/<int:cluster_id>/no-label", methods=["POST"])
def api_faces_cluster_no_label(cluster_id):
    """얼굴 그룹을 라벨링 안 함으로 둡니다 (새 사진의 같은 얼굴도 계속 제외)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.exclude_cluster_from_labeling(conn, cluster_id))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/photo/<int:photo_id>/no-label", methods=["POST", "DELETE"])
def api_faces_photo_no_label(photo_id):
    """🚫 이 사진 라벨링 안 함 — 사진 하나에 '라벨링금지' 태그를 붙이고(관리자 전용) 그 사진만
    얼굴 라벨링 대상에서 뺍니다. POST = 태그 부여 + 이름 없는 얼굴을 미분류 그룹에서 뺄요,
    DELETE = '라벨링금지' 태그 제거(다시 라벨링 대상).

    body(선택): {kind: 'cluster'|'person', group_id: int} — 지금 보고 있는 그룹의 남은 얼굴·사진 수를
    응답에 함께 담아, 대시보드가 페이지를 다시 부르지 않고 모달·카드·숫자만 제자리에서 고칠 수 있게 합니다.
    다른 사진의 얼굴이나 그룹 전체는 건드리지 않습니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    kind = body.get("kind") if body.get("kind") in ("cluster", "person") else None
    group_id = None
    if kind and body.get("group_id") is not None and not isinstance(body.get("group_id"), bool):
        try:
            group_id = int(body.get("group_id"))
        except (TypeError, ValueError):
            group_id = None
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        prow = photos_api._get_visible_photo(conn, photo_id, allow_sensitive=True)
        if prow is None:
            return jsonify({"error": "not found"}), 404
        sha = prow["sha256"]
        if request.method == "POST":
            res = _retry_locked(conn, lambda: pf.block_photo_labeling(conn, sha))
        else:
            res = _retry_locked(conn, lambda: pf.unblock_photo_labeling(conn, sha))
        stats = pf.face_stats(conn)
        payload = {"ok": True, "success": True, "photo_id": int(photo_id), "sha256": sha,
                   **res, "stats": stats}
        if kind == "cluster" and group_id is not None:
            row = conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT pf.sha256) FROM photo_faces pf "
                "WHERE pf.cluster_id = ? AND pf.person_id IS NULL AND COALESCE(pf.ignored, 0) = 0 "
                f"AND {pf.no_label_sql('pf')}", (group_id,)).fetchone()
            faces = int(row[0] or 0)
            payload.update({
                "cluster_id": group_id,
                "cluster_face_count": faces,
                "cluster_photo_count": int(row[1] or 0),
                "cluster_removed": faces == 0,
            })
        elif kind == "person" and group_id is not None:
            person_faces, person_photos = pf._person_totals(conn, group_id)
            payload.update({
                "person_id": group_id,
                "person_face_count": person_faces,
                "person_photo_count": person_photos,
            })
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify(payload)


@bp.route("/api/faces/people/<int:person_id>", methods=["PATCH"])
def api_faces_person_update(person_id):
    """사람 이름 바꾸기({name}) · 다른 사람으로 합치기({merge_into_id}) · 숨김({hidden}) · 라벨링 안 함({no_label})."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    for key in ("hidden", "no_label"):
        if key in body and not isinstance(body[key], bool):
            return jsonify({"error": f"{key} 는 true 또는 false 여야 합니다"}), 400
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if "hidden" in body:
            res = _retry_locked(conn, lambda: pf.set_person_hidden(conn, person_id, body["hidden"]))
        elif "no_label" in body:
            res = _retry_locked(conn, lambda: pf.set_person_no_label(conn, person_id, body["no_label"]))
        elif body.get("merge_into_id") is not None:
            res = _retry_locked(conn, lambda: pf.merge_people(conn, person_id, body.get("merge_into_id")))
        elif "name" in body:
            res = _retry_locked(conn, lambda: pf.rename_person(conn, person_id, body.get("name")))
        else:
            return jsonify({"error": "name, merge_into_id, hidden, no_label 중 하나가 필요합니다"}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.IntegrityError as exc:
        return jsonify({"error": f"이미 같은 이름이 있습니다: {exc}"}), 409
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/<int:face_id>/unassign", methods=["POST"])
def api_faces_unassign(face_id):
    """얼굴 하나를 지금 붙은 사람·그룹에서 떼어 미분류로 되돌립니다 (관리자 전용).
    person_id·cluster_id 를 NULL 로, ignored=0 으로 바꾸고 그 사진의 source='face' 태그를 다시 맞춥니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.unassign_face(conn, face_id))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/<int:face_id>/move", methods=["POST"])
def api_faces_move(face_id):
    """얼굴 하나를 다른 등록 인물(person_id)로 옮깁니다 (관리자 전용). body: {person_id}."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    if "person_id" not in body or body.get("person_id") is None:
        return jsonify({"error": "person_id 가 필요합니다"}), 400
    if isinstance(body.get("person_id"), bool):
        return jsonify({"error": "person_id 가 올바르지 않습니다"}), 400
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.move_face_to_person(conn, face_id, body.get("person_id")))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/<int:face_id>/ignore", methods=["POST"])
def api_faces_ignore(face_id):
    """얼굴 하나를 '얼굴 아님'으로 무시합니다 (관리자 전용).
    ignored=1, person_id=NULL, cluster_id=NULL — 그룹·사람 목록·통계에서 빠지고 다시 스캔해도 같은 자리는 되살리지 않습니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.ignore_face(conn, face_id))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/<int:face_id>/exclude", methods=["POST"])
def api_faces_exclude(face_id):
    """얼굴 하나를 지금 붙은 그룹·사람에서 제외합니다 (관리자 전용).
    person_id=NULL, cluster_id=NULL, ignored=0, cluster_excluded=1 — 미분류가 되지만 자동 묶기·다시 스캔에서도
    다시 같은 그룹으로 묶이지 않습니다. 그룹 카운트·face 태그는 즉시 다시 맞춰집니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.exclude_face_from_group(conn, face_id))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})


@bp.route("/api/faces/people/<int:person_id>", methods=["DELETE"])
def api_faces_person_delete(person_id):
    """사람을 지웁니다. 얼굴 임베딩은 남겨(person_id=NULL) 다시 묶을 수 있게 합니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db_busy()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = _retry_locked(conn, lambda: pf.delete_person(conn, person_id))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()
    _invalidate()
    return jsonify({"ok": True, "success": True, **res})
