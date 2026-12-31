#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖼️ 동영상 AI 3장 콜라주 · 음성 자막 힌트 · 자르기(replace) 후 stale 자막 정리 회귀 테스트

- photo_index.video_frame(path, max_side, seek="1"): 기본 seek("1" → 1.000초) 유지, 실패 시 0초 폴백,
  seek 인자를 주면 그 시각("-ss 2.500")을 먼저 시도.
- photo_index.video_collage(path, max_side, duration=None):
  · 긴 영상(>3.0s)은 20%·50%·80% 세 장면을 뽑아 가로 영상은 가로 3분할, 세로 영상은 세로 3분할 콜라주 JPEG(PIL 이미지)로 합성
  · 짧은 영상(<=3.0s)이나 길이 미상이면 1초/0초 단일 장면 폴백
  · 콜라주를 못 만들면 단일 장면(video_frame)으로 안전하게 폴백
- photo_ai.prepare_image: 동영상이면 video_collage 사용(3초 초과 영상은 콜라주 크기로 JPEG)
- photo_ai.build_prompt/analyze_bytes: video_collage=True 일 때만 "초반(20%)·중반(50%)·후반(80%) 3개 장면 콜라주" 안내 1줄
- photo_ai.photo_hints: photos.subtitle 이 비어 있지 않으면 "음성 자막: …" 힌트를 앞 400자까지 포함.
  자막이 없으면 기존 힌트 그대로.
- photo_ai._prepare_analyze_job / _analyze_job_remote: job 에 duration·media_type 을 싣고, 3초 초과 동영상 분석에만
  prepare_image(duration=…) 와 analyze_bytes(video_collage=True) 를 넘김 (이미지는 기존 호출 그대로).
- web-dashboard/photos.py trim(replace): 잘린 동영상의 subtitle·subtitle_error·subtitle_at 을 NULL 로 비워
  타임스탬프가 어긋난 자막을 남기지 않고, 응답에 subtitle_reset 을 알려 주며, photo_stt 가 다시 인식 대상으로 잡음.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_video_collage_and_subtitle_hint.py' -v
