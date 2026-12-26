#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👥 일반 사용자 화면 정리(서버·관리 영역 숨김) + 🔔 관리자 알림 토스트 회귀 테스트

1) 일반 사용자 화면: 사무실·디스크 상태·서비스 헬스체크·라즈베리파이 온도/메트릭 섹션·설정 타일이
   렌더 HTML 에서 완전히 빠집니다 (관리자 HTML 에는 그대로 있고, 관리자 전용 토스트도 함께 나옵니다).
2) 관리자 알림: GET /api/admin/notifications (비로그인 401, 비관리자 403, 관리자 200) 이
   실제 기록·캐시(외부 스캔 차단 · 잠금 계정 · 미처리 VOC · Pi 온도/쓰로틀 · 디스크 · 백업 실패/지연)만 읽습니다.
3) 토스트: 관리자 HTML 에만 우측 하단 스택·스타일·스크립트가 있고, 일반 사용자 HTML 에는
   컨테이너·폴링 코드·'admin/notifications' 문자열이 0건입니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_admin_ui_visibility_and_notifications.py' -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import access_log  # noqa: E402
import admin_notifications  # noqa: E402
import disk_backup  # noqa: E402
import drive_backup  # noqa: E402
import office  # noqa: E402
import photos  # noqa: E402
import pi_metrics  # noqa: E402
import users  # noqa: E402
import voc  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
TOAST_JS = (WEB_DASHBOARD_DIR / "static" / "admin_notifications.js").read_text(encoding="utf-8")

ADMIN_MARKERS = (
    'id="officeStage"', 'id="officeSummary"', 'id="officeStaff"', 'id="officeAttendance"',
    'id="storageList"', 'id="homeHealth"', 'id="homeHealthSummary"', 'id="homePiMetricsCard"',
    'id="settingsCardHealth"', 'id="settingsCardPiMetrics"',
    'data-settings-target="settingsCardHealth"', 'data-settings-target="settingsCardPiMetrics"',
    'id="adminToastStack"', 'admin/notifications', 'admin_notifications.js',
    '/static/office.js',
)
ADMIN_PHRASES = ("🏢 사무실", "💾 디스크", "🩺 서비스 상태", "🌡️ 라즈베리파이 온도",
                 "사무실", "헬스체크", "라즈베리파이 온도", "서비스 상태")


def _render_dashboard(is_admin):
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


class AdminSectionsVisibilityTest(unittest.TestCase):
    def test_non_admin_html_has_no_admin_sections_or_phrases(self):
        html = _render_dashboard(False)
        for marker in ADMIN_MARKERS:
            self.assertNotIn(marker, html, marker)
        for phrase in ADMIN_PHRASES:
            self.assertNotIn(phrase, html, phrase)

    def test_non_admin_script_does_not_poll_admin_endpoints(self):
        html = _render_dashboard(False)
        script = html.split("<script>\n", 1)[1].split("</script>", 1)[0]
        # 관리자 전용 함수 정의·API 호출·주기 폴링은 아예 내려가지 않습니다
        for needle in ("/api/health/pi-metrics", "/api/health?refresh=1", "function loadHomeHealth",
                       "function loadPiMetrics", "setInterval(() => loadHomeHealth()",
                       "setInterval(() => { if ((isSettingsTabActive() || isDashboardTabActive())"):
            self.assertNotIn(needle, script, needle)
        self.assertIn("if (SERVER_IS_ADMIN) {", script)   # 호출 자리도 관리자 분기 안에만
        body = html.split("</style>")[-1]
        self.assertNotIn("/api/office", body)

    def test_admin_html_keeps_sections_and_gets_toast_container(self):
        html = _render_dashboard(True)
        for marker in ('id="officeStage"', 'id="storageList"', 'id="homeHealth"', 'id="homePiMetricsCard"',
                       'id="settingsCardHealth"', 'id="settingsCardPiMetrics"',
                       'data-settings-target="settingsCardHealth"', 'data-settings-target="settingsCardPiMetrics"',
                       '/static/office.js', '/static/admin_notifications.js'):
            self.assertIn(marker, html, marker)
        self.assertIn('id="adminToastStack"', html)
        self.assertIn("admin_notifications.js", html)
        self.assertIn("position: fixed; right: 16px; bottom: 16px;", html)
        self.assertIn("env(safe-area-inset-bottom", html)   # 모바일 하단 안전 여백
        # 관리자 스크립트만 폴링합니다
        self.assertIn("loadHomeHealth", html)
        self.assertIn("loadPiMetrics", html)

    def test_template_still_wires_today_button_without_special_color(self):
        self.assertNotIn("photo-today-open", TEMPLATE)
        self.assertNotIn("#ecfeff", TEMPLATE)
        self.assertIn('class="photo-mode" id="photoTodayBtn"', TEMPLATE)


