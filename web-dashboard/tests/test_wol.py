#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC Wake-on-LAN(WoL) — MAC 검증·매직 패킷·설정 저장·wake_and_wait·Settings API·자동 깨우기 회귀 테스트

- tools/wol.py: MAC 정규화(4가지 형식) · 102바이트 매직 패킷 · config.json(llm_wol) 저장
  · wake_and_wait 재확인/타임아웃/쿨다운
- web-dashboard: GET /api/settings/wol(열람) · PUT /api/settings/wol · POST /api/settings/wol/wake(관리자)
- tools/photo_ai.py · tools/photo_stt.py: 연결 실패/타임아웃이면 WoL 로 깨워 재시도,
  401/403 토큰 오류는 WoL 을 보내지 않음

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_ai  # noqa: E402
import photo_stt  # noqa: E402
import wol  # noqa: E402
import wol_api  # noqa: E402

MAC = "AA:BB:CC:DD:EE:FF"
MAC_BYTES = bytes.fromhex("AABBCCDDEEFF")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def write_config(directory, section=None, extra=None):
    data = {"photo_ai": {"base_url": "http://192.168.0.52:8770/v1"}, "log_level": "INFO"}
    if section is not None:
        data["llm_wol"] = section
    if extra:
        data.update(extra)
    path = Path(directory) / "config.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class FakeClock:
    """time.monotonic / time.sleep 을 대신해 시간을 즉시 흘려보냅니다."""

    def __init__(self, start=1000.0):
        self.t = start
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text

    def json(self):
        return self._data


# ---------------------------------------------------------------- 1. MAC 주소·매직 패킷

class MacAddressTest(unittest.TestCase):
    def test_normalize_mac_accepts_colon_hyphen_dot_plain(self):
        for raw in ("AA:BB:CC:DD:EE:FF", "aa:bb:cc:dd:ee:ff", "AA-BB-CC-DD-EE-FF",
                    "aabb.ccdd.eeff", "aabbccddeeff", " aabbccddeeff "):
            with self.subTest(raw=raw):
                self.assertEqual(wol.normalize_mac(raw), MAC)

    def test_invalid_mac_raises_value_error(self):
        for raw in ("", "   ", "AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:FF:00", "GG:BB:CC:DD:EE:FF",
                    "AA:BB-CC:DD:EE:FF", "AA.BB.CC.DD.EE.FF", "aabbccddeeff00", "AA BB CC DD EE FF",
                    "aabbccdd.eeff", None, 12345, ["AA", "BB"]):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    wol.normalize_mac(raw)

    def test_build_magic_packet_is_102_bytes_ff6_plus_mac_16_times(self):
        packet = wol.build_magic_packet("aabb.ccdd.eeff")
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet[:6], b"\xff" * 6)
        self.assertEqual(packet[6:12], MAC_BYTES)
        self.assertEqual(packet, b"\xff" * 6 + MAC_BYTES * 16)

    def test_build_magic_packet_rejects_invalid_mac(self):
        with self.assertRaises(ValueError):
            wol.build_magic_packet("nope")

    def test_send_magic_packet_uses_udp_broadcast(self):
        sock = mock.MagicMock()
        with mock.patch.object(wol.socket, "socket", return_value=sock) as socket_cls:
            sent = wol.send_magic_packet(MAC)
        socket_cls.assert_called_once_with(wol.socket.AF_INET, wol.socket.SOCK_DGRAM)
        sock.setsockopt.assert_called_once_with(wol.socket.SOL_SOCKET, wol.socket.SO_BROADCAST, 1)
        packet, addr = sock.sendto.call_args.args
        self.assertEqual(len(packet), 102)
        self.assertEqual(packet, b"\xff" * 6 + MAC_BYTES * 16)
        self.assertEqual(addr, ("255.255.255.255", 9))
        sock.close.assert_called_once_with()
        self.assertEqual(sent, packet)

    def test_send_magic_packet_custom_broadcast_and_port(self):
        sock = mock.MagicMock()
        with mock.patch.object(wol.socket, "socket", return_value=sock):
            wol.send_magic_packet("aabbccddeeff", broadcast="192.168.0.255", port=7)
        self.assertEqual(sock.sendto.call_args.args[1], ("192.168.0.255", 7))

    def test_send_magic_packet_rejects_bad_broadcast_or_port(self):
        sock = mock.MagicMock()
        with mock.patch.object(wol.socket, "socket", return_value=sock):
            with self.assertRaises(ValueError):
                wol.send_magic_packet(MAC, broadcast="not-an-ip")
            with self.assertRaises(ValueError):
                wol.send_magic_packet(MAC, port=0)
            with self.assertRaises(ValueError):
                wol.send_magic_packet(MAC, port=70000)
        sock.sendto.assert_not_called()


