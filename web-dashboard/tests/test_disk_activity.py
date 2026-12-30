#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💾 디스크 클릭·호버 — 지금 하는 작업 실시간 팝오버 회귀 테스트

- GET /api/disks/activity?path=<마운트 경로>: 비로그인 401(login_required), 비관리자 403(admin_required),
  설정된 디스크 경로(사진 매체·Backup·MyPassport)만 허용, 임의 경로 400/403 차단.
- 절전·분리·미연결 디스크는 파일시스템을 전혀 건드리지 않고 "절전 / 미연결 — 깨우지 않음" 을 바로 반환.
- /proc/diskstats 파싱·부모 디스크(파티션→디스크) 매핑·bytes/s diff 캐시(짧은 간격 재사용).
- /proc/<pid>/fd os.readlink 로 마운트 아래 파일을 연 프로세스 수집 (권한 없는 PID 조용히 건너뜀, 최대 10개).
- 진행 중인 알려진 작업(사진 스캔·AI 분석·음성 인식·동영상 변환·백업·아이폰 USB 복사·업로드·얼굴 스캔) 매칭.
- office.js diskActivityHtml·diskLineAttrs·renderStorage 렌더(quickjs) 및 dashboard.html CSS 확인.

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_disk_activity*" -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import disks  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_stt  # noqa: E402
import photo_index as pix  # noqa: E402

TARGETS = [
    {"name": "SSD", "label": "Data", "role": "data", "path": "/mnt/ssd", "fs_uuid": "ssd-uuid"},
    {"name": "MyPassport", "label": "MyPassport", "role": "backup", "path": "/mnt/mypassport",
     "fs_uuid": "passport-uuid"},
]


def admin_client(admin=True, login=True):
    client = dashboard_app.app.test_client()
    if login:
        login_viewer(client)
    if admin:
        with client.session_transaction() as sess:
            sess["admin_authenticated"] = True
    return client


def mount_info(source="/dev/sda1", auto=False):
    return {"auto": auto, "source": source, "fs_type": "ext4", "mount_id": "22"}


def diskstats_line(name, reads=0, sectors_read=0, writes=0, sectors_written=0, in_flight=0, io_ticks=0):
    """f"{name} ..." 한 줄 — /proc/diskstats 의 주요 필드 순서."""
    fields = [0] * 11
    fields[0], fields[2], fields[4], fields[6], fields[8], fields[9] = (
        reads, sectors_read, writes, sectors_written, in_flight, io_ticks)
    return f"   8       0 {name} " + " ".join(str(v) for v in fields) + "\n"


