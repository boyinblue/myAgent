# -*- coding: utf-8 -*-
"""💬 VOC(개선 요청) API — VOC 등록 시 GitHub 저장소에 Issue 를 자동으로 만듭니다.

- 로컬 기록은 `.runtime/voc_items.json` 에 원자적으로 저장하고 최근 200건을 보관합니다.
- GitHub 이슈 생성에 실패해도 로컬 VOC 기록은 남기고 `github_status = "failed"` 로 표시합니다.
- 토큰 우선순위:
    1) 환경변수 GITHUB_VOC_TOKEN
    2) 환경변수 GITHUB_TOKEN
    3) config.json 의 `github_voc.token`
    4) 토큰이 없으면 `gh` CLI 가 설치·로그인돼 있을 때 `gh issue create` 로 대신 생성
- 토큰 평문은 어떤 API 응답에도 포함하지 않습니다.

라우트
    GET  /api/voc/config           (관리자) config.json 의 github_voc 설정 + 토큰 상태(평문 없음)
    PUT  /api/voc/config           (관리자) repo / enabled / token / clear_token 병합 저장
    POST /api/voc                  (로그인 사용자) VOC 등록 → GitHub Issue 생성
    GET  /api/voc                  (로그인 사용자) 관리자는 전체, 일반 사용자는 본인 것만
    POST /api/voc/<voc_id>/retry   (관리자) failed / pending 항목 재등록 시도
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Blueprint, jsonify, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PHOTO_INDEX_CONFIG") or (PROJECT_ROOT / "config.json"))
ITEMS_FILE = Path(os.environ.get("DASHBOARD_VOC_FILE") or (PROJECT_ROOT / ".runtime" / "voc_items.json"))

SECTION = "github_voc"
DEFAULT_REPO = "boyinblue/myAgent"
DEFAULT_LABELS = ["voc"]
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CATEGORIES = ("bug", "feature", "other")
CATEGORY_LABELS = {"bug": "bug", "feature": "enhancement", "other": "question"}
CATEGORY_NAMES = {"bug": "버그", "feature": "개선 요청", "other": "기타"}

MAX_TITLE_LEN = 120
MAX_BODY_LEN = 4000
MAX_CONTEXT_FIELDS = 20
MAX_CONTEXT_VALUE_LEN = 300
MAX_ITEMS = 200
COOLDOWN_SECONDS = 5
GITHUB_TIMEOUT_SECONDS = 10
GH_TIMEOUT_SECONDS = 20
GITHUB_API_VERSION = "2022-11-28"

ADMIN_REQUIRED_MESSAGE = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

bp = Blueprint("voc", __name__)
_auth = {"is_authenticated": lambda: False, "is_admin": lambda: False, "session_user": lambda: None}

_items_lock = threading.Lock()
_cooldown_lock = threading.Lock()
_cooldown = {}                      # 사용자 키 → 마지막 등록 시각(epoch 초)
_gh_cache = {"at": 0.0, "ok": False}
_gh_cache_lock = threading.Lock()
GH_CACHE_SECONDS = 30


class VocRateLimitError(Exception):
    """같은 사용자가 너무 짧은 간격에 다시 VOC 를 등록했습니다."""

    def __init__(self, retry_after):
        self.retry_after = max(1, int(round(retry_after)))
        super().__init__(f"잠시 후 다시 시도해 주세요 ({self.retry_after}초)")


class VocNotFoundError(LookupError):
    """해당 VOC id 가 저장소에 없습니다."""


class VocConflictError(Exception):
    """이미 처리된 VOC 를 잘못된 상태에서 다시 등록하려 했습니다."""


class VocStorageError(Exception):
    """로컬 저장소(config.json · voc_items.json) 읽기·쓰기 실패."""


# ---------------------------------------------------------------- 공통 도우미

def _config_file(path=None):
    return Path(path) if path is not None else Path(CONFIG_PATH)


def _items_file(path=None):
    return Path(path) if path is not None else Path(ITEMS_FILE)


def _write_json_atomic(path, data, mode=None):
    """임시 파일에 먼저 쓰고 os.replace 로 바꿔 끼웁니다 (반쯤 쓴 파일이 보이지 않게)."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            if mode is not None:
                try:
                    os.chmod(tmp, mode)
                except OSError:
                    pass
            os.replace(tmp, str(path))
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    except OSError as exc:
        raise VocStorageError(f"파일을 저장하지 못했습니다 ({path.name}): {exc}")


