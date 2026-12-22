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

import hmac
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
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