class DiskActivityApiTest(unittest.TestCase):
    def setUp(self):
        office.reset_disk_activity_cache()
        self.addCleanup(office.reset_disk_activity_cache)

    def test_unauthenticated_is_401_login_required(self):
        client = dashboard_app.app.test_client()
        resp = client.get("/api/disks/activity?path=/mnt/ssd", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 401, resp.get_data(as_text=True)[:200])
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_non_admin_is_403_admin_required(self):
        client = admin_client(admin=False)
        resp = client.get("/api/disks/activity?path=/mnt/ssd", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        body = resp.get_json() or {}
        self.assertEqual(body.get("code"), "admin_required")
        self.assertTrue(body.get("admin_required"))

    def test_missing_or_bad_path_is_400(self):
        client = admin_client()
        with mock.patch.object(office, "disk_targets", return_value=TARGETS):
            for query in ("", "?path=", "?path=%20", "?path=/mnt/ssd/../../etc/passwd"):
                resp = client.get(f"/api/disks/activity{query}", environ_base={"REMOTE_ADDR": "127.0.0.1"})
                self.assertEqual(resp.status_code, 400, f"{query}: {resp.get_data(as_text=True)[:200]}")
                self.assertEqual((resp.get_json() or {}).get("code"), "invalid_path")

    def test_unconfigured_or_sub_path_is_403(self):
        client = admin_client()
        with mock.patch.object(office, "disk_targets", return_value=TARGETS):
            for path in ("/etc/passwd", "/mnt/ssd/Pictures", "/mnt/ssd2", "/mnt", "relative/path"):
                resp = client.get("/api/disks/activity", query_string={"path": path},
                                  environ_base={"REMOTE_ADDR": "127.0.0.1"})
                self.assertEqual(resp.status_code, 403, f"{path}: {resp.get_data(as_text=True)[:200]}")
                self.assertEqual((resp.get_json() or {}).get("code"), "path_not_allowed")

    def test_sleeping_disk_never_woken_returns_immediately(self):
        client = admin_client()
        with mock.patch.object(office, "disk_targets", return_value=TARGETS), \
             mock.patch.object(office.disks, "state", return_value=("standby", {"auto": True, "source": None})), \
             mock.patch.object(office.disks, "device_for", return_value="/dev/sdb1"), \
             mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
             mock.patch.object(office.disks, "usage", side_effect=AssertionError("절전 디스크를 깨우면 안 됩니다")), \
             mock.patch.object(office.pix, "check_medium", side_effect=AssertionError("마운트 경로 접근 금지")), \
             mock.patch.object(office, "read_diskstats", side_effect=AssertionError("/proc/diskstats 불필요")), \
             mock.patch.object(office, "scan_open_processes", side_effect=AssertionError("절전이면 프로세스 훑지 않음")), \
             mock.patch.object(office, "_active_jobs", side_effect=AssertionError("절전이면 작업 매칭 안 함")):
            resp = client.get("/api/disks/activity", query_string={"path": "/mnt/mypassport/"},
                              environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["state"], "standby")
        self.assertTrue(data["sleeping"])
        self.assertEqual((data["status"], data["status_label"]), ("sleep", "절전"))
        self.assertEqual(data["message"], "절전 / 미연결 — 깨우지 않음")
        self.assertEqual((data["jobs"], data["processes"]), ([], []))
        self.assertEqual((data["media_type"], data["media_label"]), ("HDD", "HDD"))
        self.assertEqual((data["label"], data["role"], data["path"]), ("MyPassport", "backup", "/mnt/mypassport"))

    def test_absent_and_off_disks_report_sleep_message(self):
        for state in ("absent", "off"):
            client = admin_client()
            with mock.patch.object(office, "disk_targets", return_value=TARGETS), \
                 mock.patch.object(office.disks, "state", return_value=(state, {"auto": True, "source": None})), \
                 mock.patch.object(office.disks, "device_for", return_value=None), \
                 mock.patch.object(office, "scan_open_processes", side_effect=AssertionError("불리면 안 됨")):
                resp = client.get("/api/disks/activity", query_string={"path": "/mnt/mypassport"},
                                  environ_base={"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual((data["state"], data["status"], data["status_label"]), (state, "sleep", "절전"))
            self.assertEqual(data["message"], "절전 / 미연결 — 깨우지 않음")

    def test_active_disk_response_contract(self):
        client = admin_client()
        fixture = {
            "path": "/mnt/ssd", "name": "SSD", "label": "Data", "role": "data", "state": "on",
            "mounted": True, "sleeping": False, "media_type": "SSD", "media_label": "SSD",
            "status": "busy", "status_label": "읽기·쓰기 중", "device": "sda",
            "read_bps": 2048, "write_bps": 0, "in_flight": 1,
            "jobs": [{"key": "photo_scan", "label": "📸 사진 스캔 중", "detail": "40/275 (15%)"}],
            "processes": [{"pid": 1001, "name": "python3", "role": "사진 색인", "open_files": 2,
                           "examples": ["Pictures/a.heic"]}],
            "message": "", "sampled_at": "2026-12-23T01:30:00+09:00",
        }
        with mock.patch.object(office, "disk_targets", return_value=TARGETS), \
             mock.patch.object(office, "_disk_activity", return_value=fixture) as activity:
            resp = client.get("/api/disks/activity", query_string={"path": "/mnt/ssd/"},
                              environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json(), fixture)
        self.assertEqual(activity.call_args[0][0]["path"], "/mnt/ssd")

    def test_disk_targets_reads_data_backup_and_mypassport_paths(self):
        cfg = {"media": [{"name": "SSD", "path": "/mnt/data1/", "fs_uuid": "ssd-uuid"}]}
        with mock.patch.object(office.pix, "load_config", return_value=cfg), \
             mock.patch.object(office.disks, "load_backup_config",
                               return_value={"label": "backup1", "path": "/mnt/backup1", "fs_uuid": "bk-uuid"}), \
             mock.patch.object(office.disks, "load_backup2_config",
                               return_value={"label": "MyPassport", "path": "/mnt/mypassport", "fs_uuid": "mp-uuid"}), \
             mock.patch.object(office.disks, "load_videos_config", return_value={"label": "data2", "path": "", "fs_uuid": ""}), \
             mock.patch.object(office.disks, "load_backup_sd_config", return_value={"label": "backup2", "path": "", "fs_uuid": ""}), \
             mock.patch.object(office.disks, "load_toshiba_config", return_value={"label": "Toshiba 3TB", "path": "", "fs_uuid": ""}):
            targets = office.disk_targets()
        self.assertEqual([(t["label"], t["role"], t["path"]) for t in targets], [
            ("Data", "data", "/mnt/data1"), ("backup1", "backup", "/mnt/backup1"),
            ("MyPassport", "backup", "/mnt/mypassport")])

    def test_office_view_hides_mount_path_from_non_admin(self):
        data = {"staff": [], "storage": [{"name": "SSD", "label": "Data", "path": "/mnt/ssd", "role": "data"}]}
        self.assertNotIn("path", office._office_view(data, admin=False)["storage"][0])
        self.assertEqual(office._office_view(data, admin=True)["storage"][0]["path"], "/mnt/ssd")
        # 원본 캐시 데이터는 그대로 둡니다
        self.assertEqual(data["storage"][0]["path"], "/mnt/ssd")


class DiskActivityLogicTest(unittest.TestCase):
    def setUp(self):
        office.reset_disk_activity_cache()
        self.addCleanup(office.reset_disk_activity_cache)

    def test_parse_diskstats_and_partition_parent_mapping(self):
        text = (diskstats_line("sda", reads=100, sectors_read=2000, writes=40, sectors_written=800, in_flight=1, io_ticks=80)
                + diskstats_line("sda1", reads=100, sectors_read=2000, writes=40, sectors_written=800, in_flight=1, io_ticks=80)
                + diskstats_line("sdb", reads=5, sectors_read=10, writes=2, sectors_written=4, in_flight=0, io_ticks=3))
        rows = office.parse_diskstats(text)
        self.assertEqual(rows["sda"]["sectors_read"], 2000)
        self.assertEqual((rows["sda"]["in_flight"], rows["sda"]["io_ticks"]), (1, 80))
        name, row = office._diskstats_row(rows, "/dev/sda1")
        self.assertEqual((name, row["sectors_written"]), ("sda", 800))
        # 부모 행이 없으면 파티션 행 그대로
        name, row = office._diskstats_row({"sda1": rows["sda1"]}, "/dev/sda1")
        self.assertEqual(name, "sda1")
        self.assertEqual(office._diskstats_row(rows, "/dev/sdz1"), (None, None))

    def test_read_diskstats_file(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".diskstats", delete=False)
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        tmp.write(diskstats_line("sda", sectors_read=1234, in_flight=2, io_ticks=55))
        tmp.close()
        name, row = office.read_diskstats("/dev/sda1", path=tmp.name)
        self.assertEqual((name, row["sectors_read"], row["in_flight"]), ("sda", 1234, 2))
        self.assertEqual(office.read_diskstats("/dev/sda1", path="/no/such/file"), (None, None))

    def test_disk_rate_diff_and_short_interval_reuse(self):
        row1 = {"reads": 0, "sectors_read": 1000, "writes": 0, "sectors_written": 500, "in_flight": 0, "io_ticks": 10}
        first = office._disk_rate("/mnt/ssd", row1, now=1000.0)
        self.assertEqual(first, {"read_bps": None, "write_bps": None, "io_active": False})
        row2 = {**row1, "sectors_read": 1400, "sectors_written": 600, "io_ticks": 15}
        second = office._disk_rate("/mnt/ssd", row2, now=1002.0)
        self.assertEqual(second, {"read_bps": 400 * 512 // 2, "write_bps": 100 * 512 // 2, "io_active": True})
        # 0.2초 안의 재요청은 직전에 계산한 속도를 그대로 씁니다
        row3 = {**row2, "sectors_read": 9999}
        third = office._disk_rate("/mnt/ssd", row3, now=1002.1)
        self.assertEqual(third, second)
        office.reset_disk_activity_cache()
        self.assertEqual(office._disk_rate("/mnt/ssd", row3, now=1003.0),
                         {"read_bps": None, "write_bps": None, "io_active": False})

    def _make_proc(self, base):
        proc = Path(base) / "proc"
        proc.mkdir()

        def add_pid(pid, fds, cmdline=b"", comm=""):
            folder = proc / str(pid)
            (folder / "fd").mkdir(parents=True)
            for fd_no, target in fds.items():
                os.symlink(target, folder / "fd" / str(fd_no))
            if cmdline is not None:
                (folder / "cmdline").write_bytes(cmdline)
            if comm:
                (folder / "comm").write_text(comm + "\n", encoding="utf-8")

        add_pid(1001, {"3": "/mnt/ssd/Pictures/26년도/202612/IMG_0001.HEIC", "4": "/mnt/ssd/iPhone/x.mov",
                       "5": "/mnt/ssd", "6": "/mnt/ssd2/other.jpg", "7": "socket:[123]"},
                b"python3\0tools/photo_index.py\0scan\0", "python3")
        add_pid(1002, {}, b"", "sleep")   # fd 없음 → 제외
        folder = proc / "1003"
        folder.mkdir()
        (folder / "fd").write_text("not a dir\n", encoding="utf-8")   # 권한/형식 오류 → 조용히 건너뜀
        add_pid(1004, {"3": "/mnt/ssd/Pictures/b.heic"},
                b"/usr/local/bin/iphone-usb-sync.sh\0", "iphone-usb-syn")
        add_pid(1042, {"3": "/mnt/ssd/iPhone/c.mov"}, b"ffmpeg\0-i\0c.mov\0", "ffmpeg")
        add_pid(2000, {"3": "/home/other/file.txt"}, b"cat\0file.txt\0", "cat")
        return proc

    def test_scan_open_processes_reads_proc_readlink_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._make_proc(tmp)
            procs = office.scan_open_processes("/mnt/ssd", proc_root=str(proc))
        self.assertEqual([p["pid"] for p in procs], [1001, 1004, 1042])
        by_pid = {p["pid"]: p for p in procs}
        first = by_pid[1001]
        # /mnt/ssd2 처럼 접두사만 같은 다른 경로와 마운트 루트 자체는 세지 않습니다
        self.assertEqual(first["open_files"], 2)
        self.assertEqual(first["examples"], ["Pictures/26년도/202612/IMG_0001.HEIC", "iPhone/x.mov"])
        self.assertEqual((first["name"], first["role"]), ("python3", "사진 색인"))
        self.assertEqual(by_pid[1042]["role"], "동영상 변환")
        self.assertEqual(by_pid[1004]["role"], "아이폰 USB 복사")
        self.assertNotIn(2000, by_pid)

    def test_scan_open_processes_limit_10(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            for i in range(14):
                folder = proc / str(3000 + i)
                (folder / "fd").mkdir(parents=True)
                os.symlink(f"/mnt/ssd/file{i}.jpg", folder / "fd" / "3")
                (folder / "comm").write_text("python3\n", encoding="utf-8")
            procs = office.scan_open_processes("/mnt/ssd", proc_root=str(proc))
        self.assertEqual(len(procs), office.DISK_ACTIVITY_MAX_PROCESSES)
        self.assertEqual(len(procs), 10)

    def test_active_jobs_match_locks_and_affected_disks(self):
        def fake_locked(path, fallback=None):
            return path in (pix.SCAN_LOCK, pix.TRANSCODE_LOCK, office.disk_backup.LOCK,
                            office.drive_backup.LOCK, photo_ai.AI_LOCK, photo_stt.STT_LOCK,
                            office.crawl_runner.LOCK_PATH, office.WSL_TOSHIBA_LOCK)

        with mock.patch.object(office, "_is_locked", side_effect=fake_locked), \
             mock.patch.object(office, "_progress", return_value="40/275 (15%)"), \
             mock.patch.object(office.disk_backup, "read_status",
                               return_value={"state": "done", "second": {"state": "running"}}), \
             mock.patch.object(office.drive_backup, "read_json", return_value={"step": "업로드", "percent": 42}), \
             mock.patch.object(office.iphone_usb, "_is_running", return_value=True), \
             mock.patch.object(office.iphone_usb, "_status",
                               return_value={"copied": 12, "total": 30, "current_file": "IMG_1.HEIC"}), \
             mock.patch.object(phone_upload, "upload_activity",
                               return_value={"in_flight": 1, "current": {"file_name": "a.mov"}}), \
             mock.patch.object(office.storage_overflow, "is_running", return_value=True), \
             mock.patch.object(office.faces, "get_scan_state", return_value={"running": True, "done": 3, "total": 10}):
            jobs = office._active_jobs(TARGETS)
        by_key = {j["key"]: j for j in jobs}
        self.assertEqual(by_key["photo_scan"]["label"], "📸 사진 스캔 중")
        self.assertEqual(by_key["photo_scan"]["detail"], "40/275 (15%)")
        self.assertEqual(by_key["video_transcode"]["label"], "🎬 동영상 변환 중")
        self.assertEqual(by_key["photo_ai"]["label"], "🔍 AI 사진 분석 중")
        self.assertEqual(by_key["photo_stt"]["label"], "🎙️ 음성 인식 중")
        self.assertEqual(by_key["disk_backup"]["label"], "💾 백업 중")
        self.assertIn("MyPassport", by_key["disk_backup"]["detail"])
        self.assertEqual(by_key["drive_backup"]["label"], "☁️ Drive 백업 중")
        self.assertEqual(by_key["drive_backup"]["detail"], "업로드 42%")
        self.assertEqual(by_key["iphone_usb_sync"]["label"], "📱 아이폰 USB 복사 중")
        self.assertEqual(by_key["iphone_usb_sync"]["detail"], "12/30")
        self.assertEqual(by_key["phone_upload"]["label"], "📱 사진 업로드 받는 중")
        self.assertEqual(by_key["phone_upload"]["detail"], "a.mov")
        self.assertEqual(by_key["face_scan"]["label"], "🙂 얼굴 스캔 중")
        self.assertEqual(by_key["face_scan"]["detail"], "3/10")
        self.assertEqual(by_key["crawler"]["label"], "🕷️ 크롤러 실행 중")
        self.assertEqual(by_key["wsl_toshiba"]["label"], "☁️ PC 외장하드 백업 중")
        self.assertEqual(by_key["wsl_toshiba"]["detail"], "WSL Toshiba 백업")
        self.assertEqual(by_key["storage_overflow"]["label"], "📦 저장공간 정리 중")
        # Data 디스크에는 전부, MyPassport 에는 Data↔Backup 복사(💾 백업)만 해당됩니다
        self.assertEqual({j["key"] for j in jobs if "/mnt/ssd" in j["paths"]}, set(by_key))
        self.assertEqual([j["key"] for j in jobs if "/mnt/mypassport" in j["paths"]], ["disk_backup"])

    def test_active_jobs_empty_when_idle(self):
        with mock.patch.object(office, "_is_locked", return_value=False), \
             mock.patch.object(office.iphone_usb, "_is_running", return_value=False), \
             mock.patch.object(phone_upload, "upload_activity", return_value={"in_flight": 0, "current": None}), \
             mock.patch.object(office.faces, "get_scan_state", return_value={"running": False}):
            self.assertEqual(office._active_jobs(TARGETS), [])

    def test_disk_activity_busy_idle_rates_and_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats = Path(tmp) / "diskstats"
            stats.write_text(diskstats_line("sda", sectors_read=1000, sectors_written=500, in_flight=1, io_ticks=10),
                             encoding="utf-8")
            with mock.patch.object(office, "DISKSTATS_PATH", str(stats)), \
                 mock.patch.object(office, "disk_targets", return_value=TARGETS), \
                 mock.patch.object(office.disks, "state", return_value=("on", mount_info("/dev/sda1", auto=True))), \
                 mock.patch.object(office.disks, "device_for", return_value="/dev/sda1"), \
                 mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                 mock.patch.object(office, "_active_jobs", return_value=[]), \
                 mock.patch.object(office, "scan_open_processes", return_value=[]), \
                 mock.patch.object(office.time, "time", return_value=1000.0):
                first = office._disk_activity(TARGETS[0])
            self.assertEqual((first["status"], first["status_label"]), ("busy", "읽기·쓰기 중"))
            self.assertEqual((first["in_flight"], first["device"], first["read_bps"]), (1, "sda", None))
            self.assertEqual((first["media_type"], first["media_label"]), ("HDD", "HDD"))
            self.assertEqual((first["read_bytes_total"], first["write_bytes_total"]), (1000 * 512, 500 * 512))

            # 2초 뒤: 읽기 400섹터·쓰기 100섹터 증가, in-flight 0 → 속도 계산, 여전히 활동 중
            stats.write_text(diskstats_line("sda", sectors_read=1400, sectors_written=600, in_flight=0, io_ticks=14),
                             encoding="utf-8")
            with mock.patch.object(office, "DISKSTATS_PATH", str(stats)), \
                 mock.patch.object(office, "disk_targets", return_value=TARGETS), \
                 mock.patch.object(office.disks, "state", return_value=("on", mount_info("/dev/sda1", auto=True))), \
                 mock.patch.object(office.disks, "device_for", return_value="/dev/sda1"), \
                 mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                 mock.patch.object(office, "_active_jobs", return_value=[]), \
                 mock.patch.object(office, "scan_open_processes", return_value=[]), \
                 mock.patch.object(office.time, "time", return_value=1002.0):
                second = office._disk_activity(TARGETS[0])
            self.assertEqual((second["read_bps"], second["write_bps"]), (400 * 512 // 2, 100 * 512 // 2))
            self.assertEqual((second["status"], second["status_label"]), ("busy", "읽기·쓰기 중"))

            # 2초 뒤: 변화 없음(in-flight 0, io_ticks 그대로) → 유휴
            with mock.patch.object(office, "DISKSTATS_PATH", str(stats)), \
                 mock.patch.object(office, "disk_targets", return_value=TARGETS), \
                 mock.patch.object(office.disks, "state", return_value=("on", mount_info("/dev/sda1", auto=True))), \
                 mock.patch.object(office.disks, "device_for", return_value="/dev/sda1"), \
                 mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                 mock.patch.object(office, "_active_jobs", return_value=[]), \
                 mock.patch.object(office, "scan_open_processes", return_value=[]), \
                 mock.patch.object(office.time, "time", return_value=1004.0):
                third = office._disk_activity(TARGETS[0])
            self.assertEqual((third["status"], third["status_label"]), ("idle", "유휴"))
            self.assertEqual((third["read_bps"], third["write_bps"]), (0, 0))

            # 진행 중인 작업이 있으면 I/O 가 잠잠해도 '읽기·쓰기 중' 으로 보여 줍니다
            job = {"key": "photo_scan", "label": "📸 사진 스캔 중", "detail": "40/275 (15%)", "paths": ["/mnt/ssd"]}
            with mock.patch.object(office, "DISKSTATS_PATH", str(stats)), \
                 mock.patch.object(office, "disk_targets", return_value=TARGETS), \
                 mock.patch.object(office.disks, "state", return_value=("on", mount_info("/dev/sda1", auto=True))), \
                 mock.patch.object(office.disks, "device_for", return_value="/dev/sda1"), \
                 mock.patch.object(office.disks, "media_info", return_value={"media_type": "HDD", "media_label": "HDD"}), \
                 mock.patch.object(office, "_active_jobs", return_value=[job]), \
                 mock.patch.object(office, "scan_open_processes", return_value=[]), \
                 mock.patch.object(office.time, "time", return_value=1006.0):
                fourth = office._disk_activity(TARGETS[0])
            self.assertEqual((fourth["status"], fourth["status_label"]), ("busy", "읽기·쓰기 중"))
            self.assertEqual(fourth["jobs"], [{"key": "photo_scan", "label": "📸 사진 스캔 중", "detail": "40/275 (15%)"}])


class DiskActivityUiTest(unittest.TestCase):
    @staticmethod
    def _extract(js, start_marker, end_marker):
        start = js.index(start_marker)
        end = js.index(end_marker, start)
        return js[start:end]

    def test_dashboard_css_has_pointer_popover_and_mobile_rules(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        for token in (
            ".storage-line { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap;",
            ".storage-line.disk-activity-trigger { cursor: pointer;",
            ".disk-activity-pop { position: fixed;",
            ".disk-activity-pop[hidden] { display: none; }",
            ".disk-act-status.busy", ".disk-act-status.sleep",
            "@media (max-width: 480px)", "max-height: min(70vh",
        ):
            self.assertIn(token, html)
        self.assertRegex(html, r"\.disk-activity-pop \{[^}]*width: min\(360px, calc\(100vw - 16px\)\)")

    def test_office_js_renders_disk_activity_html(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        for token in ("/api/disks/activity?path=${encodeURIComponent(path)}", "disk-activity-trigger",
                      "Escape", "mouseover", "data-disk-activity-refresh", "절전 / 미연결"):
            self.assertIn(token, js)
        helpers = self._extract(js, "function diskLineAttrs(s) {", "\nasync function callStaff")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const diskMediaBadge = (kind, label) => kind ? `<span class="disk-media-badge ${String(kind).toLowerCase()}">${kind}</span>` : '';
"""
        ctx.eval(prelude + "\n" + helpers + "\n" + r"""
const busy = {
  path: '/mnt/ssd', name: 'SSD', label: 'Data', state: 'on', media_type: 'SSD', media_label: 'SSD',
  status: 'busy', status_label: '읽기·쓰기 중', read_bps: 12582912, write_bps: 2048, in_flight: 2,
  jobs: [{ key: 'photo_scan', label: '📸 사진 스캔 중', detail: '40/275 (15%)' }],
  processes: [{ pid: 1234, name: 'python3', role: '사진 색인', open_files: 3, examples: ['Pictures/a.heic', 'iPhone/b.mov'] }],
  sampled_at: '2026-12-23T01:30:05+09:00', message: ''
};
const asleep = {
  path: '/mnt/mypassport', name: 'MyPassport', label: 'MyPassport', state: 'standby', media_type: 'HDD',
  status: 'sleep', status_label: '절전', sleeping: true, message: '절전 / 미연결 — 깨우지 않음',
  jobs: [], processes: [], sampled_at: '2026-12-23T01:30:05+09:00'
};
const out = {
  busy: diskActivityHtml(busy),
  asleep: diskActivityHtml(asleep),
  attrs: diskLineAttrs({ path: '/mnt/ssd', label: 'Data', name: 'SSD' }),
  plain: diskLineAttrs({ label: '업로드' }),
};
JSON.stringify(out);
""")
        out = json.loads(ctx.eval("JSON.stringify(out)"))
        busy_html = out["busy"]
        for token in ('<b>Data</b>', 'disk-media-badge ssd', '>SSD<', 'disk-act-status busy', '읽기·쓰기 중',
                      '↓ 12.0 MB/s', '↑ 2 KB/s', '진행 중 I/O 2', '📸 사진 스캔 중', '40/275 (15%)',
                      '사진 색인', 'python3', 'PID 1234', '파일 3개', 'Pictures/a.heic, iPhone/b.mov',
                      'data-disk-activity-refresh="1"', '새로고침', 'data-disk-activity-close="1"', '01:30:05 기준'):
            self.assertIn(token, busy_html)
        sleep_html = out["asleep"]
        for token in ('disk-act-status sleep', '절전', '절전 / 미연결 — 깨우지 않음', 'MyPassport',
                      'disk-media-badge hdd', '새로고침'):
            self.assertIn(token, sleep_html)
        self.assertNotIn('지금 하는 작업', sleep_html)
        self.assertIn('disk-activity-trigger', out["attrs"])
        self.assertIn('data-disk-path="/mnt/ssd"', out["attrs"])
        self.assertIn('tabindex="0"', out["attrs"])
        self.assertIn('aria-label="Data 지금 하는 작업 보기"', out["attrs"])
        self.assertEqual(out["plain"], ' class="storage-line"')

    def test_render_storage_marks_disk_lines_clickable_with_path(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        region = self._extract(js, "function renderStorage(storage) {", "\nasync function callStaff")
        try:
            import quickjs
        except ImportError:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        prelude = r"""
const escapeHtml = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const DISK_STATES = { on: '켜짐', standby: '꺼짐 · 쓰면 켜짐', off: '분리됨', absent: '꽂혀 있지 않음', unset: '준비 안 됨' };
const DETACH_ACTIVE_STATES = new Set(['draining', 'unmounting']);
const gb = (n) => (n >= 1e12 ? `${(n / 1e12).toFixed(2)}TB` : `${(n / 1e9).toFixed(1)}GB`);
let lastStorage = [];
let lastUploads = null;
let storageList = { innerHTML: '', insertAdjacentHTML(pos, html) { this.innerHTML += html; } };
function diskMediaBadge(kind, label) { return kind ? `<span class="disk-media-badge ${String(kind).toLowerCase()}">${kind}</span>` : ''; }
function diskButtons() { return ''; }
function uploadsRow() { return ''; }
function diskDetachOf(s) { const d = s && s.detach; return d && typeof d === 'object' ? d : null; }
function diskDetachActive(s) { const d = diskDetachOf(s); return Boolean(d && DETACH_ACTIVE_STATES.has(d.state)); }
function detachBlockerText(d) { const b = Array.isArray(d && d.blockers) ? d.blockers.filter(Boolean) : []; return b.length ? `${b.join(', ')} 끝나는 중` : '진행 중인 작업 끝나는 중'; }
function detachActiveText(d) { if (!d) return ''; const base = d.state === 'unmounting' ? '분리 준비 중 · 마운트 해제 중' : `분리 준비 중 · ${detachBlockerText(d)}`; const sec = d.remaining_seconds != null ? ` (${Math.max(0, Number(d.remaining_seconds) || 0)}초 남음)` : ''; return base + sec; }
"""
        ctx.eval(prelude + "\n" + region + "\n" + r"""
renderStorage([
  { name: 'SSD', label: 'Data', role: 'data', path: '/mnt/ssd', connected: true, state: 'on', auto: false,
    total: 500, used: 100, free: 400, usb: null, media_type: 'SSD', media_label: 'SSD' },
  { name: 'MyPassport', label: 'MyPassport', role: 'backup', path: '/mnt/mypassport', configured: true,
    connected: false, state: 'standby', auto: true, total: null, used: null, free: null, usb: null,
    media_type: 'HDD', media_label: 'HDD' },
  { name: 'Backup', label: 'Backup', role: 'backup', path: '', configured: false, state: 'unset', auto: false,
    connected: false, total: null, used: null, free: null, media_type: null, media_label: null }
]);
JSON.stringify({ html: storageList.innerHTML });
""")
        html = json.loads(ctx.eval("JSON.stringify({ html: storageList.innerHTML })"))["html"]
        self.assertEqual(html.count('disk-activity-trigger'), 2)   # 경로 없는 미설정 Backup 줄은 일반 줄
        self.assertIn('data-disk-path="/mnt/ssd"', html)
        self.assertIn('data-disk-path="/mnt/mypassport"', html)
        self.assertIn('class="storage-line"', html)


if __name__ == "__main__":
    unittest.main()