class ToastScriptTest(unittest.TestCase):
    def test_toast_script_has_required_behaviour(self):
        for needle in ("/api/admin/notifications", "POLL_MS = 60 * 1000", "document.hidden",
                       "localStorage", "DISMISS_KEY", "모두 닫기", "×", "setTimeout",
                       "openSettingsDetail", "switchTab", "setInterval(poll, POLL_MS)",
                       "visibilitychange"):
            self.assertIn(needle, TOAST_JS, needle)
        # 닫은 id 를 기억하고 새 알림만 띄웁니다
        self.assertIn("dismissed.has(id)", TOAST_JS)
        self.assertIn("live.has(id)", TOAST_JS)
        # CSS: 우측 하단 고정 스택 · z-index · 모바일 390px 대응
        for needle in (".admin-toast-stack", "position: fixed", "right: 16px", "bottom: 16px",
                       "z-index: 1450", "@media (max-width: 480px)", ".admin-toast-close",
                       ".admin-toast-clear"):
            self.assertIn(needle, TEMPLATE, needle)


class NotificationsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.env = {
            "DASHBOARD_LOCAL_MODE": "1",
            "USERS_DB_PATH": str(self.users_db),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def test_unauthenticated_gets_401(self):
        logout(self.client)
        resp = self.call("get", "/api/admin/notifications")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_non_admin_gets_403_admin_required(self):
        users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)
        login_viewer(self.client, "viewer")
        resp = self.call("get", "/api/admin/notifications")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

    def test_admin_gets_real_notifications_list(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()
        fake = [{"id": "x:1", "level": "warning", "icon": "🛡️", "title": "t", "detail": "d",
                 "target": {"tab": "settings", "card": "settingsCardExtAlert"}, "sticky": False}]
        with mock.patch.object(admin_notifications, "collect", return_value=fake):
            resp = self.call("get", "/api/admin/notifications")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["notifications"][0]["id"], "x:1")