def _read_json_file(path, missing_ok=True):
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    except (OSError, ValueError) as exc:
        raise VocStorageError(f"파일을 읽지 못했습니다 ({path.name}): {exc}")


def _mask_token(text, token=""):
    """오류 요약에서 토큰 평문을 지웁니다."""
    out = str(text or "")
    if token:
        out = out.replace(str(token), "***")
    out = re.sub(r"(gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})", "***", out)
    return out[:500]


def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"", "0", "false", "off", "no"}:
        return False
    if text in {"1", "true", "on", "yes"}:
        return True
    return default


# ---------------------------------------------------------------- github_voc 설정

def load_config(path=None):
    """config.json 의 github_voc 섹션을 기본값과 합쳐 돌려줍니다."""
    try:
        raw = _read_json_file(_config_file(path), missing_ok=True)
    except VocStorageError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}

    repo = str(sec.get("repo") or "").strip() or DEFAULT_REPO
    if not REPO_RE.match(repo):
        repo = DEFAULT_REPO

    enabled = _as_bool(sec.get("enabled", True), default=True)

    token = sec.get("token")
    token = str(token).strip() if token is not None and not isinstance(token, bool) else ""

    raw_labels = sec.get("labels")
    labels = []
    if isinstance(raw_labels, list):
        labels = [str(item).strip() for item in raw_labels if str(item).strip()]
    elif isinstance(raw_labels, str):
        labels = [part.strip() for part in raw_labels.split(",") if part.strip()]
    elif raw_labels is None:
        labels = list(DEFAULT_LABELS)
    # 'voc' 라벨은 항상 포함합니다.
    if not any(label.lower() == "voc" for label in labels):
        labels.insert(0, "voc")

    return {"repo": repo, "enabled": enabled, "token": token, "labels": labels}


def _env_token():
    for name in ("GITHUB_VOC_TOKEN", "GITHUB_TOKEN"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def resolve_token(cfg=None):
    """(토큰, 출처) — 환경변수 GITHUB_VOC_TOKEN → GITHUB_TOKEN → config.json token."""
    cfg = load_config() if cfg is None else cfg
    env_value = _env_token()
    if env_value:
        return env_value, "env"
    if cfg.get("token"):
        return cfg["token"], "config"
    return "", "none"


def reset_gh_cache():
    """gh 사용 가능 여부 캐시를 지웁니다 (테스트·진단용)."""
    with _gh_cache_lock:
        _gh_cache["at"] = 0.0
        _gh_cache["ok"] = False


def gh_available(force=False):
    """`gh` CLI 가 설치돼 있고 로그인돼 있는지 (짧게 캐시)."""
    if shutil.which("gh") is None:
        return False
    now = time.time()
    with _gh_cache_lock:
        if not force and _gh_cache["at"] and now - _gh_cache["at"] < GH_CACHE_SECONDS:
            return bool(_gh_cache["ok"])
    ok = False
    try:
        proc = subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True, timeout=5, check=False,
        )
        ok = proc.returncode == 0
    except Exception:
        ok = False
    with _gh_cache_lock:
        _gh_cache["ok"] = ok
        _gh_cache["at"] = time.time()
    return ok


def config_view(path=None):
    """GET /api/voc/config 응답 — 토큰 평문은 절대 넣지 않습니다."""
    cfg = load_config(path)
    token, source = resolve_token(cfg)
    gh_ok = gh_available()
    if not token:
        source = "gh" if gh_ok else "none"
    return {
        "enabled": bool(cfg["enabled"]),
        "repo": cfg["repo"],
        "labels": list(cfg["labels"]),
        "token_configured": bool(token),
        "token_source": source,
        "gh_available": bool(gh_ok),
    }


