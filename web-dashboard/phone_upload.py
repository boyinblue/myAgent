"""아이폰 앱(myAgent Photos)이 사진을 올리는 API.

인증: 요청 헤더 `Authorization: Bearer <토큰>`. 토큰은 .env 의 PHONE_UPLOAD_TOKEN (여러 개면 쉼표로 구분).
저장: config.json photo_index.media 중 지금 여유 공간이 가장 많은 매체(phone_upload.medium 을 적으면 늘 그 매체)의 <phone_upload.dir>/<YY>년도/<YYYYMM>/ 아래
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

-- 🔁 USB 손상 파일 재전송 — 손상본 자리에 아이폰 보관함의 무손상 원본을 다시 받아 대체합니다
CREATE TABLE IF NOT EXISTS photo_reupload_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT NOT NULL,
    size_bytes INTEGER,
    taken_at TEXT,                         -- ISO 촬영 시각
    damaged_sha256 TEXT,                   -- USB 손상본 SHA-256 (manifest)
    damaged_rel_path TEXT,                 -- 지금 라이브인 손상본 경로 (받은 때에 DB 에 있었을 때만)
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | uploaded | dismissed
    new_sha256 TEXT,
    new_rel_path TEXT,
    new_photo_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS photo_reupload_assets (
    request_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,                -- PHAsset.localIdentifier (phone_uploads 에서 복사)
    expected_sha256 TEXT,                  -- 정상본으로 알던 SHA-256 (phone_uploads.sha256)
    PRIMARY KEY (request_id, device_id)
);
CREATE TABLE IF NOT EXISTS photo_reupload_misses (
    request_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    result TEXT,                           -- not_found | failed
    message TEXT,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (request_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_photo_reupload_requests_status ON photo_reupload_requests(status);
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
    fixed = next((m for m in media if m.get("name") == s.get("medium")), None)
    s["media"] = [fixed] if fixed else media   # 저장할 수 있는 매체 후보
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
    _, root, error = pix.roomiest_medium(s["media"])
    if root is None:
        return None, error
    return root, s["dir"].strip("/") or "Pictures"


def _medium_at(root):
    """저장한 루트 경로에 해당하는 매체 설정 (여유 공간은 계속 바뀌므로 다시 고르지 않고 저장한 곳으로 찾습니다)."""
    with open(pix.CONFIG_PATH, encoding="utf-8") as f:
        media = json.load(f).get("photo_index", {}).get("media", [])
    want = Path(root).resolve()
    return next((m for m in media if m.get("path") and Path(m["path"]).resolve() == want), None)


def _clear_detached():
    """분리해 둔 디스크가 돌아왔으면 표시를 지워 다음에 빠지면 고장으로 알립니다.
    다른 디스크에 저장하는 동안에는 아직 빠져 있는 디스크의 표시를 지우지 않습니다."""
    if upload_pause.is_detached() and all(pix.check_medium(m)[0] for m in _settings()["media"]):
        upload_pause.set_detached(False)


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
                    "server_time": pix.now_iso(),
                    "media_extensions": sorted({e.lower() for e in pix.DEFAULT_EXTENSIONS})})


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
    """본문 = 파일 그대로. 헤더: X-Device-Id, X-Device-Name, X-Asset-Id, X-File-Name,
    X-Created-At (ISO8601 — 파일에 EXIF 촬영일이 없을 때만 저장 폴더·촬영 시각에 씁니다),
    X-Content-Sha256(선택, 있으면 받은 내용과 비교), X-Force-Upload(선택, '1' 이면 정리함에서 지운 사진도 다시 저장).
    이름·ID 헤더는 퍼센트 인코딩해도 됩니다.
    응답 status: saved(새로 저장) | duplicate(같은 내용이 이미 있음) | already(이 사진은 전에 받음).

    X-Force-Upload: 1 — PC 업로더의 '⬆ 선택 강제 업로드'(사용자가 Yes 로 확인) 요청입니다. 정리함(photo_trash)에서
    지운 사진이라도 지금 살아 있는 사본(missing = 0)이 없으면 다시 저장하고, 이 내용의 정리함 기록을 되돌림으로 닫습니다(restored_at).
    이미 살아 있는 사본이 있으면 새로 저장하지 않고 duplicate 로 답합니다.

    X-Reupload-Id: <photo_reupload_requests.id> — 아이폰 앱 'USB 손상 파일 재전송' 요청입니다. 요청이 pending 이고
    받은 파일이 manifest(파일 이름·크기·손상본과 다른 내용·정상본 SHA-256 이 있으면 그 값)와 맞을 때만 저장합니다.
    · '이미 받음(already)'·'이미 있는 내용(duplicate)' 규칙 대신 재전송 검증으로 저장합니다 (기기·asset 기록은 replace=True 로 갱신)
    · 정리함(photo_trash)에서 지운 내용과 같으면 되살리지 않고 duplicate + deleted 로 답하며 요청을 dismissed 로 닫습니다
    · 저장 뒤 라이브 손상본(photos.sha256 = damaged_sha256, missing = 0)이 있으면 정리함(reason 'reupload')으로 옮기고
      손상본(photo_history 'replaced')·새 사진('reuploaded')에 이력을 남긴 뒤 요청을 uploaded 로 닫습니다
    · 요청이 없거나 이미 처리됐으면 409 (code reupload_unknown / reupload_done), 검증 실패도 409 (code reupload_*)."""
    if not _authorized():
        return _deny()
    device_id = _header("X-Device-Id")
    asset_id = _header("X-Asset-Id")
    if not device_id or not asset_id:
        return jsonify({"error": "X-Device-Id, X-Asset-Id 헤더가 필요합니다"}), 400
    force = _force_upload_requested()
    try:
        reupload_id = _reupload_request_id()
    except _ReuploadReject as exc:
        return jsonify(exc.payload), 400

    # 어떤 경로로 끝나든 finally 에서 in_flight 를 되돌립니다. 받는 중인 파일 이름·크기는 포터 진행 표시에 씁니다.
    upload_token = _begin_upload(_header("X-File-Name")[:120], request.content_length or 0)
    try:
        # _begin_upload 다음에 확인해야, 디스크 분리(office)가 새 업로드를 막은 뒤 세는 in_flight 에 빠지는 것이 없습니다
        if upload_pause.blocked():
            return _paused(upload_token)
        conn = _db()
        try:
            reupload = None
            if reupload_id is not None:
                reupload = conn.execute("SELECT * FROM photo_reupload_requests WHERE id = ?",
                                        (reupload_id,)).fetchone()
                if reupload is None:
                    _drain(upload_token)
                    return jsonify({"error": "재전송 요청을 찾을 수 없습니다", "code": "reupload_unknown"}), 409
                if reupload["status"] != "pending":
                    _drain(upload_token)
                    return jsonify({"error": f"이미 처리된 재전송 요청입니다 ({reupload['status']})",
                                    "code": "reupload_done", "status": reupload["status"]}), 409
            prev = _known(conn, device_id, asset_id)
            # 강제 업로드면 예전 기록(차단으로 rel_path 가 비었거나 정리함으로 옮겨진 경로)을 믿지 않고 다시 받습니다.
            # 재전송(X-Reupload-Id)은 '이미 받음' 규칙을 쓰지 않고 manifest 검증·완료 처리를 따로 합니다.
            if reupload is None and prev and not (force and not _sha_is_live(conn, prev["sha256"])):
                _drain(upload_token)
                _touch_activity()
                return jsonify({"status": "already", "sha256": prev["sha256"], "path": prev["rel_path"]})

            root, sub = _root()
            if root is None:
                if upload_pause.is_detached():
                    return _paused(upload_token)
                _drain(upload_token)
                return jsonify({"error": f"저장 매체를 쓸 수 없습니다 — {sub}"}), 503
            _clear_detached()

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

                # 파일의 EXIF 촬영일을 먼저 믿습니다. 앱이 보낸 값은 PC 파일 수정시각이라 9시간(UTC↔KST) 밀려 있기도 합니다.
                created = _upload_created_time(tmp) or _parse_time(_header("X-Created-At"))
                file_name = _clean(_header("X-File-Name"), f"IMG_{digest[:8]}")
                now = pix.now_iso()
                reupload_live_photo = None
                if reupload is not None:
                    # 🔁 재전송 — 받은 파일이 manifest(이름·크기·손상본 아님·정상본 sha)와 맞는지 저장 전에 확인합니다
                    if created is None:
                        created = _parse_time(reupload["taken_at"])
                    _check_reupload_payload(reupload, file_name, size, digest,
                                            _reupload_expected_sha(conn, reupload["id"], device_id))
                with _save_lock:
                    prev = _known(conn, device_id, asset_id)
                    # 같은 사진이 동시에 두 번 온 경우 — 강제 업로드는 살아 있는 사본이 없으면 다시 저장하러 이어 갑니다.
                    # 재전송(X-Reupload-Id)은 '이미 받음'을 쓰지 않고 아래 재전송 갈래에서 처리합니다.
                    if reupload is None and prev and not (force and not _sha_is_live(conn, digest)):
                        _touch_activity()
                        return jsonify({"status": "already", "sha256": prev["sha256"], "path": prev["rel_path"]})
                    dup = False
                    deleted_in_trash = False
                    rel = None
                    saved = False
                    if reupload is not None:
                        cur = conn.execute("SELECT status FROM photo_reupload_requests WHERE id = ?",
                                           (reupload["id"],)).fetchone()
                        if cur is None or cur["status"] != "pending":
                            _touch_activity()
                            return jsonify({"error": "이미 처리된 재전송 요청입니다", "code": "reupload_done"}), 409
                        if _deleted_in_trash(conn, digest) and not _sha_is_live(conn, digest):
                            # 정리함(photo_trash)에서 지운 내용과 같으면 되살리지 않고 요청을 dismissed 로 닫습니다
                            _dismiss_reupload_request(conn, reupload["id"], now)
                            _touch_activity()
                            return jsonify({"status": "duplicate", "sha256": digest, "path": None, "deleted": True,
                                            "reason": "photo_trash", "code": "reupload_dismissed"})
                        live_rel, reupload_live_photo = _live_copy(conn, digest)
                        if live_rel is not None or reupload_live_photo is not None:
                            # 같은 내용의 살아 있는 사본이 이미 있음 — 파일은 새로 저장하지 않고 그 사본 경로로 기록·완료합니다
                            rel = live_rel
                            record_phone_upload(conn, device_id, asset_id, digest, live_rel, file_name, size, created,
                                                now, replace=True)
                        else:
                            # 저장 위치는 기기 이름과 상관없이 <dir>/<YY>년도/<YYYYMM>/ (촬영 시각 기준: EXIF → X-Created-At → 요청 촬영 시각)
                            _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=file_name, created=created,
                                                         root=root, sub=sub, target_root=target_root, overflowed=overflowed)
                            record_phone_upload(conn, device_id, asset_id, digest, rel, file_name, size, created, now,
                                                replace=True)
                            saved = True
                    else:
                        dup = _sha_on_server(conn, digest)
                        if force:
                            # X-Force-Upload: 사용자가 '서버에서 지운 사진'을 Yes 로 확인했으므로, 지금 살아 있는 사본이 없으면
                            # 정리함(photo_trash) 기록이 있어도 다시 저장하고 그 기록을 되돌림으로 닫습니다.
                            live = _sha_is_live(conn, digest)
                            if not live:
                                # 저장 위치는 기기 이름과 상관없이 <dir>/<YY>년도/<YYYYMM>/ (촬영 시각 기준: EXIF → X-Created-At)
                                _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=file_name, created=created,
                                                             root=root, sub=sub, target_root=target_root, overflowed=overflowed)
                            _close_trash_for_force_upload(conn, digest, now)
                            record_phone_upload(conn, device_id, asset_id, digest, rel, file_name, size, created, now,
                                                replace=True)
                            saved = rel is not None
                        else:
                            # 정리함(photo_trash)에서 지운 사진(복원되지 않은 것)은 다시 저장하지 않습니다.
                            # 다른 폰이나 PC/USB 로 넣었다가 대시보드에서 지운 사진이 다시 올라와 되살아나는 것을 막습니다.
                            # 정리함에서 복원(restored_at)하면 이 검사에 걸리지 않아 다시 올라올 수 있습니다. 영구 삭제(purged_at)된
                            # 기록은 restored_at 이 비어 있으므로 계속 차단됩니다.
                            deleted_in_trash = bool(not dup and _deleted_in_trash(conn, digest))
                            if not dup and not deleted_in_trash:
                                # 저장 위치는 기기 이름과 상관없이 <dir>/<YY>년도/<YYYYMM>/ (촬영 시각 기준: EXIF → X-Created-At)
                                _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=file_name, created=created,
                                                             root=root, sub=sub, target_root=target_root, overflowed=overflowed)
                            record_phone_upload(conn, device_id, asset_id, digest, rel, file_name, size, created, now)
                            saved = not dup and not deleted_in_trash
                _touch_activity()   # saved·duplicate 로 끝난 것도 방금 한 일로 칩니다
                if reupload is not None:
                    # 🔁 재전송 완료 처리 — 새로 저장했으면 인덱싱(원래 매체일 때), 라이브 손상본은 정리함으로, 요청은 uploaded 로
                    new_photo_id = _finish_saved_upload(conn, root, rel, overflowed) if saved else reupload_live_photo
                    _trash_damaged_for_reupload(conn, reupload, new_photo_id, digest, now)
                    _complete_reupload_request(conn, reupload, digest, rel, new_photo_id, now)
                    payload = {"status": "saved" if saved else "duplicate", "sha256": digest, "path": rel,
                               "reupload_id": reupload["id"], "reupload": "uploaded"}
                    if saved and overflowed:
                        payload["staged"] = True
                    return jsonify(payload)
                # iOS 앱(Uploader.swift)은 status 가 saved·duplicate·already 일 때만 성공으로 보고 대기열에서 지웁니다.
                # 그래서 삭제된 사진 재업로드 차단은 기존 앱과도 호환되는 duplicate 로 답하고 deleted·reason 을 덧붙입니다.
                # (강제 업로드로 다시 저장했으면 saved, 이미 살아 있는 사본이 있으면 duplicate)
                status = "saved" if saved else "duplicate"
                if status == "saved":
                    # 보조 드라이브에 임시 저장했으면 원래 매체로 옮겨진 뒤 _on_overflow_migrated 훅이
                    # 인덱싱과 Pixel·Scribe 전달을 이어서 합니다. 원래 매체에 저장했으면 바로 인덱싱합니다.
                    _finish_saved_upload(conn, root, rel, overflowed)
                payload = {"status": status, "sha256": digest, "path": rel}
                if deleted_in_trash:
                    payload["deleted"] = True
                    payload["reason"] = "photo_trash"
                if status == "saved" and overflowed:
                    payload["staged"] = True
                return jsonify(payload)
            except _ReuploadReject as exc:
                return jsonify(exc.payload), 409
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


def _similar_pairs_stale():
    """마지막 photo_similar_pairs 계산 뒤에 사진(phash 보유)이 늘거나 줄었는지.
    폰 업로드는 파일을 바로 인덱싱해 두어 다음 스캔의 scan_medium 이 '변경 없음(changed=False)'으로 보므로,
    sync-done 이 그런 경우에도 백그라운드 스캔을 통해 비슷한 사진 쌍 계산을 이어 가게 여기서 확인합니다.
    읽기만 하며, 확인에 실패하면 False(스캔 시작 조건에 영향 없음)."""
    conn = None
    try:
        conn = _db()
        return bool(pix.similar_pairs_stale(conn))
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


@bp.route("/api/phone/sync-done", methods=["POST"])
def api_phone_sync_done():
    """앱이 한 차례 전송을 마치면 부릅니다. 새로 저장한 파일이 있으면 사진 스캔을 시작해 대시보드에 나오게 합니다.
    새로 저장한 게 없어도 마지막 similar_pairs 계산 뒤 사진이 바뀌어 있으면(폰 업로드 직후 등) 스캔을 시작해
    비슷한 사진 쌍(photo_similar_pairs)을 백그라운드에서 다시 계산하게 합니다."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True) or {}
    if not int(body.get("saved") or 0) and not _similar_pairs_stale():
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


