#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ 원본 파일명 동기화 회귀 테스트 — POST /api/phone/sync-filenames

- 기기 토큰(Bearer PHONE_UPLOAD_TOKEN) 전용: 토큰 없이/틀리면 401, 로그인 세션만으로는 통과하지 않음.
- 카메라 기본 이름(IMG_1234.JPG)뿐인 파일만 아이폰 원본 파일 이름으로 바꾸고
  · 실파일 이름 변경 + photo_files.rel_path·file_name 갱신 (+ changed_at)
  · photo_history 에 renamed 이벤트(sha256 포함)
  · phone_uploads.file_name·rel_path 동기화
  · 사진 id·내용은 그대로 (같은 사진으로 이어진다)
- 사용자 이름이 붙은 파일(IMG_6861_지스타치킨.JPG 등)은 절대 건드리지 않음(skipped_custom).
- 경로 이탈(../, /, \\), 금지 문자, 확장자 불일치, 빈 이름은 거부(skipped_invalid) — 폴더 밖으로 나가지 않음.
- 같은 폴더에 같은 이름의 파일이 이미 있으면 덮어쓰지 않고 건너뜀(skipped_conflict).
- 민감·숨김 사진은 실제로 바꾸되 응답 details 에 경로·파일 이름을 넣지 않음.
- 잘못된 요청(400)·500건 초과(400)·업로드 일시 중지(503).

