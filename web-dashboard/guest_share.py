# -*- coding: utf-8 -*-
"""🔐 URL 초대장 — PIN 필수 · 원본 다운로드 허용 게스트 열람.

흐름
  1. 관리자(Settings › 🔗 초대 링크)가 초대를 만듭니다: 제목 · 범위(all | tags | album | date | photos, 조합 가능) ·
     만료(1~30일, 기본 7일) · PIN(4~6자리 숫자, 필수) · 원본 다운로드 허용(기본 켜짐) · 1회용(max_sessions) ·
     관리자 메모.
  2. 서버는 256비트 랜덤 토큰을 만들어 URL 로 **한 번만** 돌려줍니다:  https://host/i#<token>
     · 토큰은 #(프래그먼트) 뒤라 Apache·Flask 로그·Referer 에 남지 않습니다.
     · DB(credentials/guest_shares.db, 0600)에는 SHA-256 해시만 저장합니다.
  3. 게스트가 링크를 열면 GET /i 랜딩(JS 가 location.hash 에서 토큰을 읽음 → 미리보기 봇이 긁어도 GET 만으로는
     소비되지 않음) → PIN 입력 → POST /api/guest/redeem → 별도 불투명 쿠키 myagent_guest
     (HttpOnly · SameSite=Lax · 만료 = min(초대 만료, 12시간)) → location.replace('/guest').
  4. /guest: 초대 범위 안에서 **민감·숨김·사라진 파일을 뺀** 사진만 격자·뷰어(동영상 Range · compat 폴백 ·
     allow_download=1 일 때만 다운로드 버튼)로 보여 줍니다.
  5. 보안
     · 게스트 쿠키로 기존 대시보드 라우트(276개)를 부르면 app._require_login 이 전부 404 로 막습니다.
     · 모든 게스트 사진 단건 API(detail · image · video · compat · download)는 _scoped_photo() 하나를 통과 —
       범위 밖 · 민감 · 숨김 · 파일 없음은 전부 404 (IDOR 방지, 존재 여부 비노출).
     · 상세 응답은 화이트리스트 키만 내려 path · files · exif/GPS · ai · 메모 · 히스토리 · 플래그를 뺍니다.
     · 모든 게스트 응답에 Cache-Control: no-store.
     · PIN 5회 실패 → 15분 잠금, redeem 은 IP 기준 시도 제한, 폐기(revoke) 즉시 차단.
     · guest_access_log 에 redeem · list · detail · download · denied · logout 을 남깁니다
       (사진 격자의 썸네일·동영상 요청은 양이 많아 성공 건은 남기지 않고 거부만 남깁니다).
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (Blueprint, Response, abort, g, jsonify, make_response, redirect, render_template,
                   request, send_file, session)
from werkzeug.security import check_password_hash, generate_password_hash

import photo_albums
import photo_index as pix
import photos

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "credentials" / "guest_shares.db"

GUEST_COOKIE_NAME = "myagent_guest"
GUEST_SESSION_HOURS = 12
INVITE_DEFAULT_DAYS = 7
INVITE_MIN_DAYS = 1
INVITE_MAX_DAYS = 30
PIN_MIN_LEN = 4
PIN_MAX_LEN = 6
PIN_MAX_FAILURES = 5
PIN_LOCK_SECONDS = 15 * 60
MAX_SCOPE_PHOTOS = 500
MAX_SCOPE_TAGS = 50
MAX_LABEL_CHARS = 80
MAX_NOTE_CHARS = 200
MAX_SESSIONS_LIMIT = 100
LIST_PER_PAGE_DEFAULT = 60
LIST_PER_PAGE_MAX = 100
LOG_VIEW_LIMIT = 100

# redeem 시도 제한 (IP 기준): 5분에 10회 실패 → 5분 잠금
REDEEM_MAX_FAILURES = 10
REDEEM_WINDOW_SECONDS = 5 * 60
REDEEM_LOCK_SECONDS = 5 * 60

# guest compat(동영상 H.264 변환) 새 작업 시작 제한 (세션 기준)
COMPAT_MIN_INTERVAL_SECONDS = 5
COMPAT_MAX_PER_WINDOW = 10
COMPAT_WINDOW_SECONDS = 10 * 60

_GUEST_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_PIN_RE = re.compile(r"^\d{%d,%d}$" % (PIN_MIN_LEN, PIN_MAX_LEN))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ALWAYS_VISIBLE_SQL = (f"NOT {photos.SENSITIVE_SQL} AND NOT {photos.HIDDEN_SQL} AND {photos.LIVE_FILE_SQL}")

# 게스트 쿠키로 부를 수 있는 경로 (화이트리스트). 나머지는 전부 404.
GUEST_ALLOWED_PATHS = frozenset({"/guest", "/static/guest.css", "/static/guest.js"})
GUEST_ALLOWED_PREFIXES = ("/api/guest/",)
# 게스트 쿠키가 있어도 열어 주는 공개 경로 (다른 초대 링크를 다시 열거나 PIN 을 다시 교환할 때)
GUEST_PUBLIC_PATHS = frozenset({"/i", "/api/guest/redeem"})

bp = Blueprint("guest_share", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS guest_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    scope_type TEXT NOT NULL DEFAULT 'all',
    scope_json TEXT NOT NULL DEFAULT '{}',
    pin_hash TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL,
    max_sessions INTEGER NOT NULL DEFAULT 0,
    session_count INTEGER NOT NULL DEFAULT 0,
    allow_download INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    revoked_at REAL,
    last_access_at REAL,
    note TEXT NOT NULL DEFAULT '',
    pin_failed_count INTEGER NOT NULL DEFAULT 0,
    pin_locked_until REAL
);
CREATE TABLE IF NOT EXISTS guest_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invite_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_seen_at REAL,
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS guest_access_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invite_id INTEGER,
    session_id INTEGER,
    at REAL NOT NULL,
    ip TEXT,
    user_agent TEXT,
    path TEXT,
    photo_id INTEGER,
    action TEXT
);
CREATE INDEX IF NOT EXISTS idx_guest_sessions_invite ON guest_sessions(invite_id);
CREATE INDEX IF NOT EXISTS idx_guest_sessions_hash ON guest_sessions(token_hash);
CREATE INDEX IF NOT EXISTS idx_guest_access_invite ON guest_access_log(invite_id, at);
"""

_schema_lock = threading.Lock()
_schema_ready = set()
_redeem_lock = threading.Lock()
_redeem_failures = {}
_redeem_locked_until = {}
_compat_lock = threading.Lock()
_compat_triggers = {}


class ScopeError(ValueError):
    """초대 범위(scope) 입력이 잘못됐을 때 (API 400)."""


# ---------------------------------------------------------------- DB

def resolve_db_path() -> Path:
    raw = (os.environ.get("GUEST_SHARES_DB_PATH") or "").strip()
    return Path(raw) if raw else DEFAULT_DB_PATH


def reset_schema_cache():
    """테스트용: 스키마 확인 캐시를 비웁니다."""
    with _schema_lock:
        _schema_ready.clear()