def _fill_gif_taken_at(conn, photo_id, rel):
    """아이폰 앱이 로컬에서 만든 GIF 는 파일 안에 EXIF 촬영일이 없어 photos.taken_at 이 비게 됩니다.
    앱이 업로드할 때 보낸 촬영 시각(X-Created-At → phone_uploads.created_at)을 촬영일로 기록합니다.
    앱은 GIF 를 사진 보관함에 저장할 때 대표 원본 사진의 creationDate 를 물려주므로 그 값이 원본 촬영일입니다.
    이미 촬영일이 있는 사진(EXIF·파일명 추정)은 건드리지 않습니다."""
    if not str(rel or "").lower().endswith(".gif"):
        return
    row = conn.execute("SELECT sha256, taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if row is None or (row["taken_at"] or "").strip():
        return
    got = conn.execute(
        """SELECT created_at FROM phone_uploads
           WHERE rel_path = ? AND created_at IS NOT NULL AND TRIM(created_at) != ''
           ORDER BY uploaded_at DESC, rowid DESC LIMIT 1""", (rel,)).fetchone()
    if got is None:
        return
    when = got["created_at"]
    cur = conn.execute("UPDATE photos SET taken_at = ? WHERE id = ? AND (taken_at IS NULL OR TRIM(taken_at) = '')",
                       (when, photo_id))
    if cur.rowcount:
        pix.record_photo_history(conn, photo_id, "date_changed", actor="iPhone 업로드",
                                 detail=f"GIF 촬영일 — 앱이 보낸 촬영 시각(X-Created-At) ({when})", sha256=row["sha256"])
        conn.commit()


def _index_saved(conn, root, rel):
    """방금 저장한 파일 하나를 photos·photo_files 에 반영하고 photos.id 를 돌려줍니다."""
    cfg = pix.load_config()
    m = _medium_at(root)
    if m is None:
        raise RuntimeError(f"config.json 에 없는 매체입니다: {root}")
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
    _fill_gif_taken_at(conn, photo_id, rel)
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
    인덱싱·기록·작업 실행의 어떤 실패도 업로드 응답을 막지 않도록 여기서 잡아 로그만 남깁니다.
    반환: 인덱싱한 photos.id (인덱싱하지 못했으면 None)."""
    try:
        photo_id = _index_saved(conn, root, rel)
    except Exception as exc:
        print(f"[!] 업로드 후 인덱싱 실패 ({rel}): {type(exc).__name__}: {exc}", flush=True)
        return None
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
    return photo_id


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


FORCE_UPLOAD_HEADER = "X-Force-Upload"   # PC 업로더 '⬆ 선택 강제 업로드' — 사용자가 Yes 로 확인한 요청에만 '1'


def _force_upload_requested():
    """X-Force-Upload: 1 인지 — 정리함(photo_trash)에서 지운 사진도 사용자 확인(Yes) 뒤 다시 저장해 달라는 요청."""
    return _header(FORCE_UPLOAD_HEADER).strip().lower() in ("1", "true", "yes", "on")


def _sha_is_live(conn, digest):
    """이 내용(sha256)이 지금 서버 사진 목록에 살아 있는 파일(missing = 0)로 있는지."""
    if not (_has_table(conn, "photos") and _has_table(conn, "photo_files")):
        return False
    row = conn.execute(
        "SELECT 1 FROM photo_files f JOIN photos p ON p.id = f.photo_id "
        "WHERE p.sha256 = ? AND f.missing = 0 LIMIT 1", (digest,)).fetchone()
    return row is not None


def _close_trash_for_force_upload(conn, digest, now):
    """강제 업로드로 사진이 서버에 다시 들어왔으니, 이 내용의 활성 정리함(photo_trash) 기록을 닫습니다.

    · 기록을 되돌림(restored_at)으로 닫지 않으면 check-hashes 가 계속 '서버에서 지운 사진'으로 분류합니다.
    · 그 기록이 가리키던 옛 경로의 사라진 파일 행(photo_files.missing = 1)은 정리함 밖으로 나와
      '사라진 파일'로 남지 않게 지웁니다 (방금 저장한 새 경로 행이 같은 photos 행을 가리킵니다).
    · 정리함(.photo_trash/<batch>/)에 있던 사본은 방금 살아난 사진과 같은 내용(sha256)이라 지웁니다 —
      되돌리기(restore)와 같은 결과입니다.
    반환: 닫은 정리함 기록 수."""
    if not _has_table(conn, "photo_trash"):
        return 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_trash)")}
    if not {"id", "sha256", "photo_id", "media_id", "rel_path", "restored_at"}.issubset(cols):
        return 0
    has_trash_path = "trash_rel_path" in cols
    select = "id, photo_id, media_id, rel_path" + (", trash_rel_path" if has_trash_path else "")
    rows = conn.execute(
        f"SELECT {select} FROM photo_trash WHERE sha256 = ? AND restored_at IS NULL", (digest,)).fetchall()
    if not rows:
        return 0
    has_files = _has_table(conn, "photo_files")

    def _apply():
        for r in rows:
            conn.execute("UPDATE photo_trash SET restored_at = ? WHERE id = ?", (now, r["id"]))
            if has_files:
                conn.execute("DELETE FROM photo_files WHERE photo_id = ? AND media_id = ? AND rel_path = ? AND missing = 1",
                             (r["photo_id"], r["media_id"], r["rel_path"]))
        conn.commit()

    pix.with_db_retry(conn, _apply, immediate=True)
    if has_trash_path:
        cfg = pix.load_config()
        try:
            roots = pix._media_roots(conn, cfg, [r["media_id"] for r in rows])
        except Exception as exc:   # noqa: BLE001 — 매체 경로를 확인 못 해도 기록 정리는 끝난 상태
            roots = {}
            print(f"[!] 강제 업로드 정리함 사본 정리 건너뜀: {type(exc).__name__}: {exc}", flush=True)
        for r in rows:
            root = roots.get(r["media_id"])
            if root is None or not r["trash_rel_path"]:
                continue
            try:
                path = pix.resolve_trash_path(cfg, Path(root), r["trash_rel_path"])
                if path is not None:
                    path.unlink()
            except OSError:
                pass
    return len(rows)


# ---------------- 공용: 저장 · sha256 중복 판정 · photo_trash 재업로드 차단 ----------------
# 아이폰 앱(/api/phone/upload) · PC 앱(check-hashes) · 웹 대시보드 드래그&드롭(/api/photos/upload)이
# 같은 규칙을 쓰도록 한 곳에 모아 둡니다.

def _sha_on_server(conn, digest):
    """이 내용(sha256)을 서버가 이미 갖고 있는지 — photos 인덱스에 있거나, 예전에 받아 실제로 저장한 파일."""
    dup = conn.execute("SELECT 1 FROM photos WHERE sha256 = ?", (digest,)).fetchone() if _has_photos(conn) else None
    if dup is None:
        dup = conn.execute("SELECT 1 FROM phone_uploads WHERE sha256 = ? AND rel_path IS NOT NULL",
                           (digest,)).fetchone()
    return dup is not None


def sha_status(conn, digest):
    """sha256 하나의 서버 상태 — 'deleted'(정리함에서 지운 사진, 복원 안 됨) · 'uploaded'(서버에 있음) · None(없음).
    같은 사진의 사본만 정리했으면(살아 있는 파일이 남아 있으면) 지운 사진이 아니라 'uploaded' 입니다.
    그 밖에는 삭제된 사진을 먼저 봅니다: 정리함에 옮긴 사진도 photos 행이 missing=1 로 남아 있어서
    업로드 때의 중복 판정(dup 우선)과 달리 check-hashes 에서는 '서버에서 지운 사진'으로 보여야 합니다."""
    if _deleted_in_trash(conn, digest):
        return "uploaded" if _sha_is_live(conn, digest) else "deleted"
    if _sha_on_server(conn, digest):
        return "uploaded"
    return None


def _same_uploaded_content(path, digest, size):
    """이 경로의 파일이 방금 받은 내용과 같은지 (크기·SHA-256). 읽을 수 없으면 False."""
    try:
        if not path.is_file() or path.stat().st_size != size:
            return False
        return pix.sha256_file(path) == digest
    except OSError:
        return False


def _staged_already_registered(staging_path):
    """보조 드라이브에 같은 경로로 이미 '이동 대기(staged)' 기록이 있는지."""
    try:
        items = storage_overflow._read_store().get("items") or []
    except Exception:   # noqa: BLE001 — 기록 파일을 못 읽으면 새로 기록하는 쪽이 안전합니다
        return False
    return any(it.get("status") == "staged" and it.get("staging_path") == str(staging_path) for it in items)


def store_uploaded_file(tmp, *, digest, size, file_name, created, root, sub, target_root, overflowed,
                        absorb_existing=True):
    """임시 파일(tmp)을 사진 저장 규칙(<root_dir>/<YY>년도/<YYYYMM>/, 촬영 시각 기준)에 맞게 옮기고
    (저장 경로, 매체 기준 상대 경로)를 돌려줍니다. 공간이 부족해 보조 드라이브에 저장했으면
    공간이 생겼을 때 원래 매체로 옮기도록 기록합니다.

    absorb_existing(기본 True): 같은 자리(folder/file_name)에 방금 받은 내용 그대로의 파일이 이미 있으면
    새 _1 사본을 만들지 않고 그 파일을 그대로 채택(흡수)합니다. 앞선 업로드가 os.replace 로 파일을 확정한 직후
    DB 기록 전에 서버가 재시작(502)되는 등으로 남은 고아 파일이 재시도 때 _1 로 늘어나지 않게 합니다.
    '살아 있는 중복 사진의 사본 파일을 일부러 추가하는' 강제 업로드는 False 로 불러 새 이름(_1)을 받습니다."""
    when = created or datetime.now()
    folder = target_root / pictures_folder(when, sub)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / file_name
    if absorb_existing and _same_uploaded_content(dest, digest, size):
        try:
            tmp.unlink()   # 임시 .part 정리
        except OSError:
            pass
        rel = str(dest.relative_to(target_root))
        print(f"[i] 같은 내용의 기존 파일을 흡수(고아 파일): {rel}", flush=True)
        if overflowed and not _staged_already_registered(dest):
            storage_overflow.record_staged(
                sha256=digest, staging_path=dest, target_path=root / rel,
                size_bytes=size, source="phone_upload", rel_path=rel, primary_dir=str(root))
        return dest, rel
    dest = _unique(dest)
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
    return dest, rel


def record_phone_upload(conn, device_id, asset_id, digest, rel, file_name, size, created, now, replace=False):
    """phone_uploads 에 받은 기록을 남깁니다 (기기·asset 조합마다 한 번).

    replace=True — 강제 업로드가 차단·정리함으로 남았던 같은 기기·asset 기록을 새 저장 경로로 덮어쓸 때."""
    values = (device_id, asset_id, digest, rel, file_name, size,
              created.isoformat(timespec="seconds") if created else None, now)

    def _write():
        if replace:
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes,
                       created_at, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(device_id, asset_id) DO UPDATE SET sha256 = excluded.sha256,
                       rel_path = excluded.rel_path, file_name = excluded.file_name,
                       size_bytes = excluded.size_bytes, created_at = excluded.created_at,
                       uploaded_at = excluded.uploaded_at""", values)
        else:
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes,
                       created_at, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", values)
        conn.commit()

    pix.with_db_retry(conn, _write, immediate=True)


