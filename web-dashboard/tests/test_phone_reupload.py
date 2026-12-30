#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔁 USB 손상 파일 재전송 — 서버 API 회귀 테스트

USB 자동 복사로 원본이 손상된 사진 자리에, 아이폰 앱이 보관함의 무손상 원본을 다시 보내 대체하는 기능입니다.

  - GET  /api/phone/reupload-needed?device_id=X → matched(기기 매핑 있음) + search(기기 매핑 없음, 아직 시도 안 함)
  - PUT  /api/phone/upload + X-Reupload-Id: <id>
      · 파일 이름(대소문자 무시)·크기·손상본과 다른 내용(digest != damaged_sha256)·정상본 SHA-256 일치 검증 (실패 409 reupload_*)
      · '이미 받음(already)'·'이미 있는 내용(duplicate)' 규칙을 건너뛰고 저장, phone_uploads 는 replace=True 로 갱신
      · 저장 뒤 라이브 손상본(photos.sha256 = damaged_sha256, missing = 0)을 정리함(reason 'reupload')으로 옮기고
        손상본 photo_history 'replaced' · 새 사진 'reuploaded' 기록, 요청은 uploaded 로 닫음
      · 정리함에서 지운 내용과 같으면 되살리지 않고 duplicate(+deleted) 로 답하며 요청을 dismissed 로 닫음
      · 이미 살아 있는 정상본이 있으면 새 파일 없이 요청만 완료(new_photo_id = 그 사진)
  - POST /api/phone/reupload-report → not_found | failed 기록 (요청은 pending 유지, not_found 기기는 matched 에서 빠짐)
  - tools/seed_reupload_requests.py → confirmed5(5개·asset 6행) / all36(36개) 시드, --dry-run 은 쓰기 없음, 재실행 idempotent

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_reupload.py -v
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
import seed_reupload_requests as seed  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
DEV = "954746AE-5C88-4FE1-92B3-57D87D6F11B2"
DEV2 = "0C1E8004-7656-4C35-9D81-47026F9EB51A"
TAKEN = "2026-06-03T12:35:31+09:00"
DAMAGED_REL = "iPhone_USB_손상의심/00008140/DCIM/105APPLE/IMG_5333.JPG"


