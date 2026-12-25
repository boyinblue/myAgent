#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⬆ PC 업로더 '서버에서 지운 사진 → 강제 업로드'(X-Force-Upload) 회귀 테스트

정리함(photo_trash: restored_at IS NULL)에서 지운 사진은 /api/phone/upload 가 다시 저장하지 않습니다.
PC 업로더의 '⬆ 선택 강제 업로드'는 사용자가 Yes 로 확인한 뒤에만 X-Force-Upload: 1 헤더를 보냅니다.

  - 헤더가 없으면 지금처럼 다시 저장하지 않음 (살아 있는 사본이 없으면 duplicate, 파일 수 그대로)
  - X-Force-Upload: 1 이면 정리함에 있던 내용이라도 다시 저장함 (status saved, 새 파일 저장·인덱싱)
    · 그 내용의 활성 정리함(photo_trash) 기록은 restored_at 으로 닫힘 → check-hashes 가 더 이상 deleted 로 분류하지 않음
    · 정리함 기록이 가리키던 옛 경로의 사라진 파일 행(photo_files.missing = 1)은 지워지고, 방금 저장한 새 경로 행이 생김
    · 정리함(.photo_trash/<batch>/)에 있던 사본 파일은 같은 내용(sha256)이라 지워짐
  - 예전에 차단으로 남은 phone_uploads 기록(rel_path NULL)이나 정리함으로 옮겨진 옛 경로 기록이 있어도
    'already' 로 끝내지 않고 다시 저장하며, 기록은 새 저장 경로로 덮어씀
  - 이미 살아 있는 사본(missing = 0)이 있으면 새로 저장하지 않고 duplicate
  - 영구 삭제(purged_at)된 기록도 강제 업로드로 다시 살아남

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_force_upload.py -v
"""

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
CREATED = "2005-01-13T14:19:48+09:00"
OLD_REL = "Pictures/05년도/050113_해외봉사활동준비/006.jpg"
BATCH = "20261225-145058-manual"


def jpeg_bytes(color=(220, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="JPEG")
    return buf.getvalue()


class PhoneForceUploadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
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
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(iphone_usb, "_is_running", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self._media_id = None

    # ---- 도우미 ----
    def db(self):
        conn = pix.connect(self.db_path)
        return conn

    def media_id(self, conn):
        if self._media_id is None:
            row = conn.execute("SELECT id FROM media WHERE name = 'TestMedia'").fetchone()
            if row is None:
                cur = conn.execute("INSERT INTO media (name, last_mount_path) VALUES ('TestMedia', ?)",
                                   (str(self.media),))
                conn.commit()
                self._media_id = cur.lastrowid
            else:
                self._media_id = row["id"]
        return self._media_id

    def seed_trashed(self, digest, *, old_rel=OLD_REL, batch=BATCH, restored_at=None, purged_at=None,
                     live=False, size=100, move_file=True):
        """정리함에 있는 사진 한 장을 DB 와 .photo_trash 폴더에 만듭니다."""
        conn = self.db()
        try:
            mid = self.media_id(conn)
            cur = conn.execute("INSERT INTO photos (sha256, size_bytes, taken_at) VALUES (?, ?, ?)",
                               (digest, size, "2005-01-13T14:19:48"))
            photo_id = cur.lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, missing) "
                "VALUES (?, ?, ?, ?, '.jpg', ?, ?)", (photo_id, mid, old_rel, Path(old_rel).name, size, 0 if live else 1))
            archive_rel = f"{pix.TRASH_DIR}/{batch}/{old_rel}"
            conn.execute(
                "INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path, "
                "size_bytes, moved_at, restored_at, purged_at) VALUES (?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (batch, digest, photo_id, mid, old_rel, archive_rel, size, "2026-12-25T05:50:58+00:00",
                 restored_at, purged_at))
            conn.commit()
            if move_file:
                dest = self.media / archive_rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"trash-copy-" + digest[:8].encode())
            return photo_id
        finally:
            conn.close()

    def add_phone_upload(self, digest, *, device="pc-uploader", asset=None, rel_path=OLD_REL):
        conn = phone_upload._db()
        conn.close()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at) "
                "VALUES (?, ?, ?, ?, '006.jpg', 100, '2026-12-24T16:10:38+00:00')",
                (device, asset or digest, digest, rel_path))
            conn.commit()

    def upload(self, data, asset_id, file_name="006.jpg", *, force=False, created=CREATED, device="pc-uploader"):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": device,
            "X-Device-Name": "MyAgentUploader",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Content-Sha256": hashlib.sha256(data).hexdigest(),
        }
        if created:
            headers["X-Created-At"] = created
        if force:
            headers[phone_upload.FORCE_UPLOAD_HEADER] = "1"
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def check_hashes(self, hashes):
        return self.client.post("/api/phone/check-hashes", json={"hashes": hashes},
                                headers={"Authorization": f"Bearer {TOKEN}"}).get_json()

    def saved_files(self):
        return sorted(p for p in (self.media / "Pictures").rglob("*") if p.is_file()) if (self.media / "Pictures").is_dir() else []

    def trash_files(self):
        top = self.media / pix.TRASH_DIR
        return sorted(p for p in top.rglob("*") if p.is_file()) if top.is_dir() else []

    # ---- 테스트 ----
    def test_without_force_header_trashed_photo_is_not_saved(self):
        data = jpeg_bytes()
        digest = hashlib.sha256(data).hexdigest()
        self.seed_trashed(digest, size=len(data))
        resp = self.upload(data, digest)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")   # photos 행이 남아 있어 중복으로 답함
        self.assertEqual(self.saved_files(), [])
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT restored_at FROM photo_trash WHERE sha256 = ?", (digest,)).fetchone()
        self.assertIsNone(row[0])
        chk = self.check_hashes([digest])
        self.assertEqual(chk["deleted"], [digest])
        self.assertEqual(chk["uploaded"], [])

    def test_force_header_saves_trashed_photo_and_closes_trash_record(self):
        data = jpeg_bytes()
        digest = hashlib.sha256(data).hexdigest()
        photo_id = self.seed_trashed(digest, size=len(data))
        resp = self.upload(data, digest, force=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertNotIn("deleted", body)
        self.assertTrue(body["path"].startswith("Pictures/05년도/200501/"))
        self.assertEqual(len(self.saved_files()), 1)
        self.assertEqual(self.saved_files()[0].read_bytes(), data)
        # 정리함 기록은 되돌림으로 닫히고, 정리함 사본 파일은 지워짐
        self.assertEqual(self.trash_files(), [])
        conn = self.db()
        try:
            t = conn.execute("SELECT restored_at, purged_at FROM photo_trash WHERE sha256 = ?", (digest,)).fetchone()
            self.assertIsNotNone(t["restored_at"])
            files = conn.execute("SELECT rel_path, missing FROM photo_files WHERE photo_id = ? ORDER BY id",
                                 (photo_id,)).fetchall()
            self.assertEqual([(f["rel_path"], f["missing"]) for f in files], [(body["path"], 0)])
            up = conn.execute("SELECT rel_path FROM phone_uploads WHERE device_id = 'pc-uploader' AND asset_id = ?",
                              (digest,)).fetchone()
            self.assertEqual(up["rel_path"], body["path"])
            photo = conn.execute("SELECT taken_at FROM photos WHERE sha256 = ?", (digest,)).fetchone()
            self.assertIsNotNone(photo)
        finally:
            conn.close()
        # 이제 check-hashes 는 이 사진을 '서버에 이미 있음'으로 분류합니다
        chk = self.check_hashes([digest])
        self.assertEqual(chk["deleted"], [])
        self.assertEqual(chk["uploaded"], [digest])

    def test_force_upload_overrides_blocked_phone_upload_record(self):
        """예전에 차단되어 rel_path NULL 로 남은 같은 기기·asset 기록이 있어도 다시 저장합니다."""
        data = jpeg_bytes((10, 200, 90))
        digest = hashlib.sha256(data).hexdigest()
        self.seed_trashed(digest, size=len(data))
        self.add_phone_upload(digest, rel_path=None)
        resp = self.upload(data, digest, force=True)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(len(self.saved_files()), 1)
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute("SELECT rel_path FROM phone_uploads WHERE device_id = 'pc-uploader' AND asset_id = ?",
                                (digest,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], body["path"])

    def test_force_upload_replaces_old_phone_upload_path_after_trash(self):
        """전날 업로드 기록(옛 경로)이 남아 있어도 강제 업로드면 새 경로로 덮어씁니다."""
        data = jpeg_bytes((45, 60, 210))
        digest = hashlib.sha256(data).hexdigest()
        self.seed_trashed(digest, size=len(data))
        self.add_phone_upload(digest, rel_path=OLD_REL)
        body = self.upload(data, digest, force=True).get_json()
        self.assertEqual(body["status"], "saved")
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT rel_path FROM phone_uploads WHERE device_id = 'pc-uploader' AND asset_id = ?",
                               (digest,)).fetchone()
        self.assertEqual(row[0], body["path"])

    def test_force_upload_with_live_copy_returns_duplicate_without_new_file(self):
        data = jpeg_bytes((90, 90, 90))
        digest = hashlib.sha256(data).hexdigest()
        self.seed_trashed(digest, size=len(data), live=True, move_file=False)
        resp = self.upload(data, digest, force=True)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")
        self.assertNotIn("deleted", body)
        self.assertEqual(self.saved_files(), [])
        with sqlite3.connect(self.db_path) as conn:
            t = conn.execute("SELECT restored_at FROM photo_trash WHERE sha256 = ?", (digest,)).fetchone()
        self.assertIsNotNone(t[0])
        chk = self.check_hashes([digest])
        self.assertEqual(chk["deleted"], [])
        self.assertEqual(chk["uploaded"], [digest])

    def test_force_upload_also_revives_purged_record(self):
        data = jpeg_bytes((250, 20, 20))
        digest = hashlib.sha256(data).hexdigest()
        self.seed_trashed(digest, size=len(data), purged_at="2026-12-25T06:00:00+00:00", move_file=False)
        body = self.upload(data, digest, force=True).get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(len(self.saved_files()), 1)
        chk = self.check_hashes([digest])
        self.assertEqual(chk["deleted"], [])
        self.assertEqual(chk["uploaded"], [digest])

    def test_force_header_is_ignored_for_normal_new_photo(self):
        data = jpeg_bytes((20, 200, 200))
        digest = hashlib.sha256(data).hexdigest()
        body = self.upload(data, digest, force=True).get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(len(self.saved_files()), 1)


if __name__ == "__main__":
    unittest.main()