def _ensure_schema(conn, path):
    key = str(Path(path).resolve())
    with _schema_lock:
        if key in _schema_ready:
            return
    conn.executescript(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(guest_invites)")}
    for name, ddl in (("pin_failed_count", "INTEGER NOT NULL DEFAULT 0"),
                      ("pin_locked_until", "REAL")):
        if name not in cols:
            conn.execute(f"ALTER TABLE guest_invites ADD COLUMN {name} {ddl}")
    conn.commit()
    with _schema_lock:
        _schema_ready.add(key)


def _connect():
    path = resolve_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    if new:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    _ensure_schema(conn, path)
    return conn


def _hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _kst_text(epoch):
    if epoch is None:
        return ""
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def _kst_iso(epoch=None):
    epoch = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(float(epoch), tz=timezone(timedelta(hours=9))).strftime("%Y-%m-%dT%H:%M:%S")


def _client_ip():
    """접속 IP — Apache·ngrok 을 거치면 remote_addr 은 127.0.0.1 이라 X-Forwarded-For 의 마지막 값을 씁니다."""
    peer = (request.remote_addr or "unknown").strip()
    if peer in {"127.0.0.1", "::1"}:
        return request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or peer
    return peer


# ---------------------------------------------------------------- 범위(scope)

def _clean_tags(raw):
    if isinstance(raw, str):
        raw = [part for part in re.split(r"[,\n]", raw)]
    if not isinstance(raw, (list, tuple)):
        raise ScopeError("tags 는 태그 목록이어야 합니다.")
    out = []
    for t in raw:
        value = str(t or "").strip().lstrip("#").strip()[:64]
        if value and value not in out:
            out.append(value)
    return out[:MAX_SCOPE_TAGS]


def _parse_date(value, name):
    text = str(value or "").strip()
    if not text:
        return None
    if not _DATE_RE.match(text):
        raise ScopeError(f"{name} 는 YYYY-MM-DD 형식이어야 합니다.")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ScopeError(f"{name} 은 올바른 날짜가 아닙니다.")
    return text


def _parse_ids(raw):
    if isinstance(raw, str):
        raw = [part for part in re.split(r"[,\s]+", raw) if part.strip()]
    if not isinstance(raw, (list, tuple)):
        raise ScopeError("사진 목록이 잘못됐습니다.")
    out = []
    for v in raw:
        if isinstance(v, bool):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    if len(out) > MAX_SCOPE_PHOTOS:
        raise ScopeError(f"선택 사진은 한 번에 {MAX_SCOPE_PHOTOS}장까지입니다.")
    return out


def normalize_scope(raw):
    """입력 범위를 정규화: {"types": [...], "tags": [...], "album_id": n, "from": ..., "to": ..., "ids": [...]}.
    여러 종류가 함께 오면 AND 로 조합합니다. 잘못된 입력이면 ScopeError."""
    if raw is None or raw == "" or raw == "all":
        return {"types": ["all"]}
    if isinstance(raw, list):
        merged = {}
        for part in raw:
            if not isinstance(part, (dict, str)):
                raise ScopeError("범위 형식이 잘못됐습니다.")
            if isinstance(part, str):
                part = {"type": part}
            for key, value in part.items():
                if key in ("type", "types"):
                    continue
                if key in ("tags", "album_id", "album", "from", "to", "date_from", "date_to", "ids", "photo_ids"):
                    if value not in (None, "", []):
                        merged[key] = value
        raw = merged
    if isinstance(raw, str):
        raw = {"type": raw}
    if not isinstance(raw, dict):
        raise ScopeError("범위 형식이 잘못됐습니다.")

    stype = str(raw.get("type") or "").strip().lower()
    out = {}
    types = []

    tags_raw = raw.get("tags")
    if tags_raw is None and stype == "tags":
        tags_raw = raw.get("values")
    if tags_raw not in (None, "", []):
        tags = _clean_tags(tags_raw)
        if not tags:
            raise ScopeError("태그 범위에는 태그를 하나 이상 넣어 주세요.")
        out["tags"] = tags
        types.append("tags")
    elif stype == "tags":
        raise ScopeError("태그 범위에는 태그를 하나 이상 넣어 주세요.")

    album_raw = raw.get("album_id", raw.get("album"))
    if album_raw not in (None, ""):
        if isinstance(album_raw, bool):
            raise ScopeError("앨범 id 가 잘못됐습니다.")
        try:
            album_id = int(album_raw)
        except (TypeError, ValueError):
            raise ScopeError("앨범 id 가 잘못됐습니다.")
        if album_id <= 0:
            raise ScopeError("앨범 id 가 잘못됐습니다.")
        out["album_id"] = album_id
        types.append("album")
    elif stype == "album":
        raise ScopeError("앨범 범위에는 album_id 가 필요합니다.")

    date_from = _parse_date(raw.get("from", raw.get("date_from")), "시작일")
    date_to = _parse_date(raw.get("to", raw.get("date_to")), "종료일")
    if date_from and date_to and date_from > date_to:
        raise ScopeError("시작일이 종료일보다 늦습니다.")
    if date_from:
        out["from"] = date_from
    if date_to:
        out["to"] = date_to
    if date_from or date_to:
        types.append("date")
    elif stype == "date":
        raise ScopeError("기간 범위에는 시작일 또는 종료일이 필요합니다.")

    ids_raw = raw.get("ids", raw.get("photo_ids"))
    if ids_raw not in (None, "", []):
        ids = _parse_ids(ids_raw)
        if not ids:
            raise ScopeError("선택한 사진이 없습니다.")
        out["ids"] = ids
        types.append("photos")
    elif stype == "photos":
        raise ScopeError("사진 범위에는 ids 가 필요합니다.")

    if not types:
        if stype not in ("", "all"):
            raise ScopeError("알 수 없는 범위 종류입니다.")
        return {"types": ["all"]}
    out["types"] = types
    return out


def parse_scope_json(text):
    """DB 의 scope_json → dict. 깨진 값이면 None (호출 쪽은 fail-closed)."""
    try:
        scope = json.loads(text or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(scope, dict):
        return None
    if scope.get("types") == ["all"] or not any(k in scope for k in ("tags", "album_id", "from", "to", "shas", "ids")):
        if isinstance(scope.get("types"), list) and "all" in scope["types"]:
            return {"types": ["all"]}
        return None
    return scope


def scope_where(conn, scope):
    """범위 → (SQL, params). p 별칭 기준. 깨진/빈 범위는 아무 사진도 맞지 않는 '0' (fail-closed)."""
    if not isinstance(scope, dict):
        return "0", []
    clauses, params = [], []
    tags = scope.get("tags") or []
    if tags:
        marks = ",".join("?" * len(tags))
        clauses.append(f"EXISTS (SELECT 1 FROM photo_tags gt WHERE gt.sha256 = p.sha256 "
                       f"AND LOWER(gt.tag) IN ({marks}))")
        params += [str(t).lower() for t in tags]
    album_id = scope.get("album_id")
    if album_id not in (None, ""):
        where, aparams = photo_albums.topic_where(conn, album_id)
        clauses.append(f"({where})")
        params += list(aparams)
    if scope.get("from"):
        clauses.append(f"{pix.PHOTO_DAY_SQL} >= ?")
        params.append(scope["from"])
    if scope.get("to"):
        clauses.append(f"{pix.PHOTO_DAY_SQL} <= ?")
        params.append(scope["to"])
    shas = scope.get("shas") or []
    ids = scope.get("ids") or []
    if shas:
        marks = ",".join("?" * len(shas))
        clauses.append(f"p.sha256 IN ({marks})")
        params += [str(s) for s in shas]
    elif ids:
        marks = ",".join("?" * len(ids))
        clauses.append(f"p.id IN ({marks})")
        params += [int(i) for i in ids]
    if not clauses:
        if scope.get("types") == ["all"]:
            return "1=1", []
        return "0", []
    return " AND ".join(clauses), params


def _scope_summary(conn, scope):
    if not isinstance(scope, dict):
        return "잘못된 범위"
    parts = []
    if scope.get("tags"):
        parts.append("태그 " + ", ".join("#" + t for t in scope["tags"]))
    if scope.get("album_id") not in (None, ""):
        title = ""
        if conn is not None:
            try:
                row = conn.execute("SELECT title FROM photo_albums WHERE id = ?", (int(scope["album_id"]),)).fetchone()
                title = row["title"] if row else ""
            except sqlite3.Error:
                title = ""
        parts.append(f"앨범 '{title}'" if title else f"앨범 #{scope['album_id']}")
    if scope.get("from") or scope.get("to"):
        parts.append(f"기간 {scope.get('from') or '처음'} ~ {scope.get('to') or '최근'}")
    if scope.get("shas"):
        parts.append(f"선택한 사진 {len(scope['shas'])}장")
    elif scope.get("ids"):
        parts.append(f"선택한 사진 {len(scope['ids'])}장")
    if not parts:
        return "전체 (민감·숨김 제외)"
    return " · ".join(parts)


def _count_photos(conn, scope):
    where, params = scope_where(conn, scope)
    if where == "0":
        return 0
    row = conn.execute(f"SELECT COUNT(*) FROM photos p WHERE ({where}) AND {ALWAYS_VISIBLE_SQL}", params).fetchone()
    return int(row[0] or 0)


# ---------------------------------------------------------------- 게스트 세션

def _invite_from_row(row):
    return {
        "id": row["id"],
        "label": row["label"],
        "scope_type": row["scope_type"],
        "expires_at": float(row["expires_at"] or 0),
        "allow_download": bool(row["allow_download"]),
        "max_sessions": int(row["max_sessions"] or 0),
        "session_count": int(row["session_count"] or 0),
        "note": row["note"] or "",
    }


def is_guest_path(path):
    path = path or ""
    return path in GUEST_ALLOWED_PATHS or any(path.startswith(p) for p in GUEST_ALLOWED_PREFIXES)


def resolve_guest_cookie():
    """myagent_guest 쿠키를 확인해 유효하면 g.guest 를 채웁니다.

    반환: 'none' (쿠키 없음) | 'invalid' (쿠키가 있지만 만료·폐기·무효) | 'valid'
    """
    g.guest = None
    raw = request.cookies.get(GUEST_COOKIE_NAME)
    if not raw:
        return "none"
    if not _GUEST_TOKEN_RE.match(raw):
        return "invalid"
    token_hash = _hash_token(raw)
    now = time.time()
    try:
        conn = _connect()
    except sqlite3.Error:
        return "invalid"
    try:
        row = conn.execute(
            """SELECT s.id AS session_id, s.invite_id, s.expires_at AS session_expires_at,
                      s.revoked_at AS session_revoked_at, s.last_seen_at,
                      i.id, i.label, i.scope_type, i.scope_json, i.expires_at, i.allow_download,
                      i.max_sessions, i.session_count, i.note, i.revoked_at AS invite_revoked_at
               FROM guest_sessions s JOIN guest_invites i ON i.id = s.invite_id
               WHERE s.token_hash = ?""", (token_hash,)).fetchone()
        if row is None:
            return "invalid"
        if row["session_revoked_at"] is not None or row["invite_revoked_at"] is not None:
            return "invalid"
        if float(row["session_expires_at"] or 0) <= now or float(row["expires_at"] or 0) <= now:
            return "invalid"
        scope = parse_scope_json(row["scope_json"])
        try:
            if not row["last_seen_at"] or now - float(row["last_seen_at"]) > 60:
                conn.execute("UPDATE guest_sessions SET last_seen_at = ? WHERE id = ?", (now, row["session_id"]))
                conn.execute("UPDATE guest_invites SET last_access_at = ? WHERE id = ?", (now, row["invite_id"]))
                conn.commit()
        except sqlite3.Error:
            pass
        g.guest = {
            "session_id": row["session_id"],
            "invite_id": row["invite_id"],
            "session_expires_at": float(row["session_expires_at"]),
            "invite": _invite_from_row(row),
            "scope": scope,
        }
        return "valid"
    except sqlite3.Error:
        return "invalid"
    finally:
        conn.close()


def guest_not_found_response():
    """게스트 쿠키로 허용되지 않는 경로(대시보드 전체·관리자 API·다른 기능)를 부르면 404."""
    if (request.path or "").startswith("/api/"):
        resp = jsonify({"error": "not found"})
        resp.status_code = 404
        return resp
    abort(404)


def guest_denied_response(path, expired=False):
    """게스트가 아닌데 게스트 전용 경로를 부른 경우: /guest → /i, API → 401 guest_required."""
    if path == "/guest":
        resp = make_response(redirect("/i"))
    else:
        resp = jsonify({"error": "게스트 세션이 필요합니다.", "code": "guest_required"})
        resp.status_code = 401
    if expired:
        resp.delete_cookie(GUEST_COOKIE_NAME, path="/")
    return resp


def guest_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not getattr(g, "guest", None):
            return jsonify({"error": "게스트 세션이 필요합니다.", "code": "guest_required"}), 401
        return fn(*args, **kwargs)
    return wrapper


def _not_found():
    return jsonify({"error": "not found"}), 404


def _log_access(conn, invite_id, session_id, action, photo_id=None, path=None):
    """guest_access_log 한 줄 기록. 실패해도 본 요청을 막지 않습니다."""
    try:
        conn.execute(
            "INSERT INTO guest_access_log (invite_id, session_id, at, ip, user_agent, path, photo_id, action) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (invite_id, session_id, time.time(), _client_ip(),
             (request.headers.get("User-Agent") or "")[:300],
             (path or request.path or "")[:300], photo_id, str(action or "")[:40]))
        conn.commit()
    except sqlite3.Error:
        pass


def _access_log_for_guest(action, photo_id=None):
    """게스트 접근 기록을 guest DB 에 남깁니다 (사진 DB 연결과 별개 — 여기서 직접 guest DB 를 엽니다)."""
    guest = getattr(g, "guest", None)
    if not guest:
        return
    try:
        gconn = _connect()
    except sqlite3.Error:
        return
    try:
        _log_access(gconn, guest.get("invite_id"), guest.get("session_id"), action,
                    photo_id=photo_id, path=request.path[:300])
    finally:
        gconn.close()


def _log_guest_denied(photo_id, action):
    _access_log_for_guest(f"denied:{action}", photo_id=photo_id)


def _scoped_photo(conn, guest, photo_id):
    """게스트 사진 단건의 **유일한 관문**: 범위 안 + 민감·숨김 아님 + 살아 있는 파일. 아니면 None (→ 404)."""
    scope = guest.get("scope")
    where, params = scope_where(conn, scope)
    if where == "0":
        return None
    try:
        row = conn.execute(
            f"""SELECT p.*, {photos.SENSITIVE_SQL} AS sensitive, {photos.HIDDEN_SQL} AS hidden,
                       {photos.ROTATION_SQL} AS rotation, {photos.CROP_SQL} AS crop_json,
                       {photos.HIGHLIGHTS_SQL} AS highlights_json, {photos.FILE_NAME_SQL} AS file_name
                FROM photos p
                WHERE p.id = ? AND ({where}) AND {ALWAYS_VISIBLE_SQL}
                LIMIT 1""", [int(photo_id)] + list(params)).fetchone()
    except sqlite3.Error:
        return None
    return row


# ---------------------------------------------------------------- 렌더 (게스트 화면)

@bp.after_request
def _guest_no_store(response):
    """게스트 계열 응답은 브라우저·프록시 캐시에 남기지 않습니다 (폐기 후 캐시 잔존 방지)."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@bp.route("/i")
def guest_landing():
    """초대 링크 랜딩 — 토큰은 JS 가 location.hash 에서 읽습니다. GET 만으로는 토큰을 소비하지 않습니다."""
    return render_template("guest_landing.html")


@bp.route("/guest")
def guest_page():
    """게스트 전용 경량 뷰. 게스트 세션이 없으면 app._require_login 이 /i 로 보냅니다."""
    if not getattr(g, "guest", None):
        return redirect("/i")
    return render_template("guest.html")


# ---------------------------------------------------------------- redeem (PIN 교환)

def _invite_invalid():
    return jsonify({"error": "초대 링크가 유효하지 않거나 만료되었습니다.", "code": "invite_invalid"}), 404


def _pin_locked_response(retry_after):
    retry_after = max(1, int(retry_after))
    minutes = max(1, (retry_after + 59) // 60)
    resp = jsonify({
        "error": f"PIN을 {PIN_MAX_FAILURES}회 잘못 입력해 잠시 잠겼습니다. {minutes}분 뒤 다시 시도해 주세요.",
        "code": "pin_locked", "retry_after": retry_after,
    })
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def _redeem_throttled_response(retry_after):
    retry_after = max(1, int(retry_after))
    resp = jsonify({
        "error": f"시도가 너무 많습니다. {max(1, (retry_after + 59) // 60)}분 뒤 다시 시도해 주세요.",
        "code": "too_many_attempts", "retry_after": retry_after,
    })
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def _redeem_rate_block():
    ip = _client_ip()
    now = time.time()
    with _redeem_lock:
        locked = _redeem_locked_until.get(ip, 0)
        if locked > now:
            return _redeem_throttled_response(int(locked - now) or 1)
    return None


def _record_redeem_failure():
    ip = _client_ip()
    now = time.time()
    with _redeem_lock:
        fails = [t for t in _redeem_failures.get(ip, []) if now - t < REDEEM_WINDOW_SECONDS]
        fails.append(now)
        if len(fails) >= REDEEM_MAX_FAILURES:
            _redeem_locked_until[ip] = now + REDEEM_LOCK_SECONDS
            _redeem_failures.pop(ip, None)
            return _redeem_throttled_response(REDEEM_LOCK_SECONDS)
        _redeem_failures[ip] = fails
    return None


def _clear_redeem_failures():
    ip = _client_ip()
    with _redeem_lock:
        _redeem_failures.pop(ip, None)
        _redeem_locked_until.pop(ip, None)


def reset_redeem_rate_limit():
    """테스트용: redeem 시도 제한 기록을 비웁니다."""
    with _redeem_lock:
        _redeem_failures.clear()
        _redeem_locked_until.clear()


@bp.route("/api/guest/redeem", methods=["POST"])
def api_guest_redeem():
    """{token, pin} → 게스트 세션 생성 + myagent_guest 쿠키. PIN 필수 (4~6자리)."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "요청 형식이 올바르지 않습니다.", "code": "invalid_request"}), 400
    token = str(body.get("token") or "").strip()
    pin_raw = body.get("pin")
    pin = "" if pin_raw is None else str(pin_raw).strip()
    if not token or len(token) < 20 or len(token) > 200:
        return _invite_invalid()
    blocked = _redeem_rate_block()
    if blocked:
        return blocked

    token_hash = _hash_token(token)
    now = time.time()
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 정보를 읽지 못했습니다. 잠시 후 다시 시도해 주세요."}), 503
    try:
        inv = conn.execute("SELECT * FROM guest_invites WHERE token_hash = ?", (token_hash,)).fetchone()
        if inv is None or inv["revoked_at"] is not None or float(inv["expires_at"] or 0) <= now:
            blocked = _record_redeem_failure()
            return blocked or _invite_invalid()
        max_sessions = int(inv["max_sessions"] or 0)
        if max_sessions > 0 and int(inv["session_count"] or 0) >= max_sessions:
            return _invite_invalid()
        if not (inv["pin_hash"] or "").strip():
            return _invite_invalid()   # PIN 필수 — 해시 없는 비정상 행은 열지 않음

        locked_until = float(inv["pin_locked_until"] or 0)
        if locked_until > now:
            _log_access(conn, inv["id"], None, "denied:redeem_pin_locked", path=request.path)
            return _pin_locked_response(int(locked_until - now))

        if not pin:
            return jsonify({"error": "PIN을 입력해 주세요.", "code": "pin_required"}), 401
        if not _PIN_RE.match(pin) or not check_password_hash(inv["pin_hash"], pin):
            fails = int(inv["pin_failed_count"] or 0) + 1
            if fails >= PIN_MAX_FAILURES:
                conn.execute("UPDATE guest_invites SET pin_failed_count = 0, pin_locked_until = ? WHERE id = ?",
                             (now + PIN_LOCK_SECONDS, inv["id"]))
                conn.commit()
                _log_access(conn, inv["id"], None, "denied:redeem_pin_locked", path=request.path)
                return _pin_locked_response(PIN_LOCK_SECONDS)
            conn.execute("UPDATE guest_invites SET pin_failed_count = ? WHERE id = ?", (fails, inv["id"]))
            conn.commit()
            blocked = _record_redeem_failure()
            if blocked:
                return blocked
            return jsonify({"error": "PIN이 올바르지 않습니다.", "code": "pin_invalid",
                            "remaining_attempts": PIN_MAX_FAILURES - fails}), 401

        # PIN 통과 → 게스트 세션 발급
        session_token = secrets.token_urlsafe(32)
        session_hash = _hash_token(session_token)
        expires = min(float(inv["expires_at"]), now + GUEST_SESSION_HOURS * 3600)
        cur = conn.execute(
            "INSERT INTO guest_sessions (invite_id, token_hash, created_at, expires_at, last_seen_at, ip, user_agent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (inv["id"], session_hash, now, expires, now, _client_ip()[:100],
             (request.headers.get("User-Agent") or "")[:300]))
        session_id = cur.lastrowid
        conn.execute(
            "UPDATE guest_invites SET session_count = session_count + 1, last_access_at = ?, "
            "pin_failed_count = 0, pin_locked_until = NULL WHERE id = ?", (now, inv["id"]))
        _log_access(conn, inv["id"], session_id, "redeem", path=request.path)
        _clear_redeem_failures()
        # external_access after_request 가 '인증된 요청'으로 보게 함 (알림 폭탄 방지)
        g.guest = {"session_id": session_id, "invite_id": inv["id"], "session_expires_at": expires,
                   "invite": _invite_from_row(inv), "scope": parse_scope_json(inv["scope_json"])}
        resp = jsonify({"success": True, "redirect": "/guest",
                        "session_expires_at": expires, "session_expires_text": _kst_text(expires)})
        resp.set_cookie(GUEST_COOKIE_NAME, session_token, max_age=max(1, int(expires - now)),
                        httponly=True, samesite="Lax", path="/")
        return resp
    finally:
        conn.close()


