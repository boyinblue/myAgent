#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎬 동영상 자르기·compat 캐시/타임스탬프 재생 불가 수정 회귀 테스트 (2027-01-01)

배경: 동영상 자르기(원본 교체) 뒤 브라우저 재생이 안 되던 문제 —
  1) compat URL 에 해시가 없고 Cache-Control: max-age=3600 이라 브라우저가 옛 변환본을 캐시에서 재생
  2) 아이폰 공간음향(APAC)까지 복사한 트림본과 타임스탬프 정규화 없는 변환으로 compat 의 start_time>0·빈 edit(elst)

- `_trim_ffmpeg_cmd`: 오디오는 첫 트랙만(`-map 0:a:0?`) 복사합니다 (`0:a?` 로 두 번째 오디오까지 복사하지 않음).
- `_compat_ffmpeg_cmd` / `transcode_compat`: `setpts=PTS-STARTPTS`(기존 스케일 필터 앞) · `asetpts=PTS-STARTPTS` 로
  시작 타임스탬프를 0으로 정규화합니다.
  - 실제 ffmpeg: 스트림마다 시작 시각이 밀린(비디오·AAC·0초 오디오) 입력에서도 출력 start_time=0.000·빈 edit 없음·디코드 오류 0
  - 오디오가 없는 영상도 안전하게 변환합니다.
- A/V 싱크(2027-01-01 후속): 오디오가 비디오보다 먼저 시작하는 입력(아이폰 트림본: 비디오 1.465990 vs AAC 1.280000)은
  스트림별 0 정규화만 하면 오디오가 그 차이(0.186초)만큼 늦게 들립니다.
  - `_compat_av_offset(src)` = `video_start - audio_start` (양수 = 오디오가 먼저 시작, 오디오 없으면/실패 0.0)
  - 양수면 `-af "asetpts=PTS-STARTPTS,atrim=start=<차이>,asetpts=PTS-STARTPTS"` 로 오디오 머리를 그만큼 잘라 둘 다 0에서 시작
    (atrim=start 는 필터 입력 PTS 기준이라 먼저 asetpts 로 0부터 다시 매긴 뒤 잘라야 하고, 뒤의 asetpts 가 없으면 빈 edit 가 생깁니다)
  - 음수면 `-af "asetpts=PTS-STARTPTS,adelay=<ms>:all=1"` 로 오디오 앞에 무음을 넣습니다.
- `api_photo_video_compat` · `api_photo_trash_compat`: 응답 Cache-Control: no-store (206 구간·옛 변환본 캐시 방지).
- 목록 요약의 동영상 항목에 sha256 이 실려 프런트(videos.js)가 `/video/compat?x=1&s=<sha 앞 16자>` 로 캐시를 구분합니다.
- dashboard.html: showViewerVideo·playCompatVideo·loadVideoTrimCompat 이 compat URL 에 sha16 을 붙이고,
  compat 재생이 실패하면 v.onerror 로 안내(검은 화면 대신 안내+내려받기)를 보여 줍니다.
