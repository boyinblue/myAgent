# -*- coding: utf-8 -*-
"""🔒 HTTP 보안 헤더 · 개발 서버 Server 버전 숨김

외부 보안 진단(boyinblue.duckdns.org)에서 지적된 두 가지를 응답 헤더로 보완합니다.

1. 모든 응답에 보안 헤더 (after_request)
   - X-Content-Type-Options: nosniff
   - X-Frame-Options: SAMEORIGIN
   - Referrer-Policy: strict-origin-when-cross-origin
   - Permissions-Policy: 카메라·마이크·위치처럼 실제로 쓰지 않는 브라우저 기능만 차단
     (사진 복사에 쓰는 clipboard-write · 전체화면은 같은 출처에 허용)
   - Content-Security-Policy: 대시보드가 실제로 불러오는 출처만 허용
       · 같은 출처: /static/*.js · /api/* fetch · 사진·영상
       · https://cdn.jsdelivr.net: Chart.js · Leaflet(+MarkerCluster) · Three.js(사무실 3D)
       · https://tile.openstreetmap.org (+*.tile): 사진 지도 타일
       · data:: 파비콘(data:image/svg+xml) · Leaflet 기본 마커 아이콘
       · 'unsafe-inline': dashboard.html · login.html 의 인라인 <script>/<style>, style·onclick 속성
   - Strict-Transport-Security: HTTPS 일 때만 (Apache 가 덮어쓰는 X-Forwarded-Proto: https 포함).
     127.0.0.1:5000 로컬 HTTP 개발 접속이 브라우저 HSTS 로 기억되지 않게 평문 HTTP 응답에는 넣지 않습니다.

2. Server 헤더 버전 숨김
   - Flask 응답에 혹시 붙은 Server 헤더는 after_request 에서 지웁니다.
   - Werkzeug 개발 서버는 HTTP 계층에서 `Server: Werkzeug/3.1.9 Python/3.14.4` 를 직접 보냅니다.
     harden_wsgi_server() 가 WSGIRequestHandler.server_version·sys_version 을 비우고
     send_response 에서 Server 헤더를 아예 빼도록 패치합니다 (start.py · app.py __main__ 에서 호출).
   - Apache·nginx 처럼 앞단 웹서버가 붙이는 Server 헤더와 gunicorn 전환은 이 범위 밖(별도 작업)입니다.
"""

from flask import request

# 대시보드 템플릿·JS 가 실제로 불러오는 외부 출처 (전수 grep 확인):
#   templates/dashboard.html : cdn.jsdelivr.net (Chart.js, Leaflet CSS/JS) · tile.openstreetmap.org (사진 지도)
#   static/office.js         : cdn.jsdelivr.net (three.module.min.js 동적 import)
#   templates/login.html     : 외부 출처 없음 (인라인 스크립트·스타일만)
#   글 목록 썸네일(대시보드·Discover) : 크롤링한 글의 og:image 라서 네이버(mblogthumb-phinf.pstatic.net·
#     postfiles.pstatic.net) · 티스토리(blog.kakaocdn.net·*.daumcdn.net) · 블로거(*.bp.blogspot.com·
#     blogger.googleusercontent.com) · 유튜브(img.youtube.com) · GitHub Pages 등 출처가 가변이므로
#     이미지는 https: 전체를 허용합니다 (http 이미지는 막음).
CSP_DIRECTIVES = (
    ("default-src", "'self'"),
    ("script-src", "'self' 'unsafe-inline' https://cdn.jsdelivr.net"),
    ("style-src", "'self' 'unsafe-inline' https://cdn.jsdelivr.net"),
    ("img-src", "'self' data: blob: https:"),
    ("font-src", "'self' data:"),
    ("media-src", "'self' blob:"),
    ("connect-src", "'self'"),
    ("worker-src", "'self' blob:"),
    ("manifest-src", "'self'"),
    ("object-src", "'none'"),
    ("base-uri", "'self'"),
    ("frame-ancestors", "'self'"),
    ("form-action", "'self'"),
)

CONTENT_SECURITY_POLICY = "; ".join(f"{name} {value}" for name, value in CSP_DIRECTIVES)

# 실제 사용처를 확인한 브라우저 기능:
#   - 마이크: 브라우저에서 녹음하지 않음 (음성 메모는 아이폰 앱이 /api/voice/upload 로 올림) → 차단
#   - 위치: 지도는 사진의 GPS 좌표만 표시, 브라우저 위치 API 사용 안 함 → 차단
#   - 카메라: 브라우저 촬영 없음 (사진은 아이폰 앱 업로드) → 차단
#   - clipboard-write: 사진 뷰어 '이미지 복사'(navigator.clipboard.write) 에서 사용 → 같은 출처 허용
PERMISSIONS_POLICY = (
    "camera=(), microphone=(), geolocation=(), payment=(), usb=(), bluetooth=(), "
    "serial=(), midi=(), accelerometer=(), gyroscope=(), magnetometer=(), "
    "display-capture=(), clipboard-write=(self), fullscreen=(self)"
)

HSTS_VALUE = "max-age=31536000; includeSubDomains"


def request_is_https() -> bool:
    """HTTPS 요청인지. Apache 가 X-Forwarded-Proto 를 'set'(덮어쓰기)으로 넘깁니다."""
    try:
        if request.is_secure:
            return True
    except Exception:
        pass
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def apply_security_headers(response):
    """Flask Response 에 보안 헤더를 붙입니다 (after_request 에서 호출)."""
    headers = response.headers
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "SAMEORIGIN"
    headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    headers["Permissions-Policy"] = PERMISSIONS_POLICY
    headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    if request_is_https():
        headers["Strict-Transport-Security"] = HSTS_VALUE
    # 라우트·미들웨어가 Server 헤더를 남겼다면 지웁니다
    # (Werkzeug 개발 서버는 HTTP 계층에서 따로 붙입니다 → harden_wsgi_server)
    headers.pop("Server", None)
    return response


def register_security_headers(app):
    """모든 응답에 보안 헤더를 붙이도록 app.after_request 에 등록합니다."""
    app.after_request(apply_security_headers)
    return app


def _send_response_without_server(self, code, message=None):
    """http.server.BaseHTTPRequestHandler.send_response 와 같지만 Server 헤더(버전)를 보내지 않습니다."""
    self.log_request(code)
    self.send_response_only(code, message)
    self.send_header("Date", self.date_time_string())


def harden_wsgi_server():
    """Werkzeug 개발 서버가 응답에 붙이는 `Server: Werkzeug/x.y.z Python/x.y` 헤더를 없앱니다.

    WSGIRequestHandler.server_version 은 self.server._server_version 을 읽는 property 라서
    클래스 속성을 빈 문자열로 덮어쓰고(SERVER_SOFTWARE 에도 버전이 안 들어감), HTTP 계층에서
    Server 헤더를 쓰는 BaseHTTPRequestHandler.send_response 를 Date 헤더만 남기도록 바꿉니다.
    여러 번 불러도 안전합니다. 성공하면 True.
    """
    try:
        from werkzeug.serving import WSGIRequestHandler
    except Exception:
        return False
    try:
        WSGIRequestHandler.server_version = ""
        WSGIRequestHandler.sys_version = ""
        WSGIRequestHandler.send_response = _send_response_without_server
        return True
    except Exception:
        return False