class CollectNotificationsTest(unittest.TestCase):
    """collect() 가 실제 기록·캐시만 읽어 알림을 만드는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        # 기본값: 아무 알림도 없는 상태로 맞춥니다
        patches = [
            mock.patch.object(access_log, "LOG_PATH", self.root / "access_log.json"),
            mock.patch.object(voc, "ITEMS_FILE", self.root / "voc_items.json"),
            mock.patch.object(pi_metrics.DEFAULT_STORE, "latest", return_value=None),
            mock.patch.object(office, "_cache", {"at": 0.0, "data": None}),
            mock.patch.object(drive_backup, "current_status", return_value={"state": "idle", "last_backup_at": None}),
            mock.patch.object(disk_backup, "read_status", return_value={}),
            mock.patch.object(photos, "_db", return_value=(None, None)),   # 실제 사진 DB 를 읽지 않게
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def ids(self):
        return [n["id"] for n in admin_notifications.collect(now=self.now)]

    def test_empty_when_no_data(self):
        self.assertEqual(admin_notifications.collect(now=self.now), [])

    def test_recent_scan_blocks_only_last_hour(self):
        access_log.record_event("203.0.113.9", "GET", "/.env", 403, outcome="auto_blocked", now=int(self.now) - 60)
        access_log.record_event("203.0.113.9", "GET", "/wp-admin", 403, outcome="blocked", now=int(self.now) - 120)
        access_log.record_event("198.51.100.1", "GET", "/old", 403, outcome="auto_blocked", now=int(self.now) - 7200)
        items = admin_notifications.collect(now=self.now)
        mine = [n for n in items if n["id"].startswith("scan-block:")]
        self.assertEqual(len(mine), 1)
        self.assertIn("2건", mine[0]["title"])
        self.assertEqual(mine[0]["target"]["card"], "settingsCardExtAlert")
        self.assertIn("203.0.113.9", mine[0]["detail"])

    def test_locked_accounts(self):
        u = users.create_user("sejin", "pw-123456", role="user", db_path=self.root / "users.db")
        conn = sqlite3.connect(self.root / "users.db")
        conn.execute("UPDATE users SET locked_until = ? WHERE id = ?", (time.time() + 600, u["id"]))
        conn.commit()
        conn.close()
        with mock.patch.dict(os.environ, {"USERS_DB_PATH": str(self.root / "users.db")}):
            items = admin_notifications.collect()
        mine = [n for n in items if n["id"].startswith("account-locked:")]
        self.assertEqual(len(mine), 1)
        self.assertIn("sejin", mine[0]["detail"])
        self.assertEqual(mine[0]["target"]["card"], "settingsCardUserAdmin")

    def test_unhandled_voc(self):
        voc.ITEMS_FILE.write_text(json.dumps({"items": [
            {"id": "v1", "title": "사진 화면 느림", "github_status": "failed"},
            {"id": "v2", "title": "이미 이슈 됨", "github_status": "created"},
        ]}, ensure_ascii=False), encoding="utf-8")
        items = admin_notifications.collect(now=self.now)
        mine = [n for n in items if n["id"].startswith("voc-open:")]
        self.assertEqual(len(mine), 1)
        self.assertIn("1건", mine[0]["title"])
        self.assertIn("사진 화면 느림", mine[0]["detail"])
        self.assertEqual(mine[0]["target"]["card"], "settingsCardVoc")

    def test_pi_temp_and_throttle_use_cache_only(self):
        with mock.patch.object(pi_metrics.DEFAULT_STORE, "latest", return_value={"temp_c": 85.0, "throttled_now": True}):
            items = admin_notifications.collect(now=self.now)
        ids = [n["id"] for n in items]
        self.assertTrue(any(i.startswith("pi-temp-hot:") for i in ids))
        self.assertTrue(any(i.startswith("pi-throttle:") for i in ids))
        mine = next(n for n in items if n["id"].startswith("pi-temp-hot:"))
        self.assertIn("85°C", mine["title"])
        # 정상 온도면 알림 없음
        with mock.patch.object(pi_metrics.DEFAULT_STORE, "latest", return_value={"temp_c": 52.0, "throttled_now": False}):
            self.assertEqual(admin_notifications.collect(now=self.now), [])

    def test_disk_warning_uses_fresh_office_cache_only(self):
        data = {"storage": [
            {"name": "SSD", "label": "Data", "configured": True, "connected": False, "total": None, "used": None},
            {"name": "Backup", "label": "Backup", "configured": True, "connected": True, "total": 100, "used": 95},
        ]}
        with mock.patch.object(office, "_cache", {"at": self.now - 10, "data": data}):
            items = admin_notifications.collect(now=self.now)
        ids = [n["id"] for n in items]
        self.assertTrue(any(i.startswith("disk-down:SSD:") for i in ids))
        self.assertTrue(any(i.startswith("disk-full:Backup:") for i in ids))
        # 캐시가 오래됐으면 쓰지 않습니다
        with mock.patch.object(office, "_cache", {"at": self.now - 5000, "data": data}):
            self.assertEqual(admin_notifications.collect(now=self.now), [])

    def test_backup_failures(self):
        with mock.patch.object(drive_backup, "current_status",
                               return_value={"state": "failed", "message": "rclone 오류", "last_backup_at": None}), \
                mock.patch.object(disk_backup, "read_status", return_value={"state": "failed", "message": "복사 실패"}):
            items = admin_notifications.collect(now=self.now)
        ids = [n["id"] for n in items]
        self.assertTrue(any(i.startswith("backup-failed:") for i in ids))
        self.assertTrue(any(i.startswith("disk-backup-failed:") for i in ids))

    def test_stale_backup_reported(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 50 * 3600))
        with mock.patch.object(drive_backup, "current_status",
                               return_value={"state": "idle", "last_backup_at": old}):
            items = admin_notifications.collect(now=self.now)
        self.assertTrue(any(n["id"].startswith("backup-stale:") for n in items))


if __name__ == "__main__":
    unittest.main()
