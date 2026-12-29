#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""포터(Porter) 자리 이동 · 직전 사진 말풍선 · Pixel/Scribe 실제 전달 연동 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402

TOKEN = "p" * 32


def jpeg_bytes(color=(220, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="JPEG")
    return buf.getvalue()


def video_bytes(dest_dir: Path) -> bytes:
    """작은 mp4 (1초). ffmpeg 가 없으면 ffprobe 도 없을 때 쓰는 더미 바이트."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
    out = dest_dir / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1",
         "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-shortest",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)],
        check=True, timeout=120)
    return out.read_bytes()


def reset_office_state():
    """테스트 사이에 office 모듈의 전달 기록·캐시를 초기화합니다."""
    office._handoffs.clear()
    office._handoff_seq = 0
    office._cache["data"] = None
    office._cache["at"] = 0.0
    office._seen_busy.clear()
    office._called.clear()
    with phone_upload._activity_lock:
        phone_upload._activity["in_flight"] = 0
        phone_upload._activity["last_activity"] = 0.0


class PorterSeatTest(unittest.TestCase):
    def test_pixel_porter_scribe_side_by_side(self):
        keys = [row[0] for row in office.STAFF]
        self.assertEqual(len(keys), len(set(keys)))
        i = keys.index("pixel")
        self.assertEqual(keys[i:i + 3], ["pixel", "porter", "scribe"], "포터는 픽셀과 스크리베 사이에 앉아야 합니다")

        # office.js 의 자리 배치(COLUMNS 4칸씩 한 줄)와 맞는지: 셋이 같은 줄에 나란히
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        columns = re.search(r"const COLUMNS = \[([^\]]+)\]", js).group(1).split(",")
        rows = re.search(r"const ROWS = \[([^\]]+)\]", js).group(1).split(",")
        per_row = len(columns)
        self.assertEqual(per_row, 5)   # 9번째 직원 Face 를 넣어 5칸씩 한 줄로 바뀌었습니다
        self.assertLessEqual(len(office.STAFF), per_row * len(rows))
        self.assertEqual({idx // per_row for idx in (i, i + 1, i + 2)}, {i // per_row})

        # office.js 에 모습(LOOKS)도 모두 있는지
        for key in keys:
            self.assertRegex(js, rf"\b{re.escape(key)}:\s*\{{ shirt:")


class PorterPhotoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = pix.connect(Path(self.tmp.name) / "photo_index.db")
        self.addCleanup(self.conn.close)
        self.conn.executescript(phone_upload.SCHEMA)
        self.conn.commit()

    def add_photo(self, sha, media_type="image"):
        cur = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, first_indexed_at) VALUES (?, 10, 'JPEG', ?, ?)",
            (sha, media_type, pix.now_iso()))
        self.conn.commit()
        return cur.lastrowid

    def add_upload(self, asset_id, sha, uploaded_at, rel_path="x.jpg"):
        self.conn.execute(
            """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
               VALUES ('dev', ?, ?, ?, 'x.jpg', 10, ?)""", (asset_id, sha, rel_path, uploaded_at))
        self.conn.commit()

    def test_returns_latest_uploaded_photo_matched_with_photos(self):
        a = self.add_photo("a" * 64)
        b = self.add_photo("b" * 64, media_type="video")
        self.add_upload("asset-a", "a" * 64, "2026-12-19T01:00:00+00:00")
        self.add_upload("asset-b", "b" * 64, "2026-12-19T01:00:05+00:00", rel_path=None)   # 같은 내용 중복
        # photos 에 아직 없는(인덱싱 전) 업로드가 더 최근에 있어도 건너뛰고 매칭되는 최신 사진
        self.add_upload("asset-c", "c" * 64, "2026-12-19T01:00:09+00:00")
        self.assertEqual(office._porter_photo(self.conn), b)

    def test_sensitive_latest_upload_is_never_returned(self):
        a = self.add_photo("a" * 64)
        b = self.add_photo("b" * 64)
        self.add_upload("asset-a", "a" * 64, "2026-12-19T01:00:00+00:00")
        self.add_upload("asset-b", "b" * 64, "2026-12-19T01:00:05+00:00")
        pix.mark_sensitive(self.conn, ["b" * 64])
        self.conn.commit()
        self.assertIsNone(office._porter_photo(self.conn))
        # 민감 사진이 지난 뒤 새 사진이 오면 그 사진은 보여줍니다
        c = self.add_photo("c" * 66)
        self.add_upload("asset-c", "c" * 66, "2026-12-19T01:00:10+00:00")
        self.assertEqual(office._porter_photo(self.conn), c)
        # 지난 민감 사진은 그대로 숨김 상태
        self.assertNotEqual(office._porter_photo(self.conn), a)
        self.assertNotEqual(office._porter_photo(self.conn), b)

    def test_no_table_or_no_connection_returns_none(self):
        self.assertIsNone(office._porter_photo(None))
        other = pix.connect(Path(self.tmp.name) / "other.db")
        self.addCleanup(other.close)
        self.assertIsNone(office._porter_photo(other))


class OfficeApiTest(unittest.TestCase):
    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        now = pix.now_iso()
        self.image_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, first_indexed_at) VALUES (?, 10, 'JPEG', 'image', ?)",
            ("a" * 64, now)).lastrowid
        self.video_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, first_indexed_at) VALUES (?, 10, 'MP4', 'video', ?)",
            ("b" * 64, now)).lastrowid
        conn.execute(
            """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
               VALUES ('dev', 'asset-video', ?, 'iPhone/iPhone/2026/12/CLIP.MP4', 'CLIP.MP4', 10, ?)""",
            ("b" * 64, now))
        conn.commit()
        conn.close()

        def fresh_db():
            c = pix.connect(self.db_path)
            c.executescript(phone_upload.SCHEMA)
            return c, {}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        patches = [
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_medium_connected", return_value=False),
            mock.patch.object(office, "_is_locked", side_effect=lambda path, fallback: path == photo_ai.AI_LOCK),
            mock.patch.object(photo_ai, "current_photo", return_value=self.video_id),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def get_office(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/office", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def test_office_api_includes_porter_photo_and_handoffs(self):
        event = office.record_handoff(["pixel", "scribe"], photo_id=self.video_id, kind="video")
        data = self.get_office()

        self.assertIn("handoffs", data)
        self.assertEqual(len(data["handoffs"]), 1)
        h = data["handoffs"][0]
        self.assertEqual(h["id"], event["id"])
        self.assertEqual(h["from"], "porter")
        self.assertEqual(h["to"], ["pixel", "scribe"])
        self.assertEqual(h["photo_id"], self.video_id)
        self.assertEqual(h["kind"], "video")
        self.assertTrue(h["at"])

        by_key = {s["key"]: s for s in data["staff"]}
        self.assertEqual(by_key["porter"]["state"], "working")
        self.assertEqual(by_key["porter"]["photo_id"], self.video_id)       # 직전에 받은 사진
        self.assertEqual(by_key["pixel"]["state"], "working")
        self.assertEqual(by_key["pixel"]["photo_id"], self.video_id)
        # 직원 자리 순서도 pixel - porter - scribe
        keys = [s["key"] for s in data["staff"]]
        i = keys.index("pixel")
        self.assertEqual(keys[i:i + 3], ["pixel", "porter", "scribe"])

    def test_sensitive_photo_hidden_in_handoff_and_porter_bubble(self):
        office.record_handoff(["pixel", "scribe"], photo_id=self.video_id, kind="video")
        conn = pix.connect(self.db_path)
        try:
            pix.mark_sensitive(conn, ["b" * 64])
            conn.commit()
        finally:
            conn.close()
        office._cache["data"] = None

        data = self.get_office()
        by_key = {s["key"]: s for s in data["staff"]}
        self.assertIsNone(by_key["porter"]["photo_id"])
        self.assertIsNone(by_key["pixel"]["photo_id"])
        self.assertEqual(data["handoffs"][0]["photo_id"], None)
        self.assertEqual(data["handoffs"][0]["kind"], "video")       # 전달 사실은 남기되 사진 id 는 숨김

    def test_handoff_ring_buffer_keeps_last_20(self):
        for n in range(25):
            office.record_handoff(["pixel"], photo_id=n, kind="photo")
        self.assertEqual(len(office._handoffs), office.HANDOFF_MAX)
        self.assertEqual([h["id"] for h in office._handoffs], list(range(6, 26)))

    def test_office_api_fresh_param_bypasses_cache(self):
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value={}):
            office._cache["data"] = {"stale": True}
            office._cache["at"] = time.time()
            with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
                stale = self.client.get("/api/office", environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_json()
                fresh = self.client.get("/api/office?fresh=1", environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_json()
        self.assertTrue(stale.get("stale"))              # 캐시 2초 안에는 저장된 응답 그대로
        self.assertIn("staff", fresh)                    # fresh=1 은 캐시를 건너뛰고 새로 수집
        self.assertNotIn("stale", fresh)


class PhoneUploadDispatchTest(unittest.TestCase):
    """실제 /api/phone/upload 로 올려서 인덱싱 → Pixel/Scribe 전달까지."""

    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
            "phone_upload": {"dir": "Pictures", "medium": "TestMedia"},
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1", "model": "", "skip_sensitive": False},
            "photo_stt": {"model": "whisper-large-v3-turbo", "language": "ko"},
        }), encoding="utf-8")

        self.patches = [
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.ai_start = photo_ai.start_background
        self.stt_start = photo_stt.start_background
        self.handoff = office.record_handoff
        self.lock_held = phone_upload._lock_held
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def upload(self, data, asset_id, file_name, created="2026-12-19T09:00:00+09:00"):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": "device-1",
            "X-Device-Name": "iPhone",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Created-At": created,
            "X-Content-Sha256": hashlib.sha256(data).hexdigest(),
        }
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def db(self):
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        return conn

    def test_image_upload_indexes_and_dispatches_to_pixel_only(self):
        resp = self.upload(jpeg_bytes(), "asset-img-1", "IMG_0001.JPG")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertTrue(body["path"].startswith("Pictures/26년도/202612/"))

        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 1)
            row = conn.execute("SELECT id, media_type, error FROM photos").fetchone()
            self.assertEqual(row["media_type"], "image")
            self.assertIsNone(row["error"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_files WHERE photo_id = ? AND missing = 0",
                                          (row["id"],)).fetchone()[0], 1)
            # 실제로 Pixel 이 처리할 목록(photo_ai.todo)에 들어 있는지
            todo_ids = [r["id"] for r in photo_ai.todo(conn, photo_ai.load_ai_config())]
            self.assertIn(row["id"], todo_ids)
        finally:
            conn.close()

        self.ai_start.assert_called_once_with()
        self.stt_start.assert_not_called()
        self.handoff.assert_called_once_with(["pixel"], photo_id=row["id"], kind="photo")

    def test_video_upload_indexes_and_dispatches_to_pixel_and_scribe(self):
        resp = self.upload(video_bytes(self.root), "asset-vid-1", "CLIP_0001.MP4")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")

        conn = self.db()
        try:
            row = conn.execute("SELECT id, media_type, error FROM photos").fetchone()
            self.assertEqual(row["media_type"], "video")
            self.assertIsNone(row["error"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_files WHERE photo_id = ? AND missing = 0",
                                          (row["id"],)).fetchone()[0], 1)
            todo_ai = [r["id"] for r in photo_ai.todo(conn, photo_ai.load_ai_config())]
            todo_stt = [r["id"] for r in photo_stt.todo(conn, photo_stt.load_stt_config())]
            self.assertIn(row["id"], todo_ai)
            self.assertIn(row["id"], todo_stt)
        finally:
            conn.close()

        self.ai_start.assert_called_once_with()
        self.stt_start.assert_called_once_with()
        self.handoff.assert_called_once_with(["pixel", "scribe"], photo_id=row["id"], kind="video")

    def test_upload_ok_when_job_already_running(self):
        self.lock_held.return_value = True
        resp = self.upload(video_bytes(self.root), "asset-vid-2", "CLIP_0002.MP4")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        self.ai_start.assert_not_called()      # 이미 작업 중이면 중복 실행하지 않음
        self.stt_start.assert_not_called()
        self.handoff.assert_called_once()       # 전달 사실은 남김
        self.assertEqual(self.handoff.call_args.args[0], ["pixel", "scribe"])

    def test_upload_ok_when_trigger_raises(self):
        self.ai_start.side_effect = OSError("systemd-run 없음")
        self.stt_start.side_effect = OSError("ffmpeg 없음")
        resp = self.upload(video_bytes(self.root), "asset-vid-3", "CLIP_0003.MP4")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        self.handoff.assert_called_once()

    def test_upload_ok_when_indexing_raises(self):
        with mock.patch.object(phone_upload, "_index_saved", side_effect=RuntimeError("DB 잠김")):
            resp = self.upload(jpeg_bytes(), "asset-img-2", "IMG_0002.JPG")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        self.ai_start.assert_not_called()
        self.handoff.assert_not_called()

    def test_already_and_duplicate_do_not_dispatch_again(self):
        data = jpeg_bytes()
        self.assertEqual(self.upload(data, "asset-img-3", "IMG_0003.JPG").get_json()["status"], "saved")
        self.ai_start.assert_called_once()
        self.handoff.assert_called_once()

        # 같은 자산(같은 기기·asset_id)을 다시 보냄
        again = self.upload(data, "asset-img-3", "IMG_0003.JPG")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["status"], "already")
        # 다른 자산이지만 같은 내용
        dup = self.upload(data, "asset-img-4", "IMG_0003.JPG")
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(dup.get_json()["status"], "duplicate")
        self.ai_start.assert_called_once()
        self.handoff.assert_called_once()


class PorterUploadActivityTest(unittest.TestCase):
    """앱이 파일을 보내는 동안(청크 수신·already)과 실패한 뒤에 Porter 상태가 어떻게 되는지.
    phone_uploads 에는 다 받고 저장한 뒤에만 기록이 남기 때문에, 그것만 보면 큰 동영상을 받는 중에 자버립니다."""

    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
            "phone_upload": {"dir": "Pictures", "medium": "TestMedia"},
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1", "model": "", "skip_sensitive": False},
            "photo_stt": {"model": "whisper-large-v3-turbo", "language": "ko"},
        }), encoding="utf-8")

        self.patches = [
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    def upload(self, data, asset_id, file_name, created="2026-12-19T09:00:00+09:00", device_id="device-1", sha=None):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": device_id,
            "X-Device-Name": "iPhone",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Created-At": created,
            "X-Content-Sha256": sha or hashlib.sha256(data).hexdigest(),
        }
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def db(self):
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        return conn

    def add_old_upload(self, asset_id, sha, device_id="device-1"):
        """60초보다 오래 전(그리고 어제 이전)에 받은 것으로 기록해, DB 만 보면 Porter 가 자고 있는 상태로 만듭니다."""
        old = (datetime.now().astimezone() - timedelta(days=2)).astimezone(timezone.utc).isoformat(timespec="seconds")
        conn = self.db()
        try:
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
                   VALUES (?, ?, ?, 'x.jpg', 'x.jpg', 10, ?)""", (device_id, asset_id, sha, old))
            conn.commit()
        finally:
            conn.close()

    def test_in_flight_upload_marks_porter_working_with_empty_db(self):
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phone_uploads").fetchone()[0], 0)
            self.assertFalse(office._porter(conn)[0])        # 받는 중이 아니면 빈 DB 는 작업 없음
            phone_upload._begin_upload()
            try:
                busy, last, detail = office._porter(conn)
            finally:
                phone_upload._end_upload()
            self.assertTrue(busy)
            self.assertEqual(detail, "1개 받는 중")         # 파일 이름 같은 정보는 넣지 않습니다
            self.assertGreater(last, time.time() - 5)
            self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)   # finally 에서 되돌림
            with phone_upload._activity_lock:              # 60초 지난 뒤(활동 시각만 남음)에는 다시 자는 상태
                phone_upload._activity["last_activity"] = time.time() - 120
            self.assertFalse(office._porter(conn)[0])
        finally:
            conn.close()

    def test_in_flight_upload_with_old_db_row_and_today_count(self):
        old = (datetime.now().astimezone() - timedelta(minutes=10)).astimezone(timezone.utc).isoformat(timespec="seconds")
        old_is_today = datetime.fromisoformat(old).astimezone().date() == datetime.now().astimezone().date()
        conn = self.db()
        try:
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
                   VALUES ('device-1', 'asset-old', ?, 'x.jpg', 'x.jpg', 10, ?)""", ("a" * 64, old))
            conn.commit()
            self.assertFalse(office._porter(conn)[0])        # 10분 전 업로드는 자는 상태
            phone_upload._begin_upload()
            phone_upload._begin_upload()                    # 동시에 두 개 받는 중
            try:
                busy, _, detail = office._porter(conn)
            finally:
                phone_upload._end_upload()
                phone_upload._end_upload()
            self.assertTrue(busy)
            expected = "2개 받는 중" + (" · 오늘 1개" if old_is_today else "")
            self.assertEqual(detail, expected)
            self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)
        finally:
            conn.close()
        # DB 연결이 없어도(전달 중) 받는 중이면 작업 중
        phone_upload._begin_upload()
        try:
            self.assertTrue(office._porter(None)[0])
            self.assertEqual(office._porter(None)[2], "1개 받는 중")
        finally:
            phone_upload._end_upload()

    def test_in_flight_during_request_and_released_after_success(self):
        seen = {}
        real_root = phone_upload._root

        def spy_root():
            seen.update(phone_upload.upload_activity())
            return real_root()

        with mock.patch.object(phone_upload, "_root", side_effect=spy_root):
            resp = self.upload(jpeg_bytes(), "asset-img-a", "IMG_A.JPG")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "saved")
        self.assertEqual(seen["in_flight"], 1)              # 처리하는 동안에는 받는 중으로 셉니다
        self.assertGreater(seen["last_activity"], time.time() - 5)
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

    def test_finally_cleanup_on_failure_never_leaves_porter_working(self):
        data = jpeg_bytes()
        # 1) 내용 해시 불일치 → 400 이지만 in_flight 는 되돌아와야 합니다
        resp = self.upload(data, "asset-bad-sha", "IMG_BAD.JPG", sha="0" * 64)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

        # 2) 처리 도중 예외 → 500 이어도 마찬가지
        with mock.patch.object(phone_upload, "_root", side_effect=RuntimeError("boom")):
            try:
                resp = self.upload(data, "asset-boom", "IMG_BOOM.JPG")
                self.assertEqual(resp.status_code, 500)
            except RuntimeError:
                pass
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

        # 3) 매체 없음 → 503 뒤에도
        with mock.patch.object(phone_upload, "_root", return_value=(None, "없음")):
            resp = self.upload(data, "asset-no-media", "IMG_NO.JPG")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

        # in_flight 가 남지 않았으니 60초가 지난 것처럼 활동 시각을 돌리면 DB 도 비어 있어 다시 자는 상태입니다
        with phone_upload._activity_lock:
            phone_upload._activity["last_activity"] = time.time() - 120
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phone_uploads").fetchone()[0], 0)
            self.assertFalse(office._porter(conn)[0])
        finally:
            conn.close()

    def test_chunk_reception_touches_last_activity_while_receiving(self):
        # 청크를 여러 번 받으면 1초 간격 제한으로도 마지막 활동 시각이 갱신돼, 큰 동영상 받는 60초 넘게 깨어 있습니다
        data = jpeg_bytes()
        self.assertGreater(len(data), 64)
        with mock.patch.object(phone_upload, "CHUNK", 16), \
                mock.patch.object(phone_upload, "ACTIVITY_TOUCH_SECONDS", 0.0), \
                mock.patch.object(phone_upload, "_touch_activity", wraps=phone_upload._touch_activity) as touch:
            resp = self.upload(data, "asset-chunks", "IMG_CHUNK.JPG")
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(touch.call_count, 2)          # 청크마다 갱신
        self.assertGreater(phone_upload.upload_activity()["last_activity"], 0.0)

        # 받는 동안 DB 에 새 기록이 없어도 마지막 활동 시각만으로 60초 안이면 작업 중으로 봅니다
        conn = self.db()
        try:
            conn.execute("DELETE FROM phone_uploads")
            conn.commit()
            self.assertTrue(office._porter(conn)[0])
        finally:
            conn.close()

    def test_upload_activity_exposes_current_file_and_bytes(self):
        data = jpeg_bytes()
        seen = {}
        real_root = phone_upload._root

        def spy_root():
            seen.update(phone_upload.upload_activity())
            return real_root()

        with mock.patch.object(phone_upload, "_root", side_effect=spy_root):
            resp = self.upload(data, "asset-current", "IMG_CUR.JPG")
        self.assertEqual(resp.status_code, 200)
        cur = seen.get("current") or {}
        self.assertEqual(cur.get("file_name"), "IMG_CUR.JPG")
        self.assertEqual(cur.get("size"), len(data))
        self.assertEqual(cur.get("received"), 0)
        self.assertIsNone(phone_upload.upload_activity()["current"])

    def test_actual_upload_appears_in_porter_recent_immediately(self):
        resp = self.upload(jpeg_bytes(), "asset-recent-1", "IMG_RECENT.JPG")
        self.assertEqual(resp.status_code, 200)
        conn = self.db()
        try:
            with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value={}):
                busy, last, detail, transfers, recent = office._porter_flow(conn)
        finally:
            conn.close()
        self.assertTrue(busy)
        self.assertEqual(transfers, [])
        self.assertEqual(recent[0]["file_name"], "IMG_RECENT.JPG")
        self.assertEqual(recent[0]["kind"], "wifi")
        self.assertTrue(recent[0]["saved"])
        self.assertIsNotNone(recent[0]["photo_id"])

    def test_wifi_transfer_shows_current_file_and_percent(self):
        token = phone_upload._begin_upload("CLIP_BIG.MP4", 400)
        phone_upload._track_received(token, 100)
        try:
            with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value={}):
                busy, last, detail, transfers, recent = office._porter_flow(None)
        finally:
            phone_upload._end_upload(token)
        t = transfers[0]
        self.assertEqual(t["kind"], "wifi")
        self.assertEqual(t["count"], 1)
        self.assertEqual(t["percent"], 25)
        self.assertEqual((t["total"], t["done"]), (400, 100))
        self.assertEqual((t["size_bytes"], t["received_bytes"]), (400, 100))
        self.assertEqual(t["current_file"], "CLIP_BIG.MP4")
        self.assertEqual(t["label"], "앱(Wi-Fi/ngrok) 수신 중")

    def test_already_keeps_porter_awake_without_new_db_row(self):
        data = jpeg_bytes()
        self.add_old_upload("asset-already", hashlib.sha256(data).hexdigest())
        conn = self.db()
        try:
            self.assertFalse(office._porter(conn)[0])        # DB 만 보면 자는 상태
        finally:
            conn.close()

        with phone_upload._activity_lock:
            phone_upload._activity["last_activity"] = 0.0
        resp = self.upload(data, "asset-already", "IMG_ALREADY.JPG")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "already")
        self.assertGreater(phone_upload.upload_activity()["last_activity"], time.time() - 5)

        conn = self.db()
        try:
            busy, _, _ = office._porter(conn)
            self.assertTrue(busy, "이미 받은 사진(already)을 확인해도 Porter 가 깨어 있어야 합니다")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phone_uploads").fetchone()[0], 1)   # 새 기록 없음
        finally:
            conn.close()
        self.assertEqual(phone_upload.upload_activity()["in_flight"], 0)

    def test_porter_state_survives_missing_phone_upload_module(self):
        conn = self.db()
        try:
            with mock.patch.dict(sys.modules, {"phone_upload": None}):
                busy, last, detail = office._porter(conn)
            self.assertFalse(busy)
            self.assertEqual(detail, "")
        finally:
            conn.close()


class IndexFileRegressionTest(unittest.TestCase):
    """스캔 리팩터링(index_file 공용) 회귀: 전체 스캔과 단일 파일 인덱싱이 같은 규칙으로 동작."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.root / "photo_index.db"),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
        }), encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.config)
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.root / "photo_index.db")
        self.addCleanup(self.conn.close)
        self.cfg = pix.load_config()
        self.m = self.cfg["media"][0]

    def test_scan_medium_and_index_file(self):
        (self.media / "IMG_0001.JPG").write_bytes(jpeg_bytes())
        pix.scan_medium(self.conn, self.m, self.cfg)
        rows = self.conn.execute("SELECT p.id, p.media_type, f.rel_path FROM photos p "
                                 "JOIN photo_files f ON f.photo_id = p.id").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["media_type"], "image")
        self.assertEqual(rows[0]["rel_path"], "IMG_0001.JPG")

        # 두 번째 파일은 단일 파일 인덱싱 헬퍼로 (아이폰 업로드가 쓰는 경로)
        second = self.media / "IMG_0002.JPG"
        second.write_bytes(jpeg_bytes((30, 200, 90)))
        media_id = self.conn.execute("SELECT id FROM media WHERE name = 'TestMedia'").fetchone()["id"]
        photo_id = pix.index_file(self.conn, self.cfg, self.m, self.media.resolve(), media_id, second)
        self.assertTrue(photo_id)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_files").fetchone()[0], 2)

        # 다시 전체 스캔해도 같은 파일은 변경 없음으로 넘어감
        pix.scan_medium(self.conn, self.m, self.cfg)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT SUM(missing) FROM photo_files").fetchone()[0], 0)