@bp.route("/api/guest/logout", methods=["POST"])
@guest_required
def api_guest_logout():
    guest = g.guest
    try:
        conn = _connect()
        try:
            conn.execute("UPDATE guest_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                         (time.time(), guest["session_id"]))
            _log_access(conn, guest["invite_id"], guest["session_id"], "logout", path=request.path)
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    resp = jsonify({"success": True})
    resp.delete_cookie(GUEST_COOKIE_NAME, path="/")
    return resp


# ---------------------------------------------------------------- 게스트 API

@bp.route("/api/guest/session")
@guest_required
def api_guest_session():
    guest = g.guest
    invite = guest["invite"]
    photo_count = 0
    try:
        conn, _cfg = photos._db()
    except Exception:
        conn = None
    if conn is not None:
        try:
            photo_count = _count_photos(conn, guest["scope"])
        except sqlite3.Error:
            photo_count = 0
        finally:
            conn.close()
    return jsonify({
        "ok": True,
        "label": invite["label"],
        "scope_type": invite["scope_type"],
        "photo_count": photo_count,
        "allow_download": bool(invite["allow_download"]),
        "expires_at": invite["expires_at"],
        "expires_text": _kst_text(invite["expires_at"]),
        "session_expires_at": guest["session_expires_at"],
        "session_expires_text": _kst_text(guest["session_expires_at"]),
    })


def _int_arg(name, default, lo, hi):
    raw = request.args.get(name)
    try:
        value = int(raw) if raw is not None and str(raw).strip() != "" else default
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


@bp.route("/api/guest/photos")
@guest_required
def api_guest_photos():
    """초대 범위 안의 사진 목록 (정렬·페이지네이션만 — 자유 필터 파라미터는 받지 않습니다)."""
    guest = g.guest
    page = _int_arg("page", 1, 1, 100000)
    per_page = _int_arg("per_page", LIST_PER_PAGE_DEFAULT, 1, LIST_PER_PAGE_MAX)
    sort = request.args.get("sort") or "taken_desc"
    if sort not in ("taken_desc", "taken_asc"):
        sort = "taken_desc"
    empty = {"items": [], "total": 0, "page": page, "per_page": per_page, "has_more": False, "sort": sort}
    try:
        conn, _cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return jsonify(empty)
    try:
        where, params = scope_where(conn, guest["scope"])
        if where == "0":
            return jsonify(empty)
        base = f"FROM photos p WHERE ({where}) AND {ALWAYS_VISIBLE_SQL}"
        total = int(conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0] or 0)
        order = ("(p.taken_at IS NULL), p.taken_at ASC, p.id ASC" if sort == "taken_asc"
                 else "(p.taken_at IS NULL), p.taken_at DESC, p.id DESC")
        rows = conn.execute(
            f"""SELECT p.id, p.taken_at, p.width, p.height, COALESCE(p.media_type, 'image') AS media_type,
                       p.duration, {photos.ROTATION_SQL} AS rotation
                {base} ORDER BY {order} LIMIT ? OFFSET ?""",
            list(params) + [per_page, (page - 1) * per_page]).fetchall()
        items = [{
            "id": r["id"], "taken_at": r["taken_at"], "width": r["width"], "height": r["height"],
            "media_type": (r["media_type"] or "image"), "duration": r["duration"],
            "rotation": int(r["rotation"] or 0),
        } for r in rows]
        _access_log_for_guest("list")
        return jsonify({"items": items, "total": total, "page": page, "per_page": per_page,
                        "has_more": (page - 1) * per_page + len(items) < total, "sort": sort})
    except sqlite3.Error:
        return jsonify(empty)
    finally:
        conn.close()


