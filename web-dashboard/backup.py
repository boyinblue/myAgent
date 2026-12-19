# -*- coding: utf-8 -*-
"""Settings 탭의 Drive 백업·복원 API (관리자). 실제 일은 tools/drive_backup.py 가 백그라운드로 합니다."""

import os
import shutil
import sys
import threading

from flask import Blueprint, jsonify, request

import drive_backup as drive
import photo_index as pix

SCRIPT = str(pix.PROJECT_ROOT / "tools" / "drive_backup.py")

bp = Blueprint("backup", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
_preview_lock = threading.Lock()


def register_backup_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


@bp.before_request
def _require_admin():
    # Settings 탭의 백업·복원은 처음부터 관리자 전용 화면입니다 (열람 포함 관리자만).
    if not _auth["is_authenticated"]() or not _auth["is_admin"]():
        return jsonify({"error": "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.",
                        "code": "admin_required"}), 403
    if os.name == "nt" or not shutil.which("rclone"):
        return jsonify({"error": "이 PC에는 rclone 이 없어 Drive 백업을 쓸 수 없습니다."}), 409


@bp.errorhandler(drive.BackupError)
def _backup_error(exc):
    return jsonify({"error": str(exc)}), 409


def start_backup():
    """사람이 시킨 백업은 아이폰 사진 전송을 기다리지 않고 바로 시작합니다 (매일 자동 백업은 --auto)."""
    _run("backup")


def _run(*args):
    pix.run_background("myagent-drive-job", drive.LOG, [sys.executable, "-u", SCRIPT, *args])


def _idle():
    if drive.current_status()["state"] == "running":
        raise drive.BackupError("이미 백업이나 복원이 진행 중입니다.")


def _choice():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("sets"), list):
        raise drive.BackupError("잘못된 요청입니다.")
    stamp, keys = str(body.get("point") or ""), [str(k) for k in body["sets"]]
    return stamp, drive.pick_sets(drive.load_manifest(stamp), keys)


@bp.route("/api/backup")
def api_backup():
    """진행 상황, 복원할 수 있는 시점, 되돌릴 수 있는 마지막 복원. ?refresh=1 이면 Drive 에서 목록을 새로 받습니다."""
    if request.args.get("refresh") == "1":
        _idle()
        drive.refresh_points()
    _, restored = drive.last_restore()
    return jsonify({
        "status": drive.current_status(),
        "points": drive.points(),
        "labels": [[k, s["label"]] for k, s in drive.SETS.items()],
        "keep_days": drive.KEEP_DAYS,
        "undo": restored and {"at": restored["at"], "point": restored["point"], "sets": restored["sets"]},
    })


@bp.route("/api/backup/run", methods=["POST"])
def api_backup_run():
    _idle()
    start_backup()
    return jsonify({"started": True})


@bp.route("/api/backup/preview", methods=["POST"])
def api_backup_preview():
    stamp, keys = _choice()
    with _preview_lock:   # 파일을 모두 읽어 비교하므로 한 번에 하나만
        return jsonify({"changes": drive.cmd_preview(stamp, keys)})


@bp.route("/api/backup/restore", methods=["POST"])
def api_backup_restore():
    stamp, keys = _choice()
    _idle()
    for fh in drive.lock_sets(keys):   # 바로 거절할 수 있는 것은 여기서 알려줍니다 (실행할 때 다시 확인)
        fh.close()
    _run("restore", stamp, *keys)
    return jsonify({"started": True})


@bp.route("/api/backup/undo", methods=["POST"])
def api_backup_undo():
    _idle()
    if not drive.last_restore()[0]:
        raise drive.BackupError("되돌릴 복원이 없습니다.")
    _run("undo")
    return jsonify({"started": True})