def save_config(data, path=None):
    """PUT /api/voc/config — repo / enabled / token / clear_token 을 github_voc 섹션에 병합 저장."""
    if not isinstance(data, dict):
        raise ValueError("잘못된 요청입니다.")
    file_path = _config_file(path)
    raw = _read_json_file(file_path, missing_ok=True)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"설정 파일 형식이 올바르지 않습니다: {file_path.name}")

    current = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    section = dict(current)          # 섹션 안의 다른 항목도 보존합니다.

    if "repo" in data:
        repo = str(data.get("repo") if data.get("repo") is not None else "").strip()
        if not REPO_RE.match(repo):
            raise ValueError("저장소는 owner/name 형식이어야 합니다 (예: boyinblue/myAgent).")
        section["repo"] = repo

    if "enabled" in data:
        section["enabled"] = _as_bool(data.get("enabled"), default=True)

    clear_token = _as_bool(data.get("clear_token"), default=False)
    if clear_token:
        section.pop("token", None)
    elif "token" in data:
        # 빈 문자열이면 기존 토큰을 그대로 유지합니다.
        token = data.get("token")
        if token is not None and not isinstance(token, bool):
            token_text = str(token).strip()
            if token_text:
                section["token"] = token_text

    if "labels" in data:
        raw_labels = data.get("labels")
        if isinstance(raw_labels, str):
            raw_labels = [part.strip() for part in raw_labels.split(",")]
        if not isinstance(raw_labels, list):
            raise ValueError("labels 는 문자열 목록이어야 합니다.")
        labels = [str(item).strip() for item in raw_labels if str(item).strip()]
        if not any(label.lower() == "voc" for label in labels):
            labels.insert(0, "voc")
        section["labels"] = labels

    # 기본값 정리 (repo 가 비어 있으면 기본 저장소, enabled 기본 True)
    section.setdefault("repo", DEFAULT_REPO)
    section.setdefault("enabled", True)

    raw_labels = section.get("labels")
    if isinstance(raw_labels, str):
        raw_labels = [part.strip() for part in raw_labels.split(",")]
    if isinstance(raw_labels, list):
        labels = [str(item).strip() for item in raw_labels if str(item).strip()]
    else:
        labels = list(DEFAULT_LABELS)
    if not any(label.lower() == "voc" for label in labels):
        labels.insert(0, "voc")
    section["labels"] = labels

    raw[SECTION] = section

    mode = None
    try:
        mode = file_path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    _write_json_atomic(file_path, raw, mode=mode)
    return config_view(file_path)


# ---------------------------------------------------------------- VOC 로컬 저장소

def _load_items(path=None):
    path = _items_file(path)
    try:
        data = _read_json_file(path, missing_ok=True)
    except VocStorageError:
        return []
    if isinstance(data, dict):
        data = data.get("items")
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _save_items(items, path=None):
    _write_json_atomic(_items_file(path), list(items)[:MAX_ITEMS])


def _insert_item(item, path=None):
    with _items_lock:
        items = _load_items(path)
        items.insert(0, item)
        _save_items(items, path)


def _update_item(voc_id, updater, path=None):
    with _items_lock:
        items = _load_items(path)
        for index, existing in enumerate(items):
            if existing.get("id") == voc_id:
                updated = dict(existing)
                updater(updated)
                items[index] = updated
                _save_items(items, path)
                return updated
    return None


def list_voc(user, is_admin_user=False, path=None):
    """관리자는 전체, 일반 사용자는 본인이 작성한 VOC 만 최신순으로 돌려줍니다."""
    items = _load_items(path)
    if is_admin_user:
        return items
    user_id = user.get("id") if isinstance(user, dict) else None
    username = str((user or {}).get("username") or "").strip().lower() if isinstance(user, dict) else ""
    result = []
    for item in items:
        same_id = user_id is not None and item.get("author_id") == user_id
        same_name = bool(username) and str(item.get("author_username") or "").strip().lower() == username
        if same_id or same_name:
            result.append(item)
    return result


