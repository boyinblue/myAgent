#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🛡️ 스캔 경로 자동 차단 · IP/CIDR 블랙리스트 회귀 테스트

- 스캔 경로 판별(.env · .git · /wp-admin · php · sql 등)과 정상 경로 오탐 방지
- 외부 IP 스캔 경로 → 403 + 자동 차단 저장 + 텔레그램 1통(신규만) + 1분 알림 버퍼 제외
- 차단된 IP 의 재접속 → 403 + hit_count 증가 + 추가 알림 없음
- 내부망·루프백·Tailscale 옵션·관리자 로그인 세션은 절대 차단하지 않음
- 수동 IP/CIDR 추가·해제·내부 대상 거부·만료 정리·설정 저장 검증
- 관리자 API 권한(401/403)과 HTML 격리(비관리자 0건)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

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
import ip_block  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
EXTERNAL_IP = "91.148.244.131"
OTHER_IP = "203.0.113.10"


def write_config(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def base_config(**extra):
    cfg = {
        "photo_ai": {"base_url": "http://192.168.0.52:8770/v1"},
        "log_level": "INFO",
    }
    cfg.update(extra)
    return cfg


class IpBlockTestBase(unittest.TestCase):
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

        self.notices = []
        notify_patch = mock.patch.object(ip_block, "notify_block_async",
                                         side_effect=lambda text: self.notices.append(text))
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

    def call(self, method, path, remote_addr=EXTERNAL_IP, headers=None, **kw):
        return getattr(self.client, method)(
            path, headers=headers or {}, environ_base={"REMOTE_ADDR": remote_addr}, **kw)

    def raw_config(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8"))

    def ban_entries(self):
        return ip_block.list_bans()


class ScanPathDetectionTest(unittest.TestCase):
    def test_scan_paths_are_detected(self):
        paths = [
            "/.env", "/.env.local", "/.env.bak", "/.env.production", "/.ENV",
            "//.env", "/.env?foo=1", "/.env#x", "/.env/",
            "/.git", "/.git/config", "/.git/HEAD", "/.git/config/",
            "/.svn/entries", "/.hg/store", "/.bash_history", "/.ssh/authorized_keys",
            "/.aws/credentials", "/.npmrc", "/.vscode/settings.json",
            "/.htaccess", "/.htaccess.bak", "/.htpasswd",
            "/wp-admin", "/wp-admin/setup-config.php", "/wp-login.php", "/wp-config.php",
            "/wp-includes/version.php", "/xmlrpc.php", "/phpmyadmin/index.php", "/pma/",
            "/phpinfo.php", "/admin.php", "/config.php", "/config.php.bak",
            "/dump.sql", "/backup.sql", "/actuator", "/actuator/env",
            "/cgi-bin/test.cgi", "/vendor/phpunit/phpunit/src/Util/PHP/eval-stdin.php",
            "/boaform/admin/formLogin", "/solr/admin/info/system", "/storage/logs/laravel.log",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(ip_block.is_scan_path(path), f"{path} 를 스캔 경로로 잡지 못했습니다")

    def test_legitimate_paths_are_not_flagged(self):
        paths = [
            "/", "/api/photos", "/api/ip-block/list", "/api/external-access/history",
            "/api/external-alert/config", "/static/backup.js", "/static/app.css",
            "/favicon.ico", "/login", "/dashboard", "/photos", "/admin",
            "/.well-known/acme-challenge/abc123", "/.well-known/security.txt",
            "/environment", "/pmap", "/config", "/configuration", "/api/admin/status",
            "/api/photos/123/image", "/day-notes/2026-12-22", "", None,
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse(ip_block.is_scan_path(path), f"{path} 를 스캔 경로로 잘못 잡았습니다")

    def test_normalize_path(self):
        self.assertEqual(ip_block.normalize_path("//.ENV//Local/?x=1"), "/.env/local")
        self.assertEqual(ip_block.normalize_path("/.git/config/"), "/.git/config")
        self.assertEqual(ip_block.normalize_path("/"), "/")
        self.assertEqual(ip_block.normalize_path(""), "/")
        self.assertEqual(ip_block.normalize_path(None), "/")


class IpBlockAutoFlowTest(IpBlockTestBase):
    def setUp(self):
        super().setUp()
        logout(self.client)   # 미인증 외부 방문자

    def test_scan_path_auto_blocks_and_notifies_once(self):
        t0 = int(time.time())
        resp = self.call("get", "/.env")
        t1 = int(time.time())
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_data(as_text=True), "Forbidden")

        entries = self.ban_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["target"], EXTERNAL_IP)
        self.assertEqual(entry["source"], "auto")
        self.assertIn("/.env", entry["reason"])
        self.assertEqual(entry["hit_count"], 1)
        self.assertGreaterEqual(entry["expires_at"], t0 + 24 * 3600)
        self.assertLessEqual(entry["expires_at"], t1 + 24 * 3600 + 2)

        # 신규 자동 차단 알림 1통
        self.assertEqual(len(self.notices), 1)
        self.assertIn(EXTERNAL_IP, self.notices[0])
        self.assertIn("/.env", self.notices[0])
        self.assertIn("자동 차단", self.notices[0])

        # 1분 요약 알림 버퍼에는 쌓지 않음
        self.assertEqual(ea.pending_count(), 0)
        self.assertIsNone(ea.flush_pending(sender=lambda text: True))

        # 같은 IP 의 이후 요청은 종류와 관계없이 403, hit_count 증가, 알림·버퍼 없음
        for path in ("/", "/api/photos", "/.git/config"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.ban_entries()[0]["hit_count"], 4)
        self.assertEqual(ea.pending_count(), 0)

    def test_ngrok_loopback_peer_with_external_forwarded_ip_is_blocked(self):
        resp = self.call("get", "/.bash_history", remote_addr="127.0.0.1",
                         headers={"X-Forwarded-For": EXTERNAL_IP, "X-Forwarded-Proto": "https"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual([e["target"] for e in self.ban_entries()], [EXTERNAL_IP])

    def test_internal_and_loopback_ips_are_never_blocked(self):
        for addr in ("192.168.0.55", "10.1.2.3", "172.16.0.9", "127.0.0.1", "::1"):
            with self.subTest(addr=addr):
                resp = self.call("get", "/.env", remote_addr=addr)
                self.assertNotEqual(resp.status_code, 403)
        # 사설 X-Forwarded-For 는 내부
        resp = self.call("get", "/.env", remote_addr="127.0.0.1",
                         headers={"X-Forwarded-For": "192.168.0.55"})
        self.assertNotEqual(resp.status_code, 403)
        self.assertEqual(self.ban_entries(), [])
        self.assertEqual(self.notices, [])

    def test_tailscale_option(self):
        write_config(self.cfg_path, base_config(external_access_alert={"trust_tailscale": True}))
        resp = self.call("get", "/.env", remote_addr="100.64.0.10")
        self.assertNotEqual(resp.status_code, 403)
        self.assertEqual(self.ban_entries(), [])
        write_config(self.cfg_path, base_config(external_access_alert={"trust_tailscale": False}))
        resp = self.call("get", "/.env", remote_addr="100.64.0.10")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(len(self.ban_entries()), 1)

    def test_admin_session_is_never_blocked_or_auto_banned(self):
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("get", "/.env")   # 라우트 없음 → 404, 차단 아님
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.ban_entries(), [])

        # 관리자 IP 가 수동 차단돼 있어도 관리자 로그인 세션은 통과
        ip_block.add_ban(EXTERNAL_IP, hours=24, reason="test", source="manual")
        resp = self.call("get", "/api/ip-block/list")
        self.assertEqual(resp.status_code, 200)

    def test_auto_block_disabled_does_not_block_or_ban(self):
        write_config(self.cfg_path, base_config(ip_block={"auto_block_enabled": False}))
        resp = self.call("get", "/.env")
        self.assertNotEqual(resp.status_code, 403)
        self.assertEqual(self.ban_entries(), [])
        self.assertEqual(self.notices, [])
        # 막지 않았으니 외부 접속 알림 버퍼에는 쌓임
        self.assertEqual(ea.pending_count(), 1)

    def test_notify_disabled_still_blocks(self):
        write_config(self.cfg_path, base_config(ip_block={"notify_on_block": False}))
        resp = self.call("get", "/.env")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(len(self.ban_entries()), 1)
        self.assertEqual(self.notices, [])

    def test_auto_block_hours_from_config(self):
        write_config(self.cfg_path, base_config(ip_block={"auto_block_hours": 2}))
        t0 = int(time.time())
        self.call("get", "/wp-admin/setup-config.php")
        entry = self.ban_entries()[0]
        self.assertGreaterEqual(entry["expires_at"], t0 + 2 * 3600)
        self.assertLessEqual(entry["expires_at"], t0 + 2 * 3600 + 3)

    def test_new_ip_notifies_separately_and_old_not_again(self):
        self.call("get", "/.env")
        self.call("get", "/.env", remote_addr=OTHER_IP)
        self.assertEqual(len(self.notices), 2)
        self.assertIn(OTHER_IP, self.notices[1])
        self.assertEqual(len(self.ban_entries()), 2)

    def test_normal_paths_are_not_blocked(self):
        # 외부 미인증 방문자의 평범한 요청은 기존처럼 로그인 화면으로 (302) — 차단 아님
        for path in ("/", "/login", "/static/backup.js", "/.well-known/acme-challenge/tok"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertNotEqual(resp.status_code, 403)
        self.assertEqual(self.ban_entries(), [])


class IpBlockPersistenceAndExpiryTest(IpBlockTestBase):
    def test_expired_entries_are_pruned_on_read_and_check(self):
        now = int(time.time())
        expired_entry, _created = ip_block.add_ban("198.51.100.20", hours=1, reason="만료", source="auto",
                                                   hit_count=1, now=now - 7200)
        self.assertIsNotNone(expired_entry)
        raw_saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(raw_saved["entries"]), 1)
        # now 시점에는 만료 → 목록이 비고 파일에서도 정리됨
        self.assertEqual(ip_block.list_bans(now=now), [])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["entries"], [])

        logout(self.client)
        resp = self.call("get", "/api/photos", remote_addr="198.51.100.20")
        self.assertNotEqual(resp.status_code, 403)   # 만료돼 차단되지 않음 (미인증 401)
        self.assertEqual(resp.status_code, 401)
        # 다시 스캔 경로를 부르면 새 자동 차단
        resp = self.call("get", "/.env", remote_addr="198.51.100.20")
        self.assertEqual(resp.status_code, 403)
        entries = self.ban_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "auto")

    def test_state_file_is_atomic_and_survives_reload(self):
        ip_block.add_ban(OTHER_IP, hours=24, reason="수동 차단", source="manual")
        self.assertTrue(self.state_path.exists())
        self.assertEqual(list(Path(self.tmp.name).glob("*.tmp*")), [])
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["entries"][0]["target"], OTHER_IP)
        self.assertEqual(data["entries"][0]["reason"], "수동 차단")

    def test_concurrent_hits_do_not_lose_counts(self):
        ip_block.add_ban(OTHER_IP, hours=24, reason="동시성", source="manual")
        workers = 12
        barrier = threading.Barrier(workers)

        def hit():
            barrier.wait()
            ip_block.register_hit(OTHER_IP)

        threads = [threading.Thread(target=hit) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(ip_block.list_bans()[0]["hit_count"], workers)


class IpBlockConfigTest(IpBlockTestBase):
    def test_defaults_when_missing(self):
        self.assertEqual(ip_block.load_config(), ip_block.DEFAULTS)

    def test_save_partial_and_validate(self):
        saved = ip_block.save_config({"auto_block_hours": 12})
        self.assertEqual(saved["auto_block_hours"], 12)
        self.assertTrue(saved["auto_block_enabled"])
        saved = ip_block.save_config({"auto_block_enabled": False})
        self.assertFalse(saved["auto_block_enabled"])
        self.assertEqual(saved["auto_block_hours"], 12)
        raw = self.raw_config()
        self.assertEqual(raw["ip_block"]["auto_block_hours"], 12)
        self.assertEqual(raw["photo_ai"], base_config()["photo_ai"])

        for bad in ({"auto_block_hours": 0}, {"auto_block_hours": 8761}, {"auto_block_hours": "abc"},
                    {"auto_block_hours": True}, {"auto_block_hours": None}, {"auto_block_hours": 1.5},
                    {"unknown": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ip_block.ConfigError):
                    ip_block.save_config(bad)

    def test_invalid_stored_values_fall_back_to_defaults(self):
        write_config(self.cfg_path, base_config(ip_block={"auto_block_enabled": "yes",
                                                          "auto_block_hours": 0,
                                                          "notify_on_block": "off"}))
        cfg = ip_block.load_config()
        self.assertTrue(cfg["auto_block_enabled"])
        self.assertEqual(cfg["auto_block_hours"], ip_block.DEFAULTS["auto_block_hours"])
        self.assertFalse(cfg["notify_on_block"])


class IpBlockApiTest(IpBlockTestBase):
    def test_auth_required(self):
        logout(self.client)
        for method, path in (("get", "/api/ip-block/list"), ("post", "/api/ip-block/add"),
                             ("post", "/api/ip-block/remove"), ("put", "/api/ip-block/config")):
            with self.subTest(path=path, method=method):
                resp = self.call(method, path, json={} if method != "get" else None)
                self.assertEqual(resp.status_code, 401)
                self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        for method, path in (("get", "/api/ip-block/list"), ("post", "/api/ip-block/add"),
                             ("post", "/api/ip-block/remove"), ("put", "/api/ip-block/config")):
            with self.subTest(path=path, method=method):
                resp = self.call(method, path, json={"target": OTHER_IP} if method != "get" and "config" not in path
                                 else ({"auto_block_hours": 5} if method == "put" else None))
                self.assertEqual(resp.status_code, 403)
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertEqual(self.ban_entries(), [])
        self.assertNotIn("ip_block", self.raw_config())

    def test_admin_list_defaults(self):
        self.make_admin(True)
        resp = self.call("get", "/api/ip-block/list", remote_addr="127.0.0.1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["config"], ip_block.DEFAULTS)
        self.assertEqual(data["defaults"], ip_block.DEFAULTS)
        self.assertEqual(data["bans"], [])
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["summary"], {"total": 0, "auto": 0, "manual": 0})
        self.assertFalse(data["telegram_configured"])

    def test_manual_add_single_ip_and_remove(self):
        self.make_admin(True)
        t0 = int(time.time())
        resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                         json={"target": OTHER_IP, "hours": 24, "reason": "반복 스캔"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["added"])
        entry = data["entry"]
        self.assertEqual(entry["target"], OTHER_IP)
        self.assertEqual(entry["source"], "manual")
        self.assertEqual(entry["reason"], "반복 스캔")
        self.assertEqual(entry["hit_count"], 0)
        self.assertEqual(entry["permanent"], False)
        self.assertGreaterEqual(entry["expires_at"], t0 + 24 * 3600)
        self.assertEqual(data["count"], 1)

        # 이 IP 의 외부 요청은 이제 403 + hit_count 증가
        logout(self.client)
        self.assertEqual(self.call("get", "/", remote_addr=OTHER_IP).status_code, 403)
        self.assertEqual(self.call("get", "/api/photos", remote_addr=OTHER_IP).status_code, 403)
        self.assertEqual(ip_block.list_bans()[0]["hit_count"], 2)
        # 다른 외부 IP 는 그대로
        self.assertNotEqual(self.call("get", "/", remote_addr=EXTERNAL_IP).status_code, 403)

        # 해제
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("post", "/api/ip-block/remove", remote_addr="127.0.0.1", json={"target": OTHER_IP})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["removed"])
        self.assertEqual(resp.get_json()["count"], 0)
        logout(self.client)
        self.assertNotEqual(self.call("get", "/", remote_addr=OTHER_IP).status_code, 403)

        # 없는 대상 해제는 removed False (멱등)
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("post", "/api/ip-block/remove", remote_addr="127.0.0.1", json={"target": OTHER_IP})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["removed"])

    def test_manual_cidr_blocks_subnet_and_supports_permanent(self):
        self.make_admin(True)
        resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                         json={"target": "203.0.113.0/24", "hours": 0, "reason": ""})
        self.assertEqual(resp.status_code, 200)
        entry = resp.get_json()["entry"]
        self.assertEqual(entry["target"], "203.0.113.0/24")
        self.assertTrue(entry["permanent"])
        self.assertIsNone(entry["expires_at"])

        logout(self.client)
        self.assertEqual(self.call("get", "/", remote_addr="203.0.113.77").status_code, 403)
        self.assertEqual(self.call("get", "/", remote_addr="203.0.113.77").status_code, 403)
        self.assertEqual(ip_block.list_bans()[0]["hit_count"], 2)
        self.assertNotEqual(self.call("get", "/", remote_addr="198.51.100.7").status_code, 403)

        # host 비트가 있는 CIDR 도 네트워크로 정규화해 해제
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("post", "/api/ip-block/remove", remote_addr="127.0.0.1", json={"target": "203.0.113.5/24"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["removed"])
        logout(self.client)
        self.assertNotEqual(self.call("get", "/", remote_addr="203.0.113.77").status_code, 403)

    def test_manual_add_refuses_internal_or_loopback_targets(self):
        self.make_admin(True)
        before = self.state_path.read_text(encoding="utf-8") if self.state_path.exists() else None
        for target in ("192.168.0.5", "10.0.0.1", "172.16.1.1", "127.0.0.1", "::1", "fe80::1",
                       "192.168.0.0/16", "10.0.0.0/8", "127.0.0.0/8", "0.0.0.0/0", "fd00::/8"):
            with self.subTest(target=target):
                resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                                 json={"target": target, "hours": 24})
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True)[:200])
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "internal_target")
                self.assertIn("내부", data.get("error", ""))
        after = self.state_path.read_text(encoding="utf-8") if self.state_path.exists() else None
        self.assertEqual(before, after)
        self.assertEqual(self.ban_entries(), [])

    def test_manual_add_validation(self):
        self.make_admin(True)
        bad_targets = ["not-an-ip", "999.1.1.1", "1.2.3.4/99", "", "  "]
        for target in bad_targets:
            with self.subTest(target=target):
                resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                                 json={"target": target, "hours": 24})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual((resp.get_json() or {}).get("code"), "invalid_target")
        for hours in (-1, "abc", True, 1.5, 999999):
            with self.subTest(hours=hours):
                resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                                 json={"target": OTHER_IP, "hours": hours})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual((resp.get_json() or {}).get("code"), "invalid_hours")
        for body in ([], "text", 7, None):
            resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1", json=body)
            self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                         json={"target": OTHER_IP, "hours": 24, "reason": 123})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/ip-block/remove", remote_addr="127.0.0.1", json={"target": "nope"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.ban_entries(), [])

    def test_manual_add_permanent_with_null_hours(self):
        self.make_admin(True)
        resp = self.call("post", "/api/ip-block/add", remote_addr="127.0.0.1",
                         json={"target": OTHER_IP, "hours": None})
        self.assertEqual(resp.status_code, 200)
        entry = resp.get_json()["entry"]
        self.assertTrue(entry["permanent"])
        self.assertIsNone(entry["expires_at"])

    def test_config_put_updates_and_validates(self):
        self.make_admin(True)
        resp = self.call("put", "/api/ip-block/config", remote_addr="127.0.0.1",
                         json={"auto_block_enabled": False, "auto_block_hours": 12, "notify_on_block": False})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        cfg = resp.get_json()["config"]
        self.assertEqual(cfg, {"auto_block_enabled": False, "auto_block_hours": 12, "notify_on_block": False})
        raw = self.raw_config()
        self.assertEqual(raw["ip_block"]["auto_block_hours"], 12)
        self.assertEqual(raw["photo_ai"], base_config()["photo_ai"])
        self.assertEqual(raw["log_level"], "INFO")

        # 부분 저장: 나머지는 유지
        resp = self.call("put", "/api/ip-block/config", remote_addr="127.0.0.1", json={"auto_block_hours": 48})
        self.assertEqual(resp.status_code, 200)
        cfg = resp.get_json()["config"]
        self.assertEqual(cfg["auto_block_hours"], 48)
        self.assertFalse(cfg["auto_block_enabled"])
        self.assertFalse(cfg["notify_on_block"])

        before = self.cfg_path.read_text(encoding="utf-8")
        for bad in ({"auto_block_hours": 0}, {"auto_block_hours": 8761}, {"auto_block_hours": "abc"},
                    {"auto_block_hours": True}, {"unknown": True}):
            with self.subTest(bad=bad):
                resp = self.call("put", "/api/ip-block/config", remote_addr="127.0.0.1", json=bad)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual((resp.get_json() or {}).get("code"), "invalid_config")
        for body in ([], "text", 5):
            resp = self.call("put", "/api/ip-block/config", remote_addr="127.0.0.1", json=body)
            self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)

        # 끄면 바로 적용: 외부 스캔 경로도 자동 차단하지 않음
        logout(self.client)
        resp = self.call("get", "/.env")
        self.assertNotEqual(resp.status_code, 403)
        self.assertEqual(self.ban_entries(), [])