def _finish_saved_upload(conn, root, rel, overflowed):
    """새로 저장한 파일 뒤처리 — 원래 매체에 저장했으면 바로 인덱싱해 Pixel·Scribe 에게 건넵니다.
    보조 드라이브에 임시 저장했으면 이동 후 _on_overflow_migrated 훅이 이어서 처리합니다.
    실패해도 저장 성공 자체는 유지합니다. 반환: 인덱싱한 photos.id (보조 드라이브 임시 저장·실패면 None)."""
    if overflowed:
        print(f"[i] 저장공간 부족으로 보조 드라이브에 임시 저장: {rel} → {root / rel}", flush=True)
        return None
    try:
        return _after_upload_saved(conn, root, rel)
    except Exception as exc:   # 이 단계가 어려도 저장 성공 응답은 그대로 돌려줍니다
        print(f"[!] 업로드 후 처리 실패 ({rel}): {type(exc).__name__}: {exc}", flush=True)
        return None


# ---------------- 🔁 USB 손상 파일 재전송 ----------------
# USB 자동 복사 등으로 원본이 손상된 사진 자리에, 아이폰 앱이 보관함의 무손상 원본을 다시 보내 대체하는 요청입니다.
# manifest(photo_reupload_requests: 파일 이름·크기·촬영 시각·손상본 sha) + 기기별 asset 매핑(photo_reupload_assets:
# PHAsset.localIdentifier·정상본 sha) + 시도 결과(photo_reupload_misses). 시드: tools/seed_reupload_requests.py

