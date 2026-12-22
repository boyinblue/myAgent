#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎬 Reel(동영상 H.264 변환) 진행률·파일명 표시 회귀 테스트

- cmd_transcode: 1번째 영상부터 `[*] [n/total] 변환 중: 파일명 (길이)` 줄을 flush 해 출력하고,
  성공하면 `[+] [n/total] 완료: 파일명 (x.x초)`, 실패하면 `[!] 경로: 오류`(flush) 를 출력합니다.
  duration 이 없으면 길이 괄호는 붙이지 않습니다.
- office._progress(TRANSCODE_LOG): 지금 변환 중인(또는 방금 마친) 파일명과 n/total 을 보여 주고,
  긴 이름은 limit 글자 안에서 잘라 '…' 를 붙입니다. 기존 로그 형식의 결과는 그대로입니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import office  # noqa: E402
import photo_index as pix  # noqa: E402

if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import iphone_usb  # noqa: E402
import photo_ai  # noqa: E402


class _FlushRecorder(io.StringIO):
    def __init__(self):
        super().__init__()
        self.flushes = 0

    def flush(self):
        self.flushes += 1
        super().flush()


class CmdTranscodeProgressTest(unittest.TestCase):
    def run_transcode(self, rows, files, fail_on=None):
        def fake_find(conn, roots, photo_id):
            return files.get(photo_id)

        def fake_transcode(src, dest, duration=None, progress=None, should_stop=None):
            if fail_on is not None and src.name == fail_on:
                raise RuntimeError("ffmpeg 실패")
            return dest

        out = _FlushRecorder()
        with mock.patch.object(pix, "_connected_roots", return_value={}), \
                mock.patch.object(pix, "transcode_todo", return_value=rows), \
                mock.patch.object(pix, "_find_source", side_effect=fake_find), \
                mock.patch.object(pix, "compat_path", side_effect=lambda sha: Path("/tmp") / f"{sha}.mp4"), \
                mock.patch.object(pix, "transcode_compat", side_effect=fake_transcode), \
                mock.patch.object(sys, "stdout", out):
            done = pix.cmd_transcode(None, {"media": []})
        return done, out.getvalue().splitlines(), out.flushes

    def test_first_and_second_video_print_progress_with_flush(self):
        rows = [
            {"id": 1, "sha256": "a" * 64, "duration": 42},
            {"id": 2, "sha256": "b" * 64, "duration": 72},
            {"id": 3, "sha256": "c" * 64, "duration": None},
        ]
        files = {1: Path("/videos/a.mp4"), 2: Path("/videos/b.mp4"), 3: Path("/videos/c.mp4")}
        done, lines, flushes = self.run_transcode(rows, files)

        self.assertEqual(done, 3)
        self.assertEqual(lines[0], "[*] 동영상 3개 H.264 변환 (합계 2분 분량)")
        self.assertEqual(lines[1], "[*] [1/3] 변환 중: a.mp4 (0:42)")
        self.assertRegex(lines[2], r"^\[\+\] \[1/3\] 완료: a\.mp4 \(\d+\.\d초\)$")
        self.assertEqual(lines[3], "[*] [2/3] 변환 중: b.mp4 (1분 12초)")
        self.assertRegex(lines[4], r"^\[\+\] \[2/3\] 완료: b\.mp4 \(\d+\.\d초\)$")
        self.assertEqual(lines[5], "[*] [3/3] 변환 중: c.mp4")   # duration 이 없으면 길이 생략
        self.assertRegex(lines[6], r"^\[\+\] \[3/3\] 완료: c\.mp4 \(\d+\.\d초\)$")
        self.assertRegex(lines[7], r"^\[\+\] 동영상 변환 완료 \(\d+초\): 3개, 실패 0$")
        self.assertEqual(len(lines), 8)
        # 마지막 요약 줄을 뺀 진행 줄(시작·변환 중·완료)은 모두 flush=True 로 즉시 기록됐는지
        self.assertEqual(flushes, len(lines) - 1)

    def test_failure_prints_error_line_flushed_and_continues(self):
        rows = [
            {"id": 1, "sha256": "a" * 64, "duration": 42},
            {"id": 2, "sha256": "b" * 64, "duration": 72},
        ]
        files = {1: Path("/videos/a.mp4"), 2: Path("/videos/b.mp4")}
        done, lines, flushes = self.run_transcode(rows, files, fail_on="b.mp4")

        self.assertEqual(done, 1)
        self.assertIn("[*] [2/2] 변환 중: b.mp4 (1분 12초)", lines)
        self.assertIn("[!] /videos/b.mp4: ffmpeg 실패", lines)
        self.assertRegex(lines[-1], r"^\[\+\] 동영상 변환 완료 \(\d+초\): 1개, 실패 1$")
        self.assertEqual(flushes, len(lines) - 1)

    def test_missing_source_is_skipped_without_progress_line(self):
        rows = [
            {"id": 1, "sha256": "a" * 64, "duration": 42},
            {"id": 2, "sha256": "b" * 64, "duration": 72},
        ]
        files = {1: Path("/videos/a.mp4"), 2: None}
        done, lines, _ = self.run_transcode(rows, files)

        self.assertEqual(done, 1)
        self.assertFalse(any("[2/2]" in line for line in lines))
        self.assertTrue(any(line.startswith("[*] [1/2] 변환 중: a.mp4") for line in lines))


class OfficeReelProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "video_transcode.log"

    def write_log(self, *lines):
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_shows_current_file_and_count_while_converting(self):
        self.write_log(
            "[*] 2026-12-22T02:00:00 transcode 시작",
            "[*] 동영상 88개 H.264 변환 (합계 60분 분량)",
            "[*] [3/88] 변환 중: clip.mp4 (1분 12초)",
        )
        self.assertEqual(office._progress(self.log), "3/88 (3%) · clip.mp4")

    def test_shows_completed_file_after_done_line(self):
        self.write_log(
            "[*] 동영상 3개 H.264 변환 (합계 1분 분량)",
            "[*] [1/3] 변환 중: clip.mp4 (0:42)",
            "[+] [1/3] 완료: clip.mp4 (12.3초)",
        )
        self.assertEqual(office._progress(self.log), "1/3 (33%) · clip.mp4")

    def test_long_filename_is_truncated_to_limit(self):
        long_name = "2024-05-05_가족여행_" + "가나다라마바사" * 6 + ".mp4"
        self.write_log(
            "[*] 동영상 88개 H.264 변환 (합계 60분 분량)",
            f"[*] [12/88] 변환 중: {long_name} (1분 12초)",
        )
        detail = office._progress(self.log)
        self.assertTrue(detail.startswith("12/88 (13%) · 2024-05-05_"), detail)
        self.assertEqual(len(detail), 60)
        self.assertTrue(detail.endswith("…"), detail)

        short = office._progress(self.log, limit=20)
        self.assertEqual(len(short), 20)
        self.assertTrue(short.startswith("12/88 (13%) · "))
        self.assertTrue(short.endswith("…"), short)

    def test_existing_log_formats_still_work(self):
        self.write_log("[*] 동영상 30개 H.264 변환 (합계 10분 분량)")
        self.assertEqual(office._progress(self.log), "0/30 (0%)")
        self.write_log("[*] 동영상 30개 H.264 변환 (합계 10분 분량)", "[*] 40/275 (15초)")
        self.assertEqual(office._progress(self.log), "40/275 (14%)")

    def test_reel_detail_uses_latest_progress_line(self):
        self.write_log(
            "[*] 동영상 88개 H.264 변환 (합계 60분 분량)",
            "[*] [2/88] 변환 중: 둘째.png.mp4 (0:42)",
        )
        with mock.patch.object(office, "TRANSCODE_LOG", self.log), \
                mock.patch.object(office, "_is_locked", return_value=True), \
                mock.patch.dict(office.photos._compat_jobs, {}, clear=True):
            busy, _, detail = office._reel(None)
        self.assertTrue(busy)
        self.assertEqual(detail, "2/88 (2%) · 둘째.png.mp4")

    def test_last_progress_line_in_photo_index(self):
        self.write_log(
            "[*] 동영상 88개 H.264 변환 (합계 60분 분량)",
            "[*] [1/88] 변환 중: clip.mp4 (0:42)",
        )
        self.assertTrue(pix._last_progress_line(self.log).startswith("[*] [1/88] 변환 중: clip.mp4"))


class TranscodeStderrTest(unittest.TestCase):
    """손상된 동영상처럼 ffmpeg 오류 출력이 파이프 크기(64KB)를 넘어도 멈추지 않아야 합니다."""

    FAKE_FFMPEG = """#!{python}
import sys
sys.stderr.buffer.write(b"Invalid NAL unit size \\xff\\n" * 20000)
sys.stderr.write("last error\\n")
sys.stderr.flush()
print("out_time_us=1000000", flush=True)
if {code} == 0:
    open(sys.argv[-1], "wb").write(b"mp4")
sys.exit({code})
"""

    def transcode(self, code):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        ffmpeg = root / "ffmpeg"
        ffmpeg.write_text(self.FAKE_FFMPEG.format(python=sys.executable, code=code), encoding="utf-8")
        ffmpeg.chmod(0o755)
        dest = root / "cache" / "out.mp4"
        seen, result = [], {}

        def work():
            try:
                pix.transcode_compat(root / "in.mov", dest, 2.0, seen.append)
            except Exception as exc:
                result["error"] = exc

        with mock.patch.dict(os.environ, {"PATH": f"{root}{os.pathsep}{os.environ['PATH']}"}), \
                mock.patch.object(pix, "prune_compat_cache"):
            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            thread.join(20)
            if thread.is_alive():
                subprocess.run(["pkill", "-f", str(ffmpeg)], check=False)
                self.fail("ffmpeg 오류 출력이 많을 때 변환이 멈췄습니다")
        return dest, seen, result.get("error")

    def test_large_stderr_does_not_block(self):
        dest, seen, error = self.transcode(0)
        self.assertIsNone(error)
        self.assertEqual(dest.read_bytes(), b"mp4")
        self.assertEqual(seen, [0.5, 1.0])

    def test_failure_reports_last_error_and_leaves_no_temp(self):
        dest, _, error = self.transcode(1)
        self.assertIsInstance(error, RuntimeError)
        self.assertTrue(str(error).endswith("last error"))
        self.assertEqual(list(dest.parent.iterdir()), [])


