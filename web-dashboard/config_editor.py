# -*- coding: utf-8 -*-
"""Settings 탭 🛠️ config.json 편집 (관리자 전용) — 읽기(마스킹)·검증·백업·원자적 저장.

- 운영 config.json 경로 규칙을 재사용합니다: PHOTO_INDEX_CONFIG 환경변수 → 프로젝트 루트 config.json
  (tools/photo_index.py · tools/disks.py · web-dashboard/voc.py 와 동일).
- GET 기본 응답은 민감 키(token, secret, password, api_key, key 포함 — 대소문자 무시)의 값을
  "***REDACTED***" 센티널로 가려서 내려줍니다. 관리자가 ?reveal=1 로 명시적으로 요청할 때만 원본을 보여 줍니다.
- PUT 으로 돌아온 값 중 "***REDACTED***" 센티널은 기존 원본 값으로 보존해, 실수로 비밀 값이 날아가지 않게 합니다.
- 저장 전 config.json.bak 백업 후 임시 파일 → os.replace 로 원자적 저장합니다.
"""

import copy
import json
import os
import shutil
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REDACTED = '***REDACTED***'
SENSITIVE_KEY_PARTS = ('token', 'secret', 'password', 'api_key', 'key')
BACKUP_SUFFIX = '.bak'


class ConfigEditError(ValueError):
    """config.json 편집 오류 (잘못된 요청·문법 오류·저장 실패 → API 응답 코드/상태)."""

    def __init__(self, message, code='invalid_config', status=400):
        super().__init__(message)
        self.code = code
        self.status = status


def config_path(path=None):
    """운영 config.json 경로 — PHOTO_INDEX_CONFIG 우선, 없으면 프로젝트 루트 config.json."""
    if path is not None:
        return Path(path)
    env = (os.environ.get('PHOTO_INDEX_CONFIG', '') or '').strip()
    return Path(env) if env else (PROJECT_ROOT / 'config.json')


def is_sensitive_key(key):
    name = str(key or '').lower()
    return any(part in name for part in SENSITIVE_KEY_PARTS)


def mask_secrets(data, under_sensitive=False):
    """민감 키(와 그 하위 스칼라 값)를 REDACTED 센티널로 가립니다. 구조(dict/list)는 그대로 둡니다."""
    if isinstance(data, dict):
        out = {}
        for key, value in data.items():
            sensitive = under_sensitive or is_sensitive_key(key)
            if sensitive and not isinstance(value, (dict, list)):
                out[key] = REDACTED
            else:
                out[key] = mask_secrets(value, sensitive)
        return out
    if isinstance(data, list):
        return [mask_secrets(value, under_sensitive) for value in data]
    return REDACTED if under_sensitive else data


def restore_redacted(incoming, original):
    """클라이언트가 돌려보낸 값 가운데 REDACTED 센티널은 기존 원본 값으로 되돌립니다."""
    if isinstance(incoming, str) and incoming == REDACTED:
        return copy.deepcopy(original)
    if isinstance(incoming, dict):
        orig = original if isinstance(original, dict) else {}
        return {key: restore_redacted(value, orig.get(key)) for key, value in incoming.items()}
    if isinstance(incoming, list):
        orig = original if isinstance(original, list) else []
        return [restore_redacted(value, orig[i] if i < len(orig) else None) for i, value in enumerate(incoming)]
    return incoming


def parse_config_text(text):
    """편집기에 입력된 JSON 문자열을 검증·파싱합니다 (문법 오류·최상위 비객체 → ConfigEditError 400)."""
    if not isinstance(text, str):
        raise ConfigEditError('편집할 JSON 텍스트가 필요합니다.', code='invalid_json', status=400)
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ConfigEditError(f'JSON 문법 오류: {exc}', code='invalid_json', status=400)
    if not isinstance(parsed, dict):
        raise ConfigEditError('config.json 최상위는 JSON 객체({...})여야 합니다.', code='invalid_json', status=400)
    return parsed


def load_raw(path=None):
    """config.json 원본을 dict 로 읽습니다. 없으면 ({}, 경로)."""
    file_path = config_path(path)
    if not file_path.exists():
        return {}, file_path
    try:
        with open(file_path, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigEditError(f'config.json 을 읽지 못했습니다: {exc}', code='config_read_failed', status=500)
    if not isinstance(data, dict):
        raise ConfigEditError('config.json 최상위가 JSON 객체({...})가 아닙니다.', code='invalid_config', status=400)
    return data, file_path


def _mtime_text(epoch):
    if epoch is None:
        return None
    try:
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(epoch))
    except (OverflowError, OSError, ValueError):
        return None


def config_view(path=None, reveal=False):
    """편집 화면용 조회 결과. reveal=False(기본)면 민감 값을 가려서 내려줍니다."""
    file_path = config_path(path)
    exists = file_path.exists()
    data = {}
    if exists:
        data, _ = load_raw(file_path)
    stat = file_path.stat() if exists else None
    masked = not reveal
    return {
        'path': str(file_path),
        'exists': exists,
        'masked': masked,
        'redacted_value': REDACTED,
        'data': mask_secrets(data) if masked else data,
        'size_bytes': stat.st_size if stat else 0,
        'modified_at': _mtime_text(stat.st_mtime) if stat else None,
        'backup_path': str(file_path.with_name(file_path.name + BACKUP_SUFFIX)),
    }


def save_config(incoming, path=None):
    """검증된 dict 를 기존 config.json 과 합쳐(센티널 보존) 백업 후 원자적으로 저장합니다."""
    if not isinstance(incoming, dict):
        raise ConfigEditError('config.json 최상위는 JSON 객체({...})여야 합니다.', code='invalid_json', status=400)
    file_path = config_path(path)
    existing = {}
    if file_path.exists():
        existing, _ = load_raw(file_path)
    merged = restore_redacted(incoming, existing)
    backup_path = file_path.with_name(file_path.name + BACKUP_SUFFIX)
    tmp = file_path.with_name(file_path.name + '.tmp')
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        if file_path.exists():
            shutil.copy2(file_path, backup_path)   # 저장 전 config.json.bak 백업
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(merged, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
        os.replace(tmp, file_path)   # 임시 파일 → 원자적 교체
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ConfigEditError(f'config.json 을 저장하지 못했습니다: {exc}', code='config_write_failed', status=500)
    return merged
