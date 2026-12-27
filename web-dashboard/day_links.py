# -*- coding: utf-8 -*-
"""📝 블로그 사진 ↔ 로컬 사진 pHash 날짜 매칭 · 날짜별 블로그 글 링크 API.

라우트
  GET  /api/day-links/<day>                 (로그인 사용자) 그 날짜에 연결된 글 목록 (dismissed=0)
  GET  /api/day-links/dates?from=&to=       (로그인 사용자) 달력·하루씩 보기 배지용 연결 글이 있는 날짜 목록
  GET  /api/day-links/search?q=&day=        (관리자) 키워드로 블로그 글·컨텐츠 검색 + 그 날짜 연결 여부(already_linked)
  POST /api/day-links/fetch                 (관리자) 아직 수집되지 않은 네이버 글 하나를 주소로 바로 수집 시작
  POST /api/day-links/manual                (관리자) 검색으로 고른 글을 그 날짜에 수동 연결(source='manual')
  POST /api/day-links/run                   (관리자) 백그라운드 스레드로 네이버 블로그 pHash 매칭 실행
  GET  /api/day-links/status                (관리자) 매칭 진행 상태 + 마지막 스캔 요약
  POST /api/day-links/<int:post_id>/<day>/dismiss (관리자) 잘못 붙은 링크 해제(dismissed=1, 재스캔 부활 방지)

프라이버시
  - 매칭 대상에서 민감(sensitive=1)·숨김(hidden=1)·누락(missing=1) 사진은 제외합니다.
  - 비관리자 응답에는 matched_photo_ids 같은 사진 id 가 절대 포함되지 않으며, 스캔 뒤 근거 사진이
    민감/숨김/누락으로 바뀐 링크도 비관리자에게는 자동으로 가려집니다(핵심 로직은 post_day_linker).
  - 진행 상태·실행·해제는 모두 관리자 세션(is_admin)만 쓸 수 있습니다.
"""

import copy
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import crawl_runner  # noqa: E402
import post_day_linker as pdl  # noqa: E402
import photo_index as pix  # noqa: E402

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

bp = Blueprint("day_links", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}

_run_lock = threading.RLock()
_run_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "candidate_total": 0,
    "total": 0,
    "processed": 0,
    "skipped": 0,
    "matched_links": 0,
    "matched_posts": 0,
    "error_count": 0,
    "image_count": 0,
    "hashed_count": 0,
    "local_count": 0,
    "downloaded_count": 0,
    "current_post_id": None,
    "current_title": None,
    "errors": [],
    "options": {},
    "message": "",
}
_run_thread = None

_PROGRESS_KEYS = (
    "candidate_total", "total", "processed", "skipped", "matched_links", "matched_posts",
    "error_count", "image_count", "hashed_count", "local_count", "downloaded_count",
    "current_post_id", "current_title", "errors",
)


def register_day_link_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _paths():
    """기본 경로(테스트에서 임시 DB 경로로 바꿔 끼웁니다)."""
    return pdl.load_paths()


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _valid_day(value):
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _json_object():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _int_option(body, name, default, minimum, maximum):
    value = body.get(name, default)
    if isinstance(value, bool):
        raise ValueError(f"{name} 값이 올바르지 않습니다")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 값이 올바르지 않습니다") from None
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} 은 {minimum}~{maximum} 사이여야 합니다")
    return parsed


