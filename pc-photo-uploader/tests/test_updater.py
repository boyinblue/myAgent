#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""자동 업데이트 테스트 — 버전 파싱/비교 · GitHub Releases 응답 해석 · 업데이트 확인(오류/동일/새 버전) ·
SHA-256 검증 다운로드 · 교체 .bat 스크립트.

실행: python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import updater  # noqa: E402
from version import EXE_ASSET_NAME, LATEST_JSON_ASSET_NAME  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):  # noqa: N802
        route = self.routes.get(self.path)
        if route is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")
            return
        status, body, content_type = route
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 테스트 출력을 조용히
        pass


class _ServerMixin:
    def start_server(self, routes):
        handler = type("TestHandler", (_Handler,), {"routes": routes})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_address[1]}"


def release_payload(base, *, tag="v1.2.0", sha256=None, with_meta=True, exe_name=EXE_ASSET_NAME):
    assets = [{
        "name": exe_name,
        "browser_download_url": f"{base}/MyAgentUploader-{tag}.exe",
        "size": 1234,
        "digest": (f"sha256:{sha256}" if sha256 else None),
    }]
    if with_meta:
        assets.append({"name": LATEST_JSON_ASSET_NAME, "browser_download_url": f"{base}/latest.json"})
    return {"tag_name": tag, "html_url": f"{base}/releases/{tag}", "body": "변경 내용",
            "draft": False, "prerelease": False, "assets": assets}


class VersionCompareTest(unittest.TestCase):
    def test_parse_version_accepts_tag_forms(self):
        self.assertEqual(updater.parse_version("v1.1.0"), (1, 1, 0))
        self.assertEqual(updater.parse_version("1.1.0"), (1, 1, 0))
        self.assertEqual(updater.parse_version("V2.10.3"), (2, 10, 3))
        self.assertEqual(updater.parse_version("1.2.0-beta.1"), (1, 2, 0))

    def test_parse_version_rejects_invalid(self):
        for bad in ("", "latest", "1.2", "abc", None):
            with self.assertRaises(ValueError):
                updater.parse_version(bad)

    def test_normalize_version(self):
        self.assertEqual(updater.normalize_version("v1.2.0"), "1.2.0")
        self.assertEqual(updater.normalize_version(" 1.2.0 "), "1.2.0")
        with self.assertRaises(ValueError):
            updater.normalize_version("release")

    def test_is_newer(self):
        self.assertTrue(updater.is_newer("1.2.0", "1.1.0"))
        self.assertTrue(updater.is_newer("1.1.1", "1.1.0"))
        self.assertTrue(updater.is_newer("2.0.0", "1.9.9"))
        self.assertFalse(updater.is_newer("1.1.0", "1.1.0"))
        self.assertFalse(updater.is_newer("1.0.9", "1.1.0"))
        # 숫자 비교 (문자열 비교라면 '1.10.0' < '1.9.0' 이 됨)
        self.assertTrue(updater.is_newer("1.10.0", "1.9.0"))


class ReleasePayloadTest(unittest.TestCase):
    def test_parse_release_payload(self):
        payload = release_payload("https://example.test", sha256="a" * 64)
        info = updater.parse_release_payload(payload)
        self.assertEqual(info.version, "1.2.0")
        self.assertEqual(info.tag, "v1.2.0")
        self.assertEqual(info.download_url, "https://example.test/MyAgentUploader-v1.2.0.exe")
        self.assertEqual(info.sha256, "a" * 64)
        self.assertEqual(info.size, 1234)
        self.assertEqual(info.notes, "변경 내용")
        self.assertEqual(info.latest_json_url, "https://example.test/latest.json")

    def test_parse_release_payload_errors(self):
        good = release_payload("https://example.test", sha256="a" * 64)
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload("not a dict")
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(release_payload("https://example.test", exe_name="other.exe"))
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(dict(good, draft=True))
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(dict(good, prerelease=True))
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(dict(good, tag_name="not-a-version"))
        no_url = release_payload("https://example.test")
        no_url["assets"][0]["browser_download_url"] = ""
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(no_url)


