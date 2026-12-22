#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 HTTP 보안 헤더 · Server 버전 숨김 회귀 테스트

- `/`(로그인 화면) · `/dashboard` · `/login`(302) · `/api/health` · `/static/*` 응답 헤더
- X-Forwarded-Proto: https 일 때만 Strict-Transport-Security (평문 HTTP·로컬 개발 접속은 미포함)
- Content-Security-Policy 핵심 지시문(object-src 'none' · frame-ancestors 'self' · base-uri 'self' ·
  form-action 'self')과 대시보드가 실제로 쓰는 외부 출처(cdn.jsdelivr.net · https 이미지)
- 권한 격리 401/403(admin_required) · ip_block 403(Forbidden) · 404 오류 응답에도 헤더가 붙는지
- Permissions-Policy(카메라·마이크·위치 차단, 사진 복사용 clipboard-write 허용)
- Werkzeug 개발 서버 Server 헤더(Werkzeug/x.y.z Python/x.y) 숨김 — 실제 HTTP 응답으로 확인

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask, make_response

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import external_access as ea  # noqa: E402
import ip_block  # noqa: E402
import security_headers  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402

LAN = {"REMOTE_ADDR": "127.0.0.1"}
EXTERNAL_IP = "91.148.244.131"
HSTS_EXPECTED = "max-age=31536000; includeSubDomains"


def parse_csp(value):
    """'a x y; b z' → {'a': ['x', 'y'], 'b': ['z']}"""
    directives = {}
    for part in (value or "").split(";"):
        part = part.strip()
        if not part:
            continue
        name, _, sources = part.partition(" ")
        directives[name.lower()] = sources.split()
    return directives


def parse_permissions_policy(value):
    """'camera=(), clipboard-write=(self)' → {'camera': '()', 'clipboard-write': '(self)'}"""
    out = {}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, allowlist = part.partition("=")
        out[name.strip().lower()] = allowlist.strip()
    return out