REUPLOAD_HEADER = "X-Reupload-Id"   # 아이폰 앱 'USB 손상 파일 재전송' — photo_reupload_requests.id
REUPLOAD_MAX_MESSAGE = 500


class _ReuploadReject(Exception):
    """재전송 업로드가 요청 내용과 맞지 않을 때 — payload 를 409 응답으로 그대로 돌려줍니다."""

    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.payload = {"error": message, "code": code, **extra}


def _reupload_request_id():
    """X-Reupload-Id 헤더 → 재전송 요청 id. 헤더가 없으면 None, 숫자가 아니면 _ReuploadReject."""
    raw = _header(REUPLOAD_HEADER).strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        raise _ReuploadReject("reupload_bad_id", "X-Reupload-Id 는 재전송 요청 번호(양의 정수)여야 합니다")
    return value


def _reupload_expected_sha(conn, request_id, device_id=None):
    """재전송 요청에 묶인 '정상본으로 알던 SHA-256' — 이 기기(device_id) 행을 먼저 보고, 없으면 요청의 아무 행에서 찾습니다."""
    if device_id:
        row = conn.execute(
            "SELECT expected_sha256 FROM photo_reupload_assets WHERE request_id = ? AND device_id = ?",
            (request_id, device_id)).fetchone()
        if row is not None and (row["expected_sha256"] or "").strip():
            return row["expected_sha256"].strip().lower()
    row = conn.execute(
        "SELECT expected_sha256 FROM photo_reupload_assets WHERE request_id = ? "
        "AND expected_sha256 IS NOT NULL AND TRIM(expected_sha256) != '' LIMIT 1", (request_id,)).fetchone()
    return row["expected_sha256"].strip().lower() if row is not None else None


def _check_reupload_payload(req, file_name, size, digest, expected_sha256):
    """방금 받은 파일이 재전송 요청(manifest)과 같은 사진인지 확인합니다. 다르면 _ReuploadReject(409).
    이름(대소문자 무시)·크기 일치, 손상본과 다른 내용(digest != damaged_sha256), 정상본 SHA-256 이 있으면 정확히 일치."""
    want_name = str(req["file_name"] or "")
    if want_name.casefold() != str(file_name or "").casefold():
        raise _ReuploadReject("reupload_name_mismatch",
                              f"파일 이름이 재전송 요청과 다릅니다 (요청 {want_name}, 받은 {file_name})")
    want_size = req["size_bytes"]
    if want_size is not None and int(want_size) != int(size):
        raise _ReuploadReject("reupload_size_mismatch",
                              f"파일 크기가 재전송 요청과 다릅니다 (요청 {want_size}, 받은 {size})")
    damaged = str(req["damaged_sha256"] or "").strip().lower()
    if damaged and digest == damaged:
        raise _ReuploadReject("reupload_damaged", "USB 손상본과 같은 내용입니다 (무손상 원본이 아닙니다)")
    if expected_sha256 and digest != str(expected_sha256).strip().lower():
        raise _ReuploadReject("reupload_sha_mismatch",
                              "재전송된 파일이 정상본으로 알던 내용(SHA-256)과 다릅니다",
                              expected_sha256=str(expected_sha256).strip().lower(), got_sha256=digest)
    return None


def _live_copy(conn, digest):
    """이 내용(sha256)이 지금 서버에 살아 있는 파일(missing = 0)로 있는지 → (rel_path, photo_id), 없으면 (None, None)."""
    if not (_has_photos(conn) and _has_table(conn, "photo_files")):
        return None, None
    row = conn.execute(
        "SELECT f.rel_path, p.id AS photo_id FROM photo_files f JOIN photos p ON p.id = f.photo_id "
        "WHERE p.sha256 = ? AND f.missing = 0 ORDER BY f.id LIMIT 1", (digest,)).fetchone()
    if row is None:
        return None, None
    return row["rel_path"], row["photo_id"]


def _dismiss_reupload_request(conn, request_id, now):
    """정리함(photo_trash)에서 지운 내용과 같은 재전송 요청을 dismissed 로 닫습니다 (되살리지 않음)."""
    def _write():
        conn.execute("UPDATE photo_reupload_requests SET status = 'dismissed', resolved_at = ?, "
                     "new_sha256 = NULL, new_rel_path = NULL, new_photo_id = NULL "
                     "WHERE id = ? AND status = 'pending'", (now, request_id))
        conn.commit()

    pix.with_db_retry(conn, _write, immediate=True)


def _trash_damaged_for_reupload(conn, req, new_photo_id, new_sha256, now):
    """재전송본이 저장된 뒤, 라이브 손상본(photos.sha256 = damaged_sha256, missing = 0)이 아직 있으면
    정리함(reason 'reupload', 되돌리기 가능)으로 옮기고 손상본·새 사진의 photo_history 를 남깁니다.
    손상본이 이미 없으면(backup_deleted 에만 있으면) 아무것도 하지 않습니다. 반환: 정리함으로 옮긴 손상본 photo_id 목록."""
    trashed = []
    damaged_sha = str(req["damaged_sha256"] or "").strip().lower()
    if damaged_sha and _has_photos(conn) and _has_table(conn, "photo_files"):
        rows = conn.execute(
            "SELECT f.id, f.photo_id, f.rel_path FROM photo_files f JOIN photos p ON p.id = f.photo_id "
            "WHERE p.sha256 = ? AND f.missing = 0", (damaged_sha,)).fetchall()
        if req["damaged_rel_path"]:
            named = [r for r in rows if r["rel_path"] == req["damaged_rel_path"]]
            if named:
                rows = named
        if rows:
            cfg = pix.load_config()
            file_ids = [r["id"] for r in rows]
            try:
                result = pix.trash_files(conn, cfg, file_ids, "reupload", pix.new_batch("reupload"))
                if result.get("skipped"):
                    print(f"[!] 재전송 손상본 정리 건너뜀: {result['skipped']}", flush=True)
            except Exception as exc:   # noqa: BLE001 — 손상본 정리가 어려도 재전송 저장은 끝난 상태
                print(f"[!] 재전송 손상본 정리 실패: {type(exc).__name__}: {exc}", flush=True)
            marks = ",".join("?" * len(file_ids))
            moved = conn.execute(
                f"SELECT DISTINCT photo_id FROM photo_files WHERE id IN ({marks}) AND missing = 1",
                file_ids).fetchall()
            trashed = sorted({r["photo_id"] for r in moved})
            for pid in trashed:
                detail = (f"무손상 재전송본 #{new_photo_id} 로 대체" if new_photo_id is not None
                          else f"무손상 재전송본({req['file_name']})으로 대체")
                pix.record_photo_history(conn, pid, "replaced", actor="iPhone 재전송", sha256=damaged_sha,
                                         detail=detail)
            if trashed:
                conn.commit()
    if new_photo_id is not None:
        detail = f"USB 손상본 재전송 요청 #{req['id']} ({req['file_name']})"
        if trashed:
            detail += " · 손상본 " + ", ".join(f"#{pid}" for pid in trashed) + " 정리함으로"
        pix.record_photo_history(conn, new_photo_id, "reuploaded", actor="iPhone 재전송",
                                 sha256=new_sha256, detail=detail)
        conn.commit()
    return trashed