"""

import hashlib
import io
import os
import shutil
import sqlite3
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
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _jpeg_bytes(width=64, height=36, color=(120, 160, 200)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "JPEG")
    return buf.getvalue()


def _make_video(path: Path, size="320x180", seconds=4.0, rate=15):
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", str(rate),
           "-c:a", "aac", "-b:a", "48k", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return path


class VideoFrameSeekTest(unittest.TestCase):
    def test_video_frame_accepts_seek_and_keeps_default_fallback(self):
        jpeg = _jpeg_bytes()
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if len(calls) == 1:
                return subprocess.CompletedProcess(cmd, 1, b"", b"")   # 첫 시각 실패 → 0초 폴백
            return subprocess.CompletedProcess(cmd, 0, jpeg, b"")

        with mock.patch.object(pix.subprocess, "run", side_effect=fake_run):
            img = pix.video_frame("/tmp/clip.mp4", 300)
        self.assertEqual(img.size, (64, 36))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("-ss") + 1], "1.000")
        self.assertEqual(calls[1][calls[1].index("-ss") + 1], "0.000")

        calls.clear()
        with mock.patch.object(pix.subprocess, "run", side_effect=fake_run):
            pix.video_frame("/tmp/clip.mp4", 300, seek="2.5")
        self.assertEqual(calls[0][calls[0].index("-ss") + 1], "2.500")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg · ffprobe 가 필요합니다")
class VideoCollageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.land = _make_video(root / "land.mp4", "320x180", 4.0)
        cls.port = _make_video(root / "port.mp4", "180x320", 4.0)
        cls.short = _make_video(root / "short.mp4", "320x180", 2.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_landscape_video_collage_splits_into_three_columns(self):
        img = pix.video_collage(self.land, 300, duration=4.0)
        with img:
            self.assertEqual(img.mode, "RGB")
            self.assertEqual(img.width, 300)
            self.assertLessEqual(img.height, 100)   # 3분할 패널 높이 (16:9 → 100*9/16≈56)

    def test_portrait_video_collage_splits_into_three_rows(self):
        img = pix.video_collage(self.port, 300, duration=4.0)
        with img:
            self.assertEqual(img.height, 300)
            self.assertLessEqual(img.width, 100)

    def test_collage_uses_20_50_80_percent_frames(self):
        from PIL import Image
        seeks = []

        def fake_frame(path, max_side, seek="1"):
            seeks.append(seek)
            return Image.new("RGB", (90, 160), (40, 80, 120))   # 세로형

        with mock.patch.object(pix, "video_frame", side_effect=fake_frame):
            img = pix.video_collage(self.land, 300, duration=10.0)
        self.assertEqual(seeks, ["2.000", "5.000", "8.000"])
        self.assertEqual(img.height, 300)
        self.assertLessEqual(img.width, 100)

    def test_short_video_or_unknown_duration_falls_back_to_single_frame(self):
        img = pix.video_collage(self.short, 300, duration=2.0)
        with img:
            self.assertLessEqual(img.width, 300)
            self.assertGreater(img.height, 100)   # 3분할이 아닌 단일 장면 (300x168)
        # duration 을 모르면 ffprobe 로 확인
        self.assertAlmostEqual(pix.video_duration(self.land), 4.0, delta=0.3)
        img2 = pix.video_collage(self.short, 300, duration=None)
        with img2:
            self.assertLessEqual(img2.width, 300)
            self.assertGreater(img2.height, 100)
        # 길이를 끝내 모르면 단일 장면
        with mock.patch.object(pix, "video_duration", return_value=None):
            img3 = pix.video_collage(self.land, 300, duration=None)
        with img3:
            self.assertLessEqual(img3.width, 300)
            self.assertGreater(img3.height, 100)

    def test_collage_failure_falls_back_to_single_frame(self):
        from PIL import Image

        def fake_frame(path, max_side, seek="1"):
            if seek != "1":
                raise RuntimeError("장면 추출 실패")
            return Image.new("RGB", (120, 68), (1, 2, 3))

        with mock.patch.object(pix, "video_frame", side_effect=fake_frame):
            img = pix.video_collage(self.land, 300, duration=10.0)
        with img:
            self.assertEqual(img.size, (120, 68))


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg · ffprobe 가 필요합니다")
class VideoCollagePrepareImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.land = _make_video(root / "land.mp4", "320x180", 4.0)
        cls.short = _make_video(root / "short.mp4", "320x180", 2.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_prepare_image_uses_collage_for_long_video(self):
        from PIL import Image
        data = photo_ai.prepare_image(str(self.land), 300, 0, duration=4.0)
        img = Image.open(io.BytesIO(data))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(img.width, 300)
        self.assertLessEqual(img.height, 100)

    def test_prepare_image_single_frame_for_short_video(self):
        from PIL import Image
        data = photo_ai.prepare_image(str(self.short), 300, 0, duration=2.0)
        img = Image.open(io.BytesIO(data))
        self.assertEqual(img.width, 300)
        self.assertGreater(img.height, 100)


class SubtitleHintAndPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.n = 0
        self.conn.commit()

    def add_photo(self, *, media_type="video", duration=4.0, subtitle=None, rel_path=None):
        self.n += 1
        sha = hashlib.sha256(f"collage-test-{self.n}".encode()).hexdigest()
        ext = ".mp4" if media_type == "video" else ".jpg"
        rel = rel_path or f"2026/12/CLIP_{self.n}{ext}"
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, duration, taken_at, first_indexed_at, subtitle) "
            "VALUES (?, 1000, ?, ?, ?, '2026-12-30T10:00:00', ?, ?)",
            (sha, "MP4" if media_type == "video" else "JPEG", media_type, duration, pix.now_iso(), subtitle)).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, missing) "
            "VALUES (?, 1, ?, ?, ?, 0)", (pid, rel, Path(rel).name, ext))
        self.conn.commit()
        return pid, sha

    def test_subtitle_hint_included_and_truncated_to_400_chars(self):
        long_text = "안녕하세요 오늘은 가족과 함께 공원에 갔어요. " * 60
        pid, _ = self.add_photo(subtitle="00:00:00.000 --> 00:00:02.000 " + long_text)
        hints = photo_ai.photo_hints(self.conn, pid)
        sub_hints = [h for h in hints if h.startswith("음성 자막: ")]
        self.assertEqual(len(sub_hints), 1, hints)
        value = sub_hints[0][len("음성 자막: "):]
        self.assertEqual(len(value), photo_ai.MAX_SUBTITLE_HINT_LEN)
        self.assertEqual(len(value), 400)
        self.assertIn("안녕하세요", value)
        self.assertNotIn("\n", value)
        self.assertIn("00:00:00.000", value)

    def test_no_subtitle_hint_when_subtitle_missing_or_empty(self):
        pid_none, _ = self.add_photo(subtitle=None)
        pid_empty, _ = self.add_photo(subtitle="")
        pid_image, _ = self.add_photo(media_type="image", duration=None, subtitle=None, rel_path="2026/12/IMG_1.jpg")
        for pid in (pid_none, pid_empty, pid_image):
            hints = photo_ai.photo_hints(self.conn, pid)
            self.assertFalse([h for h in hints if h.startswith("음성 자막")], (pid, hints))

    def test_collage_prompt_line_only_when_video_collage(self):
        default_prompt = photo_ai.build_prompt([])
        collage_prompt = photo_ai.build_prompt([], video_collage=True)
        self.assertNotIn("초반(20%)", default_prompt)
        self.assertIn("동영상의 초반(20%)·중반(50%)·후반(80%) 3개 장면을 이어 붙인 콜라주", collage_prompt)
        self.assertEqual(collage_prompt.count("초반(20%)"), 1)

    def test_prepare_analyze_job_carries_duration_media_type_and_subtitle_hint(self):
        pid, _ = self.add_photo(subtitle="00:00:00.000 --> 00:00:02.000 좋은 아침입니다")
        job = photo_ai._prepare_analyze_job(self.conn, {"use_hints": True}, pid, "/tmp/clip.mp4", "gemini")
        self.assertEqual(job["duration"], 4.0)
        self.assertEqual(job["media_type"], "video")
        self.assertTrue(any(h.startswith("음성 자막: ") and "좋은 아침입니다" in h for h in job["hints"]))

    def test_analyze_job_remote_uses_collage_flags_only_for_long_videos(self):
        calls = {}

        def fake_prepare(src, max_side, rotation=0, duration=None):
            calls["prepare"] = (max_side, rotation, duration)
            return b"jpeg"

        def fake_analyze(cfg, model, jpeg, hints=None, comment=None, previous=None, want_location=False,
                         ref="", video_collage=False):
            calls["analyze"] = video_collage
            return {"caption": "설명", "tags": [], "raw": "{}", "model": model}

        base_job = {"photo_id": 1, "sha256": "s", "src": "/tmp/clip.mp4", "rotation": 0,
                    "previous": {}, "comment": "", "want_location": False, "hints": []}
        cfg = {"max_side": 300, "gemini_max_side": 300}

        with mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze):
            photo_ai._analyze_job_remote(cfg, "vision", dict(base_job, duration=4.0, media_type="video"))
            self.assertEqual(calls["prepare"], (300, 0, 4.0))
            self.assertTrue(calls["analyze"])

            photo_ai._analyze_job_remote(cfg, "vision", dict(base_job, duration=2.0, media_type="video"))
            self.assertEqual(calls["prepare"], (300, 0, 2.0))
            self.assertFalse(calls["analyze"])

    def test_analyze_job_remote_image_path_keeps_original_signatures(self):
        calls = {}

        def fake_prepare(src, max_side, rotation=0):   # 이미지 경로는 기존 3인자 그대로
            calls["prepare"] = (max_side, rotation)
            return b"jpeg"

        def fake_analyze(cfg, model, jpeg, hints=None, comment=None, previous=None,
                         want_location=False, ref=""):   # video_collage 인자를 받지 않는 기존 형태
            calls["ref"] = ref
            return {"caption": "설명", "tags": [], "raw": "{}", "model": model}

        job = {"photo_id": 7, "sha256": "s", "src": "/tmp/IMG_7.jpg", "rotation": 90, "duration": None,
               "media_type": "image", "previous": {}, "comment": "", "want_location": False, "hints": []}
        with mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze):
            result = photo_ai._analyze_job_remote({"max_side": 300, "gemini_max_side": 300}, "vision", job)
        self.assertEqual(calls["prepare"], (300, 90))
        self.assertEqual(calls["ref"], "photo:7")
        self.assertEqual(result["caption"], "설명")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg · ffprobe 가 필요합니다")
class TrimClearsStaleSubtitleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_tmp = tempfile.TemporaryDirectory()
        cls.fixture_mp4 = _make_video(Path(cls.fixture_tmp.name) / "fixture.mp4", "160x120", 4.0)
        cls.fixture_bytes = cls.fixture_mp4.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_tmp.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.users_db = self.root / "users.db"
        self.db_path = self.root / "photo_index.db"
        self.media_root = (self.root / "media").resolve()
        self.rel = "2026/12/CLIP_SUB.mp4"
        self.src = self.media_root / self.rel
        self.src.parent.mkdir(parents=True)
        self.src.write_bytes(self.fixture_bytes)
        self.sha = hashlib.sha256(self.fixture_bytes).hexdigest()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, mime_type, media_type, duration, video_codec, "
            "width, height, taken_at, first_indexed_at, subtitle, subtitle_model, subtitle_at) "
            "VALUES (?, ?, 'MP4', 'video/mp4', 'video', 4.0, 'h264', 160, 120, '2026-12-30T10:00:00', ?, "
            "'00:00:00.000 --> 00:00:02.000 안녕하세요', 'whisper-large', '2026-12-30T11:00:00')",
            (self.sha, len(self.fixture_bytes), pix.now_iso())).lastrowid
        conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, missing) "
            "VALUES (?, 1, ?, 'CLIP_SUB.mp4', '.mp4', ?, 0)", (self.photo_id, self.rel, len(self.fixture_bytes)))
        conn.commit()
        conn.close()

        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        for attr, val in (("THUMB_DIR", self.root / "thumbs"), ("VIDEO_COMPAT_DIR", self.root / "video_compat")):
            p = mock.patch.object(pix, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(photos, "PHOTO_VOICE_ROOT", self.root / "voice")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_media_root",
                              side_effect=lambda cfg, row, fresh=False: self.media_root
                              if (row["name"] if "name" in row.keys() else None) == "SSD" else None)
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [{"name": "SSD", "path": str(self.media_root)}], "db_path": self.db_path,
                      "extensions": set(pix.DEFAULT_EXTENSIONS), "linked_roots": []}

    def _db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        return conn

    def test_replace_clears_subtitle_and_marks_subtitle_reset(self):
        resp = self.client.post(f"/api/photos/{self.photo_id}/trim",
                                json={"start_sec": 1.0, "end_sec": 3.0, "mode": "copy", "target": "replace"},
                                environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data.get("subtitle_reset"))
        p = self._db().execute("SELECT * FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
        self.assertIsNone(p["subtitle"])
        self.assertIsNone(p["subtitle_error"])
        self.assertIsNone(p["subtitle_at"])
        self.assertEqual(p["media_type"], "video")
        # 자막을 비웠으니 음성 인식(photo_stt)이 이 동영상을 다시 인식 대상으로 잡습니다
        todo = photo_stt.todo(self._db(), {"skip_sensitive": False})
        self.assertIn(self.photo_id, [r["id"] for r in todo])

    def test_replace_without_subtitle_reports_not_reset(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE photos SET subtitle = NULL, subtitle_at = NULL WHERE id = ?", (self.photo_id,))
        conn.commit()
        conn.close()
        resp = self.client.post(f"/api/photos/{self.photo_id}/trim",
                                json={"start_sec": 0.5, "end_sec": 2.0, "mode": "copy", "target": "replace"},
                                environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertFalse(resp.get_json().get("subtitle_reset"))
        p = self._db().execute("SELECT subtitle FROM photos WHERE id = ?", (self.photo_id,)).fetchone()
        self.assertIsNone(p["subtitle"])


if __name__ == "__main__":
    unittest.main()
