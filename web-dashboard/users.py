# -*- coding: utf-8 -*-
"""대시보드 사용자 계정 저장소 (SQLite).

보안 원칙
- 비밀번호는 절대 평문으로 저장·기록하지 않습니다. werkzeug.security 의
  generate_password_hash 로 만든 단방향(솔트 포함) 해시만 users.db 에 남습니다.
- DASHBOARD_ADMIN_PASSWORD 환경변수 관리자는 DB 에 저장하지 않고
  메모리에서만 hmac.compare_digest 로 대조합니다 (파일·로그·응답에 남지 않음).
- list_users()/get_user()/create_user()/update_user()/authenticate() 가 돌려주는
  딕셔너리에는 password_hash 가 절대 포함되지 않습니다.
"""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_USERS_DB_PATH = PROJECT_ROOT / 'credentials' / 'users.db'

ENV_ADMIN_DISPLAY_NAME = '환경변수 관리자'
USERNAME_RE = re.compile(r'^[a-z0-9._-]{2,32}$')
VALID_ROLES = ('admin', 'user')
MIN_PASSWORD_LENGTH = 6
MAX_DISPLAY_NAME_LENGTH = 64
# 사용자별 허용 사진 태그 — 비어 있으면 제한 없음(기존 동작), 관리자(role == 'admin')는 항상 전체 열람
MAX_ALLOWED_TAGS = 100
MAX_TAG_LENGTH = 64
# 로그인 실패 누적 잠금 (기본: 연속 5회 실패 → 15분 잠금). 환경변수로 조정합니다.
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 900
_UNSET = object()

# 🔑 1클릭 로그인(이 브라우저에 기억된 일반 계정) — 브라우저당 불투명 기기 토큰 1개, 30일.
#   · 쿠키에는 원본 토큰만, DB 에는 SHA-256 해시(token_hash)만 저장합니다.
#   · 한 브라우저에서 여러 일반 사용자가 번갈아 쓸 수 있게 (token_hash, user_id) 복합 키로 쌓습니다.
#   · 관리자(role == 'admin' · 환경변수 관리자)는 절대 발급·등록·노출하지 않습니다.
#   · 비밀번호가 바뀌면 password_fingerprint 가 어긋나 기존 토큰이 자동 무효화됩니다.
DEVICE_COOKIE_NAME = 'myagent_device'
DEVICE_TOKEN_TTL_DAYS = 30
DEVICE_TOKEN_TTL_SECONDS = DEVICE_TOKEN_TTL_DAYS * 24 * 60 * 60
MAX_DEVICE_USER_AGENT_LENGTH = 200
_DEVICE_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{20,128}$')

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT,
    allowed_tags TEXT NOT NULL DEFAULT '[]',
    failed_login_count INTEGER NOT NULL DEFAULT 0,
    locked_until REAL
)
"""

_DEVICE_TOKENS_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_login_tokens (
    token_hash TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    password_fingerprint TEXT NOT NULL,
    PRIMARY KEY (token_hash, user_id)
)
"""
_DEVICE_TOKENS_INDEX = (
    'CREATE INDEX IF NOT EXISTS idx_device_login_tokens_user ON device_login_tokens(user_id)'
)

# 📱 아이폰 앱 로그인 — 앱이 키체인에 두는 불투명 토큰. DB 에는 SHA-256 해시만 저장합니다.
#   · 이 토큰으로는 /api/phone/* 의 사진 보기·검색만 되고, 웹 대시보드 로그인이나 관리자 작업은 되지 않습니다.
#     그래서 1클릭 로그인과 달리 관리자 계정도 발급합니다 (민감 사진도 흐린 그림으로만 받습니다).
#   · 30일 동안 쓰지 않거나 비밀번호·활성 상태가 바뀌면 무효가 됩니다.
APP_SESSION_HEADER = 'X-App-Session'
APP_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
APP_SESSION_TOUCH_SECONDS = 24 * 60 * 60   # 만료 연장은 하루에 한 번만 기록

