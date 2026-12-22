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
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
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


def register_phone_routes(app, start_scan=None, scan_running=None):
    if start_scan:
        _scan_hook["start"] = start_scan
    if scan_running:
        _scan_hook["running"] = scan_running
    # 저장공간 부족으로 보조 드라이브에 임시 저장했던 파일이 원래 매체로 옮겨지면 그때 인덱싱합니다.
    storage_overflow.add_migration_hook(_on_overflow_migrated)
    app.register_blueprint(bp)


def _settings():
    import json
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
                    rel = None
                    if not dup:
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
                status = "duplicate" if dup else "saved"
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
