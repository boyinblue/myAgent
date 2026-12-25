#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⬇️ 사진 다운로드 API(원본 파일 · 여러 장 ZIP) 회귀 테스트

- GET /api/photos/<id>/download : 원본 파일 그대로 + Content-Disposition: attachment
  (ASCII filename + RFC 5987 UTF-8 filename*). 로그인한 사람 누구나 — 볼 수 있는 사진만.
  비로그인 401 login_required, 민감(관리자 show_sensitive=1 전) · 숨김(관리자 전) ·
  allowed_tags 밖 · 원본 매체 연결 끊김 · 경로 탈출(..) 은 모두 404.
- POST /api/photos/download-zip {ids:[...]} : 최대 50장, ZIP_STORED, 중복 파일 이름은 ' (2)' 로 구분,
  볼 수 없는 사진은 조용히 빼고 하나도 없으면 404, 빈 목록·51장 이상은 400.
  변경이 아닌 읽기라 로그인한 비관리자도 쓸 수 있습니다 (test_admin_lock.py 예외 목록과 함께).
  임시 ZIP 은 스트리밍이 끝나면 지우고, 1시간 넘은 것은 다음 요청 때 청소합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import io
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"
ZIP_DIR = WEB_DASHBOARD_DIR.parent / ".runtime" / "photo_zip"