@bp.route("/api/guest/photos/<int:photo_id>")
@guest_required
def api_guest_photo_detail(photo_id):
    """사진 한 장 상세 — 화이트리스트 키만 내려 줍니다 (path · files · exif/GPS · ai · 메모 · 히스토리 · 플래그 없음)."""
    try:
        conn, _cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        row = _scoped_photo(conn, g.guest, photo_id)
        if row is None:
            _log_guest_denied(photo_id, "detail")
            return _not_found()
        tags = []
        title = ""
        try:
            tags = [t[0] for t in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND COALESCE(source, '') != 'system' ORDER BY rowid",
                (row["sha256"],))]
            flag = conn.execute("SELECT user_title FROM photo_flags WHERE sha256 = ?", (row["sha256"],)).fetchone()
            title = ((flag["user_title"] if flag else "") or "").strip()
        except sqlite3.Error:
            pass
        _access_log_for_guest("detail", photo_id=photo_id)
        return jsonify({
            "id": row["id"],
            "taken_at": row["taken_at"],
            "width": row["width"],
            "height": row["height"],
            "media_type": (row["media_type"] or "image"),
            "duration": row["duration"],
            "rotation": int(row["rotation"] or 0),
            "title": title,
            "tags": tags,
            "allow_download": bool(g.guest["invite"]["allow_download"]),
        })
    finally:
        conn.close()