def jpeg_bytes(color=(220, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="JPEG")
    return buf.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PhoneReuploadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
            "phone_upload": {"dir": "Pictures", "medium": "TestMedia"},
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1", "model": "", "skip_sensitive": False},
            "photo_stt": {"model": "whisper-large-v3-turbo", "language": "ko"},
        }), encoding="utf-8")
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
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

    # ---- 도우미 ----
    def ensure_schema(self):
        conn = phone_upload._db()
        conn.close()

    def raw_db(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def media_id(self, conn):
        row = conn.execute("SELECT id FROM media WHERE name = 'TestMedia'").fetchone()
        if row is not None:
            return row["id"]
        cur = conn.execute("INSERT INTO media (name, last_mount_path) VALUES ('TestMedia', ?)", (str(self.media),))
        return cur.lastrowid

    def seed_request(self, file_name, size_bytes, taken_at, damaged_sha, *, assets=(), damaged_rel=None,
                     status="pending"):
        """photo_reupload_requests 한 행 (+ photo_reupload_assets 매핑)을 만듭니다. assets: (device_id, asset_id, expected)."""
        self.ensure_schema()
        conn = self.raw_db()
        try:
            cur = conn.execute(
                "INSERT INTO photo_reupload_requests (file_name, size_bytes, taken_at, damaged_sha256, damaged_rel_path, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, ?, '2026-12-31T00:00:00+09:00')",
                (file_name, size_bytes, taken_at, damaged_sha, damaged_rel, status))
            request_id = cur.lastrowid
            for device_id, asset_id, expected in assets:
                conn.execute(
                    "INSERT INTO photo_reupload_assets (request_id, device_id, asset_id, expected_sha256) "
                    "VALUES (?, ?, ?, ?)", (request_id, device_id, asset_id, expected))
            conn.commit()
            return request_id
        finally:
            conn.close()

    def seed_live_photo(self, data, rel_path, *, taken_at="2026-06-03T12:35:31", digest=None):
        """살아 있는(missing = 0) 사진 한 장을 DB 와 매체 폴더에 만듭니다. 반환: photo_id"""
        conn = pix.connect(self.db_path)
        try:
            mid = self.media_id(conn)
            cur = conn.execute("INSERT INTO photos (sha256, size_bytes, taken_at) VALUES (?, ?, ?)",
                               (digest or sha(data), len(data), taken_at))
            photo_id = cur.lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, missing) "
                "VALUES (?, ?, ?, ?, ?, ?, 0)",
                (photo_id, mid, rel_path, Path(rel_path).name, Path(rel_path).suffix.lower(), len(data)))
            conn.commit()
        finally:
            conn.close()
        path = self.media / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return photo_id

    def add_phone_upload(self, device_id, asset_id, digest, rel_path, file_name, size_bytes, created_at=TAKEN):
        self.ensure_schema()
        conn = self.raw_db()
        try:
            conn.execute(
                "INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, created_at, "
                "uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-12-18T01:10:37+09:00')",
                (device_id, asset_id, digest, rel_path, file_name, size_bytes, created_at))
            conn.commit()
        finally:
            conn.close()

    def seed_trashed(self, digest, size_bytes=100):
        """정리함(photo_trash)에서 지운 사진 한 장(복원 안 됨)."""
        conn = pix.connect(self.db_path)
        try:
            mid = self.media_id(conn)
            cur = conn.execute("INSERT INTO photos (sha256, size_bytes, taken_at) VALUES (?, ?, ?)",
                               (digest, size_bytes, "2026-06-03T12:35:31"))
            photo_id = cur.lastrowid
            old_rel = "Pictures/26년도/202606/IMG_5333.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes, missing) "
                "VALUES (?, ?, ?, 'IMG_5333.JPG', '.jpg', ?, 1)", (photo_id, mid, old_rel, size_bytes))
            conn.execute(
                "INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path, "
                "size_bytes, moved_at) VALUES ('20261230-000000-manual', 'manual', ?, ?, ?, ?, ?, ?, '2026-12-30T00:00:00+09:00')",
                (digest, photo_id, mid, old_rel, f"{pix.TRASH_DIR}/20261230-000000-manual/{old_rel}", size_bytes))
            conn.commit()
            return photo_id
        finally:
            conn.close()

    def upload(self, data, asset_id, file_name, *, device=DEV, reupload_id=None, created=TAKEN):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": device,
            "X-Device-Name": "iPhone",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Content-Sha256": sha(data),
        }
        if created:
            headers["X-Created-At"] = created
        if reupload_id is not None:
            headers[phone_upload.REUPLOAD_HEADER] = str(reupload_id)
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def needed(self, device_id):
        resp = self.client.get(f"/api/phone/reupload-needed?device_id={device_id}",
                               headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.get_json()

    def report(self, device_id, request_id, result, message=""):
        return self.client.post("/api/phone/reupload-report",
                                json={"device_id": device_id, "id": request_id, "result": result, "message": message},
                                headers={"Authorization": f"Bearer {TOKEN}"})

    def saved_files(self):
        folder = self.media / "Pictures"
        return sorted(p for p in folder.rglob("*") if p.is_file() and ".incoming" not in p.parts) if folder.is_dir() else []

    def incoming_parts(self):
        folder = self.media / "Pictures" / ".incoming"
        return sorted(folder.glob("*.part")) if folder.is_dir() else []

    def trash_files(self):
        top = self.media / pix.TRASH_DIR
        return sorted(p for p in top.rglob("*") if p.is_file()) if top.is_dir() else []

    def request_row(self, request_id):
        conn = self.raw_db()
        try:
            return conn.execute("SELECT * FROM photo_reupload_requests WHERE id = ?", (request_id,)).fetchone()
        finally:
            conn.close()

    # ---- GET /api/phone/reupload-needed ----
    def test_needed_lists_matched_for_device_and_search_for_unmapped(self):
        normal = jpeg_bytes()
        damaged = jpeg_bytes((1, 2, 3))
        r1 = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                               assets=[(DEV, "LID-1/L0/001", sha(normal))])
        r2 = self.seed_request("IMG_5325.JPG", 123, TAKEN, sha(b"d2"))
        body = self.needed(DEV)
        self.assertEqual([m["id"] for m in body["matched"]], [r1])
        self.assertEqual([s["id"] for s in body["search"]], [r2])
        m = body["matched"][0]
        self.assertEqual(m["file_name"], "IMG_5333.JPG")
        self.assertEqual(m["size_bytes"], len(normal))
        self.assertEqual(m["taken_at"], TAKEN)
        self.assertEqual(m["asset_id"], "LID-1/L0/001")
        self.assertEqual(m["expected_sha256"], sha(normal))
        # 다른 기기: r1 은 이 기기에 매핑이 없으니 search 로 보임 (보관함 검색 대상)
        other = self.needed(DEV2)
        self.assertEqual(other["matched"], [])
        self.assertEqual(sorted(s["id"] for s in other["search"]), sorted([r1, r2]))

    def test_needed_requires_auth_and_device_id(self):
        resp = self.client.get(f"/api/phone/reupload-needed?device_id={DEV}")
        self.assertEqual(resp.status_code, 401)
        resp = self.client.get("/api/phone/reupload-needed", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(resp.status_code, 400)

    # ---- PUT /api/phone/upload + X-Reupload-Id ----
    def test_reupload_upload_replaces_damaged_and_resolves_request(self):
        normal = jpeg_bytes((10, 200, 90))
        damaged = jpeg_bytes((200, 10, 10))
        damaged_pid = self.seed_live_photo(damaged, DAMAGED_REL)
        # 예전 정상본 업로드 기록이 남아 있음 (같은 기기·asset, rel_path 도 있음) → 보통 규칙이면 'already' 로 끝났을 것
        self.add_phone_upload(DEV, "LID-1/L0/001", sha(normal), "Pictures/26년도/202606/old/IMG_5333.JPG",
                              "IMG_5333.JPG", len(normal))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))], damaged_rel=DAMAGED_REL)

        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(body["reupload"], "uploaded")
        self.assertEqual(body["reupload_id"], request_id)
        self.assertTrue(body["path"].startswith("Pictures/26년도/202606/"), body["path"])
        self.assertEqual(len(self.saved_files()), 1)
        self.assertEqual(self.saved_files()[0].read_bytes(), normal)
        self.assertEqual(self.incoming_parts(), [])

        with self.raw_db() as conn:
            up = conn.execute("SELECT sha256, rel_path, file_name, size_bytes FROM phone_uploads "
                              "WHERE device_id = ? AND asset_id = ?", (DEV, "LID-1/L0/001")).fetchone()
            self.assertEqual(up["sha256"], sha(normal))
            self.assertEqual(up["rel_path"], body["path"])
            self.assertEqual(up["size_bytes"], len(normal))

            req = conn.execute("SELECT * FROM photo_reupload_requests WHERE id = ?", (request_id,)).fetchone()
            self.assertEqual(req["status"], "uploaded")
            self.assertEqual(req["new_sha256"], sha(normal))
            self.assertEqual(req["new_rel_path"], body["path"])
            self.assertIsNotNone(req["new_photo_id"])
            self.assertIsNotNone(req["resolved_at"])
            new_pid = req["new_photo_id"]

            # 손상본 → 정리함(reason 'reupload'), missing = 1
            df = conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (damaged_pid,)).fetchone()
            self.assertEqual(df["missing"], 1)
            tr = conn.execute("SELECT batch, reason, sha256, photo_id FROM photo_trash WHERE sha256 = ?",
                              (sha(damaged),)).fetchone()
            self.assertIsNotNone(tr)
            self.assertEqual(tr["reason"], "reupload")
            self.assertTrue(tr["batch"].endswith("-reupload"))
            self.assertEqual(tr["photo_id"], damaged_pid)
            # 파일이 실제로 정리함 폴더로 옮겨짐
            self.assertFalse((self.media / DAMAGED_REL).exists())
            self.assertTrue(any(p.name == "IMG_5333.JPG" and pix.TRASH_DIR in p.parts for p in self.trash_files()))

            # 히스토리 — 손상본 'replaced' · 새 사진 'reuploaded'
            rep = conn.execute("SELECT actor, detail FROM photo_history WHERE photo_id = ? AND event_type = 'replaced'",
                               (damaged_pid,)).fetchone()
            self.assertIsNotNone(rep)
            self.assertEqual(rep["actor"], "iPhone 재전송")
            self.assertIn(f"#{new_pid}", rep["detail"])
            newh = conn.execute("SELECT actor, detail FROM photo_history WHERE photo_id = ? AND event_type = 'reuploaded'",
                                (new_pid,)).fetchone()
            self.assertIsNotNone(newh)
            self.assertEqual(newh["actor"], "iPhone 재전송")
            self.assertIn(f"#{request_id}", newh["detail"])
            self.assertIn(f"#{damaged_pid}", newh["detail"])

        # 이제 이 요청은 목록에서 빠짐
        after = self.needed(DEV)
        self.assertEqual(after["matched"], [])
        self.assertEqual(after["search"], [])

    def test_without_reupload_header_same_asset_is_already(self):
        normal = jpeg_bytes((11, 22, 33))
        damaged = jpeg_bytes((44, 55, 66))
        self.seed_live_photo(damaged, DAMAGED_REL)
        self.add_phone_upload(DEV, "LID-1/L0/001", sha(normal), "Pictures/26년도/202606/old/IMG_5333.JPG",
                              "IMG_5333.JPG", len(normal))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))], damaged_rel=DAMAGED_REL)
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG")   # 헤더 없음
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "already")
        self.assertEqual(self.saved_files(), [])
        self.assertEqual(self.request_row(request_id)["status"], "pending")

    def test_expected_sha_mismatch_is_rejected_and_nothing_changes(self):
        normal = jpeg_bytes((10, 20, 30))
        other = bytes([normal[0] ^ 0xFF if i == 0 else normal[i] for i in range(len(normal))])   # 같은 길이, 다른 내용
        self.assertEqual(len(other), len(normal))
        self.assertNotEqual(sha(other), sha(normal))
        damaged = jpeg_bytes((1, 1, 1))
        damaged_pid = self.seed_live_photo(damaged, DAMAGED_REL)
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))], damaged_rel=DAMAGED_REL)
        resp = self.upload(other, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 409, resp.data)
        body = resp.get_json()
        self.assertEqual(body["code"], "reupload_sha_mismatch")
        self.assertEqual(body["expected_sha256"], sha(normal))
        self.assertEqual(body["got_sha256"], sha(other))
        self.assertEqual(self.saved_files(), [])
        self.assertEqual(self.incoming_parts(), [])
        self.assertEqual(self.request_row(request_id)["status"], "pending")
        self.assertEqual((self.media / DAMAGED_REL).read_bytes(), damaged)
        with self.raw_db() as conn:
            self.assertEqual(conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (damaged_pid,)).fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT 1 FROM phone_uploads WHERE device_id = ?", (DEV,)).fetchone())

    def test_size_mismatch_is_rejected(self):
        normal = jpeg_bytes((10, 20, 30))
        damaged = jpeg_bytes((1, 1, 1))
        request_id = self.seed_request("IMG_5333.JPG", len(normal) + 10, TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "reupload_size_mismatch")
        self.assertEqual(self.saved_files(), [])
        self.assertEqual(self.request_row(request_id)["status"], "pending")

    def test_name_mismatch_is_rejected(self):
        normal = jpeg_bytes((10, 20, 30))
        damaged = jpeg_bytes((1, 1, 1))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        resp = self.upload(normal, "LID-1/L0/001", "IMG_9999.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "reupload_name_mismatch")
        self.assertEqual(self.saved_files(), [])

    def test_damaged_content_is_rejected(self):
        damaged = jpeg_bytes((1, 1, 1))
        request_id = self.seed_request("IMG_5333.JPG", len(damaged), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(jpeg_bytes((9, 9, 9))))])
        resp = self.upload(damaged, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "reupload_damaged")
        self.assertEqual(self.saved_files(), [])

    def test_name_match_is_case_insensitive(self):
        normal = jpeg_bytes((10, 20, 30))
        damaged = jpeg_bytes((1, 1, 1))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        resp = self.upload(normal, "LID-1/L0/001", "img_5333.jpg", reupload_id=request_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.get_json()["status"], "saved")

    def test_unknown_and_done_request_are_409(self):
        normal = jpeg_bytes((10, 20, 30))
        damaged = jpeg_bytes((1, 1, 1))
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=99999)
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["code"], "reupload_unknown")

        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        first = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(first.status_code, 200)
        again = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.get_json()["code"], "reupload_done")
        self.assertEqual(again.get_json()["status"], "uploaded")

    def test_bad_reupload_header_is_400(self):
        normal = jpeg_bytes((10, 20, 30))
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id="abc")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "reupload_bad_id")

    def test_search_style_request_without_expected_sha_accepts_non_damaged_content(self):
        """정상본 SHA-256 을 모르는 31개 — 이름·크기 일치 + 손상본과 다른 내용이면 저장합니다 (요청 촬영 시각으로 폴더 결정)."""
        normal = jpeg_bytes((77, 88, 99))
        damaged = jpeg_bytes((5, 6, 7))
        request_id = self.seed_request("IMG_8078.JPG", len(normal), "2026-12-08T17:53:23+09:00", sha(damaged))
        resp = self.upload(normal, "LID-FOUND/L0/001", "IMG_8078.JPG", reupload_id=request_id, created=None)
        self.assertEqual(resp.status_code, 200, resp.data)
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertTrue(body["path"].startswith("Pictures/26년도/202612/"), body["path"])
        req = self.request_row(request_id)
        self.assertEqual(req["status"], "uploaded")
        self.assertEqual(req["new_sha256"], sha(normal))
        with self.raw_db() as conn:
            up = conn.execute("SELECT sha256, rel_path FROM phone_uploads WHERE device_id = ? AND asset_id = ?",
                              (DEV, "LID-FOUND/L0/001")).fetchone()
            self.assertEqual(up["sha256"], sha(normal))
            self.assertEqual(up["rel_path"], body["path"])
            photo = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (sha(normal),)).fetchone()
            self.assertEqual(req["new_photo_id"], photo["id"])

    def test_live_copy_already_on_server_resolves_without_new_file(self):
        normal = jpeg_bytes((33, 44, 55))
        damaged = jpeg_bytes((66, 77, 88))
        damaged_pid = self.seed_live_photo(damaged, DAMAGED_REL)
        live_pid = self.seed_live_photo(normal, "Pictures/26년도/202606/IMG_5333_copy.JPG")
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(damaged), damaged_rel=DAMAGED_REL)
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(body["reupload"], "uploaded")
        self.assertEqual(body["path"], "Pictures/26년도/202606/IMG_5333_copy.JPG")
        self.assertEqual(self.saved_files(), [self.media / "Pictures/26년도/202606/IMG_5333_copy.JPG"])
        req = self.request_row(request_id)
        self.assertEqual(req["status"], "uploaded")
        self.assertEqual(req["new_photo_id"], live_pid)
        with self.raw_db() as conn:
            self.assertEqual(conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (damaged_pid,)).fetchone()[0], 1)
            hist = conn.execute("SELECT detail FROM photo_history WHERE photo_id = ? AND event_type = 'reuploaded'",
                                (live_pid,)).fetchone()
            self.assertIsNotNone(hist)

    def test_content_deleted_in_trash_is_not_revived_and_request_is_dismissed(self):
        normal = jpeg_bytes((12, 34, 56))
        self.seed_trashed(sha(normal), len(normal))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(jpeg_bytes((1, 2, 3))),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        body = resp.get_json()
        self.assertEqual(body["status"], "duplicate")
        self.assertTrue(body.get("deleted"))
        self.assertEqual(body.get("reason"), "photo_trash")
        self.assertEqual(body.get("code"), "reupload_dismissed")
        self.assertEqual(self.saved_files(), [])
        self.assertEqual(self.request_row(request_id)["status"], "dismissed")

    def test_damaged_already_gone_only_resolves_request(self):
        """손상본이 이미 라이브에 없으면(backup_deleted 에만) 파일 정리는 없이 요청만 완료합니다."""
        normal = jpeg_bytes((5, 10, 15))
        request_id = self.seed_request("IMG_5333.JPG", len(normal), TAKEN, sha(jpeg_bytes((7, 7, 7))),
                                       assets=[(DEV, "LID-1/L0/001", sha(normal))])
        resp = self.upload(normal, "LID-1/L0/001", "IMG_5333.JPG", reupload_id=request_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.get_json()["status"], "saved")
        req = self.request_row(request_id)
        self.assertEqual(req["status"], "uploaded")
        self.assertIsNotNone(req["new_photo_id"])
        self.assertEqual(self.trash_files(), [])

    # ---- POST /api/phone/reupload-report ----
    def test_report_not_found_hides_matched_for_that_device_only(self):
        damaged = jpeg_bytes((1, 2, 3))
        request_id = self.seed_request(
            "IMG_5333.JPG", 1000, TAKEN, sha(damaged),
            assets=[(DEV, "LID-1/L0/001", "a" * 64), (DEV2, "LID-2/L0/001", "a" * 64)])
        self.assertEqual(len(self.needed(DEV)["matched"]), 1)
        resp = self.report(DEV, request_id, "not_found", "보관함에 없음")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.get_json()["ok"])
        self.assertEqual(resp.get_json()["status"], "pending")
        self.assertEqual(self.needed(DEV)["matched"], [])
        self.assertEqual([m["id"] for m in self.needed(DEV2)["matched"]], [request_id])
        self.assertEqual(self.request_row(request_id)["status"], "pending")
        with self.raw_db() as conn:
            miss = conn.execute("SELECT result, message FROM photo_reupload_misses WHERE request_id = ? AND device_id = ?",
                                (request_id, DEV)).fetchone()
            self.assertEqual(miss["result"], "not_found")
            self.assertEqual(miss["message"], "보관함에 없음")

    def test_report_failed_keeps_request_retryable_and_search_excludes_attempted(self):
        damaged = jpeg_bytes((1, 2, 3))
        r1 = self.seed_request("IMG_5333.JPG", 1000, TAKEN, sha(damaged),
                               assets=[(DEV, "LID-1/L0/001", "a" * 64)])
        r2 = self.seed_request("IMG_5325.JPG", 2000, TAKEN, sha(b"d2"))
        resp = self.report(DEV, r1, "failed", "내보내기 실패")
        self.assertEqual(resp.status_code, 200)
        # failed 인 기기 매핑 요청은 다시 시도할 수 있게 matched 에 남음
        self.assertEqual([m["id"] for m in self.needed(DEV)["matched"]], [r1])
        # 아직 시도하지 않은 search 요청(r2)은 그대로 보임
        self.assertEqual([s["id"] for s in self.needed(DEV)["search"]], [r2])
        # search 요청(r2)을 보고하면 어떤 miss(not_found·failed)든 이 기기에서는 다시 뜨지 않음 (요청은 pending 유지)
        self.assertEqual(self.report(DEV, r2, "not_found", "보관함에 없음").status_code, 200)
        self.assertEqual(self.needed(DEV)["search"], [])
        self.assertEqual(self.request_row(r2)["status"], "pending")
        self.assertEqual([s["id"] for s in self.needed(DEV2)["search"]], sorted([r1, r2]))
        # 같은 요청·기기에 다시 보고하면 마지막 결과로 갱신 (행은 하나)
        self.report(DEV, r1, "not_found", "이제 없음")
        self.assertEqual(self.needed(DEV)["matched"], [])
        with self.raw_db() as conn:
            rows = conn.execute("SELECT result FROM photo_reupload_misses WHERE request_id = ? AND device_id = ?",
                                (r1, DEV)).fetchall()
            self.assertEqual([r["result"] for r in rows], ["not_found"])

    def test_report_validation_and_resolved_request(self):
        resp = self.report(DEV, 12345, "not_found")
        self.assertEqual(resp.status_code, 404)
        damaged = jpeg_bytes((1, 2, 3))
        request_id = self.seed_request("IMG_5333.JPG", 1000, TAKEN, sha(damaged), status="uploaded")
        resp = self.report(DEV, request_id, "not_found")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "uploaded")
        with self.raw_db() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM photo_reupload_misses WHERE request_id = ?",
                                           (request_id,)).fetchone())
        request_id = self.seed_request("X.JPG", 1, TAKEN, "b" * 64)
        resp = self.report(DEV, request_id, "bogus")
        self.assertEqual(resp.status_code, 400)

    # ---- 시드 스크립트 ----
    def test_seed_script_confirmed5_all36_dry_run_and_idempotent(self):
        # phone_uploads 에 확정 5개 중 하나(IMG_5330.MOV)의 예전 정상본 업로드 기록이 있다고 가정
        self.ensure_schema()
        damaged_sha = next(m[3] for m in seed.MANIFEST if m[0] == "IMG_5330.MOV")
        self.seed_live_photo(b"damaged IMG_5330 payload", "iPhone_USB_손상의심/00008140/DCIM/105APPLE/IMG_5330.MOV",
                             digest=damaged_sha)
        conn = self.raw_db()
        conn.execute(
            "INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, created_at, uploaded_at) "
            "VALUES (?, ?, ?, NULL, 'IMG_5330.MOV', 23454055, '2026-06-03T12:35:31+09:00', '2026-12-18T00:44:40+09:00')",
            (DEV, "0A078AC1-C551-4C39-B8D1-155754616782/L0/001", "bfb454f7fe2e17249304ec251e1e4bc8582a2a48ec30a4d5e6d8a1580475142e"))
        conn.commit()
        conn.close()

        args = ["--config", str(self.config), "--db", str(self.db_path)]
        self.assertEqual(seed.main(["--dry-run", "--mode", "confirmed5", *args]), 0)
        with self.raw_db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_requests").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_assets").fetchone()[0], 0)

        self.assertEqual(seed.main(["--mode", "confirmed5", *args]), 0)
        with self.raw_db() as c:
            reqs = c.execute("SELECT * FROM photo_reupload_requests ORDER BY id").fetchall()
            self.assertEqual(len(reqs), 5)
            self.assertEqual({r["file_name"] for r in reqs}, seed.CONFIRMED_FILES)
            self.assertTrue(all(r["status"] == "pending" for r in reqs))
            self.assertTrue(all(r["damaged_sha256"] and len(r["damaged_sha256"]) == 64 for r in reqs))
            assets = c.execute("SELECT * FROM photo_reupload_assets").fetchall()
            self.assertEqual(len(assets), 6)
            jpg = next(r for r in reqs if r["file_name"] == "IMG_5325.JPG")
            jpg_assets = c.execute("SELECT device_id, asset_id, expected_sha256 FROM photo_reupload_assets "
                                   "WHERE request_id = ? ORDER BY device_id", (jpg["id"],)).fetchall()
            self.assertEqual([a["device_id"] for a in jpg_assets], [DEV2, DEV])   # 0C1E… < 9547… (문자열 정렬)
            self.assertEqual({a["expected_sha256"] for a in jpg_assets},
                             {"afce90c0846d0914c9e44e6f52cdd095948b7db2a5c3602a572ddd1960cc92a0"})
            mov = next(r for r in reqs if r["file_name"] == "IMG_5330.MOV")
            self.assertEqual(mov["damaged_rel_path"], "iPhone_USB_손상의심/00008140/DCIM/105APPLE/IMG_5330.MOV")
            self.assertEqual(mov["size_bytes"], 23454055)
            self.assertEqual(mov["taken_at"], "2026-06-03T12:35:31+09:00")

        # 다시 돌려도 중복 없음
        self.assertEqual(seed.main(["--mode", "confirmed5", *args]), 0)
        with self.raw_db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_requests").fetchone()[0], 5)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_assets").fetchone()[0], 6)

        # all36 — 31개 추가 (매핑은 그대로 6행: phone_uploads 매칭도 같은 행)
        self.assertEqual(seed.main(["--mode", "all36", *args]), 0)
        with self.raw_db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_requests").fetchone()[0], 36)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM photo_reupload_assets").fetchone()[0], 6)
            unmapped = c.execute(
                "SELECT COUNT(*) FROM photo_reupload_requests r WHERE NOT EXISTS "
                "(SELECT 1 FROM photo_reupload_assets a WHERE a.request_id = r.id)").fetchone()[0]
            self.assertEqual(unmapped, 31)


if __name__ == "__main__":
    unittest.main()
