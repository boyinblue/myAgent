# -*- coding: utf-8 -*-
"""🛡️ CSRF 방어 — 상태 변경 요청의 출처 검증 + 로그인 CSRF 토큰

대시보드는 세션 쿠키(HttpOnly · SameSite=Lax, HTTPS 에서는 Apache 가 Secure 추가)로 로그인 상태를
유지합니다. 공격자 사이트가 피해자 브라우저를 시켜 대시보드 API 를 부르는 CSRF 를 막기 위해
두 겹으로 검사합니다.

1. 같은 출처 검증 — 모든 상태 변경 요청(POST · PUT · PATCH · DELETE)
   - 브라우저가 붙이는 `Sec-Fetch-Site` 가 있으면 `same-origin` · `none` 만 허용합니다.
     (boyinblue.duckdns.org 는 duckdns.org 의 서브도메인이라 다른 *.duckdns.org 는 `same-site` 로
      계산됩니다 → `same-site` 도 거부합니다.)
   - `Origin` 이 있으면 그 호스트가 요청 `Host`(또는 `X-Forwarded-Host`) 와 같아야 합니다.
   - `Origin` 이 없고 `Referer` 만 있으면 그 호스트도 같아야 합니다.
   - `Origin` · `Referer` · `Sec-Fetch-Site` 가 모두 없는 요청(curl · unittest test client ·
     아이폰 앱 · Pi 내부 호출)은 통과합니다. 브라우저가 아닌 클라이언트는 CSRF 요청을 만들 수 없고,
     기존 자동화·테스트 호환을 위해서입니다.
   - 세션 쿠키가 아니라 기기 토큰(Bearer)이나 내부 인증을 쓰는 경로는 검사에서 뺍니다.

2. CSRF 토큰 — 로그인 · 로그아웃 · 1클릭 로그인/잊기 (세션을 만들거나 끄는 요청)
   - 로그인 화면(`/`) · 대시보드(`/dashboard`)를 그릴 때 세션에 묶인 무작위 토큰을 만들어
     HTML 의 `<meta name="csrf-token">` 로 내려보냅니다 (`get_csrf_token`).
   - 페이지 스크립트는 그 값을 `X-CSRF-Token` 헤더로 보냅니다 (login.html · dashboard.html).
   - 브라우저 신호(Origin · Referer · Sec-Fetch-Site)가 있는 요청은 헤더가 세션 토큰과 같지 않으면
     403 `csrf_failed` 로 거절합니다. 비브라우저 자동화·테스트는 신호가 없어 영향받지 않습니다.

브라우저가 아닌 클라이언트(아이폰 앱 업로드 `/api/phone/*` · `/api/voice/upload`, Pi 내부
`/internal/faces/auto-scan`)는 Bearer 토큰/내부 인증을 쓰므로 이 모듈이 막지 않습니다.
"""

import hmac
import secrets
from urllib.parse import urlsplit

from flask import jsonify, request, session

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
CSRF_HEADER = "X-CSRF-Token"
CSRF_SESSION_KEY = "_csrf_token"
TOKEN_BYTES = 32

# 세션 쿠키를 쓰지 않는 자체 인증 경로 — CSRF 검사 대상이 아닙니다.
#   /api/phone/*            아이폰 앱 사진·음성 업로드 (Authorization: Bearer 기기 토큰)
#   POST /api/voice/upload  아이폰 앱 음성 업로드 (Bearer 또는 로그인 사용자)
#   POST /internal/faces/auto-scan  Pi 내부 얼굴 자동 스캔
SELF_AUTH_PREFIXES = ("/api/phone/",)
SELF_AUTH_ROUTES = frozenset({
    ("POST", "/api/voice/upload"),
    ("POST", "/internal/faces/auto-scan"),
})
# /api/phone/ 중에서도 관리자 세션(브라우저)으로 부르는 경로 — CSRF 검사를 그대로 받습니다.
#   POST /api/phone/pairing/create  관리자 설정 화면에서 1회용 QR 페어링 코드 발급
SELF_AUTH_EXCEPTIONS = frozenset({
    ("POST", "/api/phone/pairing/create"),
})

# 로그인 CSRF 토큰을 반드시 검사하는 인증 변경 경로
#   quick-login · quick-login/forget: 이 브라우저에 기억된 일반 계정의 1클릭 로그인 / 잊기
TOKEN_REQUIRED_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/logout",
    "/api/auth/quick-login",
    "/api/auth/quick-login/forget",
    "/api/admin/login",
    "/api/admin/logout",
})