# ---------------------------------------------------------------- 2. 설정 저장소(config.json llm_wol)

class ConfigStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = write_config(self.tmp.name, extra={"keep_me": {"a": 1}})
        p = mock.patch.object(wol, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wol, "COOLDOWN_PATH", Path(self.tmp.name) / "wol_cooldown.json")
        p.start()
        self.addCleanup(p.stop)

    def test_defaults_without_section(self):
        cfg = wol.load_wol_config()
        self.assertEqual(cfg, {"enabled": True, "mac": "", "broadcast": "255.255.255.255",
                               "port": 9, "wait_seconds": 90})
        self.assertFalse(wol.is_configured(cfg))

    def test_save_normalizes_mac_and_preserves_other_sections(self):
        saved = wol.save_wol_config({"mac": "aabbccddeeff"})
        self.assertEqual(saved["mac"], MAC)
        self.assertTrue(saved["enabled"])
        self.assertEqual(wol.load_wol_config()["mac"], MAC)
        self.assertTrue(wol.is_configured())
        raw = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["llm_wol"], saved)
        self.assertEqual(raw["keep_me"], {"a": 1})
        self.assertIn("photo_ai", raw)

    def test_partial_update_keeps_other_fields_and_empty_mac_clears(self):
        wol.save_wol_config({"mac": "AA-BB-CC-DD-EE-FF", "broadcast": "192.168.0.255", "port": 7,
                             "wait_seconds": 30, "enabled": True})
        saved = wol.save_wol_config({"mac": ""})
        self.assertEqual(saved["mac"], "")
        self.assertEqual(saved["broadcast"], "192.168.0.255")
        self.assertEqual(saved["port"], 7)
        self.assertEqual(saved["wait_seconds"], 30)
        self.assertTrue(saved["enabled"])
        self.assertFalse(wol.is_configured(saved))
        # enabled 만 끄기
        saved = wol.save_wol_config({"mac": "aabbccddeeff", "enabled": False})
        self.assertFalse(wol.is_configured(saved))
        self.assertEqual(saved["mac"], MAC)

    def test_invalid_mac_raises_and_does_not_touch_file(self):
        before = self.cfg_path.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            wol.save_wol_config({"mac": "12:34:56"})
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)

    def test_invalid_values_rejected(self):
        for bad in ({"port": 0}, {"port": 70000}, {"port": "abc"}, {"broadcast": "999.1.1.1"},
                    {"wait_seconds": -1}, {"wait_seconds": 601}, {"wait_seconds": "soon"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    wol.save_wol_config(bad)

    def test_corrupt_stored_mac_loads_as_empty(self):
        self.cfg_path.write_text(json.dumps({"llm_wol": {"mac": "garbage", "port": "x"}}), encoding="utf-8")
        cfg = wol.load_wol_config()
        self.assertEqual(cfg["mac"], "")
        self.assertEqual(cfg["port"], 9)


# ---------------------------------------------------------------- 3. wake_and_wait

class WakeAndWaitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = write_config(self.tmp.name, {"enabled": True, "mac": MAC,
                                                     "broadcast": "255.255.255.255", "port": 9,
                                                     "wait_seconds": 5})
        p = mock.patch.object(wol, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wol, "COOLDOWN_PATH", Path(self.tmp.name) / "wol_cooldown.json")
        p.start()
        self.addCleanup(p.stop)
        wol.reset_cooldown()
        self.addCleanup(wol.reset_cooldown)
        self.clock = FakeClock()
        for name, fn in (("monotonic", self.clock.monotonic), ("sleep", self.clock.sleep)):
            p = mock.patch.object(wol.time, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(wol, "send_magic_packet", return_value=b"\xff" * 102)
        self.send = p.start()
        self.addCleanup(p.stop)

    def test_no_mac_or_disabled_does_nothing(self):
        check = mock.Mock(return_value=True)
        write_config(self.tmp.name, {"enabled": True, "mac": ""})
        self.assertFalse(wol.wake_and_wait(check, timeout=5, log=lambda m: None))
        write_config(self.tmp.name, {"enabled": False, "mac": MAC})
        self.assertFalse(wol.wake_and_wait(check, timeout=5, log=lambda m: None))
        self.send.assert_not_called()
        check.assert_not_called()

    def test_sends_packet_then_polls_until_awake(self):
        answers = iter([False, False, True])
        logs = []
        ok = wol.wake_and_wait(lambda: next(answers), timeout=20, poll_interval=3, log=logs.append)
        self.assertTrue(ok)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)
        self.assertEqual(self.clock.sleeps, [3, 3])
        joined = "\n".join(logs)
        self.assertIn("PC(LLM)가 잠든 것 같아 Wake-on-LAN 패킷 전송 중", joined)
        self.assertIn(MAC, joined)
        self.assertIn("깨어났습니다", joined)

    def test_timeout_returns_false_after_polling_full_duration(self):
        logs = []
        ok = wol.wake_and_wait(lambda: False, timeout=5, poll_interval=3, log=logs.append)
        self.assertFalse(ok)
        self.assertEqual(self.clock.sleeps, [3, 2])
        self.assertIn("깨우지 못했습니다", "\n".join(logs))

    def test_timeout_defaults_to_wait_seconds_from_config(self):
        ok = wol.wake_and_wait(lambda: False, poll_interval=2, log=lambda m: None)
        self.assertFalse(ok)
        self.assertEqual(self.clock.sleeps, [2, 2, 1])   # 설정 wait_seconds=5

    def test_cooldown_skips_rapid_resend_and_resends_after_60s(self):
        logs = []
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=logs.append))
        self.assertEqual(self.send.call_count, 1)
        # 실패하면 기본 30분(실패 쿨다운) 동안은 패킷을 다시 보내지 않고 조용히 기다립니다
        logs2 = []
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=logs2.append))
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(any("실패 쿨다운" in m for m in logs2))
        # 수동 실행(ignore_cooldown=True)은 실패 쿨다운을 무시하되, 바로 다시 부르면 60초 패킷 쿨다운 안이라 보내지 않습니다
        logs3 = []
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=logs3.append, ignore_cooldown=True))
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(any("방금 Wake-on-LAN 패킷을 보냈습니다" in m for m in logs3))
        # 60초가 지나면 다시 보냅니다
        self.clock.t += 61
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=logs3.append, ignore_cooldown=True))
        self.assertEqual(self.send.call_count, 2)

    def test_cooldown_still_waits_for_awake_without_resending(self):
        wol.wake_and_wait(lambda: False, timeout=0, log=lambda m: None)
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(wol.wake_and_wait(lambda: True, timeout=5, log=lambda m: None))
        self.assertEqual(self.send.call_count, 1)

    def test_check_fn_exception_is_treated_as_not_awake_yet(self):
        calls = {"n": 0}

        def check():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("connection refused")
            return True

        self.assertTrue(wol.wake_and_wait(check, timeout=10, poll_interval=1, log=lambda m: None))


