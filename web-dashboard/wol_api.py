# -*- coding: utf-8 -*-
"""Settings 탭의 ⚡ PC 깨우기 (Wake-on-LAN) API.

- GET  /api/settings/wol       현재 설정 — 로그인한 사람 누구나 열람
- PUT  /api/settings/wol       저장 — 관리자 전용. MAC 주소를 검증하고 config.json(llm_wol)에 저장
                               (빈 MAC 을 넣으면 자동 깨우기 해제)
- POST /api/settings/wol/wake  지금 테스트 — 관리자 전용. 저장된(또는 요청에 담긴) MAC 으로
                               매직 패킷을 즉시 보냅니다

설정 파일 경로·MAC 검증·패킷 형식은 tools/wol.py 를 그대로 씁니다.
"""

from flask import Blueprint, jsonify, request

import wol

bp = Blueprint("wol_settings", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def register_wol_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


@bp.before_request
def _require_login():
    # 열람(GET)은 로그인한 사람 누구나, 저장·깨우기(PUT/POST)는 관리자만
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    if request.method != "GET" and not _auth["is_admin"]():
        return _admin_required()


def _view(cfg):
    return {
        "enabled": bool(cfg["enabled"]),
        "mac": cfg["mac"],
        "broadcast": cfg["broadcast"],
        "port": cfg["port"],
        "wait_seconds": cfg["wait_seconds"],
        "configured": bool(cfg["mac"]),
    }


@bp.route("/api/settings/wol", methods=["GET"])
def api_wol_get():
    return jsonify(_view(wol.load_wol_config()))


@bp.route("/api/settings/wol", methods=["PUT"])
def api_wol_put():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    try:
        cfg = wol.save_wol_config(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(_view(cfg))


@bp.route("/api/settings/wol/wake", methods=["POST"])
def api_wol_wake():
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    try:
        result = wol.wake_now(mac=body.get("mac"), broadcast=body.get("broadcast"), port=body.get("port"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"매직 패킷을 보내지 못했습니다: {exc}"}), 502
    return jsonify({"success": True, **result})