class SecurityHeadersResponseTest(unittest.TestCase):
    """실제 대시보드 앱(test_client) 응답에 보안 헤더가 붙는지 확인합니다."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()
        logout(self.client)

    def get(self, path, **kw):
        kw.setdefault("environ_base", dict(LAN))
        return self.client.get(path, **kw)

    def assert_common_headers(self, resp):
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        csp = resp.headers.get("Content-Security-Policy") or ""
        self.assertTrue(csp, "Content-Security-Policy 헤더가 없습니다")
        permissions = resp.headers.get("Permissions-Policy") or ""
        self.assertTrue(permissions, "Permissions-Policy 헤더가 없습니다")
        return csp, permissions

    # ---- 로그인 화면(/), 로그인 경로(/login 은 302), API, 페이지, 정적 파일 ----

    def test_login_page_headers_and_csp(self):
        resp = self.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'id="loginForm"', resp.data)
        csp, permissions = self.assert_common_headers(resp)
        directives = parse_csp(csp)

        # 핵심 지시문
        self.assertEqual(directives.get("default-src"), ["'self'"])
        self.assertEqual(directives.get("object-src"), ["'none'"])
        self.assertEqual(directives.get("base-uri"), ["'self'"])
        self.assertEqual(directives.get("frame-ancestors"), ["'self'"])
        self.assertEqual(directives.get("form-action"), ["'self'"])
        self.assertEqual(directives.get("connect-src"), ["'self'"])

        # 대시보드가 실제로 쓰는 인라인 스크립트·스타일과 CDN (Chart.js · Leaflet · Three.js)
        for directive in ("script-src", "style-src"):
            self.assertIn("'self'", directives[directive])
            self.assertIn("'unsafe-inline'", directives[directive])
            self.assertIn("https://cdn.jsdelivr.net", directives[directive])
        # 파비콘 data:image/svg+xml · Leaflet 마커 · OSM 타일 · 외부 글 썸네일(https)
        self.assertIn("'self'", directives["img-src"])
        self.assertIn("data:", directives["img-src"])
        self.assertIn("https:", directives["img-src"])
        self.assertIn("'self'", directives["media-src"])

        policy = parse_permissions_policy(permissions)
        self.assertEqual(policy.get("camera"), "()")
        self.assertEqual(policy.get("microphone"), "()")
        self.assertEqual(policy.get("geolocation"), "()")
        self.assertEqual(policy.get("payment"), "()")
        # 사진 뷰어 이미지 복사(navigator.clipboard.write)는 같은 출처에서 계속 허용
        self.assertEqual(policy.get("clipboard-write"), "(self)")

    def test_login_route_redirect_also_has_headers(self):
        # 로그인 화면은 `/` 이고 `/login` 전용 라우트는 없다 (관문이 `/` 로 되돌리는 302).
        # 리다이렉트 응답에도 보안 헤더가 붙는지 확인합니다.
        resp = self.get("/login")
        self.assertEqual(resp.status_code, 302)
        self.assert_common_headers(resp)

    def test_dashboard_page_and_static_headers(self):
        login_viewer(self.client)
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"text/html", resp.headers.get("Content-Type", "").encode())
        self.assert_common_headers(resp)

        static_resp = self.get("/static/office.js")
        self.assertEqual(static_resp.status_code, 200)
        self.assert_common_headers(static_resp)
        static_resp.close()   # 파일 응답 핸들 정리

    def test_health_api_headers(self):
        login_viewer(self.client)
        saved = dict(dashboard_app._health_cache)
        try:
            with mock.patch.object(dashboard_app, "_check_services",
                                   return_value={"checked_at": "2026-12-22T22:00:00", "services": []}):
                dashboard_app._health_cache["data"] = None
                dashboard_app._health_cache["at"] = 0.0
                resp = self.get("/api/health")
        finally:
            dashboard_app._health_cache.update(saved)
        self.assertEqual(resp.status_code, 200)
        self.assert_common_headers(resp)

    # ---- HSTS: HTTPS 일 때만 ----

    def test_hsts_only_for_https(self):
        plain = self.get("/")
        self.assertIsNone(plain.headers.get("Strict-Transport-Security"))

        forwarded_http = self.get("/", headers={"X-Forwarded-Proto": "http"})
        self.assertIsNone(forwarded_http.headers.get("Strict-Transport-Security"))

        forwarded_https = self.get("/", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(forwarded_https.headers.get("Strict-Transport-Security"), HSTS_EXPECTED)
        self.assert_common_headers(forwarded_https)

        # 실제 HTTPS 스킴(request.is_secure)으로 들어온 요청
        direct_https = self.get("/", base_url="https://localhost")
        self.assertEqual(direct_https.headers.get("Strict-Transport-Security"), HSTS_EXPECTED)

    def test_hsts_not_sent_on_api_plain_http(self):
        login_viewer(self.client)
        resp = self.get("/api/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.headers.get("Strict-Transport-Security"))
        self.assert_common_headers(resp)

    # ---- 권한 격리 401/403 · 404 오류 응답에도 헤더 ----

    def test_login_required_401_has_headers(self):
        resp = self.get("/api/health")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")
        self.assert_common_headers(resp)

    def test_admin_required_403_has_headers(self):
        login_viewer(self.client)   # 비관리자
        resp = self.client.post("/api/admin/restart-service", json={"service": "dashboard"},
                                environ_base=dict(LAN))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assert_common_headers(resp)

    def test_not_found_404_has_headers(self):
        login_viewer(self.client)
        resp = self.get("/api/does-not-exist-xyz")
        self.assertEqual(resp.status_code, 404)
        self.assert_common_headers(resp)

    # ---- 템플릿·JS 가 실제로 불러오는 외부 출처가 CSP 에 들어 있는지 (전수 grep 기준) ----

    def test_csp_covers_dashboard_external_assets(self):
        dashboard_html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        office_js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        self.assertIn("https://cdn.jsdelivr.net/npm/chart.js", dashboard_html)
        self.assertIn("https://cdn.jsdelivr.net/npm/leaflet", dashboard_html)
        self.assertIn("https://tile.openstreetmap.org", dashboard_html)
        self.assertIn("https://cdn.jsdelivr.net/npm/three", office_js)

        directives = parse_csp(security_headers.CONTENT_SECURITY_POLICY)
        self.assertIn("https://cdn.jsdelivr.net", directives["script-src"])
        self.assertIn("https://cdn.jsdelivr.net", directives["style-src"])
        img_sources = directives["img-src"]
        self.assertIn("https:", img_sources)   # OSM 타일(https://tile.openstreetmap.org) · 외부 글 썸네일
        self.assertIn("data:", img_sources)    # 파비콘 data:image/svg+xml · Leaflet 기본 마커


class SecurityHeadersIsoBlockTest(unittest.TestCase):
    """ip_block 이 403 Forbidden 으로 막은 응답에도 보안 헤더가 붙는지 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.cfg_path.write_text(json.dumps({
            "photo_ai": {"base_url": "http://192.168.0.52:8770/v1"},
            "log_level": "INFO",
        }, ensure_ascii=False), encoding="utf-8")
        config_patch = mock.patch.object(ea, "CONFIG_PATH", self.cfg_path)
        config_patch.start()
        self.addCleanup(config_patch.stop)

        env = mock.patch.dict(os.environ, {
            "MYAGENT_IP_BLOCK_PATH": str(Path(self.tmp.name) / "ip_blocks.json"),
            "MYAGENT_ACCESS_LOG_PATH": str(Path(self.tmp.name) / "access_log.json"),
            "DASHBOARD_LOCAL_MODE": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "MYAGENT_CONFIG_PATH"):
            os.environ.pop(key, None)

        notify_patch = mock.patch.object(ip_block, "notify_block_async", side_effect=lambda text: None)
        notify_patch.start()
        self.addCleanup(notify_patch.stop)

        ea.clear_pending()
        ea.stop_flusher()
        self.addCleanup(ea.clear_pending)
        self.addCleanup(ea.stop_flusher)

        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()
        logout(self.client)

    def test_ip_block_403_has_security_headers(self):
        # 외부 IP 가 스캔 경로(/.env)를 부르면 ip_block 이 바로 403 Forbidden 으로 막습니다
        resp = self.client.get("/.env", environ_base={"REMOTE_ADDR": EXTERNAL_IP})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_data(as_text=True), "Forbidden")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertIn("frame-ancestors 'self'", resp.headers.get("Content-Security-Policy", ""))
        self.assertIn("camera=()", resp.headers.get("Permissions-Policy", ""))

        # 차단된 IP 의 재접속(어느 경로든 403)에도 헤더 — X-Forwarded-Proto: https 면 HSTS 포함
        again = self.client.get("/", headers={"X-Forwarded-Proto": "https"},
                                environ_base={"REMOTE_ADDR": EXTERNAL_IP})
        self.assertEqual(again.status_code, 403)
        self.assertEqual(again.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(again.headers.get("Strict-Transport-Security"), HSTS_EXPECTED)


class SecurityHeadersRegistrationTest(unittest.TestCase):
    """독립 Flask 앱에서 after_request 등록·Server 헤더 제거·HSTS 조건을 직접 확인합니다."""

    def setUp(self):
        self.mini = Flask(__name__)
        security_headers.register_security_headers(self.mini)

        @self.mini.route("/hello")
        def hello():
            resp = make_response("hello", 200)
            # 라우트(또는 미들웨어)가 Server 헤더를 남긴 상황을 흉내
            resp.headers["Server"] = "Werkzeug/3.1.9 Python/3.14.4"
            return resp

        self.client = self.mini.test_client()

    def test_headers_applied_and_server_header_removed(self):
        resp = self.client.get("/hello")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertTrue(resp.headers.get("Content-Security-Policy"))
        self.assertTrue(resp.headers.get("Permissions-Policy"))
        self.assertNotIn("Server", resp.headers)
        self.assertNotIn("Werkzeug", " ".join(resp.headers.values()))

    def test_hsts_only_when_https(self):
        self.assertIsNone(self.client.get("/hello").headers.get("Strict-Transport-Security"))
        self.assertIsNone(self.client.get("/hello", headers={"X-Forwarded-Proto": "http"})
                          .headers.get("Strict-Transport-Security"))
        self.assertEqual(self.client.get("/hello", headers={"X-Forwarded-Proto": "https"})
                         .headers.get("Strict-Transport-Security"), HSTS_EXPECTED)
        self.assertEqual(self.client.get("/hello", base_url="https://localhost")
                         .headers.get("Strict-Transport-Security"), HSTS_EXPECTED)

    def test_request_is_https_helper_handles_multiple_proto_values(self):
        with self.mini.test_request_context("/hello", headers={"X-Forwarded-Proto": "https, http"}):
            self.assertTrue(security_headers.request_is_https())
        with self.mini.test_request_context("/hello", headers={"X-Forwarded-Proto": "http"}):
            self.assertFalse(security_headers.request_is_https())


_MISSING = object()


class WsgiServerHeaderTest(unittest.TestCase):
    """Werkzeug 개발 서버의 `Server: Werkzeug/x.y.z Python/x.y` 헤더를 실제 HTTP 응답에서 숨기는지 확인합니다."""

    def setUp(self):
        from werkzeug.serving import WSGIRequestHandler
        self.handler_cls = WSGIRequestHandler
        # 다른 테스트 모듈이 영향받지 않게 원래 클래스 속성을 기억해 두고 addCleanup 으로 되돌립니다
        self._orig = {
            name: self.handler_cls.__dict__.get(name, _MISSING)
            for name in ("server_version", "sys_version", "send_response")
        }
        self.addCleanup(self._restore_handler)

    def _restore_handler(self):
        for name, value in self._orig.items():
            if value is _MISSING:
                if name in self.handler_cls.__dict__:
                    delattr(self.handler_cls, name)
            else:
                setattr(self.handler_cls, name, value)

    def test_harden_wsgi_server_hides_server_header_on_wire(self):
        self.assertTrue(security_headers.harden_wsgi_server())
        self.assertEqual(self.handler_cls.server_version, "")
        self.assertEqual(self.handler_cls.sys_version, "")
        # 여러 번 불러도 안전 (start.py 와 app.py __main__ 이 각각 불러도 문제없게)
        self.assertTrue(security_headers.harden_wsgi_server())

        seen = {}

        def tiny_wsgi(environ, start_response):
            seen["SERVER_SOFTWARE"] = environ.get("SERVER_SOFTWARE")
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        from werkzeug.serving import make_server
        server = make_server("127.0.0.1", 0, tiny_wsgi)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                body = resp.read()
                headers = resp.getheaders()
            finally:
                conn.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()

        self.assertEqual(body, b"ok")
        names = {key.lower() for key, _ in headers}
        self.assertNotIn("server", names)
        joined = " ".join(f"{key}: {value}" for key, value in headers)
        self.assertNotIn("Werkzeug", joined)
        self.assertNotIn("Python/", joined)
        self.assertIn("date", names)
        self.assertEqual(seen.get("SERVER_SOFTWARE"), "")

    def test_entrypoints_harden_before_running_server(self):
        start_text = (WEB_DASHBOARD_DIR / "start.py").read_text(encoding="utf-8")
        self.assertIn("harden_wsgi_server()", start_text)
        self.assertLess(start_text.index("harden_wsgi_server()"), start_text.index("dashboard_app.app.run("))

        app_text = (WEB_DASHBOARD_DIR / "app.py").read_text(encoding="utf-8")
        main_block = app_text.split("if __name__ == '__main__':", 1)[1]
        self.assertIn("security_headers.harden_wsgi_server()", main_block)
        self.assertLess(main_block.index("harden_wsgi_server()"), main_block.index("app.run("))

    def test_dashboard_app_has_security_headers_after_request_registered(self):
        # 대시보드 앱의 after_request 목록에 apply_security_headers 가 들어 있는지
        self.assertIn(security_headers.apply_security_headers, dashboard_app.app.after_request_funcs[None])


if __name__ == "__main__":
    unittest.main()