# ---------------------------------------------------------------- 4. Settings API

class SettingsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = write_config(self.tmp.name)
        p = mock.patch.object(wol, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wol, "COOLDOWN_PATH", Path(self.tmp.name) / "wol_cooldown.json")
        p.start()
        self.addCleanup(p.stop)
        wol.reset_cooldown()
        self.addCleanup(wol.reset_cooldown)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def saved_section(self):
        return json.loads(self.cfg_path.read_text(encoding="utf-8")).get("llm_wol")

    def test_get_settings_for_non_admin_returns_defaults(self):
        self.make_admin(False)
        resp = self.call("get", "/api/settings/wol")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"enabled": True, "mac": "", "broadcast": "255.255.255.255",
                                           "port": 9, "wait_seconds": 90, "configured": False})

    def test_get_requires_login(self):
        with mock.patch.dict(wol_api._auth, {"is_authenticated": lambda: False, "is_admin": lambda: False}):
            resp = self.call("get", "/api/settings/wol")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("error"), "Unauthorized")

    def test_put_requires_admin_403_admin_required(self):
        self.make_admin(False)
        resp = self.call("put", "/api/settings/wol", json={"mac": MAC})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})
        self.assertIsNone(self.saved_section())

    def test_wake_requires_admin_403_admin_required(self):
        wol.save_wol_config({"mac": MAC})
        self.make_admin(False)
        with mock.patch.object(wol, "send_magic_packet") as send:
            resp = self.call("post", "/api/settings/wol/wake", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})
        send.assert_not_called()

    def test_admin_put_saves_normalized_mac_and_returns_view(self):
        self.make_admin(True)
        resp = self.call("put", "/api/settings/wol", json={
            "enabled": True, "mac": "aabb.ccdd.eeff", "broadcast": "192.168.0.255", "port": 7, "wait_seconds": 30})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"enabled": True, "mac": MAC, "broadcast": "192.168.0.255",
                                           "port": 7, "wait_seconds": 30, "configured": True})
        self.assertEqual(self.saved_section(), {"enabled": True, "mac": MAC, "broadcast": "192.168.0.255",
                                                "port": 7, "wait_seconds": 30})
        # GET 으로도 같은 값
        self.assertEqual(self.call("get", "/api/settings/wol").get_json()["mac"], MAC)

    def test_admin_put_invalid_mac_returns_400_and_keeps_previous(self):
        wol.save_wol_config({"mac": MAC})
        self.make_admin(True)
        resp = self.call("put", "/api/settings/wol", json={"mac": "12:34"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("MAC 주소", resp.get_json()["error"])
        self.assertEqual(self.call("get", "/api/settings/wol").get_json()["mac"], MAC)

    def test_admin_put_empty_mac_clears_configured(self):
        wol.save_wol_config({"mac": MAC})
        self.make_admin(True)
        resp = self.call("put", "/api/settings/wol", json={"mac": ""})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["mac"], "")
        self.assertFalse(data["configured"])

    def test_admin_wake_uses_saved_mac_or_request_mac(self):
        wol.save_wol_config({"mac": MAC, "broadcast": "255.255.255.255", "port": 9})
        self.make_admin(True)
        with mock.patch.object(wol, "send_magic_packet", return_value=b"\xff" * 102) as send:
            resp = self.call("post", "/api/settings/wol/wake", json={})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"success": True, "mac": MAC, "broadcast": "255.255.255.255",
                                               "port": 9, "packet_bytes": 102})
            send.assert_called_once_with(MAC, "255.255.255.255", 9)
            # 요청에 담긴 MAC 으로도 즉시 시험 (저장값은 그대로)
            resp = self.call("post", "/api/settings/wol/wake",
                             json={"mac": "aabbccddeeff", "broadcast": "192.168.0.255", "port": 7})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["mac"], MAC)
            self.assertEqual(resp.get_json()["broadcast"], "192.168.0.255")
            self.assertEqual(resp.get_json()["port"], 7)
            send.assert_called_with(MAC, "192.168.0.255", 7)
        self.assertEqual(self.saved_section()["broadcast"], "255.255.255.255")

    def test_admin_wake_without_mac_returns_400(self):
        self.make_admin(True)
        with mock.patch.object(wol, "send_magic_packet") as send:
            resp = self.call("post", "/api/settings/wol/wake", json={})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("MAC 주소", resp.get_json()["error"])
        send.assert_not_called()

    def test_admin_wake_invalid_mac_returns_400(self):
        self.make_admin(True)
        with mock.patch.object(wol, "send_magic_packet") as send:
            resp = self.call("post", "/api/settings/wol/wake", json={"mac": "zz:zz"})
        self.assertEqual(resp.status_code, 400)
        send.assert_not_called()


