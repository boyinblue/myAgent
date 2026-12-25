#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎬 매일 오전 8시 'N년 전 오늘' 추억 영상(ffmpeg · 임시 저장 · LLM 불필요) 회귀 테스트

- 후보 조회: 오늘 MM-DD · 작년 이전 · missing=0 · sensitive=0 · hidden=0 · 실제 디스크 파일 존재
  → 민감·숨김·missing·올해·다른 날짜는 절대 들어가지 않습니다.
- 연도별 고르게 최대 15장 샘플링, 오래된 → 최신 정렬.
- ffmpeg 실생성: 1280x720 · 30fps · H.264 · yuv420p · +faststart, 사진 2.5초·동영상 최대 4초,
  연도 배지(한글 폰트 없으면 안전하게 숫자만/생략).
- 단일 임시 파일(.runtime/daily_memory/today.mp4 + meta.json)만 유지·덮어쓰기.
- 08:00(KST) 이후 하루 1회 자동 생성 판정 · 실패 시 5/15/30분 백오프(하루 4회까지).
- 권한: 상태·영상은 로그인 사용자, POST generate 는 관리자 전용(403 admin_required).
- dashboard.html 🎬 N년 전 오늘 카드 · 보정 배지 엔진 표시 · 메인 스크립트 esprima 구문 검사.
- enhance GET 응답의 X-Enhance-Engine · X-Enhance-Mode 헤더 전달.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
import daily_memory as dm  # noqa: E402
import enhance as enhance_api  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

try:
    import pillow_heif  # noqa: F401  (실제 HEIC 인코딩 테스트용 — 없으면 가짜 .HEIC 로 시험)
except Exception:  # pragma: no cover
    pillow_heif = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TODAY = date(2026, 12, 21)
DAY = TODAY.isoformat()
KST = dm.KST
FFMPEG = shutil.which("ffmpeg")
HAS_FFMPEG = FFMPEG is not None


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


_REAL_SYNTH = dm.synthesize_music
_FIXED_NOW = datetime(2026, 12, 21, 8, 0, 5, tzinfo=KST)


def _fixed_now(now=None):
    """테스트용 고정 현재 시각 — 실제 날짜가 바뀌어도 상태 API 가 TODAY(2026-12-21) 기준으로 보이게."""
    if now is None:
        return _FIXED_NOW
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