- videos.js: compatUrl(it) 이 &s=<sha16> 을 붙이고 플레이어·쇼츠 compat 경로 모두 그 URL 을 씁니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_video_compat_cache_trim_fix.py' -v
"""

import hashlib
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
VIDEOS_JS = (WEB_DASHBOARD_DIR / "static" / "videos.js").read_text(encoding="utf-8")
HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _fn(name):
    """dashboard.html 안의 최상위 함수 본문 (2칸 들여쓰기 기준)."""
    import re
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


# ============================================================ 1. ffmpeg 명령 (인자만 검사)

class TrimCompatCommandTest(unittest.TestCase):
    def test_trim_command_maps_only_first_audio_track(self):
        for mode in ("copy", "reencode"):
            cmd = photos._trim_ffmpeg_cmd(Path("/tmp/in.mov"), Path("/tmp/out.mov"), 16.5, 46.6, mode, ".mov")
            self.assertIn("0:v:0?", cmd)
            self.assertIn("0:a:0?", cmd, mode)
            self.assertNotIn("0:a?", cmd, "두 번째 오디오(아이폰 공간음향 APAC)까지 복사하면 안 됩니다")
            # -map 다음 인자로 짝을 이룹니다
            self.assertEqual(cmd[cmd.index("0:a:0?") - 1], "-map")
            self.assertEqual(cmd[cmd.index("0:v:0?") - 1], "-map")

    def test_compat_command_normalizes_start_pts_before_scale(self):
        cmd = pix._compat_ffmpeg_cmd(Path("/tmp/in.mov"), Path("/tmp/out.mp4"))
        self.assertIsInstance(cmd, list)
        vf = cmd[cmd.index("-vf") + 1]
        self.assertTrue(vf.startswith("setpts=PTS-STARTPTS,"), vf)
        self.assertIn("scale='if(gt(iw,ih),min(1280,iw),-2)'", vf)   # 기존 스케일 필터 유지
        self.assertTrue(vf.endswith(",format=yuv420p"), vf)           # yuv420p 는 필터 맨 뒤
        self.assertEqual(cmd[cmd.index("-af") + 1], "asetpts=PTS-STARTPTS")
        self.assertEqual(cmd[cmd.index("-map") + 1], "0:v:0")
        self.assertEqual(cmd[cmd.index("-map", cmd.index("-map") + 1) + 1], "0:a:0?")
        self.assertIn("+faststart", cmd)
        self.assertEqual(cmd[-1], "/tmp/out.mp4")

    def test_compat_command_trims_leading_audio_to_video_start(self):
        cmd = pix._compat_ffmpeg_cmd(Path("/tmp/in.mov"), Path("/tmp/out.mp4"), 0.18599)
        self.assertEqual(cmd[cmd.index("-af") + 1],
                         "asetpts=PTS-STARTPTS,atrim=start=0.185990,asetpts=PTS-STARTPTS")

    def test_compat_command_delays_late_audio_with_adelay(self):
        cmd = pix._compat_ffmpeg_cmd(Path("/tmp/in.mov"), Path("/tmp/out.mp4"), -0.278667)
        self.assertEqual(cmd[cmd.index("-af") + 1], "asetpts=PTS-STARTPTS,adelay=279:all=1")

    def test_compat_command_ignores_negligible_skew(self):
        for skew in (0.0, 0.0005, -0.0005):
            cmd = pix._compat_ffmpeg_cmd(Path("/tmp/in.mov"), Path("/tmp/out.mp4"), skew)
            self.assertEqual(cmd[cmd.index("-af") + 1], "asetpts=PTS-STARTPTS", skew)


# ============================================================ 2. 실제 ffmpeg 변환

def _probe(path: Path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=start_time,duration:stream=index,codec_type,codec_name,start_time,duration,nb_frames",
                          "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise AssertionError(f"ffprobe 실패: {out.stderr[:300]}")
    return json.loads(out.stdout)


def _elst_entries(path: Path):
    """MP4 의 edit list(elst) 항목들 — [(segment_duration, media_time), ...] 목록의 목록.
    빈 edit 는 media_time == -1 로 나타납니다."""
    data = path.read_bytes()[:400000]
    found, i = [], 0
    while True:
        i = data.find(b"elst", i + 4)
        if i < 0:
            return found
        off = i + 4
        ver = data[off]
        n = struct.unpack(">I", data[off + 4:off + 8])[0]
        if ver not in (0, 1) or n > 32:
            continue
        q, segs = off + 8, []
        for _ in range(n):
            if ver == 1:
                sd, mt, _rate = struct.unpack(">QqI", data[q:q + 20])
                q += 20
            else:
                sd, mt, _rate = struct.unpack(">IiI", data[q:q + 12])
                q += 12
            segs.append((sd, mt))
        found.append(segs)


def _decode_errors(path: Path):
    out = subprocess.run(["ffmpeg", "-v", "error", "-nostats", "-i", str(path), "-f", "null", "-"],
                         capture_output=True, text=True, timeout=120)
    return out.returncode, out.stderr.strip()


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg · ffprobe 가 필요합니다")
class TranscodeNormalizeFfmpegTest(unittest.TestCase):
    """실제 ffmpeg 로 시작 타임스탬프가 밀린 입력(아이폰 트림본 모양)과 오디오 없는 영상을 변환해 확인."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        # 비디오 1.2초 늦게 · 첫 오디오 0.95초 늦게 · 둘째 오디오 0초 → 예전 변환은 start_time>0·빈 edit 가 됐습니다
        cls.offset_src = cls.root / "offset.mov"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=2.4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.4",
            "-filter_complex",
            "[0:v]setpts=PTS+1.2/TB,split=1[v];[1:a]asetpts=PTS+0.95/TB[a0];[1:a]asetpts=PTS+0/TB[a1]",
            "-map", "[v]", "-map", "[a0]", "-map", "[a1]",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
            "-shortest", str(cls.offset_src)], check=True, capture_output=True, timeout=120)
        cls.noaudio_src = cls.root / "noaudio.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=1.2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(cls.noaudio_src)],
            check=True, capture_output=True, timeout=120)
        # 아이폰 트림본 모양: -c copy 로 비디오 1.465990초 · AAC 1.280000초에서 시작 (오디오가 0.186초 먼저)
        vid, aud = cls.root / "vid.mp4", cls.root / "aud.m4a"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x240:rate=30:duration=2.4", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-video_track_timescale", "19200", str(vid)],
                       check=True, capture_output=True, timeout=120)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=48000:duration=2.586", "-c:a", "aac", "-b:a", "128k", str(aud)],
                       check=True, capture_output=True, timeout=120)
        cls.trim_src = cls.root / "trim.mov"
        # AAC 인코더 프라임(1024 samples = 0.021333초)을 보정해 오디오 스트림 start_time 이 1.280000 이 되게 합니다
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-itsoffset", "1.465990", "-i", str(vid),
                        "-itsoffset", "1.301333", "-i", str(aud), "-map", "0:v:0", "-map", "1:a:0",
                        "-c", "copy", str(cls.trim_src)], check=True, capture_output=True, timeout=120)
        # 반대 방향: 비디오 0.5초 · AAC 0.8초(오디오가 0.3초 늦게 시작)
        cls.lag_src = cls.root / "lag.mov"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-itsoffset", "0.5", "-i", str(vid),
                        "-itsoffset", "0.821333", "-i", str(aud), "-map", "0:v:0", "-map", "1:a:0",
                        "-c", "copy", str(cls.lag_src)], check=True, capture_output=True, timeout=120)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _transcode(self, src, name):
        dest = self.root / "out" / name
        with mock.patch.object(pix, "prune_compat_cache"):
            pix.transcode_compat(src, dest)
        return dest

    def _transcode_with_offset(self, src, name, offset):
        """오프셋 보정을 고정값으로 바꿔 변환 (비교 기준용)."""
        dest = self.root / "out" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(pix._compat_ffmpeg_cmd(src, dest, offset), capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise AssertionError(res.stderr[-300:])
        return dest

    @staticmethod
    def _streams(info):
        return (next(s for s in info["streams"] if s["codec_type"] == "video"),
                next(s for s in info["streams"] if s["codec_type"] == "audio"))

    def test_offset_fixture_actually_has_delayed_streams(self):
        info = _probe(self.offset_src)
        starts = {s["index"]: float(s["start_time"]) for s in info["streams"]}
        self.assertEqual(len(info["streams"]), 3)
        self.assertGreater(starts[0], 0.5)       # 비디오가 늦게 시작
        self.assertGreater(starts[1], 0.3)       # AAC 도 늦게 시작
        self.assertAlmostEqual(starts[2], 0.0, places=2)   # 둘째 오디오만 0초
        self.assertAlmostEqual(float(info["format"]["start_time"]), 0.0, places=2)

    def test_transcode_normalizes_start_time_and_leaves_no_empty_edit(self):
        dest = self._transcode(self.offset_src, "offset_compat.mp4")
        self.assertTrue(dest.exists())
        info = _probe(dest)
        self.assertAlmostEqual(float(info["format"]["start_time"]), 0.0, places=3)
        self.assertEqual(len(info["streams"]), 2)        # 비디오 + 첫 오디오만
        self.assertEqual([s["codec_name"] for s in info["streams"]], ["h264", "aac"])
        for s in info["streams"]:
            self.assertAlmostEqual(float(s["start_time"]), 0.0, places=3, msg=s)
            self.assertGreater(float(s["duration"]), 1.0)
        # 빈 edit(media_time -1)가 없어야 합니다 — 타임라인/길이 흔들림의 원인
        elsts = _elst_entries(dest)
        self.assertTrue(elsts)
        for segs in elsts:
            self.assertTrue(all(mt != -1 for _sd, mt in segs), elsts)
        code, err = _decode_errors(dest)
        self.assertEqual((code, err), (0, ""))

    def test_audio_less_video_transcodes_safely(self):
        dest = self._transcode(self.noaudio_src, "noaudio_compat.mp4")
        self.assertTrue(dest.exists())
        info = _probe(dest)
        self.assertEqual([s["codec_type"] for s in info["streams"]], ["video"])
        self.assertAlmostEqual(float(info["format"]["start_time"]), 0.0, places=3)
        self.assertAlmostEqual(float(info["streams"][0]["start_time"]), 0.0, places=3)
        for segs in _elst_entries(dest):
            self.assertTrue(all(mt != -1 for _sd, mt in segs), segs)
        self.assertEqual(_decode_errors(dest), (0, ""))

    # ---- A/V 싱크: 오디오가 비디오보다 먼저 시작할 때 atrim 으로 먼저 맞추기 ----

    def test_trim_fixture_actually_has_leading_audio_like_iphone_trim(self):
        info = _probe(self.trim_src)
        v, a = self._streams(info)
        self.assertEqual(len(info["streams"]), 2)
        self.assertAlmostEqual(float(v["start_time"]), 1.46599, places=4)
        self.assertAlmostEqual(float(a["start_time"]), 1.28, places=4)
        lead = float(v["start_time"]) - float(a["start_time"])
        self.assertAlmostEqual(lead, 0.18599, places=4)
        self.assertAlmostEqual(pix._compat_av_offset(self.trim_src), lead, places=4)
        self.assertAlmostEqual(pix._compat_av_offset(self.noaudio_src), 0.0, places=6)
        self.assertEqual(pix._compat_av_offset(self.root / "missing.mov"), 0.0)

    def test_leading_audio_is_trimmed_by_exact_offset_to_sync_with_video(self):
        lead = pix._compat_av_offset(self.trim_src)
        self.assertAlmostEqual(lead, 0.18599, places=4)
        dest = self._transcode(self.trim_src, "trim_compat.mp4")
        info = _probe(dest)
        v, a = self._streams(info)
        self.assertAlmostEqual(float(info["format"]["start_time"]), 0.0, places=3)
        self.assertEqual([s["codec_name"] for s in info["streams"]], ["h264", "aac"])
        for s in (v, a):
            self.assertAlmostEqual(float(s["start_time"]), 0.0, places=3, msg=s)
        # 빈 edit(media_time -1) 없음
        elsts = _elst_entries(dest)
        self.assertTrue(elsts)
        for segs in elsts:
            self.assertTrue(all(mt != -1 for _sd, mt in segs), segs)
        self.assertEqual(_decode_errors(dest), (0, ""))
        # 오프셋 보정 없이(0 고정) 변환한 것과 비교: 오디오 길이가 정확히 0.186초 짧아졌는지
        base = self._transcode_with_offset(self.trim_src, "trim_base.mp4", 0.0)
        _bv, ba = self._streams(_probe(base))
        trimmed = float(ba["duration"]) - float(a["duration"])
        self.assertAlmostEqual(trimmed, lead, delta=0.0015, msg=f"trimmed={trimmed} lead={lead}")
        self.assertAlmostEqual(trimmed, 0.18599, delta=0.0015)
        # 자르고 난 오디오는 비디오와 같은 지점에서 끝나야 함 (AAC 한 프레임 0.021초 + 컨테이너 여유)
        self.assertAlmostEqual(float(a["duration"]), float(v["duration"]), delta=0.05)

    def test_late_audio_is_delayed_by_adelay_to_sync_with_video(self):
        offset = pix._compat_av_offset(self.lag_src)
        self.assertLess(offset, -0.2)
        dest = self._transcode(self.lag_src, "lag_compat.mp4")
        info = _probe(dest)
        v, a = self._streams(info)
        self.assertAlmostEqual(float(info["format"]["start_time"]), 0.0, places=3)
        for s in (v, a):
            self.assertAlmostEqual(float(s["start_time"]), 0.0, places=3, msg=s)
        for segs in _elst_entries(dest):
            self.assertTrue(all(mt != -1 for _sd, mt in segs), segs)
        self.assertEqual(_decode_errors(dest), (0, ""))
        base = self._transcode_with_offset(self.lag_src, "lag_base.mp4", 0.0)
        _bv, ba = self._streams(_probe(base))
        delayed = float(a["duration"]) - float(ba["duration"])
        self.assertAlmostEqual(delayed, round(-offset * 1000) / 1000, delta=0.0015,
                               msg=f"delayed={delayed} offset={offset}")


# ============================================================ 3. HTTP 응답 (캐시 헤더·목록 sha)

class CompatCacheApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "ssd"
        self.root.mkdir()
        self.db_path = base / "photo_index.db"
        self.users_db = base / "users.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root), "allow_root_filesystem": True}],
                    "db_path": self.db_path, "extensions": set(pix.DEFAULT_EXTENSIONS)}
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self._n = 0
        for p in (mock.patch.object(photos, "_db", side_effect=self._fresh_db),
                  mock.patch.object(pix, "THUMB_DIR", base / "thumbs"),
                  mock.patch.object(pix, "VIDEO_COMPAT_DIR", base / "compat"),
                  mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})):
            p.start()
            self.addCleanup(p.stop)
        self.client = login_viewer(dashboard_app.app.test_client())
        with self.client.session_transaction() as sess:
            sess.update(admin_authenticated=True, admin_last_active=time.time() + 10 ** 6)

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        return conn, self.cfg

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def add_photo(self, name, media_type="video"):
        self._n += 1
        rel = f"2026/01/{name}"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (b"0123456789" * 20) + f"{self._n}-{name}".encode()
        path.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, duration, video_codec, taken_at, "
            "first_indexed_at, width, height) VALUES (?, ?, ?, ?, ?, ?, '2026-01-02T22:36:43', ?, 1080, 1920)",
            (sha, len(data), "MOV" if media_type == "video" else "JPG", media_type,
             32.3 if media_type == "video" else None, "hevc" if media_type == "video" else None,
             pix.now_iso())).lastrowid
        fid = self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
            "VALUES (?, 1, ?, ?, ?, 0)", (pid, rel, name, len(data))).lastrowid
        self.conn.commit()
        return pid, sha, fid

    def write_compat(self, sha, payload=b"FAKEMP4" * 64):
        compat = pix.compat_path(sha)
        compat.parent.mkdir(parents=True, exist_ok=True)
        compat.write_bytes(payload)
        return compat

    # ---- 캐시 헤더 ----

    def test_video_compat_response_is_no_store_including_range_206(self):
        vid, sha, _ = self.add_photo("IMG_2257.MOV")
        self.write_compat(sha, b"FAKEMP4!")
        resp = self.call("get", f"/api/photos/{vid}/video/compat?x=1&s={sha[:16]}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        rng = self.call("get", f"/api/photos/{vid}/video/compat?x=1&s={sha[:16]}", headers={"Range": "bytes=0-3"})
        self.assertEqual(rng.status_code, 206)
        self.assertEqual(rng.data, b"FAKE")
        self.assertEqual(rng.headers.get("Cache-Control"), "no-store")

    def test_trash_compat_response_is_no_store(self):
        vid, sha, fid = self.add_photo("IMG_2257.MOV")
        res = pix.trash_files(self.conn, self.cfg, [fid], "manual", "20270101-213752-trim")
        self.assertEqual(res["moved"], 1, res)
        tid = self.conn.execute("SELECT id FROM photo_trash ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.write_compat(sha, b"TRASHMP4")
        resp = self.call("get", f"/api/photos/trash/{tid}/compat")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"TRASHMP4")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    # ---- 목록의 sha256 (videos.js 가 compat URL 에 붙일 해시) ----

    def test_video_list_items_carry_sha256_and_images_do_not(self):
        vid, vsha, _ = self.add_photo("IMG_2257.MOV")
        img, _isha, _ = self.add_photo("SHOT.JPG", media_type="image")
        resp = self.call("get", "/api/photos?per_page=50")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        by_id = {it["id"]: it for it in resp.get_json()["items"]}
        self.assertEqual(by_id[vid]["sha256"], vsha)
        self.assertNotIn("sha256", by_id[img])
        # 상세 응답의 sha256 은 그대로 있고 compat URL 과 같은 앞 16자가 나옵니다
        detail = self.call("get", f"/api/photos/{vid}").get_json()
        self.assertEqual(detail["sha256"][:16], vsha[:16])


# ============================================================ 4. 프런트엔드 정적 검사

class CompatFrontendTemplateTest(unittest.TestCase):
    def test_dashboard_compat_urls_include_sha16(self):
        play_compat = _fn("playCompatVideo")
        self.assertIn("const sha = d.sha256 ? `&s=${encodeURIComponent(String(d.sha256).slice(0, 16))}` : '';", play_compat)
        self.assertIn("if (s.ready) { play(`${base}?x=1${sens}${sha}`, true); return; }", play_compat)
        trim_compat = _fn("loadVideoTrimCompat")
        self.assertIn("const sha = d.sha256 ? `&s=${encodeURIComponent(String(d.sha256).slice(0, 16))}` : '';", trim_compat)
        self.assertIn("tv.src = `${base}?x=1${sens}${sha}`;", trim_compat)
        # compat 상태 확인 주소는 그대로 (해시는 변환본 재생 URL 에만)
        self.assertIn("`${base}/status?x=1${sens}${retry}`", play_compat)

    def test_show_viewer_video_shows_note_when_compat_playback_fails(self):
        show = _fn("showViewerVideo")
        # 변환본 재생 실패 → 검은 화면 대신 안내 + 내려받기 링크
        self.assertIn("const fail = (msg) => { v.onerror = null; v.style.display = 'none'; img.style.display = ''; note(msg); };", show)
        self.assertIn("if (isCompat) v.onerror = () => fail('이 동영상을 재생하지 못했습니다.');", show)
        self.assertIn("play(url);", show)
        # 원본 재생 실패 → 변환본으로 폴백하는 기존 동작 유지
        self.assertIn("v.onerror = () => { v.onerror = null; v.style.display = 'none'; img.style.display = ''; compat(); };", show)

    def test_videos_js_compat_url_uses_sha16_for_player_and_shorts(self):
        self.assertIn("function compatUrl(it) {", VIDEOS_JS)
        compat_url = VIDEOS_JS[VIDEOS_JS.index("function compatUrl(it) {"):]
        compat_url = compat_url[:compat_url.index("\n  }")]
        self.assertIn("it.sha256", compat_url)
        self.assertIn("slice(0, 16)", compat_url)
        self.assertIn("'/api/photos/' + it.id + '/video/compat?x=1' + sensQuery() + sha", compat_url)
        # 플레이어·쇼츠 두 compat 경로 모두 compatUrl(it) 을 씁니다
        self.assertEqual(VIDEOS_JS.count("v.src = compatUrl(it);"), 2)
        self.assertNotIn("v.src = base + '?x=1' + sensQuery();", VIDEOS_JS)


if __name__ == "__main__":
    unittest.main()