_APP_SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS phone_app_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER,
    username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    password_mac TEXT NOT NULL
)
"""

_db_lock = threading.Lock()


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name, '') or '').strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(1, value)


def max_failed_logins() -> int:
    """연속 로그인 실패 잠금 임계값 (기본 5회 · DASHBOARD_MAX_FAILED_LOGINS)."""
    return _int_env('DASHBOARD_MAX_FAILED_LOGINS', MAX_FAILED_LOGINS)


def lockout_seconds() -> int:
    """계정 잠금 시간(초) (기본 900초 · DASHBOARD_LOCKOUT_SECONDS)."""
    return _int_env('DASHBOARD_LOCKOUT_SECONDS', LOCKOUT_SECONDS)


def _kst_text(epoch):
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone(timedelta(hours=9))).strftime('%Y-%m-%d %H:%M')
    except (OverflowError, OSError, ValueError):
        return None


def resolve_db_path(db_path=None) -> Path:
    """테스트·운영에서 고를 수 있는 users.db 경로. USERS_DB_PATH 환경변수가 우선입니다."""
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv('USERS_DB_PATH', '').strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_USERS_DB_PATH


def _now_iso() -> str:
    return datetime.now().isoformat(timespec='seconds')


def _env_admin_username() -> str:
    raw = (os.getenv('DASHBOARD_ADMIN_USERNAME') or 'admin').strip().lower()
    return raw or 'admin'


def _env_admin_password() -> str:
    return os.getenv('DASHBOARD_ADMIN_PASSWORD', '') or ''


def env_admin_configured() -> bool:
    """환경변수 관리자 비밀번호가 설정되어 있는지 (값 자체는 절대 밖으로 내지 않음)."""
    return bool(_env_admin_password())


def env_admin_username() -> str:
    return _env_admin_username()


def _chmod_0600(path: Path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _connect(db_path: Path, create: bool = True):
    """users.db 연결. create=False 이고 파일이 없으면 None (인증만 할 때 파일을 새로 만들지 않음)."""
    path = Path(db_path)
    if not create and not path.exists():
        return None
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(_SCHEMA)
            # 기존 users.db 자동 마이그레이션: allowed_tags 컬럼이 없으면 추가합니다 (기본 '[]' = 제한 없음)
            cols = {r[1] for r in conn.execute('PRAGMA table_info(users)')}
            if 'allowed_tags' not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN allowed_tags TEXT NOT NULL DEFAULT '[]'")
            # 로그인 실패 누적 잠금 컬럼 자동 마이그레이션 (기본 0회 · 잠금 없음)
            if 'failed_login_count' not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN failed_login_count INTEGER NOT NULL DEFAULT 0")
            if 'locked_until' not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN locked_until REAL")
            # 1클릭 로그인 기기 토큰 표 (기존 users.db 에는 자동 생성)
            conn.execute(_DEVICE_TOKENS_SCHEMA)
            conn.execute(_DEVICE_TOKENS_INDEX)
            conn.execute(_APP_SESSIONS_SCHEMA)
            conn.commit()
        except sqlite3.Error:
            conn.close()
            raise
        if not existed:
            chmod_needed = True
        else:
            chmod_needed = False
        if chmod_needed:
            _chmod_0600(path)
        return conn
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_users_db(db_path=None) -> Path:
    """users.db 와 users 테이블을 만듭니다 (이미 있으면 그대로)."""
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        conn.close()
    return path


def _normalize_username(username) -> str:
    value = str(username or '').strip().lower()
    if not USERNAME_RE.match(value):
        raise ValueError('아이디는 영문 소문자·숫자·._- 로 2~32자여야 합니다.')
    return value


def _normalize_display_name(display_name) -> str:
    value = str(display_name or '').strip()
    if len(value) > MAX_DISPLAY_NAME_LENGTH:
        raise ValueError(f'표시 이름은 {MAX_DISPLAY_NAME_LENGTH}자 이하여야 합니다.')
    return value


def _validate_role(role) -> str:
    value = str(role or 'user').strip().lower()
    if value not in VALID_ROLES:
        raise ValueError('역할은 admin 또는 user 여야 합니다.')
    return value


def _validate_password(password) -> str:
    value = password if isinstance(password, str) else ''
    if len(value) < MIN_PASSWORD_LENGTH:
        raise ValueError(f'비밀번호는 {MIN_PASSWORD_LENGTH}자 이상이어야 합니다.')
    return value


def normalize_allowed_tags(raw) -> list:
    """허용 사진 태그 정규화 — 트림, 빈 값·중복 제거(대소문자 무시), 순서 유지.
    리스트나 쉼표로 구분된 문자열을 받습니다. None/빈 값은 [] (제한 없음)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = raw.split(',')
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ValueError('허용 사진 태그는 태그 목록이나 쉼표로 구분된 문자열이어야 합니다.')
    out = []
    seen = set()
    for item in items:
        if item is None:
            continue
        value = str(item).replace('\x00', '').strip()
        if not value:
            continue
        if len(value) > MAX_TAG_LENGTH:
            raise ValueError(f'태그는 {MAX_TAG_LENGTH}자 이하여야 합니다: {value[:20]}…')
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
        if len(out) > MAX_ALLOWED_TAGS:
            raise ValueError(f'허용 태그는 {MAX_ALLOWED_TAGS}개까지 설정할 수 있습니다.')
    return out


