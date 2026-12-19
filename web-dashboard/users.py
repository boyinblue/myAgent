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
import os
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_USERS_DB_PATH = PROJECT_ROOT / 'credentials' / 'users.db'

ENV_ADMIN_DISPLAY_NAME = '환경변수 관리자'
USERNAME_RE = re.compile(r'^[a-z0-9._-]{2,32}$')
VALID_ROLES = ('admin', 'user')
MIN_PASSWORD_LENGTH = 6
MAX_DISPLAY_NAME_LENGTH = 64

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
    last_login_at TEXT
)
"""

_db_lock = threading.Lock()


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


def _public_user(row) -> dict:
    """DB row → 안전한 딕셔너리 (password_hash 없음)."""
    return {
        'id': row['id'],
        'username': row['username'],
        'display_name': row['display_name'] or '',
        'role': row['role'] or 'user',
        'is_active': bool(row['is_active']),
        'created_at': row['created_at'],
        'updated_at': row['updated_at'],
        'last_login_at': row['last_login_at'],
        'source': 'db',
    }


def list_users(db_path=None) -> list:
    path = resolve_db_path(db_path)
    with _db_lock:
        conn = _connect(path, create=True)
        try:
            rows = conn.execute(
                'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at '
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
                'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at '
                'FROM users WHERE id = ?', (int(user_id),)
            ).fetchone()
        finally:
            conn.close()
    return _public_user(row) if row else None


def _get_user_row(conn, user_id):
    return conn.execute(
        'SELECT id, username, display_name, role, is_active, created_at, updated_at, last_login_at '
        'FROM users WHERE id = ?', (int(user_id),)
    ).fetchone()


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


def create_user(username, password, display_name='', role='user', db_path=None) -> dict:
    username = _normalize_username(username)
    password = _validate_password(password)
    display_name = _normalize_display_name(display_name)
    role = _validate_role(role)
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
                'INSERT INTO users (username, display_name, password_hash, role, is_active, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, 1, ?, ?)',
                (username, display_name, password_hash, role, now, now)
            )
            conn.commit()
            row = _get_user_row(conn, cur.lastrowid)
        finally:
            conn.close()
    return _public_user(row)


def update_user(user_id, display_name=None, role=None, is_active=None, password=None, db_path=None) -> dict:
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
            new_password_hash = None
            if password is not None and password != '':
                new_password_hash = generate_password_hash(_validate_password(password))
            # 마지막 활성 관리자를 내리거나 비활성화하는 것은 환경변수 관리자가 없으면 막습니다
            if row['role'] == 'admin' and int(row['is_active'] or 0) == 1 and (new_role != 'admin' or new_active == 0):
                if _active_admin_count(conn, exclude_id=row['id']) == 0 and not env_admin_configured():
                    raise ValueError('마지막 관리자 계정은 일반 계정으로 바꾸거나 비활성화할 수 없습니다.')
            now = _now_iso()
            if new_password_hash is not None:
                conn.execute(
                    'UPDATE users SET display_name = ?, role = ?, is_active = ?, password_hash = ?, updated_at = ? '
                    'WHERE id = ?',
                    (new_display_name, new_role, new_active, new_password_hash, now, int(user_id))
                )
            else:
                conn.execute(
                    'UPDATE users SET display_name = ?, role = ?, is_active = ?, updated_at = ? WHERE id = ?',
                    (new_display_name, new_role, new_active, now, int(user_id))
                )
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


def authenticate(username, password, db_path=None):
    """아이디·비밀번호 확인. 성공하면 안전한 사용자 딕셔너리, 실패하면 None.

    DB 계정(활성)을 먼저 확인한 뒤, 환경변수 관리자(DASHBOARD_ADMIN_USERNAME/PASSWORD)를
    메모리에서만 대조합니다. 환경변수 관리자는 users.db 에 저장하지 않습니다.
    """
    username = str(username or '').strip().lower()
    password = password if isinstance(password, str) else ''
    if not username or not password:
        return None

    # 1) DB 계정
    path = resolve_db_path(db_path)
    if path.exists():
        try:
            with _db_lock:
                conn = _connect(path, create=False)
                if conn is not None:
                    try:
                        row = conn.execute(
                            'SELECT id, username, display_name, password_hash, role, is_active, created_at, '
                            'updated_at, last_login_at FROM users WHERE username = ?', (username,)
                        ).fetchone()
                    finally:
                        conn.close()
                else:
                    row = None
        except sqlite3.Error:
            row = None
        if row is not None:
            if int(row['is_active'] or 0) == 1 and check_password_hash(row['password_hash'], password):
                now = _now_iso()
                try:
                    with _db_lock:
                        conn = _connect(path, create=False)
                        if conn is not None:
                            try:
                                conn.execute('UPDATE users SET last_login_at = ? WHERE id = ?', (now, row['id']))
                                conn.commit()
                            finally:
                                conn.close()
                except sqlite3.Error:
                    pass
                return {
                    'id': row['id'],
                    'username': row['username'],
                    'display_name': row['display_name'] or '',
                    'role': row['role'] or 'user',
                    'source': 'db',
                }
            # DB 에 같은 아이디가 있으면 (비밀번호 불일치·비활성) 여기서 끝내지 않고
            # 환경변수 관리자 아이디와 같을 때만 아래에서 메모리 대조를 이어 갑니다.
            if username != _env_admin_username():
                return None

    # 2) 환경변수 관리자 (메모리에서만 비교 · DB·파일·로그에 저장하지 않음)
    env_password = _env_admin_password()
    if (env_password and username == _env_admin_username()
            and hmac.compare_digest(password.encode('utf-8'), env_password.encode('utf-8'))):
        return {
            'id': None,
            'username': username,
            'display_name': ENV_ADMIN_DISPLAY_NAME,
            'role': 'admin',
            'source': 'env',
        }
    return None