def _complete_reupload_request(conn, req, new_sha256, new_rel_path, new_photo_id, now):
    """재전송 요청을 uploaded 로 닫습니다 (pending 인 행만)."""
    def _write():
        conn.execute(
            "UPDATE photo_reupload_requests SET status = 'uploaded', new_sha256 = ?, new_rel_path = ?, "
            "new_photo_id = ?, resolved_at = ? WHERE id = ? AND status = 'pending'",
            (new_sha256, new_rel_path, new_photo_id, now, req["id"]))
        conn.commit()

    pix.with_db_retry(conn, _write, immediate=True)


@bp.route("/api/phone/reupload-needed")
def api_phone_reupload_needed():
    """아이폰 앱 'USB 손상 파일 재전송' — 이 기기에 해당하는 대기 중 재전송 요청 (기기 토큰).
    device_id: 쿼리 또는 X-Device-Id 헤더.
      matched — 이 기기가 예전에 올렸던 사진(phone_uploads 기록으로 asset_id 를 앎) 중 pending 인 요청.
                이 기기가 이미 '아이폰에 없음'(not_found)으로 보고한 요청은 뺍니다(failed 는 다시 시도 가능).
      search  — 이 기기에 asset 매핑이 없는 pending 요청 중 이 기기가 아직 시도하지 않은 것
                (앱이 보관함을 파일 이름 + 촬영 시각 ±2초로 찾아봐야 하는 것).
    응답 항목: matched={id, file_name, size_bytes, taken_at, asset_id, expected_sha256},
              search={id, file_name, size_bytes, taken_at}."""
    if not _authorized():
        return _deny()
    device_id = (request.args.get("device_id") or _header("X-Device-Id")).strip()
    if not device_id:
        return jsonify({"error": "device_id 가 필요합니다"}), 400
    conn = _db()
    try:
        matched = conn.execute(
            """SELECT r.id, r.file_name, r.size_bytes, r.taken_at, a.asset_id, a.expected_sha256
                 FROM photo_reupload_requests r
                 JOIN photo_reupload_assets a ON a.request_id = r.id AND a.device_id = ?
                WHERE r.status = 'pending'
                  AND NOT EXISTS (SELECT 1 FROM photo_reupload_misses m
                                   WHERE m.request_id = r.id AND m.device_id = ? AND m.result = 'not_found')
                ORDER BY r.taken_at, r.id""", (device_id, device_id)).fetchall()
        search = conn.execute(
            """SELECT r.id, r.file_name, r.size_bytes, r.taken_at
                 FROM photo_reupload_requests r
                WHERE r.status = 'pending'
                  AND NOT EXISTS (SELECT 1 FROM photo_reupload_assets a
                                   WHERE a.request_id = r.id AND a.device_id = ?)
                  AND NOT EXISTS (SELECT 1 FROM photo_reupload_misses m
                                   WHERE m.request_id = r.id AND m.device_id = ?)
                ORDER BY r.taken_at, r.id""", (device_id, device_id)).fetchall()
    except sqlite3.OperationalError as exc:
        return jsonify({"error": f"사진 DB가 잠시 바빠 재전송 목록을 불러오지 못했습니다: {exc}"}), 503
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "device_id": device_id,
        "matched": [{"id": r["id"], "file_name": r["file_name"], "size_bytes": r["size_bytes"],
                     "taken_at": r["taken_at"], "asset_id": r["asset_id"],
                     "expected_sha256": r["expected_sha256"]} for r in matched],
        "search": [{"id": r["id"], "file_name": r["file_name"], "size_bytes": r["size_bytes"],
                    "taken_at": r["taken_at"]} for r in search],
    })


@bp.route("/api/phone/reupload-report", methods=["POST"])
def api_phone_reupload_report():
    """아이폰 앱 'USB 손상 파일 재전송' 결과 보고 — body: {device_id, id, result: "not_found"|"failed", message?}.
    not_found — 이 아이폰 보관함에서 그 사진을 찾지 못함(재전송 불가). failed — 찾았지만 내보내기·전송 실패.
    photo_reupload_misses 에 (요청, 기기)마다 마지막 결과를 기록합니다. 요청은 pending 으로 두어 다른 기기가 계속 시도할 수 있고,
    not_found 로 보고한 기기는 /api/phone/reupload-needed 의 matched 에서 빠집니다 (search 는 모든 miss 를 뺍니다)."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON 본문이 필요합니다"}), 400
    device_id = str(body.get("device_id") or _header("X-Device-Id") or "").strip()
    if not device_id:
        return jsonify({"error": "device_id 가 필요합니다"}), 400
    try:
        request_id = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify({"error": "id 는 재전송 요청 번호(숫자)여야 합니다"}), 400
    result = str(body.get("result") or "").strip().lower()
    if result not in ("not_found", "failed"):
        return jsonify({"error": "result 는 not_found 또는 failed 여야 합니다"}), 400
    message = str(body.get("message") or "").strip()[:REUPLOAD_MAX_MESSAGE]
    conn = _db()
    try:
        req = conn.execute("SELECT id, status FROM photo_reupload_requests WHERE id = ?", (request_id,)).fetchone()
        if req is None:
            return jsonify({"error": "재전송 요청을 찾을 수 없습니다", "code": "reupload_unknown"}), 404
        now = pix.now_iso()
        if req["status"] == "pending":
            def _write():
                conn.execute(
                    "INSERT INTO photo_reupload_misses (request_id, device_id, result, message, checked_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_id, device_id) DO UPDATE SET "
                    "result = excluded.result, message = excluded.message, checked_at = excluded.checked_at",
                    (request_id, device_id, result, message, now))
                conn.commit()

            pix.with_db_retry(conn, _write, immediate=True)
        status = req["status"]
    finally:
        conn.close()
    return jsonify({"ok": True, "id": request_id, "result": result, "status": status})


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


# ---------------------------------------------------------------------------
# 🖥️ PC 외장하드 업로더 (MyAgentUploader) — 파일 내용 sha256 대조
# ---------------------------------------------------------------------------

CHECK_HASHES_MAX = 1000          # 한 요청에 조회할 수 있는 sha256 최대 개수 (PC 앱은 500개씩 나눠 보냄)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def classify_hashes(conn, hashes):
    """sha256 목록을 서버 상태로 나눕니다 → (uploaded 목록, deleted 목록), 입력 순서 유지.
    deleted = photo_trash 에서 지운 사진(restored_at IS NULL, 복원 안 됨). 사본만 정리해 살아 있는 파일이 남은 사진은 뺍니다.
    uploaded = 그 밖에 서버가 갖고 있는 사진(photos 인덱스 또는 phone_uploads 저장 기록).
    두 목록은 겹치지 않습니다. 해시 외의 경로·파일 이름·민감/숨김 같은 메타데이터는 돌려주지 않습니다."""
    if not hashes:
        return [], []
    deleted, uploaded = set(), set()
    has_files = _has_photos(conn) and _has_table(conn, "photo_files")
    for i in range(0, len(hashes), 500):
        part = hashes[i:i + 500]
        marks = ",".join("?" * len(part))
        if _has_table(conn, "photo_trash"):
            deleted.update(r[0] for r in conn.execute(
                f"SELECT DISTINCT sha256 FROM photo_trash WHERE sha256 IN ({marks}) AND restored_at IS NULL", part))
        if has_files:
            deleted.difference_update(r[0] for r in conn.execute(
                f"SELECT DISTINCT p.sha256 FROM photos p JOIN photo_files f ON f.photo_id = p.id "
                f"WHERE p.sha256 IN ({marks}) AND f.missing = 0", part))
        if _has_photos(conn):
            uploaded.update(r[0] for r in conn.execute(
                f"SELECT DISTINCT sha256 FROM photos WHERE sha256 IN ({marks})", part))
        uploaded.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT sha256 FROM phone_uploads WHERE sha256 IN ({marks}) AND rel_path IS NOT NULL", part))
    uploaded -= deleted
    return [h for h in hashes if h in uploaded], [h for h in hashes if h in deleted]


@bp.route("/api/phone/check-hashes", methods=["POST"])
def api_phone_check_hashes():
    """PC 앱 전용 (기기 토큰) — body: {"hashes": ["<sha256>", ...]} (최대 1,000개).
    응답: {"uploaded": [...서버에 이미 있음], "deleted": [...정리함(photo_trash)에서 지운 사진]}.
    응답에는 해시만 담고 경로·파일 이름·민감/숨김 여부 같은 메타데이터는 절대 보내지 않습니다."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("hashes"), list):
        return jsonify({"error": "hashes 목록이 필요합니다"}), 400
    raw = body["hashes"]
    if len(raw) > CHECK_HASHES_MAX:
        return jsonify({"error": f"한 번에 최대 {CHECK_HASHES_MAX}개까지 조회할 수 있습니다"}), 400
    hashes, seen = [], set()
    for item in raw:
        if not isinstance(item, str):
            continue
        digest = item.strip().lower()
        if _SHA256_RE.match(digest) and digest not in seen:
            seen.add(digest)
            hashes.append(digest)
    conn = _db()
    try:
        uploaded, deleted = classify_hashes(conn, hashes)
    finally:
        conn.close()
    return jsonify({"uploaded": uploaded, "deleted": deleted})