def _parse_allowed_tags(raw) -> list:
    """DB 의 allowed_tags(JSON 문자열) → 리스트. 잘못된 값은 빈 목록으로 봅니다."""
    if raw is None or raw == '':
        return []
    if isinstance(raw, (list, tuple)):
        return normalize_allowed_tags(raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    try:
        return normalize_allowed_tags(parsed)
    except ValueError:
        return []


def _dump_allowed_tags(raw) -> str:
    return json.dumps(normalize_allowed_tags(raw), ensure_ascii=False)


def _as_float(value):
    if value is None or value == '':
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _public_user(row) -> dict:
    """DB row → 안전한 딕셔너리 (password_hash 없음)."""
    keys = row.keys() if hasattr(row, 'keys') else []
    failed_count = int(row['failed_login_count'] or 0) if 'failed_login_count' in keys else 0
    locked_until = _as_float(row['locked_until']) if 'locked_until' in keys else None
    now = time.time()
    locked = bool(locked_until is not None and locked_until > now)
    return {
        'id': row['id'],
        'username': row['username'],
        'display_name': row['display_name'] or '',
        'role': row['role'] or 'user',
        'is_active': bool(row['is_active']),
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
        'last_login_at': row['last_login_at'],
        'allowed_tags': _parse_allowed_tags(row['allowed_tags']) if 'allowed_tags' in keys else [],
        'failed_login_count': failed_count,
        'locked_until': locked_until,
        'locked_until_iso': _kst_text(locked_until) if locked else None,
        'is_locked': locked,
        'lock_remaining_seconds': max(1, int(math.ceil(locked_until - now))) if locked else 0,
        'source': 'db',
    }


def list_users(db_path=None) -> list:
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            rows = conn.execute(
                'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at, allowed_tags, '
                'failed_login_count, locked_until '
                'FROM users ORDER BY id ASC'
            ).fetchall()
        finally:
            conn.close()
    return [_public_user(row) for row in rows]


def get_user(user_id, db_path=None):
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = conn.execute(
                'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at, allowed_tags, '
                'failed_login_count, locked_until '
                'FROM users WHERE id = ?', (int(user_id),)
            ).fetchone()
        finally:
            conn.close()
    return _public_user(row) if row else None


def _get_user_row(conn, user_id):
    return conn.execute(
        'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at, allowed_tags, '
        'failed_login_count, locked_until '
        'FROM users WHERE id = ?', (int(user_id),)
    ).fetchone()


def get_allowed_tags(user_id, db_path=None) -> list:
    """지금 DB에 저장된 사용자(비관리자 포함)의 허용 사진 태그를 매번 새로 읽습니다.
    관리자·없는 계정·미설정은 [] (제한 없음). 로그인 세션에 캐시하지 않아 변경이 다음 요청에 바로 반영됩니다."""
    if user_id is None:
        return []
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = conn.execute('SELECT allowed_tags FROM users WHERE id = ?', (int(user_id),)).fetchone()
        finally:
            conn.close()
    if row is None:
        return []
    return _parse_allowed_tags(row['allowed_tags'])


def has_active_admin(db_path=None) -> bool:
    """DB 에 활성화된 관리자 계정이 하나라도 있는지 (파일이 없으면 False)."""
    path = resolve_db_path(db_path)
    if not path.exists():
        return False
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return False
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND is_active = 1"
                ).fetchone()
            finally:
                conn.close()
        return bool(row and int(row['n']) > 0)
    except sqlite3.Error:
        return False


def _active_admin_count(conn, exclude_id=None) -> int:
    if exclude_id is None:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND is_active = 1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?",
            (int(exclude_id),)
        ).fetchone()
    return int(row['n']) if row else 0


def create_user(username, password, display_name='', role='user', db_path=None, allowed_tags=None) -> dict:
    username = _normalize_username(username)
    password = _validate_password(password)
    display_name = _normalize_display_name(display_name)
    role = _validate_role(role)
    allowed_json = _dump_allowed_tags(allowed_tags)
    now = _now_iso()
    password_hash = generate_password_hash(password)
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            existing = conn.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchone()
            if existing:
                raise ValueError('이미 사용 중인 아이디입니다.')
            cur = conn.execute(
                'INSERT INTO users (username, display_name, password_hash, role, is_active, created_at, updated_at, allowed_tags) '
                'VALUES (?, ?, ?, ?, 1, ?, ?, ?)',
                (username, display_name, password_hash, role, now, now, allowed_json)
            )
            conn.commit()
            row = _get_user_row(conn, cur.lastrowid)
        finally:
            conn.close()
    return _public_user(row)