@bp.route("/api/guest/photos/<int:photo_id>/image")
@guest_required
def api_guest_photo_image(photo_id):
    """썸네일(size=s) 또는 크게 보기(size=l). 기존 미리보기 캐시(.runtime/photo_thumbs)를 그대로 씁니다."""
    size_key = request.args.get("size", "s")
    if size_key not in ("s", "l"):
        size_key = "s"
    try:
        conn, cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        row = _scoped_photo(conn, g.guest, photo_id)
        if row is None:
            _log_guest_denied(photo_id, "image")
            return _not_found()
        rotation = (row["rotation"] or 0) % 360
        crop = pix.parse_crop(row["crop_json"])
        highlights = pix.parse_highlights(row["highlights_json"])
        sig = pix.edit_signature(crop, highlights)
        cache = pix.thumb_path(row["sha256"], size_key, rotation, sig)
        try:
            cache_exists = cache.exists()
        except OSError:
            cache_exists = False
        if not cache_exists:
            src = photos._source_path(conn, cfg, photo_id)
            if src is None:
                made = photos._thumb_without_source(row["sha256"], size_key, rotation, cache, sig, crop, highlights)
                if made is None:
                    return _not_found()
                if isinstance(made, bytes):
                    resp = Response(made, mimetype="image/jpeg")
                    resp.headers["Cache-Control"] = "no-store"
                    return resp
            else:
                try:
                    pix.make_thumbnail(photos._preview_source_for(src), cache, size_key, rotation,
                                       crop, highlights)
                except Exception:
                    return jsonify({"error": "이미지를 열 수 없습니다."}), 415
        try:
            resp = send_file(cache, mimetype="image/jpeg", conditional=True)
        except OSError:
            return _not_found()
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