def _sanitize_context(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, raw in list(value.items())[:MAX_CONTEXT_FIELDS]:
        name = str(key).strip()[:40]
        if not name:
            continue
        if raw is None:
            text = ""
        elif isinstance(raw, bool):
            text = "true" if raw else "false"
        elif isinstance(raw, (str, int, float)):
            text = str(raw).strip()
        else:
            continue
        result[name] = text[:MAX_CONTEXT_VALUE_LEN]
    return result


def validate_submission(body):
    """POST /api/voc 입력을 검사해 (category, title, body, context) 로 돌려줍니다."""
    if not isinstance(body, dict):
        raise ValueError("잘못된 요청입니다.")
    category = str(body.get("category") if body.get("category") is not None else "other").strip().lower()
    if category not in CATEGORIES:
        raise ValueError("유형은 bug, feature, other 중 하나여야 합니다.")
    title = str(body.get("title") if body.get("title") is not None else "").strip()
    if not title:
        raise ValueError("제목을 입력해 주세요.")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError(f"제목은 {MAX_TITLE_LEN}자까지 입력할 수 있습니다.")
    text = str(body.get("body") if body.get("body") is not None else "").strip()
    if not text:
        raise ValueError("내용을 입력해 주세요.")
    if len(text) > MAX_BODY_LEN:
        raise ValueError(f"내용은 {MAX_BODY_LEN}자까지 입력할 수 있습니다.")
    context = _sanitize_context(body.get("context"))
    return category, title, text, context


def _cooldown_key(user):
    if isinstance(user, dict):
        if user.get("id") is not None:
            return f"id:{user.get('id')}"
        username = str(user.get("username") or "").strip().lower()
        if username:
            return f"user:{username}"
    return "anonymous"


def _now():
    """현재 시각(epoch 초) — 테스트에서 이 함수만 바꿔 시간을 흘려보낼 수 있습니다."""
    return time.time()


def cooldown_remaining(user, now=None):
    now = _now() if now is None else now
    key = _cooldown_key(user)
    with _cooldown_lock:
        last = _cooldown.get(key)
        if last is None:
            return 0.0
        remain = COOLDOWN_SECONDS - (now - last)
        return remain if remain > 0 else 0.0


def _mark_cooldown(user, now=None):
    now = _now() if now is None else now
    with _cooldown_lock:
        _cooldown[_cooldown_key(user)] = now


def reset_cooldown():
    """도배 방지 쿨다운 기록을 지웁니다 (테스트·진단용)."""
    with _cooldown_lock:
        _cooldown.clear()


def _new_item_id():
    return uuid.uuid4().hex[:12]


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- GitHub Issue 생성

def _issue_title(category, title):
    return f"[VOC] {title}"


def _issue_body(item):
    category = item.get("category") or "other"
    lines = [
        "## VOC 내용",
        "",
        str(item.get("body") or ""),
        "",
        "## 정보",
        "",
        f"- 유형: {CATEGORY_NAMES.get(category, '기타')} (`{category}`)",
        f"- VOC ID: `{item.get('id')}`",
        f"- 등록 시각(UTC): {item.get('created_at')}",
    ]
    context = item.get("context") or {}
    if isinstance(context, dict) and context:
        lines += ["", "## 화면 정보", ""]
        for key, value in context.items():
            lines.append(f"- {key}: {value}")
    return "\n".join(lines) + "\n"


def _issue_labels(cfg, category):
    labels = []
    candidates = list(cfg.get("labels") or []) + ["voc", CATEGORY_LABELS.get(category, "question")]
    for raw in candidates:
        label = str(raw).strip()
        if label and label.lower() not in [existing.lower() for existing in labels]:
            labels.append(label)
    return labels


def _response_json(resp):
    try:
        data = resp.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _github_error_summary(resp, token=""):
    status = getattr(resp, "status_code", "?")
    data = _response_json(resp)
    detail = ""
    if data:
        detail = str(data.get("message") or "")
        errors = data.get("errors")
        if errors:
            detail = f"{detail} {errors}" if detail else str(errors)
    if not detail:
        detail = str(getattr(resp, "text", "") or "")[:200]
    detail = detail.strip().replace("\n", " ")
    summary = f"GitHub API 오류 (HTTP {status})"
    if detail:
        summary += f": {detail[:300]}"
    return _mask_token(summary, token)


def _create_issue_via_api(repo, token, title, body, labels):
    """POST https://api.github.com/repos/{repo}/issues — 422(라벨 등 검증 오류)이면 라벨 없이 1회 재시도."""
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }

    def post(payload):
        return requests.post(url, headers=headers, json=payload, timeout=GITHUB_TIMEOUT_SECONDS)

    try:
        payload = {"title": title, "body": body, "labels": list(labels)}
        resp = post(payload)
        if resp.status_code == 422 and labels:
            resp = post({"title": title, "body": body})
    except requests.RequestException as exc:
        return False, None, None, _mask_token(f"GitHub 요청 실패: {type(exc).__name__}: {exc}", token)
    except Exception as exc:
        return False, None, None, _mask_token(f"GitHub 요청 실패: {type(exc).__name__}: {exc}", token)

    status = getattr(resp, "status_code", None)
    if status in (200, 201):
        data = _response_json(resp)
        number = data.get("number")
        try:
            number = int(number) if number is not None else None
        except (TypeError, ValueError):
            number = None
        issue_url = str(data.get("html_url") or "")
        return True, number, issue_url, ""
    return False, None, None, _github_error_summary(resp, token)


