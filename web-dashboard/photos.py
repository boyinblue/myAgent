"""대시보드 사진 탭 API (tools/photo_index.py 가 만든 photo_index.db 를 읽습니다).

민감 사진(photo_flags.sensitive = 1)은 목록·개수·썸네일·상세 어디에도 나오지 않습니다.
관리자로 로그인하면(is_admin) 2차 비밀번호 없이 show_sensitive=1 을 줄 때만 보입니다.
민감 사진만 모아 보기는 같은 권한으로 sensitive_only=1 을 함께 줍니다 (비관리자는 403 admin_required).
조건 필터의 🔒 민감 사진(has=sensitive)도 관리자만 고를 수 있습니다 (비관리자는 403 admin_required).
지정·해제는 관리자만 할 수 있습니다 (2차 비밀번호 없음).

숨김 사진(photo_flags.hidden = 1)은 민감 사진(sensitive)과 별개입니다. 기본 목록·개수·검색 어디에도 나오지 않고,
관리자가 show_hidden=1 · hidden_only=1 · has=hidden 으로 명시했을 때만 보입니다.
숨김 지정·해제는 관리자만 할 수 있습니다.
"""

import ctypes
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from flask import Blueprint, Response, has_request_context, jsonify, make_response, request, send_file, session, stream_with_context

import photo_ai
import photo_auto_dedupe
import photo_burst
import photo_diff
import photo_faces as pf
import photo_heic_pairs as heic_pairs
import photo_share
import photo_stt
import photo_dedupe
import photo_date_tags as pdt
import photo_index as pix
import photo_system_tags as pst
import swr_cache

# ⚠️ ImageFile.LOAD_TRUNCATED_IMAGES 전역 설정은 건드리지 않습니다 (기본 False 유지 — 손상 감지 보존).
#    잘린 사진 썸네일 복구는 photo_index.make_thumbnail 의 폴백만 씁니다.

PROJECT_ROOT = Path(__file__).resolve().parent.parent
THUMB_SIZES = pix.THUMB_SIZES
PER_PAGE_MAX = 200

bp = Blueprint("photos", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False, "sensitive_unlocked": lambda: False,
         "allowed_tags": lambda: []}
_mount_cache = {}
_mount_lock = threading.Lock()
_similar_cache = {}
_same_pairs_cache = {}   # 그림이 같은지 비교해 볼 쌍 (열쇠는 _similar_cache 와 같음)
_heic_count_cache = {}   # HEIC·JPG 짝 묶음 수 (비슷한 사진 정리 탭에 표시, 열쇠는 _similar_cache 와 같음)
_docs_cleanup_cache = {"key": None, "at": 0.0, "value": None}   # 📄 스크린샷·문서 감지 후보 (열쇠: 가시성 조건 + 내용 서명)
_docs_cleanup_lock = threading.Lock()
# DB 연결 설정 — busy_timeout 60초: 스캔·AI 분석·얼굴 스캔이 쓰는 동안 잠김 error(500) 대신 잠깐 기다립니다.
DB_BUSY_TIMEOUT_MS = 60000
DB_LOCK_RETRIES = 3
DB_LOCK_RETRY_DELAY = 0.35      # 초 — 잠김 시 0.35 → 0.7초 간격으로 다시 시도
_schema_ready = {}       # (DB 경로, inode) -> True (프로세스 안에서 스키마·인덱스 확인 완료)
_schema_lock = threading.RLock()
# facets·tags 캐시는 내용 서명(_data_stamp) 기준이라, 조회수·클릭수처럼 내용과 상관없는 잦은 쓰기에는 비워지지 않습니다.
# 무거운 집계가 겹쳐 들어오면 singleflight 로 한 번만 계산하고 모두 함께 기다립니다.
DATA_STAMP_TTL = 2.0        # 초 — 내용 서명을 다시 세는 최소 간격
SINGLEFLIGHT_WAIT = 60.0    # 초 — 같은 계산을 기다리는 최대 시간
# 필터 선택지·요약 숫자(facets)는 전체 표를 훑는 무거운 집계라 잠깐 재사용합니다.
# ⚠️ 기존 캐시가 있으면 TTL·내용 서명이 지나도 먼저 그 값을 바로 돌려주고(stale-while-revalidate),
#    백그라운드 스레드 하나로 새 집계를 계산해 바꿔 끼웁니다 (swr_cache). 내용 서명만 바뀐 경우
#    (스캐너·AI 처럼 무효화를 부르지 않는 쪽이 DB 를 바꿈)에도 같은 가시성·종류의 예전 값을 먼저
#    돌려줍니다. 변경 API 가 무효화한 뒤의 첫 요청만 동기 계산합니다.
_facets_cache = {}       # (가시성 조건, 내용 서명) -> (만료 시각, 집계 결과)
_facets_lock = threading.Lock()
_facets_inflight = {}    # 같은 키를 계산 중인 표시 (swr_cache._Flight)
_facets_failed = {}      # 백그라운드 갱신이 실패한 키 -> 다시 시도할 수 있는 시각
FACETS_TTL = 120         # 초
FACETS_KEEP = 8          # 캐시에 남겨 둘 항목 수
# _invalidate_caches() 가 함께 비워야 하는 다른 모듈의 캐시 (faces 가 등록)
_invalidate_hooks = []
_facets_vis_snapshot = threading.local()   # 요청 컨텍스트 없이 도는 백그라운드 facets 계산용 가시성 SQL


def register_invalidate_hook(fn):
    """사진 DB 캐시를 비울 때(_invalidate_caches) 함께 비울 함수를 등록합니다."""
    if callable(fn) and fn not in _invalidate_hooks:
        _invalidate_hooks.append(fn)


# 태그별 보기(api_photo_tags)는 태그·표지 사진 집계라 무겁습니다.
_tags_cache = {}         # (가시성 조건, 내용 서명) -> (만료 시각, 태그 목록)
_tags_lock = threading.Lock()
_tags_inflight = {}
TAGS_TTL = 120           # 초
TAGS_KEEP = 8            # 캐시에 남겨 둘 항목 수

# ---- 선호도 가중치 (노출수·클릭수·좋아요 → 베이지안 평균) ----
# 흔한 태그가 단순 합산으로 1등이 되거나, 사진 1장짜리 희귀 태그가 클릭 1번으로 100% 1등이 되지 않도록
# 전체 평균 클릭률(global_ctr) 쪽으로 끌어당기는 사전값(prior)을 더합니다.
GLOBAL_CTR_DEFAULT = 0.05    # 데이터가 거의 없을 때 쓰는 기본 클릭률
GLOBAL_CTR_MIN_SAMPLES = 10  # 유효 노출 합계가 이보다 적으면 기본 클릭률을 씁니다
TAG_PRIOR_C = 20.0           # 태그 weight 의 베이지안 사전 가중치 (노출 수 단위)
PHOTO_PRIOR_C = 10.0         # 사진 자체 weight 의 베이지안 사전 가중치
PHOTO_TAG_ALPHA = 0.5        # 최종 점수에서 태그 weight 가 차지하는 비율
PHOTO_TAG_TOP = 3            # 한 사진의 태그 중 상위 몇 개까지 평균낼지
LIKED_BONUS = 3              # 좋아요(👍) 1개를 유효 클릭 몇 개로 칠지
DISLIKED_PENALTY = 5         # 비추천(👎) 1개는 유효 클릭을 몇 개 빼는지 (좋아요보다 강한 부정 신호)
LOW_PRIORITY_FACTOR = 0.35   # 폴더 규칙 '우선순위 낮춤(low_priority)' 사진의 추천 점수 배율 (비추천보다 약한 감점)
# 태그 weight 는 전체 태그·사진을 훑어야 해서 facets 처럼 잠깐 재사용합니다.
_tag_weights_cache = {}      # (가시성 조건, 내용 서명) -> (만료 시각, {"global_ctr", "weights"})
_tag_weights_lock = threading.Lock()
_tag_weights_inflight = {}
TAG_WEIGHTS_TTL = 60         # 초
TAG_WEIGHTS_KEEP = 8
IMPRESSIONS_MAX = 500        # 한 요청에 받을 최대 사진 수
# 태그·facets 캐시의 내용 서명: 표 행 수·최대 id·내용 관련 플래그 수만 봅니다(조회수·클릭수·updated_at 은 뺌).
_DATA_STAMP_SQL = """
    SELECT (SELECT COUNT(*) FROM photos), (SELECT COALESCE(MAX(id), 0) FROM photos),
           (SELECT COUNT(*) FROM photo_files), (SELECT COALESCE(MAX(id), 0) FROM photo_files),
           (SELECT COUNT(*) FROM photo_tags), (SELECT COALESCE(MAX(rowid), 0) FROM photo_tags),
           (SELECT COUNT(*) FROM photo_flags WHERE sensitive = 1),
           (SELECT COUNT(*) FROM photo_flags WHERE hidden = 1),
           (SELECT COUNT(*) FROM photo_flags WHERE liked = 1),
           (SELECT COUNT(*) FROM photo_flags WHERE low_priority = 1),
           (SELECT COUNT(*) FROM photo_ai WHERE caption IS NOT NULL),
           (SELECT COUNT(*) FROM media)
"""
_data_stamp_cache = {"path": None, "at": 0.0, "value": None}
_data_stamp_lock = threading.Lock()

SENSITIVE_SQL = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.sensitive = 1)"
HIDDEN_SQL = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.hidden = 1)"
# 살아 있는 파일 행이 하나라도 있는지 / 스캔에서 사라져 missing = 1 로 남은 파일 행이 있는지
LIVE_FILE_SQL = "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"
# 현재 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일 행인지 (photo_files 행 별칭 f 기준).
# 되돌리지 않았고(restored_at IS NULL) 완전히 지우지도 않은(purged_at IS NULL) 행만 — 정상 정리(manual·gif·duplicate·similar·heic)로
# 휴지통(.photo_trash)에 옮긴 파일입니다. 완전 삭제(purged_at) 뒤에는 파일이 실제로 없어진 것이라 다시 missing(Disconnected)으로 봅니다.
# · reason='trim' 은 동영상 자르기(원본 교체) 때 옛 원본(다른 sha256)을 정리함에 보관만 하는 백업 행입니다.
#   같은 photo_id·media_id·rel_path 가 유지된 채 살아 있는 새 파일(missing = 0)로 교체되므로, 이 백업 행을 활성 정리함으로
#   세면 상세보기의 살아 있는 파일이 '(휴지통에 있음)'으로 잘못 표시됩니다 — trim 백업 행은 제외합니다.
# · 정리함으로 옮긴 파일 행은 trash_files 가 missing = 1 로 표시합니다. missing = 0 인 살아 있는 행은 정리함 파일이 아닙니다.
IN_ACTIVE_TRASH_SQL = (
    "EXISTS (SELECT 1 FROM photo_trash t WHERE t.photo_id = f.photo_id AND t.media_id = f.media_id"
    " AND t.rel_path = f.rel_path AND t.restored_at IS NULL AND t.purged_at IS NULL"
    " AND COALESCE(t.reason, '') != 'trim' AND COALESCE(f.missing, 0) = 1)")
NOT_IN_ACTIVE_TRASH_SQL = f"NOT {IN_ACTIVE_TRASH_SQL}"
# 스캔에서 사라져 missing = 1 로 남았어도, 활성 정리함(photo_trash)에 있는 파일은 정상 정리한 파일이라
# Disconnected / 사라진 파일(로컬에 없는 파일)로 세지 않습니다
MISSING_FILE_SQL = (
    "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 1"
    f" AND {NOT_IN_ACTIVE_TRASH_SQL})")
MISSING_FILTER_VALUES = ("missing", "disconnected")
# ⚠️ 미리보기 없음 · 손상 사진: 인덱서가 파일을 읽지 못해 photos.error 에 실패 사유를 남긴 사진
# (NULL · 빈 문자열 · 공백만 있는 값은 오류가 없는 것으로 봅니다 — SQLite TRIM 은 기본으로 스페이스만 지우므로 탭·줄바뀜도 포함)
ERROR_PHOTO_SQL = "TRIM(COALESCE(p.error, ''), ' ' || char(9) || char(13) || char(10)) != ''"
# 🏷️ 파일손상 정형 태그 — photos.error 가 있는 사진은 자동으로 붙고(source='system'), 수동으로 붙인 사진도
# 조건 필터(has=error)와 facets.error_count 에 함께 포함합니다. '손상' AI 태그는 여기 포함하지 않습니다!
_DAMAGED_TAG_IN = pst.sql_in_list(pst.tag_variants(pst.TAG_DAMAGED))
DAMAGED_PHOTO_SQL = (f"({ERROR_PHOTO_SQL} OR EXISTS (SELECT 1 FROM photo_tags dtag WHERE dtag.sha256 = p.sha256 "
                     f"AND dtag.tag IN ({_DAMAGED_TAG_IN})))")
ROTATION_SQL = "COALESCE((SELECT fl.rotation FROM photo_flags fl WHERE fl.sha256 = p.sha256), 0)"
# ✂️ 비파괴 크롭 · 🔲 강조 박스 (photo_flags 에 정규화 좌표 JSON 으로만 저장 — 원본 파일·sha256 불변)
CROP_SQL = "(SELECT fl.crop_json FROM photo_flags fl WHERE fl.sha256 = p.sha256)"
HIGHLIGHTS_SQL = "(SELECT fl.highlights_json FROM photo_flags fl WHERE fl.sha256 = p.sha256)"
SIMILAR_FILTER_DISTANCE = 6   # '비슷한 사진 있음' 필터 기준 (비슷한 사진 화면의 기본값과 같음)
# 최근 업데이트: 파일이 외장하드에 들어오거나 옮겨지거나 이름이 바뀐 때 (파일 ctime) 가 최근인 것부터
UPDATED_SQL = ("(SELECT MAX(fu.changed_at) FROM photo_files fu WHERE fu.photo_id = p.id AND fu.missing = 0) DESC, p.id DESC")
# 최근 업로드순(대시보드 기본 정렬): 사진이 이 보관함에 처음 등록된 시각(first_indexed_at)이 최근인 것부터.
# 업로드(아이폰 앱·대시보드 업로드)·USB 복사·스캔 모두 사진을 등록할 때 이 값을 채웁니다.
# 값이 비어 있는 옛 행은 살아 있는 파일이 처음 보인 시각(first_seen_at)으로, 그것도 없으면 id 내림차순으로 이어집니다.
UPLOADED_SQL = ("COALESCE(p.first_indexed_at, (SELECT MAX(fu.first_seen_at) FROM photo_files fu "
                "WHERE fu.photo_id = p.id AND fu.missing = 0), '') DESC, p.id DESC")
# 파일명순 정렬 기준: 사진의 대표 파일 이름 — 목록이 파일 이름으로 보여 주는 것과 같이 살아 있는 파일 중 id 가 가장 작은 행
# (살아 있는 파일이 없으면 missing 행, 파일 행이 아예 없으면 빈 문자열)
FILE_NAME_SQL = ("COALESCE((SELECT COALESCE(f.file_name, f.rel_path) FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0 ORDER BY f.id LIMIT 1), "
                 "(SELECT COALESCE(f.file_name, f.rel_path) FROM photo_files f WHERE f.photo_id = p.id ORDER BY f.id LIMIT 1), '')")
# 같은 촬영 시각(초 단위) 등률일 때 파일 이름 자연 숫자 순 (IMG_4664 < IMG_4665_1 < IMG_4666_1 < IMG_99 < IMG_100)
NATURAL_FILE_NAME_SQL = f"natural_key({FILE_NAME_SQL})"
LIKED_SQL = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.liked = 1)"
DISLIKED_SQL = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.disliked = 1)"
LOW_PRIORITY_SQL = "EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 AND fl.low_priority = 1)"
# 하루씩 보기 대표 사진이 '사람이 찍힌 사진'을 먼저 고르도록 쓰는 태그 목록 (photo_ai.PERSON_TAGS 와 같은 기준)
_PERSON_TAG_SQL_LIST = ",".join("'" + t.replace("'", "''") + "'" for t in sorted(photo_ai.PERSON_TAGS))


def register_photo_routes(app, is_authenticated, is_admin, sensitive_unlocked, allowed_tags=None):
    _auth["sensitive_unlocked"] = sensitive_unlocked
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    _auth["allowed_tags"] = allowed_tags or (lambda: [])
    app.register_blueprint(bp)


DB_BUSY_MESSAGE = "다른 백그라운드 작업(스캔/AI/얼굴 분석)이 DB를 사용 중입니다. 잠시 후 다시 시도해 주세요."


def _is_db_locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def with_db_retry(conn, fn, **kwargs):
    """사진 DB 공용 재시도 래퍼 — 잠김(locked/busy)이면 지수 백오프로 다시 시도합니다."""
    return pix.with_db_retry(conn, fn, **kwargs)


def _db_busy_response(exc):
    """DB 잠김·기타 SQLite 오류 → HTML 500 대신 JSON 503 (대시보드가 다시 시도·안내할 수 있게)."""
    if _is_db_locked(exc):
        return jsonify({"error": DB_BUSY_MESSAGE, "code": "db_busy", "detail": str(exc)}), 503
    return jsonify({"error": f"사진 DB 오류가 발생했습니다. 잠시 후 다시 시도해 주세요. ({exc})",
                    "code": "db_error", "detail": str(exc)}), 503


@bp.errorhandler(sqlite3.OperationalError)
def _handle_sqlite_operational(exc):
    return _db_busy_response(exc)


@bp.errorhandler(sqlite3.DatabaseError)
def _handle_sqlite_error(exc):
    return _db_busy_response(exc)


@bp.errorhandler(OSError)
def _handle_os_error(exc):
    return jsonify({"error": f"사진 저장소에 접근하지 못했습니다. 매체 연결을 확인해 주세요. ({exc})",
                    "code": "storage_error"}), 503


# 대시보드 요청이 기대하는 표·컬럼·인덱스 (없으면 예전 DB 로 보고 그때만 스키마를 만듭니다).
SCHEMA_REQUIRED_TABLES = ("media", "photos", "photo_files", "photo_flags", "photo_similar_pairs", "photo_trash",
                          "photo_ai", "photo_tags", "photo_links", "day_tags", "day_summaries", "photo_auto_log",
                          "hidden_folder_rules", "sensitive_review_dismissed", "auto_unmarked_dismissed",
                          "people", "photo_faces", "gemini_usage_log", "photo_history", "photo_person_hidden",
                          "date_tag_rules", "photo_voice_notes", "photo_pair_checks")
SCHEMA_REQUIRED_COLUMNS = {
    "photos": ("phash_variants", "sharpness", "clipped_ratio", "brightness", "media_type", "duration",
               "video_codec", "subtitle", "subtitle_model", "subtitle_error", "subtitle_at"),
    "photo_flags": ("rotation", "liked", "disliked", "view_count", "click_count", "hidden", "low_priority", "user_title",
                    "crop_json", "highlights_json"),
    "photo_ai": ("hints", "comment", "location"),
    "hidden_folder_rules": ("action",),
    "photo_faces": ("ignored", "source", "updated_at", "cluster_excluded"),
    "people": ("hidden", "no_label"),
    "photo_history": ("sha256",),
}


def _schema_is_current(conn):
    """읽기 전용 점검: 이 DB 에 대시보드가 쓰는 표·컬럼·인덱스가 다 있나."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not set(SCHEMA_REQUIRED_TABLES) <= tables:
        return False
    for table, cols in SCHEMA_REQUIRED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not set(cols) <= have:
            return False
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    return set(pix.SCHEMA_INDEXES) <= indexes


def _ensure_schema(conn, db_path):
    """스키마·인덱스가 갖춰졌는지 확인하고, 빠진 것이 있을 때만 쓰기(DDL)를 합니다.
    여러 스레드가 처음 동시에 부르면 lock 으로 한 번만 실행합니다 — 예전에는 두 스레드가
    동시에 ALTER TABLE 을 해 'duplicate column name' OperationalError(500) 가 났습니다."""
    try:
        key = (str(db_path), os.stat(db_path).st_ino)
    except OSError:
        key = (str(db_path), 0)
    if _schema_ready.get(key):
        return
    with _schema_lock:
        if _schema_ready.get(key):
            return
        for attempt in range(DB_LOCK_RETRIES):
            try:
                if not _schema_is_current(conn):
                    conn.executescript(pix.SCHEMA)
                    pix.migrate(conn)
                _schema_ready[key] = True
                return
            except sqlite3.OperationalError as exc:
                if not _is_db_locked(exc) or attempt >= DB_LOCK_RETRIES - 1:
                    raise
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                time.sleep(DB_LOCK_RETRY_DELAY * (attempt + 1))


def _tune_connection(conn, db_path=None):
    """모든 DB 연결에 잠김 대기·WAL·캐시 설정을 겁니다 (실패해도 요청을 막지 않음)."""
    try:
        conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -8000")
        conn.execute("PRAGMA temp_store = MEMORY")
    except sqlite3.Error:
        pass
    if db_path is not None:
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.Error:
            pass


def _db():
    cfg = pix.load_config()
    db_path = cfg["db_path"]
    if not Path(db_path).exists():
        return None, cfg
    conn = sqlite3.connect(str(db_path), timeout=DB_BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    _tune_connection(conn, db_path)
    pix.register_functions(conn)
    conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
    try:
        _ensure_schema(conn, db_path)
    except Exception:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise
    return conn, cfg


def _json_object():
    """요청 JSON 본문이 객체(dict)일 때만 돌려주고, 아니면 빈 dict. (배열·문자열 본문으로 .get 이 AttributeError 500 내지 않게)"""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _unauthorized():
    return jsonify({"error": "Unauthorized"}), 403


# 열람(GET)은 로그인한 사람 누구나, 열람 외의 변경·쓰기·삭제·실행은 관리자만 (서버가 최종으로 지키는 권한)
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _show_sensitive():
    """민감 사진 함께 보기 (관리자 전용). 2차 비밀번호는 없어졌고 관리자 로그인(is_admin)만 있으면 됩니다.
    show_sensitive=1 이나 민감 사진만 보기(sensitive_only=1)·조건 필터(has=sensitive) 요청이면 포함합니다."""
    if not has_request_context() or not _auth["is_admin"]():
        return False
    return (request.args.get("show_sensitive") == "1"
            or request.args.get("sensitive_only") == "1"
            or _filters_sensitive())


def _search_includes_locked_sensitive():
    """관리자가 검색어(q=...)로 찾을 때는 민감 사진도 목록에 함께 넣습니다.
    목록에는 흐린 미리보기(/api/photos/<id>/blurred)와 locked_sensitive=true 로만 내려가고,
    클릭해 상세보기를 열 때만 show_sensitive=1 로 선명하게 봅니다. 비관리자·일반 목록에는 들어가지 않습니다."""
    if not has_request_context() or not _auth["is_admin"]():
        return False
    if _show_sensitive():
        return False
    return bool((request.args.get("q") or "").strip())


def _filters_sensitive():
    """조건 필터(has)에 🔒 민감 사진(sensitive)이 들어 있는지. 이 조건은 관리자만 쓸 수 있습니다."""
    return "sensitive" in [c.strip() for c in (request.args.get("has") or "").split(",")]


def _show_hidden():
    """관리자가 숨김 사진도 함께 보기(show_hidden=1)를 요청했을 때. 민감 사진과 달리 2차 비밀번호는 필요 없습니다."""
    if not has_request_context():
        return False
    return request.args.get("show_hidden") == "1" and _auth["is_admin"]()


def _filters_hidden():
    """조건 필터(has)에 🙈 숨김 사진(hidden)이 들어 있는지. 관리자만 쓸 수 있습니다."""
    if not has_request_context():
        return False
    return "hidden" in [c.strip() for c in (request.args.get("has") or "").split(",")]


def _hidden_visible():
    """이번 요청에서 숨김 사진을 보여 줄지 (관리자가 숨김 보기를 명시했을 때만)."""
    if not has_request_context():
        return False
    if _show_hidden():
        return True
    return bool(_auth["is_admin"]() and (_filters_hidden() or request.args.get("hidden_only") == "1"))


def _hidden_vis_sql():
    """이번 요청에서 숨김 사진을 보여 줄지(1=1) 뺄지(NOT HIDDEN_SQL).
    관리자가 show_hidden=1 · has=hidden · hidden_only=1 로 명시했을 때만 보입니다 (2차 비밀번호 없음).
    비관리자의 show_hidden=1 은 그냥 무시하고 숨김 사진을 계속 뺍니다."""
    if not has_request_context():
        return f"NOT {HIDDEN_SQL}"
    return "1=1" if _hidden_visible() else f"NOT {HIDDEN_SQL}"


def _hidden_forbidden():
    """hidden_only=1 · has=hidden 요청은 관리자만. 비관리자는 403 admin_required (sensitive_locked 아님)."""
    if not has_request_context():
        return None
    if (request.args.get("hidden_only") == "1" or _filters_hidden()) and not _auth["is_admin"]():
        return _admin_required()
    return None


def _filters_missing():
    """조건 필터(has)에 로컬에 없는 파일(missing · disconnected)이 들어 있는지. 관리자만 쓸 수 있습니다."""
    if not has_request_context():
        return False
    values = [c.strip() for c in (request.args.get("has") or "").split(",")]
    return any(v in MISSING_FILTER_VALUES for v in values)


def _missing_forbidden():
    """has=missing(또는 disconnected) 요청은 관리자만. 비관리자는 403 admin_required."""
    if not has_request_context():
        return None
    if _filters_missing() and not _auth["is_admin"]():
        return _admin_required()
    return None


def _sensitive_forbidden():
    """sensitive_only=1 · has=sensitive 요청은 관리자만 (2차 비밀번호 없음). 비관리자는 403 admin_required."""
    if not has_request_context():
        return None
    if (request.args.get("sensitive_only") == "1" or _filters_sensitive()) and not _auth["is_admin"]():
        return _admin_required()
    return None


def _search_tags():
    """이번 요청에서 비관리자에게 허용된 사진 태그 목록. 관리자이거나 제한이 없으면 [] (기존 동작 유지).
    관리자(role=admin)는 allowed_tags 가 저장돼 있어도 항상 전체 열람입니다."""
    if not has_request_context():
        return []
    try:
        if _auth["is_admin"]():
            return []
        raw = _auth.get("allowed_tags", lambda: [])() or []
    except Exception:
        # 허용 태그를 확인하지 못하면 아무 사진도 보여 주지 않는 쪽으로 막습니다
        return ["\x00allowed_tags_unavailable\x00"]
    out = []
    for t in raw:
        value = str(t or "").replace("\x00", "").strip().lower()
        if value and value not in out:
            out.append(value)
    return out


def _allowed_tags_sql(alias="p"):
    """비관리자에게 허용 사진 태그가 설정돼 있으면, 그 태그가 하나 이상 붙은 사진만 허용하는 EXISTS 조건.
    비어 있으면 '' (제한 없음 — 예전과 같은 전체 열람). 태그는 정규화·이스케이프된 SQL 문자열 리터럴로 넣습니다."""
    tags = _search_tags()
    if not tags:
        return ""
    literals = ",".join("'" + t.replace("'", "''") + "'" for t in tags)
    return (f"EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.sha256 = {alias}.sha256 "
            f"AND LOWER(pt.tag) IN ({literals}))")


def _visibility_clause(allow_locked_sensitive=False):
    """이번 요청에서 볼 수 있는 사진 조건: 민감 사진(잠금 풀렸을 때만) + 숨김 사진(관리자가 명시했을 때만)
    + 비관리자의 허용 사진 태그(allowed_tags).
    allow_locked_sensitive=True 는 관리자 검색(q=...) 목록에서만 — 민감 사진을 흐린 카드(locked_sensitive)로 보여 줍니다."""
    clauses = []
    if not _show_sensitive() and not allow_locked_sensitive:
        clauses.append(f"NOT {SENSITIVE_SQL}")
    clauses.append(_hidden_vis_sql())
    allowed = _allowed_tags_sql("p")
    if allowed:
        clauses.append(allowed)
    return " AND ".join(clauses)


def _vis_join_clause(alias="fl"):
    """photo_flags 를 LEFT JOIN(alias) 한 쿼리에서 쓰는 가시성 조건 — 상관 EXISTS 대신 조인으로
    같은 결과를 적은 비용으로 구합니다(커버링 인덱스 idx_photo_flags_cov 사용).
    비관리자 허용 태그 제한도 같은 위치에 강제합니다."""
    clauses = []
    if not _show_sensitive():
        clauses.append(f"COALESCE({alias}.sensitive, 0) = 0")
    if not _hidden_visible():
        clauses.append(f"COALESCE({alias}.hidden, 0) = 0")
    allowed = _allowed_tags_sql("p")
    if allowed:
        clauses.append(allowed)
    return " AND ".join(clauses) or "1=1"


def forget_mounts():
    """디스크를 켜거나 끈 뒤 연결 상태를 바로 다시 보게 합니다."""
    with _mount_lock:
        _mount_cache.clear()


MOUNT_TTL = 60   # 매체 연결 상태 캐시 유지 시간(초)


def _media_config_map(cfg):
    """config.json 의 photo_index.media 를 이름 → 매체 설정 딕셔너리로."""
    out = {}
    for m in ((cfg or {}).get("media") or []):
        if isinstance(m, dict) and m.get("name"):
            out[m["name"]] = m
    return out


def _media_root(cfg, media_row, fresh=False):
    """매체가 지금 연결돼 있으면 루트 경로, 아니면 None.
    cfg 의 media 에 없는 매체는 이 함수로 알 수 없으므로 None 을 돌려줍니다(연결 여부 판단은 _media_connected_map 가 함).
    fresh=True 면 캐시를 건너뛰고 지금 상태를 새로 확인합니다 (사진 상세의 정확한 표시용)."""
    name = media_row["name"]
    m = _media_config_map(cfg).get(name)
    if not m:
        return None
    key = (name, str(m.get("path") or ""), str(m.get("fs_uuid") or ""))
    now = time.time()
    with _mount_lock:
        hit = _mount_cache.get(key)
        if not fresh and hit and hit[0] > now:
            return hit[1]
    try:
        ok, _, _ = pix.check_medium(m)
        root = Path(m["path"]).resolve() if ok and m.get("path") else None
    except (OSError, ValueError, subprocess.SubprocessError):
        root = None   # 매체가 빠졌거나 접근 권한·경로 문제 — 연결 해제로 보고 계속 진행합니다 (500 금지)
    with _mount_lock:
        _mount_cache[key] = (now + MOUNT_TTL, root)
    return root


def _media_connected_map(cfg, names, fresh=False):
    """매체 이름별 연결 여부 {name: bool}. 목록에서는 매체 단위로만 확인합니다 (사진마다 os.path.exists 를 하지 않음).
    config.media 에 없는 매체는 연결 여부를 판단할 근거가 없으므로 True 로 봅니다 (설정 밖 매체·테스트 호환)."""
    wanted = [n for n in dict.fromkeys(names or []) if n]
    if not wanted:
        return {}
    cfg_map = _media_config_map(cfg)
    out = {}
    for name in wanted:
        if name not in cfg_map:
            out[name] = True
        else:
            out[name] = _media_root(cfg, {"name": name}, fresh=fresh) is not None
    return out


def _media_unmounted_clause(conn, cfg):
    """연결 해제된 매체에만 살아 있는 파일(missing = 0)이 있는 사진 조건 (SQL, params).
    연결 해제된 매체가 없으면 (None, []). 목록 필터(has=missing · has=disconnected)용입니다."""
    if conn is None or cfg is None:
        return None, []
    rows = conn.execute("SELECT id, name FROM media").fetchall()
    ok = _media_connected_map(cfg, [r["name"] for r in rows])
    unmounted_ids = [r["id"] for r in rows if not ok.get(r["name"], True)]
    if not unmounted_ids:
        return None, []
    marks = ",".join("?" * len(unmounted_ids))
    # 살아 있는 행이 있지만, 연결된 매체(missing = 0 이면서 unmounted_ids 밖의 media_id)에 있는 행이 하나도 없는 사진
    clause = (f"({LIVE_FILE_SQL} AND NOT EXISTS (SELECT 1 FROM photo_files fc "
              f"WHERE fc.photo_id = p.id AND fc.missing = 0 AND fc.media_id NOT IN ({marks})))")
    return clause, list(unmounted_ids)


def keyword_where(text):
    """검색어 하나의 조건과 바인딩 값: 파일 경로, LLM 분석 설명·사진 속 글자, 키워드, 사람이 쓴 설명, 동영상 자막,
    관련 링크 제목·주소에서 찾습니다. 대시보드 검색(q)과 아이폰 앱 검색이 함께 씁니다."""
    return ("""(EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0 AND f2.rel_path LIKE ?)
                 OR EXISTS (SELECT 1 FROM photo_ai ai WHERE ai.sha256 = p.sha256
                            AND (ai.caption LIKE ? OR ai.text_in_image LIKE ? OR ai.location LIKE ?))
                 OR EXISTS (SELECT 1 FROM photo_tags t WHERE t.sha256 = p.sha256 AND t.tag LIKE ?)
                 OR EXISTS (SELECT 1 FROM photo_flags fq WHERE fq.sha256 = p.sha256 AND fq.note LIKE ?)
                 OR EXISTS (SELECT 1 FROM photo_links lq WHERE lq.sha256 = p.sha256
                            AND (lq.title LIKE ? OR lq.url LIKE ?))
                 OR p.subtitle LIKE ?)""", [f"%{text}%"] * 9)


def _filters(ignore_year=False, conn=None, cfg=None, ignore_month=False):
    where, params = [], []
    a = request.args
    unmounted_clause, unmounted_params = (None, [])
    wants_missing = any(c.strip() in MISSING_FILTER_VALUES for c in (a.get("has") or "").split(","))
    if wants_missing:
        unmounted_clause, unmounted_params = _media_unmounted_clause(conn, cfg)
    if a.get("year") and not ignore_year:
        if a["year"] == "none":
            where.append("p.taken_at IS NULL")
        else:
            where.append("substr(p.taken_at, 1, 4) = ?")
            params.append(a["year"])
    if a.get("month") and not ignore_month:
        where.append("substr(p.taken_at, 6, 2) = ?")
        params.append(a["month"].zfill(2))
    if a.get("camera"):
        if a["camera"] == "none":
            where.append("p.camera_model IS NULL")
        else:
            where.append("p.camera_model = ?")
            params.append(a["camera"])
    if a.get("media"):
        try:
            media_id = int(a["media"])
        except (TypeError, ValueError):
            media_id = None   # 숫자가 아닌 매체 값은 무시합니다 (500 금지)
        if media_id is not None:
            where.append("EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0 AND f2.media_id = ?)")
            params.append(media_id)
    if a.get("folder"):
        where.append("EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0 AND f2.rel_path LIKE ? ESCAPE '\\')")
        folder = a["folder"].rstrip("/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(folder + "/%")
    if a.get("q"):
        clause, values = keyword_where(a["q"])
        where.append(clause)
        params += values
    if a.get("tag"):
        # 태그 필터: 보통 소문자로 저장된 태그를 커버링 인덱스에서 바로 뽑습니다.
        # 정형 시스템 태그는 정식 이름과 별칭(예: '라벨링금지' → '인물라벨링금지')을 모두 같은 태그로 봅니다.
        # 사람 이름 태그(source='face', 예: 'Person A')는 대소문자가 그대로 저장되므로 LOWER 로도 찾고,
        # 같은 이름의 등록 인물(face) 사진도 함께 찾습니다 (사진 뷰어의 인물 이름 클릭 → 인물 태그 보기).
        raw_tag = a["tag"].strip()
        if pst.is_system_tag(raw_tag):
            variants = pst.tag_variants_lower(raw_tag)
            tag_l = pst.normalize_tag(raw_tag).lower()
        else:
            variants = (pst.clean_tag(raw_tag),)
            tag_l = raw_tag.lower()
        vmarks = ",".join("?" * len(variants))
        where.append(f"(p.sha256 IN (SELECT sha256 FROM photo_tags WHERE tag = ?)"
                     f" OR p.sha256 IN (SELECT sha256 FROM photo_tags WHERE LOWER(tag) IN ({vmarks}))"
                     " OR p.sha256 IN (SELECT pf2.sha256 FROM photo_faces pf2 JOIN people pe ON pe.id = pf2.person_id"
                     " WHERE LOWER(pe.name) = ? AND COALESCE(pf2.ignored, 0) = 0 AND pe.no_label = 0))")
        params += [tag_l, *variants, tag_l]
    if a.get("album") and conn is not None:
        import photo_albums   # photo_albums 가 이 모듈을 불러오므로 여기서 늦게 부릅니다
        clause, values = photo_albums.topic_where(conn, a["album"])
        where.append(clause)
        params += values
    # 날짜 범위 (YYYY-MM-DD). 촬영일이 없으면 파일 이름·수정일로 짐작한 날짜로 찾습니다.
    for key, op in (("from", ">="), ("to", "<=")):
        v = (a.get(key) or "").strip()
        if v:
            try:
                v = datetime.strptime(v, "%Y-%m-%d").date().isoformat()
            except ValueError:
                continue
            where.append(f"{pix.PHOTO_DAY_SQL} {op} ?")
            params.append(v)
    if a.get("dir") is not None and ":" in a.get("dir", ""):
        # 정확히 그 폴더 바로 아래 파일 (하위 폴더 제외). 값: "<media_id>:<폴더>" (매체 루트는 "<media_id>:")
        mid, _, d = a["dir"].partition(":")
        d = d.strip("/")
        if mid.isdigit():
            if d:
                esc = d.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                where.append("EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0 AND f2.media_id = ? "
                             "AND f2.rel_path LIKE ? ESCAPE '\\' AND f2.rel_path NOT LIKE ? ESCAPE '\\')")
                params += [int(mid), esc + "/%", esc + "/%/%"]
            else:
                where.append("EXISTS (SELECT 1 FROM photo_files f2 WHERE f2.photo_id = p.id AND f2.missing = 0 AND f2.media_id = ? "
                             "AND f2.rel_path NOT LIKE '%/%')")
                params.append(int(mid))
    if a.get("type") in ("image", "video"):
        where.append("COALESCE(p.media_type, 'image') = ?")
        params.append(a["type"])
    # 🎬 동영상 탭 방향 필터: 세로(height > width) · 가로(width > height). 크기를 모르는 사진은 어느 쪽도 아닙니다
    if a.get("orientation") == "portrait":
        where.append("p.height > p.width")
    elif a.get("orientation") == "landscape":
        where.append("p.width > p.height")
    if a.get("liked") == "1":
        where.append(LIKED_SQL)
    if a.get("disliked") == "1":
        where.append(DISLIKED_SQL)
    # 조건 필터 (여러 개를 쉼표로): no_tags 태그 없음, no_caption 설명 없음 (AI 설명도 사람이 쓴 설명도 없음),
    # no_ai AI 이미지 분석 결과(caption) 없음 (사람이 쓴 설명·오류 난 미완료 사진은 포함),
    # ai_generated 'AI생성' 태그가 붙은 사진·동영상(출처 무관: ai·user·system),
    # duplicate 같은 사진이 여러 곳에 있음, similar 비슷한 사진이 있음, no_date 촬영일 없음, sensitive 민감 사진
    for cond in (c.strip() for c in (a.get("has") or "").split(",")):
        if not cond:
            continue
        if cond == "no_tags":
            where.append("NOT EXISTS (SELECT 1 FROM photo_tags t WHERE t.sha256 = p.sha256)")
        elif cond == "no_caption":
            where.append("NOT EXISTS (SELECT 1 FROM photo_ai ai WHERE ai.sha256 = p.sha256 AND ai.caption IS NOT NULL) "
                         "AND NOT EXISTS (SELECT 1 FROM photo_flags fn WHERE fn.sha256 = p.sha256 AND TRIM(COALESCE(fn.note, '')) != '')")
        elif cond == "no_ai":
            # AI 이미지 분석(caption)이 없는 사진만. 오류로 caption 이 NULL 인 미완료 행·사람이 쓴 메모만 있는 사진도 포함됩니다
            where.append("NOT EXISTS (SELECT 1 FROM photo_ai ai WHERE ai.sha256 = p.sha256 AND ai.caption IS NOT NULL)")
        elif cond == "ai_generated":
            # 🤖 AI 생성 사진·동영상: 'AI생성' 태그(별칭 포함)가 붙은 사진만 (태그 출처 ai·user·system 모두)
            where.append(
                "EXISTS (SELECT 1 FROM photo_tags ait WHERE ait.sha256 = p.sha256 "
                f"AND ait.tag IN ({pst.sql_in_list(pst.tag_variants(pst.TAG_AI_GENERATED))}))"
            )
        elif cond == "duplicate":
            where.append("(SELECT COUNT(*) FROM photo_files fd WHERE fd.photo_id = p.id AND fd.missing = 0) > 1")
        elif cond == "similar":
            where.append(f"""(EXISTS (SELECT 1 FROM photo_similar_pairs sp WHERE sp.a = p.id AND sp.distance <= {SIMILAR_FILTER_DISTANCE})
                              OR EXISTS (SELECT 1 FROM photo_similar_pairs sp WHERE sp.b = p.id AND sp.distance <= {SIMILAR_FILTER_DISTANCE}))""")
        elif cond == "no_date":
            where.append("p.taken_at IS NULL")
        elif cond == "sensitive":
            where.append(SENSITIVE_SQL)   # 권한(관리자)은 api_photos·api_photo_geo 가 먼저 확인합니다
        elif cond == "hidden":
            where.append(HIDDEN_SQL)      # 권한(관리자)은 api_photos·api_photo_neighbors·api_photo_geo·api_photo_days 가 먼저 확인합니다
        elif cond == "error":
            # ⚠️ 미리보기 없음 · 손상: 이미지·동영상을 읽지 못한 사진 (photos.error) + 수동 '파일손상' 태그 사진
            where.append(DAMAGED_PHOTO_SQL)
        elif cond == "missing":
            # 사라진 파일 행(missing = 1)이 있거나, 매체가 연결 해제되어 지금 원본을 열 수 없는 사진
            if unmounted_clause:
                where.append(f"({MISSING_FILE_SQL} OR {unmounted_clause})")
                params += unmounted_params
            else:
                where.append(MISSING_FILE_SQL)   # 권한(관리자)은 api_photos·api_photo_neighbors·api_photo_geo·api_photo_days 가 먼저 확인합니다
        elif cond == "disconnected":
            # 살아 있는 원본이 하나도 없는 사진 (사라진 파일 행만 남음 · 또는 매체가 연결 해제되어 열 수 없음)
            if unmounted_clause:
                where.append(f"(({MISSING_FILE_SQL} AND NOT {LIVE_FILE_SQL}) OR {unmounted_clause})")
                params += unmounted_params
            else:
                where.append(f"({MISSING_FILE_SQL} AND NOT {LIVE_FILE_SQL})")
        elif cond == "unviewed":
            # 👀 한 번도 못 본 사진 — 목록 노출(view_count)·상세 열기(click_count) 기록이 모두 없음
            # (권한 게이트 불필요: _photo_list_where 의 _visibility_clause·allowed_tags 가 그대로 적용됩니다)
            where.append("NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256 "
                         "AND (COALESCE(fl.view_count, 0) > 0 OR COALESCE(fl.click_count, 0) > 0))")
    if a.get("gps") == "1":
        where.append("p.gps_latitude IS NOT NULL")
    return where, params


_LABEL_SKIP_TAGS = set(photo_ai.CATEGORIES) | set(photo_ai.PEOPLE)
_DIR_DATE_PREFIX = re.compile(r"^\d{4,8}[_\-. ]+")


def _label_from(note, rel_path, tags=None, user_title=None):
    """썸네일에 붙일 짧은 제목: 사람이 직접 붙인 제목 → 사람이 쓴 설명 첫 줄 → 뜻 있는 폴더 이름 (앞 날짜 뗌) → 첫 키워드."""
    if user_title and str(user_title).strip():
        return {"text": str(user_title).strip()[:40], "kind": "title"}
    if note and note.strip():
        line = note.strip().splitlines()[0].strip()
        return {"text": line[:40], "kind": "note"}
    if rel_path:
        for d in reversed(rel_path.split("/")[:-1]):
            d = d.strip()
            if photo_ai._descriptive_dir(d):
                text = _DIR_DATE_PREFIX.sub("", d).replace("_", " ").strip() or d
                return {"text": text[:40], "kind": "folder"}
    for tag in tags or ():
        if tag not in _LABEL_SKIP_TAGS:
            return {"text": tag, "kind": "tag"}
    return None


def _photo_label(conn, sha256, rel_path):
    """한 장만 볼 때 쓰는 제목 (목록은 _photo_summaries 가 한꺼번에 읽습니다)."""
    row = conn.execute("SELECT note, user_title FROM photo_flags WHERE sha256 = ?", (sha256,)).fetchone()
    tags = [t for (t,) in conn.execute(
        "SELECT tag FROM photo_tags WHERE sha256 = ? ORDER BY source = 'user' DESC, rowid", (sha256,))]
    return _label_from(row[0] if row else None, rel_path, tags, row[1] if row else None)


BATCH_IN = 400   # IN (...) 에 한 번에 넣을 ID 수 (SQLite 바인드 변수 한도보다 넉넉히 작게)


def _chunks(seq, size=BATCH_IN):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _row_get(row, key, default=None):
    """sqlite3.Row·dict 에서 없는 컬럼은 기본값으로 (예전 DB·테스트의 좁은 SELECT 도 안전하게)."""
    try:
        return row[key] if key in row.keys() else default
    except (AttributeError, TypeError, IndexError):
        return default


def _photo_summaries(conn, rows, admin, weights=None, cfg=None):
    """목록에 쓸 요약을 사진 묶음 단위로. 사진마다 3번씩(파일·설명·태그) 조회하던 것을 묶음당 3번으로 줄입니다.
    결과는 _photo_summary 와 같습니다 (SUMMARY_SELECT 행을 받습니다). weights 를 주면 항목에 추천 점수를 담습니다.
    cfg 를 주면 매체 연결 상태(매체 단위 · 60초 캐시)를 확인해, 살아 있는 파일 행이 있어도 그 매체가 연결 해제된
    사진은 disconnected(disconnect_reason='media_unmounted')로 내려 줍니다."""
    weights = weights or {}
    rows = list(rows)
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    shas = list({r["sha256"] for r in rows})
    live_files = {}   # 사진마다 살아 있는 파일 행(missing = 0). 첫 행(id 가장 작은)은 기존처럼 경로·이름에 씁니다
    for chunk in _chunks(ids):
        for f in conn.execute(
                f"""SELECT f.id, f.photo_id, f.rel_path, m.name AS media FROM photo_files f JOIN media m ON m.id = f.media_id
                    WHERE f.missing = 0 AND f.photo_id IN ({','.join('?' * len(chunk))}) ORDER BY f.id""", chunk):
            live_files.setdefault(f["photo_id"], []).append(
                {"file_id": f["id"], "media": f["media"], "rel_path": f["rel_path"]})
    missing_files = {}   # 사진마다 missing = 1 인 파일 행 (디스크에서 사라진 사본 — disconnected 배지·DB 정리용)
    # 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일은 정상 정리한 파일이라 사라진 파일로 세지 않습니다
    for chunk in _chunks(ids):
        for f in conn.execute(
                f"""SELECT f.id, f.photo_id, f.rel_path, m.name AS media FROM photo_files f JOIN media m ON m.id = f.media_id
                    WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL} AND f.photo_id IN ({','.join('?' * len(chunk))}) ORDER BY f.id""", chunk):
            missing_files.setdefault(f["photo_id"], []).append(
                {"file_id": f["id"], "media": f["media"], "rel_path": f["rel_path"]})
    media_names = sorted({f["media"] for fs in live_files.values() for f in fs})
    media_ok = ({n: True for n in media_names} if cfg is None else _media_connected_map(cfg, media_names))
    notes = {}
    user_titles = {}
    for chunk in _chunks(shas):
        for sha, note, user_title in conn.execute(
                f"SELECT sha256, note, user_title FROM photo_flags WHERE sha256 IN ({','.join('?' * len(chunk))})", chunk):
            notes[sha] = note
            user_titles[sha] = user_title
    tags = {}
    for chunk in _chunks(shas):
        for sha, tag in conn.execute(
                f"""SELECT sha256, tag FROM photo_tags WHERE sha256 IN ({','.join('?' * len(chunk))})
                    ORDER BY sha256, source = 'user' DESC, rowid""", chunk):
            tags.setdefault(sha, []).append(tag)
    items = []
    for row in rows:
        lf = live_files.get(row["id"], [])
        media, rel_path = (lf[0]["media"], lf[0]["rel_path"]) if lf else (None, None)
        mis = missing_files.get(row["id"], [])
        live_count = int(row["file_count"] or 0)
        connected_live = [f for f in lf if media_ok.get(f["media"], True)]
        connected_live_count = len(connected_live)
        unmounted_media = sorted({f["media"] for f in lf if not media_ok.get(f["media"], True)})
        # 매체가 연결 해제되어 지금 열 수 없는 파일 뿐이면 media_unmounted, DB 에서 사라진 파일 행만 남았으면 missing_in_db
        if lf and connected_live_count == 0:
            disconnect_reason = "media_unmounted"
        elif mis and live_count == 0:
            disconnect_reason = "missing_in_db"
        else:
            disconnect_reason = None
        # 살아 있는 사본이 없으면 missing 파일 경로로 파일 이름·폴더 제목을 대신합니다
        label_rel = rel_path or (mis[0]["rel_path"] if mis else None)
        user_title = (user_titles.get(row["sha256"]) or "").strip()
        label = _label_from(notes.get(row["sha256"]), label_rel, tags.get(row["sha256"]), user_title)
        file_name = label_rel.rsplit("/", 1)[-1] if label_rel else None
        display_title = user_title or (label["text"] if label else (file_name or ""))
        edit_sig = pix.edit_signature(_row_get(row, "crop_json"), _row_get(row, "highlights_json"))
        item = {
            "id": row["id"],
            "taken_at": row["taken_at"],
            "width": row["width"],
            "height": row["height"],
            "camera": row["camera_model"],
            "size_bytes": row["size_bytes"],
            "file_count": live_count,
            "connected_live_count": connected_live_count,
            "has_live_file": connected_live_count > 0,
            "missing_file_count": len(mis),
            "missing_file_ids": [m["file_id"] for m in mis],
            "missing_files": mis,
            # 로컬에 살아 있는 원본이 없거나 그 매체가 연결 해제된 사진
            "disconnected": disconnect_reason is not None,
            "disconnect_reason": disconnect_reason,
            "unmounted_media": unmounted_media,
            "path": f"{media}:{rel_path}" if media is not None else None,
            "file_name": file_name,
            "sharpness": row["sharpness"],
            "rotation": row["rotation"] or 0,
            "liked": bool(row["liked"]),
            "disliked": bool(row["disliked"]),
            "low_priority": bool(row["low_priority"]),
            "media_type": row["media_type"],
            "duration": row["duration"],
            # 🎬 동영상 탭: 자막 유무(원문은 목록에 싣지 않습니다) · 코덱(브라우저 호환 변환 판단용)
            "has_subtitle": bool(_row_get(row, "has_subtitle") or 0),
            "video_codec": _row_get(row, "video_codec"),
            # 🎞 움직이는 GIF 미리보기: 목록 화면이 정지 썸네일 대신 원본 GIF(/animation)로 바꿔 보여 줄지 판단합니다
            "format": _row_get(row, "format"),
            "is_animated": bool(_row_get(row, "is_animated") or 0),
            "label": label,
            "title": display_title,
            "user_title": (user_title or None),
        }
        if edit_sig:
            item["edit_sig"] = edit_sig
        # 🎬 동영상 호환 변환본 URL(/video/compat?x=1&s=<sha 앞 16자>)의 캐시 구분용 해시 —
        # 자르기로 내용이 바뀌면 sha 가 바뀌어 브라우저가 새 변환본을 받도록 프런트가 URL 에 붙입니다.
        if (row["media_type"] or "") == "video":
            item["sha256"] = row["sha256"]
        if admin:
            item["sensitive"] = bool(row["sensitive"])
            item["hidden"] = bool(row["hidden"])
            # 🔒 검색 결과의 가림 카드: 민감 사진인데 지금은 함께 보기(show_sensitive=1)가 아니면 목록에는 블러로만
            item["locked_sensitive"] = bool(row["sensitive"]) and not _show_sensitive()
        if row["id"] in weights:
            item["weight"] = round(weights[row["id"]], 6)
        items.append(item)
    return items


def _photo_summary(conn, row, admin, cfg=None):
    """한 장 요약 (같은 모양을 한 장 묶음으로 만듭니다)."""
    return _photo_summaries(conn, [row], admin, cfg=cfg)[0]


SUMMARY_SELECT = f"""
    SELECT p.id, p.sha256, p.taken_at, p.width, p.height, p.camera_model, p.size_bytes, p.sharpness,
           COALESCE(p.media_type, 'image') AS media_type, p.duration, p.format, p.video_codec,
           CASE WHEN p.subtitle IS NOT NULL AND TRIM(p.subtitle, char(32, 9, 10, 13)) != '' THEN 1 ELSE 0 END AS has_subtitle,
           COALESCE(p.is_animated, 0) AS is_animated,
           (SELECT COUNT(*) FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0) AS file_count,
           {SENSITIVE_SQL} AS sensitive, {HIDDEN_SQL} AS hidden, {ROTATION_SQL} AS rotation, {LIKED_SQL} AS liked,
           {DISLIKED_SQL} AS disliked, {LOW_PRIORITY_SQL} AS low_priority,
           {CROP_SQL} AS crop_json, {HIGHLIGHTS_SQL} AS highlights_json
    FROM photos p
"""


def monthly_photo_counts():
    """촬영 월(YYYY-MM)별 사진 수. 민감 사진·숨김 사진과 사라진 파일은 제외합니다."""
    conn, _ = _db()
    if conn is None:
        return {}
    try:
        return {r["ym"]: r["count"] for r in conn.execute(
            f"""SELECT substr(p.taken_at, 1, 7) AS ym, COUNT(*) AS count FROM photos p
                WHERE p.taken_at IS NOT NULL AND {_visibility_clause()} AND COALESCE(p.media_type, 'image') = 'image'
                  AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
                GROUP BY ym""")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


ON_THIS_DAY_PER_YEAR = 3


def photos_on_this_day(today):
    """지난 해들의 같은 날 찍은 사진·동영상. {연도: {"total": 수, "items": 좋아요한 것 먼저 몇 장}}. 민감 사진·숨김 사진은 제외합니다."""
    conn, cfg = _db()
    if conn is None:
        return {}
    try:
        seed = int(today.strftime("%Y%m%d"))  # 하루 동안은 같은 사진이 나오게
        years = {}
        for r in conn.execute(
                f"""{SUMMARY_SELECT} WHERE substr(p.taken_at, 6, 5) = ? AND substr(p.taken_at, 1, 4) < ? AND {_visibility_clause()}
                    AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
                    ORDER BY liked DESC, {LOW_PRIORITY_SQL} ASC, shuffle_key(p.id, {seed})""",
                (today.strftime("%m-%d"), today.strftime("%Y"))):
            year = years.setdefault(int(r["taken_at"][:4]), {"total": 0, "items": []})
            year["total"] += 1
            if len(year["items"]) < ON_THIS_DAY_PER_YEAR:
                year["items"].append(_photo_summary(conn, r, False, cfg))
        return years
    except sqlite3.Error:
        return {}   # 홈 화면의 'N년 전 오늘' 위젯 때문에 대시보드 전체가 500 이 되지 않게
    finally:
        conn.close()


def _data_stamp(conn, db_path=None):
    """태그·facets 캐시가 언제 새로 세야 하는지 알려 주는 내용 서명.
    조회수·클릭수(photo_flags.view_count·click_count·updated_at)는 보지 않습니다 —
    사진을 스크롤할 때마다 들어오는 노출 집계 때문에 무거운 집계 캐시가 계속 비워지지 않게.
    2초 동안은 재사용해 요청마다 세지 않습니다."""
    path = str(db_path) if db_path is not None else None
    now = time.monotonic()
    with _data_stamp_lock:
        hit = _data_stamp_cache
        if (hit["value"] is not None and hit["path"] == path and now - hit["at"] < DATA_STAMP_TTL):
            return hit["value"]
    row = conn.execute(_DATA_STAMP_SQL).fetchone()
    value = tuple(row) if row is not None else ()
    with _data_stamp_lock:
        _data_stamp_cache.update(path=path, at=now, value=value)
    return value


def _cached_or_compute(cache, lock, inflight, key, ttl, keep, compute):
    """TTL 캐시 + singleflight: 같은 key 를 여러 요청이 동시에 비우면 계산은 한 번만 하고 함께 기다립니다."""
    for _ in range(2):
        now = time.time()
        with lock:
            hit = cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
            ev = inflight.get(key)
            owner = ev is None
            if owner:
                ev = inflight[key] = threading.Event()
        if not owner:
            ev.wait(timeout=SINGLEFLIGHT_WAIT)
            with lock:
                hit = cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            continue   # 기다린 요청이 실패했거나 아직 결과가 없으면 직접 계산
        try:
            value = compute()
            now2 = time.time()
            with lock:
                for stale in [k for k, v in cache.items() if v[0] <= now2]:
                    cache.pop(stale, None)
                cache[key] = (now2 + ttl, value)
                while len(cache) > keep:
                    cache.pop(next(iter(cache)))
            return value
        finally:
            with lock:
                inflight.pop(key, None)
            ev.set()
    return compute()


@bp.route("/api/photos/facets")
def api_photo_facets():
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"available": False})
    try:
        # 🎬 동영상 탭은 type=video 로 연도·태그 선택지를 동영상만으로 좁혀 받습니다 (없으면 전체 그대로)
        media_type = request.args.get("type")
        if media_type not in ("image", "video"):
            media_type = None
        key = (str(cfg.get("db_path")), _visibility_clause(), _data_stamp(conn, cfg.get("db_path")), media_type)
        # 가시성 조건은 요청이 끝난 뒤 백그라운드 갱신 스레드에서 다시 읽을 수 없으므로(flask request 없음)
        # 여기서 SQL 로 만들어 두고, 계산 함수는 자기 DB 연결을 열어 같은 스냅샷으로 집계합니다.
        vis_sql = _vis_join_clause("fl")
        compute = lambda: _facets_compute_fresh(media_type, vis_sql)
        heavy = swr_cache.get_or_compute_swr(_facets_cache, _facets_lock, _facets_inflight, _facets_failed,
                                             key, FACETS_TTL, FACETS_KEEP, compute,
                                             family=lambda k: (k[0], k[1], k[3]))
        scan = pix.scan_job()
        # 진행 상태(스캔·변환·AI 분석)는 메모리만 보면 되므로 항상 새로 담습니다
        return jsonify({
            "available": True,
            **heavy,
            "admin": _auth["is_admin"](),
            "scan_running": scan is not None,
            "scan_job": scan and scan["job"],
            "transcode": pix.transcode_job(),
            "ai_running": pix._lock_holder(photo_ai.AI_LOCK) is not None,
        })
    finally:
        conn.close()


def _facets_compute_fresh(media_type=None, vis_sql=None):
    """facets 집계를 새 DB 연결로 계산합니다 (요청 연결을 닫은 뒤 백그라운드에서도 돌 수 있게).
    _facets_heavy 는 기존 그대로의 인자 모양으로 부릅니다 (시험에서 _facets_heavy 를 바꿔 끼울 수 있음)."""
    fresh_conn, _ = _db()
    if fresh_conn is None:
        raise RuntimeError("photo index DB가 없습니다")
    prev = getattr(_facets_vis_snapshot, "join_sql", None)
    _facets_vis_snapshot.join_sql = vis_sql
    try:
        return _facets_heavy(fresh_conn, media_type) if media_type else _facets_heavy(fresh_conn)
    finally:
        _facets_vis_snapshot.join_sql = prev
        fresh_conn.close()


def _invalidate_facets():
    """사진 index DB 를 바꿔서 집계 숫자가 달라졌을 때 부릅니다.
    캐시를 비우고, 비우기 전에 시작해 아직 돌고 있는 집계가 있으면 그 결과도 버립니다."""
    swr_cache.invalidate(_facets_cache, _facets_lock, _facets_inflight, _facets_failed)


def _invalidate_weight_cache():
    """노출·클릭·좋아요·태그가 바뀌어 선호도 가중치가 달라졌을 때 부릅니다."""
    with _tag_weights_lock:
        _tag_weights_cache.clear()


def _invalidate_tags_cache():
    """태그·표시·숨김·민감 사진이 바뀌어 태그별 보기 집계가 달라졌을 때 부릅니다."""
    with _tags_lock:
        _tags_cache.clear()


def _invalidate_caches():
    """DB 를 바꿈: 비슷한 사진 목록과 필터 숫자·선택지·태그 목록 캐시를 함께 비웁니다."""
    _similar_cache.clear()
    _same_pairs_cache.clear()
    _heic_count_cache.clear()
    _invalidate_facets()
    _invalidate_weight_cache()
    _invalidate_tags_cache()
    with _docs_cleanup_lock:
        _docs_cleanup_cache.update(key=None, at=0.0, value=None)   # 📄 스크린샷·문서 감지 후보 캐시도 비웁니다
    with _data_stamp_lock:
        _data_stamp_cache["value"] = None   # 다음 요청에서 내용 서명을 새로 셉니다
    for hook in list(_invalidate_hooks):
        try:
            hook()
        except Exception:
            pass

def _global_ctr(conn):
    """전체 평균 클릭률: SUM(click_count + 3*liked - 5*disliked) / SUM(MAX(view_count, click_count)).
    유효 노출이 거의 없으면 기본값(0.05)을 씁니다."""
    row = conn.execute(
        f"""SELECT COALESCE(SUM(COALESCE(f.click_count, 0) + {LIKED_BONUS} * COALESCE(f.liked, 0)
                                      - {DISLIKED_PENALTY} * COALESCE(f.disliked, 0)), 0) AS clicks,
                   COALESCE(SUM(MAX(COALESCE(f.view_count, 0), COALESCE(f.click_count, 0))), 0) AS views
            FROM photo_flags f JOIN photos p ON p.sha256 = f.sha256""").fetchone()
    if not row or (row["views"] or 0) < GLOBAL_CTR_MIN_SAMPLES:
        return GLOBAL_CTR_DEFAULT
    return max(0.0, min(1.0, row["clicks"] / row["views"]))


TAG_WEIGHT_SOURCES = ("ai", "user", "face", "system", "date_auto")
TAG_WEIGHT_SORTS = ("weight", "views", "count", "name")
TAG_WEIGHT_LIMIT_DEFAULT = 50
TAG_WEIGHT_LIMIT_MAX = 200
TAG_WEIGHT_MIN_VIEWS_DEFAULT = 20


def _compute_tag_weights(conn):
    """태그별 베이지안 평균 weight: (tag_clicks + C * global_ctr) / (tag_views + C).
    tag_clicks = 해당 태그 사진들의 click_count + 3 * liked - 5 * disliked 합, tag_views = view_count 합.
    화면 순위표용 원시 집계(stats)도 함께 돌려줍니다 — weights 공식은 그대로 유지합니다."""
    global_ctr = _global_ctr(conn)
    vis = _visibility_clause()
    rows = conn.execute(
        f"""SELECT t.tag AS tag,
                   COUNT(*) AS count,
                   COALESCE(SUM(COALESCE(f.click_count, 0) + {LIKED_BONUS} * COALESCE(f.liked, 0)
                                 - {DISLIKED_PENALTY} * COALESCE(f.disliked, 0)), 0) AS clicks,
                   COALESCE(SUM(COALESCE(f.click_count, 0)), 0) AS raw_click,
                   COALESCE(SUM(COALESCE(f.view_count, 0)), 0) AS views,
                   COALESCE(SUM(COALESCE(f.liked, 0)), 0) AS liked,
                   COALESCE(SUM(COALESCE(f.disliked, 0)), 0) AS disliked,
                   GROUP_CONCAT(DISTINCT t.source) AS sources
            FROM photo_tags t INDEXED BY idx_photo_tags_tag_sha_src
            JOIN photos p ON p.sha256 = t.sha256
            LEFT JOIN photo_flags f ON f.sha256 = t.sha256
            WHERE 1=1 AND {vis}
            GROUP BY t.tag""").fetchall()
    # photo_tags 는 PK(sha256, tag) 라 GROUP BY tag 안에서 사진이 겹치지 않습니다 → COUNT(*) = 사진 수.
    # source 도 필요해서 (tag, sha256, source) 커버링 인덱스를 골라 씁니다(인덱스만 읽어 표 조회 없음).
    weights = {r["tag"]: max(0.0, (r["clicks"] + TAG_PRIOR_C * global_ctr) / (r["views"] + TAG_PRIOR_C)) for r in rows}
    stats = []
    for r in rows:
        sources = sorted({s.strip() for s in (r["sources"] or "").split(",") if s and s.strip()})
        stats.append({
            "tag": r["tag"],
            "count": r["count"] or 0,
            "clicks": r["clicks"] or 0,
            "raw_click": r["raw_click"] or 0,
            "views": r["views"] or 0,
            "liked": r["liked"] or 0,
            "disliked": r["disliked"] or 0,
            "sources": sources,
        })
    return {"global_ctr": global_ctr, "weights": weights, "stats": stats}


def _tag_weight_data(conn, cfg):
    """태그 weight 집계(facets 와 같은 내용 서명 키·TTL 캐시·singleflight)."""
    key = (str(cfg.get("db_path")), _visibility_clause(), _data_stamp(conn, cfg.get("db_path")))
    return _cached_or_compute(_tag_weights_cache, _tag_weights_lock, _tag_weights_inflight, key,
                              TAG_WEIGHTS_TTL, TAG_WEIGHTS_KEEP, lambda: _compute_tag_weights(conn))


def _tag_weight_int(value, default, lo, hi):
    """쿼리 문자열 정수를 lo~hi 로 자릅니다. 숫자가 아니면 default."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


@bp.route("/api/photos/tag-weights")
def api_photo_tag_weights():
    """⭐ 태그 점수 순위 (관리자 전용, 읽기 전용).
    사진 탭 '⭐ 선호순'(sort=weight)과 같은 태그 weight 를 순위표로 돌려줍니다.
    params: limit(기본 50, 최대 200) · min_views(기본 20, 0~) · source(all|ai|user|face|system|date_auto)
            · q(태그 부분 일치, 대소문자 무시) · sort(weight|views|count|name) · refresh=1(캐시 비우고 재계산)"""
    denied = _require_admin()
    if denied:
        return denied
    limit = _tag_weight_int(request.args.get("limit"), TAG_WEIGHT_LIMIT_DEFAULT, 1, TAG_WEIGHT_LIMIT_MAX)
    min_views = _tag_weight_int(request.args.get("min_views"), TAG_WEIGHT_MIN_VIEWS_DEFAULT, 0, 10 ** 9)
    source = (request.args.get("source") or "all").strip().lower()
    if source not in ("all",) + TAG_WEIGHT_SOURCES:
        source = "all"
    q = (request.args.get("q") or "").strip()
    q_low = q.casefold()
    sort = (request.args.get("sort") or "weight").strip().lower()
    if sort not in TAG_WEIGHT_SORTS:
        sort = "weight"
    refresh = (request.args.get("refresh") or "").strip().lower() in ("1", "true", "yes")
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if refresh:
            _invalidate_weight_cache()
        data = _tag_weight_data(conn, cfg)
    except sqlite3.OperationalError as exc:
        if _is_db_locked(exc):
            return _db_busy_response(exc)
        raise
    finally:
        conn.close()
    global_ctr = data.get("global_ctr", GLOBAL_CTR_DEFAULT)
    weights = data.get("weights") or {}
    stats = data.get("stats") or []
    tags_with_views = sum(1 for s in stats if (s.get("views") or 0) > 0)
    filtered = []
    for s in stats:
        if (s.get("views") or 0) < min_views:
            continue
        if source != "all" and source not in (s.get("sources") or []):
            continue
        if q_low and q_low not in str(s.get("tag") or "").casefold():
            continue
        filtered.append(s)
    if sort == "views":
        filtered.sort(key=lambda s: (-(s.get("views") or 0), -weights.get(s["tag"], 0.0), str(s["tag"]).casefold(), s["tag"]))
    elif sort == "count":
        filtered.sort(key=lambda s: (-(s.get("count") or 0), -weights.get(s["tag"], 0.0), str(s["tag"]).casefold(), s["tag"]))
    elif sort == "name":
        filtered.sort(key=lambda s: (str(s["tag"]).casefold(), s["tag"]))
    else:
        filtered.sort(key=lambda s: (-weights.get(s["tag"], 0.0), -(s.get("views") or 0), str(s["tag"]).casefold(), s["tag"]))
    items = []
    for rank, s in enumerate(filtered[:limit], 1):
        items.append({
            "rank": rank,
            "tag": s["tag"],
            "weight": weights.get(s["tag"], 0.0),
            "count": s.get("count") or 0,
            "views": s.get("views") or 0,
            "click_count": s.get("raw_click") or 0,
            "liked": s.get("liked") or 0,
            "disliked": s.get("disliked") or 0,
            "weighted_clicks": s.get("clicks") or 0,
            "sources": list(s.get("sources") or []),
        })
    return jsonify({
        "global_ctr": global_ctr,
        "total_tags": len(stats),
        "tags_with_views": tags_with_views,
        "filtered_count": len(filtered),
        "params": {"limit": limit, "min_views": min_views, "source": source, "q": q, "sort": sort},
        "items": items,
    })


def _photo_weight(click_count, liked, view_count, global_ctr, disliked=0):
    """사진 자체 weight: (click_count + 3*liked - 5*disliked + C_photo * global_ctr) / (view_count + C_photo).
    비추천이 많아 0 아래로 내려가면 0으로 둡니다 (좋아요·비추천 없음보다 낮은 점수)."""
    clicks = (click_count or 0) + LIKED_BONUS * (liked or 0) - DISLIKED_PENALTY * (disliked or 0)
    views = max(view_count or 0, click_count or 0)
    return max(0.0, (clicks + PHOTO_PRIOR_C * global_ctr) / (views + PHOTO_PRIOR_C))


def _tag_component(tags, tag_weights, global_ctr):
    """소속 태그 중 weight 상위 PHOTO_TAG_TOP 개의 평균. 태그가 없으면 중립값(global_ctr)."""
    if not tags:
        return global_ctr
    top = sorted((tag_weights.get(t, global_ctr) for t in tags), reverse=True)[:PHOTO_TAG_TOP]
    return sum(top) / len(top)


def _recommend_score(click_count, liked, view_count, tags, tag_weights, global_ctr, disliked=0, low_priority=0):
    score = _photo_weight(click_count, liked, view_count, global_ctr, disliked) + PHOTO_TAG_ALPHA * _tag_component(
        tags, tag_weights, global_ctr)
    if low_priority:
        score *= LOW_PRIORITY_FACTOR
    return score


def _facets_heavy(conn, media_type=None):
    """필터 선택지·요약 숫자 (전체 표를 훑는 부분이라 캐시합니다).
    상관 EXISTS 대신 photo_flags 커버링 인덱스를 LEFT JOIN 으로 붙여 같은 결과를 적은 비용으로 셉니다.
    media_type 을 주면(image/video) 그 종류만으로 좁혀 셉니다 (🎬 동영상 탭 선택지)."""
    # 백그라운드 갱신 스레드는 요청 컨텍스트가 없어 _vis_join_clause() 를 그대로 못 쓰므로,
    # 요청 때 만들어 둔 가시성 스냅샷이 있으면 그것을 씁니다.
    vis = getattr(_facets_vis_snapshot, "join_sql", None) or _vis_join_clause("fl")
    live = "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"
    type_sql, type_params = "", []
    if media_type in ("image", "video"):
        type_sql = " AND COALESCE(p.media_type, 'image') = ?"
        type_params = [media_type]
    # photo_flags 와 1:1(sha256 PK) 조인이라 사진·파일 행 수는 그대로입니다
    base = f"FROM photos p LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256 WHERE {vis} AND {live}{type_sql}"
    years = [dict(r) for r in conn.execute(
        f"SELECT COALESCE(substr(p.taken_at, 1, 4), 'none') AS value, COUNT(*) AS count {base} GROUP BY 1 ORDER BY 1 DESC",
        type_params)]
    cameras = [dict(r) for r in conn.execute(
        f"SELECT COALESCE(p.camera_model, 'none') AS value, COUNT(*) AS count {base} GROUP BY 1 ORDER BY 2 DESC LIMIT 50",
        type_params)]
    media = [dict(r) for r in conn.execute(
        f"""SELECT m.id AS value, m.name AS label, COUNT(DISTINCT p.id) AS count
            FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0 JOIN media m ON m.id = f.media_id
            LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
            WHERE {vis}{type_sql} GROUP BY m.id ORDER BY m.name""", type_params)]
    folders = {}
    for r in conn.execute(
            f"""SELECT f.rel_path FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
                LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256 WHERE {vis}{type_sql}""", type_params):
        parts = r["rel_path"].split("/")[:-1]
        for depth in (1, 2):
            if len(parts) >= depth:
                key = "/".join(parts[:depth])
                folders[key] = folders.get(key, 0) + 1
    dup = conn.execute(
        f"""SELECT COUNT(*) FROM (SELECT p.id FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
            LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256 WHERE {vis}{type_sql} GROUP BY p.id HAVING COUNT(*) > 1)""",
        type_params).fetchone()[0]
    # 전체·좋아요·비추천·동영상·AI 분석·손상·안 열어본 사진 수는 같은 범위라 한 번의 집계로 함께 셉니다
    counts = conn.execute(
        f"""SELECT COUNT(*) AS total,
                   SUM(CASE WHEN COALESCE(fl.liked, 0) = 1 THEN 1 ELSE 0 END) AS liked,
                   SUM(CASE WHEN COALESCE(fl.disliked, 0) = 1 THEN 1 ELSE 0 END) AS disliked,
                   SUM(CASE WHEN p.media_type = 'video' THEN 1 ELSE 0 END) AS videos,
                   SUM(CASE WHEN EXISTS (SELECT 1 FROM photo_ai ai WHERE ai.sha256 = p.sha256 AND ai.caption IS NOT NULL)
                            THEN 1 ELSE 0 END) AS ai_analyzed,
                   SUM(CASE WHEN {DAMAGED_PHOTO_SQL} THEN 1 ELSE 0 END) AS error_count,
                   SUM(CASE WHEN COALESCE(fl.view_count, 0) = 0 AND COALESCE(fl.click_count, 0) = 0
                            THEN 1 ELSE 0 END) AS unviewed
            {base}""", type_params).fetchone()
    return {
        "total": counts["total"] or 0,
        "duplicates": dup,
        "years": years,
        "cameras": cameras,
        "media": media,
        "folders": [{"value": k, "count": v} for k, v in sorted(folders.items())],
        "last_scan": conn.execute("SELECT MAX(last_scan_finished_at) FROM media").fetchone()[0],
        "liked": counts["liked"] or 0,
        "disliked": counts["disliked"] or 0,
        "videos": counts["videos"] or 0,
        "ai_models": [dict(r) for r in conn.execute(
            "SELECT model, COUNT(*) AS count FROM photo_ai WHERE caption IS NOT NULL GROUP BY model ORDER BY count DESC")],
        "ai_analyzed": counts["ai_analyzed"] or 0,
        # ⚠️ 미리보기 없음 · 손상 사진 수 (지금 보이는 범위 기준 — 사진 탭 조건 필터 옆에 표시)
        "error_count": counts["error_count"] or 0,
        # 👀 안 열어본 사진 수 — 목록 노출(view_count)·상세 열기(click_count) 기록이 모두 없는 사진 (조건 필터 배지)
        "unviewed_count": counts["unviewed"] or 0,
        "tags": [dict(r) for r in conn.execute(
            f"""SELECT t.tag AS value, COUNT(*) AS count FROM photo_tags t JOIN photos p ON p.sha256 = t.sha256
                LEFT JOIN photo_flags fl ON fl.sha256 = t.sha256
                WHERE {vis} AND {live}{type_sql} GROUP BY t.tag ORDER BY count DESC, t.tag LIMIT 200""",
            type_params)],
    }


def _random_order_sql(seed):
    """'무작위 순서' 정렬 키를 SQLite 정수 연산만으로 만듭니다 (행마다 파이썬 함수를 부르지 않게).
    같은 seed 면 늘 같은 순서라 '더 보기'의 다음 페이지가 이어집니다.
    곱하는 수를 2^31 미만으로 두고 단계마다 32비트로 잘라 64비트 범위를 넘지 않습니다.
    SQLite 에는 ^ 연산자가 없어서 XOR 은 (a | b) - (a & b) 로 씁니다."""
    s = int(seed) & 0xFFFFFFFF

    def xor_shift(expr, shift):
        return f"(({expr} | ({expr} >> {shift})) - ({expr} & ({expr} >> {shift})))"

    h1 = f"((p.id * 2654435761 + {s}) & 4294967295)"
    h2 = xor_shift(h1, 16)
    h3 = f"({h2} * 1103515245 & 4294967295)"
    return xor_shift(h3, 13)


def _weight_sorted_photos(conn, cfg, where_sql, params, page, per_page):
    """선호도(추천)순: 사진 자체 weight + alpha * 소속 태그 상위 N개 평균 weight 내림차순.
    가중치는 필터에 걸린 사진 전체를 점수 매겨야 하므로 파이썬에서 계산하고, 그 페이지의 사진만 요약을 만듭니다.
    같은 점수면 촬영일 최신 → id 큰 순."""
    data = _tag_weight_data(conn, cfg)
    global_ctr, tag_weights = data["global_ctr"], data["weights"]
    rows = conn.execute(
        f"""SELECT p.id, p.sha256, p.taken_at,
                   COALESCE(f.view_count, 0) AS view_count, COALESCE(f.click_count, 0) AS click_count,
                   COALESCE(f.liked, 0) AS liked, COALESCE(f.disliked, 0) AS disliked,
                   COALESCE(f.low_priority, 0) AS low_priority
            FROM photos p LEFT JOIN photo_flags f ON f.sha256 = p.sha256
            WHERE {where_sql}""", params).fetchall()
    total = len(rows)
    tags_by_sha = {}
    for r in conn.execute(
            f"""SELECT t.sha256, t.tag FROM photo_tags t JOIN photos p ON p.sha256 = t.sha256
                WHERE {where_sql}""", params):
        tags_by_sha.setdefault(r["sha256"], []).append(r["tag"])
    weights = {}
    for r in rows:
        weights[r["id"]] = _recommend_score(
            r["click_count"], r["liked"], r["view_count"], tags_by_sha.get(r["sha256"]),
            tag_weights, global_ctr, r["disliked"], r["low_priority"])
    ranked = sorted(rows, key=lambda r: (r["taken_at"] is not None, r["taken_at"] or "", r["id"]), reverse=True)
    ranked.sort(key=lambda r: weights[r["id"]], reverse=True)
    page_rows = ranked[(page - 1) * per_page: page * per_page]
    order = {r["id"]: i for i, r in enumerate(page_rows)}
    ids = list(order)
    if not ids:
        return [], total, weights
    fetched = []
    for chunk in _chunks(ids):
        fetched += conn.execute(
            f"{SUMMARY_SELECT} WHERE p.id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    fetched.sort(key=lambda r: order[r["id"]])
    return fetched, total, weights


# ---- 검색(q=...) 빠른 목록: 인덱스 순서 + COUNT 생략 + NDJSON 스트리밍 ----
# 최신 촬영순(taken_desc)은 idx_photos_taken 인덱스를 그대로 따라가는 ORDER BY 로 찾은 순서를 그대로 씁니다
# (SCAN p USING INDEX idx_photos_taken, TEMP B-TREE 없음). ORDER BY 에 natural_key 상관 서브쿼리를 넣으면
# 인덱스를 못 쓰고 전체를 정렬하느라 몇 초씩 걸립니다. 같은 초(taken_at 동률)의 파일 이름 자연 숫자 순서는
# 받아온 페이지(또는 스트림 배치) 안에서만 _taken_desc_tie_sorted 로 맞춥니다.
TAKEN_DESC_INDEX_ORDER = "p.taken_at DESC, p.id DESC"
# 검색 결과를 NDJSON 으로 흘려보내는 스트림: 첫 결과를 빨리 보여 주려고 첫 배치는 작게, 이후는 조금씩 보냅니다
STREAM_FIRST_BATCH = 5
STREAM_BATCH = 15
NDJSON_MIMETYPE = "application/x-ndjson"


def _photo_list_forbidden():
    """사진 목록 계열(/api/photos · /api/photos/stream) 공통 권한 확인 — 막혀야 하면 응답, 아니면 None."""
    for check in (_hidden_forbidden, _sensitive_forbidden, _missing_forbidden):
        denied = check()
        if denied:
            return denied
    return None


def _photo_list_where(conn, cfg):
    """사진 목록 계열 공통 WHERE 절과 바인딩 값.
    /api/photos 와 /api/photos/stream 이 같은 출처 검증·관리자/권한·민감·숨김 필터·허용 태그(allowed_tags) 규칙을
    쓰도록 한 곳에 모읍니다."""
    where, params = _filters(conn=conn, cfg=cfg)
    where += [_visibility_clause(allow_locked_sensitive=_search_includes_locked_sensitive())]
    # 기본 목록은 살아 있는 파일이 있는 사진만. has=missing 이면 사라진 파일만 남은 사진까지 보여 줍니다
    if not _filters_missing():
        where.append(LIVE_FILE_SQL)
    if request.args.get("sensitive_only") == "1":
        where.append(SENSITIVE_SQL)   # 민감 사진만 모아 보기 (권한은 _photo_list_forbidden 이 확인합니다)
    if request.args.get("hidden_only") == "1":
        where.append(HIDDEN_SQL)      # 🙈 숨김 사진만 모아 보기 (관리자 — 권한은 _photo_list_forbidden 이 확인합니다)
    return where, params


def _taken_desc_tie_sorted(items):
    """최신 촬영순(taken_desc) 목록에서 taken_at 이 같은 무리(같은 초) 안의 순서만
    파일 이름 자연 숫자 내림차순(같으면 id 내림차순)으로 맞춥니다 — taken_asc 와 정확한 역순이 되도록."""
    out = []
    i, n = 0, len(items)
    while i < n:
        taken = items[i].get("taken_at")
        j = i + 1
        while j < n and items[j].get("taken_at") == taken:
            j += 1
        group = items[i:j]
        if len(group) > 1:
            group.sort(key=lambda it: (pix.natural_key(it.get("file_name") or ""), it.get("id") or 0), reverse=True)
        out.extend(group)
        i = j
    return out


def _ndjson_line(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def _photo_ndjson_stream(conn, sql, params, per_page, admin, cfg, page=1,
                         first_batch=STREAM_FIRST_BATCH, batch_size=STREAM_BATCH):
    """사진 검색 결과를 NDJSON(한 줄에 한 이벤트)으로 흘려보냅니다.

    이벤트: meta → batch(여러 번) → done. 각 batch.items 는 최신 촬영순(같은 초는 파일 이름 자연 숫자순)이고,
    SQL 커서에서 찾은 순서대로 읽어 배치가 만들어지는 즉시 내보냅니다(fetchmany — 첫 배치가 도착하면 바로 flush).
    LIMIT per_page + 1 로 읽어 per_page 를 넘는 행이 있으면 has_more=True. 끝까지 읽었으면 total=count 로 정확합니다.
    conn 은 이 스트림이 끝날 때(클라이언트가 연결을 끊었을 때 포함) 닫습니다."""
    cur = None
    try:
        yield _ndjson_line({"type": "meta", "page": page, "per_page": per_page, "sort": "taken_desc"})
        cur = conn.execute(sql, params)
        emitted = 0
        has_more = False
        exhausted = False
        first = True
        while emitted < per_page and not has_more and not exhausted:
            want = min(first_batch if first else batch_size, per_page - emitted + 1)
            first = False
            chunk = cur.fetchmany(want)
            if not chunk:
                exhausted = True
                break
            if emitted + len(chunk) > per_page:
                chunk = chunk[:per_page - emitted]
                has_more = True
            items = _taken_desc_tie_sorted(_photo_summaries(conn, chunk, admin, cfg=cfg))
            emitted += len(items)
            yield _ndjson_line({"type": "batch", "items": items, "count": emitted})
        if emitted >= per_page and not has_more and not exhausted:
            # 딱 per_page 장을 채웠습니다 — 한 장 더 있는지만 확인해 has_more 를 정확히 정합니다
            has_more = cur.fetchone() is not None
        yield _ndjson_line({"type": "done", "page": page, "count": emitted, "has_more": has_more,
                            "total": None if has_more else emitted})
    except Exception as exc:   # 헤더를 보낸 뒤의 오류 — 연결을 끊지 않도록 오류 이벤트로 알립니다(화면은 /api/photos 로 폴백)
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        code = "db_busy" if isinstance(exc, sqlite3.Error) and _is_db_locked(exc) else "stream_error"
        try:
            yield _ndjson_line({"type": "error", "error": f"사진을 불러오지 못했습니다. ({exc})", "code": code})
        except Exception:
            pass
    finally:
        if cur is not None:
            try:
                cur.close()
            except sqlite3.Error:
                pass
        try:
            conn.close()
        except sqlite3.Error:
            pass


@bp.route("/api/photos")
def api_photos():
    if not _auth["is_authenticated"]():
        return _unauthorized()
    # 🙈 숨김 사진 조건(hidden_only=1 · has=hidden) · 🔒 민감 사진(sensitive_only=1 · has=sensitive) ·
    # 🔌 로컬에 없는 파일(has=missing) 조건은 관리자만 (2차 민감 비밀번호는 필요 없습니다)
    denied = _photo_list_forbidden()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"items": [], "total": 0})
    try:
        page = max(1, request.args.get("page", 1, type=int))
        per_page = min(PER_PAGE_MAX, max(1, request.args.get("per_page", 60, type=int)))
        where, params = _photo_list_where(conn, cfg)
        where_sql = " AND ".join(where)
        admin = _auth["is_admin"]()
        q_text = (request.args.get("q") or "").strip()
        sort = request.args.get("sort")
        # 검색어가 있고 정렬을 따로 고르지 않았으면 최신 촬영순(taken_desc):
        # idx_photos_taken 인덱스 순서로 찾은 순서를 그대로 써서 찾는 즉시 앞쪽 결과가 나옵니다.
        # sort 를 명시적으로 준 요청은 그 정렬을 그대로 존중합니다.
        if not sort and q_text:
            sort = "taken_desc"
        if sort == "weight":
            rows, total, weights = _weight_sorted_photos(conn, cfg, where_sql, params, page, per_page)
            return jsonify({"total": total, "has_more": page * per_page < total, "page": page, "per_page": per_page,
                            "items": _photo_summaries(conn, rows, admin, weights, cfg=cfg)})
        seed = request.args.get("seed", 0, type=int) & 0xFFFFFFFF
        order = {
            # 촬영 시각 오름차순 — 같은 초면 파일 이름 자연 숫자 오름차순
            "taken_asc": f"p.taken_at IS NULL, p.taken_at ASC, {NATURAL_FILE_NAME_SQL} ASC, p.id ASC",
            # 최신 촬영순 — idx_photos_taken 인덱스 스캔(SCAN p USING INDEX · TEMP B-TREE 없음)으로 찾은 순서를 그대로.
            # 같은 초 동률의 파일 이름 자연 숫자순은 받아온 페이지 안에서 _taken_desc_tie_sorted 로 맞춥니다
            "taken_desc": TAKEN_DESC_INDEX_ORDER,
            # 파일명순(오름·내림) — 대소문자 무시(LOWER), 같은 이름이면 id 로 순서를 고정해 페이지네이션이 흔들리지 않게 합니다
            "name_asc": f"LOWER({FILE_NAME_SQL}) ASC, p.id ASC",
            "name_desc": f"LOWER({FILE_NAME_SQL}) DESC, p.id DESC",
            # 💾 큰 파일순 — 살아 있는 파일(missing = 0) 중 가장 큰 파일 크기 내림차순(같으면 나중 id 먼저).
            # 사본이 여러 개면 그중 큰 파일을, 모두 사라진 사진은 0으로 뒤로 밀립니다
            "size_desc": ("COALESCE((SELECT MAX(f.size_bytes) FROM photo_files f "
                          "WHERE f.photo_id = p.id AND f.missing = 0), 0) DESC, p.id DESC"),
            "updated": UPDATED_SQL,
            # 최근 업로드순 — 대시보드 기본 정렬 (sort 를 안 주면 이 순서)
            "uploaded_desc": UPLOADED_SQL,
            # 무작위 순서에서도 우선순위 낮춤 사진은 일반 사진 뒤로 밀립니다 (섞기는 그 안에서).
            "random": f"{LOW_PRIORITY_SQL} ASC, {_random_order_sql(seed)}",
            # 🎬 동영상 길이순 — 길이를 모르는(NULL) 동영상은 어느 쪽이든 맨 뒤, 같으면 id 로 순서를 고정
            "duration_desc": "p.duration IS NULL, p.duration DESC, p.id DESC",
            "duration_asc": "p.duration IS NULL, p.duration ASC, p.id ASC",
        }.get(sort, UPLOADED_SQL)
        if q_text:
            # 검색(q=...)에서는 매번 몇 초씩 걸리는 COUNT(*) 전수 스캔을 하지 않습니다.
            # per_page + 1 장을 읽어 한 장 더 있으면 has_more=True 로 정확히 판정합니다(total 은 모르면 None).
            rows = conn.execute(f"{SUMMARY_SELECT} WHERE {where_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                                params + [per_page + 1, (page - 1) * per_page]).fetchall()
            has_more = len(rows) > per_page
            rows = rows[:per_page]
            total = None
        else:
            total = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {where_sql}", params).fetchone()[0]
            rows = conn.execute(f"{SUMMARY_SELECT} WHERE {where_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                                params + [per_page, (page - 1) * per_page]).fetchall()
            has_more = page * per_page < total
        items = _photo_summaries(conn, rows, admin, cfg=cfg)
        if sort == "taken_desc":
            items = _taken_desc_tie_sorted(items)
        return jsonify({"total": total, "has_more": has_more, "page": page, "per_page": per_page, "items": items})
    finally:
        conn.close()


@bp.route("/api/photos/stream")
def api_photos_stream():
    """사진 검색 결과를 NDJSON 으로 점진 전달합니다 (GET /api/photos/stream?q=...).

    /api/photos 와 같은 인증·권한·필터를 쓰되, 항상 최신 촬영순(taken_desc) 인덱스 커서로 찾은 순서대로
    작은 배치(첫 5장 → 이후 15장)를 만들어지는 즉시 흘려보냅니다. 응답은 한 줄에 하나의 JSON 이벤트입니다:
      {"type":"meta","page":1,"per_page":60,"sort":"taken_desc"}
      {"type":"batch","items":[...],"count":5}
      ...
      {"type":"done","page":1,"count":26,"has_more":false,"total":26}
    실제로 끝까지 읽었을 때만 total 이 숫자이고, per_page 보다 더 있는 경우 has_more=true · total=null 입니다.
    sort 를 다른 값(파일명순 등)으로 주면 400 unsupported_sort — 화면은 /api/photos 로 폴백합니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    denied = _photo_list_forbidden()
    if denied:
        return denied
    sort = request.args.get("sort")
    if sort and sort != "taken_desc":
        return jsonify({"error": "스트리밍은 최신 촬영순(taken_desc)만 지원합니다", "code": "unsupported_sort"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다", "code": "db_missing"}), 404
    try:
        page = max(1, request.args.get("page", 1, type=int))
        per_page = min(PER_PAGE_MAX, max(1, request.args.get("per_page", 60, type=int)))
        where, params = _photo_list_where(conn, cfg)
        where_sql = " AND ".join(where)
        admin = _auth["is_admin"]()
        sql = f"{SUMMARY_SELECT} WHERE {where_sql} ORDER BY {TAKEN_DESC_INDEX_ORDER} LIMIT ? OFFSET ?"
        query_params = params + [per_page + 1, (page - 1) * per_page]
        resp = Response(stream_with_context(_photo_ndjson_stream(conn, sql, query_params, per_page, admin, cfg, page=page)),
                        mimetype=NDJSON_MIMETYPE)
        resp.headers["Content-Type"] = f"{NDJSON_MIMETYPE}; charset=utf-8"
        resp.headers["Cache-Control"] = "no-cache, no-store"
        resp.headers["X-Accel-Buffering"] = "no"   # 리버스 프록시가 모아 두지 않고 바로 흘려보내도록
        return resp
    except sqlite3.Error as exc:
        conn.close()
        return _db_busy_response(exc)


NEIGHBOR_STRIP_EACH = 2   # 상세보기 아래 미리보기 줄에 보일 이전·다음 사진 수 (각각)
NEIGHBOR_COLUMNS = f"p.id, p.taken_at, p.media_type, {ROTATION_SQL} AS rotation"


def _neighbor_photos(conn, where_sql, params, cur, order, direction, limit=NEIGHBOR_STRIP_EACH):
    """현재 사진에서 촬영일(taken_at)·id 순서상 이웃한 사진들 (가까운 것부터 최대 limit 장, 없으면 빈 목록).
    order: 'asc'(오래된→최신) | 'desc'(최신→오래된), direction: 'next' | 'prev'.
    촬영일이 없는 사진(taken_at IS NULL)은 목록 정렬과 같이 맨 뒤에 둡니다(asc 는 id 오름차순, desc 는 id 내림차순)."""
    cur_taken, cur_id = cur["taken_at"], cur["id"]

    def pick(pred, extra, order_sql, n=limit):
        return conn.execute(
            f"SELECT {NEIGHBOR_COLUMNS} FROM photos p WHERE {where_sql} AND ({pred}) ORDER BY {order_sql} LIMIT ?",
            params + extra + [n]).fetchall()

    if order == "asc":
        if cur_taken is None:
            if direction == "next":   # 촬영일 없는 묶음 안에서 다음(id 오름차순)
                return pick("p.taken_at IS NULL AND p.id > ?", [cur_id], "p.id ASC")
            rows = pick("p.taken_at IS NULL AND p.id < ?", [cur_id], "p.id DESC")
            if len(rows) >= limit:
                return rows
            return rows + pick("p.taken_at IS NOT NULL", [], "p.taken_at DESC, p.id DESC", limit - len(rows))   # 가장 최신 사진부터
        if direction == "next":   # 더 나중에 찍은 사진, 없으면 촬영일 없는 묶음의 첫 장
            return pick("(p.taken_at IS NOT NULL AND (p.taken_at > ? OR (p.taken_at = ? AND p.id > ?))) OR p.taken_at IS NULL",
                        [cur_taken, cur_taken, cur_id], "p.taken_at IS NULL, p.taken_at ASC, p.id ASC")
        return pick("p.taken_at IS NOT NULL AND (p.taken_at < ? OR (p.taken_at = ? AND p.id < ?))",
                    [cur_taken, cur_taken, cur_id], "p.taken_at DESC, p.id DESC")

    # order == 'desc' — 최신 촬영순 (목록 기본 정렬과 같은 방향)
    if cur_taken is None:
        if direction == "next":   # 촬영일 없는 묶음 안에서 다음(id 내림차순)
            return pick("p.taken_at IS NULL AND p.id < ?", [cur_id], "p.id DESC")
        rows = pick("p.taken_at IS NULL AND p.id > ?", [cur_id], "p.id ASC")
        if len(rows) >= limit:
            return rows
        return rows + pick("p.taken_at IS NOT NULL", [], "p.taken_at ASC, p.id ASC", limit - len(rows))   # 가장 오래된 사진부터
    if direction == "next":   # 더 먼저 찍은 사진, 없으면 촬영일 없는 묶음의 첫 장
        return pick("(p.taken_at IS NOT NULL AND (p.taken_at < ? OR (p.taken_at = ? AND p.id < ?))) OR p.taken_at IS NULL",
                    [cur_taken, cur_taken, cur_id], "p.taken_at IS NULL, p.taken_at DESC, p.id DESC")
    return pick("p.taken_at IS NOT NULL AND (p.taken_at > ? OR (p.taken_at = ? AND p.id > ?))",
                [cur_taken, cur_taken, cur_id], "p.taken_at ASC, p.id ASC")


@bp.route("/api/photos/<int:photo_id>/neighbors")
def api_photo_neighbors(photo_id):
    """상세보기 이전/다음 화살표용: 지금 필터 안에서 촬영일(taken_at) 순서상 바로 이웃한 사진.

    화면의 목록 순서(섞어서·선호순·최근 업데이트순 등)와 상관없이 시간 연속성을 지키게 합니다.
    지금 목록과 같은 필터(year·month·folder·dir·tag·from·to·type·liked·has·q·sensitive_only …)를 그대로 받습니다.
    order=asc(기본): 다음 = 더 나중에 찍은 사진(그날 보기·폴더 보기와 같은 방향), order=desc: 다음 = 더 먼저 찍은 사진.
    prev_items·next_items 는 상세보기 아래 미리보기 줄용으로, 현재 사진에서 가까운 것부터 최대 2장씩입니다.
    현재 사진이 이 필터 밖이면 in_scope=false 를 돌려주고, 화면은 목록 순서로 대신 넘깁니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    denied = _hidden_forbidden()
    if denied:
        return denied
    denied = _sensitive_forbidden()
    if denied:
        return denied
    denied = _missing_forbidden()
    if denied:
        return denied
    order = "desc" if request.args.get("order") == "desc" else "asc"
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        where, params = _filters(conn=conn, cfg=cfg)
        where += [_visibility_clause()]
        if not _filters_missing():
            where.append(LIVE_FILE_SQL)
        if request.args.get("sensitive_only") == "1":
            where.append(SENSITIVE_SQL)
        if request.args.get("hidden_only") == "1":
            where.append(HIDDEN_SQL)
        where_sql = " AND ".join(where)
        cur = conn.execute(f"SELECT {NEIGHBOR_COLUMNS} FROM photos p WHERE p.id = ? AND ({where_sql})",
                           [photo_id] + params).fetchone()
        if cur is None:   # 지금 필터 밖의 사진(예: 휴지통·묶음 화면) — 화면이 목록 순서로 넘깁니다
            return jsonify({"in_scope": False, "order": order, "prev": None, "next": None})
        to_item = lambda r: {"id": r["id"], "taken_at": r["taken_at"], "media_type": r["media_type"],
                             "rotation": r["rotation"] or 0}
        prev_items = [to_item(r) for r in _neighbor_photos(conn, where_sql, params, cur, order, "prev")]
        next_items = [to_item(r) for r in _neighbor_photos(conn, where_sql, params, cur, order, "next")]
        return jsonify({"in_scope": True, "order": order, "current": to_item(cur),
                        "prev": prev_items[0] if prev_items else None, "next": next_items[0] if next_items else None,
                        "prev_items": prev_items, "next_items": next_items})
    finally:
        conn.close()


@bp.route("/api/photos/impressions", methods=["POST"])
def api_photo_impressions():
    """목록에서 썸네일이 일정 시간 보인 사진의 노출수(view_count)를 +1 (로그인한 사용자).
    body: {ids: [사진 id...]} 또는 {sha256s: [sha256...]}. 중복은 한 번만 셉니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON 본문이 필요합니다"}), 400
    raw_ids, raw_shas = body.get("ids") or [], body.get("sha256s") or []
    if not isinstance(raw_ids, list) or not isinstance(raw_shas, list):
        return jsonify({"error": "ids·sha256s 는 배열이어야 합니다"}), 400
    ids = []
    for v in raw_ids:
        if isinstance(v, bool):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in ids:
            ids.append(n)
    shas = []
    for v in raw_shas:
        s = str(v or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", s) and s not in shas:
            shas.append(s)
    if not ids and not shas:
        return jsonify({"success": True, "updated": 0})
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        targets = []
        if ids:
            for chunk in _chunks(ids[:IMPRESSIONS_MAX]):
                for (sha,) in conn.execute(
                        f"SELECT sha256 FROM photos WHERE id IN ({','.join('?' * len(chunk))}) ORDER BY id", chunk):
                    if sha not in targets:
                        targets.append(sha)
        for sha in shas[:IMPRESSIONS_MAX]:
            if sha not in targets:
                targets.append(sha)
        # DB 에 있는 사진(photos)의 sha256 만 기록합니다 (없는 주소로 photo_flags 가 생기지 않게)
        existing = set()
        for chunk in _chunks(targets):
            for (sha,) in conn.execute(
                    f"SELECT sha256 FROM photos WHERE sha256 IN ({','.join('?' * len(chunk))})", chunk):
                existing.add(sha)
        targets = [sha for sha in targets if sha in existing][:IMPRESSIONS_MAX]
        if not targets:
            return jsonify({"success": True, "updated": 0})
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def write_impressions():
            conn.executemany(
                """INSERT INTO photo_flags (sha256, view_count, updated_at) VALUES (?, 1, ?)
                   ON CONFLICT(sha256) DO UPDATE SET
                       view_count = COALESCE(photo_flags.view_count, 0) + 1, updated_at = excluded.updated_at""",
                [(sha, ts) for sha in targets])
            conn.commit()

        with_db_retry(conn, write_impressions, immediate=True)
        _invalidate_weight_cache()
        return jsonify({"success": True, "updated": len(targets)})
    except sqlite3.Error as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/click", methods=["POST"])
def api_photo_click(photo_id):
    """목록에서 사진을 열어 상세보기를 본 횟수(click_count) +1 (로그인한 사용자).
    view_count 가 click_count 보다 작아지지 않게 함께 맞춥니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def write_click():
            conn.execute(
                """INSERT INTO photo_flags (sha256, click_count, view_count, updated_at) VALUES (?, 1, 1, ?)
                   ON CONFLICT(sha256) DO UPDATE SET
                       click_count = COALESCE(photo_flags.click_count, 0) + 1,
                       view_count = MAX(COALESCE(photo_flags.view_count, 0), COALESCE(photo_flags.click_count, 0) + 1),
                       updated_at = excluded.updated_at""",
                (row["sha256"], ts))
            conn.commit()

        with_db_retry(conn, write_click, immediate=True)
        _invalidate_weight_cache()
        st = conn.execute("SELECT view_count, click_count FROM photo_flags WHERE sha256 = ?",
                          (row["sha256"],)).fetchone()
        return jsonify({"success": True, "view_count": st["view_count"], "click_count": st["click_count"]})
    except sqlite3.Error as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


GEO_MAX_POINTS = 30000


@bp.route("/api/photos/geo")
def api_photo_geo():
    """지도용: 지금 필터에 맞고 촬영 위치(GPS)가 있는 사진의 [id, 위도, 경도, 촬영일, 동영상 여부] 목록."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    denied = _hidden_forbidden()
    if denied:
        return denied
    denied = _sensitive_forbidden()   # 조건: 🔒 민감 사진은 관리자만 지도에도 표시합니다
    if denied:
        return denied
    denied = _missing_forbidden()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"total": 0, "points": []})
    try:
        where, params = _filters(conn=conn, cfg=cfg)
        where += [_visibility_clause()]
        if not _filters_missing():
            where.append(LIVE_FILE_SQL)
        where_sql = " AND ".join(where)
        total = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {where_sql}", params).fetchone()[0]
        # (0, 0) 은 위치를 못 잡은 기기가 넣는 값이라 뺍니다
        rows = conn.execute(
            f"""SELECT p.id, p.gps_latitude, p.gps_longitude, p.taken_at, p.media_type = 'video'
                FROM photos p WHERE {where_sql} AND p.gps_latitude IS NOT NULL AND p.gps_longitude IS NOT NULL
                  AND p.gps_latitude BETWEEN -90 AND 90 AND p.gps_longitude BETWEEN -180 AND 180
                  AND NOT (abs(p.gps_latitude) < 0.0001 AND abs(p.gps_longitude) < 0.0001)
                ORDER BY p.taken_at DESC LIMIT ?""", params + [GEO_MAX_POINTS]).fetchall()
        return jsonify({"total": total, "limited": len(rows) >= GEO_MAX_POINTS,
                        "points": [[r[0], round(r[1], 6), round(r[2], 6), r[3], int(r[4] or 0)] for r in rows]})
    finally:
        conn.close()


@bp.route("/api/photos/duplicates")
def api_photo_duplicates():
    """같은 내용(SHA-256)이 2곳 이상에 있는 사진."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"groups": [], "total": 0})
    try:
        page = max(1, request.args.get("page", 1, type=int))
        per_page = min(100, request.args.get("per_page", 30, type=int))
        vis = _visibility_clause()
        sub = f"""SELECT p.id FROM photos p JOIN photo_files f ON f.photo_id = p.id AND f.missing = 0
                  WHERE {vis} GROUP BY p.id HAVING COUNT(*) > 1"""
        total = conn.execute(f"SELECT COUNT(*) FROM ({sub})").fetchone()[0]
        rows = conn.execute(f"{SUMMARY_SELECT} WHERE p.id IN ({sub}) ORDER BY p.size_bytes DESC LIMIT ? OFFSET ?",
                            [per_page, (page - 1) * per_page]).fetchall()
        admin = _auth["is_admin"]()
        summaries = {it["id"]: it for it in _photo_summaries(conn, rows, admin, cfg=cfg)}
        groups = []
        for r in rows:
            frows = conn.execute(
                """SELECT f.id, f.media_id, f.rel_path, f.modified_at, m.name FROM photo_files f
                   JOIN media m ON m.id = f.media_id
                   WHERE f.photo_id = ? AND f.missing = 0 ORDER BY m.name, f.rel_path""", (r["id"],)).fetchall()
            ai = photo_dedupe.keepers_for(conn, r["sha256"], frows)
            keep = _default_keepers(frows, ai)
            files = [{"id": f["id"], "media": f["name"], "rel_path": f["rel_path"], "path": f"{f['name']}:{f['rel_path']}",
                      "keep": f["id"] in keep} for f in frows]
            groups.append({"photo": summaries[r["id"]], "files": files,
                           "ai": [{"file_id": v[0], "reason": v[1], "model": v[2]} for v in ai.values()]})
        return jsonify({"total": total, "page": page, "groups": groups})
    finally:
        conn.close()


SIMILAR_VIEWS = ("all", "burst", "other", "same")


def _similar_diffs_all_other(diffs, frames):
    """모든 사진의 비교 결과가 'other'(그림이 다름)로 확인됐는지 — 화면의 '그림이 서로 다름' 판정과 같은 조건.
    아직 비교하지 않은 사진(pending)이 하나라도 있으면 False(묶음을 숨기지 않음)."""
    notes = [diffs.get(pid) for pid in frames]
    notes = [d for d in notes if d and d.get("kind") != "base"]
    return bool(notes) and not any(d.get("pending") for d in notes) and all(d.get("kind") == "other" for d in notes)


def _similar_group_all_other(checks, info, g):
    """연속 촬영이 아닌 묶음 하나가 '그림이 서로 다름'만 있는 묶음인지 (대표와 나머지를 비교한 결과로 판정)."""
    frames = g["ids"][:photo_burst.GIF_MAX_FRAMES]
    photos = {i: info[i] for i in frames if i in info}
    if len(photos) != len(frames):
        return False   # 정보가 빠진 사진이 있으면 판정하지 않고 그대로 보여 줍니다
    try:
        best = photo_diff.best_of(checks, [photos[i] for i in frames])
        if best is None:
            best = frames[0]
        diffs = photo_diff.group_notes(checks, photos, frames, [], best, False)
    except KeyError:
        return False
    return _similar_diffs_all_other(diffs, frames)


@bp.route("/api/photos/similar")
def api_photo_similar():
    """🪞 비슷한 사진 정리 (관리자): 이어서 찍은 사진과 그 밖의 비슷한 사진 묶음을 겹치지 않게 모아 줍니다.
    ?view=all|burst|other|same &offset= &per_page= &max_distance= &max_gap=
    burst 묶음의 photos 는 GIF 장면(frames 장, 촬영 순서대로) 다음에 딸린 비슷한 사진입니다.
    skip 은 다른 날 찍어 처음에는 빼 두는 사진, best_id 는 추천 대표 사진, counts 는 view 별 묶음 수.
    diffs 는 사진마다 무엇이 다른지 {id: {kind, text, ref, pending}} — pending 은 /similar/compare 가 그림을 비교해 채웁니다.
    same 은 그림이 같은 사진끼리만 모은 묶음이며 all 의 묶음과 겹칩니다. same_pending 은 아직 비교하지 않은 쌍,
    same_bytes 는 묶음마다 한 장만 남기면 줄어드는 크기입니다."""
    denied = _require_admin()
    if denied:
        return denied
    view = request.args.get("view") or "all"
    if view not in SIMILAR_VIEWS:
        return jsonify({"error": f"view 는 {', '.join(SIMILAR_VIEWS)} 중 하나입니다"}), 400
    try:
        max_distance, max_gap = _burst_limits(request.args)
    except (TypeError, ValueError):
        return jsonify({"error": "max_distance, max_gap 은 숫자여야 합니다"}), 400
    offset = max(0, request.args.get("offset", 0, type=int))
    per_page = max(1, min(50, request.args.get("per_page", 15, type=int)))
    show_other = request.args.get("show_other") == "1"   # '그림이 서로 다름'만 있는 묶음을 접힌 토글에서 펼쳐 볼 때
    conn, cfg = _db()
    if conn is None:
        return jsonify({"groups": [], "total": 0, "offset": offset, "counts": dict.fromkeys(SIMILAR_VIEWS, 0),
                        "hidden_other": 0, "show_other": show_other})
    try:
        state = conn.execute("""SELECT (SELECT COUNT(*) FROM photo_similar_pairs), (SELECT COUNT(*) FROM photo_files WHERE missing = 0),
                                       (SELECT MAX(id) FROM photos), (SELECT MAX(last_scan_finished_at) FROM media),
                                       (SELECT COUNT(*) || MAX(updated_at) FROM photo_flags WHERE sensitive = 1)""").fetchone()
        key = (max_distance, max_gap, _visibility_clause(), tuple(state))
        groups = _similar_cache.get(key)
        if groups is None:
            allowed = {r[0] for r in conn.execute(f"SELECT p.id FROM photos p WHERE {_visibility_clause()}")}
            groups = photo_burst.cleanup_groups(conn, max_distance, max_gap, allowed)
            _similar_cache.clear()
            _similar_cache[key] = groups
        same, same_pending = _same_picture_groups(conn, key)
        checks = photo_diff.load_checks(conn)
        # 🪞 '그림이 서로 다름'(other)만 있는 묶음은 기본 목록에서 숨깁니다 — 표시 단계 필터링(photo_similar_pairs·캐시는 그대로).
        # 연속 촬영 묶음 · 그림 같음/비슷한 그림(줄인 사본) · 아직 비교하지 않은 사진이 섞인 묶음은 그대로 보여 줍니다.
        full_groups = groups
        plain = [g for g in full_groups if not g["burst"]]
        info_all = photo_diff.load(conn, [pid for g in plain for pid in g["ids"][:photo_burst.GIF_MAX_FRAMES]])
        hidden_ids = {id(g) for g in plain if _similar_group_all_other(checks, info_all, g)}
        hidden_other = len(hidden_ids)
        counts = {"all": len(full_groups) - hidden_other, "burst": sum(g["burst"] for g in full_groups)}
        counts["other"] = counts["all"] - counts["burst"]
        counts["same"] = len(same)
        # 📎 HEIC·JPG 짝 탭 숫자 (짝 묶음 수). 무거운 그림 비교는 하지 않고 목록만 셉니다
        heic_count = _heic_count_cache.get(key)
        if heic_count is None:
            heic_count = len(heic_pairs.find_pairs(conn, _visibility_clause()))
            _heic_count_cache.clear()
            _heic_count_cache[key] = heic_count
        counts["heic"] = heic_count
        if view == "same":
            groups = [{"burst": False, "ids": [p["id"] for p in g], "extra": [], "far": [], "seconds": None, "loose": False,
                       "days": len({p["taken_at"][:10] for p in g if p["taken_at"]})} for g in same]
        else:
            groups = list(full_groups) if view == "all" else [g for g in full_groups if g["burst"] == (view == "burst")]
            if not show_other:
                groups = [g for g in groups if id(g) not in hidden_ids]
        if view == "other":
            groups.sort(key=lambda g: len(g["ids"]), reverse=True)   # 큰 묶음부터 (같으면 최근 것부터)
        elif view == "burst":
            # 🎞 연속 사진은 장수가 많은 묶음부터 (같으면 최근에 찍은 것부터)
            groups.sort(key=lambda g: (len(g["ids"]) + len(g["extra"]), g["latest"], g["ids"][0]), reverse=True)
        out = []
        for g in groups[offset:offset + per_page]:
            frames = g["ids"][:photo_burst.GIF_MAX_FRAMES]
            ids = (frames + g["extra"])[:photo_burst.GIF_MAX_FRAMES]
            quality = conn.execute(
                f"""SELECT id, sharpness, clipped_ratio, width, height, {LIKED_SQL} AS liked FROM photos p
                    WHERE id IN ({','.join('?' * len(frames))})""", frames).fetchall()
            # 좋아요한 사진이 있으면 그 안에서 고릅니다
            liked = {q["id"] for q in quality if q["liked"]}
            info = photo_diff.load(conn, ids)
            # 모든 보기에 같은 대표 규칙: 좋아요 → 직접 쓴 설명 → HEIC → 고해상도(날짜 있음) 원본 JPG → 줄인 사본
            # 크기까지 같은 JPG 사본끼리는 자동 정리와 같은 순서 (photo_diff.best_same)
            best = photo_diff.best_of(checks, [info[i] for i in frames if i in info], liked)
            if best is None and frames:
                best = frames[0]
            rows = conn.execute(f"{SUMMARY_SELECT} WHERE p.id IN ({','.join('?' * len(ids))})", ids).fetchall()
            photos = _photo_summaries(conn, rows, True, cfg=cfg)
            photos.sort(key=lambda it: ids.index(it["id"]))
            out.append({"burst": g["burst"], "count": len(g["ids"]) + len(g["extra"]), "frames": len(frames),
                        "all_other": id(g) in hidden_ids,
                        "seconds": g["seconds"], "loose": g["loose"], "days": g["days"],
                        "skip": [pid for pid in g["far"] if pid in ids],
                        "diffs": photo_diff.group_notes(checks, info, frames, ids[len(frames):], best, g["burst"]),
                        "best_id": best, "photos": photos})
        return jsonify({"total": len(groups), "offset": offset, "per_page": per_page, "groups": out, "counts": counts,
                        "hidden_other": hidden_other, "show_other": show_other,
                        "same_pending": len(same_pending),
                        "same_bytes": sum(sum(z) - max(z) for z in ([p["size_bytes"] or 0 for p in g] for g in same)),
                        "max_distance": max_distance, "max_gap": max_gap})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


_heic_check_lock = threading.Lock()   # 원본을 읽는 그림 비교는 한 번에 한 요청만 합니다


def _same_picture_groups(conn, key=None):
    """그림이 같은 사진 묶음과 아직 비교하지 않은 쌍 (지금 볼 수 있는 사진만)."""
    pairs = _same_pairs_cache.get(key) if key else None
    if pairs is None:
        allowed = {r[0] for r in conn.execute(f"SELECT p.id FROM photos p WHERE {_visibility_clause()}")}
        pairs = photo_diff.same_candidates(conn, allowed)
        if key:
            _same_pairs_cache.clear()
            _same_pairs_cache[key] = pairs
    return photo_diff.same_groups(photo_diff.load_checks(conn), pairs)


@bp.route("/api/photos/similar/compare", methods=["POST"])
def api_photo_similar_compare():
    """🔍 비슷한 사진의 실제 그림을 몇 초 동안 비교합니다 (관리자). 화면은 남은 것이 없을 때까지 이어서 부릅니다.
    {"pairs": [[기준 사진 id, 사진 id], ...]} → {"done", "diffs": {사진 id: {kind, text, ref, pending}}}
    {"same": true} → 그림이 같은 사본 후보를 비교하고 {"done", "same_pending"}"""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    asked = body.get("pairs") or []
    if not isinstance(asked, list) or len(asked) > 200 or not all(
            isinstance(p, list) and len(p) == 2 and all(type(i) is int for i in p) for p in asked):
        return jsonify({"error": "pairs 는 [기준 사진 id, 사진 id] 목록이어야 합니다 (200개까지)"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"done": 0, "diffs": {}, "same_pending": 0})
    try:
        photos = photo_diff.load(conn, [i for p in asked for i in p])
        pairs = [(photos[a], photos[b]) for a, b in asked if a in photos and b in photos and a != b]
        if body.get("same"):
            todo = _same_picture_groups(conn)[1]
        else:
            checks = photo_diff.load_checks(conn)
            todo = [(a, b) for a, b in pairs if photo_diff.note(checks, a, b)["pending"]]
        done = 0
        if todo and _heic_check_lock.acquire(blocking=False):
            try:
                done = heic_pairs.check_pairs(conn, [photo_diff.pair_order(a, b) for a, b in todo],
                                              lambda pid: _source_path(conn, cfg, pid))
            finally:
                _heic_check_lock.release()
        checks = photo_diff.load_checks(conn)
        return jsonify({"done": done, "diffs": {b["id"]: photo_diff.note(checks, a, b) for a, b in pairs},
                        "same_pending": len(todo) - done if body.get("same") else None})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/heic-pairs")
def api_photo_heic_pairs():
    """📎 HEIC 와 거기서 변환된 JPG 의 짝 (관리자). ?kind=same|check &page= &per_page=
    same 은 정리 후보, check 는 편집본 등 확인이 필요한 JPG (reasons). counts·bytes 는 kind 와 상관없는 전체 값입니다.
    아직 그림을 비교하지 않은 짝은 요청마다 몇 초씩 비교하고, 남은 수를 pending 으로 알려 줍니다 (그동안은 check)."""
    denied = _require_admin()
    if denied:
        return denied
    kind = request.args.get("kind") or ""
    if kind not in ("", "same", "check"):
        return jsonify({"error": "kind 는 same 또는 check 입니다"}), 400
    counts, sizes = {"same": 0, "check": 0}, {"same": 0, "check": 0}
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(100, max(1, request.args.get("per_page", 30, type=int)))
    conn, cfg = _db()
    if conn is None:
        return jsonify({"groups": [], "total": 0, "page": page, "counts": counts, "bytes": sizes, "pending": 0})
    try:
        found = heic_pairs.find_pairs(conn, _visibility_clause())
        todo = [(g["heic"], j) for g in found for j in g["jpgs"] if j["unchecked"]]
        if todo and _heic_check_lock.acquire(blocking=False):
            try:
                heic_pairs.check_pairs(conn, todo, lambda pid: _source_path(conn, cfg, pid))
            finally:
                _heic_check_lock.release()
            found = heic_pairs.find_pairs(conn, _visibility_clause())
        pending = sum(j["unchecked"] for g in found for j in g["jpgs"])
        groups = []
        for g in found:
            for j in g["jpgs"]:
                counts[j["kind"]] += 1
                sizes[j["kind"]] += j["size_bytes"] or 0
            jpgs = [j for j in g["jpgs"] if not kind or j["kind"] == kind]
            if jpgs:
                groups.append((g["heic"], jpgs))
        shown = groups[(page - 1) * per_page: page * per_page]
        ids = [it["id"] for heic, jpgs in shown for it in (heic, *jpgs)]
        rows = conn.execute(f"{SUMMARY_SELECT} WHERE p.id IN ({','.join('?' * len(ids))})", ids).fetchall() if ids else []
        photos = {it["id"]: it for it in _photo_summaries(conn, rows, True, cfg=cfg)}
        out = [{"heic": photos[heic["id"]],
                "jpgs": [{"photo": photos[j["id"]], "kind": j["kind"], "reasons": j["reasons"]} for j in jpgs]}
               for heic, jpgs in shown]
        return jsonify({"groups": out, "total": len(groups), "page": page, "per_page": per_page,
                        "counts": counts, "bytes": sizes, "pending": pending})
    finally:
        conn.close()


_burst_lock = threading.Lock()   # GIF 는 한 번에 하나만 만듭니다 (라즈베리파이 메모리·CPU 보호)


def _burst_limits(source):
    """연속 촬영 기준 (max_distance, max_gap). source: 쿼리스트링이나 JSON 본문. 숫자가 아니면 ValueError·TypeError."""
    distance = int(source.get("max_distance", SIMILAR_FILTER_DISTANCE))
    gap = int(source.get("max_gap", photo_burst.DEFAULT_MAX_GAP))
    return (min(pix.SIMILAR_MAX_DISTANCE, max(0, distance)), min(photo_burst.MAX_GAP_LIMIT, max(1, gap)))


def _burst_frame_ms(source):
    """GIF 프레임 간격(ms). frame_ms 또는 예전 이름 delay_ms·duration_ms 별칭 — 기본 300, 80~2000ms 범위.
    숫자가 아니거나 범위 밖이면 ValueError."""
    raw = source.get("frame_ms", source.get("duration_ms", source.get("delay_ms", photo_burst.GIF_DEFAULT_DELAY_MS)))
    return photo_burst.parse_frame_ms(raw)


def _burst_use_enhanced(source):
    """GIF 재료로 캐시된 ✨ 자동 보정본을 쓸지 (기본 True — 보정본이 있는 프레임만 보정본, 나머지는 원본)."""
    if not isinstance(source, dict):
        return True
    raw = source.get("use_enhanced", True)
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


class BurstGifError(Exception):
    """연속 사진 GIF 생성이 거부된 사유 (HTTP 상태·기계 판독 코드 포함)."""

    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code

    def response(self):
        payload = {"error": self.message}
        if self.code:
            payload["error_code"] = self.code
        return jsonify(payload), self.status


GIF_CLEANUP_MODES = ("keep_all", "keep_rep", "delete_all")   # 원본 유지 · 대표만 남김 · 모두 정리함으로


def resolve_cleanup_mode(body):
    """요청 본문의 cleanup_mode 를 읽습니다. keep_all | keep_rep | delete_all.
    없으면 예전 cleanup 불리언과 하위 호환합니다 (cleanup=True → keep_rep, False/미지정 → keep_all).
    잘못된 값이면 ValueError."""
    if not isinstance(body, dict):
        return "keep_all"
    raw = body.get("cleanup_mode")
    if raw is None or raw == "":
        return "keep_rep" if body.get("cleanup") is True else "keep_all"
    if not isinstance(raw, str) or raw.strip() not in GIF_CLEANUP_MODES:
        raise ValueError("cleanup_mode 는 keep_all, keep_rep, delete_all 중 하나여야 합니다")
    return raw.strip()


def create_burst_gif_for_ids(ids, keep_id, max_distance=SIMILAR_FILTER_DISTANCE, max_gap=None,
                             size=800, delay_ms=300, cleanup=False, actor="대시보드", output_dir=None,
                             selection=False, cleanup_mode=None, use_enhanced=True):
    """연속으로 찍은 사진 id 들로 GIF 를 만들어 저장합니다.

    관리자 화면(/api/photos/bursts/gif)과 아이폰 정리 탭(/api/phone/bursts/gif)이 함께 씁니다.
    호출자가 입력 형식(두 장 이상·대표 포함·지원 크기·간격)은 먼저 확인합니다.
    output_dir: 매체 루트 기준 저장 폴더 (None 이면 대표 사진과 같은 폴더). 잘못된 경로는 BurstGifError(400).
    cleanup_mode: keep_all(원본 유지) | keep_rep(대표 사진만 남김) | delete_all(모든 원본 정리함으로).
                  None 이면 예전 cleanup 불리언과 하위 호환합니다 (cleanup=True → keep_rep, False → keep_all).
    use_enhanced: True(기본)면 ✨ 자동 보정 캐시(.runtime/enhanced_cache)가 있는 프레임만 보정본 JPEG 로 넣고,
                  캐시가 없는 프레임은 원본+보기 회전으로 넣습니다. False 면 모두 원본으로 만듭니다.
    selection=True 면 연속 촬영 묶음이 아닌 임의로 고른 사진(photo_ids)으로도 만듭니다. 이때 사진이 실제로
    있는지·이미지인지(동영상·움직이는 GIF 아님)·관리자가 다룰 수 있는지 확인하고 촬영 시각 순으로 정렬합니다.
    selection=False(기본)면 DB 기준으로 연속 촬영 묶음인지 다시 확인하고, 성공하면 result dict 를 돌려줍니다.
    실패는 BurstGifError. 원본 사진은 GIF 파일 저장·DB 등록이 모두 끝난 뒤에만 cleanup_mode 에 따라 정리함(.photo_trash)으로 옮깁니다."""
    if cleanup_mode is None:
        mode = "keep_rep" if cleanup is True else "keep_all"
    elif cleanup_mode not in GIF_CLEANUP_MODES:
        raise BurstGifError("cleanup_mode 는 keep_all, keep_rep, delete_all 중 하나여야 합니다", 400, "bad_cleanup_mode")
    else:
        mode = cleanup_mode
    if max_gap is None:
        max_gap = photo_burst.DEFAULT_MAX_GAP
    if output_dir is not None:
        try:
            photo_burst.normalize_output_dir(output_dir)   # 매체 루트 기준 상대 경로인지만 먼저 확인 (실제 적용은 create_burst_gif)
        except photo_burst.BurstError as exc:
            raise BurstGifError(str(exc), 400, "bad_output_dir")
    if not _burst_lock.acquire(blocking=False):
        raise BurstGifError("다른 GIF 를 만드는 중입니다. 잠시 뒤 다시 시도해 주세요", 409, "busy")
    conn = None
    try:
        conn, cfg = _db()
        if conn is None:
            raise BurstGifError("photo index DB가 없습니다", 404)
        wanted = set(ids)
        if selection:
            # 임의로 고른 사진(photo_ids): 묶음 여부와 상관없이 DB 에서 직접 검증합니다
            marks = ",".join("?" * len(wanted))
            rows = conn.execute(
                f"""SELECT p.id, p.taken_at, COALESCE(p.media_type, 'image') AS media_type,
                           COALESCE(p.format, '') AS format, COALESCE(p.is_animated, 0) AS is_animated,
                           COALESCE((SELECT COALESCE(f.file_name, f.rel_path) FROM photo_files f
                                       WHERE f.photo_id = p.id AND f.missing = 0 ORDER BY f.id LIMIT 1),
                                    (SELECT COALESCE(f.file_name, f.rel_path) FROM photo_files f
                                       WHERE f.photo_id = p.id ORDER BY f.id LIMIT 1), '') AS file_name
                    FROM photos p WHERE p.id IN ({marks})""", list(wanted)).fetchall()
            found = {r["id"]: r for r in rows}
            missing = sorted(wanted - set(found))
            if missing:
                raise BurstGifError(f"사진 {len(missing)}장을 찾을 수 없습니다. 목록을 새로고침해 주세요", 400, "photo_not_found")
            # is_animated 만으로는 막지 않습니다 — MPO·ARW 처럼 정지 사진인데 Pillow 가 여러 장면으로 보는 컨테이너가 있어
            # 실제로 움직이는 포맷(GIF·WEBP·PNG)일 때만 GIF 재료로 못 씁니다 (photo_burst.can_be_gif_material)
            if any(not photo_burst.can_be_gif_material(found[i]["media_type"], found[i]["format"], found[i]["is_animated"])
                   for i in wanted):
                raise BurstGifError("동영상이나 움직이는 GIF 는 GIF 재료로 쓸 수 없습니다", 400, "not_image")
            # 관리자 전용 경로지만 숨김·민감 사진은 관리자만 다룰 수 있는지 한 번 더 확인합니다
            if any(_get_visible_photo(conn, i, allow_sensitive=True) is None for i in wanted):
                raise BurstGifError("GIF 로 만들 수 없는 사진이 있습니다", 403, "photo_forbidden")
            # 화면의 선택 순서와 상관없이 촬영 시각 순(시각이 없으면 맨 뒤)으로 프레임을 놓습니다.
            # 같은 초에 여러 장이면 id(업로드 순)가 아니라 파일 이름 자연 숫자 순 (IMG_4664 → IMG_4665_1 → IMG_4666_1)
            times = {r["id"]: photo_burst.shot_time(r["taken_at"]) for r in rows}
            ids = sorted(found, key=lambda i: (times[i] is None, times[i] or datetime.min,
                                               pix.natural_key(found[i]["file_name"]), i))
        else:
            # 화면·앱이 보낸 목록을 그대로 믿지 않고 지금 DB 기준으로 연속 촬영인지 다시 확인합니다
            group = next((g["ids"] for g in photo_burst.burst_groups(conn, max_distance, max_gap) if keep_id in g["ids"]), [])
            if not wanted <= set(group):
                raise BurstGifError("연속으로 찍은 묶음이 아닌 사진이 있습니다. 목록을 새로고침해 주세요", 400, "not_burst")
            ids = [i for i in group if i in wanted]
        sources = {i: _source_path(conn, cfg, i) for i in ids}
        lost = [i for i in ids if sources[i] is None]
        if lost:
            raise BurstGifError(f"원본이 연결된 매체에 없는 사진이 {len(lost)}장 있어 만들지 않았습니다",
                                409, "source_missing")
        try:
            # ✨ 자동 보정 캐시 경로는 enhance.py 헬퍼를 그대로 재사용합니다 (캐시 파일이 없으면 원본 사용)
            finder = None
            if use_enhanced:
                try:
                    import enhance as enhance_api
                    finder = enhance_api.find_cached_enhanced
                except Exception:
                    finder = None
            gif = photo_burst.create_burst_gif(conn, cfg, ids, keep_id, sources, size, delay_ms, actor=actor,
                                               output_dir=output_dir, use_enhanced=bool(use_enhanced),
                                               enhanced_finder=finder)
        except photo_burst.BurstError as exc:
            raise BurstGifError(str(exc), 409)
        except sqlite3.OperationalError as exc:
            if _is_db_locked(exc):
                raise BurstGifError(DB_BUSY_MESSAGE, 503, "db_busy")
            raise BurstGifError(f"사진 DB 오류가 발생했습니다. 잠시 후 다시 시도해 주세요. ({exc})", 503, "db_error")
        except (OSError, ValueError) as exc:
            raise BurstGifError(f"GIF 를 만들지 못했습니다 (원본은 그대로입니다): {exc}", 500)
        result = {"success": True, "gif_id": gif["photo_id"], "path": gif["path"], "existing": gif["existing"],
                  "frames": len(ids), "batch": None, "moved": 0, "skipped": [],
                  "frame_ms": delay_ms, "delay_ms": delay_ms, "note": gif.get("note"),
                  "output_dir": os.path.dirname(gif["path"]), "cleanup_mode": mode,
                  "width": gif.get("width"), "height": gif.get("height"),
                  "use_enhanced": bool(use_enhanced), "enhanced_frames": int(gif.get("enhanced_frames") or 0)}
        if mode != "keep_all":
            # delete_all 은 대표 사진까지 포함해 모든 원본을, keep_rep 는 대표만 남기고 나머지를 정리함으로 옮깁니다.
            # 여기에 오기 전에 create_burst_gif 가 GIF 파일 저장·색인·메타데이터 기록을 모두 끝냈습니다.
            remove = [i for i in ids if (mode == "delete_all" or i != keep_id)]
            marks = ",".join("?" * len(remove))
            remove_files = conn.execute(
                f"""SELECT f.id, f.photo_id, f.rel_path, f.file_name, m.name AS media FROM photo_files f
                    JOIN media m ON m.id = f.media_id WHERE f.missing = 0 AND f.photo_id IN ({marks})
                    ORDER BY f.id""", remove).fetchall()
            file_ids = [r["id"] for r in remove_files]
            keep_path = conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 LIMIT 1",
                                     (keep_id,)).fetchone()
            if mode == "delete_all":
                # 다 지워도 남는 것은 새로 만든 GIF — kept_map 은 GIF 사진으로 연결합니다
                kept_map = {i: (gif["photo_id"], gif["path"]) for i in remove}
            else:
                kept_map = {i: (keep_id, keep_path[0] if keep_path else None) for i in remove}
            batch = pix.new_batch("gif")
            res = pix.trash_files(conn, cfg, file_ids, "gif", batch, kept_map)
            skipped_labels = {p for p, _ in res["skipped"]}
            order = {pid: n for n, pid in enumerate(remove)}
            moved_names = [r["file_name"] or r["rel_path"].rsplit("/", 1)[-1] for r in sorted(
                remove_files, key=lambda r: order.get(r["photo_id"], 0))
                if f"{r['media']}:{r['rel_path']}" not in skipped_labels]
            if moved_names:
                try:
                    note = photo_burst.record_gif_cleanup(conn, gif["photo_id"], moved_names)
                    if note:
                        result["note"] = note
                except sqlite3.Error as exc:   # 정리 기록은 이미 끝났습니다 — 메모 갱신 실패로 실패 처리하지 않습니다
                    print(f"[!] GIF 정리함 이동 메타데이터를 남기지 못했습니다: {exc}", flush=True)
            result.update(batch=batch, moved=res["moved"],
                          skipped=[{"path": p, "reason": r} for p, r in res["skipped"]])
        _invalidate_caches()
        return result
    finally:
        if conn is not None:
            conn.close()
        _burst_lock.release()


@bp.route("/api/photos/bursts/gif", methods=["POST"])
def api_photo_burst_gif():
    """연속 사진을 촬영 순서대로 GIF 로 만들어 저장합니다 (관리자).
    body: {ids, keep_id, max_distance?, max_gap?, size?, frame_ms? (예전 이름 delay_ms?), cleanup_mode?, cleanup?, output_dir?}
    또는 {photo_ids, keep_id, ...} — 우클릭 메뉴 'GIF 만들기'로 임의로 고른 사진들. 이때는 연속 촬영 묶음이
    아니어도 되고, 서버가 존재·이미지 여부(동영상/움직이는 GIF 불가)·권한을 확인한 뒤 촬영 시각 순으로 놓습니다.
    frame_ms: 프레임 간격 80~2000ms (기본 300). output_dir: 매체 루트 기준 저장 폴더 (기본: 대표 사진과 같은 폴더).
    cleanup_mode: keep_all(원본 유지) | keep_rep(대표 사진만 남기기) | delete_all(모든 원본을 정리함으로).
    없으면 예전 cleanup 불리언과 하위 호환합니다 (cleanup=true → keep_rep, cleanup=false/미지정 → keep_all).
    use_enhanced: ✨ 자동 보정 캐시가 있는 프레임은 보정본으로, 없으면 원본으로 만듭니다 (기본 true, false 면 전부 원본).
    GIF 저장·등록이 끝난 뒤에만 원본을 정리함으로 옮기고 (되돌릴 수 있음), 응답에 cleanup_mode·moved·batch·skipped 를 돌려줍니다.
    새 GIF 의 photo_flags.note·photo_history 에 원본 목록·대표·간격·해상도·용량·정리함 이동을 기록합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    selection = body.get("photo_ids") is not None
    try:
        keep_id = int(body.get("keep_id"))
        if selection and not isinstance(body.get("photo_ids"), list):
            return jsonify({"error": "photo_ids 는 사진 id 배열이어야 합니다"}), 400
        raw_ids = body.get("photo_ids") if selection else (body.get("ids") or [])
        if not isinstance(raw_ids, list):
            return jsonify({"error": "ids, keep_id 가 필요합니다"}), 400
        wanted = set()
        for value in raw_ids:
            if isinstance(value, bool):
                raise ValueError("invalid photo id")
            n = int(value)
            if n <= 0:
                raise ValueError("invalid photo id")
            wanted.add(n)
        max_distance, max_gap = _burst_limits(body)
        size = int(body.get("size", 800))
    except (TypeError, ValueError):
        return jsonify({"error": "ids, keep_id 가 필요합니다"}), 400
    try:
        cleanup_mode = resolve_cleanup_mode(body)
    except ValueError as exc:
        return jsonify({"error": str(exc), "error_code": "bad_cleanup_mode"}), 400
    try:
        frame_ms = _burst_frame_ms(body)
    except (TypeError, ValueError):
        return jsonify({"error": f"사진 간격(frame_ms)은 {photo_burst.GIF_MIN_DELAY_MS}~{photo_burst.GIF_MAX_DELAY_MS}ms 사이 숫자여야 합니다"}), 400
    output_dir = body.get("output_dir")
    if output_dir is not None and not isinstance(output_dir, str):
        return jsonify({"error": "output_dir 은 폴더 경로 문자열이어야 합니다"}), 400
    use_enhanced = _burst_use_enhanced(body)
    if len(wanted) < 2 or keep_id not in wanted:
        return jsonify({"error": "대표 사진을 포함해 두 장 이상 골라야 합니다"}), 400
    if len(wanted) > photo_burst.GIF_MAX_FRAMES:
        return jsonify({"error": f"GIF 는 한 번에 {photo_burst.GIF_MAX_FRAMES}장까지 만들 수 있습니다"}), 400
    if size not in photo_burst.GIF_SIZES:
        return jsonify({"error": "지원하지 않는 GIF 크기입니다"}), 400
    try:
        result = create_burst_gif_for_ids(wanted, keep_id, max_distance, max_gap, size, frame_ms,
                                          cleanup=body.get("cleanup") is True, cleanup_mode=cleanup_mode,
                                          output_dir=output_dir, selection=selection, use_enhanced=use_enhanced)
    except BurstGifError as exc:
        return exc.response()
    return jsonify(result)


@bp.route("/api/photos/<int:photo_id>/animation")
def api_photo_animation(photo_id):
    """움직이는 GIF 원본 (미리보기 JPEG 는 첫 장면만 보여 주므로 크게 보기에서 씁니다)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None or row["format"] != "GIF":
            return jsonify({"error": "not found"}), 404
        src = _source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        try:
            resp = send_file(src, mimetype="image/gif", conditional=True)
        except OSError:
            return jsonify({"error": "GIF 파일을 읽지 못했습니다"}), 404
        resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=3600"
        return resp
    finally:
        conn.close()


def _get_visible_photo(conn, photo_id, allow_sensitive=False):
    """지금 요청에서 볼 수 있는 사진 한 장. 없거나 볼 수 없으면 None.
    allow_sensitive=True 는 관리자 전용 변경 API(회전·투표·메모·촬영일·AI 분석)에서
    민감 사진도 show_sensitive=1 없이 다루게 합니다 (관리자가 아니면 여전히 None → 404)."""
    row = conn.execute(f"SELECT p.*, {SENSITIVE_SQL} AS sensitive, {HIDDEN_SQL} AS hidden, {ROTATION_SQL} AS rotation, {LIKED_SQL} AS liked, "
                       f"{DISLIKED_SQL} AS disliked, {CROP_SQL} AS crop_json, {HIGHLIGHTS_SQL} AS highlights_json "
                       f"FROM photos p WHERE p.id = ?",
                       (photo_id,)).fetchone()
    if row is None:
        return None
    if row["sensitive"] and not _show_sensitive() and not (allow_sensitive and _auth["is_admin"]()):
        return None
    # 🙈 숨김 사진은 관리자만 열 수 있습니다 (2차 민감 비밀번호는 필요 없습니다). 비관리자에게는 없는 사진(404)입니다
    if row["hidden"] and not _auth["is_admin"]():
        return None
    # 🔖 비관리자에게 허용 사진 태그가 설정돼 있으면, 그 태그가 붙은 사진만 열 수 있습니다 (아니면 404)
    allowed = _allowed_tags_sql("p")
    if allowed and not conn.execute(
            f"SELECT 1 FROM photos p WHERE p.id = ? AND {allowed} LIMIT 1", (photo_id,)).fetchone():
        return None
    return row


# ── 🗂️ 파일 시각 메타데이터 (상세보기 정보 패널의 '파일 수정 시각'·'파일 생성 시각') ──────────────
# taken_at(EXIF 촬영일)이나 photo_files.modified_at(스캔 때 DB에 적은 UTC 수정 시각)과 별개로,
# 정보 패널에는 지금 디스크에 있는 그 파일 자체의 시각을 보여 줍니다.
#   · 파일 수정 시각 = stat.st_mtime
#   · 파일 생성 시각 = 리눅스 ext4 등의 birth time (statx STATX_BTIME, 또는 GNU stat --format=%W)
#     — 파일시스템이 birth time 을 지원하지 않으면(일부 FAT/NTFS·SMB) null 입니다.
# 두 값 모두 KST(UTC+9) 'YYYY-MM-DDTHH:MM:SS' ISO 표기 — photos.taken_at 과 같은 형식입니다.
FILE_TIME_KST = timezone(timedelta(hours=9))
_STATX_BTIME = 0x800            # STATX_BTIME (linux/stat.h)
_AT_FDCWD = -100
_statx_fn = None
_statx_checked = False


class _StatxTimestamp(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_int64), ("tv_nsec", ctypes.c_uint32), ("__reserved", ctypes.c_int32)]


class _Statx(ctypes.Structure):
    """struct statx (linux/stat.h) — 커널이 256바이트를 채우므로 크기를 정확히 맞춥니다."""
    _fields_ = [
        ("stx_mask", ctypes.c_uint32), ("stx_blksize", ctypes.c_uint32),
        ("stx_attributes", ctypes.c_uint64),
        ("stx_nlink", ctypes.c_uint32), ("stx_uid", ctypes.c_uint32), ("stx_gid", ctypes.c_uint32),
        ("stx_mode", ctypes.c_uint16), ("__spare0", ctypes.c_uint16),
        ("stx_ino", ctypes.c_uint64), ("stx_size", ctypes.c_uint64), ("stx_blocks", ctypes.c_uint64),
        ("stx_attributes_mask", ctypes.c_uint64),
        ("stx_atime", _StatxTimestamp), ("stx_btime", _StatxTimestamp),
        ("stx_ctime", _StatxTimestamp), ("stx_mtime", _StatxTimestamp),
        ("stx_rdev_major", ctypes.c_uint32), ("stx_rdev_minor", ctypes.c_uint32),
        ("stx_dev_major", ctypes.c_uint32), ("stx_dev_minor", ctypes.c_uint32),
        ("stx_mnt_id", ctypes.c_uint64), ("stx_dio_mem_align", ctypes.c_uint32),
        ("stx_dio_offset_align", ctypes.c_uint32),
        ("__spare3", ctypes.c_uint64 * 12),
    ]


def _statx_birthtime_epoch(path):
    """statx 로 birth time(epoch 초). statx 를 부를 수 없거나 파일시스템이 birth time 을 안 주면 None.
    반환: (statx사용가능여부, epoch 또는 None)"""
    global _statx_fn, _statx_checked
    if not _statx_checked:
        _statx_checked = True
        try:
            fn = ctypes.CDLL(None, use_errno=True).statx
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(_Statx)]
            fn.restype = ctypes.c_int
            _statx_fn = fn
        except (OSError, AttributeError):
            _statx_fn = None
    if _statx_fn is None:
        return False, None
    buf = _Statx()
    try:
        rc = _statx_fn(_AT_FDCWD, os.fsencode(str(path)), 0, _STATX_BTIME, ctypes.byref(buf))
    except (OSError, ValueError, ctypes.ArgumentError):
        return True, None
    if rc != 0:
        return False, None
    if not (buf.stx_mask & _STATX_BTIME) or buf.stx_btime.tv_sec <= 0:
        return True, None
    return True, buf.stx_btime.tv_sec + buf.stx_btime.tv_nsec / 1e9


def _file_birthtime_epoch(path):
    """파일 생성 시각(birth time, epoch 초 float). 지원하지 않으면 None.
    statx 가 없는 환경(구 glibc·구 커널)에서만 GNU stat --format=%W 를 대신 씁니다."""
    ok, epoch = _statx_birthtime_epoch(path)
    if ok:
        return epoch
    try:
        out = subprocess.run(["stat", "--format=%W", "--", str(path)], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        sec = int((out.stdout or "").strip())
    except ValueError:
        return None
    return float(sec) if sec > 0 else None


def _kst_iso_from_epoch(epoch):
    """epoch 초 → KST 'YYYY-MM-DDTHH:MM:SS' (taken_at 과 같은 ISO 표기). 이상한 값이면 None."""
    if epoch is None:
        return None
    try:
        epoch = float(epoch)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(epoch) or epoch <= 0:
        return None
    try:
        return datetime.fromtimestamp(epoch, FILE_TIME_KST).strftime("%Y-%m-%dT%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return None


def _kst_iso_from_db(text):
    """photo_files.modified_at (UTC ISO, '…+00:00') → KST 'YYYY-MM-DDTHH:MM:SS'. 해석 못 하면 None."""
    s = (text or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)   # modified_at 컬럼은 UTC 로 저장됩니다
    try:
        return dt.astimezone(FILE_TIME_KST).strftime("%Y-%m-%dT%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return None


def _file_time_metadata(path):
    """디스크의 실제 파일에서 (파일 수정 시각, 파일 생성 시각) KST ISO 를 읽습니다.
    수정 시각 = st_mtime, 생성 시각 = birth time(미지원 파일시스템이면 None). stat 실패 시 (None, None)."""
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    return _kst_iso_from_epoch(st.st_mtime), _kst_iso_from_epoch(_file_birthtime_epoch(path))


@bp.route("/api/photos/<int:photo_id>")
def api_photo_detail(photo_id):
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        # photos.error(파일을 읽지 못한 사유)는 API 오류 응답의 "error" 키와 이름이 겹쳐 뷰어가 오류로
        # 오인하므로(d.error → 안내만 남기고 멈춤) photo_error 로 내려 줍니다.
        detail = {k: row[k] for k in row.keys() if k not in ("exif_json", "sensitive", "hidden", "error", "crop_json", "highlights_json")}
        detail["crop"] = pix.parse_crop(row["crop_json"])
        detail["highlights"] = pix.parse_highlights(row["highlights_json"])
        detail["edit_sig"] = pix.edit_signature(row["crop_json"], row["highlights_json"])
        detail["photo_error"] = (row["error"] or "").strip() or None
        detail["liked"] = bool(row["liked"])
        detail["disliked"] = bool(row["disliked"])
        # 달력·하루 보기에서 이 사진이 들어가는 날짜 (모르면 null)
        detail["day"] = conn.execute(f"SELECT {pix.PHOTO_DAY_SQL} FROM photos p WHERE p.id = ?", (photo_id,)).fetchone()[0]
        try:
            detail["exif"] = json.loads(row["exif_json"]) if row["exif_json"] else {}
        except ValueError:
            detail["exif"] = {}
        detail["files"] = [dict(f) for f in conn.execute(
            f"""SELECT f.id, f.media_id, m.name AS media, f.rel_path, f.size_bytes, f.modified_at, f.missing,
                      {IN_ACTIVE_TRASH_SQL} AS in_trash
               FROM photo_files f JOIN media m ON m.id = f.media_id WHERE f.photo_id = ? ORDER BY f.missing, m.name""",
            (photo_id,))]
        # 상세에서는 매체 연결 상태를 새로 확인하고(fresh), 연결된 매체의 파일은 실제 존재(is_file)까지 봅니다.
        # 매체가 설정(config.media)에 없는 경우는 디스크 확인을 할 수 없으므로 살아 있는 것으로 봅니다.
        cfg_map = _media_config_map(cfg)
        media_names = sorted({f["media"] for f in detail["files"] if f.get("media")})
        media_ok = _media_connected_map(cfg, media_names, fresh=True)
        roots = {}
        for name in media_names:
            if name in cfg_map and media_ok.get(name, True):
                roots[name] = _media_root(cfg, {"name": name})   # 바로 위 fresh 확인이 채운 캐시를 씁니다
        main_file_path = None   # 시각(st_mtime·birth time)을 읽을 실제 파일 — 살아 있는 첫 파일 (미리보기·다운로드와 같은 순서)
        for f in detail["files"]:
            f["in_trash"] = bool(f.get("in_trash"))
            name = f.get("media")
            connected = bool(media_ok.get(name, True))
            f["media_connected"] = connected
            if f["missing"] or not connected:
                f["exists"] = False
            elif name not in cfg_map:
                f["exists"] = None   # 설정에 없는 매체 — 디스크 확인 불가, 살아 있는 것으로 봅니다
            else:
                root = roots.get(name)
                exists = False
                file_path = None
                if root is not None:
                    try:
                        file_path = _media_file_path(root, f["rel_path"], cfg)
                        exists = file_path is not None
                    except OSError:
                        exists = False
                f["exists"] = bool(exists)
                if exists and main_file_path is None:
                    main_file_path = file_path
        # 🗂️ 파일 수정·생성 시각: 디스크에서 실제로 stat 한 값을 우선하고, 매체가 연결되지 않아 파일을 볼 수 없으면
        # DB 에 기록된 photo_files.modified_at(UTC)을 KST 로 바꿔 수정 시각으로 대신합니다 (생성 시각은 null).
        modified_kst, created_kst = _file_time_metadata(main_file_path) if main_file_path is not None else (None, None)
        if modified_kst is None:
            db_file = next((f for f in detail["files"] if not f["missing"]), detail["files"][0] if detail["files"] else None)
            modified_kst = _kst_iso_from_db(db_file.get("modified_at")) if db_file else None
        detail["modified_at"] = modified_kst
        detail["created_at"] = created_kst
        live_files = [f for f in detail["files"] if not f["missing"]]
        connected_live = [f for f in live_files if f["media_connected"]]
        existing_live = [f for f in connected_live if f["exists"] is not False]   # exists=None(확인 불가)은 살아 있음으로
        # 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일은 사라진 파일(Disconnected)이 아닙니다
        missing_files = [f for f in detail["files"] if f["missing"] and not f["in_trash"]]
        detail["has_live_file"] = bool(existing_live)
        detail["connected_live_count"] = len(existing_live)
        detail["missing_file_count"] = len(missing_files)
        detail["missing_file_ids"] = [f["id"] for f in missing_files]
        detail["unmounted_media"] = sorted({f["media"] for f in live_files if not f["media_connected"]})
        if live_files and not connected_live:
            detail["disconnect_reason"] = "media_unmounted"
        elif missing_files and not live_files:
            detail["disconnect_reason"] = "missing_in_db"
        elif connected_live and not existing_live:
            detail["disconnect_reason"] = "file_not_found"
        else:
            detail["disconnect_reason"] = None
        detail["disconnected"] = detail["disconnect_reason"] is not None
        # 태그마다 출처(source: user | ai | face) — 사진 뷰어의 태그 × 버튼이 인물 라벨 태그(face)인지
        # 일반 태그인지 구분해 올바르게 처리(face 는 얼굴 연결을 미분류로 되돌림)하도록 내려 줍니다.
        detail["tag_items"] = [{"tag": t["tag"], "source": t["source"] or "ai"} for t in conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ? ORDER BY rowid", (row["sha256"],))]
        # 🏷️ 정형 시스템 태그 10종(파일손상·AI생성·인물라벨링금지·주민번호·날짜미상·바코드·QR·쿠폰·카톡사진·키즈노트) 상태 — 뷰어의 원클릭 토글 칩
        detail["system_tags"] = pst.tag_state_for_photo(conn, row["sha256"])
        detail.update(_user_notes(conn, row["sha256"]))
        # 사진 제목: 사람이 직접 붙인 제목(user_title) → 설명·폴더·태그 기본 제목 → 파일 이름
        title_row = conn.execute("SELECT user_title FROM photo_flags WHERE sha256 = ?", (row["sha256"],)).fetchone()
        user_title = ((title_row["user_title"] if title_row else None) or "").strip()
        title_rel = detail["files"][0]["rel_path"] if detail.get("files") else None
        detail["label"] = _photo_label(conn, row["sha256"], title_rel)
        detail["user_title"] = user_title
        detail["title"] = user_title or (detail["label"]["text"] if detail["label"] else "") or (
            (title_rel or "").rsplit("/", 1)[-1] or "")
        ai = photo_ai.photo_ai_info(conn, row["sha256"])
        if ai:  # 사람이 붙인 태그는 '내 메모' 쪽에 따로 보여줍니다
            ai["tags"] = [t for t in ai["tags"] if t not in detail["user_tags"]]
            if not (ai["caption"] or ai["error"] or ai["tags"]):
                ai = None
        detail["ai"] = ai
        if _auth["is_admin"]():
            detail["sensitive"] = bool(row["sensitive"])
            detail["hidden"] = bool(row["hidden"])
        return jsonify(detail)
    finally:
        conn.close()


def _history_ids_for_shas(conn, shas):
    """sha256 목록에 해당하는 photos.id 목록 (🕒 사진별 히스토리 기록용)."""
    out = []
    for chunk in _chunks(list(dict.fromkeys(s for s in shas if s))):
        out += [r[0] for r in conn.execute(
            f"SELECT id FROM photos WHERE sha256 IN ({','.join('?' * len(chunk))})", chunk)]
    return out


@bp.route("/api/photos/<int:photo_id>/history")
def api_photo_history(photo_id):
    """🕒 이 사진의 기록 — 사진 한 장의 상세 히스토리 (최신순).
    상세보기와 같은 열람 권한을 적용합니다: 로그인 필요 · 민감 사진은 show_sensitive=1(관리자)일 때만 ·
    숨김 사진은 관리자만 · 비관리자 허용 사진 태그(allowed_tags)가 붙은 사진만."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        events = pix.list_photo_history(conn, photo_id, sha256=row["sha256"])
        return jsonify({"photo_id": photo_id, "sha256": row["sha256"], "events": events, "count": len(events)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/analyze", methods=["POST"])
def api_photo_analyze(photo_id):
    """이 사진을 지금 분석 (관리자). 수십 초 걸릴 수 있습니다.
    body: {engine: "local"(LLM Dashboard, 기본) | "gemini", comment: 분석에 반영할 사용자 의견}"""
    # 사진 상세의 AI 버튼은 이제 누구에게나 보입니다. 관리자 세션이 끝난 채로 누르면
    # 예전에는 {"error": "Unauthorized"} 만 돌려줘 화면에 'AI 분석 실패: Unauthorized' 로 보였습니다.
    # 어느 쪽 문제인지 알 수 있게 관리자 로그인 안내와 코드(admin_required)를 함께 돌려줍니다.
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = _json_object()
    engine, comment = body.get("engine") or "local", body.get("comment") or ""
    if engine not in ("local", "gemini") or not isinstance(comment, str):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        # 🔒 수동 교정으로 잠긴 사진(photo_ai.locked = 1)은 AI 재분석으로 덮어쓰지 않습니다
        if conn.execute("SELECT 1 FROM photo_ai WHERE sha256 = ? AND COALESCE(locked, 0) = 1",
                        (row["sha256"],)).fetchone() is not None:
            return jsonify({"error": "locked", "message": "수동 교정으로 잠긴 사진입니다."}), 409
        if engine == "gemini" and row["sensitive"]:
            return jsonify({"error": "민감 사진은 외부(제미나이)로 보내지 않습니다"}), 403
        src = _source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 409
        ai_cfg = photo_ai.load_ai_config()
        try:
            model = photo_ai.GEMINI if engine == "gemini" else photo_ai.pick_model(ai_cfg)
            photo_ai.analyze_photo(conn, ai_cfg, photo_id, src, model, comment)
        except photo_ai.LLMError as exc:
            return jsonify({"error": str(exc), "ai": photo_ai.photo_ai_info(conn, row["sha256"])}), 502
        _invalidate_caches()
        return jsonify({"ai": photo_ai.photo_ai_info(conn, row["sha256"])})
    finally:
        conn.close()


# ---------------------------------------------------------------- 텔레그램으로 보내기 (관리자)

@bp.route("/api/photos/share/recipients")
def api_share_recipients():
    """받는 사람 목록과, 최근 봇에게 /start 를 보낸 등록 후보."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        out = {"recipients": photo_share.recipients(conn)}
        if request.args.get("candidates"):
            out["candidates"] = photo_share.candidates(conn)
        return jsonify(out)
    finally:
        conn.close()


@bp.route("/api/photos/share/recipients", methods=["POST", "DELETE"])
def api_share_recipient_edit():
    """body: {chat_id, name} 등록·이름 변경 (POST) / {chat_id} 삭제 (DELETE)."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if request.method == "DELETE":
            photo_share.remove_recipient(conn, int(body.get("chat_id")))
        else:
            photo_share.add_recipient(conn, body.get("chat_id"), body.get("name"))
        return jsonify({"recipients": photo_share.recipients(conn)})
    except (photo_share.ShareError, TypeError, ValueError) as exc:
        return jsonify({"error": str(exc) or "잘못된 요청입니다"}), 400
    finally:
        conn.close()


@bp.route("/api/photos/share", methods=["POST"])
def api_share_send():
    """body: {ids: [사진 ID], to: [chat_id], caption, as_file}. 민감 사진은 보내지 않습니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        ids = [int(i) for i in body.get("ids") or []]
        # 화면에 보이지 않는 사진(민감 등)은 ID 를 알아도 보낼 수 없게 한 번 더 거릅니다
        hidden = [i for i in ids if _get_visible_photo(conn, i) is None]
        if ids and len(hidden) == len(ids):
            return jsonify({"error": "보낼 수 있는 사진이 없습니다 (민감 사진은 보낼 수 없습니다)"}), 400
        result = photo_share.send(conn, [i for i in ids if i not in hidden], body.get("to") or [],
                                  str(body.get("caption") or ""), bool(body.get("as_file")))
        result["skipped"] += [{"id": i, "error": "보낼 수 없는 사진입니다"} for i in hidden]
        return jsonify(result), (200 if result["sent"] else 502)
    except photo_share.ShareError as exc:
        return jsonify({"error": str(exc)}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    finally:
        conn.close()


def _linked_roots(cfg):
    """매체 밖(예: MyPassport)으로 옮긴 원본을 가리키는 심볼릭 링크에 한해 읽기를 허용할 외부 루트.
    config.json 의 photo_index.linked_roots 에 적은 경로만 인정합니다 (기본은 없음 = 외부 링크 불허)."""
    return pix.linked_roots(cfg)


def _media_file_path(root, rel_path, cfg=None):
    """매체 안 rel_path(DB 값)가 가리키는 실제 파일 경로. 없거나 허용 밖이면 None.
    · rel_path 는 매체 안 상대 경로만 받습니다 (../ · 절대 경로 거부).
    · 매체 밖을 가리키는 심볼릭 링크는 config.json photo_index.linked_roots 안으로 풀릴 때만 허용합니다."""
    rel = Path(rel_path)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        return None
    try:
        path = (root / rel).resolve()
    except (OSError, ValueError):
        return None
    if not path.is_file():
        return None
    if root in path.parents:
        return path
    if any(r in path.parents for r in _linked_roots(cfg)):
        return path
    return None


def _source_path(conn, cfg, photo_id):
    """연결된 매체에 있는 이 사진의 원본 파일 경로 (DB에 기록된 경로만 사용)."""
    files = conn.execute("""SELECT f.rel_path, m.* FROM photo_files f JOIN media m ON m.id = f.media_id
                            WHERE f.photo_id = ? AND f.missing = 0""", (photo_id,)).fetchall()
    try:
        ordered = pix.awake_first(files, (cfg or {}).get("media") or [])
    except (OSError, ValueError):
        ordered = files
    for f in ordered:
        root = _media_root(cfg, f)
        if root is None:
            continue
        try:
            path = _media_file_path(root, f["rel_path"], cfg)
            if path is not None:
                return path
        except (OSError, ValueError):
            continue   # 권한·경로 문제가 있는 매체의 파일은 건너뜁니다 (500 금지)
    return None


def _cached_thumb_candidates(sha256, size_key, sig=""):
    """같은 사진(sha256)으로 이미 만들어 둔 미리보기 파일들을 고를 순서대로 돌려줍니다.
    요청한 크기를 먼저 보고, 그다음 큰 것(l, x) → 작은 것(s) 순서입니다.
    편집 서명(sig)이 있는 사진은 같은 편집 캐시를 먼저, 없으면 편집 전 캐시(서명 없음)를 고릅니다."""
    seen = set()
    for sig_key in ([sig] + ([""] if sig else [])):
        for base_key in [size_key] + [k for k in ("l", "x", "s") if k != size_key]:
            if base_key not in THUMB_SIZES:
                continue
            for base_rot in (0, 90, 270, 180):
                path = pix.thumb_path(sha256, base_key, base_rot, sig_key)
                if path in seen:
                    continue
                seen.add(path)
                if path.exists():
                    yield base_key, base_rot, path, sig_key


def _render_thumb_from(base, base_rot, size_key, rotation):
    """미리보기(base)를 열어 남은 각도만큼 돌리고 요청 크기로 줄인 이미지를 메모리로 돌려줍니다.
    미리보기에는 이미 EXIF 방향과 그때의 보기 회전이 반영돼 있으므로 (rotation - base_rot) 만큼만
    시계 방향으로 더 돌립니다 (pix.make_thumbnail 의 rotate(-rotation) 과 같은 방향)."""
    from PIL import Image
    with Image.open(base) as src:
        img = src.convert("RGB")  # 복사본이라 파일을 닫아도 됩니다
    delta = (rotation - base_rot) % 360
    if delta:
        img = img.rotate(-delta, expand=True)  # rotate() 는 반시계 방향
    target = THUMB_SIZES[size_key]
    img.thumbnail((target, target))
    return img


def _thumb_without_source(sha256, size_key, rotation, dest, sig="", crop=None, highlights=None):
    """원본이 있는 매체(외장하드 등)가 연결돼 있지 않을 때, 이미 만들어 둔 미리보기에서 새 미리보기를 만듭니다.
    dest 에 저장하고 그 경로를 돌려줍니다. 더 작은 미리보기밖에 없으면 dest 에 굳히지 않고 JPEG 바이트를,
    쓸 만한 미리보기가 하나도 없으면 None 을 돌려줍니다.
    크롭·강조 편집이 있으면 같은 편집 캐시를 먼저 보고, 없으면 편집 전 캐시에 크롭·강조를 적용합니다."""
    quality = pix.THUMB_QUALITY[size_key]
    out = Path(dest)
    for base_key, base_rot, base, base_sig in _cached_thumb_candidates(sha256, size_key, sig):
        try:
            img = _render_thumb_from(base, base_rot, size_key, rotation)
            try:
                if base_sig != sig:
                    img = pix.apply_thumbnail_edits(img, crop, highlights)
                if THUMB_SIZES[base_key] < THUMB_SIZES[size_key]:
                    # 작은 미리보기로는 큰 미리보기를 채울 수 없으니 캐시에 굳히지 않고 그때그때 만들어 보냅니다
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=quality)
                    return buf.getvalue()
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    img.save(tmp, "JPEG", quality=quality)
                    os.replace(tmp, out)  # 동시에 만들어도 반쯤 쓴 파일이 보이지 않게
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                return out
            finally:
                img.close()
        except Exception:
            continue  # 깨진 미리보기는 건너뛰고 다음 후보로
    return None


def _preview_source_for(src):
    """썸네일·상세 미리보기에 쓸 원본 경로.

    RAW(.arw .cr2 .cr3 .nef .dng .orf .rw2)는 같은 폴더의 짝 JPG(.jpg/.jpeg, 대소문자 무시)가 있으면
    그것을 쓰고, 없으면 pix.make_thumbnail 이 RAW 의 내장 미리보기 JPEG 을 메모리에서 읽어 만듭니다.
    권한(민감·숨김·허용 태그·원본 매체 확인)은 부르기 전에 _get_visible_photo·_source_path 가 그대로 검사합니다.
    """
    try:
        if Path(src).suffix.lower() in pix.RAW_EXTENSIONS:
            pair = pix.raw_preview.find_paired_jpeg(src)
            if pair is not None:
                return pair
    except Exception:
        pass
    return src


@bp.route("/api/photos/<int:photo_id>/image")
def api_photo_image(photo_id):
    """썸네일(size=s) 또는 크게 보기(size=l). 처음 요청 때 만들어 .runtime/photo_thumbs 에 보관.
    기본은 비파괴 크롭·강조를 반영한 미리보기이고, raw=1 이면 크롭 전 전체(회전만), crop_only=1 이면 크롭만 적용한 이미지입니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    size_key = request.args.get("size", "s")
    if size_key not in THUMB_SIZES:
        size_key = "s"
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sensitive = bool(row["sensitive"]) or bool(row["hidden"])
        rotation = (row["rotation"] or 0) % 360
        # ✂️🔲 비파괴 편집 — 기본은 크롭·강조를 반영한 미리보기.
        # raw=1 : 편집 전 전체 이미지(회전만 적용, 크롭 편집 배경) / crop_only=1 : 크롭만 적용(강조 편집 배경)
        raw = (request.args.get("raw") or "").strip().lower() in ("1", "true", "yes")
        crop_only = (request.args.get("crop_only") or "").strip().lower() in ("1", "true", "yes")
        crop = pix.parse_crop(row["crop_json"])
        highlights = pix.parse_highlights(row["highlights_json"])
        if raw:
            use_crop, use_highlights = None, []
        elif crop_only:
            use_crop, use_highlights = crop, []
        else:
            use_crop, use_highlights = crop, highlights
        sig = pix.edit_signature(use_crop, use_highlights)
        cache = pix.thumb_path(row["sha256"], size_key, rotation, sig)
        if sensitive:
            cache_control = "no-store"
        elif sig:
            # 편집한 사진은 같은 주소로 다시 받아도 바뀐 크롭·강조를 바로 보도록 재검증합니다
            cache_control = "private, max-age=0, must-revalidate"
        else:
            cache_control = "private, max-age=86400"
        try:
            cache_exists = cache.exists()
        except OSError:
            cache_exists = False
        if not cache_exists:
            src = _source_path(conn, cfg, photo_id)
            if src is None:
                # 원본이 있는 매체가 꺼져 있어도 이미 만들어 둔 미리보기에서 돌려 미리보기가 사라지지 않게 합니다.
                made = _thumb_without_source(row["sha256"], size_key, rotation, cache, sig, use_crop, use_highlights)
                if made is None:
                    return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
                if isinstance(made, bytes):
                    resp = Response(made, mimetype="image/jpeg")
                    resp.headers["Cache-Control"] = cache_control
                    return resp
            else:
                try:
                    pix.make_thumbnail(_preview_source_for(src), cache, size_key, rotation, use_crop, use_highlights)
                except Exception as exc:
                    return jsonify({"error": f"이미지를 열 수 없습니다: {type(exc).__name__}"}), 415
        try:
            resp = send_file(cache, mimetype="image/jpeg")
        except OSError:
            return jsonify({"error": "미리보기 파일을 읽지 못했습니다"}), 404
        resp.headers["Cache-Control"] = cache_control
        return resp
    finally:
        conn.close()


BLUR_SOURCE_PIXELS = 20    # 이 크기까지 줄인 뒤 다시 키우므로, 받은 쪽에서 선명하게 되돌릴 수 없습니다
BLUR_OUTPUT_PIXELS = 480


@bp.route("/api/photos/<int:photo_id>/blurred")
def api_photo_blurred(photo_id):
    """민감 사진의 흐린 미리보기 (관리자 전용). 검색 결과 가림 카드가 쓰며 선명한 원본은 보내지 않습니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    if not _auth["is_admin"]():
        return _admin_required()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        data = blurred_preview(conn, cfg, photo_id)
    finally:
        conn.close()
    if data is None:
        return jsonify({"error": "not found"}), 404
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


def blurred_preview(conn, cfg, photo_id):
    """민감 사진의 흐린 미리보기 JPEG 바이트. 민감 사진이 아니거나 숨김이거나 미리보기를 만들 수 없으면 None.
    누가 볼 수 있는지는 부르는 쪽(아이폰 앱 검색)이 확인합니다."""
    from PIL import Image, ImageFilter
    row = conn.execute(f"SELECT p.sha256, {SENSITIVE_SQL} AS sensitive, {HIDDEN_SQL} AS hidden, {ROTATION_SQL} AS rotation, "
                       f"{CROP_SQL} AS crop_json, {HIGHLIGHTS_SQL} AS highlights_json FROM photos p WHERE p.id = ?",
                       (photo_id,)).fetchone()
    if row is None or not row["sensitive"] or row["hidden"]:
        return None
    rotation = (row["rotation"] or 0) % 360
    crop, highlights = pix.parse_crop(row["crop_json"]), pix.parse_highlights(row["highlights_json"])
    sig = pix.edit_signature(crop, highlights)
    thumb = pix.thumb_path(row["sha256"], "s", rotation, sig)
    try:
        if not thumb.exists():
            src = _source_path(conn, cfg, photo_id)
            if src is not None:
                pix.make_thumbnail(_preview_source_for(src), thumb, "s", rotation, crop, highlights)
            else:   # 원본 매체가 꺼져 있으면 이미 만들어 둔 미리보기에서
                thumb = _thumb_without_source(row["sha256"], "s", rotation, thumb, sig, crop, highlights)
                if thumb is None:
                    return None
        with Image.open(io.BytesIO(thumb) if isinstance(thumb, bytes) else thumb) as opened:
            img = opened.convert("RGB")
    except Exception:
        return None
    width, height = img.size
    img.thumbnail((BLUR_SOURCE_PIXELS, BLUR_SOURCE_PIXELS))
    scale = BLUR_OUTPUT_PIXELS / max(width, height)
    img = img.resize((max(1, round(width * scale)), max(1, round(height * scale))), Image.BICUBIC)
    out = io.BytesIO()
    img.filter(ImageFilter.GaussianBlur(BLUR_OUTPUT_PIXELS / BLUR_SOURCE_PIXELS)).save(out, "JPEG", quality=80)
    return out.getvalue()


# ---------------------------------------------------------------- 사진 내려받기 (원본 파일 · 여러 장 ZIP)
# 로그인한 사람 누구나 볼 수 있는 사진은 내려받을 수 있습니다 (열람과 같은 권한).
# 민감(관리자 show_sensitive=1) · 숨김(관리자) · allowed_tags · 원본 매체 연결 여부는 _get_visible_photo 와
# _source_path 가 그대로 검사하고, 경로 탈출(..)은 _source_path 의 root in path.parents 가 막습니다.

PHOTO_ZIP_MAX = 50          # 한 번에 ZIP 으로 내려받을 수 있는 최대 장수
PHOTO_ZIP_CHUNK = 256 * 1024


def _download_content_disposition(filename):
    """attachment 헤더 — ASCII filename(호환용) + RFC 5987 UTF-8 filename* (한글·공백 파일명 그대로)."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(filename or "")).replace("\\", "/").rsplit("/", 1)[-1].strip() or "download"
    ext = os.path.splitext(name)[1].encode("ascii", "ignore").decode("ascii")
    # ASCII 이름은 그대로, 한글 등 비ASCII 이름은 호환용 이름을 photo.<확장자> 로 (진짜 이름은 filename* 에 들어갑니다)
    ascii_name = name if name.isascii() else "photo" + (ext or ".bin")
    ascii_name = re.sub(r'[\\"\r\n]', "_", ascii_name).strip() or "photo"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


# mimetypes 가 모르는 확장자의 MIME — .jfif(JPEG), .psd(Photoshop) 는 인덱스의 mime_type 이 비어 있어도 지정합니다
_EXTRA_MIMETYPES = {".jfif": "image/jpeg", ".psd": "image/vnd.adobe.photoshop"}


def _download_mimetype(src, row):
    ext = src.suffix.lower()
    mime = PLAYABLE_VIDEO.get(ext) or _EXTRA_MIMETYPES.get(ext)
    if mime:
        return mime
    return mimetypes.guess_type(src.name)[0] or row["mime_type"] or "application/octet-stream"


def _unique_zip_name(name, used):
    """ZIP 안에 들어갈 파일 이름 — 폴더 경로를 뺀 파일 이름만 쓰고, 같은 이름이 이미 있으면 ' (2)', ' (3)' 을 붙입니다."""
    base = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if base in ("", ".", ".."):
        base = "photo"
    stem, ext = os.path.splitext(base)
    candidate, n = base, 2
    while candidate.lower() in used:
        candidate = f"{stem} ({n}){ext}"
        n += 1
    used.add(candidate.lower())
    return candidate


def _download_zip_ids(body):
    try:
        ids = list(dict.fromkeys(int(i) for i in (body.get("ids") or [])))
    except (TypeError, ValueError):
        raise ValueError("ids 는 사진 id 목록이어야 합니다")
    if not ids:
        raise ValueError("내려받을 사진을 선택하세요")
    if len(ids) > PHOTO_ZIP_MAX:
        raise ValueError(f"한 번에 {PHOTO_ZIP_MAX}장까지 내려받을 수 있습니다")
    return ids


@bp.route("/api/photos/<int:photo_id>/download")
def api_photo_download(photo_id):
    """사진·동영상의 원본 파일을 내려받습니다 (Content-Disposition: attachment).
    기본·orig=1 은 원본 파일 그대로(비파괴 편집은 원본에 새기지 않음)이고, rendered=1 이면 크롭·강조를 반영한 JPEG 를 내려받습니다.
    볼 수 없는 사진(민감·숨김·허용 태그 밖)은 404, 원본이 있는 매체가 꺼져 있으면 404 입니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    rendered = (request.args.get("rendered") or "").strip().lower() in ("1", "true", "yes")
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        if rendered:
            if (row["media_type"] or "image") == "video":
                return jsonify({"error": "동영상은 편집 반영본 다운로드를 지원하지 않습니다"}), 400
            rotation = (row["rotation"] or 0) % 360
            crop = pix.parse_crop(row["crop_json"])
            highlights = pix.parse_highlights(row["highlights_json"])
            sig = pix.edit_signature(crop, highlights)
            cache = pix.thumb_path(row["sha256"], "x", rotation, sig)
            src = _source_path(conn, cfg, photo_id)
            try:
                cache_exists = cache.exists()
            except OSError:
                cache_exists = False
            if not cache_exists:
                if src is None:
                    made = _thumb_without_source(row["sha256"], "x", rotation, cache, sig, crop, highlights)
                    if made is None:
                        return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
                    if isinstance(made, bytes):
                        resp = Response(made, mimetype="image/jpeg")
                    else:
                        resp = send_file(cache, mimetype="image/jpeg", conditional=True)
                else:
                    try:
                        pix.make_thumbnail(_preview_source_for(src), cache, "x", rotation, crop, highlights)
                    except Exception as exc:
                        return jsonify({"error": f"이미지를 열 수 없습니다: {type(exc).__name__}"}), 415
                    resp = send_file(cache, mimetype="image/jpeg", conditional=True)
            else:
                try:
                    resp = send_file(cache, mimetype="image/jpeg", conditional=True)
                except OSError:
                    return jsonify({"error": "편집 반영본을 읽지 못했습니다"}), 404
            stem = src.stem if src is not None else f"photo_{photo_id}"
            resp.headers["Content-Disposition"] = _download_content_disposition(f"{stem}_edited.jpg")
            resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=0, must-revalidate"
            return resp
        src = _source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        try:
            resp = send_file(src, mimetype=_download_mimetype(src, row), conditional=True)
        except OSError:
            return jsonify({"error": "원본 파일을 읽지 못했습니다"}), 404
        resp.headers["Content-Disposition"] = _download_content_disposition(src.name)
        resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=3600"
        return resp
    finally:
        conn.close()


def _sweep_photo_zip_dir(zip_dir, max_age=3600):
    """요청이 도중에 끊겨 디스크에 남은 오래된 임시 ZIP 을 정리합니다."""
    try:
        cutoff = time.time() - max_age
        for p in zip_dir.iterdir():
            if p.suffix == ".zip" and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
    except OSError:
        pass


@bp.route("/api/photos/download-zip", methods=["POST"])
def api_photo_download_zip():
    """고른 사진 여러 장을 원본 파일 그대로 ZIP 으로 내려받습니다 (최대 50장, ZIP_STORED — 압축은 하지 않아 CPU 를 덜 씁니다).
    body: {ids: [...]}  · 관리자는 민감 사진을 함께 받을 때 ?show_sensitive=1 을 붙입니다.
    볼 수 없는 사진(민감·숨김·허용 태그 밖·원본 없음)은 조용히 빼고, 받을 수 있는 사진이 하나도 없으면 404 입니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    body = _json_object()
    try:
        ids = _download_zip_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    tmp_name, keep_tmp = None, False
    try:
        entries, used = [], set()
        for pid in ids:
            row = _get_visible_photo(conn, pid)
            if row is None:
                continue
            src = _source_path(conn, cfg, pid)
            if src is None:
                continue
            entries.append((src, _unique_zip_name(src.name, used)))
        if not entries:
            return jsonify({"error": "내려받을 수 있는 원본 파일이 없습니다"}), 404
        zip_dir = PROJECT_ROOT / ".runtime" / "photo_zip"
        zip_dir.mkdir(parents=True, exist_ok=True)
        _sweep_photo_zip_dir(zip_dir)
        fd, tmp_name = tempfile.mkstemp(prefix="photos-", suffix=".zip", dir=str(zip_dir))
        os.close(fd)
        added = 0
        with zipfile.ZipFile(tmp_name, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for src, arcname in entries:
                try:
                    zf.write(src, arcname)
                    added += 1
                except OSError:
                    continue   # 쓰는 사이 사라진 파일은 건너뜁니다
        if not added:
            return jsonify({"error": "내려받을 수 있는 원본 파일이 없습니다"}), 404
        size = os.path.getsize(tmp_name)
        zip_name = f"photos-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"

        def generate():
            try:
                with open(tmp_name, "rb") as fh:
                    while True:
                        chunk = fh.read(PHOTO_ZIP_CHUNK)
                        if not chunk:
                            break
                        yield chunk
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        resp = Response(generate(), mimetype="application/zip")
        resp.headers["Content-Length"] = str(size)
        resp.headers["Content-Disposition"] = _download_content_disposition(zip_name)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Photo-Count"] = str(added)
        resp.headers["X-Photo-Skipped"] = str(len(ids) - added)
        keep_tmp = True
        return resp
    finally:
        conn.close()
        if tmp_name and not keep_tmp:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


@bp.route("/api/photos/sensitive", methods=["POST"])
def api_photo_sensitive():
    """민감 사진 지정/해제 (관리자). body: {ids: [...], sensitive: true} 또는 {folder: "SSD:Pictures/x", sensitive: true}"""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = _json_object()
    sensitive = 1 if body.get("sensitive", True) else 0
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        shas = []
        if body.get("ids"):
            raw_ids = body.get("ids")
            if not isinstance(raw_ids, list):
                return jsonify({"error": "ids 는 사진 id 목록이어야 합니다"}), 400
            try:
                ids = [int(i) for i in raw_ids][:5000]
            except (TypeError, ValueError):
                return jsonify({"error": "ids 는 사진 id 목록이어야 합니다"}), 400
            if ids:
                marks = ",".join("?" * len(ids))
                shas = [r[0] for r in conn.execute(f"SELECT sha256 FROM photos WHERE id IN ({marks})", ids)]
        elif body.get("folder"):
            media_name, _, folder = str(body["folder"]).partition(":")
            folder = folder.strip("/")
            if not folder:
                return jsonify({"error": "폴더를 지정하세요"}), 400
            esc = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            shas = [r[0] for r in conn.execute(
                """SELECT DISTINCT p.sha256 FROM photos p JOIN photo_files f ON f.photo_id = p.id
                   JOIN media m ON m.id = f.media_id WHERE m.name = ? AND f.rel_path LIKE ? ESCAPE '\\'""",
                (media_name, esc + "/%"))]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        target_ids = _history_ids_for_shas(conn, shas)

        def write_sensitive():
            conn.executemany(
                """INSERT INTO photo_flags (sha256, sensitive, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET sensitive = excluded.sensitive, updated_at = excluded.updated_at""",
                [(s, sensitive, now) for s in shas])
            for pid in target_ids:
                if body.get("folder"):
                    detail = f"{'민감 지정' if sensitive else '민감 해제'} (폴더: {body.get('folder')})"
                else:
                    detail = "민감 지정" if sensitive else "민감 해제"
                pix.record_photo_history(conn, pid, "sensitive_changed", actor="관리자", detail=detail)
            conn.commit()

        with_db_retry(conn, write_sensitive, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "updated": len(shas), "sensitive": bool(sensitive)})
    finally:
        conn.close()


# ---------------------------------------------------------------- 🙈 숨김 사진 (관리자 — 민감 사진과 별개, 2차 비밀번호 없음)

def _strict_day(raw):
    """YYYY-MM-DD 만 허용(두 자리 월·일, 실제 있는 날짜). 아니면 None."""
    if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.strip()):
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def _hidden_target_clause():
    """숨김 지정/해제 대상으로 삼을 수 있는 사진 조건. 민감 사진도 관리자면 함께 대상이 됩니다 (민감 표시는 그대로 둔 채 숨김만 바꿉니다)."""
    if _auth["is_admin"]():
        return "1=1"
    return f"NOT {SENSITIVE_SQL}"


@bp.route("/api/photos/hidden", methods=["POST"])
def api_photo_hidden():
    """🙈 숨김 사진 지정/해제 (관리자 — 민감 사진과 별개라 2차 비밀번호는 필요 없습니다).
    body: {ids: [...], hidden: true|false} 또는 {day: "YYYY-MM-DD", hidden: true|false}
    day 를 주면 그날 사진 전체를 한 번에 숨기거나 되돌립니다. 민감 표시(sensitive)는 건드리지 않습니다."""
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    hidden = 1 if body.get("hidden", True) else 0
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        day, shas = None, []
        if body.get("day") is not None:
            day = _strict_day(body.get("day"))
            if day is None:
                return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
            shas = [r[0] for r in conn.execute(
                f"""SELECT DISTINCT p.sha256 FROM photos p
                    WHERE {pix.PHOTO_DAY_SQL} = ? AND {_hidden_target_clause()}
                      AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""", (day,))]
        elif body.get("ids") is not None:
            raw_ids = body.get("ids")
            if not isinstance(raw_ids, list):
                return jsonify({"error": "ids 는 사진 id 목록이어야 합니다"}), 400
            try:
                ids = list(dict.fromkeys(int(i) for i in raw_ids))
            except (TypeError, ValueError):
                return jsonify({"error": "ids 는 사진 id 목록이어야 합니다"}), 400
            if not ids:
                return jsonify({"error": "숨김 처리할 사진을 선택하세요"}), 400
            if len(ids) > BULK_MAX:
                return jsonify({"error": f"한 번에 {BULK_MAX}장까지 할 수 있습니다"}), 400
            for chunk in _chunks(ids):
                shas += [r[0] for r in conn.execute(
                    f"SELECT p.sha256 FROM photos p WHERE p.id IN ({','.join('?' * len(chunk))}) AND {_hidden_target_clause()}",
                    chunk)]
        else:
            return jsonify({"error": "ids 또는 day 를 지정하세요"}), 400
        shas = list(dict.fromkeys(shas))
        target_ids = _history_ids_for_shas(conn, shas)

        def write_hidden():
            if hidden:
                pix.mark_hidden(conn, shas)
                count = len(shas)
            else:
                count = pix.unmark_hidden(conn, shas)
            for pid in target_ids:
                if day:
                    detail = f"{'숨김 지정' if hidden else '숨김 해제'} (그날 전체: {day})"
                else:
                    detail = "숨김 지정" if hidden else "숨김 해제"
                pix.record_photo_history(conn, pid, "hidden_changed", actor="관리자", detail=detail)
            conn.commit()
            return count

        updated = with_db_retry(conn, write_hidden, immediate=True)
        _invalidate_caches()
        out = {"ok": True, "success": True, "hidden": bool(hidden), "updated": updated}
        if day:
            out["day"] = day
        return jsonify(out)
    finally:
        conn.close()


# ---------------------------------------------------------------- 🏷 폴더 키워드 · 태그 노출 규칙 (관리자 전용 · 로컬 DB 전용)
# photo_files.rel_path 의 폴더 부분(파일 이름 제외)에 키워드가 들어 있는 사진에 사용자 태그를 붙이고,
# 규칙마다 고른 동작(hide=숨김 · low_priority=노출 우선순위 낮춤 · tag_only=태그만)을 적용합니다.
# 규칙은 Pi 의 로컬 photo_index.db 에만 저장됩니다.

def _hidden_rules_list(conn):
    """규칙 목록 + 규칙별 일치 사진 수 (읽기 전용)."""
    try:
        return pix.list_hidden_folder_rules(conn)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


@bp.route("/api/photos/hidden-rules")
def api_photo_hidden_rules():
    """🙈 폴더 키워드 자동 숨김 규칙 목록 (관리자 전용 — 비관리자·비로그인 403 admin_required)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        rules = _hidden_rules_list(conn)
        return jsonify({"ok": True, "success": True, "rules": rules})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/hidden-rules", methods=["POST"])
def api_photo_hidden_rules_add():
    """🏷 폴더 키워드 규칙 추가 (관리자 전용).
    body: {keyword: "키워드1, 키워드2" | keywords: ["키워드1", "키워드2"], tag?: "태그",
           action?: "hide"|"low_priority"|"tag_only", apply_now?: true}
    action 을 빼면 새 규칙은 hide(예전 동작)이고, 이미 있는 키워드는 원래 동작을 그대로 둡니다.
    쉼표로 구분한 키워드를 한 번에 받을 수 있고, apply_now 가 참이면 추가 직후 바로 적용합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    try:
        if body.get("keywords") is not None:
            raw = body.get("keywords")
            if not isinstance(raw, list):
                raise ValueError("keywords 는 키워드 목록이어야 합니다")
        else:
            raw = body.get("keyword")
        keywords = pix.parse_hidden_keywords(raw)
        tag_given = "tag" in body
        tag = pix.normalize_hidden_tag(body.get("tag")) if tag_given else None
        action_given = "action" in body
        action = pix.normalize_hidden_action(body.get("action")) if action_given else None
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        added, updated, reverted = [], [], {}
        for kw in keywords:
            prev = conn.execute(
                "SELECT id, keyword, action FROM hidden_folder_rules WHERE keyword = ? COLLATE NOCASE",
                (kw,)).fetchone()
            old_action = pix.normalize_hidden_action(prev["action"], default="hide") if prev else None
            status, rid, saved = with_db_retry(
                conn, lambda kw=kw: pix.add_hidden_folder_rule(
                    conn, kw, tag, update_existing_tag=tag_given, action=action))
            if status == "updated" and action is not None and old_action and old_action != action:
                rev = with_db_retry(
                    conn, lambda rid=rid, prev=prev: pix.revert_hidden_rule_action(
                        conn, rid, prev["keyword"], old_action, action))
                if rev["unhidden"] or rev["restored_priority"]:
                    reverted[saved] = rev
            (added if status == "added" else updated).append(saved)
        out = {"ok": True, "success": True, "added": added, "updated": updated,
               "rules": _hidden_rules_list(conn)}
        if reverted:
            out["reverted"] = reverted
            _invalidate_caches()
        if body.get("apply_now"):
            res = with_db_retry(conn, lambda: pix.apply_hidden_folder_rules(conn))
            _invalidate_caches()
            out["apply"] = res
            out["rules"] = _hidden_rules_list(conn)
        return jsonify(out)
    finally:
        conn.close()


@bp.route("/api/photos/hidden-rules/<int:rule_id>", methods=["PATCH"])
def api_photo_hidden_rules_update(rule_id):
    """🏷 폴더 키워드 규칙의 동작(숨김·우선순위 낮춤·태그만) 바꾸기 (관리자 전용).
    body: {action?: "hide"|"low_priority"|"tag_only", tag?: "태그", enabled?: true|false, apply_now?: true}
    동작이 바뀌면 그 규칙이 자동으로 했던 예전 동작(숨김·우선순위 낮춤)을 되돌린 뒤
    바꾼 규칙을 바로 적용합니다 (apply_now 기본값 true)."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    action_given = "action" in body
    tag_given = "tag" in body
    enabled_given = "enabled" in body
    if not (action_given or tag_given or enabled_given):
        return jsonify({"error": "바꿀 내용이 없습니다 (action · tag · enabled)"}), 400
    try:
        action = pix.normalize_hidden_action(body.get("action")) if action_given else None
        tag = pix.normalize_hidden_tag(body.get("tag")) if tag_given else None
        enabled = None
        if enabled_given:
            if not isinstance(body.get("enabled"), bool):
                raise ValueError("enabled 는 true 또는 false 여야 합니다")
            enabled = body.get("enabled")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute("SELECT id, keyword, tag, action, enabled FROM hidden_folder_rules WHERE id = ?",
                           (rule_id,)).fetchone()
        if row is None:
            return jsonify({"error": "규칙을 찾을 수 없습니다"}), 404
        old_action = pix.normalize_hidden_action(row["action"], default="hide")
        kwargs = {}
        if action is not None:
            kwargs["action"] = action
        if tag_given:
            kwargs["tag"] = tag
        if enabled is not None:
            kwargs["enabled"] = enabled
        try:
            updated = with_db_retry(conn, lambda: pix.update_hidden_folder_rule(conn, rule_id, **kwargs))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        out = {"ok": True, "success": True, "updated": rule_id, "keyword": row["keyword"],
               "action": updated["action"], "action_label": updated["action_label"], "rule": updated}
        if action_given and old_action != action:
            rev = with_db_retry(
                conn, lambda: pix.revert_hidden_rule_action(conn, rule_id, row["keyword"], old_action, action))
            out["reverted"] = rev
            _invalidate_caches()
        if body.get("apply_now", True):
            res = with_db_retry(conn, lambda: pix.apply_hidden_folder_rules(conn, keyword=row["keyword"]))
            _invalidate_caches()
            out["apply"] = res
        out["rules"] = _hidden_rules_list(conn)
        return jsonify(out)
    finally:
        conn.close()


@bp.route("/api/photos/hidden-rules/<int:rule_id>", methods=["DELETE"])
def api_photo_hidden_rules_delete(rule_id):
    """🙈 폴더 키워드 자동 숨김 규칙 삭제 (관리자 전용).
    규칙만 지우고 이미 붙은 태그·숨김 표시는 그대로 둡니다 (앞으로 자동 적용만 멈춤)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute("SELECT id, keyword FROM hidden_folder_rules WHERE id = ?", (rule_id,)).fetchone()
        if row is None:
            return jsonify({"error": "규칙을 찾을 수 없습니다"}), 404
        def delete_rule():
            conn.execute("DELETE FROM hidden_folder_rules WHERE id = ?", (rule_id,))
            conn.commit()

        with_db_retry(conn, delete_rule, immediate=True)
        return jsonify({"ok": True, "success": True, "deleted": rule_id, "keyword": row["keyword"],
                        "rules": _hidden_rules_list(conn)})
    finally:
        conn.close()


@bp.route("/api/photos/hidden-rules/apply", methods=["POST"])
def api_photo_hidden_rules_apply():
    """🙈 켜진 폴더 키워드 규칙을 인덱싱된 사진 전체에 다시 적용 (관리자 전용).
    body: {dry_run?: true} — dry_run 이면 DB 를 바꾸지 않고 일치·처리 숫자만 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    dry_run = bool(body.get("dry_run"))
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = with_db_retry(conn, lambda: pix.apply_hidden_folder_rules(conn, dry_run=dry_run))
        if not dry_run:
            _invalidate_caches()
        out = {"ok": True, "success": True, "dry_run": dry_run}
        out.update(res)
        return jsonify(out)
    finally:
        conn.close()


# ---------------------------------------------------------------- 📅 양력 기념일 자동 태그 (관리자 전용 · 로컬 DB 전용)
# 촬영일(photos.taken_at)의 월·일(MM-DD)이 규칙과 맞으면 photo_tags(source='date_auto') 로 태그를 붙입니다.
# 규칙은 Pi 의 로컬 photo_index.db 의 date_tag_rules 에만 저장됩니다 (tools/photo_date_tags.py).

def _date_tag_rules_payload(conn):
    data = pdt.list_date_tag_rules(conn)
    data.update(ok=True, success=True)
    return data


@bp.route("/api/photos/date-tags")
def api_photo_date_tags():
    """📅 양력 기념일 자동 태그 규칙 목록 + 규칙별 부여 장수 (관리자 전용 — 비관리자·비로그인 403 admin_required)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        return jsonify(_date_tag_rules_payload(conn))
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/date-tags", methods=["POST"])
def api_photo_date_tags_add():
    """📅 기념일 규칙 추가 (관리자 전용). body: {month, day, tag}
    달력에 없는 날짜(02-30 · 13-01 등)나 중복 규칙은 400. 새 규칙은 켜진 상태로 저장됩니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        month, day, tag = body.get("month"), body.get("day"), body.get("tag")
        try:
            rule = with_db_retry(conn, lambda: pdt.add_date_tag_rule(conn, month, day, tag), immediate=True)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        payload = _date_tag_rules_payload(conn)
        payload.update(rule=rule)
        return jsonify(payload)
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/date-tags/<int:rule_id>", methods=["PATCH"])
def api_photo_date_tags_update(rule_id):
    """📅 기념일 규칙 켜기/끄기 (관리자 전용). body: {enabled: true|false}
    끄면 그 규칙이 자동으로 붙였던 source='date_auto' 태그만 빼고(사람이 붙인 태그는 그대로),
    켜면 그 규칙을 지금 사진들에 바로 적용합니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict) or "enabled" not in body:
        return jsonify({"error": "enabled (true/false) 값을 보내 주세요"}), 400
    if not isinstance(body.get("enabled"), bool):
        return jsonify({"error": "enabled 는 true 또는 false 여야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = with_db_retry(conn, lambda: pdt.set_date_tag_rule_enabled(conn, rule_id, body["enabled"]), immediate=True)
        if res is None:
            return jsonify({"error": "규칙을 찾을 수 없습니다"}), 404
        _invalidate_caches()
        payload = _date_tag_rules_payload(conn)
        payload.update(res)
        return jsonify(payload)
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/date-tags/<int:rule_id>", methods=["DELETE"])
def api_photo_date_tags_delete(rule_id):
    """📅 기념일 규칙 삭제 (관리자 전용). 그 규칙이 자동으로 붙였던 source='date_auto' 태그만 함께 뺍니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = with_db_retry(conn, lambda: pdt.delete_date_tag_rule(conn, rule_id), immediate=True)
        if res is None:
            return jsonify({"error": "규칙을 찾을 수 없습니다"}), 404
        _invalidate_caches()
        payload = _date_tag_rules_payload(conn)
        payload.update(res)
        return jsonify(payload)
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/date-tags/apply", methods=["POST"])
def api_photo_date_tags_apply():
    """📅 켜진 기념일 규칙을 인덱싱된 사진 전체에 일괄 적용 (관리자 전용).
    body: {dry_run?: true} — dry_run 이면 DB 를 바꾸지 않고 숫자만 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    dry_run = bool(body.get("dry_run"))
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = with_db_retry(conn, lambda: pdt.apply_date_tags(conn, dry_run=dry_run), immediate=not dry_run)
        if not dry_run:
            _invalidate_caches()
        out = {"ok": True, "success": True, "dry_run": dry_run}
        out.update(res)
        return jsonify(out)
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/day-hidden-count")
def api_photo_day_hidden_count():
    """그날 하루 보기 화면용: 보이는 사진 수(visible_count)와, 관리자에게만 숨김 사진 수(hidden_count) · 민감 사진 수(sensitive_count).
    관리자에게 hidden_count 는 숨김 사진 전체(숨김+민감 포함), sensitive_count 는 숨김이 아닌 민감 사진(🔒 를 켰을 때 새로 나타나는 사진)입니다.
    비관리자 응답에는 숨김·민감 개수 필드가 전혀 없습니다 (민감 사진의 존재는 비관리자에게 보이지 않게)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    day = _strict_day(request.args.get("day"))
    if day is None:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"date": day, "visible_count": 0, "admin": bool(_auth["is_admin"]())})
    try:
        live = "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"
        allowed = _allowed_tags_sql("p")
        allowed_sql = f" AND {allowed}" if allowed else ""
        base = f"FROM photos p WHERE {pix.PHOTO_DAY_SQL} = ? AND {live}"
        if not _auth["is_admin"]():
            # 비관리자: 보이는 사진 수만 — 숨김·민감 관련 필드 일절 없음
            visible = conn.execute(f"SELECT COUNT(*) {base} AND NOT {HIDDEN_SQL} AND NOT {SENSITIVE_SQL}{allowed_sql}", (day,)).fetchone()[0]
            return jsonify({"date": day, "visible_count": visible, "admin": False})
        # 관리자: visible_count 는 🔒·🙈 를 모두 끈 실제 화면 장수 (민감·숨김 제외)
        visible = conn.execute(f"SELECT COUNT(*) {base} AND NOT {HIDDEN_SQL} AND NOT {SENSITIVE_SQL}{allowed_sql}", (day,)).fetchone()[0]
        hidden_count = conn.execute(f"SELECT COUNT(*) {base} AND {HIDDEN_SQL}", (day,)).fetchone()[0]
        sensitive_count = conn.execute(f"SELECT COUNT(*) {base} AND {SENSITIVE_SQL} AND NOT {HIDDEN_SQL}", (day,)).fetchone()[0]
        out = {"date": day, "visible_count": visible, "admin": True}
        out.update(hidden_count=hidden_count, sensitive_count=sensitive_count, admin=True)
        return jsonify(out)
    finally:
        conn.close()


# ---------------------------------------------------------------- 민감 사진 검토 (관리자 — 2차 비밀번호 없음)
# 예전에 자동으로 풀린 민감 사진을 다시 잠그고(restore), 사람이 안 찍힌 민감 사진은 해제를 '추천'만 합니다.
# 추천된 사진도 관리자가 명시적으로 고른 것(sha256 목록)만 풉니다 — '전체 해제' 같은 암묵적 처리는 없습니다.
# 추천 목록·경로·설명·썸네일은 관리자에게만 보입니다.

def _sensitive_admin_required():
    """민감 사진 검토 API 공통 권한: 관리자만 (아니면 403 admin_required). 2차 비밀번호는 없습니다."""
    return _require_admin()


def _body_sha_list(body):
    """body 의 sha256s 목록(64자리 16진수만). 명시적인 목록이 아니면 None — 전체 해제 같은 암묵 처리를 막습니다."""
    raw = body.get("sha256s") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        return None
    out = [s.strip().lower() for s in raw if isinstance(s, str) and s.strip()]
    return list(dict.fromkeys(s for s in out if re.fullmatch(r"[0-9a-f]{64}", s)))


@bp.route("/api/photos/sensitive/auto-unmarked")
def api_photo_sensitive_auto_unmarked():
    """예전에 자동으로 풀린 민감 사진 목록 (관리자).
    photo_auto_log 의 auto_unmark_sensitive 기록 중 지금 sensitive != 1 인 사진만 돌려줍니다.
    항목: photo_id, sha256, path, caption, tags, ai_tags, user_tags, logged_at, detail"""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        items = photo_ai.auto_unmarked_photos(conn)
        return jsonify({"success": True, "total": len(items), "items": items})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/sensitive/auto-unmarked-dismiss", methods=["POST"])
def api_photo_sensitive_auto_unmarked_dismiss():
    """자동 해제된 민감 사진 복구 목록에서 '검토 완료(목록에서 빼기)' (관리자).
    body: {sha256s: [...]} — 반드시 목록을 명시해야 합니다 (빈 목록·잘못된 값은 400).
    민감 표시는 풀린 상태(sensitive != 1) 그대로 두고 복구 목록(auto_unmarked_photos)에서만 영구히 뺍니다.
    돌려줄: {ok, success, requested, dismissed, skipped}"""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    shas = _body_sha_list(_json_object())
    if not shas:
        return jsonify({"error": "목록에서 뺄 사진(sha256) 목록을 지정하세요"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = photo_ai.dismiss_auto_unmarked(conn, shas)
        return jsonify({"ok": True, "success": True, **res})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/sensitive/restore", methods=["POST"])
def api_photo_sensitive_restore():
    """자동으로 풀린 민감 사진을 다시 잠급니다 (관리자).
    body: {sha256s: [...]} — 반드시 목록을 명시해야 합니다 (빈 목록·누락은 400).
    photo_flags.sensitive = 1 로 되돌리고 photo_auto_log 에 restore_sensitive 로 남깁니다."""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    shas = _body_sha_list(_json_object())
    if not shas:
        return jsonify({"error": "다시 잠글 사진(sha256) 목록을 지정하세요"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = photo_ai.restore_auto_unmarked(conn, shas, dry_run=False)
        if res["restored"]:
            _invalidate_caches()
        return jsonify({"success": True, **res})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/sensitive/unmark-candidates")
def api_photo_sensitive_unmark_candidates():
    """민감 해제 추천 목록 (관리자). ?limit=50&offset=0
    사람·나체가 아니라고 AI 가 본 민감 사진 중 '유지(추천 제외)'로 뺀 것을 뺀 목록입니다.
    항목: photo_id, sha256, path, caption, taken_at, ai_tags, user_tags, tags"""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit") or 50)
        offset = int(request.args.get("offset") or 0)
    except ValueError:
        return jsonify({"error": "limit·offset 은 숫자여야 합니다"}), 400
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = photo_ai.unmark_candidate_photos(conn, limit=limit, offset=offset)
        return jsonify({"success": True, **res})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/sensitive/unmark-approve", methods=["POST"])
def api_photo_sensitive_unmark_approve():
    """관리자가 승인한 비인물 민감 사진만 잠금을 풉니다 (관리자).
    body: {sha256s: [...]} — 명시한 목록만 처리합니다 (빈 목록·누락 400).
    아직 sensitive = 1 이고 비인물 판정인 사진만 풀고, photo_auto_log 에 manual_approve_unmark_sensitive 로 남깁니다."""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    shas = _body_sha_list(_json_object())
    if not shas:
        return jsonify({"error": "해제를 승인할 사진(sha256) 목록을 지정하세요"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = photo_ai.approve_unmark_sensitive(conn, shas)
        if res["unmarked"]:
            _invalidate_caches()
        return jsonify({"success": True, **res})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/sensitive/unmark-dismiss", methods=["POST"])
def api_photo_sensitive_unmark_dismiss():
    """민감 해제 추천에서 '유지(추천 제외)' (관리자).
    body: {sha256s: [...]} — 잠금(sensitive = 1)은 그대로 두고 추천 목록에서만 뺍니다."""
    denied = _sensitive_admin_required()
    if denied:
        return denied
    shas = _body_sha_list(_json_object())
    if not shas:
        return jsonify({"error": "추천에서 뺄 사진(sha256) 목록을 지정하세요"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = photo_ai.dismiss_sensitive_review(conn, shas)
        return jsonify({"success": True, **res})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


# ---------------------------------------------------------------- 정리 (관리자)
# 파일을 지우지 않고 각 매체의 .photo_trash/<묶음>/ 으로 옮깁니다. 정리함에서 묶음 단위로 되돌릴 수 있습니다.

def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _default_keepers(frows, ai=None):
    """매체마다 남길 파일 id 하나씩 (다른 매체의 사본은 백업으로 보고 건드리지 않음).
    ai: photo_dedupe.keepers_for 결과 — 규칙 점수와 Gemini 가 고른 파일이 있으면 그것을 남깁니다."""
    by_media = {}
    for f in frows:
        by_media.setdefault(f["media_id"], []).append(f)
    return {(ai[mid][0] if ai and mid in ai else min(fs, key=pix.keeper_rank)["id"]) for mid, fs in by_media.items()}


def _cleanup_result(res, batch):
    _invalidate_caches()
    return jsonify({"success": True, "batch": batch, "moved": res["moved"],
                    "skipped": [{"path": p, "reason": r} for p, r in res["skipped"]]})


@bp.route("/api/photos/cleanup/duplicates", methods=["POST"])
def api_cleanup_duplicates():
    """같은 내용(SHA-256) 파일 정리. body: {groups: [{photo_id, keep_file_ids?: [...]}, ...]}
    매체마다 한 개는 반드시 남깁니다. keep_file_ids 에 준 파일은 그 매체에서 남길 파일이 됩니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    groups = body.get("groups") or []
    if not isinstance(groups, list) or not groups:
        return jsonify({"error": "정리할 사진을 지정하세요"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        remove, kept = [], {}
        for g in groups[:1000]:
            if not isinstance(g, dict):
                return jsonify({"error": "정리할 사진을 지정하세요"}), 400
            try:
                photo_id = int(g.get("photo_id"))
            except (TypeError, ValueError):
                return jsonify({"error": "photo_id 가 필요합니다"}), 400
            frows = conn.execute(
                "SELECT id, media_id, rel_path, modified_at FROM photo_files WHERE photo_id = ? AND missing = 0",
                (photo_id,)).fetchall()
            sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
            keep = _default_keepers(frows, photo_dedupe.keepers_for(conn, sha[0], frows) if sha else None)
            wants = g.get("keep_file_ids") or ([g["keep_file_id"]] if g.get("keep_file_id") is not None else [])
            if not isinstance(wants, list):
                return jsonify({"error": "keep_file_ids 는 파일 id 목록이어야 합니다"}), 400
            by_id = {f["id"]: f for f in frows}
            for want in wants:
                try:
                    chosen = by_id.get(int(want))
                except (TypeError, ValueError):
                    chosen = None
                if chosen is None:
                    return jsonify({"error": f"남길 파일(id {want})이 이 사진의 파일이 아닙니다"}), 400
                keep = {k for k in keep if by_id[k]["media_id"] != chosen["media_id"]}
                keep.add(chosen["id"])
            for f in frows:
                if f["id"] not in keep:
                    remove.append(f["id"])
            first_keep = next((f for f in frows if f["id"] in keep), None)
            kept[photo_id] = (photo_id, first_keep["rel_path"] if first_keep else None)
        if not remove:
            return jsonify({"success": True, "moved": 0, "skipped": [], "batch": None})
        batch = pix.new_batch("duplicate")
        return _cleanup_result(pix.trash_files(conn, cfg, remove, "duplicate", batch, kept), batch)
    finally:
        conn.close()


@bp.route("/api/photos/cleanup/similar", methods=["POST"])
def api_cleanup_similar():
    """비슷한 사진 정리. body: {keep_id, remove_ids: [...], max_distance?, max_gap?}
    남길 사진의 원본이 연결된 매체에 있어야 하고, 지울 사진은 모두 남길 사진과 비슷하거나 이어서 찍은 사진이어야 합니다.
    지울 사진은 연결된 모든 매체의 파일을 옮깁니다.
    지울 사진이 남길 사진의 HEIC·JPG 짝(photo_heic_pairs)이면 HEIC·JPG 짝 정리와 같은 규칙을 씁니다 —
    남길 HEIC 의 SHA-256 을 다시 확인한 것만 옮기고, 사본에만 있는 정보는 carry_over 로 HEIC 에 옮깁니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        keep_id = int(body.get("keep_id"))
        remove_ids = sorted({int(i) for i in body.get("remove_ids") or []} - {keep_id})
        limits = _burst_limits(body)
    except (TypeError, ValueError):
        return jsonify({"error": "keep_id, remove_ids 가 필요합니다"}), 400
    if not remove_ids:
        return jsonify({"error": "정리할 사진이 없습니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if _source_path(conn, cfg, keep_id) is None:
            return jsonify({"error": "남길 사진의 원본이 연결된 매체에 없어 정리하지 않았습니다"}), 409
        outside = photo_burst.unlinked_photos(conn, keep_id, remove_ids, *limits)
        if outside:
            return jsonify({"error": f"남길 사진과 비슷한 묶음이 아닌 사진이 있습니다: {outside[:5]}"}), 400
        keep_path = conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 LIMIT 1",
                                 (keep_id,)).fetchone()
        keep_rel = keep_path[0] if keep_path else None
        # HEIC·JPG 짝(같은 순간의 HEIC↔JPG)인 지울 사진은 따로 모아 HEIC·JPG 짝 정리와 같은 안전 규칙을 거칩니다
        #  (남길 사진의 SHA-256 재확인 + 사본에만 있는 정보 carry_over). HEIC 이 섞인 경우에만 짝을 찾습니다.
        heic_map = {}   # 지울 사진 id -> (남길 쪽, 지울 쪽) — carry_over(남길, 지울) 순서
        all_ids = [keep_id, *remove_ids]
        fmt = {r[0]: r[1] for r in conn.execute(
            f"SELECT id, format FROM photos WHERE id IN ({','.join('?' * len(all_ids))})", all_ids)}
        if any(f == "HEIF" for f in fmt.values()):
            for g in heic_pairs.find_pairs(conn, "1"):
                if g["heic"]["id"] == keep_id:
                    for j in g["jpgs"]:
                        if j["id"] in remove_ids:
                            heic_map[j["id"]] = (g["heic"], j)
                else:
                    for j in g["jpgs"]:
                        if j["id"] == keep_id and g["heic"]["id"] in remove_ids:
                            heic_map[g["heic"]["id"]] = (j, g["heic"])
        heic_remove = [i for i in remove_ids if i in heic_map]
        other_remove = [i for i in remove_ids if i not in heic_map]
        # 3원칙(2026-12-28): 지울 사진이 모두 '같은 그림 사본'이면
        #  화질 좋은 이미지(A)를 위치 좋은 폴더(B)로 옮겨 남기고, 메타데이터는 남길 사진으로 병합합니다.
        loaded = photo_auto_dedupe.load_photos(conn, all_ids)
        checks = photo_diff.load_checks(conn)
        dup_ids = {pid for pid in remove_ids
                   if pid in heic_map or (keep_id in loaded and pid in loaded
                                           and photo_diff.compare(checks, loaded[keep_id], loaded[pid])[0] in ("same", "resized"))}
        reloc, reloc_why = None, None
        if len(dup_ids) == len(remove_ids) and keep_id in loaded:
            reloc, reloc_why = photo_auto_dedupe.plan_relocation(conn, keep_id, all_ids, loaded)
            if reloc_why:
                return jsonify({"error": f"화질 좋은 이미지를 남길 폴더로 옮길 수 없어 정리하지 않았습니다: {reloc_why}"}), 409
        final_keep_rel = reloc["to_rel"] if reloc else keep_rel
        moved, skipped, batches = 0, [], []
        if heic_remove:
            source = _source_path(conn, cfg, keep_id)
            need_sha = heic_map[heic_remove[0]][0].get("sha256")
            try:
                intact = source is not None and need_sha is not None and pix.sha256_file(source) == need_sha
            except OSError:
                intact = False
            if not intact:
                skipped += [(heic_map[i][1]["paths"][0] if heic_map[i][1].get("paths") else str(i),
                             "남길 HEIC·JPG 짝 사진의 원본을 확인할 수 없음") for i in heic_remove]
                heic_remove = []
        if heic_remove:
            file_ids = [r[0] for r in conn.execute(
                f"SELECT id FROM photo_files WHERE missing = 0 AND photo_id IN ({','.join('?' * len(heic_remove))})",
                heic_remove)]
            kept = {pid: (keep_id, final_keep_rel) for pid in heic_remove}
            batch = pix.new_batch("heic")
            res = pix.trash_files(conn, cfg, file_ids, "heic", batch, kept)
            moved, skipped, batches = moved + res["moved"], skipped + res["skipped"], batches + [batch]
            done_ids = [r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM photo_trash WHERE batch = ?", (batch,))]

            def carry():
                for pid in done_ids:
                    if pid in loaded and keep_id in loaded:
                        photo_auto_dedupe.carry_over(conn, keep_id, loaded[keep_id]["sha256"], pid,
                                                    loaded[pid]["sha256"], actor="관리자")
                    else:
                        heic_pairs.carry_over(conn, *heic_map[pid], actor="관리자")

            if done_ids:
                pix.with_db_retry(conn, carry, immediate=True, commit=True)
        if other_remove:
            file_ids = [r[0] for r in conn.execute(
                f"SELECT id FROM photo_files WHERE missing = 0 AND photo_id IN ({','.join('?' * len(other_remove))})",
                other_remove)]
            kept = {pid: (keep_id, final_keep_rel) for pid in other_remove}
            batch = pix.new_batch("similar")
            res = pix.trash_files(conn, cfg, file_ids, "similar", batch, kept)
            moved, skipped, batches = moved + res["moved"], skipped + res["skipped"], batches + [batch]
            done_other = [r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM photo_trash WHERE batch = ?", (batch,))]
            carry_ids = [pid for pid in done_other if pid in dup_ids and keep_id in loaded and pid in loaded]
            if carry_ids:
                def carry_other():
                    for pid in carry_ids:
                        photo_auto_dedupe.carry_over(conn, keep_id, loaded[keep_id]["sha256"], pid,
                                                    loaded[pid]["sha256"], actor="관리자")

                pix.with_db_retry(conn, carry_other, immediate=True, commit=True)
        relocated = None
        if reloc:
            loc_id = reloc.get("location_id")
            trow = conn.execute("SELECT batch FROM photo_trash WHERE photo_id = ? AND restored_at IS NULL "
                                "ORDER BY id DESC LIMIT 1", (loc_id,)).fetchone()
            try:
                pix.relocate_file(
                    conn, cfg, reloc["keep_file_id"], reloc["to_rel"], actor="관리자",
                    batch=trow["batch"] if trow else (batches[-1] if batches else None),
                    keep_photo_id=keep_id, keep_sha256=loaded[keep_id]["sha256"],
                    drop_photo_id=loc_id, drop_sha256=(loaded.get(loc_id) or {}).get("sha256"),
                    detail=f"이미지 위치 이동: {reloc['from_rel']} → {reloc['to_rel']} (위치 좋은 폴더로)")
                relocated = {"from": reloc["from_rel"], "to": reloc["to_rel"]}
            except ValueError as exc:
                skipped.append((reloc["from_rel"], f"이미지 위치 이동을 하지 못했습니다: {exc}"))
        _invalidate_caches()
        out = {"success": True, "batch": batches[-1] if batches else None, "batches": batches,
               "moved": moved, "skipped": [{"path": p, "reason": r} for p, r in skipped]}
        if relocated:
            out["relocated"] = relocated
        return jsonify(out)
    finally:
        conn.close()


HEIC_CLEANUP_MAX = 200


@bp.route("/api/photos/cleanup/heic-pairs", methods=["POST"])
def api_cleanup_heic_pairs():
    """HEIC 와 짝인 JPG 정리. body: {jpg_ids: [...]} — 짝은 서버가 다시 찾으므로 지금도 짝인 JPG 만 받습니다.
    남길 HEIC 원본을 다시 읽어 색인 때와 내용(SHA-256)이 같은 것만 정리하고, JPG 에 직접 붙인 정보는 HEIC 로 복사합니다.
    only_same: true 면 지금 '정리해도 되는 JPG' 가 아닌 것은 건너뜁니다 (열어 둔 화면이 오래된 경우).
    permanent: true 면 정보를 복사한 뒤 정리함에 남기지 않고 바로 완전히 지웁니다 (되돌릴 수 없음)."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    raw, permanent = body.get("jpg_ids"), body.get("permanent", False)
    if type(permanent) is not bool:
        return jsonify({"error": "permanent 는 true/false 여야 합니다"}), 400
    if not isinstance(raw, list) or not raw or any(type(i) is not int for i in raw):
        return jsonify({"error": "정리할 JPG 를 고르세요"}), 400
    ids = sorted(set(raw))
    if len(ids) > HEIC_CLEANUP_MAX:
        return jsonify({"error": f"한 번에 {HEIC_CLEANUP_MAX}장까지 정리할 수 있습니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        pairs = {j["id"]: (g["heic"], j) for g in heic_pairs.find_pairs(conn, _visibility_clause()) for j in g["jpgs"]}
        outside = [i for i in ids if i not in pairs]
        if outside:
            return jsonify({"error": f"HEIC 와 짝이 아닌 사진이 있습니다. 새로고침한 뒤 다시 고르세요: {outside[:5]}"}), 409
        changed = [i for i in ids if body.get("only_same") and pairs[i][1]["kind"] != "same"]
        broken = [(pairs[i][1]["paths"][0], f"확인 필요: {pairs[i][1]['reasons'][0]}") for i in changed]
        ids = [i for i in ids if i not in changed]
        intact = {}
        for heic, _ in (pairs[i] for i in ids):
            if heic["id"] not in intact:
                path = _source_path(conn, cfg, heic["id"])
                try:
                    intact[heic["id"]] = path is not None and pix.sha256_file(path) == heic["sha256"]
                except OSError:
                    intact[heic["id"]] = False
        ready = [i for i in ids if intact[pairs[i][0]["id"]]]
        broken += [(pairs[i][1]["paths"][0], "남길 HEIC 원본을 확인할 수 없음") for i in ids if i not in ready]
        # 3원칙(2026-12-28): JPG 가 이름 붙은 폴더(=더 좋은 위치)에 있으면 HEIC 원본을 그 폴더로 옮겨 남깁니다
        loaded = photo_auto_dedupe.load_photos(conn, [i for i in ready] + [pairs[i][0]["id"] for i in ready])
        moved_heic = {}
        for i in ready:
            moved_heic.setdefault(pairs[i][0]["id"], []).append(i)
        reloc_plan = {}
        for hid, jids in list(moved_heic.items()):
            reloc, why = photo_auto_dedupe.plan_relocation(conn, hid, [hid, *jids], loaded)
            if why:
                for jid in jids:
                    broken.append((pairs[jid][1]["paths"][0] if pairs[jid][1].get("paths") else str(jid),
                                   f"화질 좋은 이미지를 남길 폴더로 옮길 수 없음: {why}"))
                moved_heic.pop(hid)
            else:
                reloc_plan[hid] = reloc
        ready = [i for jids in moved_heic.values() for i in jids]
        batch, res, purged, relocated = None, {"moved": 0, "skipped": []}, {"purged": 0, "bytes": 0}, []
        if ready:
            marks = ",".join("?" * len(ready))
            file_ids = [r[0] for r in conn.execute(
                f"SELECT id FROM photo_files WHERE missing = 0 AND photo_id IN ({marks})", ready)]
            kept = {}
            for i in ready:
                hid = pairs[i][0]["id"]
                reloc = reloc_plan.get(hid)
                kept[i] = (hid, reloc["to_rel"] if reloc else pairs[i][0]["paths"][0])
            # 완전 삭제가 같은 초에 버린 다른 묶음까지 지우지 않도록 묶음 이름을 따로 짓습니다
            batch = f"{pix.new_batch('heic-direct')}-{uuid.uuid4().hex[:8]}" if permanent else pix.new_batch("heic")
            res = pix.trash_files(conn, cfg, file_ids, "heic", batch, kept)
            moved = [r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM photo_trash WHERE batch = ?", (batch,))]

            def carry():
                for i in moved:
                    hid = pairs[i][0]["id"]
                    if hid in loaded and i in loaded:
                        photo_auto_dedupe.carry_over(conn, hid, loaded[hid]["sha256"], i, loaded[i]["sha256"],
                                                    actor="관리자")
                    else:
                        heic_pairs.carry_over(conn, *pairs[i], actor="관리자")

            pix.with_db_retry(conn, carry, immediate=True, commit=True)
            for hid, jids in moved_heic.items():
                reloc = reloc_plan.get(hid)
                if not reloc or not any(j in moved for j in jids):
                    continue
                loc_id = reloc.get("location_id")
                try:
                    pix.relocate_file(
                        conn, cfg, reloc["keep_file_id"], reloc["to_rel"], actor="관리자", batch=batch,
                        keep_photo_id=hid, keep_sha256=loaded[hid]["sha256"], drop_photo_id=loc_id,
                        drop_sha256=(loaded.get(loc_id) or {}).get("sha256"),
                        detail=f"이미지 위치 이동: {reloc['from_rel']} → {reloc['to_rel']} (위치 좋은 폴더로)")
                    relocated.append({"from": reloc["from_rel"], "to": reloc["to_rel"]})
                except ValueError as exc:
                    broken.append((reloc["from_rel"], f"이미지 위치 이동을 하지 못했습니다: {exc}"))
            if permanent and res["moved"]:   # 정보를 HEIC 로 옮긴 다음에만 지웁니다
                purged = pix.purge_trash(conn, cfg, ids=[r[0] for r in conn.execute(
                    "SELECT id FROM photo_trash WHERE batch = ?", (batch,))])
        _invalidate_caches()
        out = {"success": True, "batch": batch, "moved": res["moved"],
               "skipped": [{"path": p, "reason": r} for p, r in broken + res["skipped"]],
               **({"permanent": True, "purged": purged["purged"], "bytes": purged["bytes"],
                   "left_in_trash": res["moved"] - purged["purged"]} if permanent else {})}
        if relocated:
            out["relocated"] = relocated
        return jsonify(out)
    finally:
        conn.close()


@bp.route("/api/photos/trash")
def api_photo_trash():
    """정리한 묶음 목록 (최근 것부터 50개씩, ?before=<이전 응답의 next>)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"batches": [], "next": None})
    before = request.args.get("before") or ""
    try:
        rows = conn.execute(
            """SELECT batch, reason, COUNT(*) AS count, SUM(size_bytes) AS bytes, MIN(moved_at) AS moved_at,
                      SUM(restored_at IS NULL AND purged_at IS NULL) AS in_trash,
                      SUM(restored_at IS NOT NULL) AS restored, SUM(purged_at IS NOT NULL) AS purged,
                      MIN(photo_id) AS sample_photo
               FROM photo_trash WHERE ? = '' OR batch < ? GROUP BY batch ORDER BY batch DESC LIMIT 51""",
            (before, before)).fetchall()
        return jsonify({"batches": [dict(r) for r in rows[:50]], "next": rows[49]["batch"] if len(rows) > 50 else None})
    finally:
        conn.close()


# ---------------------------------------------------------------- 📄 스크린샷·문서 감지 정리 (관리자)
# AI 분류(tools/photo_ai.py CATEGORIES 의 '스크린샷' · '문서', photo_tags.source='ai')가 붙은 사진과,
# 파일 이름·폴더 이름(screenshot · 스크린샷 · 화면캡처 · 문서 · 계약서 · 영수증 …)으로 감지한 사진을 모읍니다.
# 정리(이동)는 이 API 가 하지 않고 기존 /api/photos/bulk/delete(정리함 .photo_trash · reason='manual')를 그대로 씁니다.
DOCS_CLEANUP_FILTERS = ("all", "screenshot", "document")
DOCS_CLEANUP_SORTS = ("taken_desc", "taken_asc", "size_desc")
DOCS_AI_KEYWORDS = {"screenshot": ("스크린샷",), "document": ("문서",)}
DOCS_NAME_KEYWORDS = {
    "screenshot": ("screenshot", "screen shot", "screen-shot", "screen_shot",
                   "스크린샷", "스크린 샷", "화면캡처", "화면 캡처", "화면캡쳐", "화면 캡쳐"),
    "document": ("문서", "document", "영수증", "계약서", "명세서", "확인서", "증명서", "진단서",
                 "청구서", "고지서", "등본", "초본", "receipt", "invoice", "스캔", "scan"),
}
DOCS_CLEANUP_TTL = 60   # 초 — 후보 계산(파일 경로 LIKE 스캔)을 잠깐 재사용
DOCS_MAX_PAGE = 200


def _docs_find_keyword(text, kw):
    """text 안에서 kw(대소문자 무시)를 찾아 원래 표기를 돌려줍니다. 없으면 None."""
    low, k = str(text or "").lower(), kw.lower()
    i = low.find(k)
    return text[i:i + len(kw)] if i >= 0 else None


def _docs_name_hits(rel_path):
    """파일 경로에서 스크린샷·문서 감지 근거를 찾습니다 — 파일 이름을 먼저, 없으면 폴더 이름.
    돌려주는 값: [{kind: 'filename'|'folder', category: 'screenshot'|'document', label, keyword}]"""
    path = str(rel_path or "")
    name = path.rsplit("/", 1)[-1]
    folder = path[: -(len(name) + 1)] if "/" in path else ""
    out = []
    for cat, kws in DOCS_NAME_KEYWORDS.items():
        for kw in kws:
            hit = _docs_find_keyword(name, kw)
            if hit:
                out.append({"kind": "filename", "category": cat, "label": f"파일명: {hit}", "keyword": hit})
                break
            hit = _docs_find_keyword(folder, kw)
            if hit:
                out.append({"kind": "folder", "category": cat, "label": f"폴더: {hit}", "keyword": hit})
                break
    return out


def _docs_cleanup_key(conn, cfg):
    """후보 캐시 열쇠: 이번 요청의 가시성 조건(민감·숨김 보기 포함) + DB 내용 서명."""
    return (_visibility_clause(), _data_stamp(conn, cfg.get("db_path") if cfg else None))


def _docs_cleanup_data(conn, cfg):
    """가시성 조건 안에서 스크린샷·문서 후보와 감지 근거를 계산합니다 (TTL 캐시).
    돌려주는 값: {"items": [{id, taken_at, size_bytes, sha256, types, evidence}], "counts": {...}, "bytes": {...}}.
    숨김·민감 사진 제외와 비관리자 허용 태그 제한은 _visibility_clause 와 같은 규칙을 조인으로 씁니다."""
    key = _docs_cleanup_key(conn, cfg)
    now = time.time()
    with _docs_cleanup_lock:
        hit = _docs_cleanup_cache
        if hit["key"] == key and hit["at"] > now:
            return hit["value"]
    vis = _vis_join_clause("fl")
    ev = {}   # photo_id -> 감지 근거 목록
    # 1) AI 분류 태그 (photo_tags tag·sha256 인덱스 사용)
    for cat, tags in DOCS_AI_KEYWORDS.items():
        marks = ",".join("?" * len(tags))
        rows = conn.execute(
            f"""SELECT DISTINCT p.id AS id, t.tag AS tag
                  FROM photo_tags t JOIN photos p ON p.sha256 = t.sha256
                  LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
                 WHERE t.source = 'ai' AND t.tag IN ({marks}) AND {vis}
                   AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""",
            list(tags)).fetchall()
        for r in rows:
            ev.setdefault(r["id"], []).append(
                {"kind": "ai", "category": cat, "label": f"AI: {r['tag']}", "keyword": r["tag"]})
    # 2) 파일 이름·폴더 이름 감지 — 한 번만 LIKE 스캔하고, 근거 문구는 파이썬에서 만듭니다
    all_kw = sorted({kw.lower() for kws in DOCS_NAME_KEYWORDS.values() for kw in kws})
    like_sql = " OR ".join(["LOWER(f.rel_path) LIKE ?"] * len(all_kw))
    rows = conn.execute(
        f"""SELECT p.id AS id, f.rel_path AS rel_path
              FROM photo_files f JOIN photos p ON p.id = f.photo_id
              LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256
             WHERE f.missing = 0 AND {vis} AND ({like_sql})
             ORDER BY p.id, f.id""",
        [f"%{kw}%" for kw in all_kw]).fetchall()
    for r in rows:
        for h in _docs_name_hits(r["rel_path"]):
            ev.setdefault(r["id"], []).append(h)
    # 3) 후보 메타데이터 (사진별로 중복 근거는 한 번만)
    items = []
    for chunk in _chunks(list(ev)):
        rows = conn.execute(
            f"SELECT p.id, p.taken_at, p.size_bytes, p.sha256 FROM photos p WHERE p.id IN ({','.join('?' * len(chunk))})",
            chunk).fetchall()
        for r in rows:
            seen, evidence = set(), []
            for e in ev.get(r["id"], []):
                sig = (e["kind"], e["category"], e["label"])
                if sig in seen:
                    continue
                seen.add(sig)
                evidence.append(e)
            types = sorted({e["category"] for e in evidence})
            items.append({"id": r["id"], "taken_at": r["taken_at"], "size_bytes": r["size_bytes"] or 0,
                          "sha256": r["sha256"], "types": types, "evidence": evidence})
    counts = {
        "all": len(items),
        "screenshot": sum(1 for it in items if "screenshot" in it["types"]),
        "document": sum(1 for it in items if "document" in it["types"]),
    }
    counts["both"] = sum(1 for it in items if len(it["types"]) > 1)
    sizes = {
        "all": sum(it["size_bytes"] for it in items),
        "screenshot": sum(it["size_bytes"] for it in items if "screenshot" in it["types"]),
        "document": sum(it["size_bytes"] for it in items if "document" in it["types"]),
    }
    value = {"items": items, "counts": counts, "bytes": sizes}
    with _docs_cleanup_lock:
        _docs_cleanup_cache.update(key=key, at=now + DOCS_CLEANUP_TTL, value=value)
    return value


def _docs_safety_map(conn, rows):
    """페이지에 담긴 사진들의 보호 표시 사유 — 메모·제목·좋아요·사용자 태그·수동 인물 이름.
    이런 표시가 붙은 사진은 화면의 '전체 선택'에서 기본으로 빠지고 ⚠ 보호 배지가 붙습니다."""
    if not rows:
        return {}
    by_sha = {r["sha256"]: r["id"] for r in rows}
    shas = list(by_sha)
    out = {pid: [] for pid in by_sha.values()}
    marks = ",".join("?" * len(shas))
    for r in conn.execute(
            f"SELECT sha256, note, user_title, liked FROM photo_flags WHERE sha256 IN ({marks})", shas):
        reasons = out[by_sha[r["sha256"]]]
        if (r["note"] or "").strip():
            reasons.append("메모")
        if (r["user_title"] or "").strip():
            reasons.append("제목")
        if r["liked"]:
            reasons.append("좋아요")
    for sha, n in conn.execute(
            f"SELECT sha256, COUNT(*) FROM photo_tags WHERE sha256 IN ({marks}) AND source = 'user' GROUP BY sha256", shas):
        if n:
            out[by_sha[sha]].append(f"태그 {n}")
    try:   # 수동 얼굴 이름(인물 라벨링) — 무시·라벨링금지가 아닌 얼굴만
        for sha, n in conn.execute(
                f"""SELECT pf.sha256, COUNT(DISTINCT pf.person_id) FROM photo_faces pf
                      JOIN people pe ON pe.id = pf.person_id
                     WHERE pf.sha256 IN ({marks}) AND pf.person_id IS NOT NULL
                       AND COALESCE(pf.ignored, 0) = 0 AND COALESCE(pe.no_label, 0) = 0
                     GROUP BY pf.sha256""", shas):
            if n:
                out[by_sha[sha]].append(f"인물 이름 {n}")
    except sqlite3.Error:
        pass   # 예전 DB 에 photo_faces·people 이 없어도 나머지 보호 표시는 계속
    return out


@bp.route("/api/photos/cleanup/docs")
def api_photo_cleanup_docs():
    """📄 스크린샷·문서 감지 정리 (관리자) — AI 분류(스크린샷·문서)와 파일 이름·폴더 이름으로 감지한 사진 목록.
    ?filter=all|screenshot|document &sort=taken_desc|taken_asc|size_desc &page= &per_page=
    숨김·민감 사진은 기존 가시성 규칙(show_hidden=1 · show_sensitive=1)을 그대로 따릅니다.
    사진마다 docs_types · docs_evidence(감지 근거 배지) · docs_safety(보호 사유) · docs_protected 를 담아 돌려줍니다.
    정리(이동)는 이 API 가 아니라 기존 /api/photos/bulk/delete(정리함 · reason='manual')로 합니다."""
    denied = _require_admin()
    if denied:
        return denied
    flt = request.args.get("filter") or "all"
    if flt not in DOCS_CLEANUP_FILTERS:
        return jsonify({"error": f"filter 는 {', '.join(DOCS_CLEANUP_FILTERS)} 중 하나입니다"}), 400
    sort = request.args.get("sort") or "taken_desc"
    if sort not in DOCS_CLEANUP_SORTS:
        return jsonify({"error": f"sort 는 {', '.join(DOCS_CLEANUP_SORTS)} 중 하나입니다"}), 400
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(DOCS_MAX_PAGE, max(1, request.args.get("per_page", 60, type=int)))
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        data = _docs_cleanup_data(conn, cfg)
        pool = data["items"] if flt == "all" else [it for it in data["items"] if flt in it["types"]]
        if sort == "taken_asc":
            pool = sorted(pool, key=lambda it: (it["taken_at"] is None, it["taken_at"] or "", it["id"]))
        elif sort == "size_desc":
            pool = sorted(pool, key=lambda it: (it["size_bytes"] or 0, it["id"]), reverse=True)
        else:   # taken_desc (최신순) — 촬영일 없는 사진은 뒤로
            pool = sorted(pool, key=lambda it: (it["taken_at"] is not None, it["taken_at"] or "", it["id"]),
                          reverse=True)
        total = len(pool)
        page_items = pool[(page - 1) * per_page: page * per_page]
        rows = []
        if page_items:
            ids = [it["id"] for it in page_items]
            rows = conn.execute(f"{SUMMARY_SELECT} WHERE p.id IN ({','.join('?' * len(ids))})", ids).fetchall()
            order = {it["id"]: i for i, it in enumerate(page_items)}
            rows.sort(key=lambda r: order.get(r["id"], 0))
        summaries = {s["id"]: s for s in _photo_summaries(conn, rows, _auth["is_admin"](), cfg=cfg)}
        safety = _docs_safety_map(conn, rows)
        out_items = []
        for it in page_items:
            s = summaries.get(it["id"])
            if s is None:
                continue
            reasons = safety.get(it["id"], [])
            s["docs_types"] = it["types"]
            s["docs_evidence"] = it["evidence"]
            s["docs_safety"] = reasons
            s["docs_protected"] = bool(reasons)
            out_items.append(s)
        return jsonify({"items": out_items, "total": total, "page": page, "per_page": per_page,
                        "has_more": page * per_page < total, "filter": flt, "sort": sort,
                        "counts": data["counts"], "bytes": data["bytes"]})
    finally:
        conn.close()


# 정리함 파일의 종류: 사진 기록(photos)이 지워진 파일도 있어 그때는 확장자로 판단합니다
TRASH_VIDEO_SQL = ("COALESCE(p.media_type = 'video', " + " OR ".join(
    f"lower(t.rel_path) LIKE '%{ext}'" for ext in sorted(pix.VIDEO_EXTENSIONS)) + ")")
TRASH_SELECT_SQL = f"""
    SELECT t.id, t.batch, t.reason, t.sha256, t.media_id, t.rel_path, t.trash_rel_path, t.size_bytes, t.moved_at,
           m.name AS name, p.taken_at, p.width, p.height, p.duration, p.video_codec, p.mime_type,
           {TRASH_VIDEO_SQL} AS is_video, {pix.TRASH_COPY_SQL} AS copy_path, {pix.TRASH_SIMILAR_SQL} AS similar_id,
           p.phash IS NOT NULL AS similar_known,
           COALESCE(fl.sensitive, 0) AS sensitive, COALESCE(fl.hidden, 0) AS hidden, COALESCE(fl.rotation, 0) AS rotation
    FROM photo_trash t JOIN media m ON m.id = t.media_id
    LEFT JOIN photos p ON p.sha256 = t.sha256
    LEFT JOIN photo_flags fl ON fl.sha256 = t.sha256
    WHERE t.restored_at IS NULL AND t.purged_at IS NULL"""
TRASH_PAGE_MAX = 200
TRASH_PURGE_MAX_IDS = 20000
TRASH_MATCH_SQL = {
    "copy": f"{pix.TRASH_COPY_SQL} IS NOT NULL",
    "similar": f"{pix.TRASH_SIMILAR_SQL} IS NOT NULL",
    "none": f"{pix.TRASH_COPY_SQL} IS NULL AND {pix.TRASH_SIMILAR_SQL} IS NULL",
}


def _trash_filter():
    """?batch= &kind=image|video &match=copy|similar|none → (추가 WHERE, 값)"""
    where, params = "", []
    if request.args.get("batch"):
        where += " AND t.batch = ?"
        params.append(request.args["batch"])
    kind = request.args.get("kind")
    if kind in ("image", "video"):
        where += f" AND {'' if kind == 'video' else 'NOT '}({TRASH_VIDEO_SQL})"
    match = TRASH_MATCH_SQL.get(request.args.get("match"))
    if match:
        where += f" AND {match}"
    return where, params


@bp.route("/api/photos/trash/files")
def api_photo_trash_files():
    """정리함에 있는 파일 목록 (최근에 버린 것부터). ?kind=image|video &match=copy|similar|none &batch= &before=<이전 응답의 next> &limit=
    copy 는 사진 목록에 같은 내용의 사본이 있는지, similar_id 는 비슷한 사진(없으면 null),
    similar_known=false 는 비교할 정보(pHash)가 없어 비슷한 사진이 있는지 모른다는 뜻입니다.
    민감 사진은 '민감 사진 보기'(show_sensitive=1)를 켜지 않으면 이름 없이 locked 로만 알려 줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    where, params = _trash_filter()
    limit = max(1, min(request.args.get("limit", 60, type=int), TRASH_PAGE_MAX))
    before = request.args.get("before", type=int)
    conn, cfg = _db()
    if conn is None:
        return jsonify({"items": [], "total": 0, "next": None})
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM ({TRASH_SELECT_SQL}{where})", params).fetchone()[0]
        page_where, page_params = (" AND t.id < ?", [before]) if before else ("", [])
        rows = conn.execute(f"{TRASH_SELECT_SQL}{where}{page_where} ORDER BY t.id DESC LIMIT ?",
                            [*params, *page_params, limit + 1]).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        show_sensitive = _show_sensitive()
        items = []
        for r in rows:
            locked = bool(r["sensitive"]) and not show_sensitive
            item = {"id": r["id"], "batch": r["batch"], "reason": r["reason"], "moved_at": r["moved_at"],
                    "size_bytes": r["size_bytes"], "media_type": "video" if r["is_video"] else "image", "locked": locked,
                    "copy": r["copy_path"] is not None, "similar_id": r["similar_id"],
                    "similar_known": bool(r["similar_known"]) or r["similar_id"] is not None}
            if not locked:
                item.update(name=r["rel_path"].rsplit("/", 1)[-1], rel_path=r["rel_path"], media=r["name"],
                            taken_at=r["taken_at"], width=r["width"], height=r["height"],
                            duration=r["duration"], video_codec=r["video_codec"],
                            copy_path=r["copy_path"],
                            rotation=r["rotation"], connected=_media_root(cfg, r) is not None)
            items.append(item)
        return jsonify({"items": items, "total": total, "next": rows[-1]["id"] if more else None})
    finally:
        conn.close()


def _trash_file(conn, cfg, trash_id):
    """볼 수 있는 정리함 파일 (행, 실제 경로 또는 None). 없거나 민감 사진 보기가 꺼져 있으면 (None, None).
    경로는 그 매체의 .photo_trash 안에 있을 때만 돌려줍니다."""
    r = conn.execute(f"{TRASH_SELECT_SQL} AND t.id = ?", (trash_id,)).fetchone()
    if r is None or (r["sensitive"] and not _show_sensitive()):
        return None, None
    root = _media_root(cfg, r)
    if root is None:
        return r, None
    try:
        path = pix.resolve_trash_path(cfg, root, r["trash_rel_path"])
        if path is not None:
            return r, path
    except (OSError, ValueError):
        pass
    return r, None


def _with_trash_file(trash_id, respond, cache_control=None):
    """관리자 확인 → 파일 찾기 → respond(row, path) → 캐시하지 않는 응답.
    cache_control 을 주면 그 값으로 Cache-Control 을 고정합니다 (compat 변환본처럼 no-store 가 필요한 응답)."""
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row, path = _trash_file(conn, cfg, trash_id)
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "정리함에 없는 파일입니다"}), 404
    resp = make_response(respond(row, path))
    if cache_control:
        resp.headers["Cache-Control"] = cache_control
    else:
        resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=3600"
    if resp.status_code >= 400 or resp.mimetype == "application/json":
        resp.headers["Cache-Control"] = "no-store"
    return resp


TRASH_SOURCE_MISSING = "매체가 연결되어 있지 않거나 정리함에 파일이 없습니다"


@bp.route("/api/photos/trash/<int:trash_id>/image")
def api_photo_trash_image(trash_id):
    """정리함 파일의 미리보기 (size=s|l). 이미 만들어 둔 미리보기가 있으면 매체가 꺼져 있어도 보여 줍니다."""
    size_key = request.args.get("size", "s")
    if size_key not in THUMB_SIZES:
        size_key = "s"

    def respond(row, path):
        rotation = (row["rotation"] or 0) % 360
        cache = pix.thumb_path(row["sha256"], size_key, rotation)
        try:
            if not cache.exists():
                if path is not None:
                    pix.make_thumbnail(_preview_source_for(path), cache, size_key, rotation)
                else:
                    made = _thumb_without_source(row["sha256"], size_key, rotation, cache)
                    if made is None:
                        return jsonify({"error": TRASH_SOURCE_MISSING}), 404
                    if isinstance(made, bytes):
                        return Response(made, mimetype="image/jpeg")
            return send_file(cache, mimetype="image/jpeg")
        except Exception as exc:
            return jsonify({"error": f"이미지를 열 수 없습니다: {type(exc).__name__}"}), 415
    return _with_trash_file(trash_id, respond)


@bp.route("/api/photos/trash/<int:trash_id>/file")
def api_photo_trash_file(trash_id):
    """정리함 원본. 브라우저가 재생하는 동영상·GIF 는 그대로(Range 지원), 나머지와 download=1 은 내려받기."""
    def respond(row, path):
        if path is None:
            return jsonify({"error": TRASH_SOURCE_MISSING}), 404
        inline = {**PLAYABLE_VIDEO, ".gif": "image/gif"}.get(path.suffix.lower())
        download = inline is None or request.args.get("download") == "1"
        try:
            return send_file(path, mimetype=inline or _download_mimetype(path, row), conditional=True,
                             as_attachment=download, download_name=path.name)
        except OSError:
            return jsonify({"error": "파일을 읽지 못했습니다"}), 404
    return _with_trash_file(trash_id, respond)


@bp.route("/api/photos/trash/<int:trash_id>/compat/status")
def api_photo_trash_compat_status(trash_id):
    """브라우저가 못 여는 정리함 동영상의 H.264 변환본 상태 (없으면 변환 시작)."""
    return _with_trash_file(trash_id, lambda row, path: (
        _compat_status(row["sha256"], path, row["duration"]) if row["is_video"]
        else (jsonify({"error": "not found"}), 404)))


@bp.route("/api/photos/trash/<int:trash_id>/compat")
def api_photo_trash_compat(trash_id):
    def respond(row, path):
        compat = pix.compat_path(row["sha256"])
        if not row["is_video"] or not compat.exists():
            return jsonify({"error": "변환본이 아직 없습니다"}), 404
        return send_file(compat, mimetype="video/mp4", conditional=True)
    # 206 구간 응답이 브라우저 캐시에 남아 다른 구간 요청과 섞이지 않도록 캐시하지 않습니다 (게스트 compat 과 동일)
    return _with_trash_file(trash_id, respond, cache_control="no-store")


@bp.route("/api/photos/trash/restore", methods=["POST"])
def api_photo_trash_restore():
    """body: {batch} 묶음 전체 또는 {ids: [정리함 파일 id, ...]} 고른 파일만."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    batch = str(body.get("batch") or "")
    ids = body.get("ids")
    if ids is not None and (not isinstance(ids, list) or not 0 < len(ids) <= 500
                            or not all(type(i) is int for i in ids)):
        return jsonify({"error": "ids 는 정리함 파일 id 목록(최대 500개)이어야 합니다"}), 400
    if bool(batch) == bool(ids):
        return jsonify({"error": "batch 또는 ids 중 하나가 필요합니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        res = pix.restore_trash_files(conn, cfg, ids) if ids else pix.restore_batch(conn, cfg, batch)
        _invalidate_caches()
        return jsonify({"success": True, "restored": res["restored"], "unindexed": res["unindexed"],
                        "skipped": [{"path": p, "reason": r} for p, r in res["skipped"]]})
    finally:
        conn.close()


@bp.route("/api/photos/trash/purge", methods=["GET", "POST"])
def api_photo_trash_purge():
    """휴지통 비우기 (되돌릴 수 없음).
    GET ?days=N: 버린 지 N일 지난 파일(0 = 전부)의 개수·크기와 cutoff·max_id. 아무것도 지우지 않습니다.
    POST {cutoff, max_id}: GET 에서 받은 값 그대로. 확인한 뒤에 새로 버린 파일은 지우지 않습니다.
    POST {ids}: 고른 파일만. {ids, dry_run: true} 는 지우지 않고 GET 과 같은 응답을 줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    if request.method == "GET":
        days = request.args.get("days", type=int)
        if days is None or not 0 <= days <= 3650:
            return jsonify({"error": "days 는 0~3650 이어야 합니다"}), 400
    else:
        body = _json_object()
        ids, dry_run = body.get("ids"), body.get("dry_run", False)
        cutoff, max_id = body.get("cutoff"), body.get("max_id")
        if type(dry_run) is not bool or (dry_run and ids is None):
            return jsonify({"error": "dry_run 은 ids 와 함께 true/false 로 보내야 합니다"}), 400
        if ids is not None:
            if (cutoff is not None or max_id is not None or not isinstance(ids, list)
                    or not 0 < len(ids) <= TRASH_PURGE_MAX_IDS or not all(type(i) is int for i in ids)):
                return jsonify({"error": f"ids 는 정리함 파일 id 목록(최대 {TRASH_PURGE_MAX_IDS}개)이어야 합니다"}), 400
        elif type(max_id) is not int or max_id <= 0 or not isinstance(cutoff, str) or not re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", cutoff):
            return jsonify({"error": "cutoff, max_id 가 필요합니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        if request.method == "GET":
            return jsonify(pix.trash_purge_plan(conn, cfg, days))
        if dry_run:
            return jsonify(pix.trash_purge_plan(conn, cfg, ids=ids))
        res = pix.purge_trash(conn, cfg, cutoff, max_id, ids=ids)
        _invalidate_caches()
        return jsonify({"success": True, "purged": res["purged"], "bytes": res["bytes"],
                        "disconnected": res["disconnected"], "failed": len(res["failed"])})
    finally:
        conn.close()


# ---------------------------------------------------------------- 🗑 사라진 파일 (원본 없음) 현황 · DB 정리 (관리자 전용)
# 스캔에서 파일이 보이지 않아 photo_files.missing = 1 로 남은 행(활성 정리함 photo_trash 파일은 제외)과, 남은 사본이 하나도 없어
# 고아가 된 photos 행의 현황을 보여 주고, 관리자가 확인한 뒤 DB 행만 정리합니다 (디스크의 원본 파일은 건드리지 않음).
MISSING_DEFAULT_LIMIT = 100
MISSING_MAX_LIMIT = 500
_MISSING_ORPHAN_PHOTOS_SQL = (
    "SELECT COUNT(*) FROM photos p WHERE NOT EXISTS ("
    "SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"
    " AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 1"
    f" AND {NOT_IN_ACTIVE_TRASH_SQL})")


def _missing_purge_ids(body):
    """body.file_ids 가 있으면 양수 int 목록으로 검사합니다 (없거나 비면 None → missing = 1 전체 정리)."""
    raw = body.get("file_ids")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("file_ids 는 숫자 목록이어야 합니다")
    ids = []
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, (int, str)):
            raise ValueError("file_ids 는 숫자 목록이어야 합니다")
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError("file_ids 는 숫자 목록이어야 합니다")
        if n > 0:
            ids.append(n)
    return sorted(set(ids)) or None


@bp.route("/api/photos/missing")
def api_photo_missing():
    """🗑 사라진 파일(missing = 1) 현황과 목록 (관리자 전용 — 비관리자·비로그인 403 admin_required).
    활성 정리함(photo_trash: restored_at IS NULL AND purged_at IS NULL)에 있어 되돌릴 수 있는 파일은
    정상 정리한 파일이라 목록·개수에서 제외합니다 (완전 삭제 purged_at 뒤에는 다시 사라진 파일로 보입니다).
    missing_files_count: missing = 1 이고 활성 정리함에 없는 photo_files 행 수
    orphan_photos_count: 살아 있는 파일 행(missing = 0)이 하나도 없고 사라진 파일 행(정리함 제외)이 있는 photos 행 수
    in_trash_count: 활성 정리함(photo_trash)에 있어 목록에서 제외한 missing = 1 파일 수 (🗑 휴지통에서 되돌리기 가능)
    items: 최근에 본 순(단독 원본 먼저), limit 기본 100 · 최대 500, offset 으로 더 보기"""
    denied = _require_admin()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit", MISSING_DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = MISSING_DEFAULT_LIMIT
    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(limit, MISSING_MAX_LIMIT))
    offset = max(0, offset)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        missing_files_count = conn.execute(
            f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL}").fetchone()[0]
        orphan_photos_count = conn.execute(_MISSING_ORPHAN_PHOTOS_SQL).fetchone()[0]
        # 활성 정리함(photo_trash)에 있어 사라진 파일 목록에서 제외한 파일 수 (되돌릴 수 있음 — 🗑 휴지통)
        in_trash_count = conn.execute(
            f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {IN_ACTIVE_TRASH_SQL}").fetchone()[0]
        rows = conn.execute(
            f"""SELECT f.id AS file_id, f.photo_id, f.rel_path, f.media_id, m.name AS media,
                      f.last_seen_at,
                      COALESCE(f.size_bytes, p.size_bytes) AS size_bytes,
                      p.taken_at AS taken_at, p.format AS format,
                      COALESCE(p.media_type, 'image') AS media_type,
                      NOT EXISTS (SELECT 1 FROM photo_files fl WHERE fl.photo_id = f.photo_id
                                  AND fl.missing = 0) AS orphan,
                      {IN_ACTIVE_TRASH_SQL} AS in_trash
               FROM photo_files f LEFT JOIN media m ON m.id = f.media_id
               LEFT JOIN photos p ON p.id = f.photo_id
               WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL}
               ORDER BY orphan DESC, COALESCE(f.last_seen_at, '') DESC, f.id DESC
               LIMIT ? OFFSET ?""", (limit, offset)).fetchall()
        items = [{"file_id": r["file_id"], "photo_id": r["photo_id"], "rel_path": r["rel_path"],
                  "media_id": r["media_id"], "media": r["media"] or "",
                  "last_seen_at": r["last_seen_at"], "orphan": bool(r["orphan"]),
                  "in_trash": bool(r["in_trash"]),
                  "size_bytes": r["size_bytes"], "taken_at": r["taken_at"],
                  "format": r["format"], "media_type": r["media_type"] or "image"} for r in rows]
        return jsonify({"ok": True, "success": True, "missing_files_count": missing_files_count,
                        "orphan_photos_count": orphan_photos_count, "in_trash_count": in_trash_count,
                        "items": items, "limit": limit, "offset": offset})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/missing/purge", methods=["POST"])
def api_photo_missing_purge():
    """🗑 사라진 파일(missing = 1) DB 정리 (관리자 전용).
    body(선택): {file_ids?: [int], verify?: bool} — file_ids 가 없거나 비면 활성 정리함(photo_trash)에 없는
    missing = 1 인 모든 행을 정리합니다.
    missing = 0 인 살아 있는 파일 행과 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일 행은 절대 지우지 않습니다
    (건너뛴 정리함 파일 수는 skipped_in_trash 로 돌려줍니다).
    verify=true 이거나 file_ids 가 주어지면 서버 안전 가드를 먼저 통과해야 합니다:
      · 매체 연결을 새로 확인(_media_connected_map fresh) — 하나라도 끊겨 있으면 아무것도 삭제하지 않고
        409 media_unmounted
      · 각 대상 파일에 _media_root + _file_absent_on_disk stat 재확인 — 파일이 아직 있으면 409 file_present,
        매체 밖 경로·설정 밖 매체·권한/I/O 오류·루트 없음은 409 verify_failed
      · 디스크에 정말 없는(absent) 대상만 DB 행을 정리합니다.
    남은 파일 행이 하나도 없어진 사진(photos)은 딸린 정보(photo_ai·photo_flags·photo_tags·photo_links·
    photo_similar_pairs·photo_faces)까지 한 트랜잭션에서 함께 정리합니다 (디스크 원본은 건드리지 않음)."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    try:
        file_ids = _missing_purge_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    verify_raw = body.get("verify")
    verify = (verify_raw is True or verify_raw == 1
              or (isinstance(verify_raw, str) and verify_raw.strip().lower() in ("1", "true", "yes")))
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        # 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일은 정리 대상에서 뺍니다 (복원하면 photo_files 행이
        # missing = 0 으로 되살아나야 하므로 행을 지우지 않음). 완전 삭제(purged_at)된 뒤에는 다시 대상입니다.
        if file_ids is None:
            target_ids = [r[0] for r in conn.execute(
                f"SELECT f.id FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL} ORDER BY f.id")]
            skipped_in_trash = conn.execute(
                f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {IN_ACTIVE_TRASH_SQL}").fetchone()[0]
        else:
            target_ids, skipped_in_trash = [], 0
            for chunk in _chunks(file_ids):
                marks = ",".join("?" * len(chunk))
                target_ids += [r[0] for r in conn.execute(
                    f"SELECT f.id FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL} AND f.id IN ({marks})",
                    chunk)]
                skipped_in_trash += conn.execute(
                    f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {IN_ACTIVE_TRASH_SQL} AND f.id IN ({marks})",
                    chunk).fetchone()[0]
        # 서버 안전 가드 — verify=true 이거나 file_ids 를 지정해 정리할 때, 매체 연결과 디스크 부재를 fresh 확인합니다
        guarded = bool(target_ids) and (verify or file_ids is not None)
        if guarded:
            rows = []
            for chunk in _chunks(target_ids):
                rows += conn.execute(
                    f"""SELECT f.id, f.rel_path, f.media_id, m.name AS media
                        FROM photo_files f LEFT JOIN media m ON m.id = f.media_id
                        WHERE f.id IN ({','.join('?' * len(chunk))})""", chunk).fetchall()
            media_names = sorted({r["media"] for r in rows if r["media"]})
            media_ok = _media_connected_map(cfg, media_names, fresh=True) if cfg is not None else {}
            unmounted_ids = [r["id"] for r in rows if not media_ok.get(r["media"], True)]
            if unmounted_ids:
                return jsonify({"error": "매체가 연결되어 있지 않아 DB에서 삭제하지 않았습니다. 매체를 다시 연결한 뒤 다시 시도해 주세요.",
                                "code": "media_unmounted", "unmounted_file_ids": unmounted_ids}), 409
            cfg_map = _media_config_map(cfg) if cfg is not None else {}
            present_ids, unverified_ids = [], []
            for r in rows:
                name = r["media"]
                if not name or name not in cfg_map:
                    unverified_ids.append(r["id"])
                    continue
                root = _media_root(cfg, {"name": name})   # 바로 위 fresh 확인이 채운 캐시를 씁니다
                if root is None:
                    unverified_ids.append(r["id"])
                    continue
                state = _file_absent_on_disk(root, r["rel_path"])
                if state == "present":
                    present_ids.append(r["id"])
                elif state != "absent":
                    unverified_ids.append(r["id"])
            if present_ids:
                return jsonify({"error": "원본 파일이 아직 존재해 DB에서 삭제하지 않았습니다. 일반 삭제를 이용해 주세요.",
                                "code": "file_present", "present_file_ids": present_ids}), 409
            if unverified_ids:
                return jsonify({"error": "파일이 정말 없는지 확인하지 못해 DB에서 삭제하지 않았습니다 (권한·경로·매체 설정 확인 필요).",
                                "code": "verify_failed", "unverified_file_ids": unverified_ids}), 409
        # 정리 대상 파일이 속한 사진(중 이번 정리로 사진 자체가 사라질 수 있는 것)을 미리 모읍니다
        candidate_pids = set()
        for chunk in _chunks(target_ids):
            candidate_pids.update(r[0] for r in conn.execute(
                f"SELECT DISTINCT photo_id FROM photo_files WHERE missing = 1 AND photo_id IS NOT NULL AND id IN ({','.join('?' * len(chunk))})",
                chunk))
        res = (pix.purge_missing_photo_files(conn, target_ids) if target_ids
               else {"deleted_files": 0, "deleted_photos": 0, "deleted_extras": 0})
        if conn.in_transaction:
            conn.commit()
        remaining_missing = conn.execute(
            f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL}").fetchone()[0]
        remaining_orphan = conn.execute(_MISSING_ORPHAN_PHOTOS_SQL).fetchone()[0]
        candidate_list = sorted(p for p in candidate_pids if p is not None)
        alive_pids = set()
        for chunk in _chunks(candidate_list):
            alive_pids.update(r[0] for r in conn.execute(
                f"SELECT id FROM photos WHERE id IN ({','.join('?' * len(chunk))})", chunk))
        deleted_photo_ids = [p for p in candidate_list if p not in alive_pids]
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if _is_db_locked(exc):
            return _db_busy_response(exc)
        return jsonify({"error": f"사진 DB 정리에 실패했습니다 ({exc})", "code": "db_error"}), 503
    finally:
        conn.close()
    _invalidate_caches()
    return jsonify({"ok": True, "success": True, "deleted_files": res["deleted_files"],
                    "deleted_photos": res["deleted_photos"], "deleted_extras": res["deleted_extras"],
                    "deleted_photo_ids": deleted_photo_ids, "skipped_in_trash": skipped_in_trash,
                    "verified_absent": bool(guarded),
                    "remaining_missing_files": remaining_missing,
                    "remaining_orphan_photos": remaining_orphan})


ABSENT_PURGE_MAX = 500


def _absent_purge_file_ids(body):
    """body.file_ids — 필수, 양수 int 목록 (검증 실패 ValueError)."""
    raw = body.get("file_ids")
    if raw is None:
        raise ValueError("file_ids 가 필요합니다")
    if not isinstance(raw, list):
        raise ValueError("file_ids 는 숫자 목록이어야 합니다")
    ids = []
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, (int, str)):
            raise ValueError("file_ids 는 숫자 목록이어야 합니다")
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError("file_ids 는 숫자 목록이어야 합니다")
        if n > 0:
            ids.append(n)
    ids = sorted(set(ids))
    if not ids:
        raise ValueError("file_ids 가 비어 있습니다")
    if len(ids) > ABSENT_PURGE_MAX:
        raise ValueError(f"한 번에 {ABSENT_PURGE_MAX}개까지 정리할 수 있습니다")
    return ids


def _file_absent_on_disk(root, rel_path):
    """매체 루트 안의 경로가 실제로 파일이 아닌지 stat 으로 확인합니다.
    반환: 'absent' | 'present' | 'error' | 'outside'.
    FileNotFoundError(또는 중간 폴더 없음)만 'absent' 이고, 권한 오류·I/O 오류 같은 OSError 는
    절대 absent 로 보지 않습니다 (DB 삭제 안전 원칙). Path.is_file() 은 OSError 를 False 로 삼키므로 쓰지 않습니다."""
    try:
        p = (root / rel_path).resolve()
    except (OSError, ValueError):
        return "error"
    if root not in p.parents:
        return "outside"
    try:
        st = p.stat()
    except FileNotFoundError:
        return "absent"
    except NotADirectoryError:
        return "absent"
    except OSError:
        return "error"
    return "present" if stat.S_ISREG(st.st_mode) else "absent"


@bp.route("/api/photos/absent/purge", methods=["POST"])
def api_photo_absent_purge():
    """🗑 원본 파일이 이미 없는 사진의 DB 기록 정리 (관리자 전용 · 안전 검증).

    body: {file_ids: [int]} — 매체는 연결돼 있는데 디스크에 파일이 없는 행(file_not_found)이나
    이미 missing = 1 로 표시된 행(missing_in_db)만 정리합니다.

    안전 원칙:
      · 매체 연결을 새로 확인(_media_connected_map fresh)하고, 연결 해제(media_unmounted)된 매체의 파일 id 가
        하나라도 들어오면 아무것도 바꾸지 않고 409 media_unmounted 로 거부합니다 (외장 매체가 뽑힌 상태의 사고 방지).
      · missing = 0 인 행은 지금 이 순간 stat 으로 파일이 정말 없음(FileNotFoundError)을 확인한 것만
        missing = 1 로 표시한 뒤 purge_missing_photo_files 로 정리합니다.
        파일이 아직 있으면(file_present), 설정 밖 매체·매체 밖 경로·권한/I/O 오류면(verify_failed)
        아무것도 지우지 않고 409 로 거부합니다.
      · 다른 살아 있는 사본이 남아 있는 사진은 photos 행을 지우지 않고 사라진 파일 행만 정리합니다.
      · 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일 행(missing = 1)은 건너뜁니다 (skipped_in_trash).
      · 디스크의 원본 파일은 건드리지 않습니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다"}), 400
    try:
        file_ids = _absent_purge_file_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        rows = []
        for chunk in _chunks(file_ids):
            rows += conn.execute(
                f"""SELECT f.id, f.photo_id, f.rel_path, f.missing, f.media_id, m.name AS media,
                           {IN_ACTIVE_TRASH_SQL} AS in_trash
                    FROM photo_files f LEFT JOIN media m ON m.id = f.media_id
                    WHERE f.id IN ({','.join('?' * len(chunk))})""", chunk).fetchall()
        media_names = sorted({r["media"] for r in rows if r["media"]})
        media_ok = _media_connected_map(cfg, media_names, fresh=True) if cfg is not None else {}
        unmounted_ids = [r["id"] for r in rows if not media_ok.get(r["media"], True)]
        if unmounted_ids:
            return jsonify({"error": "매체가 연결되어 있지 않아 DB에서 삭제하지 않았습니다. 매체를 다시 연결한 뒤 다시 시도해 주세요.",
                            "code": "media_unmounted", "unmounted_file_ids": unmounted_ids}), 409
        cfg_map = _media_config_map(cfg) if cfg is not None else {}
        target_ids, present_ids, unverified_ids = [], [], []
        skipped_in_trash = [r["id"] for r in rows if r["missing"] and r["in_trash"]]
        for r in rows:
            if r["missing"]:
                if r["in_trash"]:
                    continue   # 활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일 — DB 행을 지우지 않음
                target_ids.append(r["id"])
                continue
            name = r["media"]
            if not name or name not in cfg_map:
                unverified_ids.append(r["id"])
                continue
            root = _media_root(cfg, {"name": name})   # 바로 위 fresh 확인이 채운 캐시를 씁니다
            if root is None:
                unverified_ids.append(r["id"])
                continue
            state = _file_absent_on_disk(root, r["rel_path"])
            if state == "absent":
                target_ids.append(r["id"])
            elif state == "present":
                present_ids.append(r["id"])
            else:
                unverified_ids.append(r["id"])
        if present_ids:
            return jsonify({"error": "원본 파일이 아직 존재해 DB에서 삭제하지 않았습니다. 일반 삭제를 이용해 주세요.",
                            "code": "file_present", "present_file_ids": present_ids}), 409
        if unverified_ids:
            return jsonify({"error": "파일이 정말 없는지 확인하지 못해 DB에서 삭제하지 않았습니다 (권한·경로·매체 설정 확인 필요).",
                            "code": "verify_failed", "unverified_file_ids": unverified_ids}), 409
        if not target_ids:
            return jsonify({"ok": True, "success": True, "deleted_files": 0, "deleted_photos": 0,
                            "deleted_extras": 0, "deleted_photo_ids": [], "purged_file_ids": [],
                            "skipped_in_trash": skipped_in_trash,
                            "remaining_missing_files": conn.execute(
                                f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL}").fetchone()[0],
                            "remaining_orphan_photos": conn.execute(_MISSING_ORPHAN_PHOTOS_SQL).fetchone()[0]})
        candidate_pids = sorted({int(r["photo_id"]) for r in rows if r["photo_id"] is not None})
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def mark_missing():
            for chunk in _chunks(target_ids):
                conn.execute(
                    f"UPDATE photo_files SET missing = 1, last_seen_at = ? WHERE missing = 0 AND id IN ({','.join('?' * len(chunk))})",
                    [now] + list(chunk))
            conn.commit()

        with_db_retry(conn, mark_missing, immediate=True)
        res = pix.purge_missing_photo_files(conn, target_ids)
        if conn.in_transaction:
            conn.commit()
        remaining_missing = conn.execute(
            f"SELECT COUNT(*) FROM photo_files f WHERE f.missing = 1 AND {NOT_IN_ACTIVE_TRASH_SQL}").fetchone()[0]
        remaining_orphan = conn.execute(_MISSING_ORPHAN_PHOTOS_SQL).fetchone()[0]
        alive_pids = set()
        for chunk in _chunks(candidate_pids):
            alive_pids.update(r[0] for r in conn.execute(
                f"SELECT id FROM photos WHERE id IN ({','.join('?' * len(chunk))})", chunk))
        deleted_photo_ids = [p for p in candidate_pids if p not in alive_pids]
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if _is_db_locked(exc):
            return _db_busy_response(exc)
        return jsonify({"error": f"사진 DB 정리에 실패했습니다 ({exc})", "code": "db_error"}), 503
    finally:
        conn.close()
    _invalidate_caches()
    return jsonify({"ok": True, "success": True, "deleted_files": res["deleted_files"],
                    "deleted_photos": res["deleted_photos"], "deleted_extras": res["deleted_extras"],
                    "deleted_photo_ids": deleted_photo_ids, "skipped_in_trash": skipped_in_trash,
                    "purged_file_ids": target_ids, "verified_absent": True,
                    "remaining_missing_files": remaining_missing,
                    "remaining_orphan_photos": remaining_orphan})


def _rotate_norm_rect(rect, degrees):
    """정규화 사각형(x,y,w,h)을 시계 방향 degrees(90·180·270)만큼 돌린 좌표."""
    x, y, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    deg = degrees % 360
    if deg == 90:
        nx, ny, nw, nh = 1.0 - (y + h), x, h, w
    elif deg == 180:
        nx, ny, nw, nh = 1.0 - x - w, 1.0 - y - h, w, h
    elif deg == 270:
        nx, ny, nw, nh = y, 1.0 - (x + w), h, w
    else:
        nx, ny, nw, nh = x, y, w, h
    nx = round(min(max(nx, 0.0), max(0.0, 1.0 - nw)), 6)
    ny = round(min(max(ny, 0.0), max(0.0, 1.0 - nh)), 6)
    return {"x": nx, "y": ny, "w": round(nw, 6), "h": round(nh, 6)}


@bp.route("/api/photos/<int:photo_id>/rotate", methods=["POST"])
def api_photo_rotate(photo_id):
    """보기 회전 (관리자). body: {degrees: 90 | -90 | 180}. 원본 파일은 바꾸지 않고 사진 내용(sha256)에 저장하므로
    다른 매체의 같은 사진에도 적용됩니다. 크롭·강조 좌표도 표시 이미지 기준이라 함께 돌려 줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        degrees = int((_json_object()).get("degrees", 90))
    except (TypeError, ValueError):
        degrees = 90
    if degrees not in (90, -90, 180):
        return jsonify({"error": "degrees 는 90, -90, 180 중 하나"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)   # 관리자는 민감 사진도 회전 (show_sensitive=1 없이)
        if row is None:
            return jsonify({"error": "not found"}), 404
        rotation = ((row["rotation"] or 0) + degrees) % 360
        label = "오른쪽 90°" if degrees == 90 else ("왼쪽 90°" if degrees == -90 else "180°")
        detail = f"{label} 회전 ({row['rotation'] or 0}° → {rotation}°)"
        # ✂️🔲 비파괴 크롭·강조 좌표도 표시 이미지 기준이므로 사진과 같은 방향으로 함께 돌립니다
        crop = pix.parse_crop(row["crop_json"])
        new_crop = _rotate_norm_rect(crop, degrees) if crop else None
        crop_json = (json.dumps(new_crop, separators=(",", ":")) if new_crop else None)
        boxes = pix.parse_highlights(row["highlights_json"])
        new_boxes = [dict(b, **_rotate_norm_rect(b, degrees)) for b in boxes] if boxes else []
        highlights_json = (json.dumps(new_boxes, separators=(",", ":"), ensure_ascii=False) if new_boxes else None)
        edit_turned = bool(crop or boxes)

        def write_rotation():
            conn.execute(
                """INSERT INTO photo_flags (sha256, rotation, crop_json, highlights_json, updated_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET rotation = excluded.rotation, crop_json = excluded.crop_json,
                       highlights_json = excluded.highlights_json, updated_at = excluded.updated_at""",
                (row["sha256"], rotation, crop_json, highlights_json,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")))
            # 얼굴 박스(photo_faces.bbox)는 검출 당시 보이던 방향 기준이므로 사진과 같은 방향으로 함께 돌립니다
            rotated_faces = pf.rotate_face_boxes(conn, row["sha256"], degrees)
            note = detail + (f" · 얼굴 박스 {rotated_faces}개 함께 회전" if rotated_faces else "")
            if edit_turned:
                note += " · 크롭·강조 함께 회전"
            pix.record_photo_history(conn, photo_id, "rotated", actor="관리자", detail=note)
            conn.commit()

        with_db_retry(conn, write_rotation, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "rotation": rotation, "crop": new_crop if crop else None,
                        "highlights": new_boxes if boxes else [],
                        "edit_sig": pix.edit_signature(crop_json, highlights_json)})
    finally:
        conn.close()


# ---------------------------------------------------------------- ✂️ 비파괴 크롭 · 🔲 강조 박스 (관리자)
# 원본 파일과 sha256 은 절대 수정하지 않고 photo_flags 에 정규화 좌표(0~1)만 저장합니다.
# rotation 과 같은 철학이라 언제든 해제(원복)할 수 있고, 같은 사진(sha256)의 다른 매체 사본에도 그대로 적용됩니다.

def _validate_crop_coords(data, *, min_size):
    """{x,y,w,h} 정규화 좌표 검사·클램핑. 잘못된 값이면 (None, 오류 메시지)."""
    if not isinstance(data, dict):
        return None, "좌표를 {x,y,w,h} 객체로 보내 주세요"
    vals = {}
    for key in ("x", "y", "w", "h"):
        if key not in data:
            return None, f"{key} 값이 필요합니다"
        v = data[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None, f"{key} 는 숫자여야 합니다"
        v = float(v)
        if not math.isfinite(v):
            return None, f"{key} 는 유한한 숫자여야 합니다"
        vals[key] = v
    if vals["w"] <= 0 or vals["h"] <= 0:
        return None, "w, h 는 0보다 커야 합니다"
    w = min(max(vals["w"], min_size), 1.0)
    h = min(max(vals["h"], min_size), 1.0)
    x = min(max(vals["x"], 0.0), 1.0 - w)
    y = min(max(vals["y"], 0.0), 1.0 - h)
    out = {"x": round(x, 6), "y": round(y, 6), "w": round(w, 6), "h": round(h, 6)}
    if out["x"] + out["w"] > 1.0:
        out["w"] = round(1.0 - out["x"], 6)
    if out["y"] + out["h"] > 1.0:
        out["h"] = round(1.0 - out["y"], 6)
    return out, None


def _validate_highlight_boxes(items):
    """강조 박스 목록 검사·정리. 최대 20개, 색상 #rrggbb, 라벨 80자까지."""
    if not isinstance(items, list):
        return None, "boxes 는 목록이어야 합니다"
    if len(items) > pix.EDIT_MAX_HIGHLIGHTS:
        return None, f"강조 박스는 최대 {pix.EDIT_MAX_HIGHLIGHTS}개까지 저장할 수 있습니다"
    out = []
    for i, item in enumerate(items):
        box, err = _validate_crop_coords(item, min_size=pix.EDIT_MIN_HIGHLIGHT)
        if err:
            return None, f"{i + 1}번째 강조 박스: {err}"
        color = item.get("color")
        if color in (None, ""):
            color = pix.EDIT_COLORS[0]
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color.strip()):
            return None, f"{i + 1}번째 강조 박스: color 는 #rrggbb 형식이어야 합니다"
        color = color.strip().lower()
        label = item.get("label")
        if label is None:
            label = ""
        if not isinstance(label, str):
            return None, f"{i + 1}번째 강조 박스: label 은 문자열이어야 합니다"
        label = label.strip()[:pix.EDIT_LABEL_MAX]
        bid = item.get("id")
        if bid is None or bid == "":
            bid = f"hl-{uuid.uuid4().hex[:10]}"
        if not isinstance(bid, str):
            return None, f"{i + 1}번째 강조 박스: id 는 문자열이어야 합니다"
        bid = bid.strip()[:64] or f"hl-{uuid.uuid4().hex[:10]}"
        out.append({**box, "id": bid, "color": color, "label": label})
    return out, None


@bp.route("/api/photos/<int:photo_id>/crop", methods=["POST"])
def api_photo_crop(photo_id):
    """✂️ 비파괴 크롭 저장/해제 (관리자).
    body: {x,y,w,h} (0~1 정규화, 회전 적용 후 전체 이미지 기준) | {reset:true} | {"crop": null} | JSON null.
    원본 파일·sha256 은 바꾸지 않고 photo_flags.crop_json 만 저장하며 photo_history 에 'cropped' 를 남깁니다."""
    denied = _require_admin()
    if denied:
        return denied
    raw_text = (request.get_data(as_text=True) or "").strip()
    body = request.get_json(silent=True)
    reset = False
    crop = None
    if raw_text == "null":
        reset = True
    elif isinstance(body, dict):
        if body.get("reset") is True or ("crop" in body and body.get("crop") is None):
            reset = True
        elif body.get("crop") is None and not any(k in body for k in ("x", "y", "w", "h")):
            return jsonify({"error": "crop 좌표 {x,y,w,h} 또는 {reset:true} 가 필요합니다"}), 400
        else:
            src = body.get("crop") if isinstance(body.get("crop"), dict) else body
            crop, err = _validate_crop_coords(src, min_size=pix.EDIT_MIN_CROP)
            if err:
                return jsonify({"error": err}), 400
    else:
        return jsonify({"error": "요청 본문은 JSON 객체 또는 null 이어야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        crop_json = None if reset else json.dumps(crop, separators=(",", ":"), ensure_ascii=False)
        if reset:
            detail = "크롭 해제"
        else:
            detail = (f"크롭 적용 (x {crop['x']:.2f}, y {crop['y']:.2f}, "
                      f"w {crop['w']:.2f}, h {crop['h']:.2f})")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def write_crop():
            conn.execute(
                """INSERT INTO photo_flags (sha256, crop_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET crop_json = excluded.crop_json, updated_at = excluded.updated_at""",
                (row["sha256"], crop_json, now))
            pix.record_photo_history(conn, photo_id, "cropped", actor=_current_actor(), detail=detail)
            conn.commit()

        with_db_retry(conn, write_crop, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "crop": None if reset else crop,
                        "edit_sig": pix.edit_signature(crop_json, row["highlights_json"])})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/highlights", methods=["POST"])
def api_photo_highlights(photo_id):
    """🔲 비파괴 강조 박스 전체 교체 저장 (관리자). body: {boxes: [...]} — 빈 배열이면 모두 해제.
    좌표는 크롭까지 적용한 '지금 보이는' 이미지 기준 0~1 정규화 값. photo_history 에 'highlighted' 를 남깁니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "boxes" not in body:
        return jsonify({"error": "boxes 목록이 필요합니다"}), 400
    boxes, err = _validate_highlight_boxes(body.get("boxes") if body.get("boxes") is not None else [])
    if err:
        return jsonify({"error": err}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        highlights_json = json.dumps(boxes, separators=(",", ":"), ensure_ascii=False) if boxes else None
        detail = f"강조 박스 {len(boxes)}개 저장" if boxes else "강조 박스 모두 해제"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def write_highlights():
            conn.execute(
                """INSERT INTO photo_flags (sha256, highlights_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET highlights_json = excluded.highlights_json, updated_at = excluded.updated_at""",
                (row["sha256"], highlights_json, now))
            pix.record_photo_history(conn, photo_id, "highlighted", actor=_current_actor(), detail=detail)
            conn.commit()

        with_db_retry(conn, write_highlights, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "highlights": boxes,
                        "edit_sig": pix.edit_signature(row["crop_json"], highlights_json)})
    finally:
        conn.close()


# ---------------------------------------------------------------- 수동 스캔 (관리자)
# 매일 04:30 자동 스캔(myagent-photoscan.timer)과 같은 systemd 서비스를 실행합니다.
# systemd 가 없으면(Windows 등) 별도 프로세스로 실행합니다. 두 스캔이 겹치면 photo_index.py 잠금으로 나중 것은 건너뜁니다.

def _start_scan():
    try:
        r = subprocess.run(["systemctl", "--user", "start", "--no-block", "myagent-photoscan.service"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return "systemd"
    except (OSError, subprocess.SubprocessError):
        pass
    pix.SCAN_LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(pix.SCAN_LOG, "a")
    subprocess.Popen([sys.executable, "-u", str(Path(pix.__file__).resolve()), "scan"], cwd=str(PROJECT_ROOT),
                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    log.close()
    return "process"


def _scan_log_tail(n=6):
    try:
        with open(pix.SCAN_LOG, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [l for l in lines if l.startswith("[")][-n:]


@bp.route("/api/photos/scan", methods=["POST"])
def api_photo_scan():
    denied = _require_admin()
    if denied:
        return denied
    if pix.scan_running():
        return jsonify({"success": True, "already_running": True})
    try:
        how = _start_scan()
    except Exception as exc:
        return jsonify({"error": f"스캔을 시작하지 못했습니다: {exc}"}), 500
    return jsonify({"success": True, "started": how})


@bp.route("/api/photos/scan/status")
def api_photo_scan_status():
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    last = None
    if conn is not None:
        try:
            last = conn.execute("SELECT MAX(last_scan_finished_at) FROM media").fetchone()[0]
        finally:
            conn.close()
    job = pix.scan_job()
    return jsonify({"running": job is not None, "job": job and job["job"], "since": job and job["since"],
                    "last_scan": last, "log": _scan_log_tail(), "transcode": pix.transcode_job(),
                    "ai_running": pix._lock_holder(photo_ai.AI_LOCK) is not None})


# ---------------------------------------------------------------- 파일 이름 시각 → EXIF 촬영일
# 파일 이름이 YYYY-MM-DD-HH-MM-SS 인데 촬영일(EXIF)이 없는 사진의 *원본 파일*에 그 시각을 써 넣습니다.
# 픽셀은 다시 압축하지 않지만 매체의 파일 자체를 고치는 작업이라 관리자만, 확인을 받고 실행합니다.
EXIF_FILL_LOG = PROJECT_ROOT / "logs" / "photo_exif_fill.log"


def _exif_fill_log_tail(n=6):
    try:
        with open(EXIF_FILL_LOG, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [l for l in lines if l.startswith("[")][-n:]


@bp.route("/api/photos/fill-exif-dates", methods=["POST"])
def api_photo_fill_exif_dates():
    """파일 이름의 시각을 원본 파일 EXIF(DateTimeOriginal)로 채우는 작업을 백그라운드로 시작 (관리자)."""
    denied = _require_admin()
    if denied:
        return denied
    if pix.scan_running():
        return jsonify({"success": True, "already_running": True})
    try:
        how = pix.run_background("myagent-photo-exif", EXIF_FILL_LOG,
                                 [sys.executable, "-u", str(Path(pix.__file__).resolve()), "fill-exif-dates"])
    except Exception as exc:
        return jsonify({"error": f"EXIF 촬영일 채우기를 시작하지 못했습니다: {exc}"}), 500
    return jsonify({"success": True, "started": how})


@bp.route("/api/photos/fill-exif-dates/status")
def api_photo_fill_exif_status():
    denied = _require_admin()
    if denied:
        return denied
    job = pix.scan_job()
    return jsonify({"running": job is not None, "job": job and job["job"], "since": job and job["since"],
                    "log": _exif_fill_log_tail()})


# ---------------------------------------------------------------- 자동 처리 히스토리 (관리자)
# 스캔·AI 분석이 사람 손 없이 처리한 일 (EXIF 촬영일 채우기, 오래된 사진 숨김 지정, 사진이 없어져 DB에서 지운 파일,
# AI 가 붙이거나 푼 민감 표시)을 photo_auto_log 에서 읽어 옵니다. tools/photo_index.py 와 tools/photo_ai.py 가 적습니다.
AUTO_LOG_LABELS = {"exif_fill": "📅 EXIF 날짜", "auto_unmark_sensitive": "🔓 민감 해제",
                   "auto_mark_sensitive": "🔒 AI 민감 지정", "old_mark_hidden": "🙈 오래된 사진 숨김 지정",
                   "old_mark_sensitive": "🔒 (예전) 오래된 사진 민감 지정",
                   "same_copy_found": "🟰 그림 같은 사본", "missing_delete": "🗑 누락 삭제", "restore_sensitive": "🔒 자동 해제 복구",
                   "auto_dedupe_done": "♻️ 자동 중복 정리", "auto_dedupe_conflict": "♻️ 자동 정리 보류(확인 필요)",
                   "manual_approve_unmark_sensitive": "🔓 승인 민감 해제",
                   "auto_hide_folder_rule": "🙈 폴더 규칙 숨김",
                   "auto_low_priority_folder_rule": "⬇ 폴더 규칙 우선순위 낮춤",
                   "auto_tag_folder_rule": "🏷 폴더 규칙 태그만",
                   # 예전 일회성 작업의 기록 이름 — 지금은 기능이 없어졌지만 예전 기록을 읽으려고 남겨 둡니다
                   "sensitive_to_hidden": "🙈 민감→숨김 일괄 전환"}


@bp.route("/api/photos/auto-log")
def api_photo_auto_log():
    """자동 처리 히스토리 최근 기록 (관리자). ?action=exif_fill&limit=100
    민감 사진 경로도 관리자에게는 그대로 보여 줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        limit = 100
    limit = max(1, min(limit, 500))
    action = (request.args.get("action") or "").strip()
    conn, _ = _db()
    if conn is None:
        return jsonify({"available": False, "entries": [], "counts": []})
    try:
        where, params = ("WHERE action = ?", [action]) if action else ("", [])
        rows = conn.execute(
            f"""SELECT id, created_at, action, photo_id, sha256, target, detail FROM photo_auto_log
                {where} ORDER BY id DESC LIMIT ?""", (*params, limit)).fetchall()
        counts = conn.execute("SELECT action, COUNT(*) AS count FROM photo_auto_log GROUP BY action ORDER BY count DESC").fetchall()
        entries = [dict(r) for r in rows]
        # 지금은 쓰지 않는 예전 기록 이름도 화면에서 알아볼 수 있게 이름만 붙여 줍니다
        for e in entries:
            e["label"] = AUTO_LOG_LABELS.get(e["action"], e["action"])
        return jsonify({"available": True, "entries": entries,
                        "counts": [dict(r) for r in counts],
                        "total": sum(r["count"] for r in counts),
                        "labels": AUTO_LOG_LABELS})
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):     # 예전 DB (아직 스캔을 한 번도 안 돌림)
            return jsonify({"available": False, "entries": [], "counts": [], "labels": AUTO_LOG_LABELS})
        return _db_busy_response(exc)
    finally:
        conn.close()


# ---------------------------------------------------------------- 좋아요(👍)·비추천(👎) · 폴더별 보기 · 중복 폴더

def _parse_vote(raw):
    """vote 값 검사: 1=👍, -1=👎, 0=해제."""
    try:
        vote = int(raw)
    except (TypeError, ValueError):
        raise ValueError("vote 는 1(👍) · -1(👎) · 0(해제) 중 하나여야 합니다")
    if vote not in (1, -1, 0) or isinstance(raw, bool):
        raise ValueError("vote 는 1(👍) · -1(👎) · 0(해제) 중 하나여야 합니다")
    return vote


def _vote_bits(vote):
    """vote → (liked, disliked). 👍면 liked=1·disliked=0, 👎면 liked=0·disliked=1, 해제면 둘 다 0 (서로 배타적)."""
    if vote == 1:
        return 1, 0
    if vote == -1:
        return 0, 1
    return 0, 0


@bp.route("/api/photos/<int:photo_id>/vote", methods=["POST"])
def api_photo_vote(photo_id):
    """👍/👎 투표 (관리자). body: {vote: 1 | -1 | 0} — 1=👍, -1=👎, 0=해제.
    👍를 누르면 disliked=0, 👎를 누르면 liked=0 (서로 배타적). 사진 내용(sha256) 기준이라 사본 모두에 적용."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        vote = _parse_vote((_json_object()).get("vote"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    liked, disliked = _vote_bits(vote)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        def write_vote():
            conn.execute(
                """INSERT INTO photo_flags (sha256, liked, disliked, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET liked = excluded.liked, disliked = excluded.disliked,
                                                      updated_at = excluded.updated_at""",
                (row["sha256"], liked, disliked, datetime.now(timezone.utc).isoformat(timespec="seconds")))
            conn.commit()

        with_db_retry(conn, write_vote, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "vote": vote, "liked": bool(liked), "disliked": bool(disliked)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/like", methods=["POST"])
def api_photo_like(photo_id):
    """좋아요 표시/해제 (관리자). body: {liked: true|false}. 사진 내용(sha256) 기준이라 사본 모두에 적용.
    좋아요를 누르면 비추천은 풀고(disliked=0), 좋아요를 해제하면 비추천은 그대로 둡니다 (예전 호출 호환)."""
    denied = _require_admin()
    if denied:
        return denied
    liked = 1 if (_json_object()).get("liked", True) else 0
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        disliked = 0 if liked else (1 if row["disliked"] else 0)

        def write_like():
            if liked:
                conn.execute(
                    """INSERT INTO photo_flags (sha256, liked, disliked, updated_at) VALUES (?, 1, 0, ?)
                       ON CONFLICT(sha256) DO UPDATE SET liked = 1, disliked = 0, updated_at = excluded.updated_at""",
                    (row["sha256"], ts))
            else:
                conn.execute(
                    """INSERT INTO photo_flags (sha256, liked, updated_at) VALUES (?, 0, ?)
                       ON CONFLICT(sha256) DO UPDATE SET liked = 0, updated_at = excluded.updated_at""",
                    (row["sha256"], ts))
            conn.commit()

        with_db_retry(conn, write_like, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "liked": bool(liked), "disliked": bool(disliked),
                        "vote": 1 if liked else (-1 if disliked else 0)})
    finally:
        conn.close()


# ---------------------------------------------------------------- 설명 · 태그 · 관련 링크 (사람이 입력)

NOTE_MAX = 2000
TAG_MAX, TAGS_MAX = 40, 30
LINKS_MAX, URL_MAX, LINK_TITLE_MAX = 20, 2000, 200


def _user_notes(conn, sha256):
    note = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (sha256,)).fetchone()
    return {
        "note": (note[0] if note else None) or "",
        "user_tags": [r[0] for r in conn.execute(
            "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid", (sha256,))],
        "links": [dict(r) for r in conn.execute(
            "SELECT url, title FROM photo_links WHERE sha256 = ? ORDER BY id", (sha256,))],
    }


def _clean_tags(raw):
    """["#여행", "부산 , 바다"] → ["여행", "부산", "바다"]: 쉼표로 나누고 앞의 #·공백 제거, 소문자, 중복 제거.
    정형 시스템 태그(파일손상·AI생성·인물라벨링금지·주민번호·날짜미상·바코드·QR·쿠폰·카톡사진·키즈노트)는 별칭까지 정식 이름으로 통일합니다
    (예: 'ai생성' · 'AI 생성' → 'AI생성', '라벨링금지' → '인물라벨링금지', '파일 손상' → '파일손상', '날짜미정확' → '날짜미상', 'qr코드' → 'QR')."""
    out = []
    for item in raw if isinstance(raw, list) else [raw]:
        if not isinstance(item, (str, int, float)) and item is not None:
            continue   # 객체·배열 같은 잘못된 항목은 건너뜁니다 (500 금지)
        for t in str(item or "").split(","):
            t = pst.normalize_tag(t)[:TAG_MAX]
            if t and t not in out:
                out.append(t)
    return out[:TAGS_MAX]


def _clean_links(raw):
    """[{url, title}] 중 http(s) 주소만 남깁니다 (javascript: 등은 거부). 잘못된 주소가 있으면 ValueError."""
    out, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            raise ValueError("관련 링크는 {url, title} 형식이어야 합니다")
        url = str(item.get("url") or "").strip()
        title = " ".join(str(item.get("title") or "").split())[:LINK_TITLE_MAX]
        if not url:
            continue
        if not re.match(r"https?://", url, re.I):
            if re.match(r"[a-z][a-z0-9+.-]*:(?!\d)", url, re.I):  # javascript: · mailto: 등 다른 방식은 거부
                raise ValueError(f"http(s) 주소만 붙일 수 있습니다: {url[:100]}")
            url = "https://" + url  # blog.naver.com/... 처럼 방식 없이 쓴 주소
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or len(url) > URL_MAX:
            raise ValueError(f"올바른 http(s) 주소가 아닙니다: {url[:100]}")
        if url not in seen:
            seen.add(url)
            out.append((url, title or None))
    if len(out) > LINKS_MAX:
        raise ValueError(f"관련 링크는 {LINKS_MAX}개까지 붙일 수 있습니다")
    return out


def _sync_no_label_tag(conn, shas, added=(), removed=()):
    """'인물라벨링금지' 태그(예전 이름 '라벨링금지' 포함)가 새로 붙거나 떼진 사진의 얼굴 상태를 맞춥니다 (tools/photo_faces.py).
    태그가 붙으면 이름 없는 얼굴을 미분류 그룹에서 빼고, 떼지면 그대로 둬서 다음 묶기·스캔에 다시 들어오게 합니다."""
    if not any(pf.is_no_label_tag(t) for t in list(added or []) + list(removed or [])):
        return
    for sha in shas or []:
        pf.sync_photo_label_tag(conn, sha)


def _tag_match_variants(tags):
    """태그 목록(정규화 후)에서 DB 에 있을 수 있는 표기 목록을 모음 — 정형 태그는 별칭 행까지 함께 다룹니다."""
    out = []
    for t in tags or []:
        for v in pst.tag_variants(t):
            if v and v not in out:
                out.append(v)
    return out


def _photo_tag_snapshot(conn, sha):
    """사진 뷰어가 시스템 태그 칩을 제자리에서 다시 그릴 때 쓰는 태그 상태."""
    user_tags = [r[0] for r in conn.execute(
        "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid", (sha,))]
    ai_tags = [r[0] for r in conn.execute(
        "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'ai' ORDER BY rowid", (sha,))]
    ai_tags = [t for t in ai_tags if t not in user_tags]
    return {"user_tags": user_tags, "ai_tags": ai_tags,
            "system_tags": pst.tag_state_for_photo(conn, sha)}


@bp.route("/api/photos/<int:photo_id>/notes", methods=["PUT"])
def api_photo_notes(photo_id):
    """설명·태그·관련 링크 저장 (관리자). body: {note, tags: [..], links: [{url, title}]}.
    보낸 값으로 통째로 바꿉니다. 사진 내용(sha256) 기준이라 사본 모두에 적용됩니다.
    AI 가 붙인 태그와 같은 태그를 넣으면 사람이 붙인 태그로 바뀌어 AI 재분석에도 남습니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    note = str(body.get("note") or "").strip()
    if len(note) > NOTE_MAX:
        return jsonify({"error": f"설명은 {NOTE_MAX}자까지 쓸 수 있습니다"}), 400
    tags = _clean_tags(body.get("tags") or [])
    try:
        links = _clean_links(body.get("links") or [])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha, now = row["sha256"], datetime.now(timezone.utc).isoformat(timespec="seconds")
        old_flag = conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        old_note = ((old_flag["note"] if old_flag else None) or "").strip()
        old_tags = [r[0] for r in conn.execute(
            "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'user' ORDER BY rowid", (sha,))]
        added_tags = [t for t in tags if t not in old_tags]
        removed_tags = [t for t in old_tags if t not in tags]

        def write_notes():
            conn.execute(
                """INSERT INTO photo_flags (sha256, note, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at""",
                (sha, note or None, now))
            # AI 가 붙인 같은 태그도 지우고 다시 넣어, 내 태그로 바꾸면서 입력한 순서를 지킵니다
            # 정형 시스템 태그는 예전 별칭 행까지 함께 지워 정식 이름 하나로 정리합니다
            del_variants = _tag_match_variants(tags)
            marks = ",".join("?" * len(del_variants)) if del_variants else "NULL"
            conn.execute(f"DELETE FROM photo_tags WHERE sha256 = ? AND (source = 'user' OR tag IN ({marks}))",
                         (sha, *del_variants))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", [(sha, t) for t in tags])
            _sync_no_label_tag(conn, [sha], added_tags, removed_tags)
            conn.execute("DELETE FROM photo_links WHERE sha256 = ?", (sha,))
            conn.executemany("INSERT INTO photo_links (sha256, url, title, created_at) VALUES (?, ?, ?, ?)",
                             [(sha, u, t, now) for u, t in links])
            # 🕒 이 사진의 기록 — 메모(설명)·태그 변경
            if note != old_note:
                if note:
                    snippet = note[:60] + ("…" if len(note) > 60 else "")
                    memo_detail = f"설명 {'수정' if old_note else '추가'}: {snippet}"
                else:
                    memo_detail = "설명 지움"
                pix.record_photo_history(conn, photo_id, "memo_updated", actor="관리자", detail=memo_detail)
            if added_tags or removed_tags:
                parts = []
                if added_tags:
                    parts.append("추가 " + " ".join(f"#{t}" for t in added_tags))
                if removed_tags:
                    parts.append("삭제 " + " ".join(f"#{t}" for t in removed_tags))
                pix.record_photo_history(conn, photo_id, "tag_updated", actor="관리자", detail=" · ".join(parts))
            conn.commit()

        with_db_retry(conn, write_notes, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, **_user_notes(conn, sha)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/system-tag", methods=["POST"])
def api_photo_system_tag(photo_id):
    """🏷️ 정형 시스템 태그 원클릭 토글 (관리자) — 사진 상세 뷰어의 칩이 부릅니다.
    body: {tag: '파일손상'|'AI생성'|'인물라벨링금지'|'주민번호'|'날짜미상'|'바코드'|'QR'|'쿠폰'|'카톡사진'|'키즈노트' (별칭 허용: '파일 손상'·'ai생성'·'라벨링금지'·'주민등록번호'·'날짜미정확'·'qr코드' ...), enabled: true|false}
    - 파일손상: 켜면 태그(source='user' 수동 표시) 부여·끄면 정식/별칭 행 모두 제거 (photos.error 자체는 건드리지 않음)
    - AI생성: 정식 이름 'AI생성' 하나로 부여·제거
    - 인물라벨링금지: tools/photo_faces.block_photo_labeling/unblock_photo_labeling 와 똑같이
      태그 부여 + 이름 없는 얼굴을 미분류 그룹에서 빼기(히스토리 기록 포함).
    - 주민번호: 정식 이름 '주민번호' 하나로 부여·제거 (AI 분석에서 자동 부여는 source='system').
    - 날짜미상: 정식 이름 '날짜미상' 하나로 부여·제거 (파일명·폴더명·수정 시각으로 날짜를 추정한 사진·동영상에 자동 부여는 source='system').
    - 바코드·QR·쿠폰: 정식 이름 하나로 부여·제거 (OpenCV·zxing-cpp/문구 자동 판정은 source='system').
    응답: {ok, success, photo_id, sha256, tag, on, system_tags, user_tags, ai_tags, ...}"""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    raw_tag = body.get("tag")
    if not raw_tag or not pst.is_system_tag(raw_tag):
        return jsonify({"error": f"{' · '.join(pst.SYSTEM_TAGS)} 중 하나만 바꿀 수 있습니다"}), 400
    if "enabled" not in body:
        return jsonify({"error": "enabled 값을 보내 주세요 (true/false)"}), 400
    enabled = body.get("enabled")
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    enabled = bool(enabled)
    tag = pst.normalize_tag(raw_tag)
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        extra = {}
        if tag == pst.TAG_NO_FACE_LABEL:
            if enabled:
                res = pf.block_photo_labeling(conn, sha)
            else:
                res = pf.unblock_photo_labeling(conn, sha)
            extra = {k: res[k] for k in ("blocked", "cleared", "face_count", "labeled_count",
                                         "unassigned_count", "tag_removed") if k in res}
        else:
            def write_system_tag():
                res = pst.set_system_tag(conn, sha, tag, enabled)
                detail = f"{'추가' if enabled else '삭제'} #{tag} (정형 시스템 태그)"
                pix.record_photo_history(conn, photo_id, "tag_updated", actor="관리자", detail=detail)
                conn.commit()
                return res
            with_db_retry(conn, write_system_tag, immediate=True)
        _invalidate_caches()
        snap = _photo_tag_snapshot(conn, sha)
        return jsonify({"ok": True, "success": True, "photo_id": int(photo_id), "sha256": sha,
                        "tag": tag, "on": enabled, **extra, **snap})
    except sqlite3.OperationalError as exc:
        return _db_busy_response(exc)
    finally:
        conn.close()


# ---------------------------------------------------------------- 사진 제목 (사람이 직접 붙임)

TITLE_MAX = 200


def _clean_title(raw):
    """사진 제목 입력을 다듬습니다. None·빈 값은 None(사용자 제목 해제). 200자 제한."""
    if raw is None:
        return None
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        raise ValueError("제목은 글자여야 합니다")
    text = " ".join(str(raw).split())
    if len(text) > TITLE_MAX:
        raise ValueError(f"제목은 {TITLE_MAX}자까지 쓸 수 있습니다")
    return text or None


@bp.route("/api/photos/<int:photo_id>/title", methods=["POST", "PATCH"])
def api_photo_title(photo_id):
    """사진 제목 저장·해제 (관리자). body: {title: "..."} — 빈 문자열·null 이면 사용자 제목을 지웁니다.
    제목은 photo_flags.user_title 에 사진 내용(sha256) 기준으로 저장하므로 AI 재분석에도 덮어쓰이지 않고
    같은 사진의 사본 모두에 적용됩니다. 원본 파일은 바꾸지 않습니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if "title" not in body:
        return jsonify({"error": "title 값을 보내 주세요 (지우려면 빈 문자열)"}), 400
    try:
        user_title = _clean_title(body.get("title"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha, now = row["sha256"], datetime.now(timezone.utc).isoformat(timespec="seconds")
        old_title_row = conn.execute("SELECT user_title FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        old_title = ((old_title_row["user_title"] if old_title_row else None) or "").strip()
        if old_title != (user_title or ""):
            if user_title:
                title_detail = f"제목: {user_title[:80]}" + ("…" if len(user_title) > 80 else "")
                if old_title:
                    title_detail += f" (이전: {old_title[:40]})"
            else:
                title_detail = "제목 지움 (기본 제목으로)"
        else:
            title_detail = None

        def write_title():
            conn.execute(
                """INSERT INTO photo_flags (sha256, user_title, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET user_title = excluded.user_title,
                                                      updated_at = excluded.updated_at""",
                (sha, user_title, now))
            if title_detail:
                pix.record_photo_history(conn, photo_id, "memo_updated", actor="관리자", detail=title_detail)
            conn.commit()

        with_db_retry(conn, write_title, immediate=True)
        _invalidate_caches()
        rel = conn.execute(
            "SELECT f.rel_path FROM photo_files f WHERE f.photo_id = ? ORDER BY f.missing, f.id LIMIT 1",
            (photo_id,)).fetchone()
        rel_path = rel["rel_path"] if rel else None
        label = _photo_label(conn, sha, rel_path)
        title = user_title or (label["text"] if label else "") or ((rel_path or "").rsplit("/", 1)[-1])
        return jsonify({"success": True, "title": title, "user_title": user_title or "", "label": label})
    finally:
        conn.close()


# ---------------------------------------------------------------- 촬영일 (사람이 고침)

# 2024-05-01 / 2024-05-01 13:05 / 2024-05-01T13:05:09 / 뒤에 +09:00·Z 가 붙은 ISO
TAKEN_AT_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?(?:Z|[+-]\d{2}:?\d{2})?$")
TAKEN_AT_MAX = 40


def _clean_taken_at(raw):
    """촬영일 입력을 DB에 넣을 값으로 다듬습니다. None·빈 값은 None(촬영일 없음).
    'YYYY-MM-DD' 는 날짜만, 'YYYY-MM-DD HH:MM(:SS)' · ISO('T') 는 'YYYY-MM-DDTHH:MM:SS' 로 저장합니다.
    달력에 없는 날짜·시각이면 ValueError. 원본 파일의 EXIF 는 건드리지 않습니다."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > TAKEN_AT_MAX:
        raise ValueError("촬영일이 너무 깁니다")
    m = TAKEN_AT_RE.match(text)
    if not m:
        raise ValueError("촬영일은 2024-05-01 또는 2024-05-01 13:05(:09) 형식으로 넣어 주세요")
    y, mo, d, hh, mi, ss = m.groups()
    try:
        datetime(int(y), int(mo), int(d), int(hh or 0), int(mi or 0), int(ss or 0))
    except ValueError:  # 2월 30일, 25시처럼 달력에 없는 값
        raise ValueError(f"달력에 없는 촬영일입니다: {text}") from None
    if hh is None:
        return f"{y}-{mo}-{d}"
    return f"{y}-{mo}-{d}T{hh}:{mi}:{ss or '00'}"


@bp.route("/api/photos/<int:photo_id>/taken-at", methods=["POST"])
def api_photo_taken_at(photo_id):
    """촬영일 고치기·지우기 (관리자).
    body: {taken_at: null | "" | "YYYY-MM-DD" | "YYYY-MM-DD HH:MM(:SS)"}. null·빈 값이면 촬영일을 지웁니다.
    사진 index DB 의 값만 바꾸고 원본 파일 EXIF 는 그대로 둡니다. 사진 내용(sha256) 기준이라 사본 모두에 적용됩니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    if "taken_at" not in body:
        return jsonify({"error": "taken_at 값을 보내 주세요 (지우려면 null)"}), 400
    try:
        taken_at = _clean_taken_at(body.get("taken_at"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        old_taken_at = row["taken_at"]

        def write_taken_at():
            conn.execute("UPDATE photos SET taken_at = ? WHERE id = ?", (taken_at, photo_id))
            if (old_taken_at or None) != (taken_at or None):
                detail = f"{(old_taken_at or '없음')} → {(taken_at or '없음')}"
                pix.record_photo_history(conn, photo_id, "date_changed", actor="관리자", detail=detail)
            # 📅 기념일 자동 태그: 새 촬영일(MM-DD)에 맞는 date_auto 태그를 붙이고, 지난 날짜의 date_auto 태그는 뺍니다
            try:
                pdt.sync_photo_date_tags(conn, photo_id, taken_at, row["sha256"], actor="관리자")
            except Exception:
                pass
            conn.commit()

        with_db_retry(conn, write_taken_at, immediate=True)
        _invalidate_caches()
        # 달력·하루씩 보기에서 이 사진이 들어가는 날짜 (촬영일이 없으면 파일 이름·수정일로 짐작한 날)
        day = conn.execute(f"SELECT {pix.PHOTO_DAY_SQL} FROM photos p WHERE p.id = ?", (photo_id,)).fetchone()[0]
        return jsonify({"success": True, "taken_at": taken_at, "day": day})
    finally:
        conn.close()


# ---------------------------------------------------------------- 촬영일 후보 (AI 텍스트·파일명 → 미리보기·일괄 반영)
# EXIF 촬영일(taken_at)이 없는 이미지 사진의 이미 저장된 글(photo_ai.text_in_image · caption)·파일명·폴더명에서
# 날짜 후보를 찾아 관리자에게 보여 주고, 관리자가 체크한 사진만 taken_at 에 반영합니다 (관리자 전용).
# 이미 촬영일이 있는 사진은 대상에 넣지 않고, 반영할 때도 WHERE ... (taken_at IS NULL OR TRIM = '') 로 한 번 더 막습니다.
DATE_CANDIDATE_SOURCES = ("text_in_image", "caption", "filename", "folder")
DATE_CANDIDATE_SOURCE_LABELS = pix.DATE_CANDIDATE_SOURCE_LABELS
DATE_CANDIDATE_SOURCE_ALIASES = {
    "": "all", "all": "all",
    "text": "text_in_image", "text_in_image": "text_in_image", "photo_text": "text_in_image", "글자": "text_in_image",
    "caption": "caption", "description": "caption", "설명": "caption",
    "filename": "filename", "file": "filename", "파일명": "filename",
    "folder": "folder", "폴더": "folder", "폴더명": "folder",
}
DATE_CANDIDATE_LIMIT_DEFAULT = 200
DATE_CANDIDATE_LIMIT_MAX = 1000
DATE_CANDIDATE_APPLY_MAX = 2000
DATE_CANDIDATE_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
DATE_CANDIDATE_HISTORY_PREFIX = "AI 텍스트/파일명 날짜 후보 반영"


def _date_candidate_source(raw):
    """source 쿼리값을 all|text_in_image|caption|filename|folder 로 정리합니다. 모르는 값이면 None."""
    value = str(raw if raw is not None else "all").strip().lower()
    return DATE_CANDIDATE_SOURCE_ALIASES.get(value)


def _date_candidate_grouped_rows(conn, photo_ids=None):
    """촬영일이 없는 이미지 사진(살아 있는 파일이 있는 것만)을 photo_id 별로 묶어 돌려줍니다."""
    sql = """SELECT p.id AS photo_id, p.sha256, p.taken_at,
                    f.rel_path, f.file_name, m.name AS media,
                    ai.text_in_image, ai.caption
             FROM photos p
             JOIN photo_files f ON f.photo_id = p.id AND COALESCE(f.missing, 0) = 0
             LEFT JOIN media m ON m.id = f.media_id
             LEFT JOIN photo_ai ai ON ai.sha256 = p.sha256
             WHERE COALESCE(p.media_type, 'image') = 'image'
               AND (p.taken_at IS NULL OR TRIM(p.taken_at) = '')"""
    params = []
    if photo_ids:
        ids = [int(i) for i in photo_ids]
        sql += f" AND p.id IN ({','.join('?' * len(ids))})"
        params.extend(ids)
    sql += " ORDER BY p.id, f.id"
    grouped, order = {}, []
    for r in conn.execute(sql, params).fetchall():
        pid = r["photo_id"]
        if pid not in grouped:
            grouped[pid] = {"first": r, "files": []}
            order.append(pid)
        grouped[pid]["files"].append(r)
    return grouped, order


def _date_candidate_source_texts(group):
    """한 사진의 파일 행 묶음에서 출처별 글(사진 속 글자·AI 설명·파일명·폴더명)을 모읍니다."""
    first = group["first"]
    file_names, folders = [], []
    for fr in group["files"]:
        rel = str(fr["rel_path"] or "")
        name = fr["file_name"] or (rel.rsplit("/", 1)[-1] if rel else "")
        if name:
            file_names.append(name)
        folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if folder:
            folders.append(folder)
    return {
        "text_in_image": first["text_in_image"],
        "caption": first["caption"],
        "filename": file_names,
        "folder": folders,
    }


def _date_candidate_from_group(group, now=None):
    first = group["first"]
    cand = pix.pick_date_candidate(_date_candidate_source_texts(group), now=now)
    if not cand:
        return None
    pid = first["photo_id"]
    rel_path = first["rel_path"]
    source = cand["source"]
    return {
        "photo_id": pid,
        "sha256": first["sha256"],
        "file_name": first["file_name"] or (str(rel_path or "").rsplit("/", 1)[-1]),
        "rel_path": rel_path,
        "media": first["media"],
        "candidate_date": cand["candidate_date"],
        "source": source,
        "source_label": DATE_CANDIDATE_SOURCE_LABELS.get(source, source),
        "confidence": cand["confidence"],
        "snippet": cand["snippet"],
        "matched": cand.get("matched"),
        "taken_at": first["taken_at"],
        "thumb_url": f"/api/photos/{pid}/image?size=s&show_sensitive=1&show_hidden=1",
    }


def _collect_date_candidates(conn, now=None):
    """촬영일 없는 사진 전체에서 날짜 후보를 뽑습니다. 돌려줌: (후보 목록, 살펴본 사진 수)."""
    grouped, order = _date_candidate_grouped_rows(conn)
    out = []
    for pid in order:
        item = _date_candidate_from_group(grouped[pid], now=now)
        if item:
            out.append(item)
    return out, len(order)


def _parse_date_candidate_value(raw):
    """반영할 날짜(YYYY-MM-DD)를 검증합니다. 2000-01-01 ~ 오늘만 허용, 미래·잘못된 날짜는 ValueError."""
    text = str(raw if raw is not None else "").strip()
    m = DATE_CANDIDATE_DATE_RE.match(text)
    if not m:
        raise ValueError("날짜는 YYYY-MM-DD 형식으로 보내 주세요")
    try:
        value = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        raise ValueError(f"달력에 없는 날짜입니다: {text}") from None
    if value < pix.DATE_CANDIDATE_MIN:
        raise ValueError(f"2000-01-01 이전 날짜는 반영할 수 없습니다: {text}")
    if value > pix.date_candidate_today():
        raise ValueError(f"미래 날짜는 반영할 수 없습니다: {text}")
    return value.isoformat()


@bp.route("/api/photos/date-candidates")
def api_photo_date_candidates():
    """촬영일이 없는 사진의 AI 텍스트·파일명 기반 날짜 후보 목록 (관리자 전용).
    쿼리: limit(기본 200, 최대 1000) · source(all|text_in_image|caption|filename|folder)."""
    denied = _require_admin()
    if denied:
        return denied
    source = _date_candidate_source(request.args.get("source"))
    if source is None:
        return jsonify({"error": "source 는 all · text_in_image · caption · filename · folder 중 하나입니다"}), 400
    try:
        limit = int(request.args.get("limit", DATE_CANDIDATE_LIMIT_DEFAULT))
    except (TypeError, ValueError):
        limit = DATE_CANDIDATE_LIMIT_DEFAULT
    limit = max(1, min(DATE_CANDIDATE_LIMIT_MAX, limit))
    conn, _ = _db()
    if conn is None:
        return jsonify({"candidates": [], "count": 0, "total": 0, "all_total": 0, "scanned": 0,
                        "limit": limit, "source": source, "counts": {s: 0 for s in DATE_CANDIDATE_SOURCES}})
    try:
        all_candidates, scanned = _collect_date_candidates(conn)
    finally:
        conn.close()
    counts = {s: 0 for s in DATE_CANDIDATE_SOURCES}
    for c in all_candidates:
        counts[c["source"]] = counts.get(c["source"], 0) + 1
    filtered = all_candidates if source == "all" else [c for c in all_candidates if c["source"] == source]
    filtered.sort(key=lambda c: (0 if c["confidence"] == "높음" else 1,
                                  DATE_CANDIDATE_SOURCES.index(c["source"]) if c["source"] in DATE_CANDIDATE_SOURCES else 99,
                                  c["photo_id"]))
    items = filtered[:limit]
    return jsonify({"candidates": items, "count": len(items), "total": len(filtered),
                    "all_total": len(all_candidates), "scanned": scanned, "limit": limit,
                    "source": source, "counts": counts})


@bp.route("/api/photos/date-candidates/apply", methods=["POST"])
def api_photo_date_candidates_apply():
    """체크한 날짜 후보만 photos.taken_at 에 반영 (관리자 전용).
    body: {items: [{photo_id, date, source?}]} 또는 [{photo_id, date, source?}] 목록.
    - 이미 촬영일이 있는 사진·이미지가 아닌 사진·살아 있는 파일이 없는 사진은 건너뜁니다 (덮어쓰지 않음).
    - 반영한 사진마다 photo_history 에 date_changed 이벤트를 남깁니다."""
    denied = _require_admin()
    if denied:
        return denied
    raw = request.get_json(silent=True)
    if isinstance(raw, dict):
        raw_items = raw.get("items") if "items" in raw else raw.get("candidates")
    elif isinstance(raw, list):
        raw_items = raw
    else:
        raw_items = None
    if not isinstance(raw_items, list) or not raw_items:
        return jsonify({"error": "반영할 [{photo_id, date}] 목록을 보내 주세요"}), 400
    if len(raw_items) > DATE_CANDIDATE_APPLY_MAX:
        return jsonify({"error": f"한 번에 최대 {DATE_CANDIDATE_APPLY_MAX}장까지 반영할 수 있습니다"}), 400
    parsed, seen = [], set()
    for item in raw_items:
        if not isinstance(item, dict):
            return jsonify({"error": "각 항목은 {photo_id, date} 형식이어야 합니다"}), 400
        raw_id = item.get("photo_id", item.get("id"))
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
            return jsonify({"error": "photo_id 가 필요합니다"}), 400
        try:
            photo_id = int(raw_id)
        except (TypeError, ValueError):
            return jsonify({"error": "photo_id 는 숫자여야 합니다"}), 400
        raw_date = item.get("date", item.get("candidate_date", item.get("taken_at")))
        try:
            date_value = _parse_date_candidate_value(raw_date)
        except ValueError as exc:
            return jsonify({"error": str(exc), "photo_id": photo_id}), 400
        source = str(item.get("source") or "").strip()
        if source not in DATE_CANDIDATE_SOURCES:
            source = None
        if photo_id in seen:
            continue
        seen.add(photo_id)
        parsed.append({"photo_id": photo_id, "date": date_value, "source": source})
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        def write_candidates():
            applied, skipped = [], []
            for it in parsed:
                pid = it["photo_id"]
                row = conn.execute(
                    "SELECT id, sha256, taken_at, COALESCE(media_type, 'image') AS media_type "
                    "FROM photos WHERE id = ?", (pid,)).fetchone()
                if row is None:
                    skipped.append({"photo_id": pid, "reason": "not_found"})
                    continue
                if row["taken_at"] is not None and str(row["taken_at"]).strip() != "":
                    skipped.append({"photo_id": pid, "reason": "already_has_taken_at",
                                    "taken_at": row["taken_at"]})
                    continue
                if row["media_type"] != "image":
                    skipped.append({"photo_id": pid, "reason": "not_image"})
                    continue
                live = conn.execute(
                    "SELECT 1 FROM photo_files f WHERE f.photo_id = ? AND COALESCE(f.missing, 0) = 0 LIMIT 1",
                    (pid,)).fetchone()
                if live is None:
                    skipped.append({"photo_id": pid, "reason": "no_live_file"})
                    continue
                source = it["source"]
                if not source:
                    grouped, _ = _date_candidate_grouped_rows(conn, photo_ids=[pid])
                    inferred = _date_candidate_from_group(grouped[pid]) if pid in grouped else None
                    source = inferred["source"] if inferred else "후보"
                cur = conn.execute(
                    "UPDATE photos SET taken_at = ? WHERE id = ? "
                    "AND (taken_at IS NULL OR TRIM(taken_at) = '') "
                    "AND COALESCE(media_type, 'image') = 'image'", (it["date"], pid))
                if not cur.rowcount:
                    skipped.append({"photo_id": pid, "reason": "not_eligible"})
                    continue
                detail = f"{DATE_CANDIDATE_HISTORY_PREFIX} ({source}: {it['date']})"
                pix.record_photo_history(conn, pid, "date_changed", actor="관리자", detail=detail)
                try:   # 📅 기념일 자동 태그: 채운 촬영일(MM-DD)에 맞는 date_auto 태그를 붙입니다
                    pdt.sync_photo_date_tags(conn, pid, it["date"], row["sha256"], actor="관리자")
                except Exception:
                    pass
                applied.append({"photo_id": pid, "taken_at": it["date"], "source": source,
                                "detail": detail})
            conn.commit()
            return applied, skipped

        applied, skipped = with_db_retry(conn, write_candidates, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "applied": applied, "applied_count": len(applied),
                        "skipped": skipped, "skipped_count": len(skipped)})
    finally:
        conn.close()


def _visible_live_ids(conn):
    return {r[0] for r in conn.execute(
        f"""SELECT p.id FROM photos p WHERE {_visibility_clause()}
            AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)""")}


# ---------------------------------------------------------------- 여러 장 한꺼번에 (선택한 사진) · 파일 삭제·이름 바꾸기

BULK_MAX = 5000


def _bulk_ids(body):
    try:
        ids = list(dict.fromkeys(int(i) for i in (body.get("ids") or [])))
    except (TypeError, ValueError):
        raise ValueError("ids 는 사진 id 목록이어야 합니다")
    if not ids:
        raise ValueError("사진을 선택하세요")
    if len(ids) > BULK_MAX:
        raise ValueError(f"한 번에 {BULK_MAX}장까지 할 수 있습니다")
    return ids


def _visible_shas(conn, ids):
    """선택한 사진 중 지금 볼 수 있는 것의 sha256. 관리자는 민감 사진도 함께 다룹니다 (숨김은 보기와 같은 규칙)."""
    clause = _hidden_vis_sql() if _auth["is_admin"]() else _visibility_clause()
    return [r[0] for r in conn.execute(
        f"SELECT p.sha256 FROM photos p WHERE p.id IN ({','.join('?' * len(ids))}) AND {clause}", ids)]


@bp.route("/api/photos/bulk/tags", methods=["POST"])
def api_photo_bulk_tags():
    """선택한 사진에 태그 붙이기/떼기 (관리자). body: {ids, add: [...], remove: [...]}"""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        ids = _bulk_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    add, remove = _clean_tags(body.get("add") or []), _clean_tags(body.get("remove") or [])
    if not add and not remove:
        return jsonify({"error": "붙이거나 뗄 태그를 입력하세요"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        shas = _visible_shas(conn, ids)
        target_ids = _history_ids_for_shas(conn, shas)

        def write_bulk_tags():
            # 정형 시스템 태그는 예전 별칭 행(예: '라벨링금지' · 'ai생성')을 정식 이름으로 흡수합니다
            add_legacy = [v for t in add for v in pst.tag_variants(t) if v != t]
            remove_variants = _tag_match_variants(remove)
            if add_legacy:
                amarks = ",".join("?" * len(add_legacy))
                for s in shas:
                    conn.execute(f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({amarks})", (s, *add_legacy))
            conn.executemany("""INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')
                                ON CONFLICT(sha256, tag) DO UPDATE SET source = 'user'""",
                             [(s, t) for s in shas for t in add])
            if remove_variants:
                rmarks = ",".join("?" * len(remove_variants))
                conn.executemany(f"DELETE FROM photo_tags WHERE sha256 = ? AND tag IN ({rmarks})",
                                 [(s, *remove_variants) for s in shas])
            _sync_no_label_tag(conn, shas, add, remove)
            parts = []
            if add:
                parts.append("추가 " + " ".join(f"#{t}" for t in add))
            if remove:
                parts.append("삭제 " + " ".join(f"#{t}" for t in remove))
            detail = " · ".join(parts)
            for pid in target_ids:
                pix.record_photo_history(conn, pid, "tag_updated", actor="관리자", detail=detail)
            conn.commit()

        with_db_retry(conn, write_bulk_tags, immediate=True)
        _invalidate_caches()
        return jsonify({"success": True, "photos": len(shas), "added": add, "removed": remove})
    finally:
        conn.close()


@bp.route("/api/photos/bulk/like", methods=["POST"])
def api_photo_bulk_like():
    """선택한 사진 👍/👎 투표 (관리자).
    body: {ids, vote: 1|-1|0} — 1=👍(liked=1·disliked=0), -1=👎(liked=0·disliked=1), 0=해제(둘 다 0).
    예전 방식 {ids, liked: true|false} 도 그대로 동작합니다 (false 면 좋아요만 해제)."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        ids = _bulk_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    has_vote = "vote" in body
    if has_vote:
        try:
            vote = _parse_vote(body.get("vote"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    else:
        vote = 1 if body.get("liked", True) else 0
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        shas = _visible_shas(conn, ids)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def write_bulk_like():
            if has_vote:
                liked_, disliked_ = _vote_bits(vote)
                conn.executemany("""INSERT INTO photo_flags (sha256, liked, disliked, updated_at) VALUES (?, ?, ?, ?)
                                    ON CONFLICT(sha256) DO UPDATE SET liked = excluded.liked, disliked = excluded.disliked,
                                                                       updated_at = excluded.updated_at""",
                                 [(s, liked_, disliked_, now) for s in shas])
            elif vote == 1:
                conn.executemany("""INSERT INTO photo_flags (sha256, liked, disliked, updated_at) VALUES (?, 1, 0, ?)
                                    ON CONFLICT(sha256) DO UPDATE SET liked = 1, disliked = 0, updated_at = excluded.updated_at""",
                                 [(s, now) for s in shas])
            else:   # 예전 liked: false — 좋아요만 해제 (비추천은 그대로)
                conn.executemany("""INSERT INTO photo_flags (sha256, liked, updated_at) VALUES (?, 0, ?)
                                    ON CONFLICT(sha256) DO UPDATE SET liked = 0, updated_at = excluded.updated_at""",
                                 [(s, now) for s in shas])
            conn.commit()

        with_db_retry(conn, write_bulk_like, immediate=True)
        _invalidate_caches()
        liked, disliked = _vote_bits(vote) if has_vote else ((1, 0) if vote == 1 else (0, 0))
        return jsonify({"success": True, "photos": len(shas), "vote": vote,
                        "liked": bool(liked), "disliked": bool(disliked)})
    finally:
        conn.close()


@bp.route("/api/photos/bulk/delete", methods=["POST"])
def api_photo_bulk_delete():
    """선택한 사진 삭제 (관리자): 사진의 모든 사본 파일을 각 매체의 정리함(.photo_trash)으로 옮깁니다.
    정리함에서 되돌릴 수 있습니다. body: {ids}
    {ids, permanent: true} 는 정리함에 남기지 않고 바로 완전히 지웁니다 (되돌릴 수 없음). 지운 기록은 남아 재업로드는 막습니다.
    {ids, permanent: true, dry_run: true} 는 지울 파일의 개수·크기만 알려 주고 아무것도 바꾸지 않습니다.
    원본 파일이 이미 없는 사진(file_not_found · missing_in_db)이 있으면 code='source_missing' 과
    absent_photo_ids · absent_file_ids 를 함께 돌려줘 화면이 DB 삭제 확인으로 이어갈 수 있게 합니다.
    (하나도 옮기지 못했으면 409, 일부만 옮겼으면 200 + code='source_missing')"""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        ids = _bulk_ids(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    permanent, dry_run = body.get("permanent", False), body.get("dry_run", False)
    if type(permanent) is not bool or type(dry_run) is not bool or (dry_run and not permanent):
        return jsonify({"error": "permanent, dry_run 은 true/false 여야 하고 dry_run 은 permanent 와 함께 씁니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        marks = ",".join("?" * len(ids))
        live_rows = conn.execute(
            f"SELECT id, photo_id, media_id, rel_path, size_bytes FROM photo_files WHERE missing = 0 AND photo_id IN ({marks}) ORDER BY id",
            ids).fetchall()
        missing_rows = conn.execute(
            f"SELECT id, photo_id, media_id, rel_path FROM photo_files WHERE missing = 1 AND photo_id IN ({marks}) ORDER BY id",
            ids).fetchall()
        media_names = {}
        for mid in sorted({r["media_id"] for r in live_rows}):
            mr = conn.execute("SELECT name FROM media WHERE id = ?", (mid,)).fetchone()
            if mr:
                media_names[mid] = mr["name"]
        media_ok = (_media_connected_map(cfg, list(media_names.values()), fresh=True) if cfg is not None
                    else {n: True for n in media_names.values()})
        if dry_run:
            ready = [r for r in live_rows if media_ok.get(media_names.get(r["media_id"]), True)]
            return jsonify({"photos": len({r["photo_id"] for r in ready}), "files": len(ready),
                            "bytes": sum(r["size_bytes"] or 0 for r in ready), "disconnected": len(live_rows) - len(ready)})
        cfg_map = _media_config_map(cfg) if cfg is not None else {}
        roots = {}
        has_live_by_photo = {r["photo_id"] for r in live_rows}
        absent_file_ids, absent_photo_ids = [], []
        for r in live_rows:
            name = media_names.get(r["media_id"])
            if not name or not media_ok.get(name, True):
                continue   # 매체 연결 해제 — trash_files 가 '매체가 연결되어 있지 않음' 으로 건너뜁니다
            if name not in cfg_map:
                continue   # 설정 밖 매체 — 디스크 확인 불가, 일반 흐름에 맡깁니다
            if name not in roots:
                roots[name] = _media_root(cfg, {"name": name})
            root = roots[name]
            if root is None:
                continue
            if _file_absent_on_disk(root, r["rel_path"]) == "absent":
                absent_file_ids.append(r["id"])
                if r["photo_id"] not in absent_photo_ids:
                    absent_photo_ids.append(r["photo_id"])
        for r in missing_rows:
            if r["photo_id"] in has_live_by_photo:
                continue   # 살아 있는 사본이 있는 사진 — 그 사본을 옮기는 일반 삭제가 먼저입니다
            if r["id"] not in absent_file_ids:
                absent_file_ids.append(r["id"])
            if r["photo_id"] not in absent_photo_ids:
                absent_photo_ids.append(r["photo_id"])
        file_ids = [r["id"] for r in live_rows]
        if not file_ids and not absent_file_ids:
            return jsonify({"success": True, "moved": 0, "skipped": [], "batch": None})
        res = {"moved": 0, "skipped": []}
        batch = None
        purged = {"purged": 0, "bytes": 0}
        if file_ids:
            # 바로 삭제도 정리함으로 옮긴 뒤 비우는 같은 길을 씁니다 (경로·크기 확인과 기록이 같고, 중간에 멈추면 정리함에 남음).
            # 같은 초에 버린 다른 묶음까지 지우지 않도록 묶음 이름을 따로 짓습니다
            batch = f"{pix.new_batch('direct')}-{uuid.uuid4().hex[:8]}" if permanent else pix.new_batch("manual")
            res = pix.trash_files(conn, cfg, file_ids, "manual", batch)
            if permanent and res["moved"]:
                purged = pix.purge_trash(conn, cfg, ids=[r[0] for r in conn.execute(
                    "SELECT id FROM photo_trash WHERE batch = ?", (batch,))])
            _invalidate_caches()
            skipped_paths = {p for p, reason in res["skipped"] if reason == "파일이 없음"}
            for r in live_rows:
                label = f"{media_names.get(r['media_id']) or ''}:{r['rel_path']}"
                if label in skipped_paths and r["id"] not in absent_file_ids:
                    absent_file_ids.append(r["id"])
                    if r["photo_id"] not in absent_photo_ids:
                        absent_photo_ids.append(r["photo_id"])
        extra = ({"code": "source_missing", "absent_photo_ids": absent_photo_ids,
                  "absent_file_ids": sorted(absent_file_ids)} if absent_file_ids else {})
        skipped = [{"path": p, "reason": r} for p, r in res["skipped"]]
        if res["moved"] == 0 and absent_file_ids:
            return jsonify({"error": "원본 파일이 이미 없습니다. DB에서 이 사진 기록을 삭제할까요?",
                            "skipped": skipped, **extra}), 409
        # 이번 일괄 삭제로 목록에서 사라진 사진 (살아 있는 파일 행이 하나도 남지 않은 사진)
        deleted_photo_ids = []
        for pid in ids:
            if not conn.execute("SELECT 1 FROM photo_files WHERE photo_id = ? AND missing = 0 LIMIT 1",
                                 (pid,)).fetchone():
                deleted_photo_ids.append(pid)
        return jsonify({"success": True, "batch": batch, "moved": res["moved"],
                        "skipped": skipped, "deleted_photo_ids": deleted_photo_ids, **extra,
                        **({"permanent": True, "purged": purged["purged"], "bytes": purged["bytes"],
                            "left_in_trash": res["moved"] - purged["purged"]} if permanent else {})})
    finally:
        conn.close()


@bp.route("/api/photos/files/<int:file_id>/delete", methods=["POST"])
def api_photo_file_delete(file_id):
    """파일 하나 삭제 (관리자): 정리함(.photo_trash)으로 옮깁니다. 같은 사진의 다른 사본은 그대로 둡니다.
    원본 파일이 이미 없는 경우(file_not_found · missing_in_db)에는 409 source_missing 과
    absent_photo_ids · absent_file_ids 를 함께 돌려줘 화면이 DB 삭제 확인으로 이어갈 수 있게 합니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute(
            """SELECT f.id, f.photo_id, f.missing, f.rel_path, f.media_id, m.name AS media
               FROM photo_files f LEFT JOIN media m ON m.id = f.media_id WHERE f.id = ?""", (file_id,)).fetchone()
        if row is None:
            return jsonify({"error": "삭제하지 못했습니다: 파일을 찾을 수 없습니다", "code": "not_found"}), 409
        if row["missing"]:
            return jsonify({"error": "원본 파일이 이미 없습니다. DB에서 이 사진 기록을 삭제할까요?",
                            "code": "source_missing", "disconnect_reason": "missing_in_db",
                            "absent_photo_ids": [row["photo_id"]], "absent_file_ids": [file_id]}), 409
        batch = pix.new_batch("manual")
        res = pix.trash_files(conn, cfg, [file_id], "manual", batch)
        if not res["moved"]:
            reason = res["skipped"][0][1] if res["skipped"] else "파일을 찾을 수 없습니다"
            if reason == "파일이 없음":
                return jsonify({"error": "원본 파일이 이미 없습니다. DB에서 이 사진 기록을 삭제할까요?",
                                "code": "source_missing", "disconnect_reason": "file_not_found",
                                "absent_photo_ids": [row["photo_id"]], "absent_file_ids": [file_id]}), 409
            if reason == "매체가 연결되어 있지 않음":
                return jsonify({"error": f"삭제하지 못했습니다: {reason}", "code": "media_unmounted"}), 409
            return jsonify({"error": f"삭제하지 못했습니다: {reason}"}), 409
        return _cleanup_result(res, batch)
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/files/<int:file_id>/delete", methods=["POST"])
def api_photo_detail_file_delete(photo_id, file_id):
    """상세보기 사본 목록의 파일 하나만 정리함(.photo_trash)으로 옮기기 (관리자 전용).
    · file_id 가 photo_id 소속인지 확인 — 다른 사진의 파일이면 404 not_found
    · 살아 있는 파일(missing=0)이 1개 이하가 되는 마지막 원본 삭제는 409 last_file 로 차단
      (마지막 1장은 기존 사진 삭제(정리함 이동) 버튼을 쓰도록 안내)
    · 나머지 사본은 그대로 두고, photo_trash.kept_photo_id · kept_rel_path 에 남는 파일을 기록
    · 응답: success · batch · moved · deleted_file_id · remaining_live_count · kept_photo_id ·
      kept_rel_path · 갱신된 files 목록"""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    denied = _require_admin()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = conn.execute(
            """SELECT f.id, f.photo_id, f.missing, f.rel_path, f.media_id, f.size_bytes, m.name AS media
               FROM photo_files f LEFT JOIN media m ON m.id = f.media_id
               WHERE f.id = ? AND f.photo_id = ?""", (file_id, photo_id)).fetchone()
        if row is None:
            return jsonify({"error": "삭제하지 못했습니다: 이 사진의 파일이 아닙니다", "code": "not_found"}), 404
        live_rows = conn.execute(
            "SELECT id, rel_path FROM photo_files WHERE photo_id = ? AND missing = 0 ORDER BY id",
            (photo_id,)).fetchall()
        live_ids = [r["id"] for r in live_rows]
        if row["missing"] or file_id not in live_ids:
            return jsonify({"error": "이미 정리함으로 옮긴 파일입니다.", "code": "already_missing",
                            "live_count": len(live_ids)}), 409
        if len(live_ids) <= 1:
            return jsonify({"error": "이 사진의 마지막 파일은 파일별 삭제로 지울 수 없습니다. "
                                     "사진 삭제(정리함 이동) 버튼을 사용해 주세요.",
                            "code": "last_file", "live_count": len(live_ids)}), 409
        kept_row = next((r for r in live_rows if r["id"] != file_id), None)
        kept = {photo_id: (photo_id, kept_row["rel_path"])} if kept_row is not None else None
        batch = pix.new_batch("manual")
        res = pix.trash_files(conn, cfg, [file_id], "manual", batch, kept)
        if not res["moved"]:
            reason = res["skipped"][0][1] if res["skipped"] else "파일을 찾을 수 없습니다"
            code = ("media_unmounted" if reason == "매체가 연결되어 있지 않음"
                    else ("file_not_found" if reason == "파일이 없음" else "delete_failed"))
            return jsonify({"error": f"삭제하지 못했습니다: {reason}", "code": code}), 409
        _invalidate_caches()
        files = [dict(f) for f in conn.execute(
            """SELECT f.id, f.media_id, m.name AS media, f.rel_path, f.size_bytes, f.modified_at, f.missing
               FROM photo_files f JOIN media m ON m.id = f.media_id WHERE f.photo_id = ? ORDER BY f.missing, m.name""",
            (photo_id,))]
        remaining_live = sum(1 for f in files if not f["missing"])
        return jsonify({"success": True, "batch": batch, "moved": res["moved"],
                        "photo_id": photo_id, "deleted_file_id": file_id,
                        "remaining_live_count": remaining_live, "live_count": remaining_live,
                        "kept_photo_id": photo_id if kept_row is not None else None,
                        "kept_rel_path": kept_row["rel_path"] if kept_row is not None else None,
                        "skipped": [{"path": p, "reason": r} for p, r in res["skipped"]],
                        "files": files})
    finally:
        conn.close()


@bp.route("/api/photos/files/<int:file_id>/rename", methods=["POST"])
def api_photo_file_rename(file_id):
    """파일 이름 바꾸기 (관리자). body: {name}. 같은 폴더 안에서만, 확장자는 그대로."""
    denied = _require_admin()
    if denied:
        return denied
    name = (_json_object()).get("name")
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        try:
            new_rel = pix.rename_file(conn, cfg, file_id, name)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError as exc:
            return jsonify({"error": f"이름을 바꾸지 못했습니다: {exc}"}), 500
        _invalidate_caches()
        return jsonify({"success": True, "rel_path": new_rel})
    finally:
        conn.close()


@bp.route("/api/photos/files/<int:file_id>/move", methods=["POST"])
def api_photo_file_move(file_id):
    """파일을 같은 매체의 다른 폴더로 옮기기 (관리자). body: {dir}. 폴더가 없으면 만듭니다."""
    denied = _require_admin()
    if denied:
        return denied
    new_dir = (_json_object()).get("dir")
    if new_dir is None:
        return jsonify({"error": "옮길 폴더(dir)가 필요합니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        try:
            new_rel = pix.move_file(conn, cfg, file_id, new_dir)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError as exc:
            return jsonify({"error": f"옮기지 못했습니다: {exc}"}), 500
        _invalidate_caches()
        return jsonify({"success": True, "rel_path": new_rel})
    finally:
        conn.close()


@bp.route("/api/photos/day-tags/<day>", methods=["GET", "PUT"])
def api_photo_day_tags(day):
    """날짜 태그: 그날 찍은 사진 모두에 붙는 태그. PUT body: {tags: [...]} 로 통째로 바꿉니다.
    빠진 태그는 그날 사진에서도 뗍니다 (사람이 붙인 태그만). 새로 스캔된 그날 사진에도 붙습니다.
    GET 은 로그인한 사람 누구나, PUT 은 관리자만."""
    denied = _require_admin() if request.method == "PUT" else None
    if denied:
        return denied
    if not _auth["is_authenticated"]():
        return _unauthorized()
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"tags": [], "photos": 0})
    try:
        applied = 0
        if request.method == "PUT":
            tags = _clean_tags((_json_object()).get("tags") or [])
            old = [r[0] for r in conn.execute("SELECT tag FROM day_tags WHERE date = ?", (day,))]
            gone = [t for t in old if t not in tags]

            def write_day_tags():
                if gone:
                    conn.execute(
                        f"""DELETE FROM photo_tags WHERE source = 'user' AND tag IN ({','.join('?' * len(gone))})
                            AND sha256 IN (SELECT p.sha256 FROM photos p WHERE {pix.PHOTO_DAY_SQL} = ?)""", (*gone, day))
                conn.execute("DELETE FROM day_tags WHERE date = ?", (day,))
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                conn.executemany("INSERT INTO day_tags (date, tag, created_at) VALUES (?, ?, ?)", [(day, t, now) for t in tags])
                conn.commit()

            with_db_retry(conn, write_day_tags, immediate=True)
            _invalidate_caches()
            applied = with_db_retry(conn, lambda: pix.apply_day_tags(conn, day, actor="관리자"))
        tags = [r[0] for r in conn.execute("SELECT tag FROM day_tags WHERE date = ? ORDER BY rowid", (day,))]
        photos = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE {pix.PHOTO_DAY_SQL} = ? AND {_visibility_clause()}", (day,)).fetchone()[0]
        return jsonify({"date": day, "tags": tags, "photos": photos, "applied": applied})
    finally:
        conn.close()


@bp.route("/api/photos/daily-counts")
def api_photo_daily_counts():
    """달력용: 날짜(YYYY-MM-DD)별 사진·동영상 수. ?from=YYYY-MM-DD&to=YYYY-MM-DD (최대 62일).
    날짜는 사진 목록의 기간 필터와 같게 촬영일, 없으면 파일 이름·수정일로 짐작한 날짜를 씁니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    try:
        start = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
        end = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "from, to 는 YYYY-MM-DD 형식이어야 합니다"}), 400
    if end < start or (end - start).days > 62:
        return jsonify({"error": "기간은 62일 이내여야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"days": {}})
    try:
        rows = conn.execute(
            f"""SELECT d, COUNT(*) AS count FROM (
                    SELECT {pix.PHOTO_DAY_SQL} AS d FROM photos p
                    WHERE {_visibility_clause()}
                      AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0))
                WHERE d BETWEEN ? AND ? GROUP BY d""", (start.isoformat(), end.isoformat())).fetchall()
        return jsonify({"days": {r["d"]: r["count"] for r in rows}})
    finally:
        conn.close()


@bp.route("/api/photos/daily-covers")
def api_photo_daily_covers():
    """달력용: 날짜(YYYY-MM-DD)마다 대표 사진 한 장의 photo_id 와 썸네일 주소. ?from=YYYY-MM-DD&to=YYYY-MM-DD (최대 62일).
    사진 목록과 같은 가시성(민감·숨김·허용 태그)과 missing = 0 필터를 통과한 사진에서만 고르고,
    하루씩 보기(/api/photos/days)와 같은 순서(좋아요 → 비추천·우선순위 낮춤 뒤로 → 인물 → 이미지(동영상보다)
    → 선명한 것 → 먼저 찍은 것)로 그날의 대표 한 장을 정합니다. 사진이 있는 날만 응답에 들어갑니다.
    응답: {"days": {"2026-12-25": {"photo_id": 123, "thumb_url": "/api/photos/123/image?size=s", "rotation": 0}}}"""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    try:
        start = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
        end = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"error": "from, to 는 YYYY-MM-DD 형식이어야 합니다"}), 400
    if end < start or (end - start).days > 62:
        return jsonify({"error": "기간은 62일 이내여야 합니다"}), 400
    conn, _ = _db()
    if conn is None:
        return jsonify({"days": {}})
    try:
        person_sql, disliked_sql, low_priority_sql = _photo_day_cover_sql(conn)
        base = f"""SELECT p.id, {pix.PHOTO_DAY_SQL} AS d, {LIKED_SQL} AS liked, {disliked_sql} AS disliked,
                          {low_priority_sql} AS low_priority, {person_sql} AS has_person,
                          COALESCE(p.media_type, 'image') AS media_type, p.sharpness, p.taken_at,
                          p.format, COALESCE(p.is_animated, 0) AS is_animated, p.size_bytes,
                          {ROTATION_SQL} AS rotation, {CROP_SQL} AS crop_json, {HIGHLIGHTS_SQL} AS highlights_json
                   FROM photos p WHERE {_visibility_clause()} AND {LIVE_FILE_SQL}"""
        rows = conn.execute(
            f"""SELECT d, id, rotation, format, is_animated, size_bytes, crop_json, highlights_json FROM (
                    SELECT d, id, rotation, format, is_animated, size_bytes, crop_json, highlights_json,
                           ROW_NUMBER() OVER (PARTITION BY d ORDER BY liked DESC, disliked ASC, low_priority ASC,
                                              has_person DESC, media_type = 'video', sharpness IS NULL, sharpness DESC,
                                              taken_at, id) AS rn
                    FROM ({base}) WHERE d BETWEEN ? AND ?)
                WHERE rn = 1""", (start.isoformat(), end.isoformat())).fetchall()
        sens = "&show_sensitive=1" if _show_sensitive() else ""

        def _day_cover(r):
            sig = pix.edit_signature(r["crop_json"], r["highlights_json"])
            return {"photo_id": r["id"], "rotation": r["rotation"] or 0,
                    "format": r["format"], "is_animated": bool(r["is_animated"] or 0),
                    "size_bytes": r["size_bytes"], "edit_sig": sig,
                    "thumb_url": f"/api/photos/{r['id']}/image?size=s{sens}{f'&c={sig}' if sig else ''}"}
        return jsonify({"days": {r["d"]: _day_cover(r) for r in rows}})
    finally:
        conn.close()


@bp.route("/api/photos/day-summary/<day>", methods=["GET", "POST"])
def api_photo_day_summary(day):
    """날짜 페이지 '그날의 요약(AI)'.
    GET: 저장된 요약 읽기 (로그인한 사람 누구나).
    POST: 그날 사진들(민감 사진 제외)의 설명·태그·시각·위치를 모아 AI 로 새 요약을 만들어 저장 (관리자)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except (TypeError, ValueError):
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    if request.method == "POST" and not _auth["is_admin"]():
        return _admin_required()
    conn, _ = _db()
    if conn is None:
        return jsonify({"date": day, "summary": None, "photo_count": 0, "current_photo_count": 0,
                        "updated_at": None, "model": None, "stale": False})
    try:
        # day_summaries 표는 _db() 의 스키마 확인에서 이미 보장됩니다 (조회(GET)에서 불필요한 DDL/쓰기를 하지 않음)
        rows = _day_summary_photos(conn, day)
        current = len(rows)
        # 허용 태그 제한이 있는 비관리자에게는 그날 전체 사진 기준으로 저장된 요약 원문을 내려 주지 않습니다
        restricted = bool(_allowed_tags_sql("p"))
        if request.method == "POST":
            if not rows:
                return jsonify({"error": "이 날은 요약할 사진이 없습니다"}), 400
            cfg = photo_ai.load_ai_config()
            try:
                summary, model = photo_ai.summarize_day(cfg, day, _day_summary_material(rows), current)
            except photo_ai.LLMError as exc:
                return jsonify({"error": str(exc)}), 502
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")

            def write_summary():
                conn.execute(
                    """INSERT INTO day_summaries (date, summary, photo_count, updated_at, model) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(date) DO UPDATE SET summary = excluded.summary, photo_count = excluded.photo_count,
                           updated_at = excluded.updated_at, model = excluded.model""",
                    (day, summary, current, now, model))
                conn.commit()

            with_db_retry(conn, write_summary, immediate=True)
        out = {"date": day, "summary": None, "photo_count": current, "current_photo_count": current,
               "updated_at": None, "model": None, "stale": False}
        row = conn.execute("SELECT date, summary, photo_count, updated_at, model FROM day_summaries WHERE date = ?",
                           (day,)).fetchone()
        if row and not restricted:
            out.update(summary=row["summary"], photo_count=row["photo_count"], updated_at=row["updated_at"],
                       model=row["model"], stale=row["photo_count"] != current)
        return jsonify(out)
    finally:
        conn.close()


DAY_SUMMARY_MAX_PHOTOS = 60   # 요약 프롬프트에 넣을 사진 기록 최대 줄 수 (더 많으면 앞·뒤만)


def _day_summary_photos(conn, day):
    """하루 요약의 재료: 그날 사진들의 시각·설명·태그·위치·파일 이름. 민감 사진(SENSITIVE_SQL)은 언제나 빠집니다.
    비관리자에게 허용 사진 태그가 설정돼 있으면 그 태그가 붙은 사진만 재료로 씁니다."""
    allowed = _allowed_tags_sql("p")
    allowed_sql = f" AND {allowed}" if allowed else ""
    return conn.execute(
        f"""SELECT p.id, p.taken_at, COALESCE(p.media_type, 'image') AS media_type,
                   (SELECT a.caption FROM photo_ai a WHERE a.sha256 = p.sha256) AS caption,
                   (SELECT a.location FROM photo_ai a WHERE a.sha256 = p.sha256) AS location,
                   (SELECT GROUP_CONCAT(t.tag, ', ') FROM photo_tags t WHERE t.sha256 = p.sha256) AS tags,
                   (SELECT f.file_name FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0
                     ORDER BY f.id LIMIT 1) AS file_name
            FROM photos p
            WHERE {pix.PHOTO_DAY_SQL} = ? AND NOT {SENSITIVE_SQL} AND {_hidden_vis_sql()}{allowed_sql}
              AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
            ORDER BY p.taken_at IS NULL, p.taken_at, p.id""", (day,)).fetchall()


def _day_summary_material(rows):
    """요약 프롬프트에 넣을 사진 기록 글. 한 사진에 한 줄: "시각 · 종류 · 설명 | 태그: … | 위치: …"
    AI 설명이 아직 없는 사진은 파일 이름을 기본 정보로 넣습니다."""
    lines = []
    for r in rows:
        when = (r["taken_at"] or "")[11:16] if len(r["taken_at"] or "") >= 16 else ""
        caption = (r["caption"] or "").strip()
        tags = (r["tags"] or "").strip()
        loc = (r["location"] or "").strip()
        parts = [caption or (f"(아직 AI 설명 없음 · 파일 {r['file_name']})" if r["file_name"] else "(아직 AI 설명 없음)")]
        if tags:
            parts.append(f"태그: {tags}")
        if loc:
            parts.append(f"위치: {loc}")
        head = " · ".join(h for h in (when, "동영상" if r["media_type"] == "video" else "") if h)
        lines.append((f"{head} · " if head else "") + " | ".join(parts))
    if len(lines) > DAY_SUMMARY_MAX_PHOTOS:
        half = DAY_SUMMARY_MAX_PHOTOS // 2
        omitted = len(lines) - half * 2
        lines = lines[:half] + [f"… (가운데 사진 {omitted}장은 줄임) …"] + lines[-half:]
    return "\n".join(lines)


def _photo_day_cover_sql(conn):
    """하루씩 보기 대표 사진 정렬에 쓰는 인물·비추천 식 (photos p 별칭).
    인물 사진 신호: photo_faces 얼굴 검출 · photo_tags 사람 태그(photo_ai.PERSON_TAGS) ·
    photo_ai.raw.category 에 '인물' (photos.category 컬럼이 있는 DB면 그것도).
    없는 테이블·컬럼(예: 아직 photo_faces 가 없는 예전 DB)은 조용히 건너뜁니다."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    parts = []
    if "photo_tags" in tables:
        parts.append(f"EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.sha256 = p.sha256 "
                     f"AND LOWER(pt.tag) IN ({_PERSON_TAG_SQL_LIST}))")
    if "photo_faces" in tables:
        parts.append("EXISTS (SELECT 1 FROM photo_faces pfc WHERE pfc.sha256 = p.sha256)")
    if "photo_ai" in tables:
        try:
            conn.execute("SELECT json_valid('{}')").fetchone()
            parts.append("EXISTS (SELECT 1 FROM photo_ai pai WHERE pai.sha256 = p.sha256 AND ("
                         "CASE WHEN json_valid(pai.raw) THEN CAST(json_extract(pai.raw, '$.category') AS TEXT) ELSE '' END"
                         ") LIKE '%인물%')")
        except sqlite3.OperationalError:   # JSON1 이 없는 아주 오래된 SQLite
            parts.append("EXISTS (SELECT 1 FROM photo_ai pai WHERE pai.sha256 = p.sha256 "
                         "AND pai.raw LIKE '%\"category\"%인물%')")
    photo_cols = {r[1] for r in conn.execute("PRAGMA table_info(photos)")}
    if "category" in photo_cols:
        parts.append("COALESCE(p.category, '') LIKE '%인물%'")
    person_sql = "(" + " OR ".join(parts) + ")" if parts else "0"
    flag_cols = ({r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
                 if "photo_flags" in tables else set())
    disliked_sql = DISLIKED_SQL if "disliked" in flag_cols else "0"
    low_priority_sql = LOW_PRIORITY_SQL if "low_priority" in flag_cols else "0"
    return person_sql, disliked_sql, low_priority_sql


@bp.route("/api/photos/days")
def api_photo_days():
    """하루씩 보기: 날짜마다 대표 사진 한 장과 그날 사진 수.
    ?page=1&per_page=70&sort=taken_asc (기본: 오래된 날짜부터, 1월→12월) · ?sort=taken_desc (최신 날짜부터)
    · ?year=YYYY (그 해만; 없음·빈 값·all이면 모든 해) · ?month=YYYY-MM 또는 MM (그 달만; 하루씩 보기 기본 이번 달 이동).
    사진 목록과 같은 필터를 씁니다. 대표 사진은 좋아요 → 인물 사진 → 사진(동영상보다) → 선명한 것 → 먼저 찍은 것 순
    (비추천 사진과 폴더 규칙으로 우선순위를 낮춘 사진은 뒤로). 응답의 years 는 고를 수 있는 연도 목록(내림차순)입니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    denied = _hidden_forbidden()
    if denied:
        return denied
    denied = _sensitive_forbidden()
    if denied:
        return denied
    denied = _missing_forbidden()
    if denied:
        return denied
    conn, cfg = _db()
    if conn is None:
        return jsonify({"days": [], "total": 0, "years": []})
    try:
        page = max(1, request.args.get("page", 1, type=int))
        per_page = min(140, max(7, request.args.get("per_page", 70, type=int)))
        year = (request.args.get("year") or "").strip()
        year = year if re.fullmatch(r"\d{4}", year) else ""   # 네 자리 연도만 인정 (빈 값·all·잘못된 값은 모든 해)
        visibility = [_visibility_clause()]
        if not _filters_missing():
            visibility.append(LIVE_FILE_SQL)
        where, params = _filters(ignore_year=True, ignore_month=True, conn=conn, cfg=cfg)
        where += visibility
        if year:
            where.append(f"substr({pix.PHOTO_DAY_SQL}, 1, 4) = ?")
            params.append(year)
        # 달 필터: 하루씩 보기 달 이동은 month=YYYY-MM, 그리드와 같은 month=MM 도 받습니다.
        # 사진 날짜(PHOTO_DAY_SQL — 촬영일이 없으면 파일 이름·수정일로 짐작한 날) 기준이라 촬영일 없는 사진도 빠지지 않습니다.
        month = (request.args.get("month") or "").strip()
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
            where.append(f"substr({pix.PHOTO_DAY_SQL}, 1, 7) = ?")
            params.append(month)
        elif re.fullmatch(r"\d{1,2}", month) and 1 <= int(month) <= 12:
            where.append(f"substr({pix.PHOTO_DAY_SQL}, 6, 2) = ?")
            params.append(month.zfill(2))
        # 기본은 오래된 날짜부터(1월→최신) — ?sort=taken_desc 를 명시했을 때만 최신 날짜부터
        direction = "DESC" if request.args.get("sort") == "taken_desc" else "ASC"
        # 연도 선택지: 연도·달 필터만 빼고 같은 가시성·다른 필터 조건으로 사진이 있는 해
        year_where, year_params = _filters(ignore_year=True, ignore_month=True, conn=conn, cfg=cfg)
        year_where += visibility
        year_rows = conn.execute(
            f"""SELECT DISTINCT substr(d, 1, 4) AS y FROM (
                    SELECT {pix.PHOTO_DAY_SQL} AS d FROM photos p WHERE {" AND ".join(year_where)})
                WHERE d IS NOT NULL ORDER BY y DESC""", year_params).fetchall()
        years = [int(r["y"]) for r in year_rows if r["y"] and str(r["y"]).isdigit()]
        person_sql, disliked_sql, low_priority_sql = _photo_day_cover_sql(conn)
        base = f"""SELECT p.id, {pix.PHOTO_DAY_SQL} AS d, {LIKED_SQL} AS liked, {disliked_sql} AS disliked,
                          {low_priority_sql} AS low_priority,
                          {person_sql} AS has_person, COALESCE(p.media_type, 'image') AS media_type,
                          p.sharpness, p.taken_at, p.format, COALESCE(p.is_animated, 0) AS is_animated,
                          p.size_bytes, {ROTATION_SQL} AS rotation, {CROP_SQL} AS crop_json, {HIGHLIGHTS_SQL} AS highlights_json
                   FROM photos p WHERE {" AND ".join(where)}"""
        total = conn.execute(f"SELECT COUNT(DISTINCT d) FROM ({base}) WHERE d IS NOT NULL", params).fetchone()[0]
        rows = conn.execute(
            f"""SELECT d, count, id, rotation, media_type, format, is_animated, size_bytes, crop_json, highlights_json FROM (
                    SELECT d, id, rotation, media_type, format, is_animated, size_bytes, crop_json, highlights_json,
                           COUNT(*) OVER (PARTITION BY d) AS count,
                           ROW_NUMBER() OVER (PARTITION BY d ORDER BY liked DESC, disliked ASC, low_priority ASC,
                                              has_person DESC, media_type = 'video', sharpness IS NULL, sharpness DESC,
                                              taken_at, id) AS rn
                    FROM ({base}) WHERE d IS NOT NULL)
                WHERE rn = 1 ORDER BY d {direction} LIMIT ? OFFSET ?""",
            params + [per_page, (page - 1) * per_page]).fetchall()
        return jsonify({"total": total, "page": page, "per_page": per_page, "years": years,
                        "days": [{"date": r["d"], "count": r["count"], "cover": r["id"], "rotation": r["rotation"] or 0,
                                  "video": r["media_type"] == "video", "format": r["format"],
                                  "is_animated": bool(r["is_animated"] or 0), "size_bytes": r["size_bytes"],
                                  "edit_sig": pix.edit_signature(r["crop_json"], r["highlights_json"])}
                                 for r in rows]})
    finally:
        conn.close()


def _tags_heavy(conn):
    """태그별 보기 집계 (무거운 부분). 표시(좋아요·우선순위)는 상관 EXISTS 대신 LEFT JOIN 으로 붙입니다."""
    vis = _vis_join_clause("fl")
    live = "EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)"
    rows = conn.execute(
        f"""SELECT tag, count, user, cover, cover_format, cover_animated FROM (
                SELECT t.tag, COUNT(*) OVER w AS count, MAX(t.source = 'user') OVER w AS user, p.id AS cover,
                       p.format AS cover_format, COALESCE(p.is_animated, 0) AS cover_animated,
                       ROW_NUMBER() OVER (PARTITION BY t.tag ORDER BY COALESCE(fl.liked, 0) DESC,
                                          COALESCE(fl.low_priority, 0) ASC,
                                          p.taken_at IS NULL, p.taken_at DESC, p.id DESC) AS rn
                FROM photo_tags t JOIN photos p ON p.sha256 = t.sha256
                LEFT JOIN photo_flags fl ON fl.sha256 = t.sha256
                WHERE {vis} AND {live}
                WINDOW w AS (PARTITION BY t.tag))
            WHERE rn = 1 ORDER BY count DESC, tag""").fetchall()
    return [{"tag": r["tag"], "count": r["count"], "user": bool(r["user"]), "cover": r["cover"],
             "cover_format": r["cover_format"], "cover_animated": bool(r["cover_animated"] or 0)}
            for r in rows]


@bp.route("/api/photos/tags")
def api_photo_tags():
    """태그별 보기: 태그마다 사진 수, 표지 사진(좋아요 → 최근 촬영 순), 내가 붙인 태그인지.
    같은 가시성(관리자·민감·숨김 보기 여부)과 같은 내용이면 캐시한 결과를 돌려줍니다(동시 요청은 한 번만 계산)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"tags": []})
    try:
        key = (str(cfg.get("db_path")), _visibility_clause(), _data_stamp(conn, cfg.get("db_path")))
        tags = _cached_or_compute(_tags_cache, _tags_lock, _tags_inflight, key,
                                  TAGS_TTL, TAGS_KEEP, lambda: _tags_heavy(conn))
        return jsonify({"tags": tags})
    finally:
        conn.close()


@bp.route("/api/photos/folders")
def api_photo_folders():
    """사진이 바로 들어 있는 폴더 목록: 사진 수, 촬영 기간, 표지 사진."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"folders": []})
    try:
        allowed = _visible_live_ids(conn)
        folders = {}
        for r in conn.execute(
                """SELECT f.photo_id, f.media_id, m.name, f.rel_path, p.taken_at, p.sharpness, {liked} AS liked,
                          {low_priority} AS low_priority, p.format, COALESCE(p.is_animated, 0) AS is_animated,
                          p.size_bytes
                   FROM photo_files f JOIN media m ON m.id = f.media_id JOIN photos p ON p.id = f.photo_id
                   WHERE f.missing = 0""".format(liked=LIKED_SQL, low_priority=LOW_PRIORITY_SQL)):
            if r["photo_id"] not in allowed:
                continue
            key = (r["media_id"], pix.folder_of(r["rel_path"]))
            f = folders.get(key)
            if f is None:
                f = folders[key] = {"key": f"{key[0]}:{key[1]}", "media": r["name"], "dir": key[1], "ids": set(),
                                    "first": None, "last": None, "cover": None, "cover_score": None,
                                    "cover_format": None, "cover_animated": 0, "cover_size_bytes": None}
            if r["photo_id"] in f["ids"]:
                continue
            f["ids"].add(r["photo_id"])
            t = r["taken_at"]
            if t:
                f["first"] = min(f["first"] or t, t)
                f["last"] = max(f["last"] or t, t)
            # 표지: 좋아요한 사진 우선, 그다음 우선순위 낮춤이 아닌 사진, 그다음 가장 선명한 사진
            score = (1 if r["liked"] else 0, 0 if r["low_priority"] else 1, r["sharpness"] or 0)
            if f["cover_score"] is None or score > f["cover_score"]:
                f["cover"], f["cover_score"] = r["photo_id"], score
                f["cover_format"], f["cover_animated"], f["cover_size_bytes"] = r["format"], r["is_animated"] or 0, r["size_bytes"]
        out = [{"key": f["key"], "media": f["media"], "dir": f["dir"], "count": len(f["ids"]),
                "first": f["first"], "last": f["last"], "cover": f["cover"],
                "cover_format": f["cover_format"], "cover_animated": bool(f["cover_animated"]),
                "cover_size_bytes": f["cover_size_bytes"]} for f in folders.values()]
        out.sort(key=lambda x: (x["media"], x["dir"]))
        return jsonify({"folders": out})
    finally:
        conn.close()


def _folder_overlap_pairs(conn, limit=30):
    """겹치는 폴더 목록 + 화면이 쓰는 a_key · b_key."""
    pairs = pix.folder_overlaps(conn, _visible_live_ids(conn), limit=limit)
    for p in pairs:
        p["a_key"], p["b_key"] = f"{p['media_id']}:{p['a']}", f"{p['media_id']}:{p['b']}"
    return pairs


@bp.route("/api/photos/folder-overlaps")
def api_photo_folder_overlaps():
    """같은 사진을 많이 함께 가진 폴더 쌍 (폴더째 복사된 경우를 찾기 위함)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"pairs": []})
    try:
        limit = min(200, request.args.get("limit", 30, type=int))
        return jsonify({"pairs": _folder_overlap_pairs(conn, limit)})
    finally:
        conn.close()


@bp.route("/api/photos/folder-overlaps/recheck", methods=["POST"])
def api_photo_folder_overlaps_recheck():
    """겹치는 폴더 다시 확인 (관리자). body: {media_id, dirs: [a, b], limit?: 30}

    지정한 폴더들의 DB photo_files(missing = 0) 행만 stat() 으로 실시간 존재 확인합니다.
    · 매체가 연결되어 있지 않으면 아무것도 바꾸지 않고 409 media_unmounted 로 거부합니다.
    · FileNotFoundError(또는 중간 폴더 없음)인 것만 missing = 1 로 표시합니다 —
      PermissionError 같은 다른 OSError 는 건드리지 않습니다 (데이터 사고 방지).
    · 갱신된 missing 건수(newly_missing)와 최신 folder_overlaps 결과(pairs)를 돌려줍니다.
    """
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        media_id = int(body.get("media_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "media_id 가 필요합니다"}), 400
    raw_dirs = body.get("dirs")
    if not isinstance(raw_dirs, list) or not raw_dirs:
        return jsonify({"error": "dirs 가 필요합니다 (폴더 목록)"}), 400
    dirs = []
    for d in raw_dirs:
        if not isinstance(d, str):
            return jsonify({"error": "dirs 는 폴더 경로(문자열) 목록이어야 합니다"}), 400
        clean = d.strip("/")
        if clean not in dirs:
            dirs.append(clean)
    if not dirs:
        return jsonify({"error": "dirs 가 필요합니다 (폴더 목록)"}), 400
    try:
        limit = int(body.get("limit", request.args.get("limit", 30)))
    except (TypeError, ValueError):
        limit = 30
    limit = max(1, min(200, limit))
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        mrow = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        if mrow is None:
            return jsonify({"error": "매체를 찾을 수 없습니다"}), 404
        media_name = mrow["name"]
        media_ok = (_media_connected_map(cfg, [media_name], fresh=True) if cfg is not None
                    else {media_name: True})
        root = _media_root(cfg, mrow) if media_ok.get(media_name, True) else None
        if not media_ok.get(media_name, True) or root is None:
            return jsonify({"error": "매체가 연결되어 있지 않아 다시 확인하지 않았습니다. 매체를 다시 연결한 뒤 다시 시도해 주세요.",
                            "code": "media_unmounted", "media_id": media_id}), 409
        rows = conn.execute(
            "SELECT id, rel_path FROM photo_files WHERE media_id = ? AND missing = 0", (media_id,)).fetchall()
        dir_set = set(dirs)
        targets, absent_ids = [], []
        for r in rows:
            if pix.folder_of(r["rel_path"]) not in dir_set:
                continue
            targets.append(r["id"])
            if _file_absent_on_disk(root, r["rel_path"]) == "absent":
                absent_ids.append(r["id"])
        if absent_ids:
            for chunk in _chunks(absent_ids):
                def mark_missing(chunk=chunk):
                    conn.execute(
                        f"UPDATE photo_files SET missing = 1 WHERE missing = 0 AND id IN ({','.join('?' * len(chunk))})",
                        chunk)
                    conn.commit()
                with_db_retry(conn, mark_missing, immediate=True)
            _invalidate_caches()
        pairs = _folder_overlap_pairs(conn, limit)
        return jsonify({"ok": True, "success": True, "media_id": media_id, "dirs": dirs,
                        "checked": len(targets), "newly_missing": len(absent_ids), "pairs": pairs})
    except sqlite3.Error as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return _db_busy_response(exc)
    finally:
        conn.close()


@bp.route("/api/photos/cleanup/folder", methods=["POST"])
def api_cleanup_folder():
    """폴더 단위 중복 정리 (관리자). body: {media_id, keep_dir, remove_dir}
    remove_dir 바로 아래 파일 중 keep_dir 에 같은 사진(SHA-256)이 실제로 있는 파일만 정리함으로 옮깁니다.
    remove_dir 에만 있는 사진은 그대로 둡니다."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    try:
        media_id = int(body.get("media_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "media_id 가 필요합니다"}), 400
    keep_dir = str(body.get("keep_dir") or "").strip("/")
    remove_dir = str(body.get("remove_dir") or "").strip("/")
    if keep_dir == remove_dir:
        return jsonify({"error": "남길 폴더와 정리할 폴더가 같습니다"}), 400
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        files = conn.execute("SELECT id, photo_id, rel_path FROM photo_files WHERE media_id = ? AND missing = 0",
                             (media_id,)).fetchall()
        keep_by_photo = {}
        for f in files:
            if pix.folder_of(f["rel_path"]) == keep_dir:
                keep_by_photo.setdefault(f["photo_id"], f["rel_path"])
        media_row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        root = _media_root(cfg, media_row) if media_row else None
        if root is None:
            return jsonify({"error": "매체가 연결되어 있지 않습니다"}), 409
        remove, kept, no_keeper = [], {}, 0
        for f in files:
            if pix.folder_of(f["rel_path"]) != remove_dir or f["photo_id"] not in keep_by_photo:
                continue
            keep_rel = keep_by_photo[f["photo_id"]]
            if not (root / keep_rel).is_file():  # 남길 쪽 파일이 실제로 있어야 정리
                no_keeper += 1
                continue
            remove.append(f["id"])
            kept[f["photo_id"]] = (f["photo_id"], keep_rel)
        if not remove:
            return jsonify({"success": True, "moved": 0, "skipped": [], "batch": None})
        batch = pix.new_batch("duplicate")
        res = pix.trash_files(conn, cfg, remove, "duplicate", batch, kept)
        res["skipped"] += [("(남길 폴더에 파일이 없음)", f"{no_keeper}개")] if no_keeper else []
        return _cleanup_result(res, batch)
    finally:
        conn.close()


# ---------------------------------------------------------------- 동영상 재생

PLAYABLE_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}


@bp.route("/api/photos/<int:photo_id>/video")
def api_photo_video(photo_id):
    """동영상 원본을 그대로 보냅니다 (Range 요청 지원으로 탐색 가능). download=1 이면 내려받기.
    .mov 는 대부분 H.264/HEVC MP4 와 같은 구조라 video/mp4 로 보내야 브라우저가 재생을 시도합니다."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, cfg = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None or row["media_type"] != "video":
            return jsonify({"error": "not found"}), 404
        src = _source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        download = request.args.get("download") == "1"
        mime = PLAYABLE_VIDEO.get(src.suffix.lower(), row["mime_type"] or "application/octet-stream")
        try:
            resp = send_file(src, mimetype=mime, conditional=True, as_attachment=download, download_name=src.name)
        except OSError:
            return jsonify({"error": "동영상 파일을 읽지 못했습니다"}), 404
        resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=3600"
        return resp
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/subtitle.vtt")
def api_photo_subtitle(photo_id):
    """음성 인식 자막 (WebVTT)."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None or not row["subtitle"]:
            return jsonify({"error": "not found"}), 404
        resp = Response(photo_stt.subtitle_to_vtt(row["subtitle"]), mimetype="text/vtt")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


# ---------------------------------------------------------------- 동영상 호환 변환 (요청 시)
# 브라우저가 못 여는 동영상은 처음 볼 때 라즈베리파이가 H.264 로 변환합니다 (한 번에 하나, 결과는 캐시).
# 대부분은 매일 스캔이 미리 변환해 두므로 바로 재생됩니다.

_compat_jobs = {}            # sha256 -> {"progress": 0~1, "error": str|None, "state": queued|converting|error}
_compat_lock = threading.Lock()
_compat_worker = threading.Semaphore(1)


def _run_compat_job(sha, src, duration):
    def progress(v):
        _compat_jobs[sha]["progress"] = round(v, 3)
    with _compat_worker:
        _compat_jobs[sha]["state"] = "converting"
        try:
            pix.transcode_compat(src, pix.compat_path(sha), duration, progress)
            with _compat_lock:
                _compat_jobs.pop(sha, None)
        except Exception as exc:
            _compat_jobs[sha].update(state="error", error=str(exc)[:200])


def _compat_row(photo_id):
    conn, cfg = _db()
    if conn is None:
        return None, None, None
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None or row["media_type"] != "video":
            return None, None, None
        return row, _source_path(conn, cfg, photo_id), cfg
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/video/compat/status")
def api_photo_video_compat_status(photo_id):
    """변환본 상태. 없으면 변환을 시작합니다. {ready, state, progress, error}"""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    row, src, _ = _compat_row(photo_id)
    if row is None:
        return jsonify({"error": "not found"}), 404
    return _compat_status(row["sha256"], src, row["duration"])


def _compat_status(sha, src, duration):
    if pix.compat_path(sha).exists():
        return jsonify({"ready": True, "state": "ready", "progress": 1})
    with _compat_lock:
        job = _compat_jobs.get(sha)
        if job is None or (job["state"] == "error" and request.args.get("retry") == "1"):
            if src is None:
                return jsonify({"ready": False, "state": "error", "error": "원본이 있는 매체가 연결되어 있지 않습니다"})
            job = _compat_jobs[sha] = {"state": "queued", "progress": 0, "error": None}
            threading.Thread(target=_run_compat_job, args=(sha, src, duration), daemon=True).start()
    return jsonify({"ready": False, **job})


@bp.route("/api/photos/<int:photo_id>/video/compat")
def api_photo_video_compat(photo_id):
    """H.264 변환본 재생 (Range 지원). 아직 없으면 404 — 먼저 /compat/status 로 변환을 시작하세요."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    row, _, _ = _compat_row(photo_id)
    if row is None:
        return jsonify({"error": "not found"}), 404
    path = pix.compat_path(row["sha256"])
    if not path.exists():
        return jsonify({"error": "변환본이 아직 없습니다"}), 404
    resp = send_file(path, mimetype="video/mp4", conditional=True)
    # 변환본은 내용(sha)이 바뀌면 다른 파일이 됩니다 (동영상 자르기로 원본이 교체되면 새 sha 로 새로 변환).
    # 예전처럼 max-age=3600 을 주면 같은 URL(?x=1)로 옛 변환본이 캐시에서 재생되거나 206 구간이 섞이므로,
    # 캐시하지 않게 하고 프런트는 URL 에 &s=<sha 앞 16자> 를 붙여 새 파일임을 구분합니다.
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------- ✂️ 동영상 실제 자르기 (관리자, 용량 줄이기)
# 비파괴 크롭과 달리 원본 파일을 실제로 잘라 용량을 줄입니다.
#  · mode=copy(기본): -c copy 무손실·고속 (키프레임 경계에서 시작하므로 몇 초 오차가 있을 수 있음)
#  · mode=reencode: libx264 · aac · crf 23 · preset veryfast (정확한 초 단위, 시간이 오래 걸림)
#  · target=replace(기본): 기존 원본을 정리함(.photo_trash/<YYYYMMDD-HHMMSS-trim>/)으로 옮겨 보관한 뒤
#    잘린 파일을 원래 자리에 원자적으로 배치합니다. 심볼릭 링크(linked_roots)면 실제 대상 파일을 바꾸고 링크는 그대로 둡니다.
#  · target=new: 원본과 같은 폴더에 <이름>_trim<확장자> 로 저장하고 새 사진(동영상) 행으로 인덱싱합니다.
TRIM_MODES = ("copy", "reencode")
TRIM_TARGETS = ("replace", "new")
TRIM_TOLERANCE = 0.25          # 끝 시각이 영상 길이를 아주 조금 넘게 들어온 경우(반올림·재생 위치) 허용
TRIM_MIN_REST = 0.05           # 남는 구간이 이보다 짧으면 거절
TRIM_COPY_TIMEOUT = 900        # 초 — 무손실 고속 자르기
TRIM_REENCODE_TIMEOUT = 3600   # 초 — 다시 인코딩(라즈베리파이에서 긴 영상은 시간이 걸림)
TRIM_TEMP_MARK = ".trimtmp-"   # 같은 폴더 임시 파일 이름 표식 (photo_index.iter_files 가 스캔에서 건너뜀)
# 재인코딩(h264+aac) 결과를 담을 수 있는 컨테이너만 허용합니다 (webm·wmv·mpg 등은 copy 만)
TRIM_REENCODE_EXTS = {".mp4", ".m4v", ".mov", ".3gp", ".mkv", ".avi"}
_trim_lock = threading.Lock()
_trim_busy = set()             # 지금 자르고 있는 photo_id — 같은 동영상 중복 요청을 409 로 막습니다


def _trim_size_text(size):
    return f"{max(0, int(size or 0)) / 1e6:.1f}MB"


def _probe_video_duration(path):
    """ffprobe 로 영상 스트림·실제 길이(초)를 확인합니다. 동영상이 아니거나 못 읽으면 ValueError."""
    info = pix.ffprobe(str(path))
    if not info:
        raise ValueError("동영상 정보를 읽지 못했습니다 (손상되었거나 지원하지 않는 형식)")
    video = next((s for s in (info.get("streams") or []) if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError("동영상 스트림이 없는 파일입니다")
    duration = None
    for cand in ((info.get("format") or {}).get("duration"), video.get("duration")):
        try:
            duration = float(cand)
            break
        except (TypeError, ValueError):
            continue
    if not duration or not math.isfinite(duration) or duration <= 0:
        raise ValueError("동영상 길이를 확인하지 못했습니다")
    return duration, info


def _trim_finite_number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 는 숫자여야 합니다")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} 는 유한한 숫자여야 합니다")
    return v


def _validate_trim_range(start_raw, end_raw, duration):
    """요청한 구간 검사. ({"start", "end"}, None) 또는 (None, 오류 메시지)."""
    try:
        start = _trim_finite_number(start_raw, "start_sec")
        end = _trim_finite_number(end_raw, "end_sec")
    except ValueError as exc:
        return None, str(exc)
    if start < 0:
        return None, "시작 시각은 0 이상이어야 합니다"
    if end <= start:
        return None, "끝 시각은 시작 시각보다 커야 합니다"
    if start >= duration - TRIM_MIN_REST:
        return None, f"시작 시각({start:.2f}초)이 영상 길이({duration:.2f}초) 안에 들어오지 않습니다"
    if end > duration + TRIM_TOLERANCE:
        return None, f"끝 시각({end:.2f}초)이 영상 길이({duration:.2f}초)를 넘습니다"
    end = min(end, duration)
    if end - start < TRIM_MIN_REST:
        return None, "남겨 둘 구간이 너무 짧습니다"
    return {"start": round(start, 3), "end": round(end, 3), "duration": duration}, None


def _trim_pick_file(conn, cfg, photo_id):
    """자르기 대상이 될 살아 있는 원본 파일 하나 (/video 재생과 같은 순서 — 깨어 있는 매체 먼저).
    반환: {file, root, link_path, actual} 또는 None."""
    rows = conn.execute(
        """SELECT f.id AS file_id, f.photo_id, f.media_id, f.rel_path, f.file_name, f.extension,
                  f.size_bytes AS file_size, f.modified_at, f.missing, m.name AS name
           FROM photo_files f JOIN media m ON m.id = f.media_id
           WHERE f.photo_id = ? AND f.missing = 0""", (photo_id,)).fetchall()
    if not rows:
        return None
    try:
        ordered = pix.awake_first(rows, (cfg or {}).get("media") or [])
    except (OSError, ValueError):
        ordered = rows
    for f in ordered:
        root = _media_root(cfg, f)
        if root is None:
            continue
        try:
            link_path = root / f["rel_path"]
            actual = _media_file_path(root, f["rel_path"], cfg)
        except (OSError, ValueError):
            continue
        if actual is None:
            continue
        return {"file": f, "root": root, "link_path": link_path, "actual": actual}
    return None


def _trim_trash_base(root, actual, cfg):
    """원본이 실제로 있는 파일시스템 기준 루트와 그 안의 상대 경로.
    심볼릭 링크면 링크를 따라간 linked_roots 안이 기준이 됩니다 (다른 디스크로 복사하지 않게)."""
    if root in actual.parents:
        return root, actual.relative_to(root)
    for lr in _linked_roots(cfg):
        if lr in actual.parents:
            return lr, actual.relative_to(lr)
    return None, None


def _trim_ffmpeg_cmd(src, dst, start, end, mode, ext):
    """ffmpeg 명령 (인자 리스트만 — 셸을 거치지 않아 경로·시간 값으로 명령을 넣을 수 없습니다)."""
    span = max(float(end) - float(start), 0.001)
    # 오디오는 첫 트랙(0:a:0)만 복사합니다. 아이폰 공간음향(APAC)처럼 브라우저가 못 읽는 두 번째 트랙까지
    # 0:a? 로 복사하면 시작 시각이 0인 트랙이 섞여 빈 edit(elst)와 타임스탬프 밀림(start_time>0)이 생깁니다.
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-y", "-ss", f"{float(start):.3f}", "-i", str(src),
           "-t", f"{span:.3f}", "-map", "0:v:0?", "-map", "0:a:0?", "-map_metadata", "0"]
    if mode == "reencode":
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
    if ext in (".mp4", ".m4v", ".mov", ".3gp"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(dst))
    return cmd


def _trim_verify_output(path):
    """잘린 결과 검증: 존재·크기 > 0·동영상 스트림·길이 > 0. (duration, info) 또는 ValueError."""
    try:
        st = path.stat()
    except OSError:
        raise ValueError("잘린 파일이 만들어지지 않았습니다")
    if st.st_size <= 0:
        raise ValueError("잘린 파일이 비어 있습니다")
    return _probe_video_duration(path)


def _trim_new_dest(conn, root, file_row, ext):
    """target=new: 원본과 같은 폴더의 고유한 새 파일 이름(<이름>_trim<확장자>)과 경로."""
    rel = file_row["rel_path"]
    folder, _, name = rel.rpartition("/")
    stem = Path(name).stem
    base_dir = (root / folder) if folder else root
    like = f"{folder}/%" if folder else "%"
    taken = {r[0] for r in conn.execute(
        "SELECT rel_path FROM photo_files WHERE media_id = ? AND rel_path LIKE ?", (file_row["media_id"], like))}
    for n in range(1, 1000):
        suffix = "_trim" if n == 1 else f"_trim{n}"
        fname = f"{stem}{suffix}{ext}"
        rel_new = f"{folder}/{fname}" if folder else fname
        target = base_dir / fname
        if rel_new in taken or os.path.lexists(target):
            continue
        return rel_new, target
    raise ValueError("새 파일 이름을 만들지 못했습니다")


def _trim_move_voice_notes(conn, old_sha, new_sha):
    """내용(sha256)이 바뀐 사진의 음성 메모 기록·파일 폴더를 새 내용으로 옮깁니다 (있을 때만)."""
    try:
        conn.execute("UPDATE photo_voice_notes SET sha256 = ? WHERE sha256 = ?", (new_sha, old_sha))
    except sqlite3.Error:
        return
    try:
        old_dir = Path(PHOTO_VOICE_ROOT).resolve() / _voice_sha_dir(old_sha)
        new_dir = Path(PHOTO_VOICE_ROOT).resolve() / _voice_sha_dir(new_sha)
        if old_dir.is_dir() and not new_dir.exists():
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old_dir, new_dir)
    except OSError:
        pass


@bp.route("/api/photos/<int:photo_id>/trim", methods=["POST"])
def api_photo_trim(photo_id):
    """✂️ 동영상 실제 자르기 (관리자 전용).
    body: {start_sec: float>=0, end_sec: float>start_sec(영상 길이 이내), mode?: "copy"|"reencode", target?: "replace"|"new"}
    반환: ok · photo_id · mode · target · old_size · new_size · saved_bytes · old_duration · new_duration ·
          start_sec · end_sec · (replace) trash_rel_path · trash_batch · (new) new_rel_path · old_photo_id"""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    mode = body.get("mode", "copy")
    target = body.get("target", "replace")
    if mode not in TRIM_MODES:
        return jsonify({"error": "mode 는 copy(고속 무손실) 또는 reencode(정확한 재인코딩) 여야 합니다", "code": "bad_mode"}), 400
    if target not in TRIM_TARGETS:
        return jsonify({"error": "target 은 replace(원본 교체) 또는 new(새 파일) 여야 합니다", "code": "bad_target"}), 400
    with _trim_lock:
        if photo_id in _trim_busy:
            return jsonify({"error": "이 동영상은 이미 자르는 중입니다. 끝날 때까지 기다려 주세요.", "code": "trim_busy"}), 409
        _trim_busy.add(photo_id)
    tmp = None
    try:
        conn, cfg = _db()
        if conn is None:
            return jsonify({"error": "photo index DB가 없습니다"}), 404
        try:
            row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
            if row is None:
                return jsonify({"error": "not found"}), 404
            if row["media_type"] != "video":
                return jsonify({"error": "동영상만 자를 수 있습니다", "code": "not_video"}), 400
            picked = _trim_pick_file(conn, cfg, photo_id)
            if picked is None:
                return jsonify({"error": "원본 파일이 있는 매체가 연결되어 있지 않습니다", "code": "source_unavailable"}), 409
            f, root, link_path, src = picked["file"], picked["root"], picked["link_path"], picked["actual"]
            ext = (Path(f["rel_path"]).suffix or src.suffix).lower()
            if mode == "reencode" and ext not in TRIM_REENCODE_EXTS:
                return jsonify({"error": f"{ext or '이'} 형식은 정확한 재인코딩 자르기를 지원하지 않습니다. 고속 무손실을 이용해 주세요.",
                                "code": "unsupported_reencode"}), 400
            try:
                real_duration, _info = _probe_video_duration(src)
            except ValueError as exc:
                return jsonify({"error": str(exc), "code": "probe_failed"}), 400
            rng, err = _validate_trim_range(body.get("start_sec"), body.get("end_sec"), real_duration)
            if err:
                return jsonify({"error": err, "code": "bad_range"}), 400
            try:
                old_stat = src.stat()
            except OSError as exc:
                return jsonify({"error": f"원본 파일을 읽지 못했습니다: {exc}", "code": "source_unavailable"}), 409
            old_size = old_stat.st_size
            old_sha = row["sha256"]
            old_duration = row["duration"] or real_duration
            # 출력 위치: replace 는 원본과 같은 디렉토리(심볼릭 링크면 실제 대상의 디렉토리), new 는 보이는 폴더
            if target == "replace":
                dest = src
                final_name = dest.name
            else:
                try:
                    new_rel_path, dest = _trim_new_dest(conn, root, f, ext)
                except ValueError as exc:
                    return jsonify({"error": str(exc), "code": "name_unavailable"}), 409
                final_name = dest.name
            tmp = dest.parent / f"{Path(final_name).stem}{TRIM_TEMP_MARK}{uuid.uuid4().hex[:8]}{ext}"
            cmd = _trim_ffmpeg_cmd(src, tmp, rng["start"], rng["end"], mode, ext)
            try:
                res = subprocess.run(cmd, capture_output=True,
                                     timeout=TRIM_COPY_TIMEOUT if mode == "copy" else TRIM_REENCODE_TIMEOUT)
            except subprocess.TimeoutExpired:
                return jsonify({"error": "자르는 시간이 너무 오래 걸려 중단했습니다. 더 짧은 구간이나 고속 무손실로 다시 시도해 주세요.",
                                "code": "timeout"}), 504
            except OSError as exc:
                return jsonify({"error": f"ffmpeg 를 실행하지 못했습니다: {exc}", "code": "ffmpeg_unavailable"}), 500
            if res.returncode != 0 or not tmp.exists():
                err_text = (res.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                return jsonify({"error": f"동영상을 자르지 못했습니다: {err_text or 'ffmpeg 실패'}", "code": "ffmpeg_failed"}), 422
            try:
                new_duration, _ = _trim_verify_output(tmp)
            except ValueError as exc:
                return jsonify({"error": f"잘린 파일을 확인하지 못했습니다: {exc}", "code": "verify_failed"}), 422
            new_meta = pix.analyze_video(tmp, ext)
            if new_meta.get("error"):
                return jsonify({"error": f"잘린 파일을 해석하지 못했습니다: {new_meta['error']}", "code": "verify_failed"}), 422
            new_size = tmp.stat().st_size
            new_sha = pix.sha256_file(tmp)
            # 원본의 수정 시각을 보존 → 수정일·file_day 기준 날짜가 바뀌지 않고 다음 스캔도 '변경 없음'으로 넘어갑니다
            try:
                os.utime(tmp, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            except OSError:
                pass
            mode_label = "고속 무손실" if mode == "copy" else "정확한 재인코딩"
            saved = old_size - new_size
            new_dur_round = round(float(new_duration), 2)

            if target == "replace":
                trash_base, rel_from_base = _trim_trash_base(root, src, cfg)
                if trash_base is None:
                    return jsonify({"error": "원본 파일이 허용된 매체 안에 있지 않아 보관할 수 없습니다", "code": "trash_unavailable"}), 409
                batch = pix.new_batch("trim")
                if (trash_base / pix.TRASH_DIR / batch).exists():
                    batch = f"{batch}-{uuid.uuid4().hex[:4]}"
                trash_rel = f"{pix.TRASH_DIR}/{batch}/{rel_from_base.as_posix()}"
                trash_abs = trash_base / trash_rel
                moved = False
                try:
                    trash_abs.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(src, trash_abs)   # 같은 파일시스템 안 이동(즉시·원자적)
                    moved = True
                    os.replace(tmp, src)        # 잘린 파일을 원래 자리에 원자적으로 배치
                    tmp = None
                except OSError as exc:
                    if moved and not src.exists():
                        try:
                            os.rename(trash_abs, src)   # 되돌리기 — 원본을 제자리에
                        except OSError:
                            pass
                    return jsonify({"error": f"파일을 바꾸지 못했습니다: {exc}", "code": "replace_failed"}), 500

                result = {}
                subtitle_reset = False

                def apply_replace():
                    nonlocal subtitle_reset
                    now = pix.now_iso()
                    same = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (new_sha,)).fetchone()
                    other_file = conn.execute(
                        "SELECT 1 FROM photo_files WHERE photo_id = ? AND id != ? LIMIT 1",
                        (photo_id, f["file_id"])).fetchone() is not None
                    tech = {"size_bytes": new_size, "duration": new_dur_round,
                            "video_codec": new_meta.get("video_codec") or row["video_codec"],
                            "width": new_meta.get("width") or row["width"],
                            "height": new_meta.get("height") or row["height"]}
                    taken = row["taken_at"] or new_meta.get("taken_at")
                    if same is not None and same["id"] != photo_id:
                        new_pid = same["id"]
                        conn.execute(
                            "UPDATE photos SET size_bytes=?, duration=?, video_codec=?, width=?, height=?, error=NULL, "
                            "taken_at=COALESCE(taken_at, ?) WHERE id = ?",
                            (tech["size_bytes"], tech["duration"], tech["video_codec"], tech["width"], tech["height"],
                             taken, new_pid))
                        pix._move_content_rows(conn, old_sha, new_sha, copy_only=True)
                    elif other_file:
                        # 같은 내용의 다른 사본이 남아 있으면 이 파일만 새 사진 행으로 뺍니다
                        new_pid = pix._clone_photo_row(conn, photo_id, sha256=new_sha, size_bytes=new_size,
                                                       duration=new_dur_round, video_codec=tech["video_codec"],
                                                       width=tech["width"], height=tech["height"], error=None,
                                                       taken_at=taken)
                        pix._move_content_rows(conn, old_sha, new_sha, copy_only=True)
                        # 복사해 온 음성 자막은 잘리기 전 타임스탬프 기준이라 새 내용과 어긋납니다 → 비웁니다
                        prev = conn.execute("SELECT subtitle FROM photos WHERE id = ?", (new_pid,)).fetchone()
                        subtitle_reset = bool(prev and (prev["subtitle"] or "").strip())
                        conn.execute("UPDATE photos SET subtitle=NULL, subtitle_error=NULL, subtitle_at=NULL WHERE id = ?", (new_pid,))
                    else:
                        new_pid = photo_id
                        conn.execute(
                            "UPDATE photos SET sha256=?, size_bytes=?, duration=?, video_codec=?, width=?, height=?, "
                            "error=NULL, taken_at=? WHERE id = ?",
                            (new_sha, tech["size_bytes"], tech["duration"], tech["video_codec"], tech["width"],
                             tech["height"], taken, photo_id))
                        pix._move_content_rows(conn, old_sha, new_sha, copy_only=False)
                        _trim_move_voice_notes(conn, old_sha, new_sha)
                        # 잘린 내용은 음성 자막 타임스탬프가 어긋나므로 비웁니다 (필요하면 음성 인식을 다시 돌립니다)
                        prev = conn.execute("SELECT subtitle FROM photos WHERE id = ?", (photo_id,)).fetchone()
                        subtitle_reset = bool(prev and (prev["subtitle"] or "").strip())
                        conn.execute("UPDATE photos SET subtitle=NULL, subtitle_error=NULL, subtitle_at=NULL WHERE id = ?", (photo_id,))
                    try:
                        new_ctime = datetime.fromtimestamp(src.stat().st_ctime, timezone.utc).isoformat(timespec="seconds")
                    except OSError:
                        new_ctime = now
                    conn.execute(
                        "UPDATE photo_files SET photo_id = ?, size_bytes = ?, changed_at = ?, last_seen_at = ?, missing = 0 "
                        "WHERE id = ?", (new_pid, new_size, new_ctime, now, f["file_id"]))
                    conn.execute(
                        """INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path,
                               size_bytes, kept_photo_id, kept_rel_path, moved_at) VALUES (?, 'trim', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (batch, old_sha, photo_id, f["media_id"], f["rel_path"], trash_rel, old_size,
                         new_pid, f["rel_path"], now))
                    detail = (f"동영상 자르기 ({rng['start']:.2f}~{rng['end']:.2f}초 · {mode_label} · 원본 교체): "
                              f"{_trim_size_text(old_size)} → {_trim_size_text(new_size)} "
                              f"({'+' if saved >= 0 else '-'}{_trim_size_text(abs(saved))}) · 원본은 정리함 {batch} 에 보관")
                    pix.record_photo_history(conn, new_pid, "trimmed", actor=_current_actor(), detail=detail, sha256=new_sha)
                    if new_pid != photo_id:
                        pix.record_photo_history(conn, photo_id, "trimmed", actor=_current_actor(),
                                                 detail=detail + f" · 잘린 파일은 사진 #{new_pid} 로 분리", sha256=old_sha)
                    if same is not None and same["id"] != photo_id:
                        pix._drop_photo_if_unreferenced(conn, photo_id)
                    conn.commit()
                    result.update(photo_id=new_pid)

                with_db_retry(conn, apply_replace, immediate=True)
                _invalidate_caches()
                return jsonify({"ok": True, "success": True, "photo_id": result["photo_id"], "mode": mode,
                                "target": "replace", "old_size": old_size, "new_size": new_size,
                                "saved_bytes": saved, "old_duration": round(float(old_duration), 2),
                                "new_duration": new_dur_round, "start_sec": rng["start"], "end_sec": rng["end"],
                                "trash_rel_path": trash_rel, "trash_batch": batch,
                                "subtitle_reset": subtitle_reset})

            # target == "new": 원본과 같은 폴더에 <이름>_trim<확장자> 로 저장하고 새 사진 행으로 인덱싱
            try:
                os.replace(tmp, dest)
                tmp = None
            except OSError as exc:
                return jsonify({"error": f"새 파일을 저장하지 못했습니다: {exc}", "code": "save_failed"}), 500
            media_cfg = _media_config_map(cfg).get(f["name"])
            if media_cfg is None:
                return jsonify({"error": "매체 설정을 찾을 수 없습니다", "code": "media_config_missing"}), 409
            try:
                new_pid = pix.index_file(conn, cfg, media_cfg, root, f["media_id"], dest, prev=None,
                                         actor=_current_actor())
            except sqlite3.Error as exc:
                return _db_busy_response(exc)
            if new_pid is None:
                return jsonify({"error": "잘린 파일을 사진 목록에 등록하지 못했습니다", "code": "index_failed"}), 500
            got = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (new_pid,)).fetchone()
            final_sha = got["sha256"] if got else new_sha

            def apply_new():
                if row["taken_at"]:
                    conn.execute("UPDATE photos SET taken_at = ? WHERE id = ?", (row["taken_at"], new_pid))
                if final_sha != old_sha:
                    pix._move_content_rows(conn, old_sha, final_sha, copy_only=True)
                    old_flags = conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (old_sha,)).fetchone()
                    if old_flags is not None:
                        cols = [c for c in old_flags.keys() if c not in ("sha256", "updated_at")]
                        conn.execute(
                            f"INSERT OR REPLACE INTO photo_flags (sha256, {', '.join(cols)}, updated_at) "
                            f"VALUES (?, {', '.join('?' * len(cols))}, ?)",
                            [final_sha] + [old_flags[c] for c in cols] + [pix.now_iso()])
                    else:
                        # index_file 이 오래된 사진 자동 숨김을 붙였어도 원본이 보였다면 그대로 보이게
                        conn.execute("DELETE FROM photo_flags WHERE sha256 = ?", (final_sha,))
                detail = (f"동영상 자르기 ({rng['start']:.2f}~{rng['end']:.2f}초 · {mode_label} · 새 파일 저장): "
                          f"{f['rel_path']} → {new_rel_path} · {_trim_size_text(old_size)} → {_trim_size_text(new_size)} "
                          f"({'+' if saved >= 0 else '-'}{_trim_size_text(abs(saved))})")
                pix.record_photo_history(conn, new_pid, "trimmed", actor=_current_actor(), detail=detail, sha256=final_sha)
                pix.record_photo_history(conn, photo_id, "trimmed", actor=_current_actor(),
                                         detail=detail + f" · 새 파일은 사진 #{new_pid}", sha256=old_sha)
                conn.commit()

            with_db_retry(conn, apply_new, immediate=True)
            _invalidate_caches()
            return jsonify({"ok": True, "success": True, "photo_id": new_pid, "old_photo_id": photo_id, "mode": mode,
                            "target": "new", "old_size": old_size, "new_size": new_size, "saved_bytes": saved,
                            "old_duration": round(float(old_duration), 2), "new_duration": new_dur_round,
                            "start_sec": rng["start"], "end_sec": rng["end"], "new_rel_path": new_rel_path})
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            return _db_busy_response(exc)
        finally:
            conn.close()
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)   # 실패·중단 시 임시 파일 정리 (원본은 그대로)
            except OSError:
                pass
        with _trim_lock:
            _trim_busy.discard(photo_id)


# ---------------------------------------------------------------- 🎤 사진 음성 메모 (녹음 · 재생 · 수동 텍스트 변환)
# 사진 뷰어에서 녹음한 음성 메모를 사진 내용(sha256) 기준으로 붙입니다 — 파일을 옮기거나 이름을 바꿔도 그대로 따라옵니다.
# 파일은 git 미추적 디렉토리 `.runtime/photo_voice_notes/<sha256>/<uuid>.<ext>` 에 저장하고 (voice.py 와 같은 관례),
# DB 에는 안전한 UUID 파일명만 저장합니다 (경로 탈출 방지).
# ⚠️ 업로드·목록·재생은 절대 음성 인식(STT)이나 PC Wake-on-LAN 을 부르지 않습니다.
#    텍스트 변환(POST .../transcribe)은 사용자가 '📝 텍스트로 변환'을 직접 눌렀을 때만 실행합니다.

PHOTO_VOICE_ROOT = Path(os.environ.get("DASHBOARD_PHOTO_VOICE_DIR") or (PROJECT_ROOT / ".runtime" / "photo_voice_notes"))
PHOTO_VOICE_MAX_BYTES = 15 * 1024 * 1024
PHOTO_VOICE_CHUNK = 1 << 20
PHOTO_VOICE_STT_TIMEOUT = 180      # 초 — 사용자가 변환을 눌렀을 때 LLM 요청 대기 상한
PHOTO_VOICE_EXTS = {
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}
PHOTO_VOICE_UPLOAD_MIMES = {
    ".webm": ("audio/webm", "video/webm"),
    ".m4a": ("audio/mp4", "audio/x-m4a", "audio/m4a", "audio/aac", "audio/mp4; codecs=mp4a.40.2", "video/mp4"),
    ".mp4": ("audio/mp4", "video/mp4"),
    ".ogg": ("audio/ogg", "application/ogg", "audio/opus"),
    ".wav": ("audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"),
    ".mp3": ("audio/mpeg", "audio/mp3"),
}
PHOTO_VOICE_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{2,5}$")
PHOTO_VOICE_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PHOTO_VOICE_SUBTITLE_RE = re.compile(r"^\S+\s+-->\s+\S+\s+(.+)$")


def _voice_sha_dir(sha):
    """음성 파일 폴더 이름 — 사진 sha256(16진수 64자). 형식이 다르면 해시로 안전한 이름을 만듭니다."""
    text = str(sha or "").strip().lower()
    if PHOTO_VOICE_SHA_RE.match(text):
        return text
    return hashlib.sha256(str(sha or "").encode("utf-8")).hexdigest()


def _photo_voice_path(sha, filename):
    """음성 파일 경로. UUID+확장자 형식이 아니거나 저장소 밖으로 벗어나면 None."""
    name = str(filename or "")
    if not PHOTO_VOICE_FILENAME_RE.match(name):
        return None
    root = Path(PHOTO_VOICE_ROOT).resolve()
    folder = (root / _voice_sha_dir(sha)).resolve()
    target = (folder / name).resolve()
    try:
        folder.relative_to(root)
        target.relative_to(folder)
    except ValueError:
        return None
    return target


def _parse_voice_duration(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        sec = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if sec != sec or sec in (float("inf"), float("-inf")) or sec < 0 or sec > 86400:
        return None
    return round(sec, 2)


def _voice_upload_mime_ok(ext, content_type):
    """업로드된 Content-Type 확인 — audio 형식만 허용 (브라우저가 형식을 비워 보내는 경우는 통과)."""
    base = str(content_type or "").split(";", 1)[0].strip().lower()
    if not base or base == "application/octet-stream":
        return True
    allowed = {m.split(";", 1)[0].strip() for m in PHOTO_VOICE_UPLOAD_MIMES.get(ext, ())}
    return base in allowed


def _current_actor():
    try:
        return str(session.get("username") or session.get("display_name") or "관리자")[:80]
    except Exception:
        return "관리자"


def _voice_summary(duration_sec, size_bytes):
    parts = []
    if duration_sec is not None:
        total = int(round(float(duration_sec)))
        parts.append(f"{total // 60}:{total % 60:02d}" if total >= 60 else f"{total}초")
    if size_bytes:
        size = int(size_bytes)
        parts.append(f"{size // 1024}KB" if size >= 1024 else f"{size}B")
    return " · ".join(parts) or "음성 메모"


def _voice_public(row, photo_id=None):
    out = {
        "id": row["id"],
        "mime": row["mime"],
        "size_bytes": row["size_bytes"],
        "duration_sec": row["duration_sec"],
        "transcript": row["transcript"],
        "stt_status": row["stt_status"] or "none",
        "stt_error": row["stt_error"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
    }
    if photo_id is not None:
        out["audio_url"] = f"/api/photos/{photo_id}/voice/{row['id']}/audio"
    return out


def _voice_rows(conn, photo_id, sha):
    return [_voice_public(v, photo_id) for v in conn.execute(
        "SELECT * FROM photo_voice_notes WHERE sha256 = ? ORDER BY id DESC", (sha,))]


def _plain_voice_transcript(raw):
    """`photo_stt.transcribe` 의 '시작 --> 끝 내용' 줄들에서 시각을 떼고 말만 남깁니다."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parts = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = _PHOTO_VOICE_SUBTITLE_RE.match(line)
        parts.append(match.group(1).strip() if match else line)
    return " ".join(p for p in parts if p).strip()


def _transcribe_voice_file(path, duration=None):
    """사용자가 직접 변환을 눌렀을 때만 부릅니다 — 여기서만 PC Wake-on-LAN 이 일어날 수 있습니다."""
    cfg = photo_stt.load_stt_config()
    raw = photo_stt.transcribe(cfg, str(path), duration, timeout=PHOTO_VOICE_STT_TIMEOUT)
    return _plain_voice_transcript(raw)


@bp.route("/api/photos/<int:photo_id>/voice")
def api_photo_voice_list(photo_id):
    """이 사진(sha256)의 음성 메모 목록 (최신순). 상세보기와 같은 열람 권한."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        notes = _voice_rows(conn, photo_id, row["sha256"])
        return jsonify({"photo_id": photo_id, "sha256": row["sha256"], "notes": notes, "count": len(notes)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/voice", methods=["POST"])
def api_photo_voice_upload(photo_id):
    """음성 메모 녹음 파일 업로드 (관리자). multipart: file(필수), duration_sec(선택).
    절대 자동으로 텍스트 변환(STT)을 실행하지 않고 PC 도 깨우지 않습니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        upload = request.files.get("file")
        if upload is None or not (upload.filename or "").strip():
            return jsonify({"error": "file 필드에 음성 파일이 필요합니다"}), 400
        original = os.path.basename((upload.filename or "").replace("\\", "/")).strip()
        ext = Path(original).suffix.lower()
        if ext not in PHOTO_VOICE_EXTS:
            return jsonify({"error": "지원하지 않는 형식입니다 (.webm, .m4a, .mp4, .ogg, .wav, .mp3)"}), 400
        if not _voice_upload_mime_ok(ext, upload.mimetype):
            return jsonify({"error": f"음성 파일(audio) 형식이 아닙니다: {upload.mimetype}"}), 400
        duration_sec = _parse_voice_duration(request.form.get("duration_sec"))
        sha = row["sha256"]
        folder = Path(PHOTO_VOICE_ROOT).resolve() / _voice_sha_dir(sha)
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex}{ext}"
        dest = folder / filename
        fd, tmp_name = tempfile.mkstemp(prefix=".voice.", suffix=".part", dir=str(folder))
        tmp = Path(tmp_name)
        size = 0
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = upload.stream.read(PHOTO_VOICE_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > PHOTO_VOICE_MAX_BYTES:
                        out.close()
                        tmp.unlink(missing_ok=True)
                        return jsonify({"error": f"파일이 너무 큽니다 (최대 {PHOTO_VOICE_MAX_BYTES // (1024 * 1024)}MB)"}), 413
                    out.write(chunk)
            if size == 0:
                tmp.unlink(missing_ok=True)
                return jsonify({"error": "빈 파일입니다"}), 400
            os.replace(tmp, str(dest))
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            return jsonify({"error": f"저장 실패: {exc}"}), 500
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        mime = PHOTO_VOICE_EXTS[ext]
        actor = _current_actor()

        def write_voice():
            cur = conn.execute(
                "INSERT INTO photo_voice_notes (sha256, filename, mime, size_bytes, duration_sec, transcript, "
                "stt_status, stt_error, created_by, created_at) VALUES (?, ?, ?, ?, ?, NULL, 'none', NULL, ?, ?)",
                (sha, filename, mime, size, duration_sec, actor, now))
            pix.record_photo_history(conn, photo_id, "voice_added", actor="관리자",
                                     detail=f"음성 메모 추가 · {_voice_summary(duration_sec, size)}", sha256=sha)
            conn.commit()
            return cur.lastrowid

        try:
            vid = with_db_retry(conn, write_voice, immediate=True)
        except Exception:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        notes = _voice_rows(conn, photo_id, sha)
        voice = next((v for v in notes if v["id"] == vid), None)
        return jsonify({"success": True, "voice": voice, "notes": notes, "count": len(notes)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/voice/<int:voice_id>/audio")
def api_photo_voice_audio(photo_id, voice_id):
    """음성 메모 재생 (Range 지원). 로그인 + 사진 열람 권한 + 같은 사진(sha256)의 음성만."""
    if not _auth["is_authenticated"]():
        return _unauthorized()
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "not found"}), 404
    try:
        row = _get_visible_photo(conn, photo_id)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        v = conn.execute("SELECT * FROM photo_voice_notes WHERE id = ? AND sha256 = ?", (voice_id, sha)).fetchone()
        if v is None:
            return jsonify({"error": "음성 메모를 찾을 수 없습니다"}), 404
        path = _photo_voice_path(sha, v["filename"])
        if path is None or not path.is_file():
            return jsonify({"error": "음성 파일이 없습니다"}), 404
        resp = send_file(str(path), mimetype=v["mime"], conditional=True)
        resp.headers["Cache-Control"] = "no-store" if (row["sensitive"] or row["hidden"]) else "private, max-age=3600"
        return resp
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/voice/<int:voice_id>/transcribe", methods=["POST"])
def api_photo_voice_transcribe(photo_id, voice_id):
    """사용자가 '텍스트로 변환'을 직접 눌렀을 때만 Whisper(photo_stt)로 전사합니다 (관리자).
    성공: transcript · stt_status='done' 저장 후 반환 / 실패: stt_status='error' · stt_error 저장 후 502."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        v = conn.execute("SELECT * FROM photo_voice_notes WHERE id = ? AND sha256 = ?", (voice_id, sha)).fetchone()
        if v is None:
            return jsonify({"error": "음성 메모를 찾을 수 없습니다"}), 404
        path = _photo_voice_path(sha, v["filename"])
        if path is None or not path.is_file():
            return jsonify({"error": "음성 파일이 없습니다"}), 404
        try:
            transcript = _transcribe_voice_file(path, v["duration_sec"])
        except Exception as exc:
            message = f"{type(exc).__name__}: {str(exc)[:300]}"

            def write_error():
                conn.execute("UPDATE photo_voice_notes SET stt_status = 'error', stt_error = ? WHERE id = ?",
                             (message, voice_id))
                conn.commit()

            with_db_retry(conn, write_error, immediate=True)
            fresh = conn.execute("SELECT * FROM photo_voice_notes WHERE id = ?", (voice_id,)).fetchone()
            return jsonify({"error": f"텍스트로 변환하지 못했습니다: {str(exc)[:200]}",
                            "voice": _voice_public(fresh, photo_id) if fresh else None}), 502

        def write_done():
            conn.execute("UPDATE photo_voice_notes SET transcript = ?, stt_status = 'done', stt_error = NULL WHERE id = ?",
                         (transcript, voice_id))
            snippet = (transcript[:60] + ("…" if len(transcript) > 60 else "")) if transcript else "말소리 없음"
            pix.record_photo_history(conn, photo_id, "voice_transcribed", actor="관리자",
                                     detail=f"음성 메모 텍스트 변환: {snippet}", sha256=sha)
            conn.commit()

        with_db_retry(conn, write_done, immediate=True)
        fresh = conn.execute("SELECT * FROM photo_voice_notes WHERE id = ?", (voice_id,)).fetchone()
        return jsonify({"success": True, "voice": _voice_public(fresh, photo_id)})
    finally:
        conn.close()


@bp.route("/api/photos/<int:photo_id>/voice/<int:voice_id>", methods=["DELETE"])
def api_photo_voice_delete(photo_id, voice_id):
    """음성 메모 삭제 (관리자) — DB 행과 실제 파일을 함께 지웁니다."""
    denied = _require_admin()
    if denied:
        return denied
    conn, _ = _db()
    if conn is None:
        return jsonify({"error": "photo index DB가 없습니다"}), 404
    try:
        row = _get_visible_photo(conn, photo_id, allow_sensitive=True)
        if row is None:
            return jsonify({"error": "not found"}), 404
        sha = row["sha256"]
        v = conn.execute("SELECT * FROM photo_voice_notes WHERE id = ? AND sha256 = ?", (voice_id, sha)).fetchone()
        if v is None:
            return jsonify({"error": "음성 메모를 찾을 수 없습니다"}), 404
        path = _photo_voice_path(sha, v["filename"])

        def remove_row():
            conn.execute("DELETE FROM photo_voice_notes WHERE id = ? AND sha256 = ?", (voice_id, sha))
            pix.record_photo_history(conn, photo_id, "voice_deleted", actor="관리자",
                                     detail=f"음성 메모 삭제 · {_voice_summary(v['duration_sec'], v['size_bytes'])}",
                                     sha256=sha)
            conn.commit()

        with_db_retry(conn, remove_row, immediate=True)
        if path is not None:
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass
        notes = _voice_rows(conn, photo_id, sha)
        return jsonify({"success": True, "deleted": voice_id, "notes": notes, "count": len(notes)})
    finally:
        conn.close()