@bp.route("/api/guest/photos/<int:photo_id>/video")
@guest_required
def api_guest_photo_video(photo_id):
    """동영상 원본 스트리밍 (Range 206 지원). download=1 같은 매개변수는 받지 않습니다 (다운로드는 /download)."""
    try:
        conn, cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        row = _scoped_photo(conn, g.guest, photo_id)
        if row is None or (row["media_type"] or "image") != "video":
            _log_guest_denied(photo_id, "video")
            return _not_found()
        src = photos._source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        mime = photos.PLAYABLE_VIDEO.get(src.suffix.lower(), row["mime_type"] or "application/octet-stream")
        try:
            resp = send_file(src, mimetype=mime, conditional=True)
        except OSError:
            return _not_found()
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


def _compat_trigger_allowed(session_id):
    now = time.time()
    with _compat_lock:
        stamps = [t for t in _compat_triggers.get(session_id, []) if now - t < COMPAT_WINDOW_SECONDS]
        if stamps and now - stamps[-1] < COMPAT_MIN_INTERVAL_SECONDS:
            return False, max(1, int(COMPAT_MIN_INTERVAL_SECONDS - (now - stamps[-1])))
        if len(stamps) >= COMPAT_MAX_PER_WINDOW:
            return False, max(1, int(COMPAT_WINDOW_SECONDS - (now - stamps[0])))
        stamps.append(now)
        _compat_triggers[session_id] = stamps
    return True, 0


@bp.route("/api/guest/photos/<int:photo_id>/video/compat/status")
@guest_required
def api_guest_photo_video_compat_status(photo_id):
    """코덱을 못 읽는 기기용 H.264 변환 상태·시작 (기존 photos 의 변환 작업 큐·세마포어를 그대로 씁니다)."""
    try:
        conn, cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        row = _scoped_photo(conn, g.guest, photo_id)
        if row is None or (row["media_type"] or "image") != "video":
            _log_guest_denied(photo_id, "compat")
            return _not_found()
        sha = row["sha256"]
        ready = pix.compat_path(sha).exists()
        with photos._compat_lock:
            job = photos._compat_jobs.get(sha)
        if not ready and job is None:
            allowed, retry = _compat_trigger_allowed(g.guest["session_id"])
            if not allowed:
                resp = jsonify({"ready": False, "state": "throttled", "retry_after": retry})
                resp.status_code = 429
                resp.headers["Retry-After"] = str(retry)
                return resp
        src = photos._source_path(conn, cfg, photo_id)
        return photos._compat_status(sha, src, row["duration"])
    finally:
        conn.close()


@bp.route("/api/guest/photos/<int:photo_id>/video/compat")
@guest_required
def api_guest_photo_video_compat(photo_id):
    """H.264 변환본 재생 (Range 지원). 아직 없으면 404."""
    try:
        conn, _cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        row = _scoped_photo(conn, g.guest, photo_id)
        if row is None or (row["media_type"] or "image") != "video":
            _log_guest_denied(photo_id, "compat")
            return _not_found()
        path = pix.compat_path(row["sha256"])
        if not path.exists():
            return jsonify({"error": "변환본이 아직 없습니다."}), 404
        try:
            resp = send_file(path, mimetype="video/mp4", conditional=True)
        except OSError:
            return _not_found()
        resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        conn.close()


@bp.route("/api/guest/photos/<int:photo_id>/download")
@guest_required
def api_guest_photo_download(photo_id):
    """원본 다운로드 — allow_download=1 인 초대에만. 아니면 404 (비허용은 존재도 알리지 않음)."""
    guest = g.guest
    try:
        conn, cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return _not_found()
    try:
        if not guest["invite"]["allow_download"]:
            _log_guest_denied(photo_id, "download")
            return _not_found()
        row = _scoped_photo(conn, guest, photo_id)
        if row is None:
            _log_guest_denied(photo_id, "download")
            return _not_found()
        src = photos._source_path(conn, cfg, photo_id)
        if src is None:
            return jsonify({"error": "원본이 있는 매체가 연결되어 있지 않습니다"}), 404
        try:
            resp = send_file(src, mimetype=photos._download_mimetype(src, row), conditional=True,
                             as_attachment=True, download_name=src.name)
        except OSError:
            return _not_found()
        resp.headers["Content-Disposition"] = photos._download_content_disposition(src.name)
        resp.headers["Cache-Control"] = "no-store"
        _access_log_for_guest("download", photo_id=photo_id)
        return resp
    finally:
        conn.close()


# ---------------------------------------------------------------- 관리자 API (🔗 초대 링크)