# ---------------------------------------------------------------- 5. photo_ai / photo_stt 자동 WoL

class PhotoAiWolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = write_config(self.tmp.name, {"enabled": True, "mac": "aabbccddeeff",
                                                     "broadcast": "255.255.255.255", "port": 9,
                                                     "wait_seconds": 5})
        p = mock.patch.object(wol, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wol, "COOLDOWN_PATH", Path(self.tmp.name) / "wol_cooldown.json")
        p.start()
        self.addCleanup(p.stop)
        wol.reset_cooldown()
        self.addCleanup(wol.reset_cooldown)
        p = mock.patch.object(wol, "send_magic_packet", return_value=b"\xff" * 102)
        self.send = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photo_ai, "llm_host_reachable", return_value=True)
        self.reachable = p.start()
        self.addCleanup(p.stop)
        self.cfg = dict(photo_ai.DEFAULTS, base_url="http://192.168.0.52:8770/v1", token="t" * 32, timeout=5)

    def test_connection_error_sends_wol_and_retries_then_succeeds(self):
        resp = FakeResponse(200, {"data": [{"id": "vision", "kind": "vision", "loaded": True}]})
        with mock.patch("requests.request", side_effect=[requests.ConnectionError("refused"), resp]) as req:
            data = photo_ai._request(self.cfg, "GET", "/models")
        self.assertEqual(data["data"][0]["id"], "vision")
        self.assertEqual(req.call_count, 2)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)
        self.reachable.assert_called()

    def test_timeout_sends_wol_and_retries(self):
        resp = FakeResponse(200, {"ok": True})
        with mock.patch("requests.request", side_effect=[requests.Timeout("slow"), resp]) as req:
            data = photo_ai._request(self.cfg, "POST", "/chat/completions", json={"model": "m"})
        self.assertEqual(data, {"ok": True})
        self.assertEqual(req.call_count, 2)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)

    def test_401_or_403_does_not_send_wol(self):
        for status in (401, 403):
            with self.subTest(status=status):
                wol.reset_cooldown()
                self.send.reset_mock()
                with mock.patch("requests.request", return_value=FakeResponse(status, text="denied")) as req:
                    with self.assertRaises(photo_ai.LLMError) as ctx:
                        photo_ai._request(self.cfg, "GET", "/models")
                self.assertIn("토큰이 거부됐습니다", str(ctx.exception))
                self.assertTrue(ctx.exception.fatal)
                self.assertFalse(ctx.exception.retry)
                self.assertEqual(req.call_count, 1)
                self.send.assert_not_called()

    def test_connection_error_without_mac_does_not_send_and_keeps_retry_flag(self):
        write_config(self.tmp.name)   # llm_wol 섹션 없음
        with mock.patch("requests.request", side_effect=requests.ConnectionError("refused")) as req:
            with self.assertRaises(photo_ai.LLMError) as ctx:
                photo_ai._request(self.cfg, "GET", "/models")
        self.assertTrue(ctx.exception.fatal)
        self.assertTrue(ctx.exception.retry)
        self.assertIn("ConnectionError", str(ctx.exception))
        self.assertEqual(req.call_count, 1)
        self.send.assert_not_called()
        self.reachable.assert_not_called()

    def test_wake_timeout_raises_retry_error_and_cooldown_blocks_second_packet(self):
        write_config(self.tmp.name, {"enabled": True, "mac": MAC, "wait_seconds": 0})
        self.reachable.return_value = False
        with mock.patch("requests.request", side_effect=requests.ConnectionError("refused")) as req:
            with self.assertRaises(photo_ai.LLMError) as ctx1:
                photo_ai._request(self.cfg, "GET", "/models")
            self.assertTrue(ctx1.exception.retry)
            self.assertTrue(ctx1.exception.fatal)
            self.assertEqual(self.send.call_count, 1)
            # 바로 이어 실패해도 쿨다운 안이라 패킷을 또 보내지 않습니다
            with self.assertRaises(photo_ai.LLMError) as ctx2:
                photo_ai._request(self.cfg, "GET", "/models")
            self.assertTrue(ctx2.exception.retry)
            self.assertEqual(self.send.call_count, 1)
            self.assertEqual(req.call_count, 2)

    def test_retry_failure_after_wake_keeps_original_error_type(self):
        with mock.patch("requests.request",
                        side_effect=[requests.ConnectionError("first"),
                                     requests.ConnectionError("second")]) as req:
            with self.assertRaises(photo_ai.LLMError) as ctx:
                photo_ai._request(self.cfg, "GET", "/models")
        self.assertTrue(ctx.exception.fatal)
        self.assertTrue(ctx.exception.retry)
        self.assertIn("ConnectionError", str(ctx.exception))
        self.assertEqual(req.call_count, 2)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)

    def test_non_connection_request_exception_does_not_send_wol(self):
        with mock.patch("requests.request", side_effect=requests.exceptions.InvalidURL("bad")):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._request(self.cfg, "GET", "/models")
        self.send.assert_not_called()

    def test_pick_model_wakes_pc_and_rechecks(self):
        resp = FakeResponse(200, {"data": [{"id": "vision-model", "kind": "vision", "loaded": True}]})
        with mock.patch("requests.request", side_effect=[requests.ConnectionError("refused"), resp]) as req:
            self.assertEqual(photo_ai.pick_model(self.cfg), "vision-model")
        self.assertEqual(req.call_count, 2)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)

    def test_pick_model_401_does_not_wake(self):
        with mock.patch("requests.request", return_value=FakeResponse(401, text="denied")):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai.pick_model(self.cfg)
        self.send.assert_not_called()

    def test_photo_stt_check_model_wakes_pc_on_connection_failure(self):
        cfg = dict(self.cfg, stt_model="whisper:large-v3-turbo", stt_language="ko")
        resp = FakeResponse(200, {"data": [{"id": "whisper:large-v3-turbo", "kind": "stt", "loaded": True}]})
        with mock.patch("requests.request", side_effect=[requests.ConnectionError("refused"), resp]) as req:
            photo_stt.check_model(cfg)
        self.assertEqual(req.call_count, 2)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)

    def test_photo_stt_check_model_401_does_not_wake(self):
        cfg = dict(self.cfg, stt_model="whisper:large-v3-turbo", stt_language="ko")
        with mock.patch("requests.request", return_value=FakeResponse(401, text="denied")):
            with self.assertRaises(photo_ai.LLMError):
                photo_stt.check_model(cfg)
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
