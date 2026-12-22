# -*- coding: utf-8 -*-
"""📋 날짜별 로그 · 몸무게 · 운동 · 꼬몽(피클)과의 대화 히스토리 API — 관리자 전용.

라우트
  GET    /api/life-logs?day=YYYY-MM-DD      하루치(로그·몸무게·운동·대화) 한꺼번에
  GET    /api/life-logs/weight?days=90      몸무게 추이
  POST   /api/life-logs/daily               날짜별 로그 추가
  DELETE /api/life-logs/daily/<int:log_id>
  POST   /api/life-logs/weight              몸무게 추가
  DELETE /api/life-logs/weight/<int:weight_id>
  POST   /api/life-logs/workout             운동 추가
  DELETE /api/life-logs/workout/<int:workout_id>
  PUT    /api/life-logs/chat/<day>          꼬몽과의 일별 대화 요약 upsert

권한
  - 개인 기록이므로 모두 관리자 전용입니다. 비로그인은 로그인 관문이 401 login_required,
    로그인한 비관리자는 403 admin_required 로 막습니다.
  - 저장소는 아카이브 DB(`archive/archive_index.db`, 날짜별 일기 day_notes 와 같은 DB) 이며
    `tools/life_logs.py` 가 테이블을 자동 생성(CREATE TABLE IF NOT EXISTS)합니다.
"""

import sqlite3
import sys
from pathlib import Path

from flask import Blueprint, jsonify, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = PROJECT_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import life_logs as store  # noqa: E402

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