BROWSER_SIGNAL_HEADERS = ("Origin", "Referer", "Sec-Fetch-Site")
ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})

CSRF_FAILED_MESSAGE = "보안 검증(CSRF)에 실패했습니다. 페이지를 새로고침한 뒤 다시 시도해 주세요."


def _hostname(value) -> str:
    """`host[:port]` · `[ipv6]:port` 에서 소문자 호스트 이름만 꺼냅니다."""
    text = str(value or "").strip().strip('"').lower()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end != -1 else ""
    if text.count(":") == 1:        # 호스트:포트
        text = text.split(":", 1)[0]
    return text.rstrip(".")


def _origin_hostname(value) -> str:
    """`Origin` · `Referer` 값에서 호스트 이름을 꺼냅니다. http/https 가 아니거나 null 이면 빈 문자열."""
    text = str(value or "").strip()
    if not text or text.lower() == "null":
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    return (parts.hostname or "").rstrip(".").lower()


def _request_hosts() -> set:
    """이 요청이 도착한 호스트 이름들 (`Host` · `X-Forwarded-Host`, 쉼표 구분·포트 제거)."""
    hosts = set()
    for name in ("Host", "X-Forwarded-Host"):
        for raw in request.headers.getlist(name):
            for part in str(raw).split(","):
                host = _hostname(part)
                if host:
                    hosts.add(host)
    return hosts


def _browser_signals_present() -> bool:
    """요청에 브라우저가 붙이는 출처 신호가 하나라도 있는지."""
    return any(request.headers.get(name) for name in BROWSER_SIGNAL_HEADERS)


def _same_origin_failure():
    """브라우저 신호가 가리키는 출처가 이 사이트와 다르면 이유, 같거나 신호가 없으면 None."""
    fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if fetch_site and fetch_site not in ALLOWED_FETCH_SITES:
        return "cross_site_fetch"
    hosts = _request_hosts()
    origin = request.headers.get("Origin")
    if origin is not None:
        origin_host = _origin_hostname(origin)
        if not origin_host or origin_host not in hosts:
            return "origin_mismatch"
        return None
    referer = request.headers.get("Referer")
    if referer:
        referer_host = _origin_hostname(referer)
        if not referer_host or referer_host not in hosts:
            return "referer_mismatch"
    return None


def get_csrf_token() -> str:
    """현재 세션의 CSRF 토큰을 돌려줍니다 (없으면 만들어 세션에 저장)."""
    token = session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or len(token) < 16:
        token = secrets.token_urlsafe(TOKEN_BYTES)
        session[CSRF_SESSION_KEY] = token
    return token


def _token_failure():
    """`X-CSRF-Token` 헤더가 세션 토큰과 같은지. 문제 없으면 None, 아니면 이유."""
    expected = session.get(CSRF_SESSION_KEY)
    given = request.headers.get(CSRF_HEADER) or ""
    if not isinstance(expected, str) or not expected:
        return "token_missing"
    if not given.strip():
        return "token_missing"
    if not hmac.compare_digest(given.strip(), expected):
        return "token_mismatch"
    return None


def _reject(reason):
    response = jsonify({"error": CSRF_FAILED_MESSAGE, "code": "csrf_failed", "reason": reason})
    response.status_code = 403
    return response


def check_request():
    """before_request — 상태 변경 요청의 출처와 CSRF 토큰을 검사합니다."""
    if request.method in SAFE_METHODS:
        return None
    path = request.path or ""
    if (path.startswith(SELF_AUTH_PREFIXES) or (request.method, path) in SELF_AUTH_ROUTES) \
            and (request.method, path) not in SELF_AUTH_EXCEPTIONS:
        return None

    failure = _same_origin_failure()
    if failure:
        return _reject(failure)

    browser = _browser_signals_present()
    token_header_present = bool(request.headers.get(CSRF_HEADER))
    # 로그인·로그아웃은 브라우저 요청이면 토큰 필수, 토큰 헤더가 온 요청은 어디든 검증합니다.
    if (browser and path in TOKEN_REQUIRED_PATHS) or token_header_present:
        failure = _token_failure()
        if failure:
            return _reject(failure)
    return None


def register_csrf(app):
    """모든 상태 변경 요청에 CSRF 검사를 붙이도록 app.before_request 에 등록합니다."""
    app.before_request(check_request)
    return app