def update_user(user_id, display_name=None, role=None, is_active=None, password=None, db_path=None,
                allowed_tags=_UNSET) -> dict:
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = _get_user_row(conn, user_id)
            if not row:
                return None
            new_display_name = row['display_name'] if display_name is None else _normalize_display_name(display_name)
            new_role = row['role'] if role is None else _validate_role(role)
            new_active = int(bool(row['is_active'])) if is_active is None else (1 if is_active else 0)
            new_allowed_json = None
            if allowed_tags is not _UNSET:
                new_allowed_json = _dump_allowed_tags(allowed_tags)
            new_password_hash = None
            if password is not None and password != '':
                new_password_hash = generate_password_hash(_validate_password(password))
            # 마지막 활성 관리자를 내리거나 비활성화하는 것은 환경변수 관리자가 없으면 막습니다
            if row['role'] == 'admin' and int(row['is_active'] or 0) == 1 and (new_role != 'admin' or new_active == 0):
                if _active_admin_count(conn, exclude_id=row['id']) == 0 and not env_admin_configured():
                    raise ValueError('마지막 관리자 계정은 일반 계정으로 바꾸거나 비활성화할 수 없습니다.')
            now = _now_iso()
            updates = ['display_name = ?', 'role = ?', 'is_active = ?', 'updated_at = ?']
            values = [new_display_name, new_role, new_active, now]
            if new_password_hash is not None:
                updates.append('password_hash = ?')
                values.append(new_password_hash)
                # 비밀번호가 바뀌면 기존 기기 토큰은 즉시 무효 (지문 불일치 + 행 정리)
                conn.execute('DELETE FROM device_login_tokens WHERE user_id = ?', (int(user_id),))
            if new_allowed_json is not None:
                updates.append('allowed_tags = ?')
                values.append(new_allowed_json)
            conn.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", values + [int(user_id)])
            conn.commit()
            row = _get_user_row(conn, user_id)
        finally:
            conn.close()
    return _public_user(row)


def delete_user(user_id, acting_username=None, db_path=None) -> bool:
    path = resolve_db_path(db_path)
    acting = str(acting_username or '').strip().lower()
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = _get_user_row(conn, user_id)
            if not row:
                return False
            if acting and row['username'] == acting:
                raise ValueError('현재 로그인한 계정은 삭제할 수 없습니다.')
            if row['role'] == 'admin' and int(row['is_active'] or 0) == 1:
                if _active_admin_count(conn, exclude_id=row['id']) == 0 and not env_admin_configured():
                    raise ValueError('마지막 관리자 계정은 삭제할 수 없습니다.')
            conn.execute('DELETE FROM users WHERE id = ?', (int(user_id),))
            conn.execute('DELETE FROM device_login_tokens WHERE user_id = ?', (int(user_id),))
            conn.commit()
        finally:
            conn.close()
    return True


def _locked_result(username, locked_until, now):
    return {
        'status': 'locked',
        'username': username,
        'locked_until': locked_until,
        'remaining_seconds': max(1, int(math.ceil(locked_until - now))),
    }


def _user_dict_from_row(row):
    return {
        'id': row['id'],
        'username': row['username'],
        'display_name': row['display_name'] or '',
        'role': row['role'] or 'user',
        'source': 'db',
    }


def _record_login_failure(path, user_id, now):
    """비밀번호 불일치 실패 1회를 기록하고, 임계값에 닿으면 계정을 잠급니다.
    반환: (연속 실패 횟수, 새 잠금 해제 시각 epoch 또는 None)"""
    threshold = max_failed_logins()
    lock_for = lockout_seconds()
    with _db_lock:
        conn = _connect(path, create=False)
        if conn is None:
            return 0, None
        try:
            row = conn.execute('SELECT failed_login_count FROM users WHERE id = ?', (int(user_id),)).fetchone()
            current = int(row['failed_login_count'] or 0) if row else 0
            count = current + 1
            locked_until = None
            if count >= threshold:
                locked_until = now + lock_for
                conn.execute('UPDATE users SET failed_login_count = ?, locked_until = ? WHERE id = ?',
                             (count, locked_until, int(user_id)))
            else:
                conn.execute('UPDATE users SET failed_login_count = ?, locked_until = NULL WHERE id = ?',
                             (count, int(user_id)))
            conn.commit()
            return count, locked_until
        except sqlite3.Error:
            return 0, None
        finally:
            conn.close()


def lock_state(username, db_path=None):
    """계정 잠금 상태 (DB 계정만 — 환경변수 관리자는 대상 아님 → None)."""
    username = str(username or '').strip().lower()
    if not username:
        return None
    path = resolve_db_path(db_path)
    if not path.exists():
        return None
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return None
            try:
                row = conn.execute(
                    'SELECT username, failed_login_count, locked_until FROM users WHERE username = ?', (username,)
                ).fetchone()
            finally:
                conn.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    now = time.time()
    locked_until = _as_float(row['locked_until'])
    if locked_until is not None and locked_until > now:
        return _locked_result(username, locked_until, now)
    return {'status': 'unlocked', 'username': username, 'locked_until': None, 'remaining_seconds': 0}