class FetchLatestReleaseTest(_ServerMixin, unittest.TestCase):
    def test_fetch_uses_latest_json_for_sha256_and_notes(self):
        routes = {}
        server, base = self.start_server(routes)
        routes["/releases/latest"] = (200, json.dumps(
            release_payload(base, sha256="a" * 64)).encode("utf-8"), "application/json")
        routes["/latest.json"] = (200, json.dumps({
            "version": "1.2.0", "sha256": "b" * 64, "size": 4321, "notes": "릴리스 노트"}).encode("utf-8"),
            "application/json")
        info = updater.fetch_latest_release(api_url=f"{base}/releases/latest", timeout=5)
        self.assertEqual(info.version, "1.2.0")
        self.assertEqual(info.sha256, "b" * 64)
        self.assertEqual(info.size, 4321)
        self.assertEqual(info.notes, "릴리스 노트")
        self.assertEqual(info.download_url, f"{base}/MyAgentUploader-v1.2.0.exe")

    def test_fetch_falls_back_to_asset_digest_without_latest_json(self):
        routes = {}
        server, base = self.start_server(routes)
        routes["/releases/latest"] = (200, json.dumps(
            release_payload(base, sha256="c" * 64, with_meta=False)).encode("utf-8"), "application/json")
        info = updater.fetch_latest_release(api_url=f"{base}/releases/latest", timeout=5)
        self.assertEqual(info.sha256, "c" * 64)
        self.assertEqual(info.latest_json_url, "")
        self.assertEqual(info.notes, "변경 내용")

    def test_fetch_http_404_raises_update_error(self):
        server, base = self.start_server({})
        with self.assertRaises(updater.UpdateError):
            updater.fetch_latest_release(api_url=f"{base}/releases/latest", timeout=5)

    def test_fetch_network_error_raises_update_error(self):
        # 서버를 띄웠다가 바로 내려 닫힌 포트 → 연결 실패
        server, base = self.start_server({})
        server.shutdown()
        server.server_close()
        with self.assertRaises(updater.UpdateError):
            updater.fetch_latest_release(api_url=f"{base}/releases/latest", timeout=2)


class CheckForUpdateTest(unittest.TestCase):
    def make_release(self, version):
        return updater.ReleaseInfo(version=version, tag=f"v{version}",
                                   download_url="https://example.test/MyAgentUploader.exe")

    def test_new_version_available(self):
        result = updater.check_for_update("1.1.0", fetch=lambda: self.make_release("1.2.0"))
        self.assertEqual(result.status, updater.STATUS_UPDATE_AVAILABLE)
        self.assertEqual(result.current_version, "1.1.0")
        self.assertEqual(result.release.version, "1.2.0")
        self.assertIsNone(result.error)

    def test_same_version_is_up_to_date(self):
        result = updater.check_for_update("1.2.0", fetch=lambda: self.make_release("1.2.0"))
        self.assertEqual(result.status, updater.STATUS_UP_TO_DATE)
        self.assertIsNone(result.error)

    def test_older_remote_version_is_up_to_date(self):
        result = updater.check_for_update("1.3.0", fetch=lambda: self.make_release("1.2.0"))
        self.assertEqual(result.status, updater.STATUS_UP_TO_DATE)

    def test_network_error_is_reported_not_raised(self):
        def boom():
            raise updater.UpdateError("연결하지 못했습니다")
        result = updater.check_for_update("1.1.0", fetch=boom)
        self.assertEqual(result.status, updater.STATUS_ERROR)
        self.assertIsNone(result.release)
        self.assertIn("연결하지 못했습니다", result.error)

    def test_unexpected_error_is_reported_not_raised(self):
        def boom():
            raise RuntimeError("unexpected")
        result = updater.check_for_update("1.1.0", fetch=boom)
        self.assertEqual(result.status, updater.STATUS_ERROR)
        self.assertIn("RuntimeError", result.error)

    def test_invalid_remote_version_is_error(self):
        result = updater.check_for_update("1.1.0", fetch=lambda: self.make_release("weird"))
        self.assertEqual(result.status, updater.STATUS_ERROR)


