#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖥️ PC 외장하드 업로더용 sha256 대조(check-hashes) · 웹 드래그&드롭 업로드(/api/photos/upload) 회귀 테스트

POST /api/phone/check-hashes (기기 토큰 Bearer)
  - 토큰이 없거나 틀리면 401, 서버 토큰 미설정 503
  - body {"hashes": [...]}: 최대 1,000개 배치(초과 400), 잘못된 값은 무시, 대소문자·공백 정규화
  - uploaded(photos 인덱스 · phone_uploads 저장 기록) / deleted(photo_trash restored_at IS NULL) 분류
    · 복원된(restored_at) 사진은 deleted 가 아님, 영구 삭제(purged_at) 기록은 계속 deleted
    · 정리함 사진은 photos 행(missing=1)이 남아 있어도 deleted 로 분류 (두 목록은 겹치지 않음)
  - 응답에는 해시만 있고 경로·파일 이름·민감/숨김 같은 메타데이터가 전혀 없음

POST /api/photos/upload (관리자 세션 + CSRF)
  - 비로그인 401 login_required, 로그인한 비관리자 403 admin_required
  - 교차 출처 403 csrf_failed, 잘못된 X-CSRF-Token 403 csrf_failed, 같은 출처 + 올바른 토큰 200
  - 단일/다중 multipart 파일 → saved / duplicate / deleted(photo_trash 차단) / error 결과와 summary
  - 확장자·빈 파일·크기 제한, 같은 요청 안의 같은 내용은 한 번만 저장
  - photo_trash 사진은 파일을 저장하지 않음, 중복은 파일을 더 늘리지 않음