class PorterLiveWorkAndProfileTest(unittest.TestCase):
    """포터 작업 목록(실시간 전달 진행률 + 최근 완료 전달)과 전 직원 프로필 카드."""

    UDID_A = "00008110-000A1B2C3D4E5F60"

    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        conn.commit()
        conn.close()

        def fresh_db():
            c = pix.connect(self.db_path)
            c.executescript(phone_upload.SCHEMA)
            return c, {}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        patches = [
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_medium_connected", return_value=False),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(photo_ai, "current_photo", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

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

    def get_office(self):
        office._cache["data"] = None   # 같은 테스트에서 상태를 바꿔 다시 부를 때 캐시를 건너뜁니다
        office._cache["at"] = 0.0
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/office", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def porter_from(self, usb):
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=usb):
            data = self.get_office()
        return {s["key"]: s for s in data["staff"]}["porter"]

    def test_usb_copying_live_transfer_has_percent_and_current_file(self):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        porter = self.porter_from(self.usb(
            active=True, state="copying", udid=self.UDID_A, alias="세진의 iPhone",
            display_name="세진의 iPhone", total=80, copied=12, skipped=2, failed=1,
            current_file="DCIM/100APPLE/IMG_0012.HEIC", updated_at=now))

        self.assertEqual(porter["state"], "working")
        self.assertEqual(porter["detail"], "USB 복사 중 (세진의 iPhone) · 15/80장")
        self.assertEqual(len(porter["transfers"]), 1)
        t = porter["transfers"][0]
        self.assertEqual(t["kind"], "usb")
        self.assertTrue(t["active"])
        self.assertEqual(t["state"], "copying")
        self.assertEqual(t["label"], "USB 복사 중 · 세진의 iPhone")
        self.assertEqual((t["copied"], t["skipped"], t["failed"], t["total"]), (12, 2, 1, 80))
        self.assertEqual(t["done"], 15)
        self.assertEqual(t["percent"], 18)                          # 15 * 100 // 80
        self.assertEqual(t["current_file"], "DCIM/100APPLE/IMG_0012.HEIC")
        self.assertEqual(porter["recent"], [])

    def test_usb_indexing_live_transfer_is_indeterminate_and_keeps_detail(self):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        porter = self.porter_from(self.usb(
            active=True, state="indexing", display_name="세진의 iPhone", updated_at=now))
        self.assertEqual(porter["state"], "working")
        self.assertEqual(porter["detail"], "USB 인덱싱 중 (세진의 iPhone)")
        t = porter["transfers"][0]
        self.assertEqual(t["state"], "indexing")
        self.assertEqual(t["label"], "USB 인덱싱 중 · 세진의 iPhone")
        self.assertIsNone(t["percent"])                             # 전체 개수를 모르면 불확정 막대
        self.assertTrue(t["active"])

        # 마운트 중에도 진행 항목은 하나 보입니다
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=self.usb(
                active=True, state="mounting", display_name="와이프 iPhone", updated_at=now)):
            busy, _, detail, transfers, _ = office._porter_flow(None)
        self.assertTrue(busy)
        self.assertEqual(detail, "USB 연결 중 (와이프 iPhone)")
        self.assertEqual([(x["kind"], x["state"], x["percent"]) for x in transfers],
                         [("usb", "mounting", None)])

    def test_usb_waiting_state_is_live_transfer(self):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        porter = self.porter_from(self.usb(
            active=True, state="waiting", display_name="세진의 iPhone", updated_at=now))
        self.assertEqual(porter["state"], "working")
        self.assertEqual(porter["detail"], "USB 연결 준비 중 (세진의 iPhone)")
        self.assertEqual(len(porter["transfers"]), 1)
        t = porter["transfers"][0]
        self.assertEqual((t["kind"], t["state"], t["label"], t["percent"]),
                         ("usb", "waiting", "USB 연결 대기 중 · 세진의 iPhone", None))

    def test_usb_done_uses_finished_at_and_parses_colonless_offset(self):
        status = self.usb(
            active=False, state="done", status_name="세진 iPhone", display_name="세진 iPhone",
            copied=3, skipped=1, skipped_dup=1, failed=0, total=4,
            finished_at="2026-12-20T10:00:00+0900", last_sync_at=None,
            updated_at="2026-12-20T09:59:59+0900")
        porter = self.porter_from(status)
        usb_done = porter["recent"][0]
        self.assertEqual(usb_done["kind"], "usb")
        self.assertEqual(usb_done["at"], "2026-12-20T10:00:00+0900")
        self.assertEqual(usb_done["skipped_dup"], 1)
        self.assertEqual(office._epoch("2026-12-20T10:00:00+0900"),
                         office._epoch("2026-12-20T10:00:00+09:00"))
        self.assertGreater(office._epoch("2026-12-20T10:00:00+0900"), 0.0)

    def test_wifi_in_flight_live_transfer(self):
        phone_upload._begin_upload()
        phone_upload._begin_upload()
        try:
            porter = self.porter_from(self.usb())
        finally:
            phone_upload._end_upload()
            phone_upload._end_upload()
        self.assertEqual(porter["state"], "working")
        self.assertEqual(porter["detail"], "2개 받는 중")
        self.assertEqual(len(porter["transfers"]), 1)
        t = porter["transfers"][0]
        self.assertEqual(t["kind"], "wifi")
        self.assertTrue(t["active"])
        self.assertEqual(t["state"], "receiving")
        self.assertEqual(t["label"], "앱(Wi-Fi/ngrok) 수신 중")
        self.assertEqual(t["count"], 2)
        self.assertEqual(t["total"], 0)
        self.assertIsNone(t["percent"])

    def test_usb_and_wifi_live_transfers_appear_together_usb_first(self):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        status = self.usb(active=True, state="copying", display_name="세진의 iPhone",
                          total=10, copied=4, current_file="DCIM/IMG_0004.HEIC", updated_at=now)
        phone_upload._begin_upload()
        try:
            porter = self.porter_from(status)
        finally:
            phone_upload._end_upload()
        self.assertEqual([t["kind"] for t in porter["transfers"]], ["usb", "wifi"])
        self.assertEqual(porter["transfers"][0]["percent"], 40)
        self.assertEqual(porter["transfers"][1]["count"], 1)
        self.assertTrue(porter["detail"].startswith("USB 복사 중"), "USB 가 있으면 detail 도 USB 우선")

    def test_idle_porter_has_empty_transfers_and_recent(self):
        porter = self.porter_from(self.usb())
        self.assertEqual(porter["state"], "off")
        self.assertEqual(porter["transfers"], [])
        self.assertEqual(porter["recent"], [])

    def test_recent_completed_uploads_newest_first_and_sensitive_hidden(self):
        conn = pix.connect(self.db_path)
        try:
            conn.executescript(phone_upload.SCHEMA)
            now = pix.now_iso()
            img_id = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, first_indexed_at) VALUES (?, 10, 'JPEG', 'image', ?)",
                ("a" * 64, now)).lastrowid
            clip_id = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, first_indexed_at) VALUES (?, 10, 'MP4', 'video', ?)",
                ("b" * 64, now)).lastrowid
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
                   VALUES ('dev', 'asset-img', ?, 'iPhone/iPhone/2026/12/IMG_0001.JPG', 'IMG_0001.JPG', 10, ?)""",
                ("a" * 64, "2026-12-20T00:10:00+00:00"))
            conn.execute(
                """INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at)
                   VALUES ('dev', 'asset-clip', ?, 'iPhone/iPhone/2026/12/CLIP_0002.MP4', 'CLIP_0002.MP4', 20, ?)""",
                ("b" * 64, "2026-12-20T00:20:00+00:00"))
            pix.mark_sensitive(conn, ["a" * 64])               # 민감 사진은 목록에서 빠짐
            conn.commit()
        finally:
            conn.close()

        status = self.usb(
            active=False, state="done", udid=self.UDID_A, alias="세진 iPhone", status_name="세진 iPhone",
            display_name="세진 iPhone", connected=[{"udid": self.UDID_A, "display_name": "세진 iPhone"}],
            connected_name="세진 iPhone", copied=3, skipped=2, failed=0, total=5,
            last_sync_at="2026-12-20T10:00:00+09:00", updated_at="2026-12-20T01:00:00+00:00")
        porter = self.porter_from(status)
        self.assertEqual(porter["state"], "working")
        self.assertEqual(porter["detail"], "USB 복사 완료 (세진 iPhone) · 3장")
        self.assertEqual(porter["transfers"], [])
        names = [r["label"] for r in porter["recent"]]
        self.assertEqual(names, ["USB 복사 완료 · 세진 iPhone", "CLIP_0002.MP4"])
        self.assertNotIn("IMG_0001.JPG", names)
        usb_done, clip = porter["recent"]
        self.assertEqual((usb_done["kind"], usb_done["active"], usb_done["copied"], usb_done["total"]),
                         ("usb", False, 3, 5))
        self.assertEqual((clip["kind"], clip["file_name"], clip["media_type"], clip["photo_id"]),
                         ("wifi", "CLIP_0002.MP4", "video", clip_id))
        self.assertNotEqual(clip["photo_id"], img_id)

        # USB 상태가 없으면 완료된 앱 업로드만 최신순으로
        porter = self.porter_from(self.usb())
        self.assertEqual([r["label"] for r in porter["recent"]], ["CLIP_0002.MP4"])
        self.assertEqual(porter["recent"][0]["photo_id"], clip_id)

    def test_every_employee_has_complete_profile(self):
        with mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=self.usb()):
            data = self.get_office()
        keys = [row[0] for row in office.STAFF]
        self.assertEqual([s["key"] for s in data["staff"]], keys)
        self.assertEqual(set(office.PROFILES), set(keys))
        for s in data["staff"]:
            profile = s["profile"]
            self.assertIsInstance(profile, dict, s["key"])
            for field in ("avatar", "role", "dept", "bio", "hours", "color"):
                self.assertIsInstance(profile.get(field), str, f"{s['key']}.{field}")
                self.assertTrue(profile[field].strip(), f"{s['key']}.{field} 비어 있음")
            self.assertRegex(profile["color"], r"^#[0-9a-fA-F]{6}$")
            self.assertIsInstance(profile.get("skills"), list)
            self.assertTrue(2 <= len(profile["skills"]) <= 4, s["key"])
            for skill in profile["skills"]:
                self.assertIsInstance(skill, str)
                self.assertTrue(skill.strip())
        # 기존 직원 이름과 자리별 역할은 그대로
        by_key = {s["key"]: s for s in data["staff"]}
        self.assertEqual(by_key["porter"]["name"], "Porter")
        self.assertEqual(by_key["porter"]["role"], "아이폰 사진 접수")
        self.assertEqual(by_key["pixel"]["name"], "Pixel")

    def test_office_js_has_profile_card_and_live_transfer_ui_and_valid_syntax(self):
        import esprima
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        for token in ("office-profile", "office-profile-skills", "office-transfer-list",
                      "office-transfer-bar", "office-transfer-bar indeterminate", "office-pulse",
                      "office-transfer-badge", "진행 중 · 최근 작업", "진행 중", "%",
                      "office-profile-bio", "FAST_POLL_MS", "hasLiveTransfers", "schedulePoll",
                      "pollAgain", "cache: 'no-store'", "sizeText", "current_file"):
            self.assertIn(token, js)
        self.assertIn("fetch(`/api/office${fresh ? '?fresh=1' : ''}`, { cache: 'no-store' })", js)
        self.assertIn("const fresh = Boolean(reportKey) || hasLiveTransfers() || hasPendingDetach();", js)
        self.assertIn("return (hasLiveTransfers() || hasPendingDetach()) ? FAST_POLL_MS : POLL_MS;", js)
        self.assertIn("if (polling) { pollAgain = true; return; }", js)
        poll_body = js[js.index("async function poll()"):js.index("// 탭이 안 보일 때는")]
        self.assertIn("if (reportKey) renderStaffReport();", poll_body)
        self.assertIn("schedulePoll();", poll_body)
        self.assertNotIn("setInterval(poll, POLL_MS)", js)
        # esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣습니다
        check = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(check)
        try:
            import quickjs
        except ImportError:
            quickjs = None
        if quickjs is not None:
            # 함수 본문으로 감싸 실행하지 않고 컴파일(구문 검사)만 합니다
            ctx = quickjs.Context()
            ctx.eval("function __officeSyntaxCheck() {\n" + js + "\n}")


if __name__ == "__main__":
    unittest.main()
