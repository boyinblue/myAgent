# -*- coding: utf-8 -*-
"""🎙 아이폰 음성 메모(myAgent Voice) 업로드 API.

- 아이폰 앱(myAgent 사진)의 `🎙 녹음` 탭·위젯이 녹음한 `.m4a`(AAC 44.1kHz 모노 128kbps)를 받습니다.
- 인증은 기존 아이폰 앱 업로드(`phone_upload.py`)와 같은 Bearer 토큰(`PHONE_UPLOAD_TOKEN`)을 쓰고,
  대시보드에 로그인한 사용자(로컬 모드 포함)도 올릴 수 있습니다.
- 저장: `.runtime/voice_notes/YYYY-MM/voice_YYYYMMDD_HHMMSS_<id>.<ext>` (임시 파일에 쓰고 `os.replace` 로 원자적 교체)
- 메타데이터: `.runtime/voice_notes/index.json` (임시 파일 + `os.replace` 로 원자적 교체)
- 음성 인식(선택): `tools/photo_stt.py` 의 Whisper 전사 함수를 백그라운드 데몬 스레드에서 시도합니다.
  실패하거나 LLM 이 꺼져 있어도 업로드는 200 으로 성공하고 파일은 안전하게 보관됩니다.
  상태: `pending` → `done` | `failed`

라우트
    POST   /api/voice/upload          (Bearer 기기 토큰 또는 로그인 사용자) multipart: file, title, duration_sec, recorded_at
    GET    /api/voice/list            (관리자) 최근 녹음 목록
    GET    /api/voice/<voice_id>/audio (관리자) 오디오 파일 스트리밍/재생 (Range 지원)
    DELETE /api/voice/<voice_id>      (관리자) 녹음·파일 삭제
    POST   /api/voice/<voice_id>/transcribe (관리자) 수동 재전사 — 누르면 Whisper 전사를 다시 돌립니다

관리자 전용 라우트의 관문: 비로그인은 401 `login_required`, 로그인한 비관리자는 403 `admin_required`.
음성 메모는 개인 녹음이므로 업로드(POST /api/voice/upload)만 기기 토큰·로그인 사용자에게 열어 두고,
목록·재생·삭제·재전사는 모두 관리자만 씁니다.
"""

import hashlib
import hmac
import json
import mimetypes
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VOICE_ROOT = Path(os.environ.get("DASHBOARD_VOICE_DIR") or (PROJECT_ROOT / ".runtime" / "voice_notes"))

ALLOWED_EXTENSIONS = (".m4a", ".mp3", ".wav", ".aac")
MAX_UPLOAD_BYTES = 100 * 1024 * 1024          # 100MB
CHUNK = 1 << 20
MAX_TITLE_LEN = 200
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
LOGIN_REQUIRED_MESSAGE = "로그인이 필요합니다."
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TRANSCRIBE_RUNNING_MESSAGE = "이미 전사 중입니다."

bp = Blueprint("voice", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False}
_lock = threading.RLock()
_stt_running = set()   # 지금 전사 스레드가 도는 voice_id — 같은 녹음을 두 번 전사하지 않습니다

_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_SUBTITLE_LINE = re.compile(r"^\S+\s+-->\s+\S+\s+(.+)$")


# ---------------------------------------------------------------- 공통 도우미

def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _tokens():
    return [t.strip() for t in os.getenv("PHONE_UPLOAD_TOKEN", "").split(",") if len(t.strip()) >= 16]


def _bearer_authorized():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    given = header[7:].strip().encode()
    return any(hmac.compare_digest(given, t.encode()) for t in _tokens())


def _is_authenticated():
    try:
        return bool(_auth["is_authenticated"]())
    except Exception:
        return False


def _is_admin():
    try:
        return bool(_auth["is_admin"]())
    except Exception:
        return False


def _login_required():
    return jsonify({"error": LOGIN_REQUIRED_MESSAGE, "code": "login_required"}), 401


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _require_admin():
    """관리자 전용 관문 — 비로그인은 401 login_required, 로그인한 비관리자는 403 admin_required."""
    if not _is_authenticated():
        return _login_required()
    if not _is_admin():
        return _admin_required()
    return None


def _upload_deny():
    """기기 토큰도 없고 로그인도 아닌 업로드 요청 — phone_upload.py 와 같은 문구·상태 코드."""
    if not _tokens():
        return jsonify({"error": "서버에 PHONE_UPLOAD_TOKEN(16자 이상)이 설정되어 있지 않습니다"}), 503
    return jsonify({"error": "토큰이 맞지 않습니다"}), 401


def _index_path():
    return Path(VOICE_ROOT) / "index.json"


def _read_items():
    path = _index_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("items")
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and item.get("id")]