def unlock_user(user_id, db_path=None):
    """관리자 수동 잠금 해제 — 연속 실패 횟수와 잠금 시각을 초기화합니다. 계정이 없으면 None."""
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = _get_user_row(conn, user_id)
            if not row:
                return None
            conn.execute('UPDATE users SET failed_login_count = 0, locked_until = NULL WHERE id = ?', (int(user_id),))
            conn.commit()
            row = _get_user_row(conn, user_id)
        finally:
            conn.close()
    return _public_user(row)


def authenticate_ex(username, password, db_path=None):
    """아이디·비밀번호 확인 + 실패 횟수·계정 잠금 처리 (자세한 결과).

    반환:
      {'status': 'ok', 'user': {...}}            — 성공 (연속 실패 횟수·잠금 초기화)
      {'status': 'invalid'}                      — 없는 아이디·비활성·비밀번호 불일치
          + 이번 시도로 잠금이 시작됐으면 'locked_now': True, 'locked_until', 'remaining_seconds',
            'failed_count', 'username', 'account_id'
      {'status': 'locked', 'username', 'locked_until', 'remaining_seconds'}
          — 잠금 중 (비밀번호가 맞아도 거절)

    환경변수 관리자(DASHBOARD_ADMIN_USERNAME/PASSWORD)는 users.db 에 저장하지 않고 메모리에서만
    대조합니다 (계정 잠금 대상이 아닙니다). 비밀번호는 어디에도 기록하지 않습니다.
    """
    username = str(username or '').strip().lower()
    password = password if isinstance(password, str) else ''
    if not username or not password:
        return {'status': 'invalid'}

    path = resolve_db_path(db_path)
    now = time.time()
    row = None
    # 1) DB 계정
    if path.exists():
        try:
            with _db_lock:
                conn = _connect(path, create=False)
                if conn is not None:
                    try:
                        row = conn.execute(
                            'SELECT id, username, display_name, password_hash, role, is_active, created_at, '
                            'updated_at, last_login_at, failed_login_count, locked_until '
                            'FROM users WHERE username = ?', (username,)
                        ).fetchone()
                    finally:
                        conn.close()
        except sqlite3.Error:
            row = None
    db_failure = None
    if row is not None:
        locked_until = _as_float(row['locked_until'])
        if locked_until is not None and locked_until > now:
            return _locked_result(username, locked_until, now)   # 잠금 중에는 비밀번호가 맞아도 거절
        if int(row['is_active'] or 0) == 1 and check_password_hash(row['password_hash'], password):
            now_iso = _now_iso()
            try:
                with _db_lock:
                    conn = _connect(path, create=False)
                    if conn is not None:
                        try:
                            conn.execute(
                                'UPDATE users SET last_login_at = ?, failed_login_count = 0, locked_until = NULL '
                                'WHERE id = ?', (now_iso, row['id']))
                            conn.commit()
                        finally:
                            conn.close()
            except sqlite3.Error:
                pass
            return {'status': 'ok', 'user': _user_dict_from_row(row)}
        # 실패: 연속 실패 횟수 +1 (임계값에 닿으면 이번 시도로 잠금 시작)
        db_failure = {'status': 'invalid'}
        count, new_locked_until = _record_login_failure(path, row['id'], now)
        if new_locked_until is not None:
            db_failure.update({
                'locked_now': True,
                'username': row['username'],
                'account_id': row['id'],
                'failed_count': count,
                'locked_until': new_locked_until,
                'remaining_seconds': max(1, int(math.ceil(new_locked_until - now))),
            })
        # DB 에 같은 아이디가 있으면(비밀번호 불일치·비활성) 환경변수 관리자 아이디와 같을 때만
        # 아래 메모리 대조로 이어 갑니다.
        if username != _env_admin_username():
            return db_failure

    # 2) 환경변수 관리자 (메모리에서만 비교 · DB·파일·로그에 저장하지 않음)
    env_password = _env_admin_password()
    if (env_password and username == _env_admin_username()
            and hmac.compare_digest(password.encode('utf-8'), env_password.encode('utf-8'))):
        return {'status': 'ok', 'user': {
            'id': None,
            'username': username,
            'display_name': ENV_ADMIN_DISPLAY_NAME,
            'role': 'admin',
            'source': 'env',
        }}
    return db_failure or {'status': 'invalid'}


def authenticate(username, password, db_path=None):
    """아이디·비밀번호 확인. 성공하면 안전한 사용자 딕셔너리, 실패하면 None.

    DB 계정(활성)을 먼저 확인한 뒤, 환경변수 관리자(DASHBOARD_ADMIN_USERNAME/PASSWORD)를
    메모리에서만 대조합니다. 환경변수 관리자는 users.db 에 저장하지 않습니다.
    실패 횟수 누적·잠금 처리까지 포함하며, 자세한 상태가 필요하면 authenticate_ex() 를 씁니다.
    """
    result = authenticate_ex(username, password, db_path=db_path)
    if result.get('status') == 'ok':
        return result['user']
    return None