# ---------------------------------------------------------------------------
# 🖥️ 웹 대시보드 드래그&드롭 업로드 (관리자 전용 · POST /api/photos/upload)
# ---------------------------------------------------------------------------

WEB_UPLOAD_EXTENSIONS = {e.lower() for e in pix.DEFAULT_EXTENSIONS}
WEB_UPLOAD_MAX_FILES = 30
WEB_UPLOAD_MAX_FILE_BYTES = 1 * 1024 ** 3     # 파일 하나 최대 1GB
WEB_UPLOAD_MAX_TOTAL_BYTES = 2 * 1024 ** 3    # 한 요청 전체 최대 2GB (multipart 를 임시 폴더에 받으므로)


def _upload_created_time(path):
    """사진 EXIF 촬영 시각(있으면) → 저장 폴더를 촬영 달로 정합니다.
    없거나 못 읽거나(동영상 등) 비정상 연도(1900년 이전·하루 넘게 미래)면 None — 호출 쪽이 다른 시각으로 넘어갑니다."""
    try:
        info = pix.exif_taken_at(path)
        created = _parse_time(info.get("taken_at")) if isinstance(info, dict) else None
        if created is None or created.year < 1900 or created.timestamp() > time.time() + 86400:
            return None
    except Exception:
        return None
    return created


@bp.route("/api/photos/upload", methods=["POST"])
def api_photos_upload():
    """관리자 세션 + CSRF 전용 멀티파트 업로드 — 사진 탭 드래그&드롭 · ⬆️ 업로드 버튼.
    field: files (여러 개) 또는 file. 파일마다 sha256 을 구해
      saved     — 새로 저장하고 바로 인덱싱 (아이폰 업로드와 같은 저장·인덱싱 파이프라인 공용)
      duplicate — 서버에 같은 내용이 이미 있음 (저장 안 함)
      deleted   — 정리함(photo_trash)에서 지운 사진이라 다시 저장하지 않음 (reason: photo_trash)
      error     — 지원하지 않는 형식·너무 큰 파일·빈 파일 등
    X-Force-Upload: 1 헤더(또는 force=1) — 사용자가 확인한 강제 업로드(PC 업로더 d019cd2 와 같은 규칙):
      · 정리함(photo_trash)에서 지운 사진 — 살아 있는 사본(missing = 0)이 없으면 다시 저장하고 정리함 기록을
        되돌림(restored_at)으로 닫습니다 (결과: saved + restored_from_trash)
      · 이미 살아 있는 중복 사진 — photos.sha256 이 UNIQUE 라 새 사진 행을 만들지 않고, 사본 파일(이름이 겹치면
        _1, _2 …)로 저장해 기존 photos 행에 photo_files 사본 행을 붙입니다 (결과: saved + copy_added)
      · 살아 있는 사본이 이미 있는 정리함 사진 — 새로 저장하지 않고 정리함 기록만 닫은 뒤 duplicate (trash_cleared)
    응답: {"ok": true, "results": [{"name", "status", "sha256"?, "error"?}], "summary": {...}}"""
    gate = _admin_gate()
    if gate:
        return gate
    force = _force_upload_requested() or str(request.values.get("force") or "").strip().lower() in (
        "1", "true", "yes", "on")
    uploads = []
    for key in ("files", "file"):
        uploads.extend(f for f in request.files.getlist(key) if f is not None and (f.filename or "").strip())
    if not uploads:
        return jsonify({"error": "업로드할 파일이 없습니다"}), 400
    if len(uploads) > WEB_UPLOAD_MAX_FILES:
        return jsonify({"error": f"한 번에 최대 {WEB_UPLOAD_MAX_FILES}개까지 올릴 수 있습니다"}), 400
    if (request.content_length or 0) > WEB_UPLOAD_MAX_TOTAL_BYTES:
        return jsonify({"error": "한 번에 올리는 파일 전체 크기가 너무 큽니다 (최대 2GB)"}), 413
    if upload_pause.blocked():
        return jsonify({"error": upload_pause.MESSAGE, "code": "upload_paused"}), 503
    root, sub = _root()
    if root is None:
        if upload_pause.is_detached():
            return jsonify({"error": upload_pause.MESSAGE, "code": "upload_paused"}), 503
        return jsonify({"error": f"저장 매체를 쓸 수 없습니다 — {sub}"}), 503
    _clear_detached()
    target_root, overflowed = storage_overflow.pick_target_dir(root)
    incoming = target_root / sub / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    _remove_stale_parts(incoming)
    conn = _db()
    results = []
    saved_digests = set()   # 이 요청 안에서 방금 저장한 내용 — 같은 파일을 두 번 끌어다 놓아도 한 번만 저장
    try:
        for upload in uploads:
            original = os.path.basename((upload.filename or "").replace("\\", "/")).strip()
            ext = Path(original).suffix.lower()
            if ext not in WEB_UPLOAD_EXTENSIONS:
                results.append({"name": original or "file", "status": "error", "error": "지원하지 않는 파일 형식입니다"})
                continue
            name = _clean(original, "upload" + ext)
            tmp = incoming / f"{uuid.uuid4().hex}.part"
            h, size = hashlib.sha256(), 0
            too_big = False
            try:
                with open(tmp, "wb") as out:
                    while True:
                        chunk = upload.stream.read(CHUNK)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > WEB_UPLOAD_MAX_FILE_BYTES:
                            too_big = True
                            break
                        out.write(chunk)
                        h.update(chunk)
                if too_big:
                    limit_gb = WEB_UPLOAD_MAX_FILE_BYTES // (1024 ** 3)
                    results.append({"name": name, "status": "error", "error": f"파일이 너무 큽니다 (최대 {limit_gb}GB)"})
                    continue
                if size == 0:
                    results.append({"name": name, "status": "error", "error": "빈 파일입니다"})
                    continue
                digest = h.hexdigest()
                if not force and digest in saved_digests:
                    results.append({"name": name, "status": "duplicate", "sha256": digest})
                    continue
                state = sha_status(conn, digest)
                if not force and state == "deleted":
                    results.append({"name": name, "status": "deleted", "sha256": digest, "reason": "photo_trash"})
                    continue
                if not force and state == "uploaded":
                    results.append({"name": name, "status": "duplicate", "sha256": digest})
                    continue
                created = _upload_created_time(tmp)
                rel = None
                outcome = None
                with _save_lock:
                    # 같은 내용이 동시에 두 요청으로 올라온 경우를 대비해 저장 직전에 한 번 더 확인합니다
                    state = sha_status(conn, digest)
                    if force:
                        if _deleted_in_trash(conn, digest):
                            if _sha_is_live(conn, digest):
                                # 이미 살아 있는 사본이 있음 — 새로 저장하지 않고 정리함 기록만 닫습니다 (PC 업로더 강제 업로드와 같음)
                                _close_trash_for_force_upload(conn, digest, pix.now_iso())
                                outcome = "trash_cleared"
                            else:
                                _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=name, created=created,
                                                             root=root, sub=sub, target_root=target_root, overflowed=overflowed)
                                _close_trash_for_force_upload(conn, digest, pix.now_iso())
                                outcome = "restored"
                        else:
                            # 살아 있는 중복(또는 인덱스에만 남은 내용) — 사본 파일로 저장합니다.
                            # photos.sha256 이 UNIQUE 라 새 photos 행 대신 기존 사진 행에 photo_files 사본 행이 붙고,
                            # 파일 이름이 겹치면 store_uploaded_file 이 _1, _2 … 를 붙입니다
                            # (일부러 사본을 추가하는 것이라 같은 이름·같은 내용의 기존 파일을 흡수하지 않습니다).
                            _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=name, created=created,
                                                         root=root, sub=sub, target_root=target_root, overflowed=overflowed,
                                                         absorb_existing=False)
                            outcome = "copy" if state == "uploaded" else None
                    elif state is None:
                        _, rel = store_uploaded_file(tmp, digest=digest, size=size, file_name=name, created=created,
                                                     root=root, sub=sub, target_root=target_root, overflowed=overflowed)
                if rel is None:
                    if outcome == "trash_cleared":
                        results.append({"name": name, "status": "duplicate", "sha256": digest, "trash_cleared": True})
                    elif state == "deleted":
                        results.append({"name": name, "status": "deleted", "sha256": digest, "reason": "photo_trash"})
                    else:
                        results.append({"name": name, "status": "duplicate", "sha256": digest})
                    continue
                saved_digests.add(digest)
                _finish_saved_upload(conn, root, rel, overflowed)
                row = {"name": name, "status": "saved", "sha256": digest}
                if outcome == "restored":
                    row["restored_from_trash"] = True
                elif outcome == "copy":
                    row["copy_added"] = True
                results.append(row)
            except OSError as exc:
                results.append({"name": name, "status": "error", "error": f"저장 실패: {exc}"})
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    finally:
        conn.close()
    summary = {k: sum(1 for r in results if r["status"] == k) for k in ("saved", "duplicate", "deleted", "error")}
    return jsonify({"ok": True, "results": results, "summary": summary})