def _write_items(items):
    """index.json 을 임시 파일에 쓰고 os.replace 로 교체합니다."""
    root = Path(VOICE_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    path = _index_path()
    fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=str(root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "items": list(items)}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _clean(name, fallback):
    name = _BAD_NAME.sub("_", (name or "").strip()).strip(". ")
    return name[:120] or fallback


def _parse_duration(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0 or seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return round(seconds, 2)


def _parse_time(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone() if dt.tzinfo else dt


def _guess_mime(ext):
    return {
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".aac": "audio/aac",
    }.get(ext.lower()) or mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"


def public_view(entry):
    """응답에 내보내는 필드만 골라 새 사전으로 돌려줍니다 (내부 파일 경로는 숨김)."""
    keys = ("id", "filename", "original_name", "title", "duration_sec", "size_bytes",
            "recorded_at", "uploaded_at", "content_type", "sha256", "stt_status", "transcript", "stt_error")
    return {key: entry.get(key) for key in keys}


def _file_path(entry):
    """항목의 오디오 파일 경로. voice_notes 밖으로 벗어나는 경로는 허용하지 않습니다."""
    rel = str(entry.get("path") or "")
    if not rel:
        return None
    root = Path(VOICE_ROOT).resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


# ---------------------------------------------------------------- 음성 인식 (선택)

def _plain_transcript(raw):
    """`photo_stt.transcribe` 의 '시작 --> 끝 내용' 줄들에서 시각을 떼고 말만 남깁니다."""
    text = str(raw or "").strip()
    if not text:
        return ""
    lines = []
    for line in text.splitlines():
        match = _SUBTITLE_LINE.match(line.strip())
        if match:
            lines.append(match.group(1).strip())
        elif line.strip():
            lines.append(line.strip())
    return " ".join(part for part in lines if part).strip()


def transcribe_audio(path):
    """tools/photo_stt.py 의 Whisper 전사 기능을 재사용해 (평문, 원본 자막) 을 돌려줍니다."""
    import sys
    tools_dir = str(PROJECT_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import photo_stt
    cfg = photo_stt.load_stt_config()
    raw = photo_stt.transcribe(cfg, str(path))
    return _plain_transcript(raw), raw


def _update_item(voice_id, **changes):
    with _lock:
        items = _read_items()
        for index, item in enumerate(items):
            if item.get("id") == voice_id:
                updated = dict(item)
                updated.update(changes)
                items[index] = updated
                _write_items(items)
                return updated
    return None


def _stt_worker(voice_id, path):
    try:
        text, raw = transcribe_audio(path)
        _update_item(voice_id, stt_status="done", transcript=text, transcript_raw=raw,
                     stt_error=None, stt_at=_now_iso())
    except Exception as exc:   # LLM 꺼짐·ffmpeg 오류 등 — 파일은 그대로 두고 실패만 기록
        _update_item(voice_id, stt_status="failed", stt_error=f"{type(exc).__name__}: {str(exc)[:300]}",
                     stt_at=_now_iso())
    finally:
        with _lock:
            _stt_running.discard(voice_id)


def _start_stt(voice_id, path):
    """전사 스레드를 시작합니다. 같은 녹음을 이미 전사 중이면 False."""
    with _lock:
        if voice_id in _stt_running:
            return False
        _stt_running.add(voice_id)
    thread = threading.Thread(target=_stt_worker, args=(voice_id, str(path)), name=f"voice-stt-{voice_id}", daemon=True)
    thread.start()
    return True


def _schedule_stt(entry, path):
    if os.getenv("DASHBOARD_VOICE_STT", "1").strip() == "0":
        return
    _start_stt(entry["id"], path)


# ---------------------------------------------------------------- Flask 라우트

def register_voice_routes(app, is_authenticated, is_admin):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    app.register_blueprint(bp)


@bp.route("/api/voice/upload", methods=["POST"])
def api_voice_upload():
    """multipart/form-data: file(필수), title, duration_sec, recorded_at (선택).
    인증: Authorization Bearer PHONE_UPLOAD_TOKEN 또는 로그인 세션(로컬 모드 포함)."""
    if not _is_authenticated() and not _bearer_authorized():
        return _upload_deny()

    upload = request.files.get("file")
    if upload is None or not (upload.filename or "").strip():
        return jsonify({"error": "file 필드에 음성 파일이 필요합니다"}), 400

    original_name = os.path.basename(upload.filename.replace("\\", "/")).strip()
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"error": "지원하지 않는 형식입니다 (.m4a, .mp3, .wav, .aac)"}), 400

    title = (request.form.get("title") or "").strip()[:MAX_TITLE_LEN] or Path(original_name).stem[:MAX_TITLE_LEN] or "음성 메모"
    duration_sec = _parse_duration(request.form.get("duration_sec"))
    recorded_dt = _parse_time(request.form.get("recorded_at")) or datetime.now().astimezone()
    recorded_at = recorded_dt.isoformat(timespec="seconds")

    voice_id = uuid.uuid4().hex[:12]
    month = f"{recorded_dt:%Y-%m}"
    folder = Path(VOICE_ROOT) / month
    folder.mkdir(parents=True, exist_ok=True)
    filename = _clean(f"voice_{recorded_dt:%Y%m%d_%H%M%S}_{voice_id}{ext}", f"voice_{voice_id}{ext}")
    dest = folder / filename
    fd, tmp_name = tempfile.mkstemp(prefix=".voice.", suffix=".part", dir=str(folder))
    tmp = Path(tmp_name)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = upload.stream.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    out.close()
                    tmp.unlink(missing_ok=True)
                    return jsonify({"error": f"파일이 너무 큽니다 (최대 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB)"}), 413
                out.write(chunk)
                digest.update(chunk)
        if size == 0:
            tmp.unlink(missing_ok=True)
            return jsonify({"error": "빈 파일입니다"}), 400
        sha256 = digest.hexdigest()

        with _lock:
            items = _read_items()
            duplicate = next((item for item in items if item.get("sha256") == sha256), None)
            if duplicate is not None:
                tmp.unlink(missing_ok=True)
                return jsonify({"ok": True, "status": "duplicate", "duplicate": True,
                                "id": duplicate.get("id"), "entry": public_view(duplicate)})
            os.replace(tmp, str(dest))
            entry = {
                "id": voice_id,
                "filename": filename,
                "original_name": original_name,
                "title": title,
                "duration_sec": duration_sec,
                "size_bytes": size,
                "recorded_at": recorded_at,
                "uploaded_at": _now_iso(),
                "content_type": _guess_mime(ext),
                "sha256": sha256,
                "path": f"{month}/{filename}",
                "stt_status": "pending",
                "transcript": None,
                "stt_error": None,
            }
            items.insert(0, entry)
            _write_items(items)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return jsonify({"error": f"저장 실패: {exc}"}), 500
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    _schedule_stt(entry, dest)
    return jsonify({"ok": True, "status": "saved", "duplicate": False, "id": voice_id, "entry": public_view(entry)})


@bp.route("/api/voice/list", methods=["GET"])
def api_voice_list():
    denied = _require_admin()
    if denied:
        return denied
    try:
        limit = int(request.args.get("limit") or DEFAULT_LIST_LIMIT)
    except (TypeError, ValueError):
        limit = DEFAULT_LIST_LIMIT
    limit = max(1, min(MAX_LIST_LIMIT, limit))
    with _lock:
        items = _read_items()
    items.sort(key=lambda item: (str(item.get("recorded_at") or ""), str(item.get("uploaded_at") or "")), reverse=True)
    visible = [public_view(item) for item in items[:limit]]
    return jsonify({"ok": True, "items": visible, "count": len(visible), "total": len(items)})


@bp.route("/api/voice/<voice_id>/audio", methods=["GET"])
def api_voice_audio(voice_id):
    denied = _require_admin()
    if denied:
        return denied
    with _lock:
        entry = next((item for item in _read_items() if item.get("id") == voice_id), None)
    if entry is None:
        return jsonify({"error": "녹음을 찾을 수 없습니다"}), 404
    path = _file_path(entry)
    if path is None or not path.is_file():
        return jsonify({"error": "오디오 파일이 없습니다"}), 404
    return send_file(str(path), mimetype=entry.get("content_type") or _guess_mime(Path(entry.get("filename", "")).suffix),
                     conditional=True, download_name=entry.get("filename"))


@bp.route("/api/voice/<voice_id>/transcribe", methods=["POST"])
def api_voice_transcribe(voice_id):
    """수동 재전사 — 관리자가 버튼을 직접 눌렀을 때만 Whisper 전사를 다시 돌립니다.
    응답 200: 전사를 시작(pending)했고, 같은 녹음이 이미 전사 중이면 409."""
    denied = _require_admin()
    if denied:
        return denied
    with _lock:
        entry = next((item for item in _read_items() if item.get("id") == voice_id), None)
        running = voice_id in _stt_running
    if entry is None:
        return jsonify({"error": "녹음을 찾을 수 없습니다"}), 404
    path = _file_path(entry)
    if path is None or not path.is_file():
        return jsonify({"error": "오디오 파일이 없습니다"}), 404
    if running:
        return jsonify({"error": TRANSCRIBE_RUNNING_MESSAGE, "code": "transcribe_running"}), 409
    # 이전 전사 글이 있으면 새 전사가 끝날 때까지 그대로 둡니다 (실패해도 읽을 글이 남게)
    updated = _update_item(voice_id, stt_status="pending", stt_error=None, stt_at=None)
    if updated is None:
        return jsonify({"error": "녹음을 찾을 수 없습니다"}), 404
    if not _start_stt(voice_id, path):
        return jsonify({"error": TRANSCRIBE_RUNNING_MESSAGE, "code": "transcribe_running"}), 409
    return jsonify({"ok": True, "id": voice_id, "entry": public_view(updated)})


@bp.route("/api/voice/<voice_id>", methods=["DELETE"])
def api_voice_delete(voice_id):
    denied = _require_admin()
    if denied:
        return denied
    with _lock:
        items = _read_items()
        entry = next((item for item in items if item.get("id") == voice_id), None)
        if entry is None:
            return jsonify({"error": "녹음을 찾을 수 없습니다"}), 404
        items = [item for item in items if item.get("id") != voice_id]
        _write_items(items)
    path = _file_path(entry)
    if path is not None and path.exists():
        try:
            path.unlink()
        except OSError:
            pass
    return jsonify({"ok": True, "id": voice_id})
