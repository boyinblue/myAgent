# -*- coding: utf-8 -*-
"""Settings 탭의 Drive 백업·복원 API (관리자). 실제 일은 tools/drive_backup.py 가 백그라운드로 합니다."""

import os
import shlex
import shutil
import sys
import threading

from flask import Blueprint, jsonify, request

import disk_backup
import disks
import drive_backup as drive
import photo_index as pix

SCRIPT = str(pix.PROJECT_ROOT / "tools" / "drive_backup.py")
DISK_SCRIPT = str(pix.PROJECT_ROOT / "tools" / "disk_backup.py")
# rclone 이 없어도 설정 조회·저장은 할 수 있습니다 (리모트 목록은 있으면 보여 줍니다)
CONFIG_PATHS = ("/api/backup/config", "/api/disks/config")
# rclone 없이도 쓸 수 있는 읽기 전용 경로 (설정·로컬 드라이브 탐색)
NO_RCLONE_PATHS = frozenset(CONFIG_PATHS) | {"/api/disks/browse"}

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
    if request.path in NO_RCLONE_PATHS:
        return None
    if os.name == "nt" or not shutil.which("rclone"):
        return jsonify({"error": "이 PC에는 rclone 이 없어 Drive 백업을 쓸 수 없습니다."}), 409


@bp.errorhandler(drive.BackupError)
def _backup_error(exc):
    return jsonify({"error": str(exc)}), 409


def start_backup():
    """사람이 시킨 백업은 아이폰 사진 전송을 기다리지 않고 바로 시작합니다 (매일 자동 백업은 --auto)."""
    _run("backup")


def start_all():
    """Cloud 를 부르면: 사진 디스크를 SD카드로 복사한 뒤 Drive 백업. SD카드가 없으면 Drive 만. 반환: SD카드도 하는지"""
    target = disks.load_backup_config()
    if not target["path"] or disks.state(target)[0] != "on":
        start_backup()
        return False
    python, disk, log, drive_script = map(shlex.quote, (sys.executable, DISK_SCRIPT, str(disk_backup.LOG), SCRIPT))
    # SD카드 복사가 실패해도 Drive 백업은 합니다
    pix.run_background("myagent-drive-job", drive.LOG, [
        "/bin/sh", "-c", f"{python} -u {disk} >> {log} 2>&1; exec {python} -u {drive_script} backup"])
    return True


def _run(*args):
    pix.run_background("myagent-drive-job", drive.LOG, [sys.executable, "-u", SCRIPT, *args])


def _invalidate_office_disk_cache():
    """Backup 디스크 설정이 바뀌면 대시보드 사무실의 디스크 줄 캐시를 바로 비웁니다.

    office.py 가 이 모듈(backup)을 import 하므로 순환 import 를 피해 호출 시점에 늦게 import 합니다.
    """
    mod = sys.modules.get("office")
    if mod is None:
        try:
            import office as mod
        except Exception:
            return
    fn = getattr(mod, "invalidate_disk_cache", None)
    if callable(fn):
        fn()
        return
    try:
        mod._medium["at"] = 0.0
        mod._cache["at"] = 0.0
    except Exception:
        pass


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
        "keep_days": drive.current_settings()["keep_days"],
        "auto_enabled": drive.current_settings()["enabled"],
        "undo": restored and {"at": restored["at"], "point": restored["point"], "sets": restored["sets"]},
    })


def _backup_config_view():
    view = drive.config_view()
    view["remotes"] = drive.list_remotes()
    view["rclone_available"] = bool(shutil.which("rclone"))
    return view


@bp.route("/api/backup/config", methods=["GET"])
def api_backup_config_get():
    """백업 드라이브 설정 (관리자). 지금 적용되는 값과 기본값·환경변수 우선 항목·rclone 리모트 목록."""
    return jsonify(_backup_config_view())


@bp.route("/api/backup/config", methods=["PUT"])
def api_backup_config_put():
    """백업 드라이브 설정 저장 (관리자). 검증 후 config.json 의 drive_backup 에 원자적으로 저장하고 바로 반영합니다."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_config"}), 400
    try:
        drive.save_settings(body)
    except drive.ConfigError as exc:
        return jsonify({"error": str(exc), "code": "invalid_config"}), 400
    return jsonify(_backup_config_view())


@bp.route("/api/disks/config", methods=["GET"])
def api_disks_config_get():
    """외장 Backup 디스크 설정 조회 (관리자). config.json 의 photo_index.backup."""
    return jsonify(disks.backup_config_view())


@bp.route("/api/disks/config", methods=["PUT"])
def api_disks_config_put():
    """외장 Backup 디스크 설정 저장 (관리자). 값 검증·저장만 하며 디스크를 건드리지 않습니다."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다.", "code": "invalid_config"}), 400
    try:
        disks.save_backup_config(body)
    except disks.DiskConfigError as exc:
        return jsonify({"error": str(exc), "code": "invalid_config"}), 400
    _invalidate_office_disk_cache()
    return jsonify(disks.backup_config_view())


@bp.route("/api/disks/browse", methods=["GET"])
def api_disks_browse():
    """`/mnt` 아래 디렉터리·마운트된 드라이브를 읽기 전용으로 둘러봅니다 (관리자).
    변경 작업(마운트·포맷·삭제)은 하지 않으며, `..`·심볼릭 링크로 /mnt 밖을 가리키는 경로는 거절합니다."""
    try:
        return jsonify(disks.browse_dir(request.args.get("path", "")))
    except disks.DiskBrowseError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), exc.status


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
