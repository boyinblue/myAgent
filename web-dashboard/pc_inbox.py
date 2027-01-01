# -*- coding: utf-8 -*-
"""📥 받은 파일함 — PC 탐색기의 'myAgent로 전송'(toolbox 저장소)이 사진·동영상이 아닌 파일을 올리는 API.

사진·동영상은 기존 /api/phone/upload 로 들어가 사진 보관함에 저장되고, 나머지 파일만 여기로 옵니다.
인증: 아이폰 앱·PC 업로더와 같은 `Authorization: Bearer <PHONE_UPLOAD_TOKEN>`.
저장: photo_index.media 중 한 매체의 <dir>/ 아래에 PC 에서 보낸 폴더 구조 그대로.
      config.json 의 pc_inbox {"medium": "data2", "dir": "받은파일"} 로 정하고, medium 이 없으면 여유가 가장 많은 매체를 씁니다.
같은 경로에 같은 내용이 있으면 저장하지 않고(duplicate), 내용이 다르면 덮어쓰지 않고 이름 뒤에 _1, _2 … 를 붙입니다.
"""

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from flask import Blueprint, jsonify, request

import phone_upload
import photo_index as pix
import upload_pause

DEFAULT_DIR = "받은파일"
MIN_FREE_BYTES = 1 << 30      # 받은 뒤에도 이만큼은 남깁니다
MAX_NAME_BYTES = 240          # ext4 의 이름 한도는 255바이트 (한글은 글자당 3바이트)
MAX_DEPTH = 64

bp = Blueprint("pc_inbox", __name__)
_save_lock = threading.Lock()


def register_pc_inbox_routes(app):
    app.register_blueprint(bp)


def _inbox():
    """(받은 파일함 Path, 오류 메시지). 쓸 수 있는 매체가 없으면 Path 는 None."""
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    settings = raw.get("pc_inbox") or {}
    media = raw.get("photo_index", {}).get("media", [])
    if settings.get("medium"):
        media = [m for m in media if m.get("name") == settings["medium"]]
    best, best_free, error = None, -1, "config.json 에 받은 파일함으로 쓸 매체가 없습니다"
    for m in media:
        ok, reason, _ = pix.check_medium(m)
        if not ok:
            error = f"{m.get('name')}: {reason}"
            continue
        root = Path(m["path"]).resolve()
        try:
            free = shutil.disk_usage(root).free
        except OSError as exc:
            error = f"{m.get('name')}: {exc}"
            continue
        if free > best_free:
            best, best_free = root, free
    if best is None:
        return None, error
    return best / (phone_upload._clean(settings.get("dir"), DEFAULT_DIR)), None


def _fit_name(name):
    """이름을 ext4 한도에 맞게 줄입니다 (확장자는 남김)."""
    if len(name.encode()) <= MAX_NAME_BYTES:
        return name
    stem, ext = os.path.splitext(name)
    if len(ext.encode()) > 40:
        stem, ext = name, ""
    return stem.encode()[:MAX_NAME_BYTES - len(ext.encode())].decode(errors="ignore") + ext


def clean_rel_path(value):
    """PC 가 보낸 상대 경로('폴더/하위/파일.txt')를 안전한 경로 조각 목록으로. 받은 파일함 밖을 가리키면 ValueError."""
    parts = str(value or "").replace("\\", "/").split("/")
    if not 1 <= len(parts) <= MAX_DEPTH:
        raise ValueError("X-File-Path 가 올바르지 않습니다")
    for part in parts:
        if not part.strip() or part.strip(". ") == "" or ":" in part:
            raise ValueError("X-File-Path 가 올바르지 않습니다")
    return [_fit_name(phone_upload._BAD_NAME.sub("_", part)) for part in parts]


def _place(dest, digest, size):
    """(저장할 경로, 이미 같은 내용이 있는지). 이름이 겹치고 내용이 다르면 _1, _2 … 를 붙입니다."""
    cand, n = dest, 0
    while os.path.lexists(cand):
        if phone_upload._same_uploaded_content(cand, digest, size):
            return cand, True
        n += 1
        stem, ext = os.path.splitext(dest.name)
        cand = dest.with_name(f"{stem}_{n}{ext}")
    return cand, False