def _bool_option(body, name, default=False):
    value = body.get(name, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _parse_run_options(body):
    return {
        "platform": pdl.DEFAULT_PLATFORM,
        "max_distance": _int_option(body, "max_distance", pdl.DEFAULT_MAX_DISTANCE, 0, 64),
        "limit": _int_option(body, "limit", 0, 0, 100000),
        "max_days": _int_option(body, "max_days", pdl.DEFAULT_MAX_DAYS, 1, 50),
        "min_count": _int_option(body, "min_count", pdl.DEFAULT_MIN_COUNT, 1, 50),
        "force": _bool_option(body, "force", False),
    }


def _reset_run_state():
    with _run_lock:
        _run_state.update({
            "running": False, "started_at": None, "finished_at": None,
            "candidate_total": 0, "total": 0, "processed": 0, "skipped": 0,
            "matched_links": 0, "matched_posts": 0, "error_count": 0,
            "image_count": 0, "hashed_count": 0, "local_count": 0, "downloaded_count": 0,
            "current_post_id": None, "current_title": None, "errors": [],
            "options": {}, "message": "",
        })


def _status_snapshot(photo_db=None):
    with _run_lock:
        state = copy.deepcopy(_run_state)
    if photo_db is not None:
        state["last_scan"] = pdl.scan_summary(photo_db)
    return state


def _run_worker(paths, options):
    """백그라운드 매칭 스레드. 진행 콜백으로 상태를 갱신하고 끝나면 running=False."""
    def progress(snapshot):
        with _run_lock:
            for key in _PROGRESS_KEYS:
                if key in snapshot:
                    _run_state[key] = copy.deepcopy(snapshot[key])

    message = ""
    try:
        result = pdl.run_matching(
            photo_db=paths["photo_db"], archive_db=paths["archive_db"],
            archive_root=paths["archive_root"], platform=options["platform"],
            max_distance=options["max_distance"], limit=options["limit"],
            force=options["force"], max_days=options["max_days"], min_count=options["min_count"],
            dry_run=False, progress=progress, use_job_lock=True, echo=False,
        )
        with _run_lock:
            for key in _PROGRESS_KEYS:
                if key in result:
                    _run_state[key] = copy.deepcopy(result[key])
            _run_state["finished_at"] = result.get("finished_at") or pdl.now_iso()
            message = (f"완료: 처리 {result.get('processed', 0)}개 · 매칭 글 {result.get('matched_posts', 0)}개"
                       f" · 링크 {result.get('matched_links', 0)}건 · 오류 {result.get('error_count', 0)}개")
    except pdl.AlreadyRunningError as exc:
        with _run_lock:
            _run_state["finished_at"] = pdl.now_iso()
            _run_state["error_count"] = int(_run_state.get("error_count") or 0)
            _run_state["message"] = str(exc)
            _run_state["errors"] = list(_run_state.get("errors") or []) + [
                {"post_id": None, "title": None, "error": str(exc)}]
    except Exception as exc:   # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:300]
        with _run_lock:
            _run_state["finished_at"] = pdl.now_iso()
            _run_state["error_count"] = int(_run_state.get("error_count") or 0) + 1
            _run_state["errors"] = list(_run_state.get("errors") or []) + [
                {"post_id": None, "title": None, "error": err}]
            _run_state["message"] = f"실패: {err}"
    finally:
        with _run_lock:
            if not _run_state.get("finished_at"):
                _run_state["finished_at"] = pdl.now_iso()
            if message:
                _run_state["message"] = message
            _run_state["running"] = False
            _run_state["current_post_id"] = None
            _run_state["current_title"] = None


def _start_run(options):
    """매칭 스레드 시작. 이미 실행 중이면 None."""
    global _run_thread
    with _run_lock:
        if _run_state.get("running"):
            return None
        paths = _paths()
        _run_state.update({
            "running": True, "started_at": pdl.now_iso(), "finished_at": None,
            "candidate_total": 0, "total": 0, "processed": 0, "skipped": 0,
            "matched_links": 0, "matched_posts": 0, "error_count": 0,
            "image_count": 0, "hashed_count": 0, "local_count": 0, "downloaded_count": 0,
            "current_post_id": None, "current_title": None, "errors": [],
            "options": dict(options), "message": "시작하는 중…",
        })
        _run_thread = threading.Thread(target=_run_worker, args=(paths, dict(options)),
                                       daemon=True, name="day-links-run")
        _run_thread.start()
        return _run_thread


# ---------------------------------------------------------------- 라우트


@bp.route("/api/day-links/dates")
def api_day_link_dates():
    """달력·하루씩 보기 배지용: 기간 안에 연결 글이 있는 날짜 목록. ?from=YYYY-MM-DD&to=YYYY-MM-DD"""
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    start, end = _valid_day(request.args.get("from")), _valid_day(request.args.get("to"))
    if not start or not end:
        return jsonify({"error": "from, to 는 YYYY-MM-DD 형식이어야 합니다"}), 400
    if start > end:
        return jsonify({"error": "from 은 to 보다 늦을 수 없습니다"}), 400
    admin = bool(_auth["is_admin"]())
    paths = _paths()
    data = pdl.list_day_link_dates(paths["photo_db"], start, end, admin_view=admin)
    return jsonify({"from": start, "to": end, **data})


@bp.route("/api/day-links/status")
def api_day_link_status():
    """매칭 진행 상태(관리자). 마지막 스캔 요약도 함께 돌려줍니다."""
    denied = _require_admin()
    if denied:
        return denied
    paths = _paths()
    return jsonify(_status_snapshot(paths["photo_db"]))


@bp.route("/api/day-links/run", methods=["POST"])
def api_day_link_run():
    """네이버 블로그 사진 pHash 매칭을 백그라운드 스레드로 시작 (관리자 · 중복 실행 방지)."""
    denied = _require_admin()
    if denied:
        return denied
    try:
        options = _parse_run_options(_json_object())
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    with _run_lock:
        already = bool(_run_state.get("running"))
    if already:
        paths = _paths()
        return jsonify({"success": True, "already_running": True,
                        "status": _status_snapshot(paths["photo_db"])})
    thread = _start_run(options)
    if thread is None:
        paths = _paths()
        return jsonify({"success": True, "already_running": True,
                        "status": _status_snapshot(paths["photo_db"])})
    paths = _paths()
    return jsonify({"success": True, "started": True, "already_running": False,
                    "status": _status_snapshot(paths["photo_db"])})


@bp.route("/api/day-links/search")
def api_day_link_search():
    """키워드로 archive_index.db 의 블로그 글·컨텐츠를 찾고 그 날짜에 이미 연결됐는지 알려 줍니다 (관리자)."""
    denied = _require_admin()
    if denied:
        return denied
    query = (request.args.get("q") or "").strip()
    if not query:
        return jsonify({"error": "검색어를 입력해 주세요"}), 400
    fetch_url = pdl.naver_post_url(query)
    query = fetch_url or query[:100]
    valid = _valid_day(request.args.get("day"))
    if not valid:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    paths = _paths()
    items = pdl.search_archive_posts(paths["archive_db"], paths["photo_db"], query, valid, limit=25)
    # 네이버 글 주소인데 아직 수집 전이면 화면에서 '가져와서 추가'를 보여 줄 수 있게 주소를 돌려줍니다
    return jsonify({"q": query, "day": valid, "items": items, "total": len(items),
                    "fetch_url": fetch_url if fetch_url and not items else ""})


@bp.route("/api/day-links/fetch", methods=["POST"])
def api_day_link_fetch():
    """아직 수집되지 않은 네이버 블로그 글 하나를 백그라운드로 수집합니다 (관리자 · 내부 링크는 따라가지 않음)."""
    denied = _require_admin()
    if denied:
        return denied
    url = pdl.naver_post_url(_json_object().get("url"))
    if not url:
        return jsonify({"error": "네이버 블로그 글 주소가 아닙니다"}), 400
    before = crawl_runner.last_run().get("finished_at") or ""
    ok, message = crawl_runner.start_crawl(url, ["--no-follow"])
    if not ok:
        return jsonify({"error": message}), 409
    return jsonify({"success": True, "url": url, "last_finished_at": before})


@bp.route("/api/day-links/manual", methods=["POST"])
def api_day_link_manual_add():
    """검색으로 고른 글을 그 날짜에 수동 연결합니다 (관리자 · source='manual')."""
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    valid = _valid_day(body.get("day"))
    if not valid:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    post_id = body.get("post_id")
    if isinstance(post_id, bool):
        post_id = None
    try:
        post_id = int(post_id)
    except (TypeError, ValueError):
        return jsonify({"error": "post_id 값이 올바르지 않습니다"}), 400
    if post_id <= 0:
        return jsonify({"error": "post_id 값이 올바르지 않습니다"}), 400
    paths = _paths()
    item = pdl.add_manual_day_link(paths["photo_db"], paths["archive_db"], valid, post_id)
    if item is None:
        return jsonify({"error": "글을 찾을 수 없습니다"}), 404
    _record_day_linked(paths["photo_db"], valid, item)
    return jsonify({"success": True, "day": valid, "post_id": post_id, "item": item})


def _record_day_linked(photo_db, day, item):
    """날짜에 블로그 글이 수동 연결되면 그날 사진들의 🕒 이력(photo_history)에 day_linked 를 남깁니다.
    이력 기록 실패는 연결 응답을 막지 않습니다."""
    try:
        title = (item or {}).get("title") or (item or {}).get("post_title") or ""
        conn = sqlite3.connect(str(photo_db), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            ids = [r[0] for r in conn.execute(
                f"SELECT p.id FROM photos p WHERE {pix.PHOTO_DAY_SQL} = ?", (day,))]
            detail = f"블로그 글 연결: {title[:80]}" if title else "블로그 글 수동 연결"
            for pid in ids:
                pix.record_photo_history(conn, pid, "day_linked", actor="관리자", detail=detail)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


@bp.route("/api/day-links/<day>")
def api_day_links_for_day(day):
    """그 날짜(YYYY-MM-DD)에 연결된 블로그 글 목록. 비관리자에게는 사진 id 없이 공개 가능한 링크만."""
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    valid = _valid_day(day)
    if not valid:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    admin = bool(_auth["is_admin"]())
    paths = _paths()
    items = pdl.list_day_links(paths["photo_db"], valid, include_photo_ids=admin, admin_view=admin)
    return jsonify({"date": valid, "items": items, "total": len(items)})


@bp.route("/api/day-links/<int:post_id>/<day>/dismiss", methods=["POST"])
def api_day_link_dismiss(post_id, day):
    """잘못 붙은 링크 해제(dismissed=1). 재스캔해도 부활하지 않습니다 (관리자)."""
    denied = _require_admin()
    if denied:
        return denied
    valid = _valid_day(day)
    if not valid:
        return jsonify({"error": "날짜는 YYYY-MM-DD 형식이어야 합니다"}), 400
    paths = _paths()
    changed = pdl.dismiss_link(paths["photo_db"], post_id, valid)
    if not changed:
        return jsonify({"error": "연결된 글을 찾을 수 없습니다"}), 404
    return jsonify({"success": True, "post_id": int(post_id), "day": valid, "dismissed": True})
