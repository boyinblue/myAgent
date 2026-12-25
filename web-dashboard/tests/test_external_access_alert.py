#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🌐 외부 접속 시도 텔레그램 알림(1시간 묶음) 회귀 테스트

- 사설 IP 무시, 외부 IP 감지(remote_addr / X-Forwarded-For / X-Real-IP)
- 정적 리소스·헬스체크 제외
- unauth_only vs all_external
- 묶음 집계·요약 포맷, 0건이면 미발송, 최대 IP 수 제한
- 토큰 미설정 시 조용히 스킵, 텔레그램 발송 요청 형식
- 설정 API 권한(401/403)·기본값·검증 400·원자적 저장
- 주기 발송 데몬 스레드 시작/정지
- 관리자 HTML 에만 설정 UI 노출

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import external_access as ea  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
EXTERNAL_IP = "203.0.113.10"


def write_config(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def base_config(**alert):
    cfg = {
        "photo_ai": {"base_url": "http://192.168.0.52:8770/v1"},
        "log_level": "INFO",
    }
    if alert:
        cfg[ea.SECTION] = alert
    return cfg


class ExternalAlertTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        write_config(self.cfg_path, base_config())
        p = mock.patch.object(ea, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        os.environ.pop("MYAGENT_DISK_BROWSE_ROOT", None)
        ea.clear_pending()
        ea.stop_flusher()
        self.addCleanup(ea.clear_pending)
        self.addCleanup(ea.stop_flusher)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["role"] = "admin"
            else:
                sess.pop("admin_authenticated", None)
                sess["role"] = "user"

    def call(self, method, path, remote_addr=EXTERNAL_IP, headers=None, **kw):
        return getattr(self.client, method)(
            path, headers=headers or {}, environ_base={"REMOTE_ADDR": remote_addr}, **kw)

    def raw_config(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))

    def flush_text(self):
        sent = []
        result = ea.flush_pending(sender=lambda text: sent.append(text) or True)
        return result, sent


class ExternalIpClassificationTest(unittest.TestCase):
    def test_internal_addresses(self):
        for ip in ("127.0.0.1", "10.0.0.5", "10.255.255.254", "172.16.0.1", "172.31.255.254",
                   "192.168.0.55", "192.168.255.1", "::1", "fd12:3456::1", "fe80::1",
                   "::ffff:192.168.0.7", "[::1]"):
            with self.subTest(ip=ip):
                self.assertTrue(ea.is_internal_ip(ip))

    def test_external_addresses(self):
        for ip in ("8.8.8.8", "1.1.1.1", "203.0.113.10", "198.51.100.7", "172.32.0.1",
                   "2001:4860:4860::8888", "::ffff:8.8.8.8"):
            with self.subTest(ip=ip):
                self.assertFalse(ea.is_internal_ip(ip))

    def test_tailscale_is_external_by_default_and_optionally_internal(self):
        self.assertFalse(ea.is_internal_ip("100.64.0.10"))
        self.assertFalse(ea.is_internal_ip("100.127.255.254"))
        self.assertTrue(ea.is_internal_ip("100.64.0.10", trust_tailscale=True))
        # 100.128.0.0 은 Tailscale 대역이 아님
        self.assertFalse(ea.is_internal_ip("100.128.0.1", trust_tailscale=True))

    def test_unparseable_is_not_internal(self):
        self.assertFalse(ea.is_internal_ip("not-an-ip"))
        self.assertFalse(ea.is_internal_ip(None))
        self.assertFalse(ea.is_internal_ip(""))


class ExternalAlertRecordingTest(ExternalAlertTestBase):
    def test_private_and_loopback_requests_are_ignored(self):
        logout(self.client)
        for addr in ("192.168.0.55", "10.1.2.3", "127.0.0.1"):
            self.call("get", "/api/photos", remote_addr=addr)
        # Apache 경유 집 LAN: 루프백 peer + 사설 X-Forwarded-For
        self.call("get", "/api/photos", remote_addr="127.0.0.1",
                  headers={"X-Forwarded-For": "192.168.0.55"})
        self.assertEqual(ea.pending_count(), 0)
        self.assertIsNone(ea.flush_pending(sender=lambda t: True))

    def test_external_unauthenticated_request_is_recorded(self):
        logout(self.client)
        resp = self.call("get", "/api/photos")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(ea.pending_count(), 1)
        result, sent = self.flush_text()
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["sent"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].splitlines()[0], "🌐 외부 접속 시도 감지 (최근 1시간, 총 1건)")
        self.assertIn(f"- {EXTERNAL_IP} (1건) · /api/photos (401)", sent[0])

    def test_external_ip_from_forwarded_headers(self):
        logout(self.client)
        # ngrok → Flask: 루프백 peer + X-Forwarded-For 공인 IP
        self.call("get", "/api/photos", remote_addr="127.0.0.1",
                  headers={"X-Forwarded-For": EXTERNAL_IP})
        # ngrok → Apache 처럼 사설 프록시가 한 줄 더 붙은 경우에도 외부 IP 를 찾음
        self.call("get", "/api/photos", remote_addr="127.0.0.1",
                  headers={"X-Forwarded-For": "198.51.100.7, 127.0.0.1"})
        # X-Real-IP 만 있는 경우
        self.call("get", "/api/photos", remote_addr="127.0.0.1",
                  headers={"X-Real-IP": "192.0.2.44"})
        result, sent = self.flush_text()
        self.assertEqual(result["count"], 3)
        text = sent[0]
        self.assertIn(f"{EXTERNAL_IP} (1건)", text)
        self.assertIn("198.51.100.7 (1건)", text)
        self.assertIn("192.0.2.44 (1건)", text)
        self.assertNotIn("127.0.0.1", text)

    def test_static_and_healthcheck_are_excluded(self):
        logout(self.client)
        for path in ("/static/backup.js", "/static/dashboard.css", "/favicon.ico",
                     "/apple-touch-icon.png", "/api/health"):
            with self.subTest(path=path):
                self.call("get", path)
        self.assertEqual(ea.pending_count(), 0)

    def test_unauth_only_skips_authenticated_owner_requests(self):
        # 로그인한 사용자(세진 님)가 밖에서 쓰는 정상 요청은 도배하지 않습니다
        login_viewer(self.client)
        resp = self.call("get", "/api/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ea.pending_count(), 0)

    def test_common_visits_are_not_alerted_but_stay_in_history(self):
        logout(self.client)
        with mock.patch.object(ea.access_log, "record_event") as history:
            for path in ("/", "/robots.txt", "/.well-known/security.txt"):
                self.call("get", path)
            self.call("head", "/")
            self.assertEqual(ea.pending_count(), 0)
            self.assertEqual(history.call_count, 4)
            # 흔한 경로라도 읽기가 아니거나, 흔하지 않은 경로면 알림
            self.assertEqual(self.call("post", "/").status_code, 405)
            self.call("get", "/owa/auth/logon.aspx")
            self.assertEqual(ea.pending_count(), 2)
            write_config(self.cfg_path, base_config(mode="all_external"))
            self.call("get", "/")
            self.assertEqual(ea.pending_count(), 3)

    def test_unauth_only_records_blocked_and_login_attempts(self):
        # 로그인 시도(실패 401) — ngrok 처럼 루프백 프록시 + HTTPS 헤더 뒤의 외부 클라이언트
        logout(self.client)
        resp = self.call("post", "/api/auth/login", remote_addr="127.0.0.1",
                         headers={"X-Forwarded-For": EXTERNAL_IP, "X-Forwarded-Proto": "https"},
                         json={"username": "tester", "password": "wrong-password"})
        self.assertEqual(resp.status_code, 401)
        self.assertGreaterEqual(ea.pending_count(), 1)
        _, sent = self.flush_text()
        self.assertIn(f"- {EXTERNAL_IP} (1건) · /api/auth/login (401)", sent[0])

        ea.clear_pending()
        # 로그인은 했지만 비관리자가 관리자 API 호출 → 403 기록
        login_viewer(self.client)
        self.make_admin(False)
        resp = self.call("put", "/api/backup/config", json={"enabled": False})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(ea.pending_count(), 1)
        result, sent = self.flush_text()
        self.assertIn("/api/backup/config (403)", sent[0])

    def test_all_external_mode_records_every_external_request(self):
        write_config(self.cfg_path, base_config(enabled=True, interval_seconds=60, mode="all_external"))
        login_viewer(self.client)
        resp = self.call("get", "/api/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ea.pending_count(), 1)
        # 내부는 여전히 무시, 정적은 여전히 제외
        self.call("get", "/api/auth/me", remote_addr="192.168.0.55")
        static = self.call("get", "/static/backup.js")
        static.close()
        self.assertEqual(ea.pending_count(), 1)

    def test_disabled_config_records_nothing(self):
        write_config(self.cfg_path, base_config(enabled=False))
        logout(self.client)
        self.call("get", "/api/photos")
        self.assertEqual(ea.pending_count(), 0)

    def test_tailscale_option(self):
        write_config(self.cfg_path, base_config(trust_tailscale=True))
        logout(self.client)
        self.call("get", "/api/photos", remote_addr="100.64.0.10")
        self.assertEqual(ea.pending_count(), 0)
        write_config(self.cfg_path, base_config(trust_tailscale=False))
        self.call("get", "/api/photos", remote_addr="100.64.0.10")
        self.assertEqual(ea.pending_count(), 1)


class ExternalAlertSummaryTest(ExternalAlertTestBase):
    def test_zero_events_does_not_send(self):
        called = []
        self.assertIsNone(ea.flush_pending(sender=lambda text: called.append(text) or True))
        self.assertEqual(called, [])

    def test_summary_format_groups_by_ip_and_path(self):
        ea.record_attempt("1.2.3.4", "/login", 401)
        ea.record_attempt("1.2.3.4", "/login", 401)
        ea.record_attempt("1.2.3.4", "/admin", 404)
        ea.record_attempt("5.6.7.8", "/api/photos", 403)
        result, sent = self.flush_text()
        self.assertEqual(result["count"], 4)
        self.assertEqual(len(sent), 1)
        lines = sent[0].splitlines()
        self.assertEqual(lines[0], "🌐 외부 접속 시도 감지 (최근 1시간, 총 4건)")
        self.assertEqual(lines[1], "- 1.2.3.4 (3건) · /login (401), /admin (404)")
        self.assertEqual(lines[2], "- 5.6.7.8 (1건) · /api/photos (403)")
        # 발송 후 버퍼는 비워지고 같은 기록으로 다시 보내지 않습니다
        self.assertEqual(ea.pending_count(), 0)
        self.assertIsNone(ea.flush_pending(sender=lambda t: True))

    def test_summary_caps_ip_count_and_adds_rest_line(self):
        for i in range(12):
            ea.record_attempt(f"198.51.100.{i + 1}", "/admin", 404)
        result, sent = self.flush_text()
        self.assertEqual(result["count"], 12)
        lines = sent[0].splitlines()
        self.assertEqual(lines[0], "🌐 외부 접속 시도 감지 (최근 1시간, 총 12건)")
        ip_lines = [line for line in lines[1:] if line.startswith("- ") and "외 " not in line]
        self.assertEqual(len(ip_lines), ea.MAX_IPS)
        self.assertEqual(lines[-1], "- 외 4개 IP")

    def test_summary_window_label_follows_interval(self):
        ea.record_attempt("1.2.3.4", "/", 200)
        sent = []
        result = ea.flush_pending(sender=lambda t: sent.append(t) or True, window_seconds=120)
        self.assertEqual(result["count"], 1)
        self.assertTrue(sent[0].startswith("🌐 외부 접속 시도 감지 (최근 2분, 총 1건)"))
        ea.record_attempt("1.2.3.4", "/", 200)
        sent = []
        ea.flush_pending(sender=lambda t: sent.append(t) or True, window_seconds=30)
        self.assertTrue(sent[0].startswith("🌐 외부 접속 시도 감지 (최근 30초, 총 1건)"))

    def test_missing_telegram_token_skips_silently(self):
        ea.record_attempt("1.2.3.4", "/admin", 404)
        with mock.patch.object(ea.urllib.request, "urlopen") as urlopen:
            result = ea.flush_pending()
            urlopen.assert_not_called()
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["sent"])
        self.assertIn("1.2.3.4 (1건)", result["text"])
        self.assertEqual(ea.pending_count(), 0)
        self.assertFalse(ea.send_telegram("hello"))

    def test_send_telegram_posts_to_bot_api(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST-TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "99999"
        ea.record_attempt("1.2.3.4", "/admin", 404)
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=10):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResp()

        with mock.patch.object(ea.urllib.request, "urlopen", side_effect=fake_urlopen) as urlopen:
            result = ea.flush_pending()
        self.assertTrue(result["sent"])
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(captured["url"], "https://api.telegram.org/bot123456:TEST-TOKEN/sendMessage")
        self.assertEqual(captured["body"]["chat_id"], "99999")
        self.assertIn("🌐 외부 접속 시도 감지 (최근 1시간, 총 1건)", captured["body"]["text"])

        # API 가 실패해도 예외를 던지지 않고 sent=False
        ea.record_attempt("1.2.3.4", "/admin", 404)
        with mock.patch.object(ea.urllib.request, "urlopen", side_effect=OSError("network down")):
            result = ea.flush_pending()
        self.assertFalse(result["sent"])


class ExternalAlertConfigApiTest(ExternalAlertTestBase):
    def test_permissions(self):
        logout(self.client)
        for method in ("get", "put"):
            resp = getattr(self.client, method)("/api/external-alert/config", json={} if method == "put" else None)
            self.assertEqual(resp.status_code, 401)
            self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        resp = self.client.get("/api/external-alert/config")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual((resp.get_json() or {}).get("error"), ADMIN_ERROR)
        resp = self.client.put("/api/external-alert/config", json={"enabled": False})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertNotIn(ea.SECTION, self.raw_config())

    def test_admin_get_defaults_and_telegram_status(self):
        self.make_admin(True)
        resp = self.call("get", "/api/external-alert/config", remote_addr="127.0.0.1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["config"], ea.DEFAULTS)
        self.assertEqual(data["defaults"], ea.DEFAULTS)
        self.assertEqual(data["modes"], ["unauth_only", "all_external"])
        self.assertFalse(data["telegram_configured"])
        self.assertEqual(data["pending"], 0)

        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST-TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "99999"
        resp = self.call("get", "/api/external-alert/config", remote_addr="127.0.0.1")
        self.assertTrue(resp.get_json()["telegram_configured"])

    def test_admin_put_saves_config_and_applies_immediately(self):
        self.make_admin(True)
        resp = self.call("put", "/api/external-alert/config", remote_addr="127.0.0.1",
                         json={"enabled": False, "interval_seconds": 120, "mode": "all_external"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["config"]["enabled"], False)
        self.assertEqual(data["config"]["interval_seconds"], 120)
        self.assertEqual(data["config"]["mode"], "all_external")
        raw = self.raw_config()
        self.assertEqual(raw[ea.SECTION]["interval_seconds"], 120)
        self.assertEqual(raw[ea.SECTION]["mode"], "all_external")
        # 다른 설정은 유지
        self.assertEqual(raw["photo_ai"], base_config()["photo_ai"])
        self.assertEqual(raw["log_level"], "INFO")

        # 부분 저장: 저장돼 있던 나머지 항목은 유지
        resp = self.call("put", "/api/external-alert/config", remote_addr="127.0.0.1",
                         json={"interval_seconds": 30})
        self.assertEqual(resp.status_code, 200)
        cfg = resp.get_json()["config"]
        self.assertEqual(cfg["interval_seconds"], 30)
        self.assertEqual(cfg["mode"], "all_external")
        self.assertEqual(cfg["enabled"], False)

        # 바로 반영: enabled=false 로 바꾼 뒤 외부 요청은 기록되지 않음
        logout(self.client)
        self.call("get", "/api/photos")
        self.assertEqual(ea.pending_count(), 0)

        # 다시 enabled=true 로 바꾸면 기록
        login_viewer(self.client)
        self.make_admin(True)
        self.call("put", "/api/external-alert/config", remote_addr="127.0.0.1", json={"enabled": True})
        logout(self.client)
        self.call("get", "/api/photos")
        self.assertEqual(ea.pending_count(), 1)

    def test_invalid_config_returns_400_and_keeps_file(self):
        self.make_admin(True)
        before = self.cfg_path.read_text(encoding="utf-8")
        bad_payloads = [
            {"interval_seconds": 9}, {"interval_seconds": 3601}, {"interval_seconds": "abc"},
            {"interval_seconds": True}, {"interval_seconds": None}, {"interval_seconds": 60.5},
            {"mode": "bogus"}, {"mode": ""}, {"unknown": 1},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                resp = self.call("put", "/api/external-alert/config", remote_addr="127.0.0.1", json=bad)
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "invalid_config")
                self.assertTrue(data.get("error"))
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)
        for body in ([], "text", 7):
            resp = self.call("put", "/api/external-alert/config", remote_addr="127.0.0.1", json=body)
            self.assertEqual(resp.status_code, 400)

    def test_invalid_stored_values_fall_back_to_defaults(self):
        write_config(self.cfg_path, base_config(enabled="yes", interval_seconds=1, mode="nope",
                                              trust_tailscale="true"))
        self.make_admin(True)
        resp = self.call("get", "/api/external-alert/config", remote_addr="127.0.0.1")
        self.assertEqual(resp.status_code, 200)
        cfg = resp.get_json()["config"]
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["interval_seconds"], ea.DEFAULTS["interval_seconds"])
        self.assertEqual(cfg["mode"], "unauth_only")
        self.assertTrue(cfg["trust_tailscale"])


class ExternalAlertFlusherThreadTest(ExternalAlertTestBase):
    def test_start_flusher_is_idempotent_and_flushes_periodically(self):
        called = threading.Event()
        cfg = {"enabled": True, "interval_seconds": 0.05, "mode": "unauth_only", "trust_tailscale": False}
        with mock.patch.object(ea, "load_config", return_value=cfg), \
                mock.patch.object(ea, "flush_pending", side_effect=lambda *a, **k: called.set()) as flush:
            first = ea.start_flusher()
            second = ea.start_flusher()
            self.assertIs(first, second)
            self.assertTrue(ea.is_flusher_running())
            self.assertTrue(called.wait(3.0), "주기 발송 스레드가 flush_pending 을 부르지 않았습니다")
            ea.stop_flusher()
            self.assertFalse(ea.is_flusher_running())
            self.assertGreaterEqual(flush.call_count, 1)

    def test_restart_keeps_pending_and_window_start(self):
        started = time.time() - 1800
        ea._window["start"] = started
        ea.record_attempt("1.2.3.4", "/admin", 404)
        ea._save_state()
        ea.clear_pending()   # 재시작으로 메모리가 비워진 상황
        with mock.patch.object(ea, "flush_pending") as flush:
            ea.start_flusher()
            time.sleep(0.1)
            ea.stop_flusher()
            flush.assert_not_called()   # 30분 지났으니 아직 보낼 때가 아님
        self.assertEqual(ea.pending_count(), 1)
        self.assertAlmostEqual(ea._window["start"], started, places=2)

    def test_overdue_window_is_sent_right_after_restart_only_once(self):
        ea._window["start"] = time.time() - 3700
        ea.record_attempt("1.2.3.4", "/admin", 404)
        ea._save_state()
        ea.clear_pending()
        os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "t", "1"
        sent = threading.Event()
        with mock.patch.object(ea, "send_telegram", side_effect=lambda *a, **k: sent.set() or True) as send:
            ea.start_flusher()
            self.assertTrue(sent.wait(3.0))
            time.sleep(0.1)
            ea.stop_flusher()
            ea.start_flusher()   # 다시 재시작해도 같은 요약을 또 보내지 않음
            time.sleep(0.1)
            ea.stop_flusher()
            self.assertEqual(send.call_count, 1)
        self.assertEqual(ea.pending_count(), 0)

    def test_broken_state_file_starts_fresh(self):
        path = ea._state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        ea._load_state()
        self.assertEqual(ea.pending_count(), 0)
        self.assertAlmostEqual(ea._window["start"], time.time(), delta=5)


class ExternalAlertTemplateTest(unittest.TestCase):
    @staticmethod
    def _render(is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            return render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)

    @staticmethod
    def _body_markup(html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_admin_html_has_external_alert_settings_only_for_admin(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        admin_body = self._body_markup(self._render(True))
        for needle in ('id="externalAlertPanel"', 'id="extAlertEnabled"', 'id="extAlertInterval"',
                       'id="extAlertMode"', 'id="extAlertSaveBtn"', "🌐 외부 접속 알림"):
            self.assertIn(needle, admin_body, f"관리자 화면에 {needle} 가 없습니다")
        idx = template.index('id="externalAlertPanel"')
        open_if = template.rfind("{% if is_admin_user %}", 0, idx)
        close_if = template.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if)

        viewer_body = self._body_markup(self._render(False))
        for needle in ('id="externalAlertPanel"', 'id="extAlertEnabled"', "외부 접속 알림"):
            self.assertNotIn(needle, viewer_body)

    def test_backup_js_and_example_config(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        for needle in ("/api/external-alert/config", "extAlertEnabled", "extAlertInterval",
                       "extAlertMode", "extAlertSaveBtn"):
            self.assertIn(needle, js)
        example = json.loads((WEB_DASHBOARD_DIR.parent / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["external_access_alert"], ea.DEFAULTS)


if __name__ == "__main__":
    unittest.main()