def _target(inbox, parts):
    dest = inbox.joinpath(*parts)
    # 받은 파일함 안에 놓인 심볼릭 링크를 따라 밖에 쓰지 않게 합니다
    if not dest.parent.resolve().is_relative_to(inbox.resolve()):
        raise ValueError("받은 파일함 밖에는 저장할 수 없습니다")
    return dest


@bp.route("/api/phone/file", methods=["GET"])
def api_phone_file_check():
    """X-File-Path · X-File-Size · X-Content-Sha256 헤더의 파일이 이미 있는지 — 큰 파일을 다시 보내지 않기 위한 확인."""
    if not phone_upload._authorized():
        return phone_upload._deny()
    try:
        parts = clean_rel_path(phone_upload._header("X-File-Path"))
        size = int(phone_upload._header("X-File-Size"))
        inbox, error = _inbox()
        if inbox is None:
            return jsonify({"error": f"저장 매체를 쓸 수 없습니다 — {error}"}), 503
        _, exists = _place(_target(inbox, parts), phone_upload._header("X-Content-Sha256").lower(), size)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"exists": exists})


@bp.route("/api/phone/file", methods=["PUT"])
def api_phone_file():
    """본문 = 파일 그대로. 헤더: X-File-Path(상대 경로, 퍼센트 인코딩), X-Content-Sha256, X-Modified-At(ISO8601, 선택).
    응답 status: saved(저장) | duplicate(같은 경로에 같은 내용이 이미 있음)."""
    if not phone_upload._authorized():
        return phone_upload._deny()
    if request.headers.get("Transfer-Encoding"):
        return jsonify({"error": "Content-Length 가 필요합니다"}), 411
    length = request.content_length or 0
    try:
        parts = clean_rel_path(phone_upload._header("X-File-Path"))
    except ValueError as exc:
        phone_upload._drain()
        return jsonify({"error": str(exc)}), 400

    # 받는 동안 디스크를 분리하지 않도록 사진 업로드와 같은 진행 중 개수에 넣습니다
    token = phone_upload._begin_upload(parts[-1][:120], length)
    tmp = None
    try:
        if upload_pause.blocked():
            return phone_upload._paused(token)
        inbox, error = _inbox()
        if inbox is None:
            phone_upload._drain(token)
            return jsonify({"error": f"저장 매체를 쓸 수 없습니다 — {error}"}), 503
        incoming = inbox / ".incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        phone_upload._remove_stale_parts(incoming)
        if shutil.disk_usage(incoming).free < length + MIN_FREE_BYTES:
            phone_upload._drain(token)
            return jsonify({"error": "서버 저장 공간이 부족합니다", "code": "no_space"}), 507
        dest = _target(inbox, parts)
        tmp = incoming / f"{uuid.uuid4().hex}.part"
        h, size, last_touch = hashlib.sha256(), 0, time.time()
        with open(tmp, "wb") as out:
            while chunk := request.stream.read(phone_upload.CHUNK):
                out.write(chunk)
                h.update(chunk)
                size += len(chunk)
                phone_upload._track_received(token, size)
                if time.time() - last_touch >= phone_upload.ACTIVITY_TOUCH_SECONDS:
                    last_touch = time.time()
                    phone_upload._touch_activity(last_touch)
        digest = h.hexdigest()
        if size != length:
            raise ValueError(f"받은 크기({size})가 Content-Length({length})와 다릅니다")
        if phone_upload._header("X-Content-Sha256").lower() != digest:
            raise ValueError("받은 내용의 SHA-256 이 보낸 값과 다릅니다")
        modified = phone_upload._parse_time(phone_upload._header("X-Modified-At"))
        if modified:
            os.utime(tmp, (modified.timestamp(), modified.timestamp()))
        with _save_lock:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest, exists = _place(dest, digest, size)
            if not exists:
                os.replace(tmp, dest)
        return jsonify({"status": "duplicate" if exists else "saved", "sha256": digest,
                        "path": dest.relative_to(inbox.parent).as_posix()})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"저장 실패: {exc}"}), 500
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        phone_upload._end_upload(token)