# ── 🔑 1클릭 로그인 기기 토큰 ──────────────────────────────────────────

def new_device_token() -> str:
    """브라우저에 심을 불투명 랜덤 기기 토큰 (256비트, URL-safe)."""
    return secrets.token_urlsafe(32)


def valid_device_token_format(token) -> bool:
    return isinstance(token, str) and bool(_DEVICE_TOKEN_RE.match(token.strip()))


def hash_device_token(token) -> str:
    """DB 에 저장하는 기기 토큰 지문 — 원본 토큰은 절대 저장하지 않습니다."""
    return hashlib.sha256(str(token).strip().encode('utf-8')).hexdigest()


def _password_fingerprint(password_hash) -> str:
    """비밀번호 해시의 지문(버전) — 비밀번호가 바뀌면 해시(솔트 포함)가 바뀌어 어긋납니다."""
    return hashlib.sha256(('myagent-pw:' + str(password_hash or '')).encode('utf-8')).hexdigest()


def _is_env_admin_username(username) -> bool:
    return bool(env_admin_configured()) and str(username or '').strip().lower() == _env_admin_username()


def _valid_device_rows(conn, token_hash, now):
    """이 기기 토큰에 유효하게 연결된 일반 계정 행 — 만료·비활성·삭제·잠금·비번 변경·관리자는 뺍니다."""
    rows = conn.execute(
        'SELECT t.expires_at, t.last_used_at, t.password_fingerprint, t.user_id AS uid, '
        'u.username, u.display_name, u.role, u.is_active, u.password_hash, u.locked_until '
        'FROM device_login_tokens t JOIN users u ON u.id = t.user_id '
        'WHERE t.token_hash = ? AND t.expires_at > ? '
        'ORDER BY t.last_used_at DESC, t.user_id ASC', (token_hash, now)
    ).fetchall()
    out = []
    for row in rows:
        if (row['role'] or 'user') == 'admin':
            continue
        if _is_env_admin_username(row['username']):
            continue
        if int(row['is_active'] or 0) != 1:
            continue
        locked_until = _as_float(row['locked_until'])
        if locked_until is not None and locked_until > now:
            continue
        if not hmac.compare_digest(str(row['password_fingerprint']), _password_fingerprint(row['password_hash'])):
            continue
        out.append(row)
    return out


def register_device_login(token, user_id, user_agent='', db_path=None, now=None) -> bool:
    """비밀번호 로그인에 성공한 일반 사용자를 이 브라우저의 기기 토큰에 등록(upsert).

    같은 (token_hash, user_id) 가 있으면 만료 30일·last_used_at·비밀번호 지문을 갱신합니다.
    관리자(role == 'admin' · 환경변수 관리자) · 비활성 계정은 절대 등록하지 않습니다 → False.
    """
    if not valid_device_token_format(token) or user_id is None:
        return False
    now = time.time() if now is None else float(now)
    token_hash = hash_device_token(token)
    user_agent_text = str(user_agent or '')[:MAX_DEVICE_USER_AGENT_LENGTH]
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            row = conn.execute(
                'SELECT id, username, password_hash, role, is_active FROM users WHERE id = ?', (int(user_id),)
            ).fetchone()
            if row is None or (row['role'] or 'user') == 'admin':
                return False
            if _is_env_admin_username(row['username']) or int(row['is_active'] or 0) != 1:
                return False
            now_iso = _now_iso()
            expires_at = now + DEVICE_TOKEN_TTL_SECONDS
            conn.execute('DELETE FROM device_login_tokens WHERE expires_at <= ?', (now,))
            conn.execute(
                'INSERT INTO device_login_tokens '
                '(token_hash, user_id, created_at, last_used_at, expires_at, user_agent, password_fingerprint) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(token_hash, user_id) DO UPDATE SET '
                'last_used_at = excluded.last_used_at, expires_at = excluded.expires_at, '
                'user_agent = excluded.user_agent, password_fingerprint = excluded.password_fingerprint',
                (token_hash, int(row['id']), now_iso, now_iso, expires_at, user_agent_text,
                 _password_fingerprint(row['password_hash']))
            )
            conn.commit()
        finally:
            conn.close()
    return True


def list_device_accounts(token, db_path=None, now=None) -> list:
    """이 브라우저의 기기 토큰으로 1클릭 로그인할 수 있는 일반 계정 목록.
    돌려주는 항목은 username · display_name 만 (해시·비밀번호·관리자 없음)."""
    if not valid_device_token_format(token):
        return []
    now = time.time() if now is None else float(now)
    path = resolve_db_path(db_path)
    if not path.exists():
        return []
    token_hash = hash_device_token(token)
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return []
            try:
                rows = _valid_device_rows(conn, token_hash, now)
            finally:
                conn.close()
    except sqlite3.Error:
        return []
    return [{'username': row['username'], 'display_name': row['display_name'] or ''} for row in rows]


