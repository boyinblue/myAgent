#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⏸ 사무실 직원 일시 정지·퇴근 — 기록 · API · 작업 중단 · 자동 출근 막기 회귀 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -p test_staff_hold.py -v
"""

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disk_backup  # noqa: E402
import disk_detach  # noqa: E402
import drive_backup  # noqa: E402
import faces  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402
import staff_hold  # noqa: E402

TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"


def at(text):
    return mock.patch.object(staff_hold, "_now", return_value=datetime.fromisoformat(text + "+09:00"))


class HoldBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = mock.patch.object(staff_hold, "STORE_FILE", self.root / "staff_hold.json")
        p.start()
        self.addCleanup(p.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)


class StoreTest(HoldBase):
    def test_pause_lasts_until_released(self):
        with at("2026-12-22T09:00:00"):
            staff_hold.hold("face", "pause")
        with at("2027-01-30T09:00:00"):
            self.assertTrue(staff_hold.held("face"))
            self.assertFalse(staff_hold.held("pixel"))
            self.assertTrue(staff_hold.release("face"))
            self.assertFalse(staff_hold.held("face"))

    def test_off_ends_at_next_8am(self):
        for now, until in (("2026-12-22T09:00:00", "2026-12-23T08:00:00"), ("2026-12-22T02:00:00", "2026-12-22T08:00:00")):
            with at(now):
                self.assertEqual(staff_hold.hold("face", "off")["until"], until + "+09:00")
                self.assertTrue(staff_hold.held("face"))
            with at(until):
                self.assertFalse(staff_hold.held("face"))

    def test_broken_file_means_working(self):
        for text in ("{", "[]", '{"face": 1}', '{"face": {"mode": "off"}}'):
            staff_hold.STORE_FILE.write_text(text, encoding="utf-8")
            self.assertFalse(staff_hold.held("face"))

    def test_cloud_is_holdable_and_cli_checks_it(self):
        self.assertIn("cloud", staff_hold.KEYS)
        self.assertIsNone(staff_hold.get("cloud"))
        env = {**os.environ, "MYAGENT_STAFF_HOLD_FILE": str(staff_hold.STORE_FILE)}
        cmd = [sys.executable, str(TOOLS_DIR / "staff_hold.py"), "held", "cloud"]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        entry = staff_hold.hold("cloud", "pause")
        self.assertEqual((entry["mode"], entry["until"]), ("pause", None))
        self.assertTrue(staff_hold.held("cloud"))
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(staff_hold.release("cloud"))
        self.assertFalse(staff_hold.held("cloud"))
        r = subprocess.run([sys.executable, str(TOOLS_DIR / "staff_hold.py"), "held", "nope"],
                           env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)

    def test_cloud_hold_skips_disk_and_drive_backups(self):
        staff_hold.hold("cloud", "pause")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(sys, "argv", ["disk_backup.py"]), \
                mock.patch.object(disk_backup, "load_disks") as load, \
                mock.patch.object(disk_backup, "run") as run:
            self.assertEqual(disk_backup.main(), 0)
        load.assert_not_called()
        run.assert_not_called()
        self.assertIn("Cloud 일시 정지", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(disk_backup, "backup") as backup:
            disk_backup.run()
            disk_backup.run_second()
        backup.assert_not_called()
        self.assertIn("Cloud 일시 정지", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(drive_backup, "apply_settings", return_value={"enabled": True}), \
                mock.patch.object(drive_backup, "job") as job:
            drive_backup.cmd_backup(force=False, auto=False)
            drive_backup.cmd_backup(force=False, auto=True)
        job.assert_not_called()
        self.assertIn("Cloud 일시 정지", buf.getvalue())

    def test_drive_backup_stops_between_stages_when_cloud_held(self):
        """첫 단계(글 DB)를 마치자마자 Cloud 일시 정지 → 다음 단계(sync_files 등) 전에 멈춥니다."""
        class _Lock:
            def close(self):
                pass

        @contextlib.contextmanager
        def no_job(name):
            yield

        calls = []

        def fake_snapshot(key, work):
            calls.append(key)
            staff_hold.hold("cloud", "pause")
            return None

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(drive_backup, "apply_settings", return_value={"enabled": True}), \
                mock.patch.object(drive_backup, "job", no_job), \
                mock.patch.object(drive_backup, "RUNTIME", self.root), \
                mock.patch.object(drive_backup, "STATUS", self.root / "drive_status.json"), \
                mock.patch.object(drive_backup, "refresh_points"), \
                mock.patch.object(drive_backup, "stamps", return_value=[]), \
                mock.patch.object(drive_backup, "try_lock", return_value=_Lock()), \
                mock.patch.object(drive_backup, "snapshot_db", side_effect=fake_snapshot), \
                mock.patch.object(drive_backup, "sync_files") as sync, \
                mock.patch.object(drive_backup, "save_manifest") as save:
            self.addCleanup(drive_backup._status.clear)
            drive_backup.cmd_backup(force=True, auto=False)
        self.assertEqual(calls, ["posts"])   # 두 번째 단계(secret)로 넘어가기 전에 멈춤
        sync.assert_not_called()
        save.assert_not_called()
        self.assertIn("남은 백업 단계를 멈춥니다", buf.getvalue())

    def test_drive_backup_sigterm_terminates_rclone_child(self):
        """SIGTERM 이 오면 자식 rclone 에도 SIGTERM 을 보내고 BackupInterrupted 로 번집니다."""
        child = mock.Mock()
        child.poll.return_value = None
        with mock.patch.object(drive_backup, "_active_child", child):
            with self.assertRaises(drive_backup.BackupInterrupted):
                drive_backup._on_signal(15, None)
        child.terminate.assert_called_once()
        drive_backup._interrupted_signal = None


class WorkStopTest(HoldBase):
    ROWS = [{"id": i, "sha256": f"s{i}", "rotation": 0, "duration": 1.0} for i in range(1, 7)]

    def scan(self, concurrency):
        def detect(*args, **kwargs):
            staff_hold.hold("face", "pause")
            return {"faces": []}
        with mock.patch.object(pf, "pending_scan_candidates", return_value=self.ROWS), \
                mock.patch.object(pf, "_load_scan_state", return_value={}), mock.patch.object(pf, "_save_scan_state"), \
                mock.patch.object(pix, "_connected_roots", return_value={}), \
                mock.patch.object(pix, "_find_source", return_value=Path("/x.jpg")), \
                mock.patch.object(photo_ai, "prepare_image", return_value=b"j"), \
                mock.patch.object(pf, "store_detected_faces", return_value={"stored": 0, "matched": 0}) as store:
            res = pf.scan_faces(None, {}, {}, detect_fn=detect, concurrency=concurrency, log=lambda m: None,
                                should_stop=lambda: staff_hold.held("face"))
        return res, store.call_count

    def test_face_scan_saves_current_photos_then_stops(self):
        for concurrency in (1, 2):
            staff_hold.release("face")
            res, saved = self.scan(concurrency)
            self.assertTrue(res["held"])
            self.assertFalse(res["stopped"])
            self.assertEqual(res["scanned"], saved)
            self.assertIn(saved, range(1, concurrency + 2))

    def test_held_face_scan_is_not_an_error_and_does_not_chain(self):
        self.addCleanup(faces._reset_scan_state)
        with mock.patch.object(faces, "_execute_scan", return_value={"scanned": 3, "held": True}), \
                mock.patch.object(faces, "auto_scan_continuous", return_value=True), \
                mock.patch.object(faces, "_continue_auto_scan") as chain:
            faces._scan_worker(50, True, False, auto=True)
        state = faces.get_scan_state()
        self.assertEqual((state["running"], state["stopped"], state["last_error"]), (False, False, None))
        chain.assert_not_called()

    def test_pixel_stops_between_photos(self):
        def analyzed(*args, **kwargs):
            staff_hold.hold("pixel", "pause")
            return {"caption": "", "tags": []}
        with mock.patch.object(pix, "_connected_roots", return_value={}), \
                mock.patch.object(pix, "_find_source", return_value=Path("/x.jpg")), \
                mock.patch.object(photo_ai, "set_current"), \
                mock.patch.object(photo_ai, "_prepare_analyze_job", return_value={"src": Path("/x.jpg")}), \
                mock.patch.object(photo_ai, "_analyze_job_remote", side_effect=analyzed), \
                mock.patch.object(photo_ai, "_save_analyze_success") as save, \
                mock.patch.object(photo_ai, "_analyze_with_reconnect", side_effect=analyzed) as serial:
            args = argparse.Namespace(verbose=False)
            self.assertFalse(photo_ai._analyze_rows_serial(None, {"base_url": ""}, {}, args, "m", self.ROWS))
            self.assertEqual(serial.call_count, 1)
            staff_hold.release("pixel")
            self.assertFalse(photo_ai._analyze_rows_parallel(None, {"base_url": ""}, {}, args, "m", self.ROWS, concurrency=2))
            self.assertIn(save.call_count, (1, 2, 3))

    def test_held_workers_do_not_touch_the_pc(self):
        for key in ("pixel", "scribe", "reel"):
            staff_hold.hold(key, "off")
        with mock.patch.object(photo_ai, "pick_model") as pick, mock.patch.object(photo_stt, "check_model") as check, \
                mock.patch.object(pix, "transcode_todo") as todo:
            photo_ai.cmd_analyze(None, {}, {}, argparse.Namespace(model=None, limit=0))
            photo_stt.cmd_run(None, {}, {}, argparse.Namespace(redo=False, limit=0))
            pix.cmd_transcode(None, {})
        for m in (pick, check, todo):
            m.assert_not_called()

    def test_scribe_and_reel_stop(self):
        def work(*args, **kwargs):
            staff_hold.hold("scribe", "pause")
            return ""
        with mock.patch.object(pix, "_connected_roots", return_value={}), \
                mock.patch.object(photo_stt, "_source", return_value=Path("/x.mov")), \
                mock.patch.object(photo_stt, "_process_with_reconnect", side_effect=work) as one:
            self.assertFalse(photo_stt._run_rows(None, {"stt_model": "m"}, {}, None, self.ROWS))
            self.assertEqual(one.call_count, 1)
        with mock.patch.object(pix, "_connected_roots", return_value={}), \
                mock.patch.object(pix, "transcode_todo", return_value=self.ROWS), \
                mock.patch.object(pix, "_find_source", return_value=Path("/x.mov")), \
                mock.patch.object(pix, "transcode_compat", side_effect=pix.TranscodeStopped) as one:
            self.assertEqual(pix.cmd_transcode(None, {}), 0)
            self.assertEqual(one.call_count, 1)

    def test_running_ffmpeg_is_ended_without_leftovers(self):
        ffmpeg = self.root / "ffmpeg"
        ffmpeg.write_text(f"#!{sys.executable}\nimport sys, time\nopen(sys.argv[-1], 'w').write('half')\n"
                          "while True:\n    print('progress=continue', flush=True); time.sleep(0.05)\n", encoding="utf-8")
        ffmpeg.chmod(0o755)
        dest = self.root / "cache" / "out.mp4"
        with mock.patch.dict("os.environ", {"PATH": f"{self.root}:/usr/bin:/bin"}):
            with self.assertRaises(pix.TranscodeStopped):
                pix.transcode_compat(self.root / "in.mov", dest, should_stop=lambda: any(dest.parent.iterdir()))
        self.assertEqual(list(dest.parent.iterdir()), [])

    def test_disk_detach_drain_also_stops_workers(self):
        """디스크 분리 준비(drain) 중에도 직원들이 staff_hold 와 똑같이 새 일을 시작하지 않습니다."""
        with mock.patch.object(disk_detach, "STORE_FILE", self.root / "disk_detach.json"):
            disk_detach.start("SSD", timeout_seconds=60)
            self.addCleanup(disk_detach.clear)
            with mock.patch.object(photo_ai, "pick_model") as pick, \
                    mock.patch.object(photo_stt, "check_model") as check, \
                    mock.patch.object(pix, "transcode_todo") as todo:
                photo_ai.cmd_analyze(None, {}, {}, argparse.Namespace(model=None, limit=0))
                photo_stt.cmd_run(None, {}, {}, argparse.Namespace(redo=False, limit=0))
                self.assertEqual(pix.cmd_transcode(None, {}), 0)
            for m in (pick, check, todo):
                m.assert_not_called()
            with mock.patch.object(pix, "_connected_roots", return_value={}), \
                    mock.patch.object(photo_ai, "_analyze_with_reconnect") as serial, \
                    mock.patch.object(photo_ai, "_analyze_job_remote") as remote:
                args = argparse.Namespace(verbose=False)
                self.assertFalse(photo_ai._analyze_rows_serial(None, {"base_url": ""}, {"media": []}, args, "m", self.ROWS))
                self.assertFalse(photo_ai._analyze_rows_parallel(None, {"base_url": ""}, {"media": []}, args, "m", self.ROWS, concurrency=2))
            serial.assert_not_called()
            remote.assert_not_called()
            with mock.patch.object(pix, "_connected_roots", return_value={}), \
                    mock.patch.object(photo_stt, "_process_with_reconnect") as process:
                self.assertFalse(photo_stt._run_rows(None, {"stt_model": "m"}, {}, None, self.ROWS))
            process.assert_not_called()


class OfficeHoldTest(HoldBase):
    def setUp(self):
        super().setUp()
        self.busy = {"face": True}
        probes = [(k, n, r, (lambda conn, k=k: (self.busy.get(k, False), 0.0, "3/10")))
                  if k != "porter" else (k, n, r, p) for k, n, r, p in office.STAFF]
        for p in (
            mock.patch.object(office, "STAFF", probes),
            mock.patch.object(office.photos, "_db", return_value=(None, {})),   # 실제 사진 DB 를 열지 않음
            mock.patch.object(office, "_porter_flow", return_value=(False, 0.0, "", [], [])),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_uploads", return_value={}),
            mock.patch.dict(office._seen_busy, clear=True),
            mock.patch.dict(office._called, clear=True),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(office._cache.update, at=0.0, data=None)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self.admin(True)

    def admin(self, on):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = on

    def hold(self, key="face", mode="pause"):
        return self.client.post("/api/office/hold", json={"key": key, "mode": mode})

    def face(self):
        staff = self.client.get("/api/office?fresh=1").get_json()["staff"]
        return next(s for s in staff if s["key"] == "face")

    def test_working_then_paused_then_called(self):
        self.assertEqual(self.hold().status_code, 200)
        face = self.face()
        self.assertEqual(face["state"], "working")
        self.assertIn("멈추는 중", face["detail"])
        self.busy["face"] = False
        self.assertEqual(self.face()["state"], "paused")
        with mock.patch.dict(office.CALLS, {"face": (lambda conn: (True, "시작"), True)}):
            office._seen_busy.clear()
            self.assertTrue(self.client.post("/api/office/call", json={"key": "face"}).get_json()["started"])
        self.assertFalse(staff_hold.held("face"))

    def test_off_goes_home_without_nap(self):
        self.face()
        self.busy["face"] = False
        self.assertIn("오전 8시", self.hold(mode="off").get_json()["message"])
        face = self.face()
        self.assertEqual((face["state"], face["leave_in"]), ("off", None))
        self.assertIn("오전 8시까지", face["detail"])

    def test_call_while_stopping_keeps_working(self):
        self.hold()
        self.assertIn("계속 일합니다", self.client.post("/api/office/call", json={"key": "face"}).get_json()["message"])
        self.assertFalse(staff_hold.held("face"))

    def test_cloud_hold_api_and_view_fields(self):
        self.assertEqual(self.hold(key="cloud", mode="pause").status_code, 200)
        staff = self.client.get("/api/office?fresh=1").get_json()["staff"]
        cloud = next(s for s in staff if s["key"] == "cloud")
        self.assertTrue(cloud["holdable"])
        self.assertEqual(cloud["hold"]["mode"], "pause")
        self.assertEqual(cloud["state"], "paused")
        self.assertEqual(cloud["disk_backup"]["hold"]["mode"], "pause")
        self.assertEqual(self.hold(key="cloud", mode="off").status_code, 200)
        cloud = next(s for s in self.client.get("/api/office?fresh=1").get_json()["staff"] if s["key"] == "cloud")
        self.assertEqual(cloud["hold"]["mode"], "off")

    def test_rejects_non_admin_and_unsupported(self):
        self.assertEqual(self.hold(key="guard").status_code, 400)
        self.assertEqual(self.hold(mode="fire").status_code, 400)
        self.assertEqual(self.client.post("/api/office/hold", json=[]).status_code, 400)
        self.admin(False)
        self.assertEqual(self.hold().status_code, 403)
        self.assertFalse(staff_hold.held("face"))

    def test_auto_dispatch_skips_held(self):
        for key in ("face", "scribe", "pixel"):
            staff_hold.hold(key, "off")
        with mock.patch.object(faces, "auto_scan_enabled", return_value=True), \
                mock.patch.object(office, "scribe_auto_enabled", return_value=True), \
                mock.patch.object(office, "pixel_auto_enabled", return_value=True):
            res = office.run_auto_dispatch_tick()
            self.assertEqual(faces.auto_trigger_face_scan()["reason"], "held")
        self.assertIsNone(res["dispatched"])
        self.assertEqual([res[k]["reason"] for k in ("face", "scribe", "pixel")], ["held"] * 3)


if __name__ == "__main__":
    unittest.main()