class IpBlockTemplateTest(unittest.TestCase):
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

    def test_ip_block_ui_only_for_admin(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        admin_body = self._body_markup(self._render(True))
        needles = ('id="ipBlockPanel"', 'id="ipBlockAutoEnabled"', 'id="ipBlockAutoHours"',
                   'id="ipBlockNotify"', 'id="ipBlockConfigSaveBtn"', 'id="ipBlockTarget"',
                   'id="ipBlockReason"', 'id="ipBlockHours"', 'id="ipBlockAddBtn"',
                   'id="ipBlockList"', 'id="ipBlockSummary"', '스캔 경로 자동 차단',
                   '차단 시간(시간)', '신규 차단 시 텔레그램 알림', 'IP 또는 CIDR', '차단 추가',
                   '24시간', '7일', '영구')
        for needle in needles:
            self.assertIn(needle, admin_body, f"관리자 화면에 {needle} 가 없습니다")
        idx = template.index('id="ipBlockPanel"')
        open_if = template.rfind("{% if is_admin_user %}", 0, idx)
        close_if = template.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if)

        viewer_body = self._body_markup(self._render(False))
        for needle in ('id="ipBlockPanel"', "ipBlockAutoEnabled", "ipBlockList",
                       "스캔 경로 자동 차단", "IP 또는 CIDR", "차단 추가"):
            self.assertNotIn(needle, viewer_body, f"비관리자 화면에 {needle} 가 노출됐습니다")

    def test_backup_js_and_example_config(self):
        js = (WEB_DASHBOARD_DIR / "static" / "backup.js").read_text(encoding="utf-8")
        for needle in ("/api/ip-block/list", "/api/ip-block/add", "/api/ip-block/remove",
                       "/api/ip-block/config", "ipBlockAutoEnabled", "ipBlockAutoHours",
                       "ipBlockNotify", "ipBlockConfigSaveBtn", "ipBlockTarget", "ipBlockHours",
                       "ipBlockAddBtn", "ipBlockList"):
            self.assertIn(needle, js)
        example = json.loads((WEB_DASHBOARD_DIR.parent / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["ip_block"], ip_block.DEFAULTS)


if __name__ == "__main__":
    unittest.main()