# ---------------------------------------------------------------------------
# 🏷️ 원본 파일명 동기화 — 서버에 IMG_xxxx 로 저장된 사진을 아이폰 원래 파일 이름으로 바꿉니다
#    사진을 다시 올리지 않고 (sha256, 원본 파일 이름) 목록만 받아, 같은 내용으로 매칭되는 파일만 rename.
# ---------------------------------------------------------------------------

SYNC_FILENAMES_MAX = 500      # 한 요청에 보낼 수 있는 (sha256, 파일 이름) 최대 개수


@bp.route("/api/phone/sync-filenames", methods=["POST"])
def api_phone_sync_filenames():
    """기기 토큰 전용 — body: {"items": [{"sha256": "<64자리>", "file_name": "<아이폰 원본 파일 이름>"}, ...]} (최대 500건).
    사진을 다시 올리지 않고, 서버에 이미 같은 내용(sha256)으로 있는 파일 중 이름이 IMG_1234.JPG 같은
    카메라 기본 이름뿐인 것만 아이폰 원래 파일 이름으로 바꿉니다.
    장소·내용을 붙인 이름(IMG_6861_지스타치킨.JPG 등)은 건드리지 않고, 같은 이름의 파일이 있으면 덮어쓰지 않습니다.
    응답: {"ok": true, "renamed", "skipped_custom", "skipped_same", "skipped_conflict", "skipped_invalid",
           "not_found", "details": [...]} — 민감·숨김 사진의 경로·파일 이름은 details 에 넣지 않습니다."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        return jsonify({"error": "items 목록이 필요합니다"}), 400
    raw_items = body["items"]
    if len(raw_items) > SYNC_FILENAMES_MAX:
        return jsonify({"error": f"한 번에 최대 {SYNC_FILENAMES_MAX}개까지 보낼 수 있습니다"}), 400
    items, seen = [], set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        digest = str(item.get("sha256") or "").strip().lower()
        if not _SHA256_RE.match(digest) or digest in seen:
            continue
        seen.add(digest)
        items.append((digest, item.get("file_name")))
    if upload_pause.blocked():
        return jsonify({"error": upload_pause.MESSAGE, "code": "upload_paused"}), 503
    conn = _db()
    try:
        pix.with_db_retry(conn, lambda: _photo_schema(conn))
        summary, details = pix.sync_original_filenames(conn, items, actor="아이폰 앱")
    except sqlite3.OperationalError as exc:
        return jsonify({"error": f"사진 DB가 잠시 바빠 이름을 바꾸지 못했습니다: {exc}"}), 503
    finally:
        conn.close()
    return jsonify({"ok": True, **summary, "details": details})


# ---------------------------------------------------------------------------
# 🧹 아이폰 '정리' 탭 API — 중복·유사 묶음 조회, 연속 사진 → 서버 GIF
#    (모두 기기 토큰 Bearer 인증. 서버 파일은 이 경로에서 지우지 않습니다.)
# ---------------------------------------------------------------------------

CLEANUP_MAX_GROUPS = 200
CLEANUP_DEFAULT_MAX_DISTANCE = 6   # 대시보드 '비슷한 사진'(SIMILAR_FILTER_DISTANCE)과 같은 기본값


def _cleanup_photo_rows(conn, device_id):
    """이 기기가 올린 사진(phone_uploads)에 연결되는 photos 행. 민감·숨김 사진은 뺍니다."""
    return conn.execute(
        """SELECT p.id, p.sha256, p.taken_at, p.width, p.height, p.sharpness, p.clipped_ratio
           FROM photos p
           WHERE p.sha256 IN (SELECT sha256 FROM phone_uploads WHERE device_id = ?)
             AND EXISTS (SELECT 1 FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0)
             AND NOT EXISTS (SELECT 1 FROM photo_flags fl WHERE fl.sha256 = p.sha256
                               AND (COALESCE(fl.sensitive, 0) = 1 OR COALESCE(fl.hidden, 0) = 1))""",
        (device_id,)).fetchall()


@bp.route("/api/phone/cleanup/groups")
def api_phone_cleanup_groups():
    """아이폰 '정리' 탭용 — 이 기기가 올린 사진을 서버 사진 인덱스와 맞춘 중복·유사 묶음 (기기 토큰).
    device_id: 쿼리 또는 X-Device-Id 헤더.
      duplicates — 같은 내용(SHA-256)을 가진 이 기기의 asset_id 묶음
      similar    — pHash 가 비슷한 사진 묶음의 asset_id 묶음 (사진마다 한 장씩)
    민감·숨김 사진은 어느 묶음에도 넣지 않습니다. 삭제는 하지 않고 묶음만 알려 줍니다."""
    if not _authorized():
        return _deny()
    device_id = (request.args.get("device_id") or _header("X-Device-Id")).strip()
    if not device_id:
        return jsonify({"error": "device_id 가 필요합니다"}), 400
    try:
        max_distance = int(request.args.get("max_distance", CLEANUP_DEFAULT_MAX_DISTANCE))
    except (TypeError, ValueError):
        return jsonify({"error": "max_distance 는 숫자여야 합니다"}), 400
    max_distance = min(pix.SIMILAR_MAX_DISTANCE, max(0, max_distance))
    limit = min(CLEANUP_MAX_GROUPS, max(1, request.args.get("limit", 100, type=int) or 100))
    conn = _db()
    try:
        rows = conn.execute(
            """SELECT asset_id, sha256, rel_path, file_name, size_bytes, created_at, uploaded_at
               FROM phone_uploads WHERE device_id = ?""", (device_id,)).fetchall()
        by_sha = {}
        for r in rows:
            by_sha.setdefault(r["sha256"], []).append(r)

        # 1) 완전 중복 — 같은 내용의 asset 이 두 장 이상
        duplicates = []
        for sha, items in by_sha.items():
            if len(items) < 2:
                continue
            items = sorted(items, key=lambda r: (r["uploaded_at"] or "", r["asset_id"]))
            recommended = next((r for r in items if r["rel_path"]), items[0])
            photo = conn.execute("SELECT id FROM photos WHERE sha256 = ? ORDER BY id LIMIT 1", (sha,)).fetchone()
            duplicates.append({
                "sha256": sha,
                "count": len(items),
                "asset_ids": [r["asset_id"] for r in items],
                "recommended_asset_id": recommended["asset_id"],
                "file_name": next((r["file_name"] for r in items if r["file_name"]), None),
                "size_bytes": max((r["size_bytes"] or 0) for r in items) or None,
                "created_at": next((r["created_at"] for r in items if r["created_at"]), None),
                "photo_id": photo["id"] if photo else None,
            })
        duplicates.sort(key=lambda g: (g["created_at"] or ""), reverse=True)
        dup_total = len(duplicates)

        # 2) 비슷한 사진 — pHash 묶음 중 이 기기의 asset 으로 이어지는 것만
        similar = []
        photo_rows = _cleanup_photo_rows(conn, device_id)
        allowed = {r["id"] for r in photo_rows}
        if len(allowed) >= 2:
            info = {r["id"]: r for r in photo_rows}
            for group in pix.similar_groups(conn, max_distance, allowed):
                members = []
                for pid in group:
                    r = info.get(pid)
                    if r is None:
                        continue
                    assets = by_sha.get(r["sha256"]) or []
                    if not assets:
                        continue
                    primary = next((a for a in assets if a["rel_path"]), assets[0])
                    members.append({"photo_id": pid, "asset_id": primary["asset_id"],
                                    "taken_at": r["taken_at"], "width": r["width"], "height": r["height"]})
                if len(members) < 2:
                    continue
                quality = [{"id": m["photo_id"], "sharpness": info[m["photo_id"]]["sharpness"],
                            "clipped_ratio": info[m["photo_id"]]["clipped_ratio"],
                            "width": m["width"], "height": m["height"]} for m in members]
                best = pix.best_in_group(quality)
                best_member = next((m for m in members if m["photo_id"] == best), members[0])
                similar.append({
                    "count": len(members),
                    "asset_ids": [m["asset_id"] for m in members],
                    "best_asset_id": best_member["asset_id"],
                    "best_photo_id": best_member["photo_id"],
                    "photos": [{"id": m["photo_id"], "asset_ids": [m["asset_id"]], "taken_at": m["taken_at"],
                                "width": m["width"], "height": m["height"]} for m in members],
                })
        sim_total = len(similar)

        return jsonify({
            "device_id": device_id,
            "max_distance": max_distance,
            "duplicates": duplicates[:limit],
            "similar": similar[:limit],
            "total": dup_total + sim_total,
            "truncated": dup_total > limit or sim_total > limit,
        })
    except sqlite3.OperationalError as exc:
        return jsonify({"error": f"사진 DB가 잠시 바빠 묶음을 불러오지 못했습니다: {exc}"}), 503
    finally:
        conn.close()


@bp.route("/api/phone/bursts/gif", methods=["POST"])
def api_phone_burst_gif():
    """아이폰 '정리' 탭 — 연속 사진 묶음으로 서버에 GIF 움짤을 만듭니다 (기기 토큰).
    body: {device_id, asset_ids: [...], keep_asset_id, keep_id?, max_distance?, max_gap?, size?,
           frame_ms? (별칭 duration_ms? · 예전 이름 delay_ms?), output_dir?, cleanup_mode?}
    asset_id 를 phone_uploads 로 서버 사진(photo id)에 잇고, 대시보드와 같은 연속 사진 GIF 생성
    (photos.create_burst_gif_for_ids)을 그대로 씁니다.
    cleanup_mode: keep_all(기본 — 서버 원본 유지) | keep_rep(대표만 남김) | delete_all(모든 원본 정리함으로).
    예전 cleanup 불리언은 아이폰 앱에서는 무시합니다(cleanup_mode 를 보내지 않으면 원본을 옮기지 않음).
    keep_id(서버 사진 id)·frame_ms(80~2000ms)·output_dir(매체 루트 기준 상대 폴더)를 지원합니다.
    실패 error_code: not_uploaded(아직 안 올라온 사진) · not_burst(서버 기준 연속 묶음 아님) ·
    source_missing · bad_output_dir · busy · db_busy — 앱은 이때 아이폰 안에서 GIF 를 만들어 사진 보관함에 저장합니다."""
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON 본문이 필요합니다"}), 400
    device_id = str(body.get("device_id") or _header("X-Device-Id") or "").strip()
    if not device_id:
        return jsonify({"error": "device_id 가 필요합니다"}), 400
    raw_ids = body.get("asset_ids")
    if not isinstance(raw_ids, list):
        return jsonify({"error": "asset_ids 목록이 필요합니다"}), 400
    ids = []
    for value in raw_ids:
        text = str(value)
        if text and text not in ids:
            ids.append(text)
    keep_asset = str(body.get("keep_asset_id") or "")
    keep_photo_id = None
    if body.get("keep_id") not in (None, ""):
        try:
            keep_photo_id = int(body.get("keep_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "keep_id 는 서버 사진 id 숫자여야 합니다"}), 400
    if len(ids) < 2 or (keep_photo_id is None and keep_asset not in ids):
        return jsonify({"error": "대표 사진을 포함해 두 장 이상 골라야 합니다"}), 400
    if keep_asset and keep_asset not in ids:
        return jsonify({"error": "대표 사진을 포함해 두 장 이상 골라야 합니다"}), 400
    import photo_burst
    import photos as photos_api
    try:
        max_distance = min(pix.SIMILAR_MAX_DISTANCE,
                           max(0, int(body.get("max_distance", CLEANUP_DEFAULT_MAX_DISTANCE))))
        max_gap = min(photo_burst.MAX_GAP_LIMIT, max(1, int(body.get("max_gap", photo_burst.DEFAULT_MAX_GAP))))
        size = int(body.get("size", 800))
        frame_ms = photo_burst.parse_frame_ms(
            body.get("frame_ms", body.get("duration_ms", body.get("delay_ms", photo_burst.GIF_DEFAULT_DELAY_MS))))
    except (TypeError, ValueError):
        return jsonify({"error": f"max_distance, max_gap, size, frame_ms 는 숫자여야 합니다 "
                                  f"(frame_ms 는 {photo_burst.GIF_MIN_DELAY_MS}~{photo_burst.GIF_MAX_DELAY_MS}ms)"}), 400
    output_dir = body.get("output_dir")
    if output_dir is not None and not isinstance(output_dir, str):
        return jsonify({"error": "output_dir 은 폴더 경로 문자열이어야 합니다"}), 400
    try:
        # cleanup_mode 를 보낸 경우에만 원본을 옮깁니다 (예전 cleanup 불리언은 아이폰 앱에서 계속 무시)
        cleanup_mode = "keep_all" if body.get("cleanup_mode") in (None, "") else photos_api.resolve_cleanup_mode(body)
    except ValueError as exc:
        return jsonify({"error": str(exc), "error_code": "bad_cleanup_mode"}), 400
    if len(ids) > photo_burst.GIF_MAX_FRAMES:
        return jsonify({"error": f"GIF 는 한 번에 {photo_burst.GIF_MAX_FRAMES}장까지 만들 수 있습니다"}), 400
    if size not in photo_burst.GIF_SIZES:
        return jsonify({"error": "지원하지 않는 GIF 크기입니다"}), 400

    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT asset_id, sha256, rel_path FROM phone_uploads WHERE device_id = ? AND asset_id IN ({marks})",
            [device_id, *ids]).fetchall()
        uploads = {r["asset_id"]: r for r in rows}
        missing = [a for a in ids if a not in uploads]
        if missing:
            return jsonify({"error": f"아직 서버에 올라가지 않은 사진이 {len(missing)}장 있습니다",
                            "error_code": "not_uploaded", "asset_ids": missing}), 409
        mapping = {}
        for asset_id in ids:
            up = uploads[asset_id]
            candidates = conn.execute(
                """SELECT p.id,
                          (SELECT f.rel_path FROM photo_files f WHERE f.photo_id = p.id AND f.missing = 0
                           ORDER BY f.id LIMIT 1) AS rel_path
                   FROM photos p WHERE p.sha256 = ? ORDER BY p.id""", (up["sha256"],)).fetchall()
            chosen = None
            if up["rel_path"]:
                chosen = next((c for c in candidates if c["rel_path"] == up["rel_path"]), None)
            chosen = chosen or next((c for c in candidates if c["rel_path"]), None)
            chosen = chosen or (candidates[0] if candidates else None)
            if chosen is None:
                missing.append(asset_id)
            else:
                mapping[asset_id] = chosen["id"]
    finally:
        conn.close()
    if missing:
        return jsonify({"error": f"아직 서버 사진 목록에 없는 사진이 {len(missing)}장 있습니다",
                        "error_code": "not_uploaded", "asset_ids": missing}), 409
    photo_ids = []
    for asset_id in ids:
        if mapping[asset_id] not in photo_ids:
            photo_ids.append(mapping[asset_id])
    if len(photo_ids) < 2:
        return jsonify({"error": "서버에서 서로 다른 사진 두 장 이상을 찾지 못했습니다",
                        "error_code": "not_burst"}), 400
    keep_photo = keep_photo_id if keep_photo_id is not None else mapping[keep_asset]
    if keep_photo not in photo_ids:
        return jsonify({"error": "대표 사진(keep_id)이 이 연속 사진 묶음에 없습니다",
                        "error_code": "not_burst"}), 400
    try:
        result = photos_api.create_burst_gif_for_ids(photo_ids, keep_photo, max_distance, max_gap,
                                                     size, frame_ms, cleanup=False, cleanup_mode=cleanup_mode,
                                                     actor="아이폰 정리", output_dir=output_dir)
    except photos_api.BurstGifError as exc:
        payload = {"error": exc.message}
        if exc.code:
            payload["error_code"] = exc.code
        return jsonify(payload), exc.status
    result.update(device_id=device_id, source_asset_ids=ids, keep_asset_id=keep_asset, keep_id=keep_photo)
    return jsonify(result)