def _looks_like_label_error(text):
    lower = str(text or "").lower()
    return "label" in lower or "라벨" in lower


def _create_issue_via_gh(repo, title, body, labels):
    """`gh issue create` 폴백 — 토큰 없이 gh 로그인 상태를 씁니다."""
    exe = shutil.which("gh")
    if not exe:
        return False, None, None, "gh CLI를 찾을 수 없습니다."

    def run(label_list):
        command = [exe, "issue", "create", "--repo", repo, "--title", title, "--body", body]
        if label_list:
            command += ["--label", ",".join(label_list)]
        return subprocess.run(command, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False)

    try:
        proc = run(list(labels))
        if proc.returncode != 0 and labels and _looks_like_label_error((proc.stderr or "") + (proc.stdout or "")):
            proc = run([])
    except FileNotFoundError:
        return False, None, None, "gh CLI를 찾을 수 없습니다."
    except subprocess.TimeoutExpired:
        return False, None, None, "gh issue create 응답 시간 초과"
    except Exception as exc:
        return False, None, None, _mask_token(f"gh issue create 실패: {type(exc).__name__}: {exc}")

    output = (proc.stdout or "").strip()
    if proc.returncode == 0:
        match = re.search(r"/issues/(\d+)", output)
        number = int(match.group(1)) if match else None
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        issue_url = ""
        for line in lines:
            if line.startswith("https://") and "github.com" in line:
                issue_url = line
                break
        if not issue_url and lines:
            issue_url = lines[-1]
        return True, number, issue_url, ""

    detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
    return False, None, None, _mask_token(f"gh issue create 실패: {detail[:300]}")


def _attempt_github(item, cfg):
    """VOC 항목을 GitHub Issue 로 만들고 (ok, issue_number, issue_url, error) 를 돌려줍니다."""
    repo = cfg.get("repo") or DEFAULT_REPO
    title = _issue_title(item.get("category") or "other", item.get("title") or "")
    body = _issue_body(item)
    labels = _issue_labels(cfg, item.get("category") or "other")

    token, _source = resolve_token(cfg)
    if token:
        return _create_issue_via_api(repo, token, title, body, labels)
    if gh_available():
        return _create_issue_via_gh(repo, title, body, labels)
    return False, None, None, "GitHub 토큰이 설정되지 않았고 gh CLI도 사용할 수 없습니다."


def _apply_github_result(updated, ok, number, issue_url, error):
    if ok:
        updated["github_status"] = "created"
        updated["issue_number"] = number
        updated["issue_url"] = issue_url or ""
        updated["error"] = ""
    else:
        updated["github_status"] = "failed"
        updated["issue_number"] = None
        updated["issue_url"] = ""
        updated["error"] = str(error or "GitHub 이슈 생성 실패")[:500]


# ---------------------------------------------------------------- 핵심 동작

def create_voc(payload, user, *, config_path=None, items_path=None):
    """VOC 를 로컬에 먼저 기록한 뒤 GitHub Issue 생성을 시도합니다."""
    category, title, text, context = validate_submission(payload)

    remaining = cooldown_remaining(user)
    if remaining > 0:
        raise VocRateLimitError(remaining)

    item = {
        "id": _new_item_id(),
        "created_at": _now_iso(),
        "author_id": user.get("id") if isinstance(user, dict) else None,
        "author_username": str((user or {}).get("username") or "") if isinstance(user, dict) else "",
        "author_name": str((user or {}).get("display_name") or (user or {}).get("username") or "")
        if isinstance(user, dict) else "",
        "category": category,
        "title": title,
        "body": text,
        "context": context,
        "github_status": "pending",
        "issue_number": None,
        "issue_url": "",
        "error": "",
    }

    _mark_cooldown(user)
    _insert_item(item, items_path)   # 실패해도 남도록 GitHub 호출 전에 먼저 기록합니다.

    cfg = load_config(config_path)
    if not cfg["enabled"]:
        return item                   # 자동 생성이 꺼져 있으면 pending 상태로 둡니다.

    ok, number, issue_url, error = _attempt_github(item, cfg)
    updated = _update_item(item["id"], lambda cur: _apply_github_result(cur, ok, number, issue_url, error), items_path)
    return updated or item