def verify_device_login(token, username=None, user_id=None, db_path=None, now=None) -> dict:
    """기기 토큰으로 1클릭 로그인할 계정 확인.

    반환:
      {'status': 'ok', 'user': {...}}   — 유효 (만료 전 · 활성 · 일반 계정 · 잠금 아님 · 비밀번호 지문 일치)
      {'status': 'admin'}               — 관리자(role == 'admin' · 환경변수 관리자) → 절대 거부
      {'status': 'locked', ...}         — 로그인 실패 누적으로 잠긴 계정
      {'status': 'invalid'}             — 토큰 없음·만료·삭제·비활성·비밀번호 변경 등
    """
    now = time.time() if now is None else float(now)
    uname = str(username or '').strip().lower()
    uid = None
    if user_id not in (None, ''):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return {'status': 'invalid'}
    if not uname and uid is None:
        return {'status': 'invalid'}
    if uname and _is_env_admin_username(uname):
        return {'status': 'admin'}
    if not valid_device_token_format(token):
        return {'status': 'invalid'}
    path = resolve_db_path(db_path)
    if not path.exists():
        return {'status': 'invalid'}
    token_hash = hash_device_token(token)
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return {'status': 'invalid'}
            try:
                select_cols = ('id, username, display_name, password_hash, role, is_active, locked_until '
                               'FROM users WHERE ')
                if uname:
                    row = conn.execute('SELECT ' + select_cols + 'username = ?', (uname,)).fetchone()
                else:
                    row = conn.execute('SELECT ' + select_cols + 'id = ?', (uid,)).fetchone()
                if row is None:
                    return {'status': 'invalid'}
                if (row['role'] or 'user') == 'admin' or _is_env_admin_username(row['username']):
                    return {'status': 'admin'}
                if int(row['is_active'] or 0) != 1:
                    return {'status': 'invalid'}
                locked_until = _as_float(row['locked_until'])
                if locked_until is not None and locked_until > now:
                    return {
                        'status': 'locked',
                        'username': row['username'],
                        'locked_until': locked_until,
                        'remaining_seconds': max(1, int(math.ceil(locked_until - now))),
                    }
                record = conn.execute(
                    'SELECT expires_at, password_fingerprint FROM device_login_tokens '
                    'WHERE token_hash = ? AND user_id = ?', (token_hash, int(row['id']))
                ).fetchone()
                if record is None or float(record['expires_at'] or 0) <= now:
                    return {'status': 'invalid'}
                if not hmac.compare_digest(str(record['password_fingerprint']),
                                           _password_fingerprint(row['password_hash'])):
                    return {'status': 'invalid'}
                user = {
                    'id': row['id'],
                    'username': row['username'],
                    'display_name': row['display_name'] or '',
                    'role': 'user',
                    'source': 'db',
                }
                return {'status': 'ok', 'user': user}
            finally:
                conn.close()
    except sqlite3.Error:
        return {'status': 'invalid'}


