#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""📱 iPhone USB 다중 기기(UDID)·대시보드 제어·Porter 실시간 연동 회귀 테스트

- web-dashboard/iphone_usb.py: 관리자 전용 API (비로그인·일반 사용자 403 admin_required)
  · UDID 별 별칭·저장 하위 폴더·자동 복사 설정, 경로(../, /, \) 거절
  · libimobiledevice 가 없어도 상태 API 는 200 + available:false + 설치 안내
  · 수동 복사 트리거(백그라운드, --udid / --dry-run), 중복 실행 409, 꺼짐 상태 409
  · STATUS_FILE 이 오래되거나 pid 가 없으면 active 를 무시
- office._porter(): USB 복사 > Wi-Fi 받는 중 > USB 연결만 됨 > 기존 sleeping/fallback 순서
- iphone-usb-sync.sh: --udid, 기기별 하위 폴더·.state, auto_sync:false 자동 실행 건너뜀,
  미등록 기기 AUTO_SYNC_DEFAULT, 원자적 STATUS_FILE JSON, --source 기존 동작 유지
- static/iphone_usb.js 구문(esprima) · dashboard.html 관리자 패널 배선 · .gitignore · service

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = WEB_DASHBOARD_DIR.parent
TOOLS_DIR = REPO_ROOT / "tools"
for path in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import esprima  # noqa: E402

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "linux" / "iphone-usb-sync" / "iphone-usb-sync.sh"
SERVICE = REPO_ROOT / "scripts" / "linux" / "iphone-usb-sync" / "myagent-iphone-sync.service"
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
JS = (WEB_DASHBOARD_DIR / "static" / "iphone_usb.js").read_text(encoding="utf-8")
GITIGNORE = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")

UDID_A = "00008110-000A1B2C3D4E5F60"
UDID_B = "00008030-000Z9Y8X7W6V5U40"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


class FakeResult:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class FakeProc:
    def __init__(self, pid=4321, running=True):
        self.pid = pid
        self.running = running

    def poll(self):
        return None if self.running else 0


def reset_porter_state():
    office._handoffs.clear()
    office._handoff_seq = 0
    office._cache["data"] = None
    office._cache["at"] = 0.0
    office._seen_busy.clear()
    office._called.clear()
    with phone_upload._activity_lock:
        phone_upload._activity["in_flight"] = 0
        phone_upload._activity["last_activity"] = 0.0


# ---------------------------------------------------------------- 1. 관리자 전용 API

class IphoneUsbApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.devices_file = self.root / "data" / "iphone_usb_devices.json"
        self.status_file = self.root / "data" / "iphone_usb_status.json"
        self.runs_file = self.root / "data" / "iphone_usb_runs.json"
        self.log_file = self.root / "logs" / "iphone_usb_sync.log"
        patches = [
            mock.patch.object(iphone_usb, "DEVICES_FILE", self.devices_file),
            mock.patch.object(iphone_usb, "STATUS_FILE", self.status_file),
            mock.patch.object(iphone_usb, "RUNS_FILE", self.runs_file),
            mock.patch.object(iphone_usb, "LOG_FILE", self.log_file),
            mock.patch.object(iphone_usb, "SCRIPT_PATH", SCRIPT),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        iphone_usb.reset_cache()
        self.addCleanup(iphone_usb.reset_cache)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    # ---- 도우미
    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def make_user(self):
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def patch_tools(self, present=("idevice_id", "ideviceinfo", "idevicepair", "ifuse"),
                    id_out="", names=None):
        names = names or {}

        def fake_which(name):
            return f"/usr/bin/{name}" if name in present else None

        def fake_run(argv, timeout):
            if argv[0] == "idevice_id":
                return FakeResult(stdout=id_out)
            if argv[0] == "ideviceinfo":
                return FakeResult(stdout=names.get(argv[2], ""))
            return FakeResult(returncode=1)

        for p in (mock.patch.object(iphone_usb.shutil, "which", side_effect=fake_which),
                  mock.patch.object(iphone_usb, "_run_idevice", side_effect=fake_run)):
            p.start()
            self.addCleanup(p.stop)
        iphone_usb.reset_cache()

    def register(self, udid, **body):
        resp = self.call("post", f"/api/iphone-usb/devices/{udid}", json=body)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["device"]

    # ---- 권한
    def test_all_endpoints_require_admin(self):
        # 로그인하지 않음 (로컬 모드 아님)
        for method, path, body in (
            ("get", "/api/iphone-usb/status", None),
            ("post", f"/api/iphone-usb/devices/{UDID_A}", {"alias": "x"}),
            ("post", "/api/iphone-usb/config", {"enabled": True}),
            ("post", "/api/iphone-usb/sync", {}),
        ):
            with self.subTest(who="anonymous", path=path):
                kw = {"json": body} if body is not None else {}
                resp = getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)
                self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True))
                self.assertEqual(resp.get_json()["code"], "admin_required")

        # 일반 사용자 (role='user')
        self.make_user()
        for method, path, body in (
            ("get", "/api/iphone-usb/status", None),
            ("post", f"/api/iphone-usb/devices/{UDID_A}", {"alias": "x"}),
            ("post", "/api/iphone-usb/config", {"enabled": True}),
            ("post", "/api/iphone-usb/sync", {}),
        ):
            with self.subTest(who="user", path=path):
                kw = {"json": body} if body is not None else {}
                resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True))
                self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})
        self.assertFalse(self.devices_file.exists(), "권한 없는 요청은 등록부를 바꾸면 안 됩니다")

    # ---- libimobiledevice 없음
    def test_status_is_graceful_when_libimobiledevice_absent(self):
        self.make_admin()
        with mock.patch.object(iphone_usb.shutil, "which", return_value=None):
            iphone_usb.reset_cache()
            resp = self.call("get", "/api/iphone-usb/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["available"])
        self.assertIn("idevice_id", data["missing_tools"])
        self.assertIn("libimobiledevice-utils", data["install_hint"])
        self.assertEqual(data["connected_devices"], [])
        self.assertEqual(data["devices"], [])
        self.assertIn("idevice_id", data["probe_error"])
        self.assertEqual(data["config"], {"enabled": True, "auto_sync_default": True})
        self.assertFalse(data["running"])

        # 복사 실행은 409 + 설치 안내
        resp = self.call("post", "/api/iphone-usb/sync", json={})
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["code"], "libimobiledevice_missing")
        self.assertIn("apt-get install", body["error"])

    # ---- 다중 기기 등록·검증
    def test_multi_device_registration_alias_subfolder_auto_sync(self):
        self.make_admin()
        self.patch_tools(id_out=f"{UDID_A}\n{UDID_B}\n",
                         names={UDID_A: "세진의 iPhone", UDID_B: "와이프의 iPhone"})

        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertTrue(data["available"])
        self.assertEqual([d["udid"] for d in data["connected_devices"]], [UDID_A, UDID_B])
        self.assertEqual([d["udid_short"] for d in data["connected_devices"]], ["00008110", "00008030"])
        self.assertEqual([d["device_name"] for d in data["connected_devices"]], ["세진의 iPhone", "와이프의 iPhone"])
        self.assertTrue(all(not d["registered"] for d in data["devices"]))
        # 등록 전에는 UDID 앞 8자리 폴더가 기본값으로 보입니다
        self.assertEqual([d["subfolder"] for d in data["devices"]], ["00008110", "00008030"])

        a = self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.assertEqual(a["alias"], "세진 iPhone")
        self.assertEqual(a["subfolder"], "sejin")
        self.assertTrue(a["auto_sync"])
        self.assertTrue(a["registered"])
        self.assertTrue(a["connected"])

        b = self.register(UDID_B, alias="와이프 iPhone", subfolder="wife", auto_sync=False)
        self.assertEqual(b["subfolder"], "wife")
        self.assertFalse(b["auto_sync"])

        saved = json.loads(self.devices_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["devices"][UDID_A]["alias"], "세진 iPhone")
        self.assertEqual(saved["devices"][UDID_A]["subfolder"], "sejin")
        self.assertEqual(saved["devices"][UDID_B]["auto_sync"], False)

        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertEqual(len(data["connected_devices"]), 2)
        by_udid = {d["udid"]: d for d in data["devices"]}
        self.assertTrue(by_udid[UDID_A]["registered"] and by_udid[UDID_A]["connected"])
        self.assertEqual(by_udid[UDID_B]["alias"], "와이프 iPhone")
        self.assertFalse(by_udid[UDID_B]["auto_sync"])

        # auto_sync 만 바꿔도 별칭·폴더는 그대로
        b2 = self.register(UDID_B, auto_sync=True)
        self.assertTrue(b2["auto_sync"])
        self.assertEqual(b2["alias"], "와이프 iPhone")
        self.assertEqual(b2["subfolder"], "wife")

        # 하위 폴더에 공백은 밑줄로, 비우면 별칭에서 다시 만듦
        c = self.register("00008110-000A1B2C3D4E5F99", alias="엄마 폰", subfolder="엄마 폰")
        self.assertEqual(c["subfolder"], "엄마_폰")
        d = self.register("00008110-000A1B2C3D4E5F98", alias="아빠 폰", subfolder="")
        self.assertEqual(d["subfolder"], "아빠_폰")

    def test_subfolder_and_alias_validation_rejects_path_traversal(self):
        self.make_admin()
        self.patch_tools()
        for bad in ("../evil", "..", "/etc/passwd", "a/b", "a\\b", ".hidden", "sub/../x",
                    "bad*name", "x" * 61):
            with self.subTest(subfolder=bad):
                resp = self.call("post", f"/api/iphone-usb/devices/{UDID_A}", json={"subfolder": bad})
                self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
                self.assertIn("error", resp.get_json())
        self.assertFalse(self.devices_file.exists(), "거절된 요청은 저장되면 안 됩니다")

        for body in ({"alias": "가" * 61}, {"alias": 123}, {"auto_sync": "yes"}, {"subfolder": 7}):
            with self.subTest(body=body):
                resp = self.call("post", f"/api/iphone-usb/devices/{UDID_A}", json=body)
                self.assertEqual(resp.status_code, 400)

        resp = self.call("post", "/api/iphone-usb/devices/not%20a%20udid!", json={"alias": "x"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", f"/api/iphone-usb/devices/{UDID_A}", json=["alias"])
        self.assertEqual(resp.status_code, 400)

        # 정상 등록 뒤 잘못된 폴더 요청이 와도 기존 값은 그대로
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin")
        resp = self.call("post", f"/api/iphone-usb/devices/{UDID_A}", json={"subfolder": "../takeover"})
        self.assertEqual(resp.status_code, 400)
        saved = json.loads(self.devices_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["devices"][UDID_A]["subfolder"], "sejin")

    # ---- 전역 설정
    def test_config_toggle_enabled_and_auto_sync_default(self):
        self.make_admin()
        self.patch_tools()
        resp = self.call("post", "/api/iphone-usb/config", json={"enabled": False, "auto_sync_default": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["config"], {"enabled": False, "auto_sync_default": False})
        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertEqual(data["config"], {"enabled": False, "auto_sync_default": False})

        # 꺼져 있으면 복사 요청 409
        resp = self.call("post", "/api/iphone-usb/sync", json={})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("꺼져", resp.get_json()["error"])

        for bad in ({"enabled": "no"}, {"auto_sync_default": 1}):
            resp = self.call("post", "/api/iphone-usb/config", json=bad)
            self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/iphone-usb/config", json=["x"])
        self.assertEqual(resp.status_code, 400)

    # ---- 수동 복사 트리거
    def test_manual_sync_spawns_background_with_udid_and_dry_run(self):
        self.make_admin()
        self.patch_tools(id_out=f"{UDID_A}\n", names={UDID_A: "세진의 iPhone"})
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin")
        spawned = {}
        proc = FakeProc()

        def fake_spawn(cmd, env):
            spawned["cmd"] = cmd
            spawned["env"] = env
            return proc

        with mock.patch.object(iphone_usb, "_spawn", side_effect=fake_spawn):
            resp = self.call("post", "/api/iphone-usb/sync", json={"udid": UDID_A, "dry_run": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertTrue(body["started"])
        self.assertEqual(body["udid"], UDID_A)
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["alias"], "세진 iPhone")

        cmd = spawned["cmd"]
        self.assertEqual(cmd[0], str(SCRIPT))
        self.assertIn("--udid", cmd)
        self.assertEqual(cmd[cmd.index("--udid") + 1], UDID_A)
        self.assertIn("--dry-run", cmd)
        env = spawned["env"]
        self.assertEqual(env["STATUS_FILE"], str(self.status_file))
        self.assertEqual(env["DEVICES_FILE"], str(self.devices_file))
        self.assertEqual(env["AUTO_TRIGGER"], "0")

        # 실행 중인 프로세스가 살아 있으면 두 번째 요청은 409
        with mock.patch.object(iphone_usb, "_spawn", side_effect=fake_spawn):
            again = self.call("post", "/api/iphone-usb/sync", json={})
        self.assertEqual(again.status_code, 409)
        self.assertIn("이미 USB 복사가 진행 중", again.get_json()["error"])

        runs = json.loads(self.runs_file.read_text(encoding="utf-8"))
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["udid"], UDID_A)
        self.assertTrue(runs[0]["dry_run"])
        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertEqual(data["recent_runs"][0]["udid"], UDID_A)
        self.assertTrue(data["running"])

        # 잘못된 UDID 는 400
        resp = self.call("post", "/api/iphone-usb/sync", json={"udid": "../bad"})
        self.assertEqual(resp.status_code, 400)

    def test_sync_rejected_when_status_file_shows_live_run(self):
        self.make_admin()
        self.patch_tools()
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        iphone_usb._write_json_atomic(self.status_file, {
            "active": True, "state": "copying", "udid": UDID_A, "alias": "세진 iPhone",
            "device_name": "세진의 iPhone", "total": 80, "copied": 12, "skipped": 0, "failed": 0,
            "updated_at": now, "pid": 0,
        })
        with mock.patch.object(iphone_usb, "_spawn") as spawn:
            resp = self.call("post", "/api/iphone-usb/sync", json={})
        self.assertEqual(resp.status_code, 409)
        spawn.assert_not_called()

        # 오래된 active 상태는 죽은 실행으로 보고 무시
        old = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="seconds")
        iphone_usb._write_json_atomic(self.status_file, {
            "active": True, "state": "copying", "updated_at": old, "pid": 0,
        })
        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertFalse(data["status"]["active"])
        self.assertFalse(data["running"])

    def test_status_exposes_recent_log_and_device_fields(self):
        self.make_admin()
        self.patch_tools(id_out="", names={})
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        iphone_usb._write_json_atomic(self.status_file, {
            "active": False, "state": "done", "udid": UDID_A, "alias": "세진 iPhone",
            "device_name": "세진의 iPhone", "total": 5, "copied": 3, "skipped": 2, "failed": 0,
            "updated_at": now, "last_sync_at": now,
            "recent": [{"at": now, "level": "INFO", "message": "복사 완료: 새 파일 3개"}],
        })
        data = self.call("get", "/api/iphone-usb/status").get_json()
        self.assertEqual(data["status"]["copied"], 3)
        self.assertEqual(data["status"]["skipped"], 2)
        self.assertEqual(data["status"]["last_sync_at"], now)
        self.assertEqual(data["recent_log"][0]["message"], "복사 완료: 새 파일 3개")
        # ?refresh=1 로 연결 확인 캐시를 건너뛸 수 있음
        resp = self.call("get", "/api/iphone-usb/status?refresh=1")
        self.assertEqual(resp.status_code, 200)


# ---------------------------------------------------------------- 1-b. USB 자동 감지·자동 복사 워처

class AutoSyncWatcherTest(unittest.TestCase):
    """대시보드 내 USB 자동 감지 워처 — 연결 세션당 1회 자동 복사, 재연결·다시 켜기 재트리거, 무한 반복 없음."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.devices_file = self.root / "data" / "iphone_usb_devices.json"
        self.status_file = self.root / "data" / "iphone_usb_status.json"
        self.runs_file = self.root / "data" / "iphone_usb_runs.json"
        self.log_file = self.root / "logs" / "iphone_usb_sync.log"
        for p in (
            mock.patch.object(iphone_usb, "DEVICES_FILE", self.devices_file),
            mock.patch.object(iphone_usb, "STATUS_FILE", self.status_file),
            mock.patch.object(iphone_usb, "RUNS_FILE", self.runs_file),
            mock.patch.object(iphone_usb, "LOG_FILE", self.log_file),
            mock.patch.object(iphone_usb, "SCRIPT_PATH", SCRIPT),
        ):
            p.start()
            self.addCleanup(p.stop)

        self.connected = []
        self.device_names = {UDID_A: "세진의 iPhone", UDID_B: "와이프의 iPhone"}

        def fake_which(name):
            return f"/usr/bin/{name}" if name in ("idevice_id", "ideviceinfo", "idevicepair", "ifuse") else None

        def fake_run(argv, timeout):
            if argv[0] == "idevice_id":
                return FakeResult(stdout="\n".join(self.connected))
            if argv[0] == "ideviceinfo":
                return FakeResult(stdout=self.device_names.get(argv[2], ""))
            return FakeResult(returncode=1)

        for p in (mock.patch.object(iphone_usb.shutil, "which", side_effect=fake_which),
                  mock.patch.object(iphone_usb, "_run_idevice", side_effect=fake_run)):
            p.start()
            self.addCleanup(p.stop)

        iphone_usb.reset_cache()
        self.addCleanup(iphone_usb.reset_cache)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()
            sess.pop("role", None)

    # ---- 도우미
    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def register(self, udid, **body):
        resp = self.call("post", f"/api/iphone-usb/devices/{udid}", json=body)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["device"]

    def set_config(self, **body):
        resp = self.call("post", "/api/iphone-usb/config", json=body)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["config"]

    def tick(self):
        return iphone_usb.run_auto_sync_tick(force_probe=True)

    def enable_fake_spawn(self):
        procs, spawned = [], []

        def fake_spawn(cmd, env):
            proc = FakeProc(pid=5000 + len(procs))
            procs.append(proc)
            spawned.append({"cmd": list(cmd), "env": dict(env), "proc": proc})
            return proc

        p = mock.patch.object(iphone_usb, "_spawn", side_effect=fake_spawn)
        p.start()
        self.addCleanup(p.stop)
        return spawned

    def write_status(self, **data):
        iphone_usb._write_json_atomic(self.status_file, data)

    # ---- 테스트
    def test_tick_calls_start_sync_once_per_connection_session(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.connected[:] = [UDID_A]
        with mock.patch.object(iphone_usb, "start_sync", return_value={"started": True}) as start:
            first = self.tick()
            second = self.tick()
        self.assertEqual(first["started"], [UDID_A])
        self.assertEqual(second["started"], [])
        start.assert_called_once_with(udid=UDID_A, dry_run=False, auto_trigger=True)

    def test_auto_trigger_spawns_script_with_auto_trigger_env_and_no_loop(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()

        first = self.tick()
        self.assertEqual(first["started"], [UDID_A])
        self.assertEqual(len(spawned), 1)
        cmd, env = spawned[0]["cmd"], spawned[0]["env"]
        self.assertEqual(cmd[0], str(SCRIPT))
        self.assertEqual(cmd[cmd.index("--udid") + 1], UDID_A)
        self.assertNotIn("--dry-run", cmd)
        self.assertEqual(env["AUTO_TRIGGER"], "1")
        self.assertEqual(env["DRY_RUN"], "0")
        self.assertEqual(env["STATUS_FILE"], str(self.status_file))
        self.assertEqual(env["DEVICES_FILE"], str(self.devices_file))

        # 실행 중인 동안에는 점검을 건너뜀
        while_running = self.tick()
        self.assertEqual(while_running["started"], [])
        self.assertEqual(while_running["reason"], "already_running")
        self.assertEqual(len(spawned), 1)

        # 복사가 끝난 뒤에도 같은 연결 세션이면 다시 시작하지 않음 (무한 반복 없음)
        spawned[0]["proc"].running = False
        after_done = self.tick()
        self.assertEqual(after_done["started"], [])
        self.assertEqual(len(spawned), 1)

        runs = json.loads(self.runs_file.read_text(encoding="utf-8"))
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["udid"], UDID_A)
        self.assertEqual(runs[0]["mode"], "auto")
        self.assertFalse(runs[0]["dry_run"])

    def test_unplug_and_replug_triggers_again(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()

        self.assertEqual(self.tick()["started"], [UDID_A])
        spawned[-1]["proc"].running = False
        self.assertEqual(self.tick()["started"], [], "같은 연결 세션이면 다시 시작하지 않아야 합니다")
        self.assertEqual(len(spawned), 1)

        # 케이블을 뽑으면 세션 기록이 지워짐
        self.connected[:] = []
        empty = self.tick()
        self.assertEqual(empty["connected"], [])
        self.assertNotIn(UDID_A, iphone_usb._auto_synced_udids)

        # 다시 꽂으면 새 연결 세션으로 한 번 더 자동 복사
        self.connected[:] = [UDID_A]
        self.assertEqual(self.tick()["started"], [UDID_A])
        self.assertEqual(len(spawned), 2)
        spawned[-1]["proc"].running = False
        self.assertEqual(self.tick()["started"], [])
        self.assertEqual(len(spawned), 2)

    def test_auto_sync_false_does_not_trigger(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=False)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()
        with mock.patch.object(iphone_usb, "start_sync") as start:
            result = self.tick()
        start.assert_not_called()
        self.assertEqual(result["started"], [])
        self.assertIn(UDID_A, result["skipped"])
        self.assertEqual(spawned, [])

    def test_global_enabled_false_does_not_trigger(self):
        self.set_config(enabled=False, auto_sync_default=True)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()
        with mock.patch.object(iphone_usb, "start_sync") as start:
            result = self.tick()
        start.assert_not_called()
        self.assertEqual(result["started"], [])
        self.assertEqual(result["reason"], "disabled")
        self.assertEqual(spawned, [])

        # 꺼짐→켜짐으로 바꾸면 지금 연결된 기기가 다음 점검에서 자동 복사됨
        self.set_config(enabled=True)
        result = self.tick()
        self.assertEqual(result["started"], [UDID_A])
        self.assertEqual(len(spawned), 1)

    def test_toggling_auto_sync_false_to_true_while_connected_triggers_next_tick(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()

        self.assertEqual(self.tick()["started"], [UDID_A])
        spawned[-1]["proc"].running = False

        # 꺼 두면 다시 시작하지 않음 (이미 이번 세션은 복사됨)
        self.register(UDID_A, auto_sync=False)
        self.assertEqual(self.tick()["started"], [])
        self.assertEqual(len(spawned), 1)

        # 꺼짐→켜짐으로 바꾸면 지금 연결된 기기도 다음 점검에서 바로 다시 시작
        self.register(UDID_A, auto_sync=True)
        self.assertEqual(self.tick()["started"], [UDID_A])
        self.assertEqual(len(spawned), 2)
        spawned[-1]["proc"].running = False

        # 처음부터 auto_sync=False 인 기기를 켜도 마찬가지
        self.register(UDID_B, alias="와이프 iPhone", subfolder="wife", auto_sync=False)
        self.connected[:] = [UDID_B]
        self.assertEqual(self.tick()["started"], [])
        self.assertEqual(len(spawned), 2)
        self.register(UDID_B, auto_sync=True)
        self.assertEqual(self.tick()["started"], [UDID_B])
        self.assertEqual(len(spawned), 3)

    def test_already_running_sync_skips_tick_safely(self):
        self.register(UDID_A, alias="세진 iPhone", subfolder="sejin", auto_sync=True)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        self.write_status(active=True, state="copying", udid=UDID_A, updated_at=now, pid=0, dry_run=False)

        with mock.patch.object(iphone_usb, "start_sync") as start:
            result = self.tick()
        start.assert_not_called()
        self.assertEqual(result["started"], [])
        self.assertEqual(result["reason"], "already_running")
        self.assertEqual(spawned, [])

        # 그 복사가 끝나면(외부·udev 실행으로 이미 이 세션을 처리함) 대시보드가 또 시작하지 않음
        self.write_status(active=False, state="done", udid=UDID_A, updated_at=now, pid=0, dry_run=False)
        self.assertEqual(self.tick()["started"], [])
        self.assertEqual(spawned, [])

        # 대시보드가 띄운 프로세스가 살아 있을 때도 점검을 건너뜀
        iphone_usb.reset_cache()
        self.connected[:] = [UDID_A]
        self.write_status(active=False, state="idle", updated_at=now, pid=0)
        with mock.patch.object(iphone_usb, "_proc", FakeProc(running=True)):
            busy = self.tick()
        self.assertEqual(busy["started"], [])
        self.assertEqual(busy["reason"], "already_running")
        self.assertEqual(spawned, [])

    def test_unregistered_device_respects_auto_sync_default(self):
        self.set_config(auto_sync_default=False)
        self.connected[:] = [UDID_A]
        spawned = self.enable_fake_spawn()
        with mock.patch.object(iphone_usb, "start_sync") as start:
            result = self.tick()
        start.assert_not_called()
        self.assertEqual(result["started"], [])
        self.assertEqual(spawned, [])

        # 미등록 기기 기본값을 켜면 지금 연결된 미등록 기기도 다음 점검에서 자동 복사
        self.set_config(auto_sync_default=True)
        result = self.tick()
        self.assertEqual(result["started"], [UDID_A])
        self.assertEqual(len(spawned), 1)
        cmd = spawned[0]["cmd"]
        self.assertEqual(cmd[cmd.index("--udid") + 1], UDID_A)
        self.assertEqual(spawned[0]["env"]["AUTO_TRIGGER"], "1")

    def test_skips_when_libimobiledevice_missing(self):
        self.connected[:] = [UDID_A]
        with mock.patch.object(iphone_usb.shutil, "which", return_value=None), \
                mock.patch.object(iphone_usb, "start_sync") as start:
            result = self.tick()
        start.assert_not_called()
        self.assertEqual(result["reason"], "libimobiledevice_missing")

    def test_watcher_thread_starts_once_and_respects_opt_out(self):
        fake_app = type("FakeApp", (), {"config": {}})()
        testing_app = type("TestingApp", (), {"config": {"TESTING": True}})()

        with mock.patch.dict(os.environ, {iphone_usb.WATCHER_ENV: "0"}):
            self.assertIsNone(iphone_usb.start_auto_sync_watcher(fake_app))
        with mock.patch.object(iphone_usb, "_running_under_test_runner", return_value=False):
            # Flask app.config['TESTING'] 이면 안 띄움
            self.assertIsNone(iphone_usb.start_auto_sync_watcher(testing_app))
            with mock.patch.dict(os.environ, {"DASHBOARD_IPHONE_USB_POLL_SECONDS": "5"}):
                os.environ.pop(iphone_usb.WATCHER_ENV, None)
                with mock.patch.object(iphone_usb, "run_auto_sync_tick", return_value={"started": []}) as tick:
                    first = iphone_usb.start_auto_sync_watcher(fake_app)
                    second = iphone_usb.start_auto_sync_watcher(fake_app)
                    try:
                        self.assertIsNotNone(first)
                        self.assertIs(second, first, "워처 스레드는 하나만 떠야 합니다")
                        self.assertTrue(first.daemon)
                        self.assertTrue(first.is_alive())
                        self.assertEqual(first.name, "iphone-usb-auto-sync-watcher")
                        time.sleep(0.1)
                        self.assertGreaterEqual(tick.call_count, 1)
                    finally:
                        iphone_usb.stop_auto_sync_watcher()
            self.assertFalse(first.is_alive())


# ---------------------------------------------------------------- 2. Porter 상태

class PorterUsbStatusTest(unittest.TestCase):
    def setUp(self):
        reset_porter_state()
        self.addCleanup(reset_porter_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        conn.commit()
        conn.close()
        iphone_usb.reset_cache()
        self.addCleanup(iphone_usb.reset_cache)

    def conn(self):
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        self.addCleanup(conn.close)
        return conn

    def usb(self, **overrides):
        base = {
            "available": True, "active": False, "state": "idle", "udid": "", "device_name": "",
            "alias": "", "subfolder": "", "display_name": "", "status_name": "", "connected_name": "",
            "total": 0, "copied": 0, "skipped": 0, "failed": 0, "current_file": "",
            "updated_at": "", "last_error": None, "last_sync_at": None, "dry_run": False,
            "connected": [], "error": None,
        }
        base.update(overrides)
        return base

    def test_usb_copying_overrides_sleeping_and_shows_progress(self):
        conn = self.conn()
        # 2일 전에 받은 사진만 있어 DB 만 보면 잠자는 상태
        old = (datetime.now().astimezone() - timedelta(days=2)).astimezone().isoformat(timespec="seconds")
        conn.execute(
            """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
               VALUES ('dev', 'asset-old', ?, 'x.jpg', 'x.jpg', 10, ?)""", ("a" * 64, old))
        conn.commit()
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        state = self.usb(active=True, state="copying", udid=UDID_A, alias="세진의 iPhone",
                         display_name="세진의 iPhone", total=80, copied=12, skipped=0, failed=0,
                         current_file="DCIM/100APPLE/IMG_0012.HEIC", updated_at=now)
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=state):
            busy, last, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 복사 중 (세진의 iPhone) · 12/80장")
        self.assertGreater(last, time.time() - 10)

        # 건너뛴 파일도 진행 수에 포함
        state = self.usb(active=True, state="copying", alias="와이프 iPhone", display_name="와이프 iPhone",
                         total=80, copied=2, skipped=10, failed=0, updated_at=now)
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=state):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 복사 중 (와이프 iPhone) · 12/80장")

    def test_usb_indexing_and_mounting_states(self):
        conn = self.conn()
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=self.usb(
                active=True, state="indexing", display_name="세진의 iPhone", updated_at=now)):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 인덱싱 중 (세진의 iPhone)")
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=self.usb(
                active=True, state="mounting", display_name="와이프 iPhone", updated_at=now)):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 연결 중 (와이프 iPhone)")

    def test_wifi_in_flight_keeps_exact_behavior_and_beats_connected_idle(self):
        conn = self.conn()
        connected = [{"udid": UDID_B, "display_name": "와이프 iPhone"}]
        idle_usb = self.usb(active=False, state="idle", connected=connected, connected_name="와이프 iPhone")
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=idle_usb):
            phone_upload._begin_upload()
            try:
                busy, _, detail = office._porter(conn)
            finally:
                phone_upload._end_upload()
        self.assertTrue(busy)
        self.assertEqual(detail, "1개 받는 중")   # Wi-Fi 받는 중 문구는 기존 그대로

    def test_usb_connected_idle_and_done_status(self):
        conn = self.conn()
        connected = [{"udid": UDID_B, "display_name": "와이프 iPhone"}]
        idle = self.usb(active=False, state="idle", connected=connected, connected_name="와이프 iPhone",
                        display_name="와이프 iPhone")
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=idle):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy, "USB 아이폰이 연결만 되어 있어도 Porter 가 자리에 앉아 있습니다")
        self.assertEqual(detail, "USB 연결됨 (와이프 iPhone)")

        now = datetime.now().astimezone().isoformat(timespec="seconds")
        done = self.usb(active=False, state="done", udid=UDID_A, alias="세진 iPhone", display_name="세진 iPhone",
                        status_name="세진 iPhone", connected=[{"udid": UDID_A, "display_name": "세진 iPhone"}],
                        connected_name="세진 iPhone", copied=3, total=5, skipped=2, updated_at=now)
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=done):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 복사 완료 (세진 iPhone) · 3장")

    def test_normal_fallback_unchanged_when_no_usb(self):
        conn = self.conn()
        empty = self.usb()
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=empty):
            busy, last, detail = office._porter(conn)
        self.assertFalse(busy)
        self.assertEqual(detail, "")
        self.assertEqual(last, 0.0)

        # 오늘 Wi-Fi 로 받은 기록이 있으면 기존처럼 오늘 개수
        now = datetime.now().astimezone().astimezone().isoformat(timespec="seconds")
        conn.execute(
            """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
               VALUES ('dev', 'asset-today', ?, 'x.jpg', 'x.jpg', 10, ?)""", ("b" * 64, now))
        conn.commit()
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=empty):
            busy, _, detail = office._porter(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "오늘 1개 받음")

    def test_get_porter_usb_status_reads_status_file_and_ignores_stale(self):
        devices_file = self.root / "data" / "iphone_usb_devices.json"
        status_file = self.root / "data" / "iphone_usb_status.json"
        with mock.patch.object(iphone_usb, "DEVICES_FILE", devices_file), \
                mock.patch.object(iphone_usb, "STATUS_FILE", status_file):
            iphone_usb._write_json_atomic(devices_file, {
                "devices": {UDID_A: {"alias": "세진 iPhone", "subfolder": "sejin", "auto_sync": True}},
                "config": {"enabled": True, "auto_sync_default": True},
            })
            probe = {"available": True, "devices": [{"udid": UDID_A, "device_name": "세진의 iPhone"}], "error": None}
            with mock.patch.object(iphone_usb, "_probe_connected", return_value=probe):
                now = datetime.now().astimezone().isoformat(timespec="seconds")
                iphone_usb._write_json_atomic(status_file, {
                    "active": True, "state": "copying", "udid": UDID_A, "alias": "세진 iPhone",
                    "device_name": "세진의 iPhone", "total": 80, "copied": 12, "skipped": 0, "failed": 0,
                    "updated_at": now, "pid": 0, "recent": [],
                })
                usb = iphone_usb.get_porter_usb_status()
                self.assertTrue(usb["active"])
                self.assertEqual(usb["display_name"], "세진 iPhone")
                self.assertEqual(usb["status_name"], "세진 iPhone")
                self.assertEqual(len(usb["connected"]), 1)
                self.assertEqual(usb["connected"][0]["alias"], "세진 iPhone")

                # 오래된 active 상태는 무시하고 연결된 기기 이름을 씁니다
                old = (datetime.now().astimezone() - timedelta(hours=3)).isoformat(timespec="seconds")
                iphone_usb._write_json_atomic(status_file, {
                    "active": True, "state": "copying", "udid": UDID_A, "updated_at": old, "pid": 0,
                })
                usb = iphone_usb.get_porter_usb_status()
                self.assertFalse(usb["active"])
                self.assertEqual(usb["display_name"], "세진 iPhone")
                self.assertEqual(usb["connected_name"], "세진 iPhone")


# ---------------------------------------------------------------- 3. 스크립트 다중 기기 모드

@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "bash/python3 가 없습니다")
class ScriptDeviceModeTest(unittest.TestCase):
    ENV_KEYS = [
        "DEST_DIR", "REQUIRE_MOUNT", "DEST_MOUNT", "LAYOUT", "MOUNT_DIR", "STATE_FILE", "EXCLUDE_AAE",
        "DEVICE_WAIT_SECONDS", "LOCK_FILE", "LOG_FILE", "REPO_DIR", "RUN_INDEX", "INDEX_MEDIA", "INDEX_CMD",
        "DRY_RUN", "SOURCE_DIR", "MYAGENT_IPHONE_SYNC_CONF", "DEVICES_FILE", "STATUS_FILE",
        "AUTO_TRIGGER", "AUTO_SYNC_DEFAULT", "DEDUPE_INDEX_DB", "PHOTO_INDEX_DB", "PHOTO_INDEX_CONFIG",
        "COPY_ATTEMPTS",
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.phone = self.root / "phone"
        self.dcim = self.phone / "DCIM"
        (self.dcim / "100APPLE").mkdir(parents=True)
        (self.dcim / "101APPLE").mkdir(parents=True)
        (self.dcim / "100APPLE" / "IMG_0001.HEIC").write_bytes(b"heic-photo-data")
        (self.dcim / "100APPLE" / "IMG_0002.MOV").write_bytes(b"mov-video-" * 100)
        (self.dcim / "101APPLE" / "IMG_0003.JPG").write_bytes(b"jpeg-photo")
        (self.dcim / "100APPLE" / "IMG_0001.AAE").write_bytes(b"aae-sidecar")
        (self.dcim / "100APPLE" / "._IMG_0001.HEIC").write_bytes(b"appledouble")
        (self.dcim / ".DS_Store").write_bytes(b"junk")
        # 저장 폴더(YY년도/YYYYMM)는 촬영일(EXIF 우선·없으면 mtime)로 정해지므로 수정일을 고정합니다.
        self.stamp_dec = datetime(2026, 12, 5, 10, 0, 0).timestamp()    # 26년도/202612
        self.stamp_jan = datetime(2025, 1, 20, 9, 0, 0).timestamp()     # 25년도/202501
        self.stamp_mar = datetime(2026, 3, 2, 9, 0, 0).timestamp()      # 26년도/202603
        os.utime(self.dcim / "100APPLE" / "IMG_0001.HEIC", (self.stamp_dec, self.stamp_dec))
        os.utime(self.dcim / "100APPLE" / "IMG_0002.MOV", (self.stamp_jan, self.stamp_jan))
        os.utime(self.dcim / "101APPLE" / "IMG_0003.JPG", (self.stamp_mar, self.stamp_mar))
        self.folder_dec = self.folder_of(self.stamp_dec)
        self.folder_jan = self.folder_of(self.stamp_jan)
        self.folder_mar = self.folder_of(self.stamp_mar)

        self.dest = self.root / "ssd" / "Pictures"
        self.data = self.root / "data"
        self.devices_file = self.data / "iphone_usb_devices.json"
        self.status_file = self.data / "iphone_usb_status.json"
        self.empty_conf = self.root / "empty.conf"
        self.empty_conf.write_text("", encoding="utf-8")
        self.lock = self.root / "sync.lock"
        self.log = self.root / "sync.log"
        self.mnt = self.root / "mnt"
        self.stub = self.root / "stub-bin"
        self.stub.mkdir()
        self._write_stub("idevice_id", f'echo "{UDID_A}"\necho "{UDID_B}"')
        self._write_stub("ideviceinfo",
                         'case "$2" in\n'
                         f'  {UDID_A}) echo "세진의 iPhone" ;;\n'
                         f'  {UDID_B}) echo "와이프의 iPhone" ;;\n'
                         '  *) echo "iPhone" ;;\n'
                         'esac')
        self._write_stub("idevicepair", "exit 0")
        # ifuse 는 단일 스레드(-s)로 마운트해야 합니다 (libimobiledevice/ifuse#107 손상 방지)
        self._write_stub("ifuse",
                         'case " $* " in *" -s "*) ;; *) echo "ifuse 에 -s 옵션이 없습니다" >&2; exit 9 ;; esac\n'
                         'mnt=""; for a in "$@"; do mnt="$a"; done\n'
                         'cp -a "$FAKE_PHONE_DIR/." "$mnt/"\nexit 0')

    @staticmethod
    def folder_of(ts):
        dt = datetime.fromtimestamp(ts)
        return f"{dt.year % 100:02d}년도/{dt:%Y%m}"

    def _write_stub(self, name, body):
        path = self.stub / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def env_for(self, overrides=None):
        env = os.environ.copy()
        for key in self.ENV_KEYS:
            env.pop(key, None)
        env.update({
            "DEST_DIR": str(self.dest),
            "REQUIRE_MOUNT": "0",
            "RUN_INDEX": "0",
            "DRY_RUN": "0",
            "EXCLUDE_AAE": "1",
            "LAYOUT": "pictures",
            "DEVICE_WAIT_SECONDS": "0",
            "LOCK_FILE": str(self.lock),
            "LOG_FILE": str(self.log),
            "STATE_FILE": "",
            "MOUNT_DIR": str(self.mnt),
            "DEST_MOUNT": "",
            "REPO_DIR": "",
            "INDEX_CMD": "",
            "SOURCE_DIR": "",
            "DEVICES_FILE": str(self.devices_file),
            "STATUS_FILE": str(self.status_file),
            "AUTO_TRIGGER": "0",
            "AUTO_SYNC_DEFAULT": "",
            "FAKE_PHONE_DIR": str(self.phone),
            "PATH": f"{self.stub}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        })
        if overrides:
            env.update(overrides)
        return env

    def run_sync(self, *args, **env_overrides):
        return subprocess.run(
            [str(SCRIPT), "--config", str(self.empty_conf), *args],
            capture_output=True, text=True, env=self.env_for(env_overrides), timeout=60,
        )

    def read_status(self):
        return json.loads(self.status_file.read_text(encoding="utf-8"))

    def read_devices(self):
        return json.loads(self.devices_file.read_text(encoding="utf-8"))

    def write_devices(self, devices, enabled=True, auto_sync_default=True):
        self.data.mkdir(parents=True, exist_ok=True)
        self.devices_file.write_text(json.dumps({
            "devices": devices, "config": {"enabled": enabled, "auto_sync_default": auto_sync_default},
        }, ensure_ascii=False), encoding="utf-8")

    def device_entry(self, alias, subfolder, auto_sync=True):
        return {"alias": alias, "subfolder": subfolder, "auto_sync": auto_sync, "device_name": "",
                "last_seen": None, "last_sync_at": None, "last_copied": 0, "last_skipped": 0,
                "last_failed": 0, "last_error": None}

    # ---- 기본 다중 기기
    def test_two_devices_write_shared_pictures_folders_with_per_device_state(self):
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        # 사진은 기기와 상관없이 Pictures/<YY년도>/<YYYYMM>/ 에 저장됩니다 (기기별 DCIM 하위 폴더 없음)
        self.assertEqual((self.dest / self.folder_dec / "IMG_0001.HEIC").read_bytes(), b"heic-photo-data")
        self.assertTrue((self.dest / self.folder_jan / "IMG_0002.MOV").is_file())
        self.assertTrue((self.dest / self.folder_mar / "IMG_0003.JPG").is_file())
        self.assertFalse((self.dest / self.folder_dec / "IMG_0001.AAE").exists())
        self.assertFalse((self.dest / "DCIM").exists(), "기기별 DCIM 구조가 아니라 Pictures 폴더에 저장합니다")
        self.assertFalse((self.dest / "00008110").exists())
        # 이미 복사한 기록(.iphone-usb-sync.<하위 폴더>.state)은 기기마다 따로 둡니다
        first_state = (self.dest / ".iphone-usb-sync.00008110.state").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(first_state), 3)
        self.assertTrue(any(line.startswith(f"100APPLE/IMG_0001.HEIC\t15\t{self.folder_dec}/IMG_0001.HEIC\t") for line in first_state))
        # 두 번째 기기도 같은 파일을 보내면 이름·내용이 같은 기존 사진으로 보고 건너뜁니다 (덮어쓰지 않음)
        second_state = (self.dest / ".iphone-usb-sync.00008030.state").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(second_state), 3)
        self.assertIn("같은 이름·같은 내용이 이미 있어 건너뜀", result.stdout)

        devices = self.read_devices()
        self.assertEqual(set(devices["devices"]), {UDID_A, UDID_B})
        # 먼저 처리된 기기 A 가 3개를 저장하고, 기기 B 는 같은 사진이라 건너뜀
        for udid, short, name, copied in ((UDID_A, "00008110", "세진의 iPhone", 3), (UDID_B, "00008030", "와이프의 iPhone", 0)):
            entry = devices["devices"][udid]
            self.assertEqual(entry["subfolder"], short)
            self.assertEqual(entry["device_name"], name)
            self.assertTrue(entry["auto_sync"])
            self.assertEqual(entry["last_copied"], copied)
            self.assertEqual(entry["last_skipped"], 0 if copied else 3)
            self.assertIsNone(entry["last_error"])
            self.assertTrue(entry["last_seen"])
            self.assertTrue(entry["last_sync_at"])

        st = self.read_status()
        for key in ("connected_devices", "active", "udid", "device_name", "alias", "state", "total",
                    "copied", "skipped", "failed", "current_file", "updated_at", "last_error",
                    "last_sync_at", "recent"):
            self.assertIn(key, st)
        self.assertIs(st["active"], False)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["total"], 3)
        self.assertEqual(st["copied"], 0)
        self.assertEqual(st["skipped"], 3)
        self.assertEqual(st["failed"], 0)
        self.assertIs(st["dry_run"], False)
        self.assertEqual(len(st["connected_devices"]), 2)
        self.assertIn(st["udid"], (UDID_A, UDID_B))
        self.assertTrue(st["updated_at"])
        self.assertIsNone(st["last_error"])
        self.assertTrue(any("복사 완료" in item["message"] for item in st["recent"]))
        # 원자적 쓰기: data 폴더에 임시 .tmp 파일이 남지 않아야 합니다
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.endswith(".tmp")], [])

    def test_registered_alias_subfolder_and_auto_sync_false_skip(self):
        self.write_devices({
            UDID_A: self.device_entry("세진 iPhone", "sejin", True),
            UDID_B: self.device_entry("와이프 iPhone", "wife", False),
        })
        result = self.run_sync(AUTO_TRIGGER="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.dest / self.folder_dec / "IMG_0001.HEIC").is_file())
        self.assertFalse((self.dest / ".iphone-usb-sync.wife.state").exists(), "자동 복사가 꺼진 기기는 자동 실행에서 건너뛰어야 합니다")
        self.assertIn("자동 복사가 꺼져 있어 건너뜁니다", result.stdout)
        self.assertIn("와이프 iPhone", result.stdout)

        devices = self.read_devices()
        self.assertIsNotNone(devices["devices"][UDID_A]["last_sync_at"])
        self.assertIsNone(devices["devices"][UDID_B]["last_sync_at"])
        self.assertIsNotNone(devices["devices"][UDID_B]["last_seen"], "건너뛴 기기도 마지막 연결은 기록")
        self.assertEqual(devices["devices"][UDID_A]["alias"], "세진 iPhone")
        self.assertEqual(devices["devices"][UDID_A]["subfolder"], "sejin")

        # AUTO_TRIGGER 가 아니면(대시보드에서 '지금 복사') auto_sync 가 꺼져 있어도 복사합니다
        result = self.run_sync(AUTO_TRIGGER="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.dest / ".iphone-usb-sync.wife.state").is_file())
        self.assertTrue((self.dest / self.folder_dec / "IMG_0001.HEIC").is_file())
        st = self.read_status()
        self.assertEqual(st["alias"], "와이프 iPhone")
        self.assertEqual(st["subfolder"], "wife")

    def test_udid_flag_only_targets_one_device(self):
        self.write_devices({
            UDID_A: self.device_entry("세진 iPhone", "sejin", True),
            UDID_B: self.device_entry("와이프 iPhone", "wife", True),
        })
        result = self.run_sync("--udid", UDID_A)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.dest / self.folder_dec / "IMG_0001.HEIC").is_file())
        self.assertFalse((self.dest / ".iphone-usb-sync.wife.state").exists())
        devices = self.read_devices()
        self.assertIsNotNone(devices["devices"][UDID_A]["last_sync_at"])
        self.assertIsNone(devices["devices"][UDID_B]["last_sync_at"])
        st = self.read_status()
        self.assertEqual(st["udid"], UDID_A)
        self.assertEqual(st["alias"], "세진 iPhone")
        self.assertEqual(st["device_name"], "세진의 iPhone")
        self.assertEqual(st["subfolder"], "sejin")
        self.assertEqual(st["copied"], 3)

        # --udid=UDID 형식도 받음
        new_file = self.dcim / "100APPLE" / "IMG_0004.HEIC"
        new_file.write_bytes(b"new-photo")
        os.utime(new_file, (self.stamp_dec, self.stamp_dec))
        result = self.run_sync(f"--udid={UDID_A}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.dest / self.folder_dec / "IMG_0004.HEIC").read_bytes(), b"new-photo")
        self.assertEqual(self.read_status()["copied"], 1)
        self.assertEqual(self.read_status()["skipped"], 3)

    def test_unregistered_device_skipped_when_auto_sync_default_false(self):
        self.write_devices({}, enabled=True, auto_sync_default=False)
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.dest.exists() and any(p.is_file() for p in self.dest.rglob("*")))
        self.assertFalse((self.dest / "00008110").exists())
        self.assertIn("등록되지 않은 기기", result.stdout)
        self.assertEqual(self.read_devices()["devices"], {})

    def test_enabled_false_skips_everything(self):
        self.write_devices({UDID_A: self.device_entry("세진 iPhone", "sejin", True)}, enabled=False)
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.dest.exists() and any(p.is_file() for p in self.dest.rglob("*")))
        self.assertIn("꺼져 있어 건너뜁니다", result.stdout)

    def test_dry_run_reports_plan_without_copying(self):
        self.write_devices({UDID_A: self.device_entry("세진 iPhone", "sejin", True)})
        result = self.run_sync("--udid", UDID_A, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.dest.exists())
        st = self.read_status()
        self.assertIs(st["dry_run"], True)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["total"], 3)     # 제외(.AAE·AppleDouble·.DS_Store)는 빠진 개수
        self.assertEqual(st["copied"], 3)    # 복사 예정 개수
        self.assertIs(st["active"], False)

    def test_source_mode_writes_pictures_layout_and_status(self):
        result = self.run_sync("--source", str(self.phone))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.dest / self.folder_dec / "IMG_0001.HEIC").is_file())
        self.assertTrue((self.dest / ".iphone-usb-sync.state").is_file())
        self.assertFalse(self.devices_file.exists(), "--source 시험은 기기 등록부를 만들지 않습니다")
        st = self.read_status()
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["total"], 3)
        self.assertEqual(st["copied"], 3)
        self.assertIs(st["active"], False)


# ---------------------------------------------------------------- 4. 프론트엔드·설치 파일

class FrontendAssetTest(unittest.TestCase):
    def test_js_syntax_passes_esprima(self):
        esprima.parseScript(JS)

    def test_dashboard_has_admin_only_usb_panel_and_script(self):
        self.assertIn('id="iphoneUsbPanel"', TEMPLATE)
        for needle in ('id="usbBadge"', 'id="usbStatusLine"', 'id="usbDevices"', 'id="usbSyncAllBtn"',
                       'id="usbEnabled"', 'id="usbAutoDefault"', 'id="usbRecent"', "📱 iPhone USB 자동 복사"):
            self.assertIn(needle, TEMPLATE)
        self.assertIn("filename='iphone_usb.js'", TEMPLATE)
        self.assertIn("window.iphoneUsbPanel.open()", TEMPLATE)
        # 패널은 관리자 전용 블록 안에 있어야 합니다
        panel_at = TEMPLATE.index('id="iphoneUsbPanel"')
        if_at = TEMPLATE.rfind("{% if is_admin_user %}", 0, panel_at)
        endif_at = TEMPLATE.find("{% endif %}", if_at)
        self.assertNotEqual(if_at, -1)
        self.assertLess(if_at, panel_at)
        self.assertGreater(endif_at, panel_at)
        # 패널에서 쓰는 API 경로와 id 가 JS 와 맞는지
        for needle in ("/api/iphone-usb", "/status", "/sync", "/config", "/devices/",
                       "usbDevices", "usbBadge", "usbStatusLine", "usbSyncAllBtn", "usbEnabled",
                       "usbAutoDefault", "usbRecent", "usbInstallHint", "usbNote"):
            self.assertIn(needle, JS)

    def test_runtime_files_gitignored_and_service_sets_auto_trigger(self):
        self.assertIn("/data/iphone_usb_*", GITIGNORE)
        service = SERVICE.read_text(encoding="utf-8")
        self.assertIn('Environment="AUTO_TRIGGER=1"', service)
        self.assertIn("ExecStart=/usr/local/bin/iphone-usb-sync.sh", service)


if __name__ == "__main__":
    unittest.main()