실행: python3 -m unittest discover -s web-dashboard/tests -p test_check_hashes_and_web_upload.py -v
"""

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import csrf  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
CSRF_TOKEN = "c" * 43
SAME_ORIGIN = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}
BATCH = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin", "X-CSRF-Token": CSRF_TOKEN}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path),
                            "media": [{"name": "SSD", "path": str(self.media), "allow_root_filesystem": True}]},
            "phone_upload": {"dir": "iPhone", "medium": "SSD"},
        }), encoding="utf-8")
        phone_upload._schema_done.clear()
        self.addCleanup(phone_upload._schema_done.clear)
        self.after_saved = mock.Mock()
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
            mock.patch.object(upload_pause, "STORE_FILE", self.root / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", self.root / "overflow.json"),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(phone_upload, "_after_upload_saved", self.after_saved),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(iphone_usb, "_is_running", return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()

    # ---- DB 도우미 ----
    def sql(self, statement, params=(), *, creates=()):
        with sqlite3.connect(self.db_path) as conn:
            for ddl in creates:
                conn.execute(ddl)
            conn.execute(statement, params)
            conn.commit()

    def add_photo(self, digest, *, sensitive=False, hidden=False, rel_path="Photos/secret/IMG_0001.JPG"):
        self.sql("CREATE TABLE IF NOT EXISTS photos (id INTEGER PRIMARY KEY, sha256 TEXT)")
        self.sql("CREATE TABLE IF NOT EXISTS photo_flags (sha256 TEXT PRIMARY KEY, sensitive INTEGER, hidden INTEGER)")
        self.sql("INSERT INTO photos (sha256) VALUES (?)", (digest,))
        if sensitive or hidden:
            self.sql("INSERT OR REPLACE INTO photo_flags (sha256, sensitive, hidden) VALUES (?, ?, ?)",
                     (digest, 1 if sensitive else 0, 1 if hidden else 0))

    def add_trash(self, digest, *, restored_at=None, purged_at=None):
        self.sql("CREATE TABLE IF NOT EXISTS photo_trash (sha256 TEXT, restored_at TEXT, purged_at TEXT)")
        self.sql("INSERT INTO photo_trash (sha256, restored_at, purged_at) VALUES (?, ?, ?)",
                 (digest, restored_at, purged_at))

    def add_phone_upload(self, digest, *, rel_path="iPhone/26년도/202612/IMG_1.JPG"):
        conn = phone_upload._db()   # phone_uploads 스키마를 만듭니다
        conn.close()
        self.sql("INSERT INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, size_bytes, uploaded_at) "
                 "VALUES ('iphone', ?, ?, ?, 'IMG_1.JPG', 10, '2026-12-24T10:00:00')",
                 ("asset-" + digest[:8], digest, rel_path))

    # ---- 세션 도우미 ----
    def admin(self, on=True):
        login_viewer(self.client)
        with self.client.session_transaction() as sess:
            sess[csrf.CSRF_SESSION_KEY] = CSRF_TOKEN
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess["role"] = "admin"
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)
                sess["role"] = "user"

    def media_files(self):
        return sorted(p for p in self.media.rglob("*") if p.is_file())

    def check(self, hashes, headers=None):
        hdrs = {"Authorization": f"Bearer {TOKEN}"}
        if headers:
            hdrs.update(headers)
        return self.client.post("/api/phone/check-hashes", json={"hashes": hashes}, headers=hdrs)

    def upload(self, files, headers=None):
        """files: [(bytes, filename), ...] → 'files' 필드로 멀티파트 전송."""
        data = {"files": [(io.BytesIO(raw), name) for raw, name in files]}
        hdrs = dict(BATCH)
        if headers is not None:
            hdrs = headers
        return self.client.post("/api/photos/upload", data=data, content_type="multipart/form-data",
                                headers=hdrs, environ_base={"REMOTE_ADDR": "127.0.0.1"})


class CheckHashesTest(_Base):
    # ---- 1. 인증 ----
    def test_requires_device_token_401(self):
        resp = self.client.post("/api/phone/check-hashes", json={"hashes": []})
        self.assertEqual(resp.status_code, 401)
        resp = self.client.post("/api/phone/check-hashes", json={"hashes": []},
                                headers={"Authorization": "Bearer wrong-token-000000"})
        self.assertEqual(resp.status_code, 401)

    def test_503_when_server_token_missing(self):
        with mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": ""}):
            resp = self.client.post("/api/phone/check-hashes", json={"hashes": []},
                                    headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(resp.status_code, 503)

    def test_requires_hashes_list_400(self):
        for body in ({}, {"hashes": "abc"}, {"hashes": None}, []):
            resp = self.client.post("/api/phone/check-hashes", json=body,
                                    headers={"Authorization": f"Bearer {TOKEN}"})
            self.assertEqual(resp.status_code, 400, body)

    # ---- 2. 배치 한도 ----
    def test_batch_limit_1000(self):
        hashes_1000 = [sha(f"h-{i}".encode()) for i in range(1000)]
        resp = self.check(hashes_1000)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"uploaded": [], "deleted": []})
        resp = self.check(hashes_1000 + [sha(b"over-limit")])
        self.assertEqual(resp.status_code, 400)

    # ---- 3. 분류 ----
    def test_classifies_uploaded_deleted_and_unknown(self):
        uploaded = sha(b"uploaded-photo")
        via_phone = sha(b"phone-uploaded-photo")
        deleted = sha(b"deleted-photo")
        restored = sha(b"restored-photo")
        purged = sha(b"purged-photo")
        unknown = sha(b"unknown-photo")
        self.add_photo(uploaded)
        self.add_phone_upload(via_phone)
        self.add_trash(deleted)
        self.add_photo(restored)
        self.add_trash(restored, restored_at="2026-12-24T10:00:00")
        self.add_photo(purged)
        self.add_trash(purged, restored_at=None, purged_at="2026-12-24T09:00:00")
        order = [unknown, deleted, uploaded, restored, via_phone, purged]
        data = self.check(order).get_json()
        self.assertEqual(set(data), {"uploaded", "deleted"})
        self.assertEqual(data["uploaded"], [uploaded, restored, via_phone])
        self.assertEqual(data["deleted"], [deleted, purged])
        self.assertNotIn(unknown, data["uploaded"] + data["deleted"])

    def test_trashed_photo_with_leftover_photos_row_is_deleted_only(self):
        """정리함에 옮긴 사진은 photos 행(missing=1)이 남아 있지만 '서버에서 지운 사진'으로 분류합니다."""
        digest = sha(b"trashed-but-indexed")
        self.add_photo(digest)
        self.add_trash(digest)
        data = self.check([digest]).get_json()
        self.assertEqual(data["deleted"], [digest])
        self.assertEqual(data["uploaded"], [])

    def test_normalizes_case_and_whitespace_and_ignores_invalid(self):
        digest = sha(b"case-test")
        self.add_photo(digest)
        data = self.check(["  " + digest.upper() + " ", "not-a-hash", "", None, 123, digest]).get_json()
        self.assertEqual(data["uploaded"], [digest])
        self.assertEqual(data["deleted"], [])

    def test_empty_list_ok(self):
        self.assertEqual(self.check([]).get_json(), {"uploaded": [], "deleted": []})

    # ---- 4. 민감·숨김 사진 메타데이터 비노출 ----
    def test_never_exposes_paths_names_or_sensitive_metadata(self):
        sensitive = sha(b"sensitive-secret-photo")
        hidden = sha(b"hidden-secret-photo")
        self.add_photo(sensitive, sensitive=True)
        self.add_photo(hidden, hidden=True)
        resp = self.check([sensitive, hidden])
        text = resp.get_data(as_text=True)
        data = resp.get_json()
        self.assertEqual(set(data), {"uploaded", "deleted"})
        self.assertEqual(data["uploaded"], [sensitive, hidden])
        for forbidden in ("Photos", "secret", "IMG_0001", "sensitive", "hidden", "rel_path", "file_name", "taken_at"):
            self.assertNotIn(forbidden, text)
        for item in data["uploaded"] + data["deleted"]:
            self.assertRegex(item, r"^[0-9a-f]{64}$")


class WebUploadTest(_Base):
    def setUp(self):
        super().setUp()
        self.admin(True)

    # ---- 1. 권한 · CSRF ----
    def test_anonymous_gets_401_login_required(self):
        anon = dashboard_app.app.test_client()
        resp = anon.post("/api/photos/upload", data={"files": [(io.BytesIO(b"x"), "a.jpg")]},
                         content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

    def test_non_admin_gets_403_admin_required(self):
        self.admin(False)
        resp = self.upload([(b"non-admin-photo", "a.jpg")])
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data["code"], "admin_required")
        self.assertEqual(data["error"], ADMIN_ERROR)
        self.assertEqual(self.media_files(), [])

    def test_cross_site_request_rejected_csrf(self):
        resp = self.upload([(b"csrf-photo", "a.jpg")],
                           headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        self.assertEqual(self.media_files(), [])

    def test_wrong_csrf_token_rejected(self):
        resp = self.upload([(b"csrf-photo", "a.jpg")],
                           headers={**SAME_ORIGIN, "X-CSRF-Token": "wrong-token"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        self.assertEqual(self.media_files(), [])

    def test_admin_same_origin_with_csrf_token_ok(self):
        resp = self.upload([(b"ok-photo", "a.jpg")])
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["summary"]["saved"], 1)

    # ---- 2. 저장 · 분류 ----
    def test_single_file_saved_to_pictures_folder_and_indexed(self):
        raw = b"brand-new-web-photo-bytes"
        resp = self.upload([(raw, "IMG_1234.JPG")])
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"], {"saved": 1, "duplicate": 0, "deleted": 0, "error": 0})
        result = data["results"][0]
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["name"], "IMG_1234.JPG")
        self.assertEqual(result["sha256"], sha(raw))
        files = self.media_files()
        self.assertEqual(len(files), 1)
        # pictures_folder: <dir>/<YY>년도/<YYYYMM>/ — 지금 달 기준 (EXIF 없음)
        ym = time.strftime("%Y%m")
        self.assertEqual(files[0].parent, self.media / "iPhone" / f"{time.strftime('%y')}년도" / ym)
        self.assertEqual(files[0].read_bytes(), raw)
        # 인덱싱·Porter 건네기(공용 파이프라인)가 불렸는지 — 상대 경로가 매체 기준
        self.after_saved.assert_called_once()
        conn, root, rel = self.after_saved.call_args[0]
        self.assertEqual(Path(root).resolve(), self.media.resolve())
        self.assertTrue((Path(root) / rel).is_file())

    def test_multiple_files_mixed_results(self):
        dup = b"already-on-server"
        trashed = b"deleted-in-trash"
        self.add_photo(sha(dup))
        self.add_trash(sha(trashed))
        resp = self.upload([
            (b"new-one", "new1.jpg"),
            (dup, "dup.jpg"),
            (trashed, "gone.jpg"),
            (b"text-file", "notes.txt"),
            (b"", "empty.jpg"),
            (b"new-two", "new2.PNG"),
        ])
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["summary"], {"saved": 2, "duplicate": 1, "deleted": 1, "error": 2})
        by_name = {r["name"]: r for r in data["results"]}
        self.assertEqual(by_name["new1.jpg"]["status"], "saved")
        self.assertEqual(by_name["new2.PNG"]["status"], "saved")   # 대문자 확장자 허용
        self.assertEqual(by_name["dup.jpg"]["status"], "duplicate")
        self.assertEqual(by_name["gone.jpg"]["status"], "deleted")
        self.assertEqual(by_name["gone.jpg"]["reason"], "photo_trash")
        self.assertEqual(by_name["notes.txt"]["status"], "error")
        self.assertEqual(by_name["empty.jpg"]["status"], "error")
        # 저장된 것은 새 파일 2개뿐 — 중복·삭제 차단 파일은 디스크에 쓰이지 않음
        self.assertEqual(sorted(p.read_bytes() for p in self.media_files()), sorted([b"new-one", b"new-two"]))
        self.assertEqual(self.after_saved.call_count, 2)

    def test_duplicate_within_same_request_saved_once(self):
        raw = b"same-photo-twice"
        resp = self.upload([(raw, "a.jpg"), (raw, "b.jpg")])
        data = resp.get_json()
        self.assertEqual(data["summary"]["saved"], 1)
        self.assertEqual(data["summary"]["duplicate"], 1)
        self.assertEqual(len(self.media_files()), 1)

    def test_photo_saved_via_phone_upload_counts_as_duplicate(self):
        raw = b"phone-uploaded-photo"
        self.add_phone_upload(sha(raw))
        resp = self.upload([(raw, "again.jpg")])
        data = resp.get_json()
        self.assertEqual(data["results"][0]["status"], "duplicate")
        self.assertEqual(self.media_files(), [])

    def test_restored_trash_photo_can_be_saved_again(self):
        raw = b"restored-web-photo"
        self.add_trash(sha(raw), restored_at="2026-12-24T09:00:00")
        resp = self.upload([(raw, "back.jpg")])
        self.assertEqual(resp.get_json()["results"][0]["status"], "saved")
        self.assertEqual(len(self.media_files()), 1)

    def test_single_file_field_also_accepted(self):
        resp = self.client.post("/api/photos/upload",
                                data={"file": (io.BytesIO(b"single-field"), "one.jpg")},
                                content_type="multipart/form-data", headers=dict(BATCH),
                                environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["summary"]["saved"], 1)

    # ---- 3. 검증 ----
    def test_no_files_400(self):
        resp = self.client.post("/api/photos/upload", data={}, content_type="multipart/form-data",
                                headers=dict(BATCH))
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/photos/upload", json={"files": []}, headers=dict(BATCH))
        self.assertEqual(resp.status_code, 400)

    def test_too_many_files_400(self):
        count = phone_upload.WEB_UPLOAD_MAX_FILES + 1
        resp = self.upload([(f"p-{i}".encode(), f"p{i}.jpg") for i in range(count)])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.media_files(), [])

    def test_oversize_file_rejected(self):
        with mock.patch.object(phone_upload, "WEB_UPLOAD_MAX_FILE_BYTES", 10):
            resp = self.upload([(b"0123456789ABCDEF", "big.jpg")])
        self.assertEqual(resp.status_code, 200)
        result = resp.get_json()["results"][0]
        self.assertEqual(result["status"], "error")
        self.assertIn("너무 큽니다", result["error"])
        self.assertEqual(self.media_files(), [])

    def test_total_request_too_large_413(self):
        with mock.patch.object(phone_upload, "WEB_UPLOAD_MAX_TOTAL_BYTES", 5):
            resp = self.upload([(b"0123456789", "a.jpg")])
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(self.media_files(), [])

    def test_upload_paused_503(self):
        pause_file = self.root / "upload_pause.json"
        pause_file.write_text(json.dumps({"paused": True, "until": time.time() + 600}), encoding="utf-8")
        resp = self.upload([(b"paused-photo", "a.jpg")])
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(self.media_files(), [])

    def test_deleted_trash_photo_not_saved_on_disk(self):
        raw = b"very-deleted-photo"
        self.add_trash(sha(raw))
        resp = self.upload([(raw, "old.jpg")])
        result = resp.get_json()["results"][0]
        self.assertEqual(result["status"], "deleted")
        self.assertIsNone(result.get("error"))
        self.assertEqual(self.media_files(), [])
        self.after_saved.assert_not_called()

    # ---- 4. UI (관리자 전용 표시) ----
    def test_ui_visible_to_admin_only(self):
        from flask import render_template, session

        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template("dashboard.html", server_git={}, current_user={"username": "boss"},
                                       is_admin_user=is_admin)

        admin_html = render(True)
        user_html = render(False)
        for needle in ('id="photoUploadBtn"', 'id="photoUploadOverlay"', 'id="photoUploadInput"',
                       'id="photoUploadPanel"', 'photo_upload_drop.js', 'id="phonePairingCode"'):
            self.assertIn(needle, admin_html, needle)
            self.assertNotIn(needle, user_html, needle)
        script = (WEB_DASHBOARD_DIR / "static" / "photo_upload_drop.js").read_text("utf-8")
        self.assertIn("/api/photos/upload", script)
        self.assertIn("X-CSRF-Token", script)
        self.assertIn("신규 저장", script)
        self.assertIn("중복 스킵", script)
        self.assertIn("서버에서 삭제된 사진 제외", script)


if __name__ == "__main__":
    unittest.main()
