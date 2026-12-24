"""아이폰 앱(myAgent Photos)이 사진을 올리는 API.

인증: 요청 헤더 `Authorization: Bearer <토큰>`. 토큰은 .env 의 PHONE_UPLOAD_TOKEN (여러 개면 쉼표로 구분).
저장: config.json photo_index.media 중 phone_upload.medium 매체의 <phone_upload.dir>/<YY>년도/<YYYYMM>/ 아래
      (기본 Pictures → Pictures/26년도/202612/ — USB 자동 복사와 같은 사진 폴더 규칙).
      매체가 연결되어 있지 않으면(SD카드에 쓰는 사고 방지) 503 을 돌려줍니다.
일시 중지(upload_pause)이거나 디스크를 일부러 분리해 둔 동안에는 error 없는 503 을 돌려줍니다 (_paused).
중복 방지 (같은 사진을 두 번 저장하지 않음):
  1) 기기별 (device_id, asset_id) 기록 — 앱이 다시 설치되어도 /api/phone/known 으로 이미 보낸 것을 알 수 있습니다.
  2) 내용 SHA-256 — 이미 인덱스(photos)에 있거나 예전에 받은 내용이면 파일을 저장하지 않고 기록만 남깁니다.
본문은 multipart 가 아니라 파일 그대로(raw) 받습니다. iOS 백그라운드 URLSession 의 uploadTask(fromFile:) 와 맞고,
큰 동영상도 SD카드의 임시 폴더를 거치지 않고 매체 안의 .incoming 폴더로 바로 씁니다.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from flask import Blueprint, jsonify, request

import office
import photo_ai
import photo_index as pix
import photo_stt
import storage_overflow
import upload_pause

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CHUNK = 1 << 20
PAUSED_DRAIN = 4 << 20   # 일시 중지 응답 전에 읽어 버리는 본문 크기

bp = Blueprint("phone_upload", __name__)
_save_lock = threading.Lock()
_scan_hook = {"start": None, "running": lambda: False}
_schema_done = set()
_pairing_schema_done = set()

# 1회용 QR 페어링 — 관리자 화면에서 만든 짧은 코드(5분 만료 · 1회 사용)를 아이폰 앱이 받아
# 사진 업로드 토큰(PHONE_UPLOAD_TOKEN)으로 교환합니다. QR·DB 에는 토큰 원문이 아니라 해시만 저장합니다.
PAIRING_TTL_SECONDS = 300
PAIRING_MAX_FAILURES = 10            # 같은 IP 에서 window 동안 실패 허용 횟수 (브루트포스 방지)
PAIRING_RATE_WINDOW_SECONDS = 60
DEFAULT_EXTERNAL_URL = "https://boyinblue.duckdns.org"
ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
LOGIN_REQUIRED_MESSAGE = "로그인이 필요합니다."

PAIRING_SCHEMA = """
CREATE TABLE IF NOT EXISTS phone_pairing_codes (
    code_hash TEXT PRIMARY KEY,          -- 페어링 코드의 SHA-256 (원문은 저장하지 않음)
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    lan_url TEXT NOT NULL,
    external_url TEXT
);
CREATE INDEX IF NOT EXISTS idx_phone_pairing_expires ON phone_pairing_codes(expires_at);
"""

# register_phone_routes 로 app 의 인증 함수를 넘겨받습니다 (관리자 확인용)
_auth_hooks = {"is_authenticated": None, "is_admin": None}
_pairing_rate_lock = threading.Lock()
_pairing_failures = {}   # ip -> [실패 시각(epoch 초), ...]

# 지금 받고 있는 파일 수와 마지막 업로드 활동 시각(epoch 초). office.py 의 Porter 상태가 이걸 읽습니다.
# DB(phone_uploads)에는 파일을 끝까지 받고 저장한 뒤에만 기록이 남으므로, 큰 동영상을 오래 보내는 동안이나
# 이미 받은 사진(already)·같은 내용(duplicate)을 확인하는 동안에도 Porter 가 작업 중임을 알 수 있게 여기서 따로 셉니다.
_activity_lock = threading.Lock()
_activity = {"in_flight": 0, "last_activity": 0.0}
_active_uploads = {}   # token -> {file_name, size, received, started}: 지금 받는 중인 파일 (포터 진행 표시용)
ACTIVITY_TOUCH_SECONDS = 1.0   # 청크를 받는 동안 마지막 활동 시각을 갱신하는 최소 간격(초)


def upload_activity():
    """지금 받고 있는 파일 개수·마지막 업로드 활동 시각과 가장 최근에 시작한 업로드의 파일 이름·크기·받은 바이트.
    {"in_flight": int, "last_activity": float, "current": {file_name, size, received} | None}"""
    with _activity_lock:
        current = None
        if _activity["in_flight"] > 0 and _active_uploads:
            token, item = max(_active_uploads.items(), key=lambda kv: kv[1].get("started", 0.0))
            current = {"file_name": item.get("file_name", ""), "size": int(item.get("size") or 0),
                       "received": int(item.get("received") or 0)}
        return {"in_flight": _activity["in_flight"], "last_activity": _activity["last_activity"], "current": current}


def _begin_upload(file_name="", size=0):
    """파일 하나를 받기 시작합니다 (finally 의 _end_upload 와 항상 짝을 이룹니다)."""
    token = uuid.uuid4().hex
    with _activity_lock:
        _activity["in_flight"] += 1
        _activity["last_activity"] = time.time()
        _active_uploads[token] = {"file_name": file_name or "", "size": int(size or 0), "received": 0, "started": time.time()}
    return token


def _end_upload(token=None):
    with _activity_lock:
        _activity["in_flight"] = max(0, _activity["in_flight"] - 1)
        if token is not None:
            _active_uploads.pop(token, None)
        elif _active_uploads:   # 토큰 없이 부른 경우(예전 호출부·테스트)에는 가장 최근 업로드를 정리합니다
            _active_uploads.pop(max(_active_uploads.items(), key=lambda kv: kv[1].get("started", 0.0))[0], None)


def _track_received(token, received):
    """받는 중인 파일의 지금까지 받은 바이트 수를 기록합니다 (포터 진행률 표시용)."""
    if token is None:
        return
    with _activity_lock:
        item = _active_uploads.get(token)
        if item is not None:
            item["received"] = int(received)


def _touch_activity(now=None):
    with _activity_lock:
        _activity["last_activity"] = time.time() if now is None else now


SCHEMA = """
CREATE TABLE IF NOT EXISTS phone_uploads (
    device_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,              -- iOS PHAsset.localIdentifier
    sha256 TEXT NOT NULL,
    rel_path TEXT,                       -- 매체 루트 기준 저장 경로 (같은 내용이 이미 있었으면 NULL)
    file_name TEXT,
    size_bytes INTEGER,
    created_at TEXT,                     -- 아이폰이 알려준 촬영 시각
    uploaded_at TEXT NOT NULL,
    PRIMARY KEY (device_id, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_phone_uploads_sha ON phone_uploads(sha256);
"""

_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def register_phone_routes(app, start_scan=None, scan_running=None, is_authenticated=None, is_admin=None):
    if start_scan:
        _scan_hook["start"] = start_scan
    if scan_running:
        _scan_hook["running"] = scan_running
    if is_authenticated:
        _auth_hooks["is_authenticated"] = is_authenticated
    if is_admin:
        _auth_hooks["is_admin"] = is_admin
    # 저장공간 부족으로 보조 드라이브에 임시 저장했던 파일이 원래 매체로 옮겨지면 그때 인덱싱합니다.
    storage_overflow.add_migration_hook(_on_overflow_migrated)
    app.register_blueprint(bp)


def _settings():
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    s = dict(raw.get("phone_upload") or {})
    s.setdefault("dir", "Pictures")
    media = raw.get("photo_index", {}).get("media", [])
    s["medium"] = next((m for m in media if m.get("name") == s.get("medium")), media[0] if media else None)
    return s


def _tokens():
    return [t.strip() for t in os.getenv("PHONE_UPLOAD_TOKEN", "").split(",") if len(t.strip()) >= 16]


def _authorized():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    given = header[7:].strip().encode()
    return any(hmac.compare_digest(given, t.encode()) for t in _tokens())


def _deny():
    if not _tokens():
        return jsonify({"error": "서버에 PHONE_UPLOAD_TOKEN(16자 이상)이 설정되어 있지 않습니다"}), 503
    return jsonify({"error": "토큰이 맞지 않습니다"}), 401


def _db():
    cfg = pix.load_config()
    conn = sqlite3.connect(cfg["db_path"], timeout=pix.DB_CONNECT_TIMEOUT)
    conn.row_factory = sqlite3.Row
    pix.tune_connection(conn, cfg["db_path"])
    key = str(cfg["db_path"])
    if key not in _schema_done:
        pix.with_db_retry(conn, lambda: conn.executescript(SCHEMA))
        _schema_done.add(key)
    return conn


def _root():
    """(업로드 루트 Path, 오류 메시지). 매체가 연결되어 있지 않으면 루트는 None."""
    s = _settings()
    m = s["medium"]
    if not m:
        return None, "config.json photo_index.media 에 매체가 없습니다"
    ok, reason, _ = pix.check_medium(m)
    if not ok:
        return None, f"{m.get('name')}: {reason}"
    return Path(m["path"]).resolve(), s["dir"].strip("/") or "Pictures"


def pictures_folder(when, root_dir="Pictures"):
    """사진 저장 폴더(매체 루트 기준 상대 경로): <root_dir>/<YY>년도/<YYYYMM>.
    USB 자동 복사(iphone-usb-sync.sh)와 같은 규칙입니다. 예: 2026-12-16 20:06 → Pictures/26년도/202612."""
    when = when or datetime.now()
    base = (root_dir or "").strip("/") or "Pictures"
    return f"{base}/{when.year % 100:02d}년도/{when:%Y%m}"


def _clean(name, fallback):
    name = _BAD_NAME.sub("_", (name or "").strip()).strip(". ")
    return name[:120] or fallback


def _header(name, default=""):
    return unquote(request.headers.get(name, default)).strip()


def _paused(token=None):
    """일시 중지 응답. 앱은 503 에 error 가 있으면 대기열을 비우고 멈추지만, error 가 없으면 서버가 잠시 쉬는 것으로 보고
    간격을 늘려 가며(최대 5분) 스스로 다시 보냅니다. 그래서 error 대신 message 로 알립니다.
    본문은 조금만 읽고 끊습니다 (큰 동영상을 버리려고 끝까지 받지 않게. 앱은 연결이 끊겨도 똑같이 다시 보냄)."""
    _drain(token, limit=PAUSED_DRAIN)
    resp = jsonify({"status": "paused", "message": upload_pause.MESSAGE})
    resp.headers["Retry-After"] = "300"
    resp.headers["Connection"] = "close"
    return resp, 503


def _known(conn, device_id, asset_id):
    return conn.execute("SELECT sha256, rel_path FROM phone_uploads WHERE device_id = ? AND asset_id = ?",
                        (device_id, asset_id)).fetchone()


@bp.route("/api/phone/ping")
def api_phone_ping():
    if not _authorized():
        return _deny()
    root, sub = _root()
    if upload_pause.blocked():
        root, sub = None, upload_pause.MESSAGE
    return jsonify({"ok": True, "storage_ready": root is not None, "storage_error": None if root else sub,
                    "server_time": pix.now_iso()})


@bp.route("/api/phone/known", methods=["POST"])
def api_phone_known():
    """body: {device_id, asset_ids: [...]} → 그중 이미 받은 asset_id 목록. 앱을 다시 설치했을 때 기록 복구용."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True) or {}
    device_id = str(body.get("device_id") or "").strip()
    ids = [str(i) for i in (body.get("asset_ids") or [])][:5000]
    if not device_id:
        return jsonify({"error": "device_id 가 없습니다"}), 400
    conn = _db()
    try:
        known = []
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            known += [r[0] for r in conn.execute(
                f"SELECT asset_id FROM phone_uploads WHERE device_id = ? AND asset_id IN ({','.join('?' * len(part))})",
                (device_id, *part))]
        total = conn.execute("SELECT COUNT(*) FROM phone_uploads WHERE device_id = ?", (device_id,)).fetchone()[0]
    finally:
        conn.close()
    return jsonify({"known": known, "total_for_device": total})


@bp.route("/api/phone/upload", methods=["PUT", "POST"])
def api_phone_upload():
    """본문 = 파일 그대로. 헤더: X-Device-Id, X-Device-Name, X-Asset-Id, X-File-Name, X-Created-At (ISO8601),
    X-Content-Sha256(선택, 있으면 받은 내용과 비교). 이름·ID 헤더는 퍼센트 인코딩해도 됩니다.
    응답 status: saved(새로 저장) | duplicate(같은 내용이 이미 있음) | already(이 사진은 전에 받음)."""
    if not _authorized():
        return _deny()
    device_id = _header("X-Device-Id")
    asset_id = _header("X-Asset-Id")
    if not device_id or not asset_id:
        return jsonify({"error": "X-Device-Id, X-Asset-Id 헤더가 필요합니다"}), 400

    # 어떤 경로로 끝나든 finally 에서 in_flight 를 되돌립니다. 받는 중인 파일 이름·크기는 포터 진행 표시에 씁니다.
    upload_token = _begin_upload(_header("X-File-Name")[:120], request.content_length or 0)
    try:
        # _begin_upload 다음에 확인해야, 디스크 분리(office)가 새 업로드를 막은 뒤 세는 in_flight 에 빠지는 것이 없습니다
        if upload_pause.blocked():
            return _paused(upload_token)
        conn = _db()
        try:
            prev = _known(conn, device_id, asset_id)
            if prev:
                _drain(upload_token)
                _touch_activity()
                return jsonify({"status": "already", "sha256": prev["sha256"], "path": prev["rel_path"]})

            root, sub = _root()
            if root is None:
                if upload_pause.is_detached():
                    return _paused(upload_token)
                _drain(upload_token)
                return jsonify({"error": f"저장 매체를 쓸 수 없습니다 — {sub}"}), 503
            upload_pause.set_detached(False)   # 디스크가 돌아왔으므로 다음에 빠지면 고장으로 알립니다

            # 원래 매체 여유가 기준보다 낮으면 보조 드라이브에 임시 저장합니다.
            # 받는 도중의 .incoming 임시 파일도 고른 드라이브에 써서 원래 매체를 더 채우지 않습니다.
            target_root, overflowed = storage_overflow.pick_target_dir(root)
            incoming = target_root / sub / ".incoming"   # 점으로 시작하는 폴더는 사진 스캔에서 빠집니다
            incoming.mkdir(parents=True, exist_ok=True)
            _remove_stale_parts(incoming)
            tmp = incoming / f"{uuid.uuid4().hex}.part"
            h, size = hashlib.sha256(), 0
            last_touch = time.time()
            try:
                with open(tmp, "wb") as out:
                    while True:
                        chunk = request.stream.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
                        _track_received(upload_token, size)
                        now_t = time.time()   # 큰 동영상을 받는 동안에도 Porter 가 작업 중임을 알리도록 (1초에 한 번만)
                        if now_t - last_touch >= ACTIVITY_TOUCH_SECONDS:
                            _touch_activity(now_t)
                            last_touch = now_t
                digest = h.hexdigest()
                expected_len = request.content_length
                if expected_len is not None and expected_len != size:
                    raise ValueError(f"받은 크기({size})가 Content-Length({expected_len})와 다릅니다")
                want = _header("X-Content-Sha256").lower()
                if want and want != digest:
                    raise ValueError("받은 내용의 SHA-256 이 앱이 보낸 값과 다릅니다")
                if size == 0:
                    raise ValueError("빈 파일입니다")

                created = _parse_time(_header("X-Created-At"))
                file_name = _clean(_header("X-File-Name"), f"IMG_{digest[:8]}")
                now = pix.now_iso()
                with _save_lock:
                    prev = _known(conn, device_id, asset_id)
                    if prev:   # 같은 사진이 동시에 두 번 온 경우
                        _touch_activity()
                        return jsonify({"status": "already", "sha256": prev["sha256"], "path": prev["rel_path"]})
                    dup = conn.execute("SELECT 1 FROM photos WHERE sha256 = ?", (digest,)).fetchone() if _has_photos(conn) else None
                    dup = dup or conn.execute("SELECT 1 FROM phone_uploads WHERE sha256 = ? AND rel_path IS NOT NULL",
                                              (digest,)).fetchone()
                    # 정리함(photo_trash)에서 지운 사진(복원되지 않은 것)은 다시 저장하지 않습니다.
                    # 다른 폰이나 PC/USB 로 넣었다가 대시보드에서 지운 사진이 다시 올라와 되살아나는 것을 막습니다.
                    # 정리함에서 복원(restored_at)하면 이 검사에 걸리지 않아 다시 올라올 수 있습니다. 영구 삭제(purged_at)된
                    # 기록은 restored_at 이 비어 있으므로 계속 차단됩니다.
                    deleted_in_trash = bool(not dup and _deleted_in_trash(conn, digest))
                    rel = None
                    if not dup and not deleted_in_trash:
                        # 저장 위치는 기기 이름과 상관없이 <dir>/<YY>년도/<YYYYMM>/ (촬영 시각 X-Created-At 기준)
                        when = created or datetime.now()
                        folder = target_root / pictures_folder(when, sub)
                        folder.mkdir(parents=True, exist_ok=True)
                        dest = _unique(folder / file_name)
                        os.replace(tmp, dest)
                        if created:
                            ts = created.timestamp()
                            os.utime(dest, (ts, ts))
                        rel = str(dest.relative_to(target_root))   # 원래 매체 기준 상대 경로 (이동 후에도 같은 경로)
                        if overflowed:
                            # 공간이 생기면 원래 매체의 <root>/<rel> 로 자동 이동하도록 기록합니다
                            storage_overflow.record_staged(
                                sha256=digest, staging_path=dest, target_path=root / rel,
                                size_bytes=size, source="phone_upload", rel_path=rel, primary_dir=str(root))
                    def record_upload():
                        conn.execute(
                            """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes,
                                   created_at, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (device_id, asset_id, digest, rel, file_name, size,
                             created.isoformat(timespec="seconds") if created else None, now))
                        conn.commit()

                    pix.with_db_retry(conn, record_upload, immediate=True)
                _touch_activity()   # saved·duplicate 로 끝난 것도 방금 한 일로 칩니다
                # iOS 앱(Uploader.swift)은 status 가 saved·duplicate·already 일 때만 성공으로 보고 대기열에서 지웁니다.
                # 그래서 삭제된 사진 재업로드 차단은 기존 앱과도 호환되는 duplicate 로 답하고 deleted·reason 을 덧붙입니다.
                status = "duplicate" if (dup or deleted_in_trash) else "saved"
                if status == "saved":
                    if overflowed:
                        # 원래 매체로 옮겨진 뒤 _on_overflow_migrated 훅이 인덱싱과 Pixel·Scribe 전달을 이어서 합니다
                        print(f"[i] 저장공간 부족으로 보조 드라이브에 임시 저장: {rel} → {root / rel}", flush=True)
                    else:   # 새로 저장한 파일은 바로 인덱싱해 Pixel·Scribe 에게 건넵니다
                        try:
                            _after_upload_saved(conn, root, rel)
                        except Exception as exc:   # 이 단계가 어려도 저장 성공 응답은 그대로 돌려줍니다
                            print(f"[!] 업로드 후 처리 실패 ({rel}): {type(exc).__name__}: {exc}", flush=True)
                payload = {"status": status, "sha256": digest, "path": rel}
                if deleted_in_trash:
                    payload["deleted"] = True
                    payload["reason"] = "photo_trash"
                if status == "saved" and overflowed:
                    payload["staged"] = True
                return jsonify(payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            except OSError as exc:
                return jsonify({"error": f"저장 실패: {exc}"}), 500
            finally:
                if tmp.exists():
                    tmp.unlink()
        finally:
            conn.close()
    finally:
        _end_upload(upload_token)


@bp.route("/api/phone/sync-done", methods=["POST"])
def api_phone_sync_done():
    """앱이 한 차례 전송을 마치면 부릅니다. 새로 저장한 파일이 있으면 사진 스캔을 시작해 대시보드에 나오게 합니다."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True) or {}
    if not int(body.get("saved") or 0):
        return jsonify({"scan": "not_needed"})
    if _scan_hook["running"]():
        return jsonify({"scan": "already_running"})
    if not _scan_hook["start"]:
        return jsonify({"scan": "unavailable"})
    try:
        return jsonify({"scan": _scan_hook["start"]()})
    except Exception as exc:
        return jsonify({"scan": "failed", "error": str(exc)}), 500


def _photo_schema(conn):
    """사진 DB 스키마를 준비합니다 (앱이 처음 사진을 보내는 날에도 인덱싱·분석 대상을 판단할 수 있게)."""
    if not _has_photos(conn):
        conn.executescript(pix.SCHEMA)
    pix.migrate(conn)


def _index_saved(conn, root, rel):
    """방금 저장한 파일 하나를 photos·photo_files 에 반영하고 photos.id 를 돌려줍니다."""
    cfg = pix.load_config()
    m = _settings()["medium"]
    ok, reason, info = pix.check_medium(m)
    if not ok:
        raise RuntimeError(f"매체를 인덱싱할 수 없습니다: {reason}")
    pix.with_db_retry(conn, lambda: _photo_schema(conn))

    def upsert():
        mid = pix.upsert_medium(conn, m, info, root)
        conn.commit()
        return mid

    media_id = pix.with_db_retry(conn, upsert, immediate=True)
    prev_row = conn.execute("SELECT size_bytes, modified_at, photo_id FROM photo_files WHERE media_id = ? AND rel_path = ?",
                            (media_id, rel)).fetchone()
    prev = tuple(prev_row) if prev_row else None
    photo_id = pix.index_file(conn, cfg, m, root, media_id, root / rel, prev=prev, actor="iPhone 업로드")
    if photo_id is None:
        raise RuntimeError("파일을 읽지 못해 인덱싱하지 못했습니다")
    return photo_id


def _lock_held(path):
    try:
        return pix._lock_holder(path) is not None
    except OSError:
        return False


def _has_photo(rows, photo_id):
    for row in rows:
        try:
            if row["id"] == photo_id:
                return True
        except (IndexError, KeyError, TypeError):
            continue
    return False


def _trigger_pixel(conn, photo_id):
    """Pixel(photo_ai)에게 새 사진·동영상 분석을 시킵니다. 이미 돌고 있으면 그 작업이 이어서 처리합니다."""
    if _lock_held(photo_ai.AI_LOCK):
        return "already_running"
    if not _has_photo(photo_ai.todo(conn, photo_ai.load_ai_config()), photo_id):
        return "not_in_todo"
    photo_ai.start_background()
    return "started"


def _trigger_scribe(conn, photo_id):
    """Scribe(photo_stt)에게 새 동영상 음성 인식을 시킵니다. 이미 돌고 있으면 그 작업이 이어서 처리합니다."""
    if _lock_held(photo_stt.STT_LOCK):
        return "already_running"
    if not _has_photo(photo_stt.todo(conn, photo_stt.load_stt_config()), photo_id):
        return "not_in_todo"
    photo_stt.start_background()
    return "started"


def _on_overflow_migrated(item):
    """보조 드라이브에 임시 저장했던 파일이 원래 매체로 옮겨진 뒤 그 자리에서 인덱싱·분석을 이어갑니다."""
    if item.get("source") not in (None, "", "phone_upload"):
        return
    rel = str(item.get("rel_path") or "")
    primary = str(item.get("primary_dir") or "")
    if not rel or not primary:
        return
    root = Path(primary)
    if not (root / rel).is_file():
        print(f"[!] 오버플로 이동 후 파일이 없습니다: {root / rel}", flush=True)
        return
    conn = _db()
    try:
        _after_upload_saved(conn, root, rel)
    finally:
        conn.close()


def _after_upload_saved(conn, root, rel):
    """새로 저장한 파일을 바로 인덱싱하고, 종류에 따라 Pixel(사진·동영상)·Scribe(동영상)에게 건넵니다.
    인덱싱·기록·작업 실행의 어떤 실패도 업로드 응답을 막지 않도록 여기서 잡아 로그만 남깁니다."""
    try:
        photo_id = _index_saved(conn, root, rel)
    except Exception as exc:
        print(f"[!] 업로드 후 인덱싱 실패 ({rel}): {type(exc).__name__}: {exc}", flush=True)
        return
    row = conn.execute("SELECT media_type FROM photos WHERE id = ?", (photo_id,)).fetchone()
    kind = "video" if row is not None and row["media_type"] == "video" else "photo"
    targets = ["pixel", "scribe"] if kind == "video" else ["pixel"]
    try:
        office.record_handoff(targets, photo_id=photo_id, kind=kind)
    except Exception as exc:
        print(f"[!] 포터 전달 기록 실패 (#{photo_id}): {type(exc).__name__}: {exc}", flush=True)
    triggers = [("pixel", _trigger_pixel)] + ([("scribe", _trigger_scribe)] if kind == "video" else [])
    for job, trigger in triggers:
        try:
            outcome = trigger(conn, photo_id)
        except Exception as exc:
            outcome = f"실패 ({type(exc).__name__}: {exc})"
        if outcome not in ("started", "already_running"):
            print(f"[!] Porter → {job} #{photo_id} ({kind}): {outcome}", flush=True)


def _remove_stale_parts(incoming):
    """받는 도중 서버가 재시작·종료되어 남은 임시 파일을 지웁니다 (하루 넘게 쓰이지 않은 것만, 앱은 그 사진을 처음부터 다시 보냄)."""
    for part in incoming.glob("*.part"):
        try:
            if time.time() - part.stat().st_mtime > 86400:
                part.unlink()
        except OSError:
            pass


def _drain(token=None, limit=1 << 30):
    """본문을 읽지 않고 응답하면 일부 클라이언트가 연결 오류로 보므로 버립니다 (최대 1GB, 이후는 연결 종료에 맡김).
    이미 받은 사진(already)을 다시 보내 버릴 때도 큰 파일이면 오래 걸리므로 받는 동안 활동 시각과 받은 바이트를 갱신합니다."""
    left = limit
    drained = 0
    last_touch = time.time()
    while left > 0:
        chunk = request.stream.read(min(CHUNK, left))
        if not chunk:
            break
        left -= len(chunk)
        drained += len(chunk)
        _track_received(token, drained)
        now_t = time.time()
        if now_t - last_touch >= ACTIVITY_TOUCH_SECONDS:
            _touch_activity(now_t)
            last_touch = now_t


def _has_photos(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photos'").fetchone() is not None


def _parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone() if dt.tzinfo else dt   # 폴더(연/월)는 이 서버의 현지 시각 기준


def _unique(path):
    if not path.exists():
        return path
    stem, ext = path.stem, path.suffix
    for n in range(1, 10000):
        cand = path.with_name(f"{stem}_{n}{ext}")
        if not cand.exists():
            return cand
    return path.with_name(f"{stem}_{int(time.time())}{ext}")


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _deleted_in_trash(conn, digest):
    """이 내용(sha256)이 정리함에서 지운 사진(복원되지 않은 기록)인지.
    restored_at 이 채워진 행만 복원된 것이라 보고, purged_at(영구 삭제)된 기록은 restored_at 이 비어 있으면 계속 차단합니다."""
    if not _has_table(conn, "photo_trash"):
        return False
    row = conn.execute("SELECT 1 FROM photo_trash WHERE sha256 = ? AND restored_at IS NULL LIMIT 1",
                       (digest,)).fetchone()
    return row is not None


# ---------------- 📱 1회용 QR 페어링 (대시보드 → iOS 앱) ----------------
# 관리자가 대시보드에서 QR 코드를 띄우면(5분 만료 · 1회용 코드) 아이폰 앱이 스캔한 뒤
# /api/phone/pairing/exchange 로 짧은 코드를 사진 업로드 토큰으로 바꿔 받습니다.
# QR · 요청 · DB 어디에도 토큰 원문은 들어가지 않으며 코드는 SHA-256 해시만 저장합니다.

def _admin_gate():
    """관리자 세션이 아니면 오류 응답. 비로그인 401 login_required, 로그인한 비관리자 403 admin_required."""
    is_admin = _auth_hooks.get("is_admin")
    is_authenticated = _auth_hooks.get("is_authenticated")
    if is_admin and is_admin():
        return None
    if is_authenticated and not is_authenticated():
        return jsonify({"error": LOGIN_REQUIRED_MESSAGE, "code": "login_required"}), 401
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _clean_url(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    scheme, rest = text.split("://", 1)
    if scheme.lower() not in ("http", "https") or not rest.split("/", 1)[0].strip():
        return ""
    return f"{scheme.lower()}://{rest.split('/', 1)[0].strip()}"


def _lan_url():
    """집 LAN 주소 — 집 아이폰은 Apache 자체 서명 HTTPS(https://<파이 LAN IP>)로 대시보드·앱 API 에 닿습니다.
    MYAGENT_LAN_URL 환경변수나 config.json phone_pairing.lan_url 로 바꿀 수 있습니다."""
    env = _clean_url(os.getenv("MYAGENT_LAN_URL"))
    if env:
        return env
    try:
        with open(pix.CONFIG_PATH, encoding="utf-8") as f:
            cfg = _clean_url((json.load(f).get("phone_pairing") or {}).get("lan_url"))
        if cfg:
            return cfg
    except Exception:
        pass
    try:
        from start import get_lan_ip
        ip = get_lan_ip()
    except Exception:
        ip = ""
    return f"https://{ip}" if ip and ip != "127.0.0.1" else ""


def _external_url():
    """집 밖(외부) 주소 — MYAGENT_EXTERNAL_URL · config.json phone_pairing.external_url · 기본 duckdns 도메인."""
    env = _clean_url(os.getenv("MYAGENT_EXTERNAL_URL"))
    if env:
        return env
    try:
        with open(pix.CONFIG_PATH, encoding="utf-8") as f:
            cfg = _clean_url((json.load(f).get("phone_pairing") or {}).get("external_url"))
        if cfg:
            return cfg
    except Exception:
        pass
    return DEFAULT_EXTERNAL_URL


def _qr_svg(text, scale=8, border=4):
    """외부 네트워크 없이 순수 Python(Nayuki qrcodegen, MIT)으로 QR SVG 문자열을 만듭니다."""
    import qrcodegen
    qr = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
    n = qr.get_size()
    size = (n + border * 2) * scale
    parts = []
    for y in range(n):
        run = 0
        for x in range(n + 1):
            dark = x < n and qr.get_module(x, y)
            if dark:
                run += 1
            elif run:
                parts.append(f"M{(x - run + border) * scale},{(y + border) * scale}h{run * scale}v{scale}h{-run * scale}z")
                run = 0
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" width="{size}" height="{size}" '
            f'role="img" aria-label="myAgent 페어링 QR 코드" shape-rendering="crispEdges">'
            f'<rect width="100%" height="100%" fill="#ffffff"/>'
            f'<path d="{"".join(parts)}" fill="#000000"/></svg>')


def _ensure_pairing_schema(conn):
    key = str(pix.load_config()["db_path"])
    if key not in _pairing_schema_done:
        pix.with_db_retry(conn, lambda: conn.executescript(PAIRING_SCHEMA))
        _pairing_schema_done.add(key)


def _client_ip():
    return (request.headers.get("X-Real-IP") or request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


def _pairing_rate_limited(ip, now):
    with _pairing_rate_lock:
        stamps = _pairing_failures.get(ip) or []
        stamps = [t for t in stamps if now - t < PAIRING_RATE_WINDOW_SECONDS]
        if stamps:
            _pairing_failures[ip] = stamps
        else:
            _pairing_failures.pop(ip, None)
        return len(stamps) >= PAIRING_MAX_FAILURES


def _pairing_record_failure(ip, now):
    with _pairing_rate_lock:
        stamps = [t for t in (_pairing_failures.get(ip) or []) if now - t < PAIRING_RATE_WINDOW_SECONDS]
        stamps.append(now)
        _pairing_failures[ip] = stamps


def _pairing_clear_failures(ip):
    with _pairing_rate_lock:
        _pairing_failures.pop(ip, None)


def reset_pairing_rate_limit():
    """테스트용 — 교환 실패 횟수 기록을 비웁니다."""
    with _pairing_rate_lock:
        _pairing_failures.clear()


def _valid_pairing_code(code):
    return isinstance(code, str) and 16 <= len(code) <= 128 and re.fullmatch(r"[A-Za-z0-9_\-]+", code) is not None


def _pairing_iso(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


@bp.route("/api/phone/pairing/create", methods=["POST"])
def api_phone_pairing_create():
    """관리자 전용 — 1회용 페어링 코드(5분 만료)를 만들고 QR 코드(SVG)와 주소를 돌려줍니다.
    응답에는 토큰 원문이 없습니다. DB 에는 코드의 SHA-256 해시만 저장합니다."""
    gate = _admin_gate()
    if gate:
        return gate
    now = time.time()
    code = secrets.token_urlsafe(16)          # CSPRNG 128bit
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    expires_at = now + PAIRING_TTL_SECONDS
    lan_url = _lan_url()
    external_url = _external_url()
    payload = json.dumps({"v": 1, "type": "myagent-pair", "code": code, "lan": lan_url, "ext": external_url},
                         separators=(",", ":"), ensure_ascii=False)
    conn = _db()
    try:
        _ensure_pairing_schema(conn)

        def issue():
            # 이미 만료됐거나 사용한 코드는 정리합니다
            conn.execute("DELETE FROM phone_pairing_codes WHERE expires_at <= ? OR used_at IS NOT NULL", (now,))
            conn.execute(
                "INSERT INTO phone_pairing_codes (code_hash, created_at, expires_at, lan_url, external_url) VALUES (?, ?, ?, ?, ?)",
                (code_hash, now, expires_at, lan_url, external_url))
            conn.commit()

        pix.with_db_retry(conn, issue, immediate=True)
    finally:
        conn.close()
    return jsonify({
        "code": code,
        "expires_at": _pairing_iso(expires_at),
        "expires_at_epoch": expires_at,
        "expires_in": PAIRING_TTL_SECONDS,
        "lan_url": lan_url,
        "external_url": external_url,
        "qr_payload": payload,
        "qr_svg": _qr_svg(payload),
    })


@bp.route("/api/phone/pairing/exchange", methods=["POST"])
def api_phone_pairing_exchange():
    """아이폰 앱용(비인증) — 1회용 페어링 코드를 사진 업로드 토큰으로 바꿔 줍니다.
    코드는 원자적으로 한 번만 소비되며 만료·재사용은 410, 없는 코드는 404, 토큰 미설정은 503 입니다.
    반환한 토큰은 로그에 찍지 않습니다."""
    now = time.time()
    ip = _client_ip()
    if _pairing_rate_limited(ip, now):
        resp = jsonify({"error": "시도가 너무 많습니다. 잠시 후 다시 시도해 주세요."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(PAIRING_RATE_WINDOW_SECONDS)
        return resp
    tokens = _tokens()
    if not tokens:
        return jsonify({"error": "서버에 PHONE_UPLOAD_TOKEN(16자 이상)이 설정되어 있지 않습니다"}), 503
    body = request.get_json(silent=True) or {}
    code = body.get("code") if isinstance(body, dict) else None
    if not _valid_pairing_code(code):
        _pairing_record_failure(ip, now)
        return jsonify({"error": "유효하지 않은 페어링 코드입니다"}), 404
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    conn = _db()
    try:
        _ensure_pairing_schema(conn)

        def consume():
            row = conn.execute(
                "SELECT expires_at, used_at, lan_url, external_url FROM phone_pairing_codes WHERE code_hash = ?",
                (code_hash,)).fetchone()
            if row is None:
                return "missing", None
            if row["used_at"] is not None:
                return "used", None
            if row["expires_at"] <= time.time():
                return "expired", None
            cur = conn.execute(
                "UPDATE phone_pairing_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (time.time(), code_hash, time.time()))
            conn.commit()
            if cur.rowcount != 1:
                return "used", None
            return "ok", {"lan_url": row["lan_url"] or _lan_url(), "external_url": row["external_url"] or _external_url()}

        status, info = pix.with_db_retry(conn, consume, immediate=True)
    finally:
        conn.close()
    if status != "ok":
        _pairing_record_failure(ip, now)
        if status in ("used", "expired"):
            return jsonify({"error": "만료되었거나 이미 사용한 QR 코드입니다. 대시보드에서 새 QR 코드를 받으세요."}), 410
        return jsonify({"error": "QR 코드를 찾을 수 없습니다. 대시보드에서 새 QR 코드를 받으세요."}), 404
    _pairing_clear_failures(ip)
    return jsonify({"ok": True, "token": tokens[0], "lan_url": info["lan_url"], "external_url": info["external_url"]})
