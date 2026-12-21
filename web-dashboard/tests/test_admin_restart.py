#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""관리자 전용 서버 재시작 API · Settings 버튼 배선 테스트

- POST /api/admin/restart: 익명·역할 user 는 403 admin_required,
  관리자는 200 {"ok": true, "message": "서버를 재시작하고 있습니다."} 를 받고 _schedule_restart() 를 부릅니다.
- 테스트는 _schedule_restart() 를 mock 해 실제 재시작을 막습니다.
- _run_dashboard_restart(): systemctl 이 없거나 0 이 아닌 코드로 끝나도 예외를 밖으로 던지지 않습니다.
- dashboard.html: #restartServerBtn · 새 커밋 경고 옆 재시작 버튼 · 확인 문구 · /api/admin/status 폴링 뒤 새로고침.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class AdminRestartApiTest(unittest.TestCase):
    def setUp(self):
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.env = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self._sched = mock.patch.object(dashboard_app, "_schedule_restart")
        self.schedule = self._sched.start()
        self.addCleanup(self._sched.stop)

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def set_session(self, **values):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess.update(values)

    def test_anonymous_gets_401_login_required(self):
        self.set_session()
        resp = self.call("post", "/api/admin/restart")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")
        self.schedule.assert_not_called()

    def test_local_mode_without_login_gets_401_login_required(self):
        # 집 LAN(로컬 모드)이라도 로그인을 대신하지 않습니다
        self.set_session()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.call("post", "/api/admin/restart")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")
        self.schedule.assert_not_called()

    def test_local_mode_viewer_without_admin_login_gets_403_admin_required(self):
        self.set_session(authenticated=True, username="viewer")
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.call("post", "/api/admin/restart")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.schedule.assert_not_called()

    def test_role_user_gets_403_admin_required(self):
        self.set_session(authenticated=True, username="viewer", role="user", admin_authenticated=True)
        resp = self.call("post", "/api/admin/restart")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.assertEqual(resp.get_json().get("error"), ADMIN_ERROR)
        self.schedule.assert_not_called()

    def test_admin_gets_200_and_schedules_restart(self):
        self.set_session(authenticated=True, username="admin", role="admin", admin_authenticated=True)
        resp = self.call("post", "/api/admin/restart")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True, "message": "서버를 재시작하고 있습니다."})
        self.schedule.assert_called_once_with()


class RestartRunnerTest(unittest.TestCase):
    def test_missing_systemctl_is_logged_not_raised(self):
        with mock.patch.object(dashboard_app.subprocess, "Popen", side_effect=FileNotFoundError("systemctl")), \
             self.assertLogs(dashboard_app.app.logger, level="ERROR") as logs:
            dashboard_app._run_dashboard_restart()
        self.assertIn("systemctl not found", "\n".join(logs.output))

    def test_nonzero_returncode_is_logged_not_raised(self):
        proc = mock.Mock()
        proc.returncode = 1
        proc.communicate.return_value = ("", "Failed to restart myagent-dashboard.service")
        with mock.patch.object(dashboard_app.subprocess, "Popen", return_value=proc) as popen, \
             self.assertLogs(dashboard_app.app.logger, level="ERROR") as logs:
            dashboard_app._run_dashboard_restart()
        self.assertEqual(popen.call_args[0][0], ["systemctl", "--user", "restart", "myagent-dashboard.service"])
        self.assertIn("Dashboard restart failed", "\n".join(logs.output))

    def test_schedule_restart_uses_daemon_timer_with_short_delay(self):
        scheduled = {}

        class FakeTimer:
            def __init__(self, delay, fn):
                self.delay = delay
                self.fn = fn
                self.daemon = False
                scheduled["timer"] = self

            def start(self):
                scheduled["started"] = True

        with mock.patch.object(dashboard_app.threading, "Timer", FakeTimer):
            dashboard_app._schedule_restart()
        timer = scheduled["timer"]
        self.assertEqual(timer.fn, dashboard_app._run_dashboard_restart)
        self.assertTrue(timer.daemon)
        self.assertTrue(scheduled["started"])
        self.assertAlmostEqual(timer.delay, 0.4)


class RestartTemplateTest(unittest.TestCase):
    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_settings_has_restart_button_and_warning_banner_button(self):
        self.assertIn('id="restartServerBtn"', TEMPLATE)
        self.assertIn("🔄 서버 재시작", TEMPLATE)
        self.assertIn('id="gitWarnRestartBtn"', TEMPLATE)
        render = self._fn("renderServerGit")
        self.assertIn("warnBtn.hidden = !newer", render)   # 새 커밋 경고와 함께 버튼도 보입니다
        self.assertIn("새 커밋 있음", render)

    def test_restart_handler_confirm_admin_send_poll_and_reload(self):
        body = self._fn("restartDashboardServer")
        self.assertIn("confirm('대시보드 서버를 재시작할까요? 몇 초 동안 연결이 끊겼다가 자동으로 돌아옵니다.')", body)
        self.assertIn("adminSend('/api/admin/restart', { method: 'POST' }", body)
        self.assertIn("'재시작 중...'", body)
        self.assertIn("'/api/admin/status'", body)
        self.assertIn("location.reload()", body)
        self.assertIn("1500", body)
        self.assertIn("30000", body)
        self.assertIn("2000", body)

    def test_restart_button_is_admin_only(self):
        idx = TEMPLATE.index('id="restartServerBtn"')
        before = TEMPLATE[:idx]
        self.assertGreater(before.rfind("{% if is_admin_user %}"), before.rfind("{% endif %}"))


if __name__ == "__main__":
    unittest.main()