def _admin_guard():
    """관리자 세션이어야 통과. 아니면 403 응답."""
    try:
        ok = bool(photos._auth["is_authenticated"]()) and bool(photos._auth["is_admin"]())
    except Exception:
        ok = False
    if not ok:
        return jsonify({"error": photos.ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403
    return None


def _json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_int(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _invite_status(inv, now):
    if inv["revoked_at"] is not None:
        return "revoked"
    if float(inv["expires_at"] or 0) <= now:
        return "expired"
    max_sessions = int(inv["max_sessions"] or 0)
    if max_sessions > 0 and int(inv["session_count"] or 0) >= max_sessions:
        return "exhausted"
    return "active"


def _open_photos_db():
    """사진 인덱스 DB 연결 (실패하면 None) — 초대 목록의 '지금 이 범위의 사진 N장'·앨범 이름 조회용."""
    try:
        conn, _cfg = photos._db()
        return conn
    except Exception:
        return None


def _invite_view(conn, inv, now=None, photo_conn=None):
    """초대 한 건의 관리자 화면용 요약. conn 은 guest DB, photo_conn 은 사진 인덱스 DB(없으면 photo_count=0)."""
    now = time.time() if now is None else now
    scope = parse_scope_json(inv["scope_json"]) or {}
    try:
        active_sessions = conn.execute(
            "SELECT COUNT(*) FROM guest_sessions WHERE invite_id = ? AND revoked_at IS NULL AND expires_at > ?",
            (inv["id"], now)).fetchone()[0]
    except sqlite3.Error:
        active_sessions = 0
    try:
        access_count = conn.execute("SELECT COUNT(*) FROM guest_access_log WHERE invite_id = ?",
                                    (inv["id"],)).fetchone()[0]
        last = conn.execute("SELECT ip FROM guest_access_log WHERE invite_id = ? AND action = 'redeem' "
                            "ORDER BY id DESC LIMIT 1", (inv["id"],)).fetchone()
        last_ip = last["ip"] if last else ""
    except sqlite3.Error:
        access_count, last_ip = 0, ""
    photo_count = 0
    if photo_conn is not None:
        try:
            photo_count = _count_photos(photo_conn, scope)
        except sqlite3.Error:
            photo_count = 0
    lock_until = float(inv["pin_locked_until"] or 0)
    scope_public = {k: v for k, v in scope.items() if k != "shas"}
    return {
        "id": inv["id"],
        "label": inv["label"],
        "scope_type": inv["scope_type"],
        "scope": scope_public,
        "scope_summary": _scope_summary(photo_conn, scope),
        "photo_count": photo_count,
        "pin_set": bool((inv["pin_hash"] or "").strip()),
        "pin_locked": lock_until > now,
        "pin_locked_until": lock_until if lock_until > now else None,
        "expires_at": float(inv["expires_at"] or 0),
        "expires_text": _kst_text(inv["expires_at"]),
        "created_at": inv["created_at"],
        "created_by": inv["created_by"],
        "allow_download": bool(inv["allow_download"]),
        "max_sessions": int(inv["max_sessions"] or 0),
        "session_count": int(inv["session_count"] or 0),
        "active_sessions": int(active_sessions or 0),
        "access_count": int(access_count or 0),
        "last_access_at": inv["last_access_at"],
        "last_access_text": _kst_text(inv["last_access_at"]),
        "last_ip": last_ip,
        "revoked_at": inv["revoked_at"],
        "revoked": inv["revoked_at"] is not None,
        "status": _invite_status(inv, now),
        "note": inv["note"] or "",
    }


def _invite_url(token):
    """초대 링크: <scheme>://<host>/i#<token>. 토큰은 # 뒤(프래그먼트)라 서버 로그에 남지 않습니다."""
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    scheme = "https" if (request.is_secure or proto == "https") else request.scheme
    host = request.host or "localhost"
    return f"{scheme}://{host}/i#{token}"


def _resolve_photo_scope(conn, scope):
    """photos 범위의 id 목록을 실제 사진(민감·숨김·살아 있는 파일 제외)의 sha256 으로 스냅샷합니다."""
    ids = scope.get("ids") or []
    if not ids:
        return scope
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT p.id, p.sha256 FROM photos p WHERE p.id IN ({marks}) AND {ALWAYS_VISIBLE_SQL}", ids).fetchall()
    if not rows:
        raise ValueError("선택한 사진을 찾을 수 없습니다 (민감·숨김·사라진 파일은 초대할 수 없습니다).")
    found_ids = [r["id"] for r in rows]
    scope = dict(scope)
    scope["ids"] = found_ids
    scope["shas"] = [r["sha256"] for r in rows]
    return scope


@bp.route("/api/admin/invites", methods=["GET"])
def api_admin_invites_list():
    denied = _admin_guard()
    if denied:
        return denied
    now = time.time()
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
    pconn = _open_photos_db()
    try:
        rows = conn.execute("SELECT * FROM guest_invites ORDER BY id DESC LIMIT 200").fetchall()
        return jsonify({"invites": [_invite_view(conn, row, now, photo_conn=pconn) for row in rows]})
    finally:
        if pconn is not None:
            pconn.close()
        conn.close()


@bp.route("/api/admin/invites", methods=["POST"])
def api_admin_invites_create():
    """초대 생성 → 응답에 초대 URL 을 **한 번만** 돌려줍니다 (원문 토큰은 저장하지 않음)."""
    denied = _admin_guard()
    if denied:
        return denied
    body = _json_body()
    if body is None:
        return jsonify({"error": "요청 형식이 올바르지 않습니다."}), 400

    label = " ".join(str(body.get("label") or "").split())[:MAX_LABEL_CHARS] or "사진 초대장"
    note = " ".join(str(body.get("note") or "").split())[:MAX_NOTE_CHARS]

    # PIN 필수 — 4~6자리 숫자
    pin_raw = body.get("pin")
    if pin_raw is None or (isinstance(pin_raw, str) and not pin_raw.strip()):
        return jsonify({"error": "PIN(4~6자리 숫자)은 필수입니다.", "code": "pin_required"}), 400
    if isinstance(pin_raw, bool):
        return jsonify({"error": "PIN은 4~6자리 숫자여야 합니다.", "code": "pin_invalid"}), 400
    pin = str(pin_raw).strip()
    if not _PIN_RE.match(pin):
        return jsonify({"error": "PIN은 4~6자리 숫자여야 합니다.", "code": "pin_invalid"}), 400

    try:
        scope = normalize_scope(body.get("scope"))
    except ScopeError as exc:
        return jsonify({"error": str(exc)}), 400

    days_raw = body.get("expires_days", INVITE_DEFAULT_DAYS)
    days = _as_int(INVITE_DEFAULT_DAYS if days_raw is None else days_raw, None)
    if days is None or not (INVITE_MIN_DAYS <= days <= INVITE_MAX_DAYS):
        return jsonify({"error": f"만료일은 {INVITE_MIN_DAYS}~{INVITE_MAX_DAYS}일 사이여야 합니다."}), 400
    ms_raw = body.get("max_sessions", 0)
    max_sessions = _as_int(0 if ms_raw is None else ms_raw, None)
    if max_sessions is None or not (0 <= max_sessions <= MAX_SESSIONS_LIMIT):
        return jsonify({"error": f"열람 기기 수는 0(무제한)~{MAX_SESSIONS_LIMIT} 이어야 합니다."}), 400
    allow_download = _as_bool(body.get("allow_download"), True)   # 기본값 ON

    try:
        conn, _cfg = photos._db()
    except Exception:
        conn = None
    if conn is None:
        return jsonify({"error": "사진 DB를 열지 못했습니다."}), 503
    try:
        if "album_id" in scope:
            try:
                exists = conn.execute("SELECT 1 FROM photo_albums WHERE id = ?", (scope["album_id"],)).fetchone()
            except sqlite3.Error:
                exists = None
            if not exists:
                return jsonify({"error": "고른 앨범을 찾을 수 없습니다."}), 400
        try:
            scope = _resolve_photo_scope(conn, scope)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        token = secrets.token_urlsafe(32)     # 256비트
        token_hash = _hash_token(token)
        now = time.time()
        expires_at = now + days * 86400
        scope_type = "+".join(scope.get("types") or ["all"])
        created_by = ""
        try:
            created_by = str(session.get("username") or "")
        except Exception:
            created_by = ""

        try:
            gconn = _connect()
        except sqlite3.Error:
            return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
        try:
            cur = gconn.execute(
                """INSERT INTO guest_invites (token_hash, label, scope_type, scope_json, pin_hash, expires_at,
                       max_sessions, session_count, allow_download, created_at, created_by, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)""",
                (token_hash, label, scope_type, json.dumps(scope, ensure_ascii=False),
                 generate_password_hash(pin), expires_at, max_sessions, 1 if allow_download else 0,
                 _kst_iso(now), created_by, note))
            invite_id = cur.lastrowid
            gconn.commit()
            inv = gconn.execute("SELECT * FROM guest_invites WHERE id = ?", (invite_id,)).fetchone()
            view = _invite_view(gconn, inv, now, photo_conn=conn)
            return jsonify({"success": True, "id": invite_id, "url": _invite_url(token),
                            "invite": view})
        finally:
            gconn.close()
    finally:
        conn.close()


def _load_invite_row(conn, invite_id):
    return conn.execute("SELECT * FROM guest_invites WHERE id = ?", (int(invite_id),)).fetchone()


@bp.route("/api/admin/invites/<int:invite_id>/revoke", methods=["POST"])
def api_admin_invites_revoke(invite_id):
    denied = _admin_guard()
    if denied:
        return denied
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
    try:
        inv = _load_invite_row(conn, invite_id)
        if inv is None:
            return _not_found()
        now = time.time()
        if inv["revoked_at"] is None:
            conn.execute("UPDATE guest_invites SET revoked_at = ? WHERE id = ?", (now, invite_id))
        conn.execute("UPDATE guest_sessions SET revoked_at = ? WHERE invite_id = ? AND revoked_at IS NULL",
                     (now, invite_id))
        conn.commit()
        inv = _load_invite_row(conn, invite_id)
        pconn = _open_photos_db()
        try:
            return jsonify({"success": True, "invite": _invite_view(conn, inv, now, photo_conn=pconn)})
        finally:
            if pconn is not None:
                pconn.close()
    finally:
        conn.close()


@bp.route("/api/admin/invites/<int:invite_id>", methods=["PATCH"])
def api_admin_invites_update(invite_id):
    """만료 연장(expires_days) · 원본 다운로드 허용(allow_download) · PIN 재설정(pin) · 제목(label) · 열람 기기 수(max_sessions)."""
    denied = _admin_guard()
    if denied:
        return denied
    body = _json_body()
    if body is None:
        return jsonify({"error": "요청 형식이 올바르지 않습니다."}), 400
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
    try:
        inv = _load_invite_row(conn, invite_id)
        if inv is None:
            return _not_found()
        now = time.time()
        updates, params = [], []

        if "expires_days" in body:
            if inv["revoked_at"] is not None:
                return jsonify({"error": "폐기된 초대는 연장할 수 없습니다.", "code": "invite_revoked"}), 409
            days = _as_int(body.get("expires_days"), None)
            if days is None or not (INVITE_MIN_DAYS <= days <= INVITE_MAX_DAYS):
                return jsonify({"error": f"연장 일수는 {INVITE_MIN_DAYS}~{INVITE_MAX_DAYS}일이어야 합니다."}), 400
            base = max(now, float(inv["expires_at"] or now))
            new_expires = min(base + days * 86400, now + INVITE_MAX_DAYS * 86400)
            updates.append("expires_at = ?")
            params.append(new_expires)
        if "allow_download" in body:
            updates.append("allow_download = ?")
            params.append(1 if _as_bool(body.get("allow_download"), True) else 0)
        if "pin" in body:
            pin_raw = body.get("pin")
            pin = "" if pin_raw is None or isinstance(pin_raw, bool) else str(pin_raw).strip()
            if not _PIN_RE.match(pin):
                return jsonify({"error": "PIN은 4~6자리 숫자여야 합니다.", "code": "pin_invalid"}), 400
            updates += ["pin_hash = ?", "pin_failed_count = 0", "pin_locked_until = NULL"]
            params.append(generate_password_hash(pin))
        if "label" in body:
            label = " ".join(str(body.get("label") or "").split())[:MAX_LABEL_CHARS] or inv["label"]
            updates.append("label = ?")
            params.append(label)
        if "max_sessions" in body:
            ms = _as_int(body.get("max_sessions"), None)
            if ms is None or not (0 <= ms <= MAX_SESSIONS_LIMIT):
                return jsonify({"error": f"열람 기기 수는 0(무제한)~{MAX_SESSIONS_LIMIT} 이어야 합니다."}), 400
            updates.append("max_sessions = ?")
            params.append(ms)
        if "note" in body:
            updates.append("note = ?")
            params.append(" ".join(str(body.get("note") or "").split())[:MAX_NOTE_CHARS])
        if not updates:
            return jsonify({"error": "바꿀 항목이 없습니다."}), 400
        params.append(invite_id)
        conn.execute(f"UPDATE guest_invites SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
        inv = _load_invite_row(conn, invite_id)
        pconn = _open_photos_db()
        try:
            return jsonify({"success": True, "invite": _invite_view(conn, inv, now, photo_conn=pconn)})
        finally:
            if pconn is not None:
                pconn.close()
    finally:
        conn.close()


@bp.route("/api/admin/invites/<int:invite_id>", methods=["DELETE"])
def api_admin_invites_delete(invite_id):
    """초대 기록 삭제. guest_access_log 는 남깁니다 (누가 언제 열었는지 기록 보존)."""
    denied = _admin_guard()
    if denied:
        return denied
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
    try:
        inv = _load_invite_row(conn, invite_id)
        if inv is None:
            return _not_found()
        conn.execute("DELETE FROM guest_sessions WHERE invite_id = ?", (invite_id,))
        conn.execute("DELETE FROM guest_invites WHERE id = ?", (invite_id,))
        conn.commit()
        return jsonify({"success": True, "id": invite_id})
    finally:
        conn.close()


@bp.route("/api/admin/invites/<int:invite_id>/logs", methods=["GET"])
def api_admin_invites_logs(invite_id):
    denied = _admin_guard()
    if denied:
        return denied
    try:
        conn = _connect()
    except sqlite3.Error:
        return jsonify({"error": "초대 DB를 열지 못했습니다."}), 503
    try:
        if _load_invite_row(conn, invite_id) is None:
            return _not_found()
        rows = conn.execute(
            "SELECT at, ip, path, photo_id, action FROM guest_access_log WHERE invite_id = ? "
            "ORDER BY id DESC LIMIT ?", (invite_id, LOG_VIEW_LIMIT)).fetchall()
        return jsonify({"logs": [{
            "at": r["at"], "at_text": _kst_text(r["at"]), "ip": r["ip"] or "",
            "path": r["path"] or "", "photo_id": r["photo_id"], "action": r["action"] or "",
        } for r in rows]})
    finally:
        conn.close()


# ---------------------------------------------------------------- 등록

def register_guest_routes(app):
    app.register_blueprint(bp)