bp = Blueprint("life_logs_api", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
# 테스트에서 임시 DB 경로로 바꿔 끼웁니다. None 이면 store.default_db_path().
_db_path_override = None


def register_life_log_routes(app, is_authenticated, is_admin, db_path=None):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    if db_path is not None:
        global _db_path_override
        _db_path_override = db_path
    app.register_blueprint(bp)


def set_db_path(path):
    """DB 경로를 직접 지정(테스트·도구용). None 이면 기본 archive_index.db."""
    global _db_path_override
    _db_path_override = path


def _db_path():
    return _db_path_override or store.default_db_path()


def _connect():
    return store.connect(_db_path())


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return _admin_required()
    return None


def _json_object():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _bad_request(message):
    return jsonify({"error": message}), 400


def _pick(body, *names, default=None):
    """여러 별칭 중 처음 들어 있는 값을 돌려줍니다."""
    for name in names:
        if name in body and body[name] is not None:
            return body[name]
    return default


# ---------------------------------------------------------------- 하루치

@bp.route("/api/life-logs")
def api_life_logs_day():
    """그 날짜의 로그·몸무게·운동·대화 히스토리 한꺼번에 (관리자 전용)."""
    denied = _require_admin()
    if denied:
        return denied
    raw_day = request.args.get("day")
    if raw_day not in (None, "") and not store.valid_day(raw_day):
        return _bad_request("날짜는 YYYY-MM-DD 형식이어야 합니다")
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 열 수 없습니다"}), 500
    try:
        data = store.get_day(conn, raw_day or None)
    finally:
        conn.close()
    return jsonify({"success": True, **data})


# ---------------------------------------------------------------- 몸무게 추이

@bp.route("/api/life-logs/weight")
def api_life_logs_weight_trend():
    """몸무게 추이 (기본 최근 90일, 관리자 전용)."""
    denied = _require_admin()
    if denied:
        return denied
    raw_days = request.args.get("days")
    days = 90
    if raw_days not in (None, ""):
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            return _bad_request("days 값이 올바르지 않습니다")
        if not 1 <= days <= 3650:
            return _bad_request("days 는 1~3650 사이여야 합니다")
    raw_until = request.args.get("until")
    if raw_until not in (None, "") and not store.valid_day(raw_until):
        return _bad_request("until 은 YYYY-MM-DD 형식이어야 합니다")
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 열 수 없습니다"}), 500
    try:
        data = store.weight_trend(conn, days=days, until_day=raw_until or None)
    finally:
        conn.close()
    return jsonify({"success": True, **data})


# ---------------------------------------------------------------- 날짜별 로그

@bp.route("/api/life-logs/daily", methods=["POST"])
def api_life_logs_daily_add():
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    day = body.get("day")
    if not store.valid_day(day):
        return _bad_request("날짜는 YYYY-MM-DD 형식이어야 합니다")
    try:
        conn = _connect()
        try:
            item = store.add_daily(
                conn, day, body.get("content"),
                logged_at=_pick(body, "logged_at", "time"),
                category=body.get("category"), source=body.get("source"))
        finally:
            conn.close()
    except ValueError as exc:
        return _bad_request(str(exc))
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    return jsonify({"success": True, "day": item["day"], "item": item})


@bp.route("/api/life-logs/daily/<int:log_id>", methods=["DELETE"])
def api_life_logs_daily_delete(log_id):
    denied = _require_admin()
    if denied:
        return denied
    try:
        conn = _connect()
        try:
            deleted = store.delete_daily(conn, log_id)
        finally:
            conn.close()
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    if not deleted:
        return jsonify({"error": "로그를 찾을 수 없습니다"}), 404
    return jsonify({"success": True, "id": log_id})


# ---------------------------------------------------------------- 몸무게

@bp.route("/api/life-logs/weight", methods=["POST"])
def api_life_logs_weight_add():
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    day = body.get("day")
    if not store.valid_day(day):
        return _bad_request("날짜는 YYYY-MM-DD 형식이어야 합니다")
    try:
        conn = _connect()
        try:
            item = store.add_weight(
                conn, day, _pick(body, "weight_kg", "kg"),
                measured_at=_pick(body, "measured_at", "time"),
                body_fat_pct=_pick(body, "body_fat_pct", "body_fat"),
                memo=body.get("memo"), source=body.get("source"))
        finally:
            conn.close()
    except ValueError as exc:
        return _bad_request(str(exc))
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    return jsonify({"success": True, "day": item["day"], "item": item})


@bp.route("/api/life-logs/weight/<int:weight_id>", methods=["DELETE"])
def api_life_logs_weight_delete(weight_id):
    denied = _require_admin()
    if denied:
        return denied
    try:
        conn = _connect()
        try:
            deleted = store.delete_weight(conn, weight_id)
        finally:
            conn.close()
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    if not deleted:
        return jsonify({"error": "몸무게 기록을 찾을 수 없습니다"}), 404
    return jsonify({"success": True, "id": weight_id})


# ---------------------------------------------------------------- 운동

@bp.route("/api/life-logs/workout", methods=["POST"])
def api_life_logs_workout_add():
    denied = _require_admin()
    if denied:
        return denied
    body = _json_object()
    day = body.get("day")
    if not store.valid_day(day):
        return _bad_request("날짜는 YYYY-MM-DD 형식이어야 합니다")
    try:
        conn = _connect()
        try:
            item = store.add_workout(
                conn, day, body.get("kind"),
                performed_at=_pick(body, "performed_at", "time"),
                duration_min=_pick(body, "duration_min", "minutes"),
                distance_km=_pick(body, "distance_km", "distance"),
                calories=body.get("calories"),
                detail=body.get("detail"), memo=body.get("memo"), source=body.get("source"))
        finally:
            conn.close()
    except ValueError as exc:
        return _bad_request(str(exc))
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    return jsonify({"success": True, "day": item["day"], "item": item})


@bp.route("/api/life-logs/workout/<int:workout_id>", methods=["DELETE"])
def api_life_logs_workout_delete(workout_id):
    denied = _require_admin()
    if denied:
        return denied
    try:
        conn = _connect()
        try:
            deleted = store.delete_workout(conn, workout_id)
        finally:
            conn.close()
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    if not deleted:
        return jsonify({"error": "운동 기록을 찾을 수 없습니다"}), 404
    return jsonify({"success": True, "id": workout_id})


# ---------------------------------------------------------------- 꼬몽과의 대화

@bp.route("/api/life-logs/chat/<day>", methods=["PUT"])
def api_life_logs_chat_upsert(day):
    denied = _require_admin()
    if denied:
        return denied
    if not store.valid_day(day):
        return _bad_request("날짜는 YYYY-MM-DD 형식이어야 합니다")
    body = _json_object()
    try:
        conn = _connect()
        try:
            chat = store.upsert_chat(
                conn, day, body.get("summary"),
                highlights=body.get("highlights"),
                has_sensitive_omitted=body.get("has_sensitive_omitted", False),
                source=body.get("source"))
        finally:
            conn.close()
    except ValueError as exc:
        return _bad_request(str(exc))
    except sqlite3.Error:
        return jsonify({"error": "데이터베이스를 저장할 수 없습니다"}), 500
    return jsonify({"success": True, "day": chat["day"], "chat": chat})