class ReelOverallProgressTest(unittest.TestCase):
    """Reel 팝업 전체 동영상 변환 진행률 — transcode_progress·/api/office·20초 캐시."""

    def setUp(self):
        office.reset_reel_progress_cache()
        self.addCleanup(office.reset_reel_progress_cache)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db_path = root / "photo_index.db"
        self.compat_dir = root / "video_compat"
        self.compat_dir.mkdir()
        self.log = root / "video_transcode.log"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            c = pix.connect(self.db_path)
            return c, {"media": [], "db_path": self.db_path}

        client = dashboard_app.app.test_client()
        login_viewer(client)
        self.client = client
        patches = [
            mock.patch.object(pix, "VIDEO_COMPAT_DIR", self.compat_dir),
            mock.patch.object(office, "VIDEO_COMPAT_DIR", self.compat_dir),
            mock.patch.object(office, "TRANSCODE_LOG", self.log),
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_medium_connected", return_value=False),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(photo_ai, "current_photo", return_value=None),
            mock.patch.object(iphone_usb, "get_porter_usb_status", return_value={
                "available": True, "active": False, "state": "idle", "udid": "", "device_name": "",
                "alias": "", "subfolder": "", "display_name": "", "status_name": "", "connected_name": "",
                "total": 0, "copied": 0, "skipped": 0, "failed": 0, "current_file": "",
                "updated_at": "", "last_error": None, "last_sync_at": None, "dry_run": False,
                "connected": [], "error": None}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.jobs_patch = mock.patch.dict(office.photos._compat_jobs, {}, clear=True)
        self.jobs_patch.start()
        self.addCleanup(self.jobs_patch.stop)

    def connect(self):
        return pix.connect(self.db_path)

    def add_video(self, *, fmt="MOV", codec="hevc", duration=10, error=None, missing=0,
                  media_type="video", converted=False):
        """동영상(또는 사진) 한 개를 넣고 sha256 을 돌려줍니다. converted 면 변환본 파일도 만듭니다."""
        conn = self.connect()
        try:
            n = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] + 1
            sha = hashlib.sha256(f"reel-progress-{n}".encode()).hexdigest()
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, video_codec, duration, error, first_indexed_at) "
                "VALUES (?, 100, ?, ?, ?, ?, ?, ?)",
                (sha, fmt, media_type, codec, duration, error, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, f"2026/12/VID_{pid}.{fmt}", f"VID_{pid}.{fmt}", missing))
            conn.commit()
        finally:
            conn.close()
        if converted:
            pix.compat_path(sha).write_bytes(b"mp4")
        return sha

    def reel_entry(self):
        office._cache["data"] = None
        office._cache["at"] = 0.0
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/office", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        return {s["key"]: s for s in data["staff"]}["reel"]

    def test_no_eligible_videos_returns_zero_progress(self):
        self.add_video(fmt="MP4", codec="h264")            # 이미 재생 가능 — 대상 아님
        prog = self.reel_entry()["reel_progress"]
        self.assertEqual(prog, {"done_total": 0, "eligible_total": 0, "remaining": 0, "overall_pct": 0.0})

    def test_partial_progress_counts_only_needing_compat(self):
        self.add_video(converted=True)                     # 변환 완료 (HEVC MOV)
        self.add_video(fmt="MOV", codec="hevc")           # 남은 대상
        self.add_video(fmt="AVI", codec=None)             # 남은 대상
        self.add_video(fmt="MP4", codec="h264")           # 대상 아님
        self.add_video(fmt="WEBM", codec="vp9")           # 대상 아님
        self.add_video(missing=1)                         # 원본 없는 파일 제외
        self.add_video(error="boom")                      # 오류 동영상 제외
        self.add_video(media_type="image", fmt="JPEG", codec=None)   # 사진 제외
        prog = self.reel_entry()["reel_progress"]
        self.assertEqual(prog["eligible_total"], 3)
        self.assertEqual(prog["remaining"], 2)
        self.assertEqual(prog["done_total"], 1)
        self.assertAlmostEqual(prog["overall_pct"], 33.3, places=1)
        conn = self.connect()
        try:
            self.assertEqual(prog["remaining"], len(pix.transcode_todo(conn)))
        finally:
            conn.close()

    def test_all_converted_is_100_percent(self):
        self.add_video(converted=True)
        self.add_video(fmt="AVI", codec="mpeg4", converted=True)
        prog = self.reel_entry()["reel_progress"]
        self.assertEqual(prog, {"done_total": 2, "eligible_total": 2, "remaining": 0, "overall_pct": 100.0})

    def test_progress_cache_reuses_recent_result_for_20_seconds(self):
        self.assertEqual(office.REEL_PROGRESS_CACHE_SECONDS, 20)
        conn = self.connect()
        try:
            t0 = 1000.0
            first = office._reel_progress_base(conn, now=t0)
            self.assertEqual(first["eligible_total"], 0)
            self.add_video()
            cached = office._reel_progress_base(conn, now=t0 + 5)
            self.assertEqual(cached["eligible_total"], 0)   # 캐시된 예전 값
            office.reset_reel_progress_cache()
            fresh = office._reel_progress_base(conn, now=t0 + 6)
            self.assertEqual(fresh["eligible_total"], 1)
            # TTL 이 지나면 다시 집계
            self.add_video()
            later = office._reel_progress_base(conn, now=t0 + 6 + office.REEL_PROGRESS_CACHE_SECONDS + 1)
            self.assertEqual(later["eligible_total"], 2)
        finally:
            conn.close()

    def test_progress_defends_against_missing_tables_and_none_conn(self):
        self.assertEqual(office._reel_progress_base(None), {
            "done_total": 0, "eligible_total": 0, "remaining": 0, "overall_pct": 0.0})
        import sqlite3
        bare = sqlite3.connect(":memory:")
        bare.row_factory = sqlite3.Row
        try:
            self.assertEqual(office._reel_progress_base(bare), {
                "done_total": 0, "eligible_total": 0, "remaining": 0, "overall_pct": 0.0})
        finally:
            bare.close()

    def test_transcode_progress_matches_todo(self):
        self.add_video(converted=True)
        self.add_video(fmt="MOV", codec="hevc", duration=5)
        conn = self.connect()
        try:
            prog = pix.transcode_progress(conn)
            todo = pix.transcode_todo(conn)
            self.assertEqual(prog, {"done_total": 1, "eligible_total": 2, "remaining": len(todo), "overall_pct": 50.0})
        finally:
            conn.close()