class DownloadUpdateTest(_ServerMixin, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = b"new exe bytes " * 1000
        self.good_sha = hashlib.sha256(self.data).hexdigest()
        self.routes = {}
        self.server, self.base = self.start_server(self.routes)
        self.routes["/MyAgentUploader-v1.2.0.exe"] = (200, self.data, "application/octet-stream")

    def make_release(self, sha256, size=None):
        return updater.ReleaseInfo(version="1.2.0", tag="v1.2.0",
                                   download_url=f"{self.base}/MyAgentUploader-v1.2.0.exe",
                                   sha256=sha256, size=len(self.data) if size is None else size)

    def test_download_verifies_sha256_and_reports_progress(self):
        dest = self.tmp / "upd"
        seen = []
        path = updater.download_update(self.make_release(self.good_sha), dest_dir=dest,
                                       progress=lambda done, total: seen.append((done, total)), timeout=5)
        self.assertEqual(path, dest / "MyAgentUploader-1.2.0.exe")
        self.assertEqual(path.read_bytes(), self.data)
        self.assertFalse((dest / "MyAgentUploader-1.2.0.exe.part").exists())
        self.assertTrue(seen)
        self.assertEqual(seen[-1], (len(self.data), len(self.data)))

    def test_download_sha256_mismatch_removes_temp_file(self):
        dest = self.tmp / "upd"
        with self.assertRaises(updater.UpdateError) as ctx:
            updater.download_update(self.make_release("f" * 64), dest_dir=dest, timeout=5)
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertEqual(list(dest.iterdir()), [])

    def test_download_without_sha256_is_allowed(self):
        dest = self.tmp / "upd"
        path = updater.download_update(self.make_release(None), dest_dir=dest, timeout=5)
        self.assertEqual(path.read_bytes(), self.data)

    def test_download_cancel_leaves_no_files(self):
        dest = self.tmp / "upd"
        with self.assertRaises(updater.UpdateCancelled):
            updater.download_update(self.make_release(self.good_sha), dest_dir=dest,
                                    cancel=lambda: True, timeout=5)
        self.assertEqual(list(dest.iterdir()), [])

    def test_download_http_error_raises(self):
        dest = self.tmp / "upd"
        release = updater.ReleaseInfo(version="1.2.0", tag="v1.2.0",
                                      download_url=f"{self.base}/missing.exe", sha256=None)
        with self.assertRaises(updater.UpdateError):
            updater.download_update(release, dest_dir=dest, timeout=5)
        self.assertEqual(list(dest.iterdir()), [])


class UpdateScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.new = self.tmp / "upd" / "MyAgentUploader-1.2.0.exe"
        self.new.parent.mkdir()
        self.new.write_bytes(b"new")
        self.target = self.tmp / "MyAgentUploader.exe"
        self.target.write_bytes(b"old")

    def read_bat(self, path):
        # universal newline 변환 없이 원문(\r\n) 그대로 읽습니다
        return path.read_bytes().decode(updater._bat_encoding())

    def test_script_waits_for_pid_replaces_and_restarts(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        self.assertEqual(bat, self.new.with_name("apply_update.bat"))
        text = self.read_bat(bat)
        self.assertIn("@echo off", text)
        self.assertIn(f'set "NEW={self.new}"', text)
        self.assertIn(f'set "TARGET={self.target}"', text)
        self.assertIn('set "OLD_PID=4321"', text)
        self.assertIn('tasklist /FI "PID eq %OLD_PID%"', text)
        self.assertIn(":waitloop", text)
        self.assertIn('move /Y "%NEW%" "%TARGET%"', text)
        self.assertIn('copy /Y "%NEW%" "%TARGET%"', text)
        self.assertIn('start "" /D "%TARGET_DIR%" "%TARGET%"', text)
        self.assertIn('del "%~f0"', text)
        self.assertIn("\r\n", text)

    def test_script_clears_pyinstaller_runtime_env(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        text = self.read_bat(bat)
        for var in ("_MEIPASS2", "PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
            self.assertIn(f'set "{var}="', text)
        # 환경변수 초기화는 스크립트 맨 위에서, 새 파일을 건드리기 전에 합니다
        self.assertLess(text.index('set "_MEIPASS2="'), text.index('move /Y'))
        self.assertLess(text.index('set "TCL_LIBRARY="'), text.index('start "" /D'))

    def test_script_uses_target_dir_and_delayed_start(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        text = self.read_bat(bat)
        self.assertIn(f'set "TARGET_DIR={self.target.parent}"', text)
        self.assertIn('start "" /D "%TARGET_DIR%" "%TARGET%"', text)
        replaced_at = text.index(":replaced")
        wait_at = text.index("ping -n 2 127.0.0.1 >nul", replaced_at)
        start_at = text.index('start "" /D "%TARGET_DIR%" "%TARGET%"')
        self.assertLess(replaced_at, wait_at)
        self.assertLess(wait_at, start_at)

    def test_script_waitloop_has_upper_bound_and_exact_pid_match(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        text = self.read_bat(bat)
        self.assertIn("set /a WAIT_TRIES=0", text)
        self.assertIn("set /a WAIT_TRIES+=1", text)
        self.assertIn("if %WAIT_TRIES% GEQ 30 goto wait_timeout", text)
        self.assertIn(':waitloop', text)
        self.assertIn('tasklist /FI "PID eq %OLD_PID%" /NH', text)
        self.assertIn('find /I " %OLD_PID% " >nul', text)
        self.assertIn(":wait_timeout", text)

    def test_script_logs_progress_to_apply_update_log(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        text = self.read_bat(bat)
        self.assertIn('set "LOG=%~dp0apply_update.log"', text)
        self.assertIn('>>"%LOG%" echo [%DATE% %TIME%]', text)
        for label in ("start:", "old process exited:", "wait timeout:", "replaced:", "replace failed:", "launch:"):
            self.assertIn(label, text)
        # 로그는 교체·재실행 뒤 정리 단계보다 앞에 남습니다
        self.assertLess(text.index("launch:"), text.index(":cleanup"))

    def test_script_starts_new_exe_before_cleaning_up_and_self_deleting(self):
        bat = updater.write_update_script(self.new, self.target, pid=4321)
        text = self.read_bat(bat)
        start_at = text.index('start "" /D "%TARGET_DIR%" "%TARGET%"')
        log_at = text.index("launch:")
        cleanup_at = text.index(":cleanup")
        del_new_at = text.index('if exist "%NEW%" del "%NEW%"')
        del_self_at = text.index('del "%~f0"')
        self.assertLess(start_at, log_at)
        self.assertLess(log_at, cleanup_at)
        self.assertLess(cleanup_at, del_new_at)
        self.assertLess(del_new_at, del_self_at)

    def test_script_without_pid_or_restart(self):
        bat = updater.write_update_script(self.new, self.target, pid=None, restart=False)
        text = self.read_bat(bat)
        self.assertNotIn(":waitloop", text)
        self.assertNotIn('start ""', text)
        self.assertIn('move /Y "%NEW%" "%TARGET%"', text)
        self.assertIn('set "_MEIPASS2="', text)

    def test_is_frozen_reflects_sys_frozen(self):
        with mock.patch.object(updater.sys, "frozen", True, create=True):
            self.assertTrue(updater.is_frozen())
        with mock.patch.object(updater.sys, "frozen", False, create=True):
            self.assertFalse(updater.is_frozen())

    def test_launch_update_script_runs_cmd_with_bat(self):
        bat = self.tmp / "apply_update.bat"
        bat.write_text("@echo off\r\n", encoding="utf-8")
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            updater.launch_update_script(bat)
        self.assertTrue(popen.called)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][0], "cmd.exe")
        self.assertEqual(args[0][1], "/c")
        self.assertEqual(Path(args[0][2]), bat)

    def test_launch_update_script_passes_clean_env_cwd_and_devnull(self):
        bat = self.tmp / "upd" / "apply_update.bat"
        bat.parent.mkdir(parents=True, exist_ok=True)
        bat.write_text("@echo off\r\n", encoding="utf-8")
        env = {
            "_MEIPASS2": r"C:\Temp\_MEI12345",
            "PYTHONHOME": r"C:\Temp\_MEI12345",
            "TCL_LIBRARY": r"C:\Temp\_MEI12345\tcl",
            "TK_LIBRARY": r"C:\Temp\_MEI12345\tcl\tk",
            "PATH": os.pathsep.join(["/tmp/_MEI12345", "/usr/bin"]),
            "USERNAME": "sejin",
        }
        with mock.patch.object(updater.subprocess, "Popen") as popen, \
                mock.patch.object(updater.os, "environ", env):
            updater.launch_update_script(bat)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["cmd.exe", "/c", str(bat)])
        passed_env = kwargs["env"]
        for key in ("_MEIPASS2", "PYTHONHOME", "TCL_LIBRARY", "TK_LIBRARY"):
            self.assertNotIn(key, passed_env)
        self.assertEqual(passed_env["PATH"], "/usr/bin")
        self.assertEqual(passed_env["USERNAME"], "sejin")
        self.assertEqual(Path(kwargs["cwd"]), bat.parent)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["creationflags"], updater.hidden_console_flags())

    def test_hidden_console_flags_never_detach(self):
        # DETACHED_PROCESS(0x8)가 섞이면 CREATE_NO_WINDOW 가 무시되어 tasklist·find·ping 마다 검은 창이 뜹니다
        flags = updater.hidden_console_flags("nt")
        self.assertEqual(flags, 0x08000000)
        self.assertEqual(flags & 0x00000008, 0)
        self.assertEqual(updater.hidden_console_flags("posix"), 0)


class CleanRelaunchEnvTest(unittest.TestCase):
    def test_removes_pyinstaller_runtime_vars_and_keeps_ordinary_vars(self):
        env = {
            "_MEIPASS2": r"C:\Users\me\AppData\Local\Temp\_MEI12345",
            "PYTHONHOME": r"C:\Temp\_MEI12345",
            "PYTHONPATH": r"C:\Temp\_MEI12345\lib",
            "TCL_LIBRARY": r"C:\Temp\_MEI12345\tcl",
            "TK_LIBRARY": r"C:\Temp\_MEI12345\tcl\tk",
            "_PYI_ARCHIVE_FILE": r"C:\Apps\MyAgentUploader.exe",
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "PYINSTALLER_RESET_ENVIRONMENT": "1",
            "PATH": os.pathsep.join([
                "/tmp/_MEI12345",
                "/usr/bin",
                "/opt/_MEI999/bin",
                "/usr/local/bin",
            ]),
            "USERNAME": "sejin",
            "APPDATA": r"C:\Users\sejin\AppData\Roaming",
            "TEMP": r"C:\Users\sejin\AppData\Local\Temp",
        }
        cleaned = updater.clean_relaunch_env(env)
        for key in ("_MEIPASS2", "PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY",
                    "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL", "PYINSTALLER_RESET_ENVIRONMENT"):
            self.assertNotIn(key, cleaned)
        self.assertEqual(cleaned["PATH"].split(os.pathsep), ["/usr/bin", "/usr/local/bin"])
        self.assertNotIn("_MEI", cleaned["PATH"])
        self.assertEqual(cleaned["USERNAME"], "sejin")
        self.assertEqual(cleaned["APPDATA"], r"C:\Users\sejin\AppData\Roaming")
        self.assertEqual(cleaned["TEMP"], r"C:\Users\sejin\AppData\Local\Temp")
        # 원본은 건드리지 않습니다
        self.assertIn("_MEIPASS2", env)
        self.assertIn("_MEI12345", env["PATH"])

    def test_defaults_to_os_environ(self):
        with mock.patch.dict(os.environ, {
            "_MEIPASS2": r"C:\Temp\_MEI77777",
            "TCL_LIBRARY": r"C:\Temp\_MEI77777\tcl",
            "PATH": os.pathsep.join(["/tmp/_MEI77777", "/usr/bin"]),
            "MYAGENT_TEST_KEEP": "kept",
        }, clear=True):
            cleaned = updater.clean_relaunch_env()
        self.assertNotIn("_MEIPASS2", cleaned)
        self.assertNotIn("TCL_LIBRARY", cleaned)
        self.assertEqual(cleaned["PATH"], "/usr/bin")
        self.assertEqual(cleaned["MYAGENT_TEST_KEEP"], "kept")

    def test_empty_path_entries_are_dropped(self):
        cleaned = updater.clean_relaunch_env({"PATH": os.pathsep.join(["", "/usr/bin", ""]), "KEEP": "1"})
        self.assertEqual(cleaned["PATH"], "/usr/bin")
        self.assertEqual(cleaned["KEEP"], "1")


if __name__ == "__main__":
    unittest.main()
