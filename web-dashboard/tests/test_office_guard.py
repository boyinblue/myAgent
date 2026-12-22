#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🛡️ 사무실 10번째 직원 보안관(guard) — 네트워크 보안 담당 테스트

- STAFF 10번째로 보안관 추가 (보안관 · 네트워크 보안 · 🛡️), 프로필 카드·부르기 안내·자리(5×2 마지막 칸)
- 실제 데이터 연동: ip_block(활성 차단·자동 차단 설정) · access_log(최근 24h 시도/차단) ·
  external_access(1분 알림 설정·발송 데몬)
- 상태 판정: 최근 1시간 차단 → 경계(alert) / 활성 차단·감시 가동 → 감시 중(watching) /
  알림·자동 차단 모두 꺼짐 → 대기(idle)
- 권한 격리: 비관리자 응답에는 외부 IP·차단 사유·경로가 없고, 관리자에게만 최근 차단 IP 최대 5건을 내려줍니다.
  캐시(_cache)는 요청자와 무관하게 안전한 요약만 담고, 관리자 요청에만 상세를 붙입니다.
- 팝업(office.js): guardWorkHtml · ⚙️ 외부 접속·차단 설정 열기(data-open-ext-alert) ·
  dashboard.html 의 openExternalAlertSettingsPage() → settingsCardExtAlert 상세 열기.

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_office_guard*" -v
"""

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import access_log  # noqa: E402
import external_access as ea  # noqa: E402
import ip_block  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402

SCAN_IP = "91.148.244.131"


def idle_usb():
    return {
        "available": True, "active": False, "state": "idle", "udid": "", "device_name": "",
        "alias": "", "subfolder": "", "display_name": "", "status_name": "", "connected_name": "",
        "total": 0, "copied": 0, "skipped": 0, "failed": 0, "current_file": "",
        "updated_at": "", "last_error": None, "last_sync_at": None, "dry_run": False,
        "connected": [], "error": None,
    }


def reset_office_state():
    office._handoffs.clear()
    office._handoff_seq = 0
    office._cache["data"] = None
    office._cache["at"] = 0.0
    office.reset_face_progress_cache()
    office._seen_busy.clear()
    office._called.clear()


class GuardTestBase(unittest.TestCase):
    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.state_path = Path(self.tmp.name) / "ip_blocks.json"
        self.log_path = Path(self.tmp.name) / "access_log.json"
        self.write_config({})
        p = mock.patch.object(ea, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {
            "MYAGENT_IP_BLOCK_PATH": str(self.state_path),
            "MYAGENT_ACCESS_LOG_PATH": str(self.log_path),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MYAGENT_CONFIG_PATH", None)
        ea.clear_pending()
        ea.stop_flusher()
        self.addCleanup(ea.clear_pending)
        self.addCleanup(ea.stop_flusher)

        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        for patcher in (
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_medium_connected", return_value=False),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(photo_ai, "current_photo", return_value=None),
            mock.patch.object(office.iphone_usb, "get_porter_usb_status", return_value=idle_usb()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_config(self, data):
        self.cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def config(self, *, auto_block_enabled=True, alert_enabled=True, hours=24):
        return {
            "ip_block": {"auto_block_enabled": auto_block_enabled, "auto_block_hours": hours,
                         "notify_on_block": True},
            "external_access_alert": {"enabled": alert_enabled, "interval_seconds": 60,
                                      "mode": "unauth_only", "trust_tailscale": False},
        }

    def add_ban(self, target, *, source="auto", reason="스캔 경로", hours=24, hit_count=0, ago=0):
        entry, _created = ip_block.add_ban(target, hours=hours, reason=reason, source=source,
                                           hit_count=hit_count, now=int(time.time()) - ago)
        return entry

    def add_event(self, ip, path="/.env", outcome="auto_blocked", ago=60, status_code=403):
        return access_log.record_event(ip, "GET", path, status_code, outcome=outcome,
                                       now=int(time.time()) - int(ago))

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)
                sess.pop("role", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def get_office(self, fresh=True):
        if fresh:
            office._cache["data"] = None
            office._cache["at"] = 0.0
        resp = self.call("get", "/api/office" + ("?fresh=1" if fresh else ""))
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json(), resp

    def guard_entry(self, fresh=True):
        data, _resp = self.get_office(fresh=fresh)
        return {s["key"]: s for s in data["staff"]}["guard"]


class GuardDefinitionTest(GuardTestBase):
    def test_staff_has_ten_with_guard_last(self):
        self.assertEqual(len(office.STAFF), 10)
        self.assertEqual(office.STAFF[-1][:3], ("guard", "보안관", "네트워크 보안"))
        self.assertIn("guard", office.CALLS)
        self.assertIn("guard", office.PROFILES)
        self.assertNotIn("guard", office.THINK_PHOTO)

        data, _resp = self.get_office()
        guard = {s["key"]: s for s in data["staff"]}["guard"]
        self.assertEqual(guard["name"], "보안관")
        self.assertEqual(guard["role"], "네트워크 보안")
        profile = guard["profile"]
        self.assertEqual(profile["avatar"], "🛡️")
        for field in ("avatar", "role", "dept", "bio", "hours", "color"):
            self.assertIsInstance(profile.get(field), str, field)
            self.assertTrue(profile[field].strip(), field)
        self.assertRegex(profile["color"], r"^#[0-9a-fA-F]{6}$")
        self.assertTrue(2 <= len(profile["skills"]) <= 4)
        self.assertIn("외부 접속 감시", profile["skills"])
        colors = [s["profile"]["color"].lower() for s in data["staff"]]
        self.assertEqual(len(colors), len(set(colors)), "직원마다 색이 겹치지 않아야 합니다")
        self.assertNotIn("guard", __import__("staff_hold").KEYS)
        self.assertFalse(guard["holdable"])

    def test_call_message_explains_guard_is_automatic(self):
        started, message = office.CALLS["guard"][0](None)
        self.assertFalse(started)
        self.assertIn("보안관", message)
        self.assertIn("외부 접속", message)
        self.assertIn("설정", message)

    def test_desk_fits_last_slot_of_five_by_two_grid(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        columns = [float(x) for x in re.search(r"const COLUMNS = \[([^\]]+)\]", js).group(1).split(",")]
        rows = [float(x) for x in re.search(r"const ROWS = \[([^\]]+)\]", js).group(1).split(",")]
        keys = [row[0] for row in office.STAFF]
        index = keys.index("guard")
        self.assertEqual((index % len(columns), index // len(columns)), (4, 1))
        self.assertEqual((columns[4], rows[1]), (5.2, 2.5))


class GuardStateTest(GuardTestBase):
    def test_default_monitoring_is_watching(self):
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertEqual((gs["level"], gs["label"]), ("watching", "감시 중"))
        self.assertEqual(guard["state"], "working")
        self.assertIn("감시 중", guard["detail"])
        self.assertIn("활성 차단 0건", guard["detail"])
        self.assertIn("최근 24시간 시도 0건", guard["detail"])
        self.assertTrue(gs["auto_block_enabled"])
        self.assertTrue(gs["alert_enabled"])
        self.assertFalse(gs["is_admin"])
        self.assertNotIn("admin", gs)
        self.assertEqual(gs["counts"], {"active_bans": 0, "auto_bans": 0, "manual_bans": 0,
                                        "recent_1h_blocked": 0, "attempts_24h": 0,
                                        "auto_blocked_24h": 0, "blocked_24h": 0})

    def test_all_off_is_idle_standby(self):
        self.write_config(self.config(auto_block_enabled=False, alert_enabled=False))
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertEqual((gs["level"], gs["label"]), ("idle", "대기"))
        self.assertEqual(guard["detail"], "대기 · 외부 접속 알림·자동 차단 꺼짐")
        self.assertEqual(guard["state"], "off")
        busy, last, detail = office._guard(None)
        self.assertFalse(busy)
        self.assertEqual(last, 0.0)
        self.assertEqual(detail, "대기 · 외부 접속 알림·자동 차단 꺼짐")

    def test_active_ban_makes_watching_with_counts(self):
        self.write_config(self.config(auto_block_enabled=False, alert_enabled=False))
        self.add_ban(SCAN_IP, source="auto", reason="스캔 경로 /.env", hours=24)
        self.add_ban("203.0.113.10", source="manual", reason="반복 스캔", hours=0)
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertEqual(gs["level"], "watching")
        self.assertEqual(guard["state"], "working")
        self.assertEqual(gs["counts"]["active_bans"], 2)
        self.assertEqual(gs["counts"]["auto_bans"], 1)
        self.assertEqual(gs["counts"]["manual_bans"], 1)
        self.assertIn("활성 차단 2건", guard["detail"])

    def test_recent_block_within_one_hour_is_alert_for_admin(self):
        self.write_config(self.config())
        self.add_ban(SCAN_IP, source="auto", reason="스캔 경로 /.env", hours=24)
        self.add_event(SCAN_IP, path="/.env", outcome="auto_blocked", ago=300)
        guard = self.guard_entry()   # 비관리자
        gs = guard["guard_status"]
        self.assertEqual((gs["level"], gs["label"]), ("alert", "경계"))
        self.assertEqual(guard["state"], "working")
        self.assertIn("경계", guard["detail"])
        self.assertIn("최근 1시간 차단 1건", guard["detail"])
        self.assertNotIn(SCAN_IP, guard["detail"])   # 비관리자에게 IP 없음
        self.assertEqual(gs["counts"]["recent_1h_blocked"], 1)
        self.assertEqual(gs["counts"]["auto_blocked_24h"], 1)

        self.make_admin(True)
        admin_guard = self.guard_entry()
        ags = admin_guard["guard_status"]
        self.assertTrue(ags["is_admin"])
        self.assertIn(SCAN_IP, admin_guard["detail"])   # 관리자 목록·말풍선에 최근 IP
        self.assertEqual(ags["admin"]["last_blocked_ip"], SCAN_IP)
        self.assertEqual(ags["admin"]["recent_bans"][0]["target"], SCAN_IP)
        self.assertEqual(ags["admin"]["recent_bans"][0]["source"], "auto")
        self.assertEqual(ags["admin"]["recent_bans"][0]["reason"], "스캔 경로 /.env")
        self.assertEqual(ags["admin"]["recent_blocked"][0]["ip"], SCAN_IP)
        self.assertEqual(ags["admin"]["recent_blocked"][0]["path"], "/.env")
        self.assertEqual(ags["admin"]["recent_blocked"][0]["outcome_label"], "자동 차단")

    def test_old_block_event_is_not_alert_but_inside_24h_counts(self):
        self.write_config(self.config())
        self.add_event(SCAN_IP, path="/.git", outcome="auto_blocked", ago=7200)       # 2시간 전
        self.add_event("203.0.113.77", path="/api/photos", outcome="normal", ago=600)  # 10분 전 시도(차단 아님)
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertEqual(gs["level"], "watching")
        self.assertEqual(gs["counts"]["recent_1h_blocked"], 0)
        self.assertEqual(gs["counts"]["attempts_24h"], 2)
        self.assertEqual(gs["counts"]["auto_blocked_24h"], 1)
        self.assertEqual(gs["counts"]["blocked_24h"], 0)
        self.assertTrue(gs["last_blocked_at"])

    def test_blocked_outcome_and_24h_window(self):
        self.write_config(self.config())
        self.add_event(SCAN_IP, path="/.env", outcome="blocked", ago=60)
        self.add_event("203.0.113.99", path="/.aws", outcome="auto_blocked", ago=30 * 3600)   # 24h 밖
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertEqual(gs["level"], "alert")
        self.assertEqual(gs["counts"]["recent_1h_blocked"], 1)
        self.assertEqual(gs["counts"]["attempts_24h"], 1)
        self.assertEqual(gs["counts"]["blocked_24h"], 1)
        self.assertEqual(gs["counts"]["auto_blocked_24h"], 0)

    def test_admin_bans_limited_to_five_recent(self):
        self.write_config(self.config())
        for i in range(7):
            self.add_ban(f"203.0.113.{10 + i}", source="auto", reason=f"스캔 {i}", hours=24, ago=i)
        self.make_admin(True)
        gs = self.guard_entry()["guard_status"]
        self.assertEqual(gs["counts"]["active_bans"], 7)
        self.assertEqual(len(gs["admin"]["recent_bans"]), 5)
        # 최신 등록 순 (target 정렬은 created_at 내림차순)
        self.assertEqual(gs["admin"]["recent_bans"][0]["target"], "203.0.113.10")

    def test_snapshot_is_safe_when_readers_fail(self):
        self.write_config(self.config())
        with mock.patch.object(ip_block, "list_bans", side_effect=RuntimeError("boom")), \
                mock.patch.object(access_log, "load_events", side_effect=RuntimeError("boom")), \
                mock.patch.object(ea, "load_config", side_effect=RuntimeError("boom")), \
                mock.patch.object(ea, "is_flusher_running", side_effect=RuntimeError("boom")), \
                mock.patch.object(ip_block, "load_config", side_effect=RuntimeError("boom")):
            snap = office._guard_snapshot()
        self.assertIn(snap["level"], ("watching", "idle"))
        self.assertEqual(snap["counts"]["active_bans"], 0)
        self.assertEqual(snap["recent_bans"], [])
        self.assertFalse(snap["alert_running"])


class GuardPrivacyTest(GuardTestBase):
    def setUp(self):
        super().setUp()
        self.write_config(self.config())
        self.add_ban(SCAN_IP, source="auto", reason="스캔 경로 /.env", hours=24)
        self.add_event(SCAN_IP, path="/.env", outcome="auto_blocked", ago=120)

    def test_non_admin_response_has_no_ip_or_admin_details(self):
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertFalse(gs["is_admin"])
        self.assertNotIn("admin", gs)
        _data, resp = self.get_office()
        body = resp.get_data(as_text=True)
        self.assertNotIn(SCAN_IP, body)
        self.assertNotIn("/.env", body)

    def test_admin_response_includes_recent_ip_and_ban_details(self):
        self.make_admin(True)
        guard = self.guard_entry()
        gs = guard["guard_status"]
        self.assertTrue(gs["is_admin"])
        self.assertIn(SCAN_IP, guard["detail"])
        self.assertEqual(gs["admin"]["recent_bans"][0]["target"], SCAN_IP)
        self.assertEqual(gs["admin"]["recent_blocked"][0]["path"], "/.env")

    def test_cache_never_stores_admin_details(self):
        # 관리자 요청이 캐시를 채워도, 캐시에는 IP 가 없어야 하고 뒤이은 비관리자 요청에도 없습니다
        self.make_admin(True)
        admin_guard = self.guard_entry(fresh=True)
        self.assertIn(SCAN_IP, admin_guard["detail"])
        cached = json.dumps(office._cache["data"], ensure_ascii=False)
        self.assertNotIn(SCAN_IP, cached)
        # 같은 캐시를 비관리자가 바로 받아도 안전 (fresh=0, 2초 캐시)
        self.make_admin(False)
        data, resp = self.get_office(fresh=False)
        self.assertNotIn(SCAN_IP, resp.get_data(as_text=True))
        guard = {s["key"]: s for s in data["staff"]}["guard"]
        self.assertFalse(guard["guard_status"]["is_admin"])
        self.assertNotIn("admin", guard["guard_status"])
        # 반대로 비관리자가 캐시를 채운 뒤 관리자가 요청하면 관리자에게만 상세가 붙습니다
        office._cache["data"] = None
        office._cache["at"] = 0.0
        _data, resp = self.get_office(fresh=False)   # 비관리자가 캐시 채움
        self.assertNotIn(SCAN_IP, resp.get_data(as_text=True))
        self.make_admin(True)
        guard = self.guard_entry(fresh=False)
        self.assertTrue(guard["guard_status"]["is_admin"])
        self.assertIn(SCAN_IP, guard["detail"])

    def test_office_requires_login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        resp = self.call("get", "/api/office")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")


class GuardUiTest(unittest.TestCase):
    def setUp(self):
        self.js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        self.html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

    def test_office_js_has_guard_look_popup_and_settings_button(self):
        for key, *_ in office.STAFF:
            self.assertRegex(self.js, rf"\b{re.escape(key)}:\s*\{{ shirt:")
        color = re.search(r"\bguard:\s*\{\s*shirt:\s*'([^']+)'", self.js).group(1)
        self.assertEqual(color.lower(), office.PROFILES["guard"]["color"].lower())
        for token in ("guardWorkHtml", "guard_status", "s.key === 'guard'", "data-open-ext-alert",
                      "⚙️ 외부 접속·차단 설정 열기", "openExternalAlertSettings", "최근 차단 IP (최대 5건)",
                      "네트워크 보안 현황", "office-guard-badge", "office-guard-badge ${escapeHtml(level)}",
                      "office-guard-bans", "최근 차단 IP·사유는 관리자에게만 표시됩니다.",
                      "guard: '보안관은 외부 접속을 자동으로 감시합니다."):
            self.assertIn(token, self.js)

    def test_office_js_syntax_passes_esprima_and_quickjs(self):
        import esprima
        check = self.js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(check)
        try:
            import quickjs
        except ImportError:
            quickjs = None
        if quickjs is not None:
            ctx = quickjs.Context()
            ctx.eval("function __officeSyntaxCheck() {\n" + self.js + "\n}")

    def test_dashboard_opens_external_alert_settings_card(self):
        for token in ("function openExternalAlertSettingsPage()", "openSettingsDetail('settingsCardExtAlert')",
                      "settingsCardExtAlert", "office-att-chip.guard-alert", ".office-dot.alert"):
            self.assertIn(token, self.html)

    def test_guard_js_syntax_check_on_dashboard_script(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", self.html, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
