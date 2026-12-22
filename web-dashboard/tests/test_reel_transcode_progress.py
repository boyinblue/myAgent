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
import os
import re
import subprocess
import sys
import tempfile
import threading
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


if __name__ == "__main__":
    unittest.main()
