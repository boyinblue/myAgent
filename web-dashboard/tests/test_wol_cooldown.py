#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 서버 Wake-on-LAN 핑퐁 방지 회귀 테스트 (90초 대기 + 실패 쿨다운 30분)

- tools/wol.py 기본 깨움 대기: 45초 → 90초 (config.json llm_wol.wait_seconds · 환경변수 WOL_WAIT_SECONDS 로 덮어쓰기)
- 깨우기 실패 시 마지막 실패 시각을 .runtime/wol_cooldown.json 에 남기고
  기본 1800초(30분 · WOL_FAILURE_COOLDOWN_SECONDS) 동안은 자동 깨우기가 다시 매직 패킷을 보내지 않고 조용히 기다립니다.
- 쿨다운 중에도 check_fn() 이 True 면(PC 가 실제로 켜져 응답하면) 즉시 해제합니다.
  photo_ai.llm_host_reachable / _record_success, office 자동 출근의 온라인 확인도 즉시 해제합니다.
- 수동 실행(wake_now 기본값 · wake_and_wait(ignore_cooldown=True))은 쿨다운을 무시할 수 있습니다.
- 자동 디스패치(Pixel 등)는 쿨다운 중 WoL 을 다시 쏘지 않고 조용히 대기합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_wol_cooldown.py' -v
"""

import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import faces as faces_api  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import wol  # noqa: E402

MAC = "AA:BB:CC:DD:EE:FF"
WALL_START = 1_766_000_000.0
WOL_CFG = {"enabled": True, "mac": MAC, "broadcast": "255.255.255.255", "port": 9, "wait_seconds": 90}
AI_CFG = {"base_url": "http://192.168.0.52:8770/v1", "token": "t" * 32, "timeout": 5}


def write_config(path, section=None):
    data = {"photo_ai": {"base_url": "http://192.168.0.52:8770/v1"}, "log_level": "INFO"}
    if section is not None:
        data["llm_wol"] = section
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return Path(path)


class FakeClock:
    """time.monotonic / time.sleep / time.time 을 대신해 시간을 즉시 흘려보냅니다."""

    def __init__(self, wall=WALL_START):
        self.t = 1000.0
        self.wall = wall
        self.sleeps = []

    def monotonic(self):
        return self.t

    def time(self):
        return self.wall

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds
        self.wall += seconds


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text

    def json(self):
        return self._data


class CooldownTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = write_config(Path(self.tmp.name) / "config.json")
        self.cooldown_path = Path(self.tmp.name) / "wol_cooldown.json"
        for patcher in (
            mock.patch.object(wol, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(wol, "COOLDOWN_PATH", self.cooldown_path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (wol.WAIT_SECONDS_ENV, wol.FAILURE_COOLDOWN_ENV, "WOL_COOLDOWN_PATH"):
            os.environ.pop(name, None)
        wol.reset_cooldown()
        self.addCleanup(wol.reset_cooldown)
        self.clock = FakeClock()
        for name, fn in (("monotonic", self.clock.monotonic), ("sleep", self.clock.sleep),
                         ("time", self.clock.time)):
            patcher = mock.patch.object(wol.time, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(wol, "send_magic_packet", return_value=b"\xff" * 102)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)


# ---------------------------------------------------------------- 1. 기본 대기 90초

class DefaultWaitSecondsTest(CooldownTestBase):
    def test_default_wait_seconds_is_90(self):
        self.assertEqual(wol.DEFAULTS["wait_seconds"], 90)
        cfg = wol.load_wol_config()
        self.assertEqual(cfg["wait_seconds"], 90)

    def test_env_overrides_default_wait_seconds(self):
        with mock.patch.dict(os.environ, {wol.WAIT_SECONDS_ENV: "120"}):
            self.assertEqual(wol.load_wol_config()["wait_seconds"], 120)
            self.assertEqual(wol.DEFAULTS["wait_seconds"], 90)
            # 설정 파일에 적힌 값은 환경변수보다 우선합니다
            write_config(self.cfg_path, {"enabled": True, "mac": MAC, "wait_seconds": 30})
            self.assertEqual(wol.load_wol_config()["wait_seconds"], 30)
        with mock.patch.dict(os.environ, {wol.WAIT_SECONDS_ENV: "nope"}):
            write_config(self.cfg_path)
            self.assertEqual(wol.load_wol_config()["wait_seconds"], 90)

    def test_wake_and_wait_default_timeout_waits_90_seconds(self):
        write_config(self.cfg_path, {"enabled": True, "mac": MAC})
        ok = wol.wake_and_wait(lambda: False, poll_interval=10, log=lambda m: None)
        self.assertFalse(ok)
        self.send.assert_called_once_with(MAC, "255.255.255.255", 9)
        self.assertEqual(sum(self.clock.sleeps), 90)
        self.assertEqual(self.clock.sleeps, [10] * 9)

    def test_failure_cooldown_default_is_1800s(self):
        self.assertEqual(wol.FAILURE_COOLDOWN_SECONDS, 1800)
        self.assertEqual(wol.failure_cooldown_seconds(), 1800)


class DefaultCooldownPathTest(unittest.TestCase):
    def test_default_path_is_runtime_wol_cooldown_json(self):
        if os.environ.get("WOL_COOLDOWN_PATH"):
            self.skipTest("WOL_COOLDOWN_PATH 환경변수로 바꿨 상태")
        self.assertEqual(Path(wol.COOLDOWN_PATH).parent.name, ".runtime")
        self.assertEqual(Path(wol.COOLDOWN_PATH).name, "wol_cooldown.json")
        self.assertEqual(Path(wol.COOLDOWN_PATH).parent.parent, Path(wol.__file__).resolve().parent.parent)


# ---------------------------------------------------------------- 2. 실패 쿨다운 30분

class FailureCooldownTest(CooldownTestBase):
    def setUp(self):
        super().setUp()
        write_config(self.cfg_path, {"enabled": True, "mac": MAC, "wait_seconds": 5})

    def test_failure_records_state_and_blocks_resend_for_30_minutes(self):
        logs = []
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=logs.append))
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.cooldown_path.exists())
        state = json.loads(self.cooldown_path.read_text(encoding="utf-8"))
        self.assertEqual(state["last_failure_at"], WALL_START)
        self.assertEqual(state["mac"], MAC)
        self.assertEqual(wol.failure_cooldown_remaining(), 1800)
        self.assertIn("1800초 동안 Wake-on-LAN 을 다시 보내지 않습니다", "\n".join(logs))

        # 1분 뒤 다시 불러도 30분 안이면 패킷을 보내지 않고, 대기(90초 등)도 하지 않고 바로 돌아옵니다
        self.clock.wall += 60
        self.clock.t += 60
        logs2 = []
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=30, poll_interval=5, log=logs2.append))
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("실패 쿨다운", "\n".join(logs2))
        self.assertAlmostEqual(wol.failure_cooldown_remaining(), 1740.0)

        # 29분 59초가 되어도 아직 쿨다운
        self.clock.wall = WALL_START + 1799
        self.clock.t += 1799 - 60
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=lambda m: None))
        self.assertEqual(self.send.call_count, 1)

        # 30분이 지나면 다시 한 번 보냅니다
        self.clock.wall = WALL_START + 1801
        self.clock.t += 2
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=5, poll_interval=5, log=lambda m: None))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.clock.sleeps, [5])
        state = json.loads(self.cooldown_path.read_text(encoding="utf-8"))
        self.assertEqual(state["last_failure_at"], self.clock.wall)   # 5초 기다린 뒤 실패 시각

    def test_env_can_shorten_failure_cooldown(self):
        with mock.patch.dict(os.environ, {wol.FAILURE_COOLDOWN_ENV: "120"}):
            self.assertEqual(wol.failure_cooldown_seconds(), 120)
            wol.record_wol_failure(now=WALL_START)
            self.assertEqual(wol.failure_cooldown_remaining(now=WALL_START), 120)
            self.assertEqual(wol.failure_cooldown_remaining(now=WALL_START + 60), 60)
            self.assertEqual(wol.failure_cooldown_remaining(now=WALL_START + 120), 0)

    def test_online_pc_clears_cooldown_immediately_without_resending(self):
        wol.record_wol_failure(now=WALL_START)
        self.assertTrue(self.cooldown_path.exists())
        logs = []
        self.assertTrue(wol.wake_and_wait(lambda: True, timeout=5, log=logs.append))
        self.assertEqual(self.send.call_count, 0)
        self.assertEqual(self.clock.sleeps, [])
        self.assertFalse(self.cooldown_path.exists())
        self.assertEqual(wol.failure_cooldown_remaining(), 0)
        self.assertIn("이미 깨어 있습니다", "\n".join(logs))

    def test_successful_wake_clears_cooldown(self):
        # 쿨다운이지만 수동(ignore_cooldown=True)으로 깨워 성공하면 쿨다운을 지웁니다
        wol.record_wol_failure(now=WALL_START)
        answers = iter([False, True])
        self.assertTrue(wol.wake_and_wait(lambda: next(answers), timeout=5, poll_interval=1,
                                          log=lambda m: None, ignore_cooldown=True))
        self.assertEqual(self.send.call_count, 1)
        self.assertFalse(self.cooldown_path.exists())

    def test_manual_wake_ignores_cooldown_by_default_and_auto_skips(self):
        wol.record_wol_failure(now=WALL_START)
        # 수동(wake_now 기본값)은 쿨다운을 무시하고 매직 패킷을 보냅니다
        result = wol.wake_now(cfg=wol.load_wol_config())
        self.assertEqual(result["mac"], MAC)
        self.assertEqual(self.send.call_count, 1)
        # 자동(ignore_cooldown=False)은 쿨다운 중 건너뜁니다
        skipped = wol.wake_now(cfg=wol.load_wol_config(), ignore_cooldown=False)
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["reason"], "cooldown")
        self.assertEqual(self.send.call_count, 1)
        # wake_and_wait 도 ignore_cooldown=True 면 쿨다운을 무시합니다 (60초 패킷 쿨다운은 지켜서 안 보냄 → 시간을 넘깁니다)
        self.clock.t += 61
        self.clock.wall += 61
        self.assertFalse(wol.wake_and_wait(lambda: False, timeout=0, log=lambda m: None, ignore_cooldown=True))
        self.assertEqual(self.send.call_count, 2)

    def test_notify_awake_clears_only_when_state_exists(self):
        self.assertFalse(wol.notify_awake())
        wol.record_wol_failure(now=WALL_START)
        self.assertTrue(wol.notify_awake())
        self.assertFalse(self.cooldown_path.exists())
        self.assertFalse(wol.notify_awake())


# ---------------------------------------------------------------- 3. photo_ai 연동

class PhotoAiCooldownTest(CooldownTestBase):
    def setUp(self):
        super().setUp()
        write_config(self.cfg_path, {"enabled": True, "mac": MAC, "wait_seconds": 5})
        self.cfg = dict(photo_ai.DEFAULTS, **AI_CFG)

    def test_llm_host_reachable_online_clears_cooldown(self):
        wol.record_wol_failure(now=WALL_START)
        self.assertTrue(self.cooldown_path.exists())
        conn = mock.MagicMock()
        conn.__enter__ = mock.Mock(return_value=conn)
        conn.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(socket, "create_connection", return_value=conn) as create:
            self.assertTrue(photo_ai.llm_host_reachable(AI_CFG["base_url"]))
        create.assert_called_once()
        self.assertFalse(self.cooldown_path.exists())
        self.assertEqual(wol.failure_cooldown_remaining(), 0)

    def test_request_during_failure_cooldown_does_not_send_wol_or_wait(self):
        wol.record_wol_failure(now=WALL_START)
        with mock.patch.object(photo_ai, "llm_host_reachable", return_value=False) as reach, \
             mock.patch("requests.request", side_effect=requests.ConnectionError("refused")) as req:
            for _ in range(2):
                with self.assertRaises(photo_ai.LLMError) as ctx:
                    photo_ai._request(self.cfg, "GET", "/models")
                self.assertTrue(ctx.exception.retry)
        self.assertEqual(self.send.call_count, 0)
        self.assertEqual(self.clock.sleeps, [])      # 90초 대기 없이 바로 돌아옵니다
        self.assertEqual(req.call_count, 2)
        reach.assert_called()                          # 쿨다운 중에도 켜졌는지만 한 번 확인

    def test_successful_request_clears_cooldown(self):
        wol.record_wol_failure(now=WALL_START)
        resp = FakeResponse(200, {"data": [{"id": "vision", "kind": "vision", "loaded": True}]})
        with mock.patch("requests.request", return_value=resp):
            data = photo_ai._request(self.cfg, "GET", "/models")
        self.assertEqual(data["data"][0]["id"], "vision")
        self.assertFalse(self.cooldown_path.exists())

    def test_wake_llm_pc_ignore_cooldown_can_force_retry(self):
        wol.record_wol_failure(now=WALL_START)
        with mock.patch.object(photo_ai, "llm_host_reachable", side_effect=[False, True]):
            # 자동은 쿨다운 때문에 보내지 않고(켜졌는지만 확인 → 아직 꺼져 있음) False
            self.assertFalse(photo_ai.wake_llm_pc(self.cfg, log=lambda m: None))
            self.assertEqual(self.send.call_count, 0)
            # 수동(ignore_cooldown=True)은 다시 보내고, 깨어났으면 True
            self.assertTrue(photo_ai.wake_llm_pc(self.cfg, log=lambda m: None, ignore_cooldown=True))
            self.assertEqual(self.send.call_count, 1)
        self.assertFalse(self.cooldown_path.exists())


# ---------------------------------------------------------------- 4. office 자동 디스패치

class OfficeAutoDispatchCooldownTest(CooldownTestBase):
    def setUp(self):
        super().setUp()
        office.reset_auto_dispatch_state()
        self.addCleanup(office.reset_auto_dispatch_state)
        office._cache["data"] = None
        office._cache["at"] = 0.0
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in (office.AUTO_DISPATCH_ENV,):
            os.environ.pop(name, None)

    def _db(self):
        return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

    def test_face_dispatch_never_sends_wol_even_without_cooldown(self):
        # 얼굴 인식(Face) 자동 출근은 WoL 로 PC 를 깨우지 않습니다 — 쿨다운과 무관하게 항상 0회.
        self.assertFalse(hasattr(office, "_wake_pc_for_face"))
        self.assertFalse(hasattr(office, "FACE_AUTO_WAKE_ENV"))
        unreachable = {"reachable": False, "available": False, "loaded": False, "error": "x"}
        with mock.patch.object(office, "photos") as photos_mod, \
             mock.patch.object(office, "_is_locked", return_value=False), \
             mock.patch.object(office, "_running_under_test_runner", return_value=False), \
             mock.patch.object(office, "_medium_connected", return_value=True), \
             mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
             mock.patch.object(office, "_pending_person_photo_rows", return_value=[{"id": 1}]), \
             mock.patch.object(faces_api, "auto_trigger_face_scan",
                               return_value={"started": False, "reason": "engine_unreachable", "message": "x"}), \
             mock.patch.object(office.wol, "load_wol_config", return_value=dict(WOL_CFG)), \
             mock.patch.object(pf, "remote_engine_status", return_value=unreachable), \
             mock.patch.object(office.wol, "wake_now") as wake, \
             mock.patch.object(wol, "send_magic_packet") as send:
            photos_mod._db.side_effect = self._db
            res = office._auto_dispatch_face()
        self.assertEqual(res["reason"], "engine_unreachable")
        self.assertNotIn("wake", res)
        wake.assert_not_called()
        send.assert_not_called()

    def test_pixel_auto_dispatch_skips_during_cooldown_and_clears_when_online(self):
        wol.record_wol_failure(now=WALL_START)
        with mock.patch.object(office, "photos") as photos_mod, \
             mock.patch.object(office, "_is_locked", return_value=False), \
             mock.patch.object(office, "_medium_connected", return_value=True), \
             mock.patch.object(office, "_running_under_test_runner", return_value=False), \
             mock.patch.object(office.wol, "load_wol_config", return_value=dict(WOL_CFG)), \
             mock.patch.object(photo_ai, "load_ai_config", return_value=dict(AI_CFG)), \
             mock.patch.object(photo_ai, "todo", return_value=[{"id": 1}]), \
             mock.patch.object(photo_ai, "llm_host_reachable", return_value=False) as reach, \
             mock.patch.object(photo_ai, "start_background") as start:
            photos_mod._db.side_effect = self._db
            res = office._auto_dispatch_pixel()
            self.assertEqual(res["reason"], "pc_unreachable")
            self.assertEqual(res["wol_cooldown_remaining"], 1800)
            self.assertFalse(res["started"])
            start.assert_not_called()
            self.assertEqual(self.send.call_count, 0)

            # PC 가 다시 응답하면 쿨다운을 즉시 해제하고 Pixel 을 출근시킵니다
            reach.return_value = True
            start.return_value = "process"
            res2 = office._auto_dispatch_pixel()
            self.assertTrue(res2["started"])
            self.assertEqual(res2["reason"], "started")
            self.assertFalse(self.cooldown_path.exists())
            self.assertEqual(wol.failure_cooldown_remaining(), 0)

    def test_run_auto_dispatch_tick_pixel_waits_quietly_during_cooldown(self):
        wol.record_wol_failure(now=WALL_START)
        with mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_ENV: "0", office.SCRIBE_AUTO_START_ENV: "0"}), \
             mock.patch.object(office, "photos") as photos_mod, \
             mock.patch.object(office, "_is_locked", return_value=False), \
             mock.patch.object(office, "_medium_connected", return_value=True), \
             mock.patch.object(office, "_running_under_test_runner", return_value=False), \
             mock.patch.object(office.wol, "load_wol_config", return_value=dict(WOL_CFG)), \
             mock.patch.object(photo_ai, "load_ai_config", return_value=dict(AI_CFG)), \
             mock.patch.object(photo_ai, "todo", return_value=[{"id": 1}]), \
             mock.patch.object(photo_ai, "llm_host_reachable", return_value=False), \
             mock.patch.object(photo_ai, "start_background") as start:
            photos_mod._db.side_effect = self._db
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertEqual(res["face"]["reason"], "disabled")
        self.assertEqual(res["scribe"]["reason"], "disabled")
        self.assertEqual(res["pixel"]["reason"], "pc_unreachable")
        self.assertEqual(res["pixel"]["wol_cooldown_remaining"], 1800)
        self.assertFalse(res["pixel"]["started"])
        start.assert_not_called()
        self.assertEqual(self.send.call_count, 0)


if __name__ == "__main__":
    unittest.main()
