#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🕘 외부 접속 시도 이력(조회·요약·비우기) 회귀 테스트

- 기록: 평소 미인증 외부 접속(normal) · 스캔 경로 자동 차단(auto_blocked) · 차단 IP 재접속(blocked)
- 내부망·관리자 외부 세션은 기록하지 않음
- 최대 건수(MAX_EVENTS)·30일 보관 정리
- 관리자 API: 조회 필터(outcome · ip · limit), IP별 요약(횟수·최근 시각·경로·차단 여부), 비우기(IP 하나/전체)
- 권한(401/403)과 HTML 격리(비관리자 0건)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import access_log  # noqa: E402
import external_access as ea  # noqa: E402
import ip_block  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
SCAN_IP = "91.148.244.131"
OTHER_IP = "203.0.113.10"


def write_config(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def base_config():
    return {
        "photo_ai": {"base_url": "http://192.168.0.52:8770/v1"},
        "log_level": "INFO",
    }


class AccessHistoryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.state_path = Path(self.tmp.name) / "ip_blocks.json"
        self.log_path = Path(self.tmp.name) / "access_log.json"
        write_config(self.cfg_path, base_config())
        config_patch = mock.patch.object(ea, "CONFIG_PATH", self.cfg_path)
        config_patch.start()
        self.addCleanup(config_patch.stop)

        env = mock.patch.dict(os.environ, {
            "MYAGENT_IP_BLOCK_PATH": str(self.state_path),
            "MYAGENT_ACCESS_LOG_PATH": str(self.log_path),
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

    def call(self, method, path, remote_addr=OTHER_IP, headers=None, **kw):
        return getattr(self.client, method)(
            path, headers=headers or {}, environ_base={"REMOTE_ADDR": remote_addr}, **kw)


class AccessHistoryRecordingTest(AccessHistoryTestBase):
    def test_normal_unauth_attempts_are_recorded(self):
        logout(self.client)
        resp = self.call("get", "/api/photos", headers={"User-Agent": "curl/8.5.0"})
        self.assertEqual(resp.status_code, 401)
        resp = self.call("get", "/", headers={"User-Agent": "Mozilla/5.0"})
        self.assertEqual(resp.status_code, 200)
        events = access_log.load_events()
        self.assertEqual(len(events), 2)
        first = events[0]
        self.assertEqual(first["ip"], OTHER_IP)
        self.assertEqual(first["method"], "GET")
        self.assertEqual(first["path"], "/api/photos")
        self.assertEqual(first["status_code"], 401)
        self.assertEqual(first["outcome"], "normal")
        self.assertEqual(first["user_agent"], "curl/8.5.0")
        self.assertEqual(events[1]["path"], "/")

    def test_login_attempt_is_recorded_with_note(self):
        logout(self.client)
        # ngrok 처럼 루프백 프록시 + HTTPS 헤더 뒤의 외부 클라이언트
        resp = self.call("post", "/api/auth/login", remote_addr="127.0.0.1",
                         headers={"X-Forwarded-For": OTHER_IP, "X-Forwarded-Proto": "https"},
                         json={"username": "tester", "password": "wrong-password"})
        self.assertEqual(resp.status_code, 401)
        events = access_log.load_events()
        self.assertTrue(events)
        self.assertEqual(events[-1]["path"], "/api/auth/login")
        self.assertEqual(events[-1]["outcome"], "normal")
        self.assertEqual(events[-1]["method"], "POST")
        self.assertEqual(events[-1]["note"], "로그인 시도")

    def test_auto_block_and_blocked_repeat_are_recorded(self):
        logout(self.client)
        resp = self.call("get", "/.env", remote_addr=SCAN_IP, headers={"User-Agent": "Mozilla/5.0 (compatible; scan)"})
        self.assertEqual(resp.status_code, 403)
        resp = self.call("get", "/", remote_addr=SCAN_IP)
        self.assertEqual(resp.status_code, 403)
        resp = self.call("get", "/api/photos", remote_addr=SCAN_IP)
        self.assertEqual(resp.status_code, 403)

        events = access_log.load_events()
        self.assertEqual([e["outcome"] for e in events], ["auto_blocked", "blocked", "blocked"])
        self.assertEqual(events[0]["path"], "/.env")
        self.assertEqual(events[0]["status_code"], 403)
        self.assertIn("스캔 경로", events[0]["note"])
        self.assertEqual(events[0]["user_agent"], "Mozilla/5.0 (compatible; scan)")
        self.assertEqual(events[1]["path"], "/")
        self.assertIn("차단 목록 일치", events[1]["note"])
        self.assertEqual(events[2]["path"], "/api/photos")
        # 자동 차단·차단 요청은 1분 요약 버퍼에 쌓이지 않음
        self.assertEqual(ea.pending_count(), 0)

    def test_internal_and_admin_requests_are_not_recorded(self):
        logout(self.client)
        for addr in ("192.168.0.55", "127.0.0.1", "10.1.2.3"):
            self.call("get", "/api/photos", remote_addr=addr)
        self.assertEqual(access_log.load_events(), [])

        # 관리자 로그인 세션의 외부 요청(unauth_only)은 알림·이력 모두 없음
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("get", "/api/auth/me", remote_addr=OTHER_IP)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(access_log.load_events(), [])

    def test_max_events_cap_drops_oldest(self):
        with mock.patch.object(access_log, "MAX_EVENTS", 5):
            base = int(time.time()) - 100
            for i in range(8):
                access_log.record_event(f"198.51.100.{i + 1}", "GET", f"/p{i}", 404,
                                        now=base + i)
            events = access_log.load_events()
        self.assertEqual(len(events), 5)
        self.assertEqual([e["path"] for e in events], ["/p3", "/p4", "/p5", "/p6", "/p7"])
        saved = json.loads(self.log_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["events"]), 5)
        self.assertEqual(access_log.MAX_EVENTS, 500)

    def test_events_older_than_retention_are_pruned(self):
        now = int(time.time())
        self.log_path.write_text(json.dumps({"events": [
            {"ts": now - 40 * 86400, "ip": "198.51.100.1", "method": "GET", "path": "/old",
             "status_code": 401, "outcome": "normal"},
            {"ts": now - 100, "ip": "198.51.100.2", "method": "GET", "path": "/new",
             "status_code": 401, "outcome": "normal"},
        ]}, ensure_ascii=False), encoding="utf-8")
        events = access_log.load_events(now=now)
        self.assertEqual([e["path"] for e in events], ["/new"])
        saved = json.loads(self.log_path.read_text(encoding="utf-8"))
        self.assertEqual([e["path"] for e in saved["events"]], ["/new"])
        self.assertEqual(access_log.RETENTION_SECONDS, 30 * 24 * 3600)

    def test_history_is_recorded_even_when_alert_toggle_is_off(self):
        write_config(self.cfg_path, {"photo_ai": {}, "external_access_alert": {"enabled": False}})
        logout(self.client)
        resp = self.call("get", "/api/photos")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(ea.pending_count(), 0)   # 1분 요약 알림은 끔
        events = access_log.load_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "normal")

    def test_record_failure_never_breaks_request(self):
        # 저장 경로가 디렉터리라 쓰기가 실패해도 요청은 정상 처리(401)돼야 합니다
        bad_dir = Path(self.tmp.name) / "as_dir"
        bad_dir.mkdir()
        with mock.patch.dict(os.environ, {"MYAGENT_ACCESS_LOG_PATH": str(bad_dir)}):
            logout(self.client)
            resp = self.call("get", "/api/photos")
        self.assertEqual(resp.status_code, 401)


class AccessHistoryApiTest(AccessHistoryTestBase):
    def _seed(self):
        base = int(time.time()) - 500
        access_log.record_event("198.51.100.7", "GET", "/.env", 403, outcome="auto_blocked",
                                user_agent="scanner/1.0", note="스캔 경로 접근: /.env", now=base)
        access_log.record_event("198.51.100.7", "GET", "/", 403, outcome="blocked",
                                note="차단 목록 일치: 198.51.100.7", now=base + 10)
        access_log.record_event("198.51.100.7", "GET", "/", 403, outcome="blocked",
                                note="차단 목록 일치: 198.51.100.7", now=base + 20)
        access_log.record_event("203.0.113.10", "GET", "/api/photos", 401, outcome="normal",
                                user_agent="curl/8", now=base + 30)
        access_log.record_event("203.0.113.10", "POST", "/api/auth/login", 401, outcome="normal",
                                note="로그인 시도", now=base + 40)
        access_log.record_event("203.0.113.10", "GET", "/", 200, outcome="normal", now=base + 50)

    def test_auth_required(self):
        logout(self.client)
        for method, path in (("get", "/api/external-access/history"),
                             ("post", "/api/external-access/history/clear")):
            with self.subTest(path=path, method=method):
                resp = self.call(method, path, remote_addr="127.0.0.1",
                                 json={} if method == "post" else None)
                self.assertEqual(resp.status_code, 401)
                self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        for method, path in (("get", "/api/external-access/history"),
                             ("post", "/api/external-access/history/clear")):
            with self.subTest(path=path, method=method):
                resp = self.call(method, path, remote_addr="127.0.0.1",
                                 json={} if method == "post" else None)
                self.assertEqual(resp.status_code, 403)
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_admin_list_default_shape_and_newest_first(self):
        self._seed()
        self.make_admin(True)
        resp = self.call("get", "/api/external-access/history", remote_addr="127.0.0.1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["count"], 6)
        self.assertEqual(data["total_stored"], 6)
        self.assertEqual(data["limit"], access_log.DEFAULT_LIMIT)
        self.assertEqual([e["path"] for e in data["events"]],
                         ["/", "/api/auth/login", "/api/photos", "/", "/", "/.env"])
        self.assertTrue(all("ts_text" in e and "outcome_label" in e for e in data["events"]))
        self.assertEqual(data["events"][0]["outcome_label"], "허용/미인증")
        self.assertEqual(data["events"][-1]["outcome_label"], "자동 차단")
        self.assertEqual({o["value"] for o in data["outcomes"]},
                         {"all", "normal", "auto_blocked", "blocked"})

    def test_filters_by_outcome_ip_and_limit(self):
        self._seed()
        self.make_admin(True)
        get = lambda qs: self.call("get", "/api/external-access/history?" + qs, remote_addr="127.0.0.1")

        data = get("outcome=normal").get_json()
        self.assertEqual(data["count"], 3)
        self.assertTrue(all(e["outcome"] == "normal" for e in data["events"]))
        data = get("outcome=auto_blocked").get_json()
        self.assertEqual([e["path"] for e in data["events"]], ["/.env"])
        data = get("outcome=blocked").get_json()
        self.assertEqual(data["count"], 2)
        data = get("outcome=all").get_json()
        self.assertEqual(data["count"], 6)

        data = get("ip=198.51").get_json()
        self.assertEqual(data["count"], 3)
        self.assertTrue(all(e["ip"] == "198.51.100.7" for e in data["events"]))
        self.assertEqual([r["ip"] for r in data["summary"]], ["198.51.100.7"])

        data = get("ip=203.0.113.10&outcome=normal&limit=2").get_json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["matched"], 3)
        self.assertEqual([e["path"] for e in data["events"]], ["/", "/api/auth/login"])

        for bad in ("limit=0", "limit=-3", "limit=abc"):
            with self.subTest(bad=bad):
                resp = get(bad)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual((resp.get_json() or {}).get("code"), "invalid_request")
        resp = get("outcome=bogus")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual((resp.get_json() or {}).get("code"), "invalid_filter")

    def test_summary_aggregates_per_ip_and_banned_state(self):
        self._seed()
        ip_block.add_ban("198.51.100.7", hours=24, reason="스캔", source="auto")
        self.make_admin(True)
        data = self.call("get", "/api/external-access/history", remote_addr="127.0.0.1").get_json()
        summary = {row["ip"]: row for row in data["summary"]}
        self.assertEqual(set(summary), {"198.51.100.7", "203.0.113.10"})

        blocked_ip = summary["198.51.100.7"]
        self.assertEqual(blocked_ip["count"], 3)
        self.assertEqual(blocked_ip["outcomes"], {"normal": 0, "auto_blocked": 1, "blocked": 2})
        self.assertEqual(blocked_ip["paths"][0], {"path": "/", "count": 2})
        self.assertIn({"path": "/.env", "count": 1}, blocked_ip["paths"])
        self.assertTrue(blocked_ip["banned"])
        self.assertEqual(blocked_ip["ban_target"], "198.51.100.7")
        self.assertEqual(blocked_ip["last_path"], "/")
        self.assertEqual(blocked_ip["last_outcome"], "blocked")

        normal_ip = summary["203.0.113.10"]
        self.assertEqual(normal_ip["count"], 3)
        self.assertEqual(normal_ip["outcomes"], {"normal": 3, "auto_blocked": 0, "blocked": 0})
        self.assertFalse(normal_ip["banned"])
        self.assertIsNone(normal_ip["ban_target"])
        # 최근 활동 순 정렬 (203.0.113.10 이 더 최근)
        self.assertEqual([row["ip"] for row in data["summary"]], ["203.0.113.10", "198.51.100.7"])

        # 해제하면 요약의 차단 표시가 사라짐
        ip_block.remove_ban("198.51.100.7")
        data = self.call("get", "/api/external-access/history", remote_addr="127.0.0.1").get_json()
        summary = {row["ip"]: row for row in data["summary"]}
        self.assertFalse(summary["198.51.100.7"]["banned"])
        self.assertIsNone(summary["198.51.100.7"]["ban_target"])

    def test_clear_single_ip_and_all(self):
        self._seed()
        self.make_admin(True)
        resp = self.call("post", "/api/external-access/history/clear", remote_addr="127.0.0.1",
                         json={"ip": "198.51.100.7"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["cleared"], 3)
        self.assertEqual(data["total_stored"], 3)
        events = access_log.load_events()
        self.assertEqual({e["ip"] for e in events}, {"203.0.113.10"})

        resp = self.call("post", "/api/external-access/history/clear", remote_addr="127.0.0.1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["cleared"], 3)
        self.assertEqual(data["total_stored"], 0)
        self.assertEqual(access_log.load_events(), [])
        self.assertEqual(self.call("get", "/api/external-access/history",
                                   remote_addr="127.0.0.1").get_json()["count"], 0)

        # 빈 이력에서 비우기는 0건, 잘못된 본문은 400
        resp = self.call("post", "/api/external-access/history/clear", remote_addr="127.0.0.1", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["cleared"], 0)
        for body in ([], "text", 7):
            resp = self.call("post", "/api/external-access/history/clear", remote_addr="127.0.0.1", json=body)
            self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/external-access/history/clear", remote_addr="127.0.0.1",
                         json={"ip": 123})
        self.assertEqual(resp.status_code, 400)


class AccessHistoryTemplateTest(unittest.TestCase):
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

    def test_history_ui_only_for_admin(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        admin_body = self._body_markup(self._render(True))
        for needle in ('id="accessLogPanel"', 'id="accessLogOutcome"', 'id="accessLogIp"',
                       'id="accessLogRefreshBtn"', 'id="accessLogClearBtn"', 'id="accessLogNote"',
                       'id="accessLogSummaryList"', 'id="accessLogDetailList"',
                       'id="accessLogViewSummaryBtn"', 'id="accessLogViewDetailBtn"',
                       "접속 시도 이력", "IP별 요약", "상세 로그", "이력 비우기", "새로고침",
                       "허용·미인증", "자동 차단", "차단됨"):
            self.assertIn(needle, admin_body, f"관리자 화면에 {needle} 가 없습니다")
        # IP 차단 목록 바로 아래에 배치
        self.assertLess(admin_body.index('id="ipBlockList"'), admin_body.index('id="accessLogPanel"'))
        idx = template.index('id="accessLogPanel"')
        open_if = template.rfind("{% if is_admin_user %}", 0, idx)
        close_if = template.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if)

        viewer_body = self._body_markup(self._render(False))
        for needle in ('id="accessLogPanel"', "accessLogOutcome", "접속 시도 이력", "IP별 요약", "이력 비우기"):
            self.assertNotIn(needle, viewer_body, f"비관리자 화면에 {needle} 가 노출됐습니다")

    def test_backup_js_has_history_hooks(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        for needle in ("/api/external-access/history", "/api/external-access/history/clear",
                       "accessLogPanel", "accessLogOutcome", "accessLogIp", "accessLogRefreshBtn",
                       "accessLogClearBtn", "accessLogSummaryList", "accessLogDetailList",
                       "accessLogViewSummaryBtn", "accessLogViewDetailBtn",
                       "data-access-action", "/api/ip-block/add", "/api/ip-block/remove",
                       "window.confirm"):
            self.assertIn(needle, js)


if __name__ == "__main__":
    unittest.main()
