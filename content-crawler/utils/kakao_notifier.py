# -*- coding: utf-8 -*-
# 파일 인코딩: UTF-8
"""카카오톡 '나에게 보내기'로 실패·경고 알림을 보냅니다 (나와의 채팅).

KAKAO_REST_API_KEY(.env)와 로그인 토큰(credentials/kakao/token.json)이 모두 있을 때만 동작하고,
없으면 아무 출력 없이 꺼져 있습니다. 토큰은 `python tools/kakao_login.py`로 만듭니다.
"""

import contextlib
import html
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

import requests

from utils.secrets import get_secret

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None

AUTH_URL = "https://kauth.kakao.com/oauth/authorize"
TOKEN_URL = "https://kauth.kakao.com/oauth/token"
SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
TOKEN_PATH = Path(__file__).resolve().parents[2] / "credentials" / "kakao" / "token.json"

TEXT_LIMIT = 200                  # 텍스트 템플릿의 글자 수 제한
EXPIRY_MARGIN = 60                # 만료 직전 토큰은 미리 갱신
REFRESH_RENEW_BEFORE = 30 * 86400  # 리프레시 토큰(약 2달)은 만료 1달 전부터 새로 받을 수 있음


class KakaoError(Exception):
    """카카오 요청 실패. 메시지에 키나 토큰을 넣지 않습니다."""


class KakaoLoginExpired(KakaoError):
    """리프레시 토큰이 만료되거나 취소되어 다시 로그인해야 함."""


def to_plain_text(message: str, limit: int = TEXT_LIMIT) -> str:
    """텔레그램용 HTML을 일반 글자로 바꾸고 글자 수 제한에 맞춥니다."""
    text = re.sub(r"</?[a-zA-Z][^<>]*>", "", message)
    text = re.sub(r"\n{2,}", "\n", html.unescape(text)).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _post(url: str, **kwargs):
    try:
        response = requests.post(url, timeout=10, **kwargs)
    except requests.exceptions.RequestException as exc:
        raise KakaoError(type(exc).__name__) from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response, body if isinstance(body, dict) else {}


