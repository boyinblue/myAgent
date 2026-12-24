#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🧩 플러그인 · 엔진 설치 허브 API 테스트 — ffmpeg · rclone 상태, whisper .venv 설치

- GET  /api/plugins/status  : 관리자 전용. ffmpeg/ffprobe·rclone 실제 설치·버전, whisper 상태.
  - 비로그인 401 login_required · 로그인 비관리자 403 admin_required.
  - 외부 명령은 shell=False 고정 인자 배열 + 3초 타임아웃, rclone 은 버전만(설정·토큰 없음).
- POST /api/plugins/whisper/install : 관리자 전용 + 기존 CSRF 보호.
  - sys.executable(.venv) -m pip install --no-cache-dir --prefer-binary faster-whisper (sudo·apt 없음).
  - 백그라운드 스레드 · 중복 실행 방지 · idle/installing/done/error 상태와 로그 요약.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_plugins_api.py' -v
"""

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import app as dashboard_app  # noqa: E402
import plugins as plugins_api  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _write_exe(folder: Path, name: str, body: str):
    path = folder / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class PluginsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        plugins_api.reset_whisper_install_state()
        self.addCleanup(plugins_api.reset_whisper_install_state)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def _set_whisper(self, installed=False, version=None):
        """whisper 패키지 설치 여부·버전을 mock 으로 고정."""
        def is_installed(name):
            return bool(installed) and name in plugins_api.WHISPER_REQUIRED_MODULES
        return (
            mock.patch.object(plugins_api, "_module_installed", side_effect=is_installed),
            mock.patch.object(plugins_api, "_package_version",
                              side_effect=lambda dist: version if installed else None),
        )

    # ---- 1. 접근 제한 (401 · 403 · CSRF) ----

    def test_unauthenticated_requests_are_blocked_with_401(self):
        logout(self.client)
        for method, path in (("get", "/api/plugins/status"), ("post", "/api/plugins/whisper/install")):
            resp = self.call(method, path)
            self.assertEqual(resp.status_code, 401, f"{method} {path}")
            self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_non_admin_requests_are_blocked_with_403_admin_required(self):
        self.make_admin(False)
        for method, path in (("get", "/api/plugins/status"), ("post", "/api/plugins/whisper/install")):
            resp = self.call(method, path)
            self.assertEqual(resp.status_code, 403, f"{method} {path}")
            data = resp.get_json() or {}
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_install_post_is_protected_by_csrf_same_origin_check(self):
        self.make_admin(True)
        p1, p2 = self._set_whisper(False)
        with p1, p2, mock.patch.object(plugins_api.subprocess, "Popen") as popen:
            resp = self.call("post", "/api/plugins/whisper/install",
                             headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json() or {}
        self.assertEqual(data.get("code"), "csrf_failed")
        popen.assert_not_called()

    # ---- 2. 상태 조회: 실제 바이너리 (fake 실행 파일) ----

    def test_status_reads_real_versions_of_ffmpeg_ffprobe_rclone(self):
        bin_dir = self.tmp_path / "bin"
        bin_dir.mkdir()
        _write_exe(bin_dir, "ffmpeg", 'echo "ffmpeg version 8.0.1-test Copyright (c) 2000-2025 the FFmpeg developers"\n'
                                      'echo "built with gcc"\nexit 0\n')
        _write_exe(bin_dir, "ffprobe", 'echo "ffprobe version 8.0.1-test Copyright (c) 2007-2025 the FFmpeg developers"\n'
                                       'exit 0\n')
        # rclone 은 첫 줄 뒤에 설정 경로·토큰 같은 다른 줄이 있어도 절대 노출하면 안 됩니다
        _write_exe(bin_dir, "rclone", 'echo "rclone v1.76.0-test"\n'
                                      'echo "- os/version: ubuntu 24.04"\n'
                                      'echo "Config file: /home/secret/.config/rclone/rclone.conf"\n'
                                      'echo "token = super-secret-token"\n'
                                      'exit 0\n')
        self.make_admin(True)
        p1, p2 = self._set_whisper(False)
        env = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
               "DASHBOARD_FFMPEG": "", "DASHBOARD_FFPROBE": ""}
        with p1, p2, mock.patch.dict(os.environ, env):
            resp = self.call("get", "/api/plugins/status")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        raw = resp.get_data(as_text=True)
        data = resp.get_json()
        self.assertTrue(data.get("ok"))
        plugins = data["plugins"]
        ff = plugins["ffmpeg"]
        self.assertTrue(ff["installed"])
        self.assertTrue(ff["path"].endswith("/ffmpeg"))
        self.assertEqual(ff["version"], "8.0.1-test")
        self.assertEqual(ff["managed_by"], "system")
        self.assertTrue(ff["ffprobe"]["installed"])
        self.assertEqual(ff["ffprobe"]["version"], "8.0.1-test")
        rc = plugins["rclone"]
        self.assertTrue(rc["installed"])
        self.assertEqual(rc["version"], "v1.76.0-test")
        self.assertEqual(rc["managed_by"], "system")
        # rclone 설정 경로·토큰은 응답 어디에도 없어야 합니다
        self.assertNotIn("secret", raw)
        self.assertNotIn("rclone.conf", raw)
        wh = plugins["whisper"]
        self.assertFalse(wh["installed"])
        self.assertEqual(wh["status"], "idle")
        self.assertEqual(wh["managed_by"], "venv")
        self.assertEqual(wh["package"], "faster-whisper")
        self.assertIsNone(wh["version"])

    def test_status_reports_missing_binaries_without_error(self):
        self.make_admin(True)
        p1, p2 = self._set_whisper(False)
        with p1, p2, mock.patch.object(plugins_api, "_which", return_value=None):
            resp = self.call("get", "/api/plugins/status")
        self.assertEqual(resp.status_code, 200)
        plugins = (resp.get_json() or {})["plugins"]
        self.assertFalse(plugins["ffmpeg"]["installed"])
        self.assertIsNone(plugins["ffmpeg"]["version"])
        self.assertFalse(plugins["ffmpeg"]["ffprobe"]["installed"])
        self.assertFalse(plugins["rclone"]["installed"])
        self.assertIsNone(plugins["rclone"]["version"])

    def test_status_survives_version_command_timeout(self):
        self.make_admin(True)
        p1, p2 = self._set_whisper(True, version="1.2.1")
        with p1, p2, mock.patch.object(plugins_api, "_which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(plugins_api.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired("ffmpeg", 3)):
            resp = self.call("get", "/api/plugins/status")
        self.assertEqual(resp.status_code, 200)
        plugins = (resp.get_json() or {})["plugins"]
        self.assertTrue(plugins["ffmpeg"]["installed"])
        self.assertIsNone(plugins["ffmpeg"]["version"])
        self.assertTrue(plugins["rclone"]["installed"])
        self.assertIsNone(plugins["rclone"]["version"])
        self.assertTrue(plugins["whisper"]["installed"])
        self.assertEqual(plugins["whisper"]["version"], "1.2.1")

    def test_version_command_uses_fixed_argv_and_short_timeout_without_shell(self):
        self.make_admin(True)
        p1, p2 = self._set_whisper(False)
        seen = []

        class FakeCompleted:
            stdout = "ffmpeg version 7.0.0 Copyright\n"

        def fake_run(argv, **kwargs):
            seen.append((list(argv), kwargs))
            return FakeCompleted()

        with p1, p2, mock.patch.object(plugins_api, "_which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(plugins_api.subprocess, "run", side_effect=fake_run):
            self.call("get", "/api/plugins/status")
        self.assertEqual(len(seen), 3)   # ffmpeg · ffprobe · rclone
        for argv, kwargs in seen:
            self.assertIsInstance(argv, list)
            self.assertFalse(kwargs.get("shell", False))
            self.assertLessEqual(kwargs.get("timeout", 99), 3.0)
            self.assertGreater(kwargs.get("timeout", 0), 0)
        self.assertEqual(seen[0][0], ["/usr/bin/ffmpeg", "-version"])
        self.assertEqual(seen[2][0], ["/usr/bin/ffmpeg", "version"])

    # ---- 3. whisper 설치 명령 (sudo·apt 금지 · .venv Python) ----

    def test_whisper_install_command_uses_current_venv_python_without_sudo_or_apt(self):
        cmd = plugins_api.whisper_install_command()
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1:4], ["-m", "pip", "install"])
        self.assertIn("--no-cache-dir", cmd)
        self.assertIn("--prefer-binary", cmd)
        self.assertIn("faster-whisper", cmd)
        joined = " ".join(cmd).lower()
        for forbidden in ("sudo", "apt ", "apt-get", "shell=True"):
            self.assertNotIn(forbidden, joined)
        argv = plugins_api._install_argv()
        self.assertTrue(all(isinstance(part, str) for part in argv))
        self.assertTrue(argv[-len(cmd):] == cmd)

    def test_whisper_install_when_already_installed(self):
        self.make_admin(True)
        p1, p2 = self._set_whisper(True, version="1.2.1")
        with p1, p2, mock.patch.object(plugins_api.subprocess, "Popen") as popen:
            resp = self.call("post", "/api/plugins/whisper/install")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "installed")
        self.assertFalse(data["started"])
        self.assertTrue(data["whisper"]["installed"])
        self.assertEqual(data["whisper"]["version"], "1.2.1")
        popen.assert_not_called()

    def test_install_route_starts_once_polls_and_reports_done(self):
        self.make_admin(True)
        gate = threading.Event()
        installed_flag = {"v": False}
        lines = ["Collecting faster-whisper\n", "Installing collected packages\n"]
        state = {"proc": None, "kwargs": None}

        class BlockingProc:
            def __init__(self):
                self.pid = 22
                self.stdout = iter(lines)
                self.wait_calls = 0

            def wait(self):
                self.wait_calls += 1
                gate.wait(timeout=5)
                installed_flag["v"] = True
                return 0

        def fake_popen(argv, **kwargs):
            state["kwargs"] = kwargs
            if state["proc"] is None:
                state["proc"] = BlockingProc()
            return state["proc"]

        def is_installed(name):
            if installed_flag["v"]:
                return name in plugins_api.WHISPER_REQUIRED_MODULES
            return False

        with mock.patch.object(plugins_api, "_module_installed", side_effect=is_installed), \
                mock.patch.object(plugins_api, "_package_version",
                                  side_effect=lambda dist: "1.2.1" if installed_flag["v"] else None), \
                mock.patch.object(plugins_api, "_install_argv",
                                  side_effect=lambda cmd=None: list(cmd or plugins_api.whisper_install_command())), \
                mock.patch.object(plugins_api, "_run_version", return_value=None), \
                mock.patch.object(plugins_api.subprocess, "Popen", side_effect=fake_popen) as popen:
            resp = self.call("post", "/api/plugins/whisper/install")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["status"], "installing")
            self.assertTrue(data["started"])
            self.assertEqual(data["whisper"]["status"], "installing")
            # Popen 은 고정 인자 배열 · shell 미사용이어야 합니다
            argv = popen.call_args[0][0]
            self.assertIsInstance(argv, list)
            self.assertIn("faster-whisper", argv)
            self.assertFalse(state["kwargs"].get("shell", False))
            # 두 번째 클릭 — 중복 실행 방지
            resp2 = self.call("post", "/api/plugins/whisper/install").get_json()
            self.assertEqual(resp2["status"], "installing")
            self.assertFalse(resp2["started"])
            self.assertEqual(popen.call_count, 1)
            mid = self.call("get", "/api/plugins/status").get_json()["plugins"]["whisper"]
            self.assertEqual(mid["status"], "installing")
            gate.set()
            plugins_api._install["thread"].join(timeout=5)
            end = self.call("get", "/api/plugins/status").get_json()["plugins"]["whisper"]
        self.assertEqual(end["status"], "done")
        self.assertTrue(end["installed"])
        self.assertEqual(end["version"], "1.2.1")
        self.assertIsNone(end["error"])
        self.assertEqual(end["returncode"], 0)
        log_text = "\n".join(end["log_tail"])
        self.assertIn("Collecting faster-whisper", log_text)
        self.assertIn("설치 완료", log_text)

    def test_install_route_failure_state(self):
        self.make_admin(True)

        class FakeProc:
            pid = 33
            stdout = iter(["ERROR: Could not find a version\n"])

            def wait(self):
                return 1

        with mock.patch.object(plugins_api, "_module_installed", side_effect=lambda name: False), \
                mock.patch.object(plugins_api, "_install_argv",
                                  side_effect=lambda cmd=None: list(cmd or plugins_api.whisper_install_command())), \
                mock.patch.object(plugins_api, "_run_version", return_value=None), \
                mock.patch.object(plugins_api.subprocess, "Popen", return_value=FakeProc()):
            resp = self.call("post", "/api/plugins/whisper/install")
            self.assertEqual(resp.status_code, 200)
            plugins_api._install["thread"].join(timeout=5)
            data = self.call("get", "/api/plugins/status").get_json()["plugins"]["whisper"]
        self.assertEqual(data["status"], "error")
        self.assertFalse(data["installed"])
        self.assertIn("ERROR: Could not find a version", "\n".join(data["log_tail"]))
        self.assertIn("pip install 실패", data["error"])
        self.assertEqual(data["returncode"], 1)

    def test_install_route_reports_error_when_package_missing_after_success(self):
        self.make_admin(True)

        class FakeProc:
            pid = 44
            stdout = iter(["Successfully installed faster-whisper-1.2.1\n"])

            def wait(self):
                return 0

        with mock.patch.object(plugins_api, "_module_installed", side_effect=lambda name: False), \
                mock.patch.object(plugins_api, "_install_argv",
                                  side_effect=lambda cmd=None: list(cmd or plugins_api.whisper_install_command())), \
                mock.patch.object(plugins_api, "_run_version", return_value=None), \
                mock.patch.object(plugins_api.subprocess, "Popen", return_value=FakeProc()):
            self.call("post", "/api/plugins/whisper/install")
            plugins_api._install["thread"].join(timeout=5)
            data = self.call("get", "/api/plugins/status").get_json()["plugins"]["whisper"]
        self.assertEqual(data["status"], "error")
        self.assertIn("faster-whisper 패키지를 찾지 못했습니다", data["error"])


if __name__ == "__main__":
    unittest.main()