class ReelOfficeJsTest(unittest.TestCase):
    def setUp(self):
        self.js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")

    def test_reel_popup_has_overall_progress_and_batch_line(self):
        for token in ("reelWorkHtml", "reel_progress", "s.key === 'reel'", "동영상 변환 현황",
                      "office-face-overall", "전체 진행", "이번 작업", "office-face-batch-tag",
                      "전체 완료!", "변환 대상 동영상이 없습니다.", "남은 "):
            self.assertIn(token, self.js)

    def test_reel_work_html_renders_zero_partial_and_complete(self):
        import quickjs
        m = re.search(r"function reelWorkHtml\(s\)\s*\{.*?\n\}", self.js, flags=re.S)
        self.assertIsNotNone(m)
        ctx = quickjs.Context()
        ctx.eval("function escapeHtml(v) { return String(v); }")
        ctx.eval(m.group(0))
        ctx.eval("const __zero = reelWorkHtml({key: 'reel', state: 'off', reel_progress: "
                 "{done_total: 0, eligible_total: 0, remaining: 0, overall_pct: 0.0}});"
                 "const __part = reelWorkHtml({key: 'reel', state: 'working', detail: '3/88 (3%) · clip.mp4', "
                 "reel_progress: {done_total: 1, eligible_total: 3, remaining: 2, overall_pct: 33.3}});"
                 "const __done = reelWorkHtml({key: 'reel', state: 'off', "
                 "reel_progress: {done_total: 2, eligible_total: 2, remaining: 0, overall_pct: 100.0}});")
        zero = ctx.eval("__zero")
        part = ctx.eval("__part")
        done = ctx.eval("__done")
        self.assertIn("변환 대상 동영상이 없습니다.", zero)
        self.assertIn("0 / 0개", zero)
        self.assertIn("1 / 3개", part)
        self.assertIn("33.3%", part)
        self.assertIn("남은 2개", part)
        self.assertIn("이번 작업", part)
        self.assertIn("3/88 (3%) · clip.mp4", part)
        self.assertIn('width:33.3%', part)
        self.assertIn("전체 완료!", done)
        self.assertIn("100%", done)


if __name__ == "__main__":
    unittest.main()