실행: python3 -m unittest discover -s web-dashboard/tests -p test_sync_filenames.py -v
"""

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_index as pix  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
DEVICE = "device-abc-123"


class SyncFilenamesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "ssd"
        (self.root / "Pictures").mkdir(parents=True)
        self.db_path = self.tmp / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path,
                    "sensitive_until_year": 2015}
        config = self.tmp / "config.json"
        config.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path),
                            "media": [{"name": "SSD", "path": str(self.root), "allow_root_filesystem": True}]},
            "phone_upload": {"dir": "Pictures", "medium": "SSD"},
        }), encoding="utf-8")

        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        conn.commit()
        conn.close()
        phone_upload._schema_done.clear()
        self.addCleanup(phone_upload._schema_done.clear)

        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(pix, "check_medium", return_value=(True, None, {})),
            mock.patch.object(pix, "AUTO_LOG_PATH", self.tmp / "auto.log"),
            mock.patch.object(upload_pause, "STORE_FILE", self.tmp / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", self.tmp / "overflow.json"),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN, "DASHBOARD_LOCAL_MODE": "1"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        upload_pause.set_paused(False)
        self.addCleanup(upload_pause.set_paused, False)

        self.client = dashboard_app.app.test_client()
        self._n = 0

    # ---- 도우미 ----

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def auth(self, token=TOKEN):
        return {"Authorization": f"Bearer {token}"} if token else {}

    def add_photo(self, name, directory="Pictures/26년도/202612", content=None, *, missing=0):
        """파일 + photos·photo_files 행을 만듭니다 → (photo_id, file_id, sha256, rel_path)."""
        self._n += 1
        rel = f"{directory}/{name}"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        content = content if content is not None else f"photo-bytes-{self._n}-{name}".encode("utf-8")
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        conn = self.db()
        try:
            row = conn.execute("SELECT id FROM photos WHERE sha256 = ?", (digest,)).fetchone()
            if row:
                pid = row["id"]
            else:
                pid = conn.execute(
                    "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at) "
                    "VALUES (?, ?, 'JPEG', 'image', '2026-12-24T10:00:00')", (digest, len(content))).lastrowid
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                "VALUES (?, 1, ?, ?, ?, ?)", (pid, rel, name, len(content), missing)).lastrowid
            conn.commit()
            return pid, fid, digest, rel
        finally:
            conn.close()

    def upload(self, digest, file_name, *, rel_path=None, asset_id=None, device_id=DEVICE):
        conn = self.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name, "
                "size_bytes, created_at, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (device_id, asset_id or f"asset-{digest[:8]}-{self._n}", digest, rel_path, file_name, 1,
                 "2026-12-24T10:00:00", pix.now_iso()))
            conn.commit()
        finally:
            conn.close()

    def sync(self, items, headers=None):
        return self.client.post("/api/phone/sync-filenames", json={"items": items},
                                headers=headers if headers is not None else self.auth())

    def file_row(self, file_id):
        conn = self.db()
        try:
            return conn.execute("SELECT * FROM photo_files WHERE id = ?", (file_id,)).fetchone()
        finally:
            conn.close()

    def upload_rows(self, digest):
        conn = self.db()
        try:
            return conn.execute("SELECT * FROM phone_uploads WHERE sha256 = ?", (digest,)).fetchall()
        finally:
            conn.close()

    def renamed_history(self, digest):
        conn = self.db()
        try:
            return conn.execute(
                "SELECT * FROM photo_history WHERE sha256 = ? AND event_type = 'renamed'", (digest,)).fetchall()
        finally:
            conn.close()

    # ---- 1. 인증·요청 검증 ----

    def test_requires_device_token(self):
        pid, fid, digest, rel = self.add_photo("IMG_0001.JPG")
        self.upload(digest, "IMG_0001.JPG")
        body = {"items": [{"sha256": digest, "file_name": "20261224_Photo.jpg"}]}
        self.assertEqual(self.client.post("/api/phone/sync-filenames", json=body).status_code, 401)
        self.assertEqual(self.client.post("/api/phone/sync-filenames", json=body,
                                          headers=self.auth("wrong-token")).status_code, 401)
        # 로그인 세션만으로는 통과하지 않음
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
        self.assertEqual(self.client.post("/api/phone/sync-filenames", json=body).status_code, 401)
        self.assertTrue((self.root / rel).is_file())   # 아무것도 바뀌지 않음

    def test_device_token_is_csrf_exempt_and_validation(self):
        evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
        resp = self.client.post("/api/phone/sync-filenames", json={"items": []}, headers={**self.auth(), **evil})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.sync({"not": "a list"}).status_code, 400)
        self.assertEqual(self.client.post("/api/phone/sync-filenames", json={"items": []},
                                          headers=self.auth("wrong")).status_code, 401)
        resp = self.client.post("/api/phone/sync-filenames", json={}, headers=self.auth())
        self.assertEqual(resp.status_code, 400)
        too_many = [{"sha256": f"{i:064x}", "file_name": "a.jpg"} for i in range(phone_upload.SYNC_FILENAMES_MAX + 1)]
        self.assertEqual(self.sync(too_many).status_code, 400)

    def test_invalid_sha_and_duplicate_items_are_ignored(self):
        pid, fid, digest, rel = self.add_photo("IMG_0002.JPG")
        self.upload(digest, "IMG_0002.JPG")
        resp = self.sync([{"sha256": "not-a-sha", "file_name": "x.jpg"},
                          {"sha256": digest, "file_name": "20261224_사진.jpg"},
                          {"sha256": digest.upper(), "file_name": "20261224_사진.jpg"}])
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["renamed"], 1)   # 같은 해시 두 번 보내도 한 번만
        self.assertEqual(len(data["details"]), 1)

    def test_upload_pause_returns_503(self):
        pid, fid, digest, rel = self.add_photo("IMG_0003.JPG")
        self.upload(digest, "IMG_0003.JPG")
        upload_pause.set_paused(True)
        resp = self.sync([{"sha256": digest, "file_name": "20261224_사진.jpg"}])
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json().get("code"), "upload_paused")
        self.assertTrue((self.root / rel).is_file())

    # ---- 2. 정상 변경 ----

    def test_pure_camera_file_is_renamed_with_db_history_and_phone_uploads(self):
        pid, fid, digest, rel = self.add_photo("IMG_1234.JPG", "Pictures/26년도/202612")
        self.upload(digest, "IMG_1234.JPG", rel_path=rel)
        self.upload(digest, "IMG_1234.JPG", rel_path=None, asset_id="asset-second")   # 같은 내용 두 번째 기록
        resp = self.sync([{"sha256": digest, "file_name": "20261224_행사사진.jpg"}])
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual((data["renamed"], data["skipped_custom"], data["skipped_same"], data["skipped_conflict"],
                          data["skipped_invalid"], data["not_found"]), (1, 0, 0, 0, 0, 0))
        new_rel = "Pictures/26년도/202612/20261224_행사사진.jpg"
        self.assertFalse((self.root / rel).exists())
        self.assertTrue((self.root / new_rel).is_file())
        self.assertEqual(hashlib.sha256((self.root / new_rel).read_bytes()).hexdigest(), digest)
        row = self.file_row(fid)
        self.assertEqual((row["rel_path"], row["file_name"]), (new_rel, "20261224_행사사진.jpg"))
        self.assertEqual(row["photo_id"], pid)
        self.assertIsNotNone(row["changed_at"])
        for up in self.upload_rows(digest):
            self.assertEqual(up["file_name"], "20261224_행사사진.jpg")
        # 저장 경로가 있던 기록만 새 경로로 바뀌고, 원래 NULL(이미 있던 사진) 기록은 NULL 그대로
        paths = sorted((up["rel_path"] or "") for up in self.upload_rows(digest))
        self.assertEqual(paths, ["", new_rel])
        hist = self.renamed_history(digest)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["photo_id"], pid)
        self.assertEqual(hist[0]["actor"], "아이폰 앱")
        self.assertIn(rel, hist[0]["detail"])
        self.assertIn(new_rel, hist[0]["detail"])
        detail_item = data["details"][0]
        self.assertEqual((detail_item["result"], detail_item["sha256"]), ("renamed", digest))
        self.assertEqual(detail_item["files"], [{"from": rel, "to": new_rel}])

    def test_second_sync_is_idempotent_same(self):
        pid, fid, digest, rel = self.add_photo("IMG_5555.JPG")
        self.upload(digest, "IMG_5555.JPG")
        first = self.sync([{"sha256": digest, "file_name": "20261224_사진.jpg"}]).get_json()
        self.assertEqual(first["renamed"], 1)
        second = self.sync([{"sha256": digest, "file_name": "20261224_사진.jpg"}]).get_json()
        self.assertEqual((second["renamed"], second["skipped_same"], second["skipped_custom"]), (0, 0, 1))
        self.assertEqual(len(self.renamed_history(digest)), 1)

    def test_same_name_is_skipped_and_case_difference_renames(self):
        pid1, fid1, sha1, rel1 = self.add_photo("IMG_0004.JPG")
        self.upload(sha1, "IMG_0004.JPG")
        data = self.sync([{"sha256": sha1, "file_name": "IMG_0004.JPG"}]).get_json()
        self.assertEqual((data["renamed"], data["skipped_same"]), (0, 1))
        self.assertTrue((self.root / rel1).is_file())
        self.assertEqual(self.renamed_history(sha1), [])

        pid2, fid2, sha2, rel2 = self.add_photo("IMG_0005.JPG")
        self.upload(sha2, "IMG_0005.JPG")
        data = self.sync([{"sha256": sha2, "file_name": "IMG_0005.jpg"}]).get_json()   # 대소문자 다름
        self.assertEqual(data["renamed"], 1)
        self.assertTrue((self.root / "Pictures/26년도/202612/IMG_0005.jpg").is_file())
        self.assertFalse((self.root / rel2).exists())

    def test_korean_nfd_original_name_is_normalized_to_nfc(self):
        pid, fid, digest, rel = self.add_photo("IMG_7777.JPG")
        self.upload(digest, "IMG_7777.JPG")
        nfd = unicodedata.normalize("NFD", "20261224_행사사진.jpg")
        self.assertNotEqual(nfd, "20261224_행사사진.jpg")
        data = self.sync([{"sha256": digest, "file_name": nfd}]).get_json()
        self.assertEqual(data["renamed"], 1)
        nfc = unicodedata.normalize("NFC", "20261224_행사사진.jpg")
        self.assertTrue((self.root / "Pictures/26년도/202612" / nfc).is_file())
        # 같은 분해형 이름을 다시 보내도 바꿀 카메라 이름 파일이 없어 그대로 둠(이미 원본 이름)
        data2 = self.sync([{"sha256": digest, "file_name": nfd}]).get_json()
        self.assertEqual((data2["renamed"], data2["skipped_custom"]), (0, 1))
        self.assertEqual(len(self.renamed_history(digest)), 1)

    def test_multiple_copies_of_same_photo_are_all_renamed(self):
        pid, fid, digest, rel = self.add_photo("IMG_8888.JPG", "Pictures/26년도/202612")
        rel2 = "Pictures/26년도/202612_백업/IMG_8888.JPG"
        other = self.root / rel2
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes((self.root / rel).read_bytes())
        conn = self.db()
        try:
            fid2 = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                "VALUES (?, 1, ?, 'IMG_8888.JPG', ?, 0)",
                (pid, rel2, (self.root / rel).stat().st_size)).lastrowid
            conn.commit()
        finally:
            conn.close()
        self.upload(digest, "IMG_8888.JPG")
        data = self.sync([{"sha256": digest, "file_name": "20261224_복사본.jpg"}]).get_json()
        self.assertEqual(data["renamed"], 1)
        self.assertEqual(len(data["details"][0]["files"]), 2)
        self.assertTrue((self.root / "Pictures/26년도/202612/20261224_복사본.jpg").is_file())
        self.assertTrue((self.root / "Pictures/26년도/202612_백업/20261224_복사본.jpg").is_file())
        self.assertEqual(self.file_row(fid2)["file_name"], "20261224_복사본.jpg")
        self.assertEqual(len(self.renamed_history(digest)), 2)

    # ---- 3. 사용자 이름 보호 ----

    def test_custom_suffixed_name_is_protected(self):
        rel = "Pictures/26년도/202610/IMG_6861_지스타치킨.JPG"
        pid, fid, digest, _ = self.add_photo("IMG_6861_지스타치킨.JPG", "Pictures/26년도/202610")
        self.upload(digest, "IMG_6861.JPG")
        before = (self.root / rel).read_bytes()
        data = self.sync([{"sha256": digest, "file_name": "IMG_6861.JPG"}]).get_json()
        self.assertEqual((data["renamed"], data["skipped_custom"]), (0, 1))
        self.assertEqual(data["details"], [{"sha256": digest, "result": "skipped_custom"}])
        self.assertTrue((self.root / rel).is_file())
        self.assertEqual((self.root / rel).read_bytes(), before)
        self.assertFalse((self.root / "Pictures/26년도/202610/IMG_6861.JPG").exists())
        row = self.file_row(fid)
        self.assertEqual((row["rel_path"], row["file_name"]), (rel, "IMG_6861_지스타치킨.JPG"))
        self.assertEqual(self.renamed_history(digest), [])

    # ---- 4. 잘못된 이름·경로 이탈 ----

    def test_path_traversal_and_unsafe_names_are_rejected(self):
        pid, fid, digest, rel = self.add_photo("IMG_0100.JPG")
        self.upload(digest, "IMG_0100.JPG")
        bad_names = [
            "../../outside.jpg", "sub/dir.jpg", "..\\evil.jpg", "/etc/passwd.jpg", ".hidden.jpg",
            "evil.exe", "", "   ", "a:b.jpg", "a?b.jpg", "a<b.jpg", "a|b.jpg", "a\x00b.jpg",
            "..", "x" * 245 + ".jpg", ".jpg",
        ]
        for bad in bad_names:
            with self.subTest(name=repr(bad)):
                data = self.sync([{"sha256": digest, "file_name": bad}]).get_json()
                self.assertEqual((data["renamed"], data["skipped_invalid"]), (0, 1))
                self.assertTrue((self.root / rel).is_file())
        self.assertFalse((self.root / "outside.jpg").exists())
        self.assertFalse((self.tmp / "outside.jpg").exists())
        self.assertFalse((self.root / "Pictures/evil.jpg").exists())
        self.assertFalse((self.root / "Pictures/26년도/202612/sub").exists())
        self.assertEqual(self.file_row(fid)["rel_path"], rel)
        self.assertEqual(self.renamed_history(digest), [])

    # ---- 5. 충돌 시 덮어쓰지 않음 ----

    def test_conflict_with_existing_file_does_not_overwrite(self):
        pid, fid, digest, rel = self.add_photo("IMG_0200.JPG")
        self.upload(digest, "IMG_0200.JPG")
        existing = self.root / "Pictures/26년도/202612/20261224_사진.jpg"
        existing.write_bytes(b"another-photo-do-not-touch")
        data = self.sync([{"sha256": digest, "file_name": "20261224_사진.jpg"}]).get_json()
        self.assertEqual((data["renamed"], data["skipped_conflict"]), (0, 1))
        self.assertEqual(existing.read_bytes(), b"another-photo-do-not-touch")
        self.assertTrue((self.root / rel).is_file())
        self.assertEqual(self.file_row(fid)["rel_path"], rel)
        self.assertEqual(self.renamed_history(digest), [])

    def test_conflict_with_db_row_does_not_overwrite(self):
        pid, fid, digest, rel = self.add_photo("IMG_0201.JPG")
        other_name = "20261224_사진.jpg"
        other_rel = f"Pictures/26년도/202612/{other_name}"
        conn = self.db()
        try:
            conn.execute(   # 같은 경로의 DB 행(파일은 없는 missing=1)이 이미 있음
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                "VALUES (?, 1, ?, ?, 10, 1)", (pid, other_rel, other_name))
            conn.commit()
        finally:
            conn.close()
        self.upload(digest, "IMG_0201.JPG")
        data = self.sync([{"sha256": digest, "file_name": other_name}]).get_json()
        self.assertEqual((data["renamed"], data["skipped_conflict"]), (0, 1))
        self.assertTrue((self.root / rel).is_file())
        self.assertFalse((self.root / other_rel).exists())

    # ---- 6. 없는 사진·민감/숨김 ----

    def test_unknown_sha_is_not_found(self):
        missing = "f" * 64
        data = self.sync([{"sha256": missing, "file_name": "20261224_사진.jpg"}]).get_json()
        self.assertEqual((data["renamed"], data["not_found"]), (0, 1))
        self.assertEqual(data["details"], [{"sha256": missing, "result": "not_found"}])

    def test_sensitive_and_hidden_details_hide_paths_but_still_rename(self):
        pid, fid, digest, rel = self.add_photo("IMG_0300.JPG")
        conn = self.db()
        try:
            conn.execute("INSERT INTO photo_flags (sha256, sensitive) VALUES (?, 1)", (digest,))
            conn.commit()
        finally:
            conn.close()
        self.upload(digest, "IMG_0300.JPG")
        data = self.sync([{"sha256": digest, "file_name": "20261224_비밀사진.jpg"}]).get_json()
        self.assertEqual(data["renamed"], 1)
        item = data["details"][0]
        self.assertEqual((item["result"], item["sha256"]), ("renamed", digest))
        self.assertNotIn("files", item)   # 경로·파일 이름을 노출하지 않음
        self.assertNotIn("20261224_비밀사진", json.dumps(data, ensure_ascii=False))
        self.assertNotIn("IMG_0300", json.dumps(data, ensure_ascii=False))
        self.assertTrue((self.root / "Pictures/26년도/202612/20261224_비밀사진.jpg").is_file())

        pid2, fid2, digest2, rel2 = self.add_photo("IMG_0301.JPG")
        conn = self.db()
        try:
            conn.execute("INSERT INTO photo_flags (sha256, hidden) VALUES (?, 1)", (digest2,))
            conn.commit()
        finally:
            conn.close()
        self.upload(digest2, "IMG_0301.JPG")
        data2 = self.sync([{"sha256": digest2, "file_name": "20261224_숨김사진.jpg"}]).get_json()
        self.assertEqual(data2["renamed"], 1)
        self.assertNotIn("files", data2["details"][0])

    # ---- 7. 사진 메타데이터(태그·메모·얼굴)는 그대로 ----

    def test_photo_metadata_stays_attached(self):
        pid, fid, digest, rel = self.add_photo("IMG_0400.JPG")
        conn = self.db()
        try:
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '가족', 'user')", (digest,))
            conn.execute("INSERT INTO photo_flags (sha256, note, liked) VALUES (?, '메모', 1)", (digest,))
            conn.commit()
        finally:
            conn.close()
        self.upload(digest, "IMG_0400.JPG")
        data = self.sync([{"sha256": digest, "file_name": "20261224_가족.jpg"}]).get_json()
        self.assertEqual(data["renamed"], 1)
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ? AND tag = '가족'",
                                          (digest,)).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?",
                                          (digest,)).fetchone()[0], "메모")
            self.assertEqual(conn.execute("SELECT id FROM photos WHERE sha256 = ?", (digest,)).fetchone()[0], pid)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