class _DailyMemoryBase(unittest.TestCase):
    """실제 Flask test client + 실제 photo_index.db(tmp) + 실제 디스크(tmp) 로 시험합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.ssd_dir = self.root / "ssd"
        self.ssd_dir.mkdir()
        self.runtime_dir = self.root / "daily_memory"
        self.runtime_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)

        patchers = [
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(dm, "RUNTIME_DIR", self.runtime_dir),
            mock.patch.object(dm, "MUSIC_DIR", self.root / "music"),
            mock.patch.object(dm, "synthesize_music", side_effect=self._fake_synth),
            mock.patch.object(dm, "stop_watcher"),
            # 실제 오늘 날짜(now=None)에 기대는 상태 API 도 고정 날짜(TODAY) 기준으로 검사합니다
            mock.patch.object(dm, "_now_kst", side_effect=_fixed_now),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self._n = 0
        self.client = dashboard_app.app.test_client()

    @staticmethod
    def _fake_synth(path):
        """실제 합성(약 3초) 대신 1초짜리 무음 WAV — 진짜 합성은 MusicPickTest 에서만 시험합니다."""
        import wave
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(22050)
            out.writeframes(b"\0\0" * 22050)
        return Path(path)

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    # ---- 도우미 ----

    def add_photo(self, taken, *, media_type="image", sensitive=False, hidden=False, missing=0,
                  on_disk=True, file_name=None, duration=None, rotation=0):
        self._n += 1
        sha = hashlib.sha256(f"daily-memory-{self._n}".encode()).hexdigest()
        ext = "MP4" if media_type == "video" else "JPG"
        name = file_name or f"IMG_{self._n:04d}.{ext}"
        rel = f"{str(taken)[:4]}/{str(taken)[5:7]}/{name}"
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, duration, width, height, taken_at, first_indexed_at) "
                "VALUES (?, 100, ?, ?, ?, ?, ?, ?, ?)",
                (sha, "MP4" if media_type == "video" else "JPEG", media_type,
                 duration if media_type == "video" else None,
                 160 if media_type == "image" else 320, 120 if media_type == "image" else 180,
                 str(taken), pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel, name, int(missing)))
            if sensitive or hidden or rotation:
                conn.execute("INSERT INTO photo_flags (sha256, sensitive, hidden, rotation) VALUES (?, ?, ?, ?)",
                             (sha, int(bool(sensitive)), int(bool(hidden)), int(rotation)))
            conn.commit()
            if on_disk:
                path = self.ssd_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                if media_type == "video":
                    self._write_video(path, float(duration or 1.0))
                else:
                    self._write_image(path)
            return {"id": int(pid), "sha256": sha, "rel": rel, "path": self.ssd_dir / rel}
        finally:
            conn.close()

    def _write_image(self, path, size=(160, 120), color=(40, 80, 140)):
        from PIL import Image
        Image.new("RGB", size, color).save(path, "JPEG")

    def _write_video(self, path, duration=1.0):
        if not HAS_FFMPEG:
            path.write_bytes(b"not-a-real-video")
            return
        subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-f", "lavfi",
             "-i", f"testsrc=duration={duration}:size=160x120:rate=10",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
            check=True, timeout=60, capture_output=True)

    def login(self, role=None):
        with self.client.session_transaction() as sess:
            sess.clear()
            if role:
                sess["authenticated"] = True
                sess["user_id"] = 1 if role == "admin" else 2
                sess["username"] = "boss" if role == "admin" else "viewer"
                sess["display_name"] = sess["username"]
                sess["role"] = role
                sess["auth_source"] = "db"
                if role == "admin":
                    sess["admin_authenticated"] = True
                    sess["admin_last_active"] = time.time()

    def call(self, method, path, *, local_mode="1", remote="127.0.0.1", **kw):
        env = {"DASHBOARD_LOCAL_MODE": local_mode}
        with mock.patch.dict(os.environ, env):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": remote}, **kw)

    def write_meta(self, **fields):
        meta = {"date": DAY, "status": "ready", "attempts": 1, "started_at": f"{DAY}T08:00:00+09:00",
                "last_attempt_at": f"{DAY}T08:00:00+09:00"}
        meta.update(fields)
        (self.runtime_dir / dm.META_NAME).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return meta


class CandidateSelectionTest(_DailyMemoryBase):
    def test_excludes_sensitive_hidden_missing_other_day_and_current_year(self):
        keep = [
            self.add_photo("2022-12-21T08:00:00"),
            self.add_photo("2023-12-21T12:00:00"),
            self.add_photo("2024-12-21T09:00:00"),
            self.add_photo("2024-12-21T18:30:00"),
        ]
        excluded = [
            self.add_photo("2024-12-21T10:00:00", sensitive=True),
            self.add_photo("2024-12-21T10:30:00", hidden=True),
            self.add_photo("2024-12-21T11:00:00", missing=1),          # DB missing=1 (파일은 있어도 제외)
            self.add_photo("2024-12-21T11:30:00", on_disk=False),      # 실제 파일 없음
            self.add_photo("2026-12-21T09:00:00"),                     # 올해
            self.add_photo("2024-12-20T09:00:00"),                     # 다른 날짜
        ]
        items = dm.collect_candidates(TODAY)
        self.assertEqual([it["id"] for it in items], [k["id"] for k in keep])
        self.assertEqual([it["year"] for it in items], [2022, 2023, 2024, 2024])
        excluded_ids = {e["id"] for e in excluded}
        self.assertFalse(excluded_ids & {it["id"] for it in items})
        # 파일 경로는 실제 디스크 파일
        for it in items:
            self.assertTrue(Path(it["path"]).is_file())

    def test_year_balanced_sampling_caps_at_15_and_spreads_within_each_year(self):
        from datetime import timedelta
        for i in range(30):   # 2024: 30장 — 08:00 ~ 22:30
            taken = datetime(2024, 12, 21, 8, 0) + timedelta(minutes=30 * i)
            self.add_photo(taken.strftime("%Y-%m-%dT%H:%M:%S"))
        for i in range(12):   # 2023: 12장 — 09:00 ~ 20:00
            taken = datetime(2023, 12, 21, 9, 0) + timedelta(minutes=60 * i)
            self.add_photo(taken.strftime("%Y-%m-%dT%H:%M:%S"))
        self.add_photo("2022-12-21T07:00:00")
        self.add_photo("2022-12-21T20:00:00")

        items = dm.collect_candidates(TODAY)
        self.assertEqual(len(items), dm.MAX_ITEMS)                 # 15장
        counts = {}
        for it in items:
            counts[it["year"]] = counts.get(it["year"], 0) + 1
        self.assertEqual(set(counts), {2022, 2023, 2024})
        self.assertEqual(counts[2022], 2)
        self.assertGreaterEqual(counts[2023], 5)
        self.assertGreaterEqual(counts[2024], 5)
        self.assertLessEqual(abs(counts[2023] - counts[2024]), 2)
        # 오래된 → 최신 정렬
        taken = [it["taken_at"] for it in items]
        self.assertEqual(taken, sorted(taken))
        # 한 해 안에서 하루의 앞·뒤까지 고르게 퍼짐 (2024년 사진은 아침~밤)
        y2024 = [it["taken_at"] for it in items if it["year"] == 2024]
        self.assertLessEqual(y2024[0], "2024-12-21T09:00:00")
        self.assertGreaterEqual(y2024[-1], "2024-12-21T20:00:00")
        # 중복 없음
        self.assertEqual(len({it["id"] for it in items}), len(items))

    def test_collect_candidates_reads_rotation_from_photo_flags(self):
        self.assertIn("COALESCE(fl.rotation, 0) AS rotation", dm.CANDIDATE_SQL)
        upright = self.add_photo("2024-12-21T09:00:00")
        rotated = self.add_photo("2023-12-21T09:00:00", rotation=270)
        by_id = {it["id"]: it for it in dm.collect_candidates(TODAY)}
        self.assertEqual(by_id[upright["id"]]["rotation"], 0)       # photo_flags 없음 → 0
        self.assertEqual(by_id[rotated["id"]]["rotation"], 270)

    def test_spread_helper(self):
        self.assertEqual([x for x in dm._spread(list(range(10)), 4)], [0, 3, 6, 9])
        self.assertEqual(dm._spread([1, 2, 3], 5), [1, 2, 3])
        self.assertEqual(dm._spread(list(range(5)), 1), [2])
        self.assertEqual(dm._spread([], 3), [])

    def test_sample_items_tolerates_none_and_unsorted_input(self):
        items = [
            {"id": 3, "taken_at": "2024-12-21T12:00:00"},
            {"id": 1, "taken_at": "2023-12-21T12:00:00"},
            {"id": 2, "taken_at": "2024-12-21T08:00:00"},
            {"id": 4, "taken_at": None},
        ]
        picked = dm.sample_items(items, limit=15)
        self.assertEqual([it["id"] for it in picked], [1, 2, 3])
        self.assertEqual([it["year"] for it in picked], [2023, 2024, 2024])
        self.assertEqual(dm.sample_items([], limit=15), [])


class ImagePrepareTest(_DailyMemoryBase):
    """이미지 항목을 HEIC·EXIF 방향·DB rotation 이 반영된 임시 JPEG 로 바꿔 ffmpeg 에 넘깁니다."""

    def _image_item(self, photo, **extra):
        item = {"id": photo["id"], "media_type": "image", "path": str(photo["path"]),
                "rotation": 0, "taken_at": "2024-12-21T09:00:00"}
        item.update(extra)
        return item

    def test_prepare_image_items_passes_rotation_and_writes_temp_jpeg(self):
        photo = self.add_photo("2024-12-21T09:00:00", rotation=90)
        video = self.add_photo("2023-12-21T09:00:00", media_type="video", duration=1.0, rotation=270)
        items = [self._image_item(photo, rotation=90),
                 {"id": video["id"], "media_type": "video", "path": str(video["path"]),
                  "rotation": 270, "duration": 1.0}]
        prep_dir = self.root / "prep"
        real_prepare = photo_ai.prepare_image
        with mock.patch.object(dm.photo_ai, "prepare_image", side_effect=real_prepare) as prep:
            prepared = dm.prepare_image_items(items, prep_dir)
        prep.assert_called_once_with(str(photo["path"]), dm.IMAGE_PREPARE_MAX_SIDE, rotation=90)
        self.assertEqual(dm.IMAGE_PREPARE_MAX_SIDE, max(dm.OUTPUT_WIDTH, dm.OUTPUT_HEIGHT) * 2)
        self.assertEqual(len(prepared), 2)
        img, vid = prepared
        temp = Path(img["path"])
        self.assertEqual(temp.parent, prep_dir)
        self.assertTrue(temp.name.endswith(".jpg"))
        self.assertTrue(temp.is_file())
        self.assertEqual(img["source_path"], str(photo["path"]))
        self.assertEqual(img["rotation"], 90)                       # 회전값은 그대로 보존
        self.assertEqual(img["taken_at"], "2024-12-21T09:00:00")
        from PIL import Image
        with Image.open(temp) as im:                              # 160x120 → 시계 방향 90° → 120x160
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.size, (120, 160))
        # 동영상은 원본 경로 그대로 (회전은 ffmpeg 필터에서)
        self.assertEqual(vid["path"], str(video["path"]))
        self.assertEqual(vid["rotation"], 270)
        self.assertEqual(items[0]["path"], str(photo["path"]))      # 원본 item 은 건드리지 않음

    def test_exif_orientation_is_applied_once_and_removed_from_temp_jpeg(self):
        photo = self.add_photo("2024-12-21T09:00:00")
        from PIL import Image
        img = Image.new("RGB", (160, 120), (30, 60, 90))
        exif = img.getexif()
        exif[0x0112] = 6                                          # EXIF Orientation 6 — 시계 방향 90° 돌려야 함
        img.save(photo["path"], "JPEG", exif=exif)
        prepared = dm.prepare_image_items([self._image_item(photo)], self.root / "prep_exif")
        self.assertEqual(len(prepared), 1)
        with Image.open(prepared[0]["path"]) as out:
            self.assertEqual(out.size, (120, 160))
            self.assertIn(out.getexif().get(0x0112), (None, 1))     # 임시 JPEG 에는 EXIF 방향이 없음 (이중 회전 방지)

    def test_heic_image_is_converted_to_jpeg_with_rotation(self):
        photo = self.add_photo("2025-12-21T09:00:00", file_name="IMG_2077.HEIC", rotation=90)
        from PIL import Image
        img = Image.new("RGB", (320, 240), (10, 200, 30))
        if pillow_heif is not None:
            pillow_heif.from_pillow(img).save(photo["path"], quality=80)   # 실제 HEIC 타일 원본
        else:                                                             # pillow_heif 없는 환경: 내용만 JPEG 로
            img.save(photo["path"], "JPEG")
        real_prepare = photo_ai.prepare_image
        with mock.patch.object(dm.photo_ai, "prepare_image", side_effect=real_prepare) as prep:
            prepared = dm.prepare_image_items([self._image_item(photo, rotation=90)], self.root / "heic")
        self.assertEqual(prep.call_count, 1)
        self.assertEqual(prep.call_args.args[0], str(photo["path"]))
        self.assertEqual(prep.call_args.kwargs.get("rotation"), 90)
        self.assertEqual(len(prepared), 1)
        out = Path(prepared[0]["path"])
        self.assertTrue(out.name.endswith(".jpg"))
        self.assertNotEqual(str(out), str(photo["path"]))          # .HEIC 원본을 ffmpeg 에 그대로 넘기지 않음
        with Image.open(out) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.size, (240, 320))                   # 320x240 → 90° 회전 → 세로

    def test_prepare_image_items_skips_failed_image_and_logs(self):
        good = self.add_photo("2024-12-21T09:00:00")
        bad = self.add_photo("2023-12-21T09:00:00")
        real_prepare = photo_ai.prepare_image

        def fake_prepare(src, max_side, rotation=0):
            if src == str(bad["path"]):
                raise OSError("cannot identify image file")
            return real_prepare(src, max_side, rotation=rotation)

        buf = io.StringIO()
        with mock.patch.object(dm.photo_ai, "prepare_image", side_effect=fake_prepare), \
                contextlib.redirect_stdout(buf):
            prepared = dm.prepare_image_items([self._image_item(good), self._image_item(bad)],
                                              self.root / "prep_fail")
        self.assertEqual([it["id"] for it in prepared], [good["id"]])
        self.assertIn(str(bad["id"]), buf.getvalue())
        self.assertIn("이미지 준비 실패", buf.getvalue())

    @unittest.skipUnless(HAS_FFMPEG, "ffmpeg 없음 — 실제 영상 생성 테스트를 건너뜁니다")
    def test_generate_renders_with_prepared_temp_jpeg_and_cleans_up(self):
        photo = self.add_photo("2024-12-21T09:00:00", rotation=270)
        video = self.add_photo("2023-12-21T09:00:00", media_type="video", duration=1.0, rotation=90)
        captured = {}
        real_render = dm._render_video

        def spy(items, out_path, font=None, music=None):
            captured["items"] = [dict(it) for it in items]
            captured["exist_at_render"] = all(Path(it["path"]).is_file() for it in items
                                              if it.get("media_type") == "image")
            return real_render(items, out_path, font=font, music=music)

        with mock.patch.object(dm, "_render_video", side_effect=spy):
            meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, 5, tzinfo=KST))
        self.assertEqual(meta["status"], "ready", meta)
        self.assertTrue(captured["exist_at_render"])
        img_items = [it for it in captured["items"] if it["media_type"] == "image"]
        vid_items = [it for it in captured["items"] if it["media_type"] == "video"]
        self.assertEqual(len(img_items), 1)
        self.assertEqual(len(vid_items), 1)
        temp = Path(img_items[0]["path"])
        self.assertTrue(temp.name.endswith(".jpg"))
        self.assertNotEqual(str(temp), str(photo["path"]))
        self.assertEqual(img_items[0]["source_path"], str(photo["path"]))
        self.assertEqual(img_items[0]["rotation"], 270)
        self.assertFalse(temp.exists())                            # 생성 뒤 임시 JPEG 정리
        self.assertFalse(temp.parent.exists())                     # 임시 폴더째 정리
        self.assertEqual(vid_items[0]["path"], str(video["path"]))   # 동영상은 원본 경로 그대로
        self.assertEqual({it["id"] for it in meta["items"]}, {photo["id"], video["id"]})
        self.assertEqual({p.name for p in self.runtime_dir.iterdir()},
                         {dm.VIDEO_NAME, dm.META_NAME, dm.SYNTH_MUSIC_NAME})

    def test_generate_cleans_temp_folder_when_render_fails(self):
        self.add_photo("2024-12-21T09:00:00")
        seen = {}

        def fake_render(items, out_path, font=None, music=None):
            seen["dir"] = Path(items[0]["path"]).parent
            raise RuntimeError("boom")

        with mock.patch.object(dm, "_render_video", side_effect=fake_render):
            meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, 5, tzinfo=KST))
        self.assertEqual(meta["status"], "failed")
        self.assertFalse(seen["dir"].exists())                    # 실패해도 임시 폴더 정리


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg 없음 — 실제 영상 생성 테스트를 건너뜁니다")
class GenerateFlowTest(_DailyMemoryBase):
    def _ffprobe(self, path):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-show_entries", "stream=codec_name,width,height,pix_fmt,r_frame_rate", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)

    def test_generate_builds_mp4_with_photos_and_video_and_serves_range(self):
        self.add_photo("2024-12-21T09:00:00")
        self.add_photo("2024-12-21T18:00:00")
        self.add_photo("2023-12-21T12:00:00")
        self.add_photo("2022-12-21T10:00:00")
        self.add_photo("2022-12-21T20:00:00", media_type="video", duration=1.5)
        sensitive = self.add_photo("2024-12-21T11:00:00", sensitive=True)
        hidden = self.add_photo("2024-12-21T12:00:00", hidden=True)

        now = datetime(2026, 12, 21, 8, 0, 5, tzinfo=KST)
        meta = dm.generate(now=now, reason="auto")
        self.assertEqual(meta["status"], "ready", meta)
        self.assertEqual(meta["date"], DAY)
        self.assertEqual(meta["item_count"], 5)                     # 민감·숨김 2장 제외
        self.assertEqual(meta["years"], [2024, 2023, 2022])
        self.assertTrue(meta["generated_at"].startswith("2026-12-21T08:00:05"))
        self.assertIsNone(meta["error"])
        ids = {it["id"] for it in meta["items"]}
        self.assertNotIn(sensitive["id"], ids)
        self.assertNotIn(hidden["id"], ids)
        # 사진 4장 × 3.5초 + 동영상 1.5초(전환용 1.6초로 늘림) − 디졸브 4번 × 0.8초 = 12.4초
        self.assertAlmostEqual(meta["duration_sec"], 12.4, delta=0.4)
        self.assertGreater(meta["size_bytes"], 0)
        self.assertEqual(meta["music"], "synth")
        self.assertEqual({p.name for p in self.runtime_dir.iterdir()},
                         {dm.VIDEO_NAME, dm.META_NAME, dm.SYNTH_MUSIC_NAME})

        # 결과 파일: 1280x720 · 30fps · H.264 · yuv420p · +faststart
        info = self._ffprobe(self.runtime_dir / dm.VIDEO_NAME)
        stream = info["streams"][0]
        self.assertEqual(stream["codec_name"], "h264")
        self.assertEqual((stream["width"], stream["height"]), (1280, 720))
        self.assertEqual(stream["pix_fmt"], "yuv420p")
        self.assertEqual(stream["r_frame_rate"], "30/1")
        self.assertAlmostEqual(float(info["format"]["duration"]), 12.4, delta=0.4)
        self.assertEqual([st["codec_name"] for st in info["streams"]], ["h264", "aac"])   # 배경 음악
        raw = (self.runtime_dir / dm.VIDEO_NAME).read_bytes()
        self.assertIn(b"ftyp", raw[:32])                            # faststart(ftyp 앞부분)

        # 상태 API - 로그인 사용자
        self.login("user")
        resp = self.call("get", "/api/daily-memory/status", local_mode="0")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        for key in ("status", "date", "item_count", "years", "duration_sec", "generated_at",
                    "size_bytes", "error"):
            self.assertIn(key, data)
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["item_count"], 5)
        self.assertFalse(data["stale"])

        # 영상 스트리밍 + Range 206 + no-store
        resp = self.call("get", "/api/daily-memory/video", local_mode="0")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "video/mp4")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        resp.close()
        resp = self.call("get", "/api/daily-memory/video", local_mode="0", headers={"Range": "bytes=0-3"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.data, raw[:4])
        resp.close()

    def test_scheduling_ignores_video_longer_than_4_seconds(self):
        self.add_photo("2024-12-21T09:00:00", media_type="video", duration=12.0)
        meta = dm.generate(now=datetime(2026, 12, 21, 8, 10, tzinfo=KST))
        self.assertEqual(meta["status"], "ready", meta)
        self.assertAlmostEqual(meta["duration_sec"], 4.0, delta=0.4)

    def test_regenerate_overwrites_single_temp_file_and_cleans_leftovers(self):
        self.add_photo("2024-12-21T09:00:00")
        self.add_photo("2023-12-21T09:00:00")
        first = dm.generate(now=datetime(2026, 12, 21, 8, 0, 0, tzinfo=KST))
        self.assertEqual(first["status"], "ready", first)
        video = self.runtime_dir / dm.VIDEO_NAME
        first_stat = video.stat()

        # 이전 찌꺼기(임시 파일)를 남겨 둔다
        leftover = self.runtime_dir / "today.99999.1.tmp.mp4"
        leftover.write_bytes(b"leftover")
        # 같은 날 다시 만들면(사진 1장 추가) 파일을 새로 덮어쓰고 찌꺼기는 지운다
        self.add_photo("2022-12-21T07:00:00")
        second = dm.generate(now=datetime(2026, 12, 21, 8, 5, 0, tzinfo=KST))
        self.assertEqual(second["status"], "ready", second)
        self.assertEqual(second["item_count"], 3)
        self.assertEqual(second["attempts"], 2)
        self.assertNotEqual(second["generated_at"], first["generated_at"])
        self.assertFalse(leftover.exists())
        self.assertEqual({p.name for p in self.runtime_dir.iterdir()},
                         {dm.VIDEO_NAME, dm.META_NAME, dm.SYNTH_MUSIC_NAME})
        second_stat = video.stat()
        self.assertNotEqual(first_stat.st_ino, second_stat.st_ino)   # 새 파일로 원자적 교체
        self.assertGreater(second_stat.st_size, 0)

    def test_no_memories_status_without_crash(self):
        meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, tzinfo=KST))
        self.assertEqual(meta["status"], "no_memories")
        self.assertEqual(meta["item_count"], 0)
        self.assertEqual(meta["years"], [])
        self.assertEqual(meta["duration_sec"], 0.0)
        self.assertFalse((self.runtime_dir / dm.VIDEO_NAME).exists())
        self.login("user")
        data = self.call("get", "/api/daily-memory/status", local_mode="0").get_json()
        self.assertEqual(data["status"], "no_memories")
        self.assertEqual(self.call("get", "/api/daily-memory/video", local_mode="0").status_code, 404)

    def test_ffmpeg_missing_records_status_without_crash(self):
        self.add_photo("2024-12-21T09:00:00")
        with mock.patch.object(dm, "ffmpeg_available", return_value=False):
            meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, tzinfo=KST))
        self.assertEqual(meta["status"], "ffmpeg_missing")
        self.assertIn("ffmpeg", meta["error"])
        self.assertFalse((self.runtime_dir / dm.VIDEO_NAME).exists())

    def test_ffmpeg_failure_records_failed_status(self):
        self.add_photo("2024-12-21T09:00:00")
        with mock.patch.object(dm, "_render_video", return_value=(False, 0.0, "boom", False)):
            meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, tzinfo=KST))
        self.assertEqual(meta["status"], "failed")
        self.assertIn("boom", meta["error"])
        self.assertFalse((self.runtime_dir / dm.VIDEO_NAME).exists())

    def test_unreadable_files_fall_back_or_report_no_memories(self):
        self.add_photo("2024-12-21T09:00:00", on_disk=False)
        meta = dm.generate(now=datetime(2026, 12, 21, 8, 0, tzinfo=KST))
        self.assertEqual(meta["status"], "no_memories")


class FfmpegCommandTest(unittest.TestCase):
    """ffmpeg 가 없는 환경에서도 명령 구성·안전한 배지 fallback 을 검증합니다."""

    def _items(self):
        return [
            {"id": 1, "year": 2024, "taken_at": "2024-12-21T09:00:00", "media_type": "image",
             "path": "/tmp/a.jpg", "duration": None},
            {"id": 2, "year": 2023, "taken_at": "2023-12-21T09:00:00", "media_type": "video",
             "path": "/tmp/b.mp4", "duration": 9.0},
        ]

    def test_command_has_required_encoding_options_and_4s_video_trim(self):
        cmd, total = dm.build_ffmpeg_command(self._items(), "/tmp/out.mp4", use_zoom=True, badge=False, font=None)
        joined = " ".join(cmd)
        self.assertIn("scale=1280:720", joined)
        self.assertIn("zoompan", joined)
        self.assertIn("-c:v libx264", joined)
        self.assertIn("-pix_fmt yuv420p", joined)
        self.assertIn("+faststart", joined)
        self.assertIn("-r 30", joined)
        self.assertIn("-t 4.000 -i /tmp/b.mp4", joined)       # 동영상은 앞 4초만
        self.assertAlmostEqual(total, 3.5 + 4.0 - dm.XFADE_SECONDS, places=3)   # 디졸브로 겹친 만큼 짧아짐
        self.assertNotIn("drawtext", joined)                  # 폰트 없으면 배지 생략
        # 음악을 주지 않으면 오디오는 쓰지 않고
        self.assertIn("-an", cmd)

    def test_smooth_zoom_upscales_and_uses_frame_based_zoom(self):
        cmd, _ = dm.build_ffmpeg_command(self._items()[:1], "/tmp/out.mp4", font=None)
        joined = " ".join(cmd)
        self.assertIn("scale=3840:2160", joined)              # 떨림을 줄이려고 3배로 키운 뒤 zoompan
        self.assertIn("z='1+0.0500*on/104'", joined)          # 누적이 아닌 프레임 번호 기반 일정한 속도
        self.assertNotIn("zoom+", joined)

    def test_clips_are_joined_with_dissolve_and_short_video_padded(self):
        items = self._items() + [{"id": 3, "year": 2022, "media_type": "video", "path": "/tmp/c.mp4",
                                  "duration": 0.5}]
        cmd, total = dm.build_ffmpeg_command(items, "/tmp/out.mp4", font=None)
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertEqual(graph.count("xfade=transition=fade"), 2)
        self.assertIn("offset=2.700", graph)                  # 3.5 - 0.8
        self.assertIn("tpad=stop_mode=clone", graph)          # 0.5초 영상은 전환이 겹칠 수 있게 늘림
        self.assertNotIn("concat=", graph)
        self.assertAlmostEqual(total, 3.5 + 4.0 + dm.CLIP_MIN_SECONDS - 2 * dm.XFADE_SECONDS, places=3)

    def test_no_transition_fallback_uses_concat(self):
        cmd, total = dm.build_ffmpeg_command(self._items(), "/tmp/out.mp4", font=None, transition=False)
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("concat=n=2", graph)
        self.assertNotIn("xfade", graph)
        self.assertAlmostEqual(total, 7.5, places=3)

    def test_music_is_looped_trimmed_faded_and_encoded_as_aac(self):
        cmd, total = dm.build_ffmpeg_command(self._items(), "/tmp/out.mp4", font=None, music="/m/song.mp3")
        joined = " ".join(cmd)
        self.assertIn("-stream_loop -1 -i /m/song.mp3", joined)
        self.assertIn("[2:a]atrim=duration=", joined)
        self.assertIn("afade=t=out", joined)
        self.assertIn("-c:a aac", joined)
        self.assertNotIn("-an", cmd)

    def test_badge_uses_korean_text_or_year_only_fallback(self):
        cmd, _ = dm.build_ffmpeg_command(self._items()[:1], "/tmp/out.mp4", font=("/fonts/x.ttf", True))
        joined = " ".join(cmd)
        self.assertIn("drawtext", joined)
        self.assertIn("text='2024년 오늘'", joined)
        self.assertIn("expansion=none", joined)

        cmd, _ = dm.build_ffmpeg_command(self._items()[:1], "/tmp/out.mp4", font=("/fonts/x.ttf", False))
        joined = " ".join(cmd)
        self.assertIn("drawtext", joined)
        self.assertIn("text='2024'", joined)
        self.assertNotIn("년", joined)

        cmd, _ = dm.build_ffmpeg_command(self._items()[:1], "/tmp/out.mp4", font=None)
        self.assertNotIn("drawtext", " ".join(cmd))

    def test_video_rotation_applies_transpose_or_flip_before_scale(self):
        base = {"id": 2, "year": 2023, "taken_at": "2023-12-21T09:00:00", "media_type": "video",
                "path": "/tmp/b.mp4", "duration": 9.0}
        for rotation, expected in ((90, "transpose=1"), (180, "hflip,vflip"), (270, "transpose=2")):
            with self.subTest(rotation=rotation):
                cmd, _ = dm.build_ffmpeg_command([dict(base, rotation=rotation)], "/tmp/out.mp4", font=None)
                graph = cmd[cmd.index("-filter_complex") + 1]
                self.assertIn(f"[0:v]{expected},scale=1280:720", graph)
        for rotation in (0, 45, 360, None):
            with self.subTest(rotation=rotation):
                cmd, _ = dm.build_ffmpeg_command([dict(base, rotation=rotation)], "/tmp/out.mp4", font=None)
                graph = cmd[cmd.index("-filter_complex") + 1]
                self.assertNotIn("transpose=", graph)
                self.assertNotIn("hflip", graph)
                self.assertNotIn("vflip", graph)

    def test_video_rotation_filter_helper(self):
        self.assertEqual(dm.video_rotation_filter({"rotation": 90}), "transpose=1")
        self.assertEqual(dm.video_rotation_filter({"rotation": 180}), "hflip,vflip")
        self.assertEqual(dm.video_rotation_filter({"rotation": 270}), "transpose=2")
        for value in (0, 360, 45, None, "", "bad"):
            with self.subTest(value=value):
                self.assertEqual(dm.video_rotation_filter({"rotation": value}), "")

    def test_image_rotation_is_not_applied_again_in_ffmpeg(self):
        # 이미지는 prepare_image 가 회전을 반영하므로 ffmpeg 필터에서 또 돌리지 않습니다
        item = {"id": 1, "year": 2024, "taken_at": "2024-12-21T09:00:00", "media_type": "image",
                "path": "/tmp/a.jpg", "rotation": 90}
        cmd, _ = dm.build_ffmpeg_command([item], "/tmp/out.mp4", font=None)
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertNotIn("transpose", graph)
        self.assertNotIn("hflip", graph)

    def test_no_zoom_uses_looped_still(self):
        cmd, _ = dm.build_ffmpeg_command(self._items()[:1], "/tmp/out.mp4", use_zoom=False, font=None)
        joined = " ".join(cmd)
        self.assertIn("-loop 1", joined)
        self.assertNotIn("zoompan", joined)

    def test_video_clip_seconds(self):
        self.assertEqual(dm.video_clip_seconds({"duration": 12}), 4.0)
        self.assertEqual(dm.video_clip_seconds({"duration": 1.5}), 1.5)
        self.assertEqual(dm.video_clip_seconds({"duration": None}), 4.0)
        self.assertEqual(dm.video_clip_seconds({"duration": 0}), 4.0)
        self.assertEqual(dm.video_clip_seconds({"duration": 0.05}), dm.VIDEO_MIN_SECONDS)


class MusicPickTest(_DailyMemoryBase):
    def test_rotates_music_folder_by_date(self):
        folder = self.root / "music"
        folder.mkdir()
        for name in ("a.mp3", "b.m4a", "notes.txt", ".hidden.mp3"):
            (folder / name).write_bytes(b"x")
        first, name1 = dm.pick_music(date(2026, 12, 21))
        second, name2 = dm.pick_music(date(2026, 12, 22))
        self.assertEqual({name1, name2}, {"a.mp3", "b.m4a"})
        self.assertEqual(first.parent, folder)

    def test_falls_back_to_cached_synth_and_can_be_disabled(self):
        path, name = dm.pick_music(date(2026, 12, 21))
        self.assertEqual(name, "synth")
        self.assertEqual(path, self.runtime_dir / dm.SYNTH_MUSIC_NAME)
        dm._prune_runtime_dir()
        self.assertTrue(path.exists())                         # 정리할 때 합성 음악 캐시는 남김
        with mock.patch.dict(os.environ, {"DASHBOARD_DAILY_MEMORY_MUSIC": "0"}):
            self.assertEqual(dm.pick_music(date(2026, 12, 21)), (None, None))

    def test_real_synth_writes_loop_of_eight_bars(self):
        import wave
        out = self.root / "bgm.wav"
        _REAL_SYNTH(out)
        with wave.open(str(out)) as wav:
            seconds = wav.getnframes() / wav.getframerate()
        self.assertAlmostEqual(seconds, 8 * 4 * 60 / 72, delta=0.05)


class SchedulingTest(_DailyMemoryBase):
    def _at(self, hour, minute=0, second=0):
        return datetime(2026, 12, 21, hour, minute, second, tzinfo=KST)

    def test_due_only_after_8am_kst(self):
        self.assertFalse(dm.is_due(self._at(7, 59, 59)))
        self.assertTrue(dm.is_due(self._at(8, 0, 0)))
        self.assertTrue(dm.is_due(datetime(2026, 12, 21, 8, 0)))   # naive → KST 로 해석

    def test_done_once_per_day_and_new_day_due_again(self):
        (self.runtime_dir / dm.VIDEO_NAME).write_bytes(b"x")
        self.write_meta(status="ready")
        self.assertFalse(dm.is_due(self._at(12, 0)))

        (self.runtime_dir / dm.VIDEO_NAME).unlink()                 # 영상 파일이 사라지면 다시
        self.assertTrue(dm.is_due(self._at(12, 0)))

        self.write_meta(status="no_memories")
        self.assertFalse(dm.is_due(self._at(12, 0)))
        self.write_meta(status="ffmpeg_missing")
        self.assertFalse(dm.is_due(self._at(12, 0)))

        self.write_meta(status="ready", date="2026-12-20")          # 어제 영상 → 오늘 새로
        self.assertTrue(dm.is_due(self._at(8, 1)))

    def test_failed_retry_backoff_5_15_30_minutes_and_max_4_attempts(self):
        self.write_meta(status="failed", attempts=1, last_attempt_at=f"{DAY}T08:00:00+09:00")
        self.assertFalse(dm.is_due(self._at(8, 4)))
        self.assertTrue(dm.is_due(self._at(8, 5)))

        self.write_meta(status="failed", attempts=2, last_attempt_at=f"{DAY}T08:05:00+09:00")
        self.assertFalse(dm.is_due(self._at(8, 19)))
        self.assertTrue(dm.is_due(self._at(8, 20)))

        self.write_meta(status="failed", attempts=3, last_attempt_at=f"{DAY}T08:20:00+09:00")
        self.assertFalse(dm.is_due(self._at(8, 49)))
        self.assertTrue(dm.is_due(self._at(8, 50)))

        self.write_meta(status="failed", attempts=4, last_attempt_at=f"{DAY}T08:50:00+09:00")
        self.assertFalse(dm.is_due(self._at(23, 0)))                # 하루 4회 시도 후 멈춤

    def test_stale_generating_is_retried_but_fresh_one_waits(self):
        self.write_meta(status="generating", started_at=f"{DAY}T08:00:00+09:00")
        self.assertFalse(dm.is_due(self._at(8, 5)))                 # 아직 진행 중일 수 있음
        self.assertTrue(dm.is_due(self._at(8, 15)))                 # 10분 지나면 중단으로 보고 다시

    def test_watcher_tick_starts_generation_only_when_due(self):
        with mock.patch.object(dm, "start_generation", return_value={"started": True, "status": "generating"}) as sg:
            early = dm.run_watcher_tick(self._at(7, 30))
            self.assertFalse(early["started"])
            sg.assert_not_called()
            due = dm.run_watcher_tick(self._at(8, 0))
            self.assertTrue(due["started"])
            sg.assert_called_once()
            self.assertEqual(sg.call_args.kwargs.get("reason"), "auto")

    def test_watcher_opt_out_and_thread_singleton(self):
        testing_app = mock.Mock(config={"TESTING": True})
        self.assertFalse(dm.watcher_enabled(testing_app))
        self.assertIsNone(dm.start_watcher(testing_app))
        with mock.patch.dict(os.environ, {"DASHBOARD_DAILY_MEMORY_WATCHER": "0"}):
            self.assertFalse(dm.watcher_enabled(mock.Mock(config={})))
            self.assertIsNone(dm.start_watcher(mock.Mock(config={})))

        fake_app = mock.Mock(config={})
        env = {"DASHBOARD_DAILY_MEMORY_WATCHER": "1", "DASHBOARD_DAILY_MEMORY_INITIAL_DELAY": "3600",
               "DASHBOARD_DAILY_MEMORY_WATCHER_SECONDS": "3600"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(dm, "_running_under_test_runner", return_value=False):
            try:
                thread = dm.start_watcher(fake_app)
                self.assertIsNotNone(thread)
                self.assertEqual(thread.name, "daily_memory_watcher")
                self.assertTrue(thread.is_alive())
                self.assertIs(dm.start_watcher(fake_app), thread)   # 하나만
            finally:
                self.assertTrue(dm.stop_watcher(timeout=3.0))


class ApiAuthTest(_DailyMemoryBase):
    def test_status_and_video_require_login(self):
        # 로그인하지 않으면 집 LAN(로컬 모드)이든 밖이든 로그인 관문에서 401
        for local_mode, remote in (("0", "203.0.113.10"), ("1", "127.0.0.1")):
            for path in ("/api/daily-memory/status", "/api/daily-memory/video"):
                with self.subTest(path=path, local_mode=local_mode):
                    resp = self.call("get", path, local_mode=local_mode, remote=remote)
                    self.assertEqual(resp.status_code, 401)
                    self.assertEqual(resp.get_json().get("code"), "login_required")

    def test_logged_in_user_can_read_status_but_cannot_generate(self):
        self.login("user")
        resp = self.call("get", "/api/daily-memory/status", local_mode="0")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn(data["status"], ("no_memories", "ready", "generating", "failed", "ffmpeg_missing"))
        self.assertIn("date", data)
        self.assertEqual(data["today"], DAY)

        # 영상이 없으면 404 JSON
        resp = self.call("get", "/api/daily-memory/video", local_mode="0")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "not_ready")

        # 비관리자 POST generate → 403 admin_required (test_admin_lock.py 와 같은 규칙)
        resp = self.call("post", "/api/daily-memory/generate", local_mode="0", json={})
        self.assertEqual(resp.status_code, 403)
        body = resp.get_json()
        self.assertEqual(body.get("code"), "admin_required")
        self.assertEqual(body.get("error"), ADMIN_ERROR)

    def test_non_admin_in_local_mode_is_still_forbidden_from_generate(self):
        # 로컬 모드에서 일반 사용자로 로그인했어도 관리자가 아니면 403 admin_required
        self.login("user")
        resp = self.call("post", "/api/daily-memory/generate", local_mode="1", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

    def test_admin_generate_returns_202_generating_and_blocks_duplicates(self):
        gate = threading.Event()
        finished = threading.Event()

        def slow_generate(now=None, reason="manual"):
            gate.wait(5)
            finished.set()
            return {"status": "ready"}

        self.login("admin")
        with mock.patch.object(dm, "_generate_locked", side_effect=slow_generate):
            resp = self.call("post", "/api/daily-memory/generate", local_mode="0", json={})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:200])
            data = resp.get_json()
            self.assertTrue(data["started"])
            self.assertEqual(data["status"], "generating")

            # 도는 동안 상태는 generating, 두 번째 요청은 started=False
            self.assertEqual(self.call("get", "/api/daily-memory/status", local_mode="0").get_json()["status"],
                             "generating")
            resp2 = self.call("post", "/api/daily-memory/generate", local_mode="0", json={})
            self.assertEqual(resp2.status_code, 200)
            self.assertFalse(resp2.get_json()["started"])
            gate.set()
            self.assertTrue(finished.wait(5))
            deadline = time.time() + 5
            while dm._state.get("generating") and time.time() < deadline:
                time.sleep(0.02)
            self.assertFalse(dm._state.get("generating"))


class SendVideoApiTest(_DailyMemoryBase):
    """🎬 N년 전 오늘 추억 영상 보내기 — ⬇️ 다운로드 · ✈️ 텔레그램 API."""

    def write_video(self, data=b"fake-mp4-video"):
        (self.runtime_dir / dm.VIDEO_NAME).write_bytes(data)
        self.write_meta(date=DAY, status="ready", item_count=8, years=[2024, 2023],
                        duration_sec=21.5, generated_at=f"{DAY}T08:00:00+09:00")
        return data

    def test_download_requires_login_and_ready_video(self):
        # 비로그인 → 401 login_required
        resp = self.call("get", "/api/daily-memory/download", local_mode="0")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")
        self.login("user")
        # 영상이 없을 때
        resp = self.call("get", "/api/daily-memory/download", local_mode="0")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "not_ready")
        # 영상이 준비되면 첨부 파일로 내려줍니다
        data = self.write_video()
        resp = self.call("get", "/api/daily-memory/download", local_mode="0")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "video/mp4")
        self.assertEqual(resp.data, data)
        ctype = resp.headers.get("Content-Disposition", "")
        self.assertIn("attachment", ctype)
        self.assertIn("N%EB%85%84%EC%A0%84%EC%98%A4%EB%8A%98_" + DAY + ".mp4", ctype)   # UTF-8 인코딩된 N년전오늘_<날짜>.mp4
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
        # 다운로드 버튼이 먼저 보내는 HEAD 도 200
        self.assertEqual(self.call("head", "/api/daily-memory/download", local_mode="0").status_code, 200)

    def test_download_refuses_stale_or_not_ready(self):
        self.login("user")
        self.write_video()
        self.write_meta(date="2026-12-20", status="ready", item_count=3, years=[2024])
        resp = self.call("get", "/api/daily-memory/download", local_mode="0")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "not_ready")
        (self.runtime_dir / dm.VIDEO_NAME).unlink()
        self.write_meta(date=DAY, status="ready")
        self.assertEqual(self.call("get", "/api/daily-memory/download", local_mode="0").status_code, 404)

    def test_telegram_requires_admin_and_ready_video(self):
        self.login("user")
        self.write_video()
        resp = self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": [1]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.login("admin")
        (self.runtime_dir / dm.VIDEO_NAME).unlink()
        resp = self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": [1]})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "not_ready")

    def test_telegram_sends_today_video_to_recipients(self):
        import photo_share
        self.login("admin")
        self.write_video(data=b"video-bytes")
        fake = {"sent": [{"chat_id": 123, "name": "나", "count": 1}], "skipped": [], "failed": []}
        with mock.patch.object(photo_share, "send_video_file", return_value=fake) as send:
            resp = self.call("post", "/api/daily-memory/telegram", local_mode="0",
                             json={"to": [123], "caption": "오늘의 추억"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json(), fake)
        args, kwargs = send.call_args
        # (db, path, chat_ids, caption, name=...) — 경로·받는 사람·이름 확인
        self.assertEqual(str(args[1].name), dm.VIDEO_NAME)
        self.assertEqual(args[2], [123])
        self.assertEqual(args[3], "오늘의 추억")
        self.assertEqual(kwargs.get("name"), f"N년전오늘_{DAY}.mp4")

    def test_telegram_validation_and_send_failure(self):
        import photo_share
        self.login("admin")
        self.write_video()
        # 받는 사람이 비었거나 숫자가 아니면 400
        self.assertEqual(self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": []}).status_code, 400)
        self.assertEqual(self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": ["x"]}).status_code, 400)
        # 텔레그램 오류(ShareError)는 400 + 사유
        with mock.patch.object(photo_share, "send_video_file", side_effect=photo_share.ShareError("받는 사람을 고르세요")):
            resp = self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": [123]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json().get("error"), "받는 사람을 고르세요")
        # 보낸 곳이 없으면 502
        fake = {"sent": [], "skipped": [], "failed": [{"chat_id": 123, "name": "나", "error": "차단됨"}]}
        with mock.patch.object(photo_share, "send_video_file", return_value=fake):
            resp = self.call("post", "/api/daily-memory/telegram", local_mode="0", json={"to": [123]})
        self.assertEqual(resp.status_code, 502)

    def test_photo_share_send_video_file_uses_chunk_sender(self):
        # tools/photo_share.send_video_file: 받는 사람 검사 · 50MB 한도 · _send_chunk 호출
        import photo_share
        self.login("admin")
        conn = pix.connect(self.db_path)
        try:
            photo_share.ensure_tables(conn)
            conn.execute("INSERT INTO photo_share_recipients (chat_id, name, added_at) VALUES (77, '가족방', '2026-12-21T08:00:00')")
            conn.commit()
            path = self.runtime_dir / dm.VIDEO_NAME
            path.write_bytes(b"video-bytes")
            with mock.patch.object(photo_share, "_env", return_value=("tok", 1)), \
                    mock.patch.object(photo_share, "_send_chunk") as chunk:
                res = photo_share.send_video_file(conn, path, [77], "캡션", name="N년전오늘_2026-12-21.mp4")
                self.assertEqual([(s["chat_id"], s["name"], s["count"]) for s in res["sent"]], [(77, "가족방", 1)])
                self.assertEqual(res["failed"], [])
                args = chunk.call_args[0]
                self.assertEqual(args[0], "tok")
                self.assertEqual(args[1], 77)
                self.assertEqual(args[3], "캡션")
                item = args[2][0]
                self.assertEqual(item["kind"], "video")
                self.assertEqual(item["name"], "N년전오늘_2026-12-21.mp4")
                # 등록되지 않은 받는 사람은 거부
                with self.assertRaises(photo_share.ShareError):
                    photo_share.send_video_file(conn, path, [999], "")
                # 50MB 초과 파일은 보내지 않습니다
                big = self.root / "big.mp4"
                with open(big, "wb") as fh:
                    fh.truncate(photo_share.BOT_UPLOAD_LIMIT + 1)
                with self.assertRaises(photo_share.ShareError):
                    photo_share.send_video_file(conn, big, [77], "")
                # 전송 실패는 failed 로 남습니다
                chunk.side_effect = photo_share.ShareError("차단됨")
                res = photo_share.send_video_file(conn, path, [77], "")
                self.assertEqual(res["sent"], [])
                self.assertEqual(res["failed"][0]["error"], "차단됨")
        finally:
            conn.close()


class EnhanceHeaderTest(_DailyMemoryBase):
    def setUp(self):
        super().setUp()
        self.cache_dir = self.root / "enhanced_cache"
        self.cache_dir.mkdir()
        p = mock.patch.object(enhance_api, "CACHE_DIR", self.cache_dir)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(enhance_api, "DEFAULT_STRENGTH", 0.85)
        p.start()
        self.addCleanup(p.stop)

    def test_enhanced_response_exposes_engine_mode_and_delta_headers(self):
        photo = self.add_photo("2024-12-21T09:00:00")
        cache = enhance_api.cache_path_for(photo["sha256"], 0, "auto", 0.85)
        cache.write_bytes(b"\xff\xd8\xff\xe0CACHED")
        enhance_api.meta_path_for(cache).write_text(
            json.dumps({"engine": "opencv", "mode": "auto", "strength": 0.85,
                        "luma_delta": 8.0, "contrast_delta": 10.8, "width": 40, "height": 30}),
            encoding="utf-8")
        self.login("user")
        resp = self.call("get", f"/api/photos/{photo['id']}/enhanced?mode=auto&strength=0.85", local_mode="0")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Enhance-Engine"), "opencv")
        self.assertEqual(resp.headers.get("X-Enhance-Mode"), "auto")
        self.assertEqual(resp.headers.get("X-Enhance-Strength"), "0.85")
        self.assertEqual(resp.headers.get("X-Enhance-Luma-Delta"), "+8.0")
        self.assertEqual(resp.headers.get("X-Enhance-Contrast-Delta"), "+10.8%")
        self.assertEqual(resp.headers.get("X-Enhance-Cached"), "1")
        resp.close()

    def test_post_enhance_forwards_new_llm_headers_into_meta_and_response(self):
        class _FakeResp:
            status_code = 200
            content = b"\xff\xd8\xff\xe0ENHANCED"
            text = ""
            headers = {
                "Content-Type": "image/jpeg",
                "X-Enhance-Engine": "pillow",
                "X-Enhance-Mode": "auto",
                "X-Enhance-Elapsed-Ms": "14.2",
                "X-Enhance-Width": "40",
                "X-Enhance-Height": "30",
                "X-Enhance-Strength": "0.85",
                "X-Enhance-Luma-Delta": "+8.0",
                "X-Enhance-Contrast-Delta": "+10.8%",
            }

        photo = self.add_photo("2024-12-21T09:00:00")
        self.login("admin")
        with mock.patch.object(enhance_api.photo_ai, "load_ai_config",
                               return_value={"base_url": "http://llm.test:8770/v1", "token": "tok-123"}), \
                mock.patch("requests.post", return_value=_FakeResp()), \
                mock.patch.object(enhance_api.llm_health, "record_success"):
            resp = self.call("post", f"/api/photos/{photo['id']}/enhance", local_mode="0", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["engine"], "pillow")
        self.assertAlmostEqual(data["strength"], 0.85)
        self.assertEqual(data["luma_delta"], 8.0)
        self.assertEqual(data["contrast_delta"], 10.8)
        self.assertEqual(resp.headers.get("X-Enhance-Engine"), "pillow")
        self.assertEqual(resp.headers.get("X-Enhance-Luma-Delta"), "+8.0")
        self.assertEqual(resp.headers.get("X-Enhance-Contrast-Delta"), "+10.8%")
        self.assertEqual(resp.headers.get("X-Enhance-Strength"), "0.85")
        cache = enhance_api.cache_path_for(photo["sha256"], 0, "auto", 0.85)
        meta = json.loads(enhance_api.meta_path_for(cache).read_text(encoding="utf-8"))
        self.assertEqual(meta["engine"], "pillow")
        self.assertEqual(meta["luma_delta"], 8.0)
        self.assertEqual(meta["contrast_delta"], 10.8)
        self.assertAlmostEqual(meta["strength"], 0.85)


class DailyMemoryTemplateTest(unittest.TestCase):
    def test_dashboard_has_daily_memory_card_with_video_and_admin_button(self):
        start = TEMPLATE.index('id="tab-dashboard"')
        end = TEMPLATE.index('id="tab-contents"')
        dash = TEMPLATE[start:end]
        for needle in ('id="dailyMemoryCard"', "🎬 N년 전 오늘", 'id="dailyMemoryBody"',
                       'id="dailyMemoryBadge"', 'id="dailyMemoryRegenBtn"', "regenerateDailyMemory()",
                       "class=\"daily-memory-regenerate\"", 'aria-label="다시 만들기"', 'title="다시 만들기"'):
            self.assertIn(needle, dash, needle)
        # 다시 만들기는 아이콘 하나만 (글자 "다시 만들기" 를 버튼 안에 두지 않음)
        regen_tag = re.search(r'<button[^>]*id="dailyMemoryRegenBtn"[^>]*>(.*?)</button>', dash, re.S)
        self.assertIsNotNone(regen_tag)
        self.assertEqual(regen_tag.group(1).strip(), "🔄")
        self.assertNotIn("다시 만들기", regen_tag.group(1))
        # 관리자 버튼은 처음엔 hidden (관리자 확인 뒤 JS 가 켬)
        self.assertRegex(dash, r'id="dailyMemoryRegenBtn"[^>]*hidden')

        body = _fn("renderDailyMemory")
        for needle in ('controls playsinline preload="metadata"', "/api/daily-memory/video",
                       "년 오늘", "장", "만들고 있어요", "오늘 날짜의 과거 사진·동영상이 없어요",
                       "ffmpeg가 설치되어 있지 않아", "어제 만든 영상이에요",
                       "dailyMemoryActionButtons()"):
            self.assertIn(needle, body, needle)
        self.assertIn("btn.textContent = status === 'generating' ? '⏳' : '🔄';", body)
        actions = _fn("dailyMemoryActionButtons")
        for needle in ("downloadDailyMemory(this)", "⬇️ 다운로드", "exportDailyMemory(this)", "📤 내보내기",
                       "photoShareFilesSupported()", "openDailyMemoryShare()", "dailyMemoryShareBtn",
                       "✈️ 텔레그램", 'aria-label="텔레그램으로 보내기"'):
            self.assertIn(needle, actions, needle)
        for fn_name, needles in (
            ("downloadDailyMemory", ("/api/daily-memory/download", "method: 'HEAD'", "Content-Disposition")),
            ("exportDailyMemory", ("/api/daily-memory/download", "navigator.canShare", "navigator.share",
                                   "AbortError", "photoShareFilesSupported()")),
            ("openDailyMemoryShare", ("ensurePhotoAdmin", "shareMode = 'daily-memory'", "loadShareRecipients()")),
        ):
            fn = _fn(fn_name)
            for needle in needles:
                self.assertIn(needle, fn, f"{fn_name}: {needle}")
        send = _fn("sendPhotoShare")
        self.assertIn("photoState.shareMode === 'daily-memory'", send)
        self.assertIn("/api/daily-memory/telegram", send)
        self.assertIn("loadDailyMemory()", _fn("initHome"))
        self.assertIn("syncDailyMemoryAdminBtn()", _fn("refreshPhotoAdmin"))

        load = _fn("loadDailyMemory")
        self.assertIn("/api/daily-memory/status", load)
        self.assertIn("cache: 'no-store'", load)
        regen = _fn("regenerateDailyMemory")
        self.assertIn("/api/daily-memory/generate", regen)
        self.assertIn("ensurePhotoAdmin", regen)
        self.assertIn("method: 'POST'", regen)

    def test_enhance_badge_shows_engine_and_delta_from_header_or_json(self):
        html_fn = _fn("photoEnhanceHtml")
        for needle in ("st.engine", "st.luma_delta", "st.contrast_delta", "밝기 ", "대비 ", "${engine}"):
            self.assertIn(needle, html_fn, needle)
        req = _fn("requestPhotoEnhance")
        for needle in ("X-Enhance-Engine", "X-Enhance-Luma-Delta", "X-Enhance-Contrast-Delta",
                       "data.engine", "st.engine = engine", "st.luma_delta = lumaDelta",
                       "st.contrast_delta = contrastDelta"):
            self.assertIn(needle, req, needle)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_enhance_badge_with_engine_and_delta_in_quickjs(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoState = { admin: true, enhance: null, enhanceMode: 'auto' };")
        ctx.eval(_fn("enhanceStateFor"))
        ctx.eval(_fn("photoEnhanceHtml"))
        ctx.eval("photoState.enhance = {id: 7, mode: 'auto', showing: true, url: 'u', status: '보정 완료', "
                 "busy: false, error: false, engine: 'opencv', luma_delta: 8.0, contrast_delta: 10.8};")
        html = ctx.eval("photoEnhanceHtml({id: 7, media_type: 'image'})")
        self.assertIn("id=\"photoEnhanceBadge\">✨ 보정 모드 · 자동 · opencv · 밝기 +8.0 · 대비 +10.8%</span>", html)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_render_daily_memory_states_in_quickjs(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var window = { dashboardAdminAuthenticated: true };
          var elements = {
            dailyMemoryBody: { innerHTML: '' },
            dailyMemoryBadge: { textContent: '' },
            dailyMemoryRegenBtn: { hidden: false, disabled: false, textContent: '', title: '',
              setAttribute: function (k, v) { this[k] = v; } },
            dailyMemoryShareBtn: { hidden: true },
          };
          var document = { getElementById: function (id) { return elements[id] || null; } };
          var dailyMemoryState = { date: null, token: 0, timer: null };
          var DAILY_MEMORY_POLL_MS = 3000;
          function escapeHtml(s) { return String(s == null ? '' : s); }
          function clearTimeout() {}
          function scheduleDailyMemoryPoll() {}
          function formatDailyMemoryTime(iso) { return '12월 21일 08:00 생성'; }
          function photoShareFilesSupported() { return __shareFiles; }
          var __shareFiles = true;
          function syncDailyMemoryAdminBtn() {}
        """)
        ctx.eval(_fn("dailyMemoryActionButtons"))
        ctx.eval(_fn("renderDailyMemory"))
        ctx.eval("renderDailyMemory({status: 'ready', stale: false, years: [2024, 2023], item_count: 8, "
                 "duration_sec: 21.5, generated_at: '2026-12-21T08:00:00+09:00'})")
        html = ctx.eval("elements.dailyMemoryBody.innerHTML")
        self.assertIn("<video", html)
        self.assertIn("controls playsinline preload=\"metadata\"", html)
        self.assertIn("/api/daily-memory/video", html)
        self.assertIn("id=\"dailyMemoryDownload\"", html)
        self.assertIn("id=\"dailyMemoryExport\"", html)       # 공유 시트 지원 기기에서만
        self.assertIn("id=\"dailyMemoryShareBtn\"", html)
        self.assertEqual(ctx.eval("elements.dailyMemoryRegenBtn.textContent"), "🔄")
        self.assertEqual(ctx.eval("elements.dailyMemoryRegenBtn.title"), "다시 만들기")
        self.assertEqual(ctx.eval("elements.dailyMemoryBadge.textContent"), "2024 · 2023년 오늘 · 8장")
        self.assertFalse(ctx.eval("elements.dailyMemoryRegenBtn.hidden"))
        # 공유 시트 미지원 기기에서는 📤 내보내기 버튼이 빠집니다
        ctx.eval("__shareFiles = false; renderDailyMemory({status: 'ready', stale: false, years: [2024], item_count: 1, duration_sec: 2.5})")
        self.assertNotIn("dailyMemoryExport", ctx.eval("elements.dailyMemoryBody.innerHTML"))
        self.assertIn("dailyMemoryDownload", ctx.eval("elements.dailyMemoryBody.innerHTML"))
        ctx.eval("__shareFiles = true;")

        ctx.eval("renderDailyMemory({status: 'generating'})")
        self.assertIn("만들고 있어요", ctx.eval("elements.dailyMemoryBody.innerHTML"))
        self.assertTrue(ctx.eval("elements.dailyMemoryRegenBtn.disabled"))
        self.assertEqual(ctx.eval("elements.dailyMemoryRegenBtn.textContent"), "⏳")
        self.assertEqual(ctx.eval("elements.dailyMemoryRegenBtn.title"), "만드는 중…")

        ctx.eval("renderDailyMemory({status: 'no_memories', generated_at: '2026-12-21T08:00:00+09:00'})")
        self.assertIn("오늘 날짜의 과거 사진·동영상이 없어요", ctx.eval("elements.dailyMemoryBody.innerHTML"))

        ctx.eval("window.dashboardAdminAuthenticated = false;")
        ctx.eval("renderDailyMemory({status: 'ready', stale: false, years: [2024], item_count: 1, duration_sec: 2.5})")
        self.assertTrue(ctx.eval("elements.dailyMemoryRegenBtn.hidden"))

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