def retry_voc(voc_id, *, config_path=None, items_path=None):
    """failed / pending 상태의 VOC 를 GitHub Issue 로 다시 등록합니다."""
    items = _load_items(items_path)
    target = next((item for item in items if item.get("id") == voc_id), None)
    if target is None:
        raise VocNotFoundError("VOC 항목을 찾을 수 없습니다.")
    if target.get("github_status") == "created":
        raise VocConflictError("이미 GitHub 이슈가 생성된 VOC 입니다.")

    _update_item(voc_id, lambda cur: cur.update({
        "github_status": "pending", "issue_number": None, "issue_url": "", "error": "",
    }), items_path)

    cfg = load_config(config_path)
    ok, number, issue_url, error = _attempt_github(target, cfg)
    updated = _update_item(voc_id, lambda cur: _apply_github_result(cur, ok, number, issue_url, error), items_path)
    if updated is None:
        raise VocNotFoundError("VOC 항목을 찾을 수 없습니다.")
    return updated


# ---------------------------------------------------------------- Flask 라우트

def register_voc_routes(app, is_authenticated, is_admin, session_user):
    _auth["is_authenticated"] = is_authenticated
    _auth["is_admin"] = is_admin
    _auth["session_user"] = session_user
    app.register_blueprint(bp)


def _unauthorized():
    return jsonify({"error": "Unauthorized"}), 403


def _admin_required():
    return jsonify({"error": ADMIN_REQUIRED_MESSAGE, "code": "admin_required"}), 403


def _current_user():
    try:
        return _auth["session_user"]()
    except Exception:
        return None


@bp.before_request
def _require_login():
    # 모든 VOC 라우트는 로그인한 사용자만 부를 수 있습니다 (관리자 전용은 각 라우트에서 한 번 더 확인).
    if not _auth["is_authenticated"]():
        return _unauthorized()
    return None


@bp.route("/api/voc/config", methods=["GET"])
def api_voc_config_get():
    if not _auth["is_admin"]():
        return _admin_required()
    return jsonify(config_view())


@bp.route("/api/voc/config", methods=["PUT"])
def api_voc_config_put():
    if not _auth["is_admin"]():
        return _admin_required()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    try:
        view = save_config(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except VocStorageError as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify(view)


@bp.route("/api/voc", methods=["POST"])
def api_voc_create():
    user = _current_user()
    if not user:
        return _unauthorized()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    try:
        item = create_voc(body, user)
    except VocRateLimitError as exc:
        resp = jsonify({"error": f"너무 빠르게 다시 등록했습니다. {exc.retry_after}초 후 다시 시도해 주세요.",
                        "retry_after": exc.retry_after})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(exc.retry_after)
        return resp
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except VocStorageError as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({
        "ok": True,
        "item": item,
        "id": item.get("id"),
        "github_status": item.get("github_status"),
        "issue_number": item.get("issue_number"),
        "issue_url": item.get("issue_url"),
        "error": item.get("error", ""),
    }), 201


@bp.route("/api/voc", methods=["GET"])
def api_voc_list():
    user = _current_user()
    if not user:
        return _unauthorized()
    admin = bool(_auth["is_admin"]())
    items = list_voc(user, is_admin_user=admin)
    return jsonify({"ok": True, "items": items, "count": len(items)})


@bp.route("/api/voc/<voc_id>/retry", methods=["POST"])
def api_voc_retry(voc_id):
    if not _auth["is_admin"]():
        return _admin_required()
    try:
        item = retry_voc(voc_id)
    except VocNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except VocConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except VocStorageError as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({
        "ok": True,
        "item": item,
        "id": item.get("id"),
        "github_status": item.get("github_status"),
        "issue_number": item.get("issue_number"),
        "issue_url": item.get("issue_url"),
        "error": item.get("error", ""),
    })