class PhotoDownloadApiTest(unittest.TestCase):
    """실제 Flask test client 로 단건 다운로드·ZIP 다운로드·권한 차단을 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "ssd"
        (self.root / "2026" / "12").mkdir(parents=True)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path}
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self._orig_allowed = photos._auth.get("allowed_tags")
        self.addCleanup(self._restore_allowed_tags)
        for p in (
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(photos, "_media_root", return_value=self.root),
            mock.patch.object(pix, "check_medium", return_value=(True, None, {})),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _restore_allowed_tags(self):
        photos._auth["allowed_tags"] = self._orig_allowed

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, self.cfg

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, name=None, data=None, *, tags=(), sensitive=False, hidden=False, rel=None,
                  media_type="image", write=True):
        self._n += 1
        sha = hashlib.sha256(f"photo-download-{self._n}".encode()).hexdigest()
        name = name or f"IMG_{self._n}.jpg"
        rel = rel or f"2026/12/{name}"
        payload = data if data is not None else (f"photo-bytes-{self._n}-".encode() * 8)
        path = self.root / rel
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, mime_type, taken_at, first_indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sha, len(payload), "JPEG" if media_type == "image" else "MP4", media_type,
                 "image/jpeg" if media_type == "image" else "video/mp4", f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, rel, os.path.basename(rel)))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha, "path": path, "data": payload}
        finally:
            conn.close()

    # ---- 단건 다운로드 ----

    def test_download_requires_login(self):
        photo = self.add_photo()
        logout(self.client)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [photo["id"]]})
        self.assertEqual(resp.status_code, 401)

    def test_single_download_head_returns_headers_without_body(self):
        photo = self.add_photo()
        resp = self.call("head", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"")
        self.assertTrue(resp.headers.get("Content-Disposition", "").startswith("attachment;"))
        self.assertEqual(int(resp.headers.get("Content-Length", 0)), len(photo["data"]))
        resp.close()

    def test_single_download_serves_original_with_attachment_header(self):
        photo = self.add_photo()
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, photo["data"])
        cd = resp.headers.get("Content-Disposition", "")
        self.assertTrue(cd.startswith("attachment;"), cd)
        self.assertIn('filename="IMG_1.jpg"', cd)
        self.assertIn("filename*=UTF-8''IMG_1.jpg", cd)
        self.assertIn("private", resp.headers.get("Cache-Control", ""))
        resp.close()

    def test_korean_filename_gets_rfc5987_filename_star(self):
        photo = self.add_photo(name="사진 (1).JPG")
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 200)
        cd = resp.headers.get("Content-Disposition", "")
        self.assertIn('filename="photo.JPG"', cd)   # ASCII 호환용 이름
        self.assertIn("filename*=UTF-8''%EC%82%AC%EC%A7%84%20%281%29.JPG", cd)
        resp.close()
        # 헬퍼 직접 확인 — ASCII 이름은 그대로, 한글은 지워지지 않고 filename* 에 들어갑니다
        h = photos._download_content_disposition("가족 여행.jpg")
        self.assertTrue(h.startswith('attachment; filename="photo.jpg"; filename*=UTF-8\'\''), h)

    def test_gif_download_uses_gif_mime_and_attachment(self):
        gif = self.add_photo(name="움짤.gif", data=b"GIF89a-fake-gif-bytes")
        resp = self.call("get", f"/api/photos/{gif['id']}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, gif["data"])
        self.assertEqual(resp.mimetype, "image/gif")
        cd = resp.headers.get("Content-Disposition", "")
        self.assertTrue(cd.startswith("attachment;"), cd)
        self.assertIn('filename="photo.gif"', cd)
        self.assertIn("filename*=UTF-8''%EC%9B%80%EC%A7%A4.gif", cd)
        resp.close()
        # HEAD 로도 같은 헤더를 받습니다 (뷰어 버튼이 먼저 HEAD 로 확인)
        head = self.call("head", f"/api/photos/{gif['id']}/download")
        self.assertEqual(head.status_code, 200)
        self.assertEqual(int(head.headers.get("Content-Length", 0)), len(gif["data"]))
        head.close()

    def test_video_download_uses_video_mime_and_attachment(self):
        video = self.add_photo(name="clip.mov", media_type="video", data=b"fake-mov-bytes")
        resp = self.call("get", f"/api/photos/{video['id']}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"fake-mov-bytes")
        self.assertEqual(resp.mimetype, "video/mp4")
        self.assertTrue(resp.headers.get("Content-Disposition", "").startswith("attachment;"))
        resp.close()

    def test_sensitive_photo_blocked_for_viewer_and_admin_needs_show_sensitive(self):
        photo = self.add_photo(sensitive=True)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 404)
        self.make_admin(True)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 404)   # 관리자도 show_sensitive=1 없이는 못 받음
        resp = self.call("get", f"/api/photos/{photo['id']}/download?show_sensitive=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, photo["data"])
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
        resp.close()

    def test_hidden_photo_blocked_for_viewer_but_admin_can_download(self):
        photo = self.add_photo(hidden=True)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 404)
        self.make_admin(True)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, photo["data"])
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
        resp.close()

    def test_allowed_tags_block_unrelated_photo_for_non_admin(self):
        allowed = self.add_photo(tags=("선우",))
        other = self.add_photo(tags=("다른사람",))
        photos._auth["allowed_tags"] = lambda: ["선우"]
        resp = self.call("get", f"/api/photos/{other['id']}/download")
        self.assertEqual(resp.status_code, 404)
        resp = self.call("get", f"/api/photos/{allowed['id']}/download")
        self.assertEqual(resp.status_code, 200)
        resp.close()
        # 관리자는 allowed_tags 와 무관하게 전체 열람
        self.make_admin(True)
        resp = self.call("get", f"/api/photos/{other['id']}/download")
        self.assertEqual(resp.status_code, 200)
        resp.close()

    def test_path_traversal_rel_path_is_blocked(self):
        outside = Path(self.tmp.name).resolve() / "outside.jpg"
        outside.write_bytes(b"secret-outside-file")
        photo = self.add_photo(name="escape.jpg", rel="../outside.jpg", write=False)
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b"secret-outside-file", resp.data)

    def test_missing_original_file_returns_404(self):
        photo = self.add_photo()
        photo["path"].unlink()
        resp = self.call("get", f"/api/photos/{photo['id']}/download")
        self.assertEqual(resp.status_code, 404)
        # 매체가 연결되지 않은 경우도 404
        other = self.add_photo()
        with mock.patch.object(photos, "_media_root", return_value=None):
            resp = self.call("get", f"/api/photos/{other['id']}/download")
        self.assertEqual(resp.status_code, 404)

    # ---- ZIP 다운로드 ----

    def test_zip_download_creates_stored_zip_with_unique_names(self):
        a = self.add_photo(name="IMG_1.jpg", data=b"first-photo")
        b = self.add_photo(name="IMG_1.jpg", rel="2026/12/sub/IMG_1.jpg", data=b"second-photo")
        c = self.add_photo(name="한글 사진.jpg", data=b"third-photo")
        before = set(ZIP_DIR.glob("*.zip")) if ZIP_DIR.exists() else set()
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [a["id"], b["id"], c["id"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/zip")
        cd = resp.headers.get("Content-Disposition", "")
        self.assertTrue(cd.startswith("attachment;"), cd)
        self.assertIn(".zip", cd)
        self.assertEqual(resp.headers.get("X-Photo-Count"), "3")
        self.assertEqual(resp.headers.get("X-Photo-Skipped"), "0")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        zf = zipfile.ZipFile(io.BytesIO(resp.data))
        names = zf.namelist()
        self.assertEqual(names, ["IMG_1.jpg", "IMG_1 (2).jpg", "한글 사진.jpg"])
        self.assertIsNone(zf.testzip())
        for info in zf.infolist():
            self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
        self.assertEqual(zf.read("IMG_1.jpg"), b"first-photo")
        self.assertEqual(zf.read("IMG_1 (2).jpg"), b"second-photo")
        self.assertEqual(zf.read("한글 사진.jpg"), b"third-photo")
        resp.close()
        # 스트리밍이 끝나면 서버의 임시 ZIP 파일이 남지 않습니다
        after = set(ZIP_DIR.glob("*.zip")) if ZIP_DIR.exists() else set()
        self.assertEqual(after - before, set())

    def test_zip_skips_unviewable_photos_and_404_when_none_left(self):
        visible = self.add_photo(name="ok.jpg")
        sensitive = self.add_photo(sensitive=True)
        hidden = self.add_photo(hidden=True)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [visible["id"], sensitive["id"], hidden["id"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Photo-Count"), "1")
        self.assertEqual(resp.headers.get("X-Photo-Skipped"), "2")
        zf = zipfile.ZipFile(io.BytesIO(resp.data))
        self.assertEqual(zf.namelist(), ["ok.jpg"])
        resp.close()
        # 볼 수 있는 사진이 하나도 없으면 404 (민감·숨김 사진의 내용은 내려가지 않습니다)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [sensitive["id"], hidden["id"]]})
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(sensitive["data"], resp.data)

    def test_zip_admin_can_include_sensitive_with_flag(self):
        sensitive = self.add_photo(name="secret.jpg", sensitive=True)
        self.make_admin(True)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [sensitive["id"]]})
        self.assertEqual(resp.status_code, 404)   # show_sensitive=1 없이는 빠짐
        resp = self.call("post", "/api/photos/download-zip?show_sensitive=1", json={"ids": [sensitive["id"]]})
        self.assertEqual(resp.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(resp.data))
        self.assertEqual(zf.read("secret.jpg"), sensitive["data"])
        resp.close()

    def test_zip_limit_and_bad_input(self):
        photo = self.add_photo()
        resp = self.call("post", "/api/photos/download-zip", json={"ids": []})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": ["abc"]})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": list(range(1, photos.PHOTO_ZIP_MAX + 2))})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(str(photos.PHOTO_ZIP_MAX), (resp.get_json() or {}).get("error", ""))
        # 중복 id 는 한 번만 (50개 경계까지 허용)
        ids = [photo["id"]] * (photos.PHOTO_ZIP_MAX + 5)
        resp = self.call("post", "/api/photos/download-zip", json={"ids": ids})
        self.assertEqual(resp.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(resp.data))
        self.assertEqual(zf.namelist(), ["IMG_1.jpg"])
        resp.close()

    def test_zip_respects_allowed_tags_and_path_traversal(self):
        allowed = self.add_photo(tags=("선우",), name="a.jpg")
        other = self.add_photo(tags=("다른사람",), name="b.jpg")
        outside = Path(self.tmp.name).resolve() / "outside.jpg"
        outside.write_bytes(b"secret-outside-file")
        escape = self.add_photo(name="escape.jpg", rel="../outside.jpg", write=False)
        photos._auth["allowed_tags"] = lambda: ["선우"]
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [allowed["id"], other["id"], escape["id"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Photo-Count"), "1")
        zf = zipfile.ZipFile(io.BytesIO(resp.data))
        self.assertEqual(zf.namelist(), ["a.jpg"])
        resp.close()
        # 경로 탈출 파일만 따로 요청하면 404
        resp = self.call("post", "/api/photos/download-zip", json={"ids": [escape["id"]]})
        self.assertEqual(resp.status_code, 404)

    def test_stale_temp_zip_files_are_swept(self):
        photo = self.add_photo()
        ZIP_DIR.mkdir(parents=True, exist_ok=True)
        stale = ZIP_DIR / "photos-stale-test.zip"
        fresh = ZIP_DIR / "photos-fresh-test.zip"
        stale.write_bytes(b"old")
        fresh.write_bytes(b"fresh")
        old = time.time() - 7200
        os.utime(stale, (old, old))
        try:
            resp = self.call("post", "/api/photos/download-zip", json={"ids": [photo["id"]]})
            self.assertEqual(resp.status_code, 200)
            resp.close()
            self.assertFalse(stale.exists())   # 1시간 넘은 임시 ZIP 은 정리
            self.assertTrue(fresh.exists())     # 최근 파일은 그대로
        finally:
            for p in (stale, fresh):
                p.unlink(missing_ok=True)

    def test_zip_name_helper_sanitizes_and_deduplicates(self):
        used = set()
        self.assertEqual(photos._unique_zip_name("a/b/photo.jpg", used), "photo.jpg")
        self.assertEqual(photos._unique_zip_name("photo.jpg", used), "photo (2).jpg")
        self.assertEqual(photos._unique_zip_name("PHOTO.JPG", used), "PHOTO (3).JPG")
        self.assertEqual(photos._unique_zip_name("..", used), "photo")
        self.assertEqual(photos._unique_zip_name("bad\x00name.jpg", set()), "badname.jpg")


if __name__ == "__main__":
    unittest.main()