def touch_device_login(token, user_id, db_path=None, now=None) -> bool:
    """1클릭 로그인 성공 시 last_used_at 갱신 + 만료 30일 연장."""
    if not valid_device_token_format(token) or user_id is None:
        return False
    now = time.time() if now is None else float(now)
    path = resolve_db_path(db_path)
    if not path.exists():
        return False
    token_hash = hash_device_token(token)
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return False
            try:
                cur = conn.execute(
                    'UPDATE device_login_tokens SET last_used_at = ?, expires_at = ? '
                    'WHERE token_hash = ? AND user_id = ?',
                    (_now_iso(), now + DEVICE_TOKEN_TTL_SECONDS, token_hash, int(user_id))
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
    except sqlite3.Error:
        return False


def forget_device_account(token, username=None, user_id=None, db_path=None, now=None) -> int:
    """이 브라우저에서 한 계정만 잊기 — 그 (token_hash, user_id) 레코드만 삭제합니다.
    남은 유효 계정 수를 돌려줍니다 (0이면 남은 행도 정리 — 호출부가 쿠키를 지웁니다)."""
    if not valid_device_token_format(token):
        return 0
    now = time.time() if now is None else float(now)
    uname = str(username or '').strip().lower()
    uid = None
    if user_id not in (None, ''):
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return 0
    if not uname and uid is None:
        return 0
    path = resolve_db_path(db_path)
    if not path.exists():
        return 0
    token_hash = hash_device_token(token)
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return 0
            try:
                if uid is None:
                    row = conn.execute('SELECT id FROM users WHERE username = ?', (uname,)).fetchone()
                    if row is not None:
                        uid = int(row['id'])
                    else:
                        # 이미 사라진 계정 — 같은 아이디로 남은 토큰 행이 있으면 정리
                        conn.execute(
                            'DELETE FROM device_login_tokens WHERE token_hash = ? AND user_id IN '
                            '(SELECT id FROM users WHERE username = ?)', (token_hash, uname)
                        )
                        conn.commit()
                        uid = None
                if uid is not None:
                    conn.execute(
                        'DELETE FROM device_login_tokens WHERE token_hash = ? AND user_id = ?',
                        (token_hash, int(uid))
                    )
                    conn.commit()
                remaining = len(_valid_device_rows(conn, token_hash, now))
                if remaining == 0:
                    conn.execute('DELETE FROM device_login_tokens WHERE token_hash = ?', (token_hash,))
                    conn.commit()
                return remaining
            finally:
                conn.close()
    except sqlite3.Error:
        return 0


# ── 📱 아이폰 앱 로그인 세션 ──────────────────────────────────────────

def _app_password_mac(token, secret) -> str:
    """비밀번호가 바뀌었는지 보는 값. DB 에 없는 원본 토큰을 키로 써서, DB 만으로는 비밀번호를 추측해 볼 수 없습니다."""
    return hmac.new(str(token).encode('utf-8'), str(secret or '').encode('utf-8'), hashlib.sha256).hexdigest()


def create_app_session(user, db_path=None, now=None) -> str:
    """비밀번호 로그인에 성공한 사용자(authenticate_ex 의 user)의 앱 세션을 만들고 원본 토큰을 돌려줍니다."""
    now = time.time() if now is None else float(now)
    token = new_device_token()
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            user_id = user.get('id')
            if user_id is None:
                secret = _env_admin_password()
            else:
                secret = conn.execute('SELECT password_hash FROM users WHERE id = ?', (int(user_id),)).fetchone()[0]
            conn.execute('DELETE FROM phone_app_sessions WHERE expires_at <= ?', (now,))
            conn.execute(
                'INSERT INTO phone_app_sessions (token_hash, user_id, username, created_at, expires_at, password_mac) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (hash_device_token(token), user_id, user['username'], _now_iso(), now + APP_SESSION_TTL_SECONDS,
                 _app_password_mac(token, secret)))
            conn.commit()
        finally:
            conn.close()
    return token


def verify_app_session(token, db_path=None, now=None):
    """앱 세션 토큰의 사용자 {'id', 'username', 'display_name', 'role'}. 만료·삭제·비활성·비밀번호 변경이면 None.
    역할은 저장해 두지 않고 매번 users 에서 읽습니다 (관리자에서 내려가면 바로 반영)."""
    if not valid_device_token_format(token):
        return None
    now = time.time() if now is None else float(now)
    path = resolve_db_path(db_path)
    try:
        with _db_lock:
            conn = _connect(path, create=False)
            if conn is None:
                return None
            try:
                token_hash = hash_device_token(token)
                row = conn.execute('SELECT * FROM phone_app_sessions WHERE token_hash = ? AND expires_at > ?',
                                   (token_hash, now)).fetchone()
                if row is None:
                    return None
                if row['user_id'] is None:
                    secret = _env_admin_password()
                    if not secret or row['username'] != _env_admin_username():
                        return None
                    user = {'id': None, 'username': row['username'],
                            'display_name': ENV_ADMIN_DISPLAY_NAME, 'role': 'admin'}
                else:
                    found = conn.execute('SELECT id, username, display_name, password_hash, role, is_active '
                                         'FROM users WHERE id = ?', (row['user_id'],)).fetchone()
                    if found is None or int(found['is_active'] or 0) != 1:
                        return None
                    secret = found['password_hash']
                    user = {'id': found['id'], 'username': found['username'],
                            'display_name': found['display_name'] or '', 'role': found['role'] or 'user'}
                if not hmac.compare_digest(row['password_mac'], _app_password_mac(token, secret)):
                    return None
                if row['expires_at'] < now + APP_SESSION_TTL_SECONDS - APP_SESSION_TOUCH_SECONDS:
                    conn.execute('UPDATE phone_app_sessions SET expires_at = ? WHERE token_hash = ?',
                                 (now + APP_SESSION_TTL_SECONDS, token_hash))
                    conn.commit()
                return user
            finally:
                conn.close()
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc):   # 아직 아무도 앱으로 로그인하지 않은 users.db
            return None
        raise   # DB 가 잠깐 바쁜 것을 로그아웃으로 알리지 않습니다


def revoke_app_session(token, db_path=None) -> None:
    """앱 로그아웃 — 이 토큰만 지웁니다."""
    if not valid_device_token_format(token):
        return
    with _db_lock:
        conn = _connect(resolve_db_path(db_path), create=True)
        try:
            conn.execute('DELETE FROM phone_app_sessions WHERE token_hash = ?', (hash_device_token(token),))
            conn.commit()
        finally:
            conn.close()