class KakaoNotifier:
    """카카오톡 나와의 채팅으로 짧은 글을 보냅니다."""

    def __init__(self, token_path: Optional[Path] = None):
        self.rest_api_key = (get_secret("KAKAO_REST_API_KEY") or "").strip()
        self.client_secret = (get_secret("KAKAO_CLIENT_SECRET") or "").strip()
        self.token_path = Path(token_path or TOKEN_PATH)

    # ── 토큰 ──────────────────────────────────
    def _load(self) -> Dict:
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: Dict) -> None:
        """본인만 읽을 수 있는 파일로, 중간에 끊겨도 깨지지 않게 저장합니다."""
        self.token_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.token_path.parent, prefix=".token-")   # mkstemp 는 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.token_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @contextlib.contextmanager
    def _lock(self):
        """갱신하면 이전 리프레시 토큰이 폐기되므로 한 번에 한 프로세스만 갱신합니다."""
        if fcntl is None:
            yield
            return
        with open(self.token_path.with_name("token.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _request_token(self, **params) -> Dict:
        data = {"client_id": self.rest_api_key, **params}
        if self.client_secret:
            data["client_secret"] = self.client_secret
        response, body = _post(TOKEN_URL, data=data)
        if not response.ok or not body.get("access_token"):
            message = f"토큰 요청 실패 (HTTP {response.status_code}, {body.get('error_code') or body.get('error') or '-'})"
            if body.get("error") == "invalid_grant":
                raise KakaoLoginExpired(message)
            raise KakaoError(message)
        return body

    @staticmethod
    def _merge(old: Dict, body: Dict) -> Dict:
        now = time.time()
        data = dict(old, access_token=body["access_token"], expires_at=now + int(body.get("expires_in") or 0))
        if body.get("refresh_token"):   # 만료가 한 달 이상 남았으면 응답에 없음 -> 기존 것을 계속 사용
            data["refresh_token"] = body["refresh_token"]
            data["refresh_expires_at"] = now + int(body.get("refresh_token_expires_in") or 0)
        data.pop("needs_login", None)
        return data

    def login(self, code: str, redirect_uri: str) -> None:
        """로그인 동의 뒤 받은 인가 코드를 토큰으로 바꿔 저장합니다."""
        body = self._request_token(grant_type="authorization_code", code=code, redirect_uri=redirect_uri)
        if not body.get("refresh_token"):
            raise KakaoError("리프레시 토큰을 받지 못했습니다")
        self._save(self._merge({}, body))

    def _refresh(self, stale_access_token: Optional[str]) -> Dict:
        with self._lock():
            data = self._load()
            if data.get("needs_login"):
                raise KakaoLoginExpired("다시 로그인해야 합니다")
            if data.get("access_token") != stale_access_token:   # 기다리는 동안 다른 프로세스가 갱신함
                return data
            try:
                body = self._request_token(grant_type="refresh_token", refresh_token=data.get("refresh_token", ""))
            except KakaoLoginExpired:
                self._save(dict(data, needs_login=True))   # 다시 로그인할 때까지 꺼 둠 -> 안내는 한 번만
                self._tell_login_expired()
                raise
            data = self._merge(data, body)
            self._save(data)
            return data

    @staticmethod
    def _tell_login_expired() -> None:
        from utils.telegram_notifier import TelegramNotifier
        notifier = TelegramNotifier()
        if notifier.is_configured():
            notifier.send_message(
                "⚠️ <b>카카오톡 알림이 꺼졌습니다</b>\n로그인이 만료됐습니다. 다시 켜려면 아래를 실행하세요.\n"
                "<code>python tools/kakao_login.py</code>"
            )

    # ── 공개 기능 ─────────────────────────────
    def is_configured(self) -> bool:
        """키가 있고 로그인되어 있는지 확인합니다."""
        if not self.rest_api_key:
            return False
        data = self._load()
        return bool(data.get("refresh_token")) and not data.get("needs_login")

    def keep_alive(self) -> None:
        """알림이 오래 없어도 로그인이 끊기지 않게, 만료가 한 달 안으로 남았으면 토큰을 갱신합니다."""
        if not self.is_configured():
            return
        data = self._load()
        if data.get("refresh_expires_at", 0) - time.time() >= REFRESH_RENEW_BEFORE:
            return
        try:
            self._refresh(data.get("access_token"))
            print("[+] 카카오톡 로그인 연장")
        except (KakaoError, OSError) as exc:
            print(f"[ERROR] 카카오톡 로그인 연장 실패: {exc}")

    def _send(self, access_token: str, text: str):
        template = {"object_type": "text", "text": text, "link": {}}   # link 는 필수 항목이지만 연결할 주소가 없음
        return _post(
            SEND_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            data={"template_object": json.dumps(template, ensure_ascii=False)},
        )

    def send_message(self, message: str) -> bool:
        """글을 보냅니다. 설정이 없으면 조용히 False. HTML 태그는 지우고 200자로 줄입니다."""
        if not self.is_configured():
            return False
        text = to_plain_text(message)
        try:
            data = self._load()
            if data.get("expires_at", 0) - time.time() < EXPIRY_MARGIN:
                data = self._refresh(data.get("access_token"))
            response, body = self._send(data["access_token"], text)
            if response.status_code == 401:   # 만료 전에 폐기된 토큰
                data = self._refresh(data["access_token"])
                response, body = self._send(data["access_token"], text)
            if not response.ok or body.get("result_code") != 0:
                raise KakaoError(f"HTTP {response.status_code}, 코드 {body.get('code', body.get('result_code', '-'))}")
        except (KakaoError, OSError) as exc:
            print(f"[ERROR] 카카오톡 발송 실패: {exc}")
            return False
        print("[+] 카카오톡 메시지 발송 성공")
        return True

    def send_errors(self, errors: List[str]) -> bool:
        """크롤링 에러를 한 통으로 요약해 보냅니다."""
        if not errors:
            return False
        lines = [html.escape(" ".join(str(e).split())[:60]) for e in errors[:3]]
        more = f"\n외 {len(errors) - 3}건" if len(errors) > 3 else ""
        body = "\n".join(f"- {line}" for line in lines)
        return self.send_message(f"❌ 크롤링 에러 {len(errors)}건{more}\n{body}")
