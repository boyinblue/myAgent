#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🗑 원본 파일이 이미 없는 사진(file_not_found · missing_in_db) DB 삭제 회귀 테스트

- POST /api/photos/absent/purge (관리자 전용):
  · 매체가 연결돼 있고(missing=0 행) 서버가 stat 으로 파일 부재(FileNotFoundError)를 실시간 확인한 행만
    missing=1 로 표시한 뒤 purge_missing_photo_files 로 DB 정리합니다.
  · 매체가 연결 해제(media_unmounted)면 409 media_unmounted 로 거부하고 아무것도 바꾸지 않습니다.
  · 파일이 아직 있으면 409 file_present, 설정 밖 매체·매체 밖 경로·권한/I/O 오류(OSError)면 409 verify_failed 로 거부합니다.
  · 다른 살아 있는 사본이 남아 있는 사진은 photos 행을 지우지 않고 사라진 파일 행만 정리합니다.
  · 이미 missing=1 인 행(missing_in_db)도 그대로 정리 대상입니다.
- 일반 삭제 API(POST /api/photos/files/<id>/delete, POST /api/photos/bulk/delete)는
  원본이 이미 없으면 code='source_missing' + absent_photo_ids · absent_file_ids 를 돌려줍니다.
  매체 연결 해제는 source_missing 이 아니라 media_unmounted 로 돌려줍니다.
- dashboard.html: file_not_found 에서 관리자에게만 data-verify-absent="1" DB 삭제 버튼,
  purgePhotoMissing 의 verify-absent 호출, 뷰어/목록 일반 삭제의 source_missing → DB 삭제 확인 흐름.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import os
import re
import sqlite3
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

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoAbsentPurgeApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.hdd_dir = Path(self.tmp.name) / "hdd"
        self.ssd_dir.mkdir()
        self.hdd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (2, 'HDD', 'u2', 'ext4', 'HDD')")
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (3, 'NAS', 'u3', 'ext4', 'NAS')")
        conn.commit()
        conn.close()
        self.media = [
            {"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True},
            {"name": "HDD", "path": str(self.hdd_dir), "allow_root_filesystem": True},
        ]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self._n = 0

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def make_user(self):
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, files, on_disk=()):
        """files: [(media_id, rel_path, missing)] · on_disk: 실제 파일을 만들 (media_id, rel_path) 목록."""
        self._n += 1
        sha = hashlib.sha256(f"absent-purge-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', 'image', '2026-12-18T09:00:00', ?)",
                (sha, pix.now_iso())).lastrowid
            file_ids = []
            for media_id, rel, missing in files:
                fid = conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, media_id, rel, rel.rsplit("/", 1)[-1], missing,
                     "2026-12-19T10:00:00" if missing else "2026-12-20T09:00:00")).lastrowid
                file_ids.append(fid)
            conn.commit()
            root = {1: self.ssd_dir, 2: self.hdd_dir}
            for media_id, rel in on_disk:
                p = root[media_id] / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "sha256": sha, "file_ids": file_ids}
        finally:
            conn.close()

    def scalar(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    def unmount_ssd(self):
        self.media[0]["path"] = str(Path(self.tmp.name) / "ssd_unmounted")
        photos.forget_mounts()

    # ---- 1. 권한 · 입력 검증 ----

    def test_requires_admin_and_validates_body(self):
        a = self.add_photo([(1, "2024/a/GONE.JPG", 0)])
        self.make_user()
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual((resp.get_json() or {}).get("error"), ADMIN_ERROR)
        self.make_admin(True)
        for body in ({}, {"file_ids": []}, {"file_ids": "1"}, {"file_ids": [True]}, {"file_ids": ["abc"]},
                     {"file_ids": [{"x": 1}]}):
            resp = self.call("post", "/api/photos/absent/purge", json=body)
            self.assertEqual(resp.status_code, 400, f"{body!r} → {resp.status_code}")
        resp = self.call("post", "/api/photos/absent/purge", json=[1, 2])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)

    # ---- 2. 매체 연결 + 실제 파일 없음(file_not_found) → DB 삭제 성공 ----

    def test_connected_media_missing_disk_file_purges_db_photo(self):
        a = self.add_photo([(1, "2024/a/GONE.JPG", 0)])   # on_disk 없음 → 디스크에 파일 없음
        self.make_admin(True)
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertEqual(d["disconnect_reason"], "file_not_found")
        self.assertTrue(d["files"][0]["media_connected"])
        self.assertFalse(d["files"][0]["exists"])

        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["verified_absent"])
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 1))
        self.assertEqual(data["purged_file_ids"], [a["file_ids"][0]])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE photo_id = ?", (a["id"],)), 0)
        self.assertEqual(self.call("get", f"/api/photos/{a['id']}").status_code, 404)

    def test_keeps_photo_row_when_live_copy_exists_elsewhere(self):
        a = self.add_photo([(1, "2024/a/IMG.JPG", 0), (2, "backup/IMG.JPG", 0)],
                           on_disk=[(2, "backup/IMG.JPG")])   # SSD 사본만 디스크에서 없음
        self.make_admin(True)
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertFalse(d["disconnected"])   # HDD 사본이 살아 있음

        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 0))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][1],)), 0)

    def test_missing_rows_are_accepted_and_purged(self):
        a = self.add_photo([(1, "2024/m/IMG.JPG", 1)])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 0)

    # ---- 3. 안전 거부: 매체 언마운트 · 파일 존재 · 권한 오류 · 설정 밖 매체 · 매체 밖 경로 ----

    def test_rejects_media_unmounted_all_or_nothing(self):
        a = self.add_photo([(1, "2024/a/SSD.JPG", 0), (2, "backup/HDD.JPG", 0)])   # 둘 다 디스크에 없음
        self.make_admin(True)
        self.unmount_ssd()
        resp = self.call("post", "/api/photos/absent/purge",
                         json={"file_ids": [a["file_ids"][1], a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "media_unmounted")
        self.assertEqual(data.get("unmounted_file_ids"), [a["file_ids"][0]])
        # 연결된 HDD 쪽도 함께 바뀌지 않습니다 (한 트랜잭션 전 거부)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][1],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)

    def test_rejects_when_file_still_exists(self):
        a = self.add_photo([(1, "2024/a/LIVE.JPG", 0)], on_disk=[(1, "2024/a/LIVE.JPG")])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "file_present")
        self.assertEqual(data.get("present_file_ids"), [a["file_ids"][0]])
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertTrue((self.ssd_dir / "2024/a/LIVE.JPG").is_file())

    def test_rejects_permission_oserror_without_touching_db(self):
        a = self.add_photo([(1, "2024/a/NOPERM.JPG", 0)])
        self.make_admin(True)
        target = (self.ssd_dir / "2024/a/NOPERM.JPG").resolve()
        orig_stat = Path.stat

        def fake_stat(self_path, *args, **kwargs):
            if str(self_path) == str(target):
                raise PermissionError(13, "Permission denied")
            return orig_stat(self_path, *args, **kwargs)

        with mock.patch.object(Path, "stat", fake_stat):
            resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "verify_failed")
        self.assertEqual(data.get("unverified_file_ids"), [a["file_ids"][0]])
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)

    def test_rejects_media_outside_config_and_path_outside_root(self):
        nas = self.add_photo([(3, "2024/a/NAS.JPG", 0)])          # NAS 는 config.media 에 없음
        escape = self.add_photo([(1, "../escape.JPG", 0)])        # 매체 루트 밖 경로
        self.make_admin(True)
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [nas["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (nas["file_ids"][0],)), 0)
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [escape["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (escape["file_ids"][0],)), 0)

    def test_existing_missing_purge_never_touches_live_rows(self):
        a = self.add_photo([(1, "2024/a/GONE.JPG", 0)])   # missing=0, 디스크에 없음
        self.make_admin(True)
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [a["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"]), (0, 0))
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)

    # ---- 4. 일반 삭제 API → source_missing (프론트가 DB 삭제 확인으로 이어감) ----

    def test_file_delete_returns_source_missing_for_absent_file_and_missing_row(self):
        a = self.add_photo([(1, "2024/a/GONE.JPG", 0)])   # 연결됨 + 디스크에 없음 (file_not_found)
        b = self.add_photo([(1, "2024/b/OLD.JPG", 1)])    # missing=1 만 (missing_in_db)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/files/{a['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "source_missing")
        self.assertEqual(data.get("disconnect_reason"), "file_not_found")
        self.assertEqual(data.get("absent_photo_ids"), [a["id"]])
        self.assertEqual(data.get("absent_file_ids"), [a["file_ids"][0]])
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        resp = self.call("post", f"/api/photos/files/{b['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "source_missing")
        self.assertEqual(data.get("disconnect_reason"), "missing_in_db")
        self.assertEqual(data.get("absent_photo_ids"), [b["id"]])
        self.assertEqual(data.get("absent_file_ids"), [b["file_ids"][0]])

    def test_file_delete_unmounted_is_not_source_missing(self):
        a = self.add_photo([(1, "2024/a/SSD.JPG", 0)], on_disk=[(1, "2024/a/SSD.JPG")])
        self.make_admin(True)
        self.unmount_ssd()
        resp = self.call("post", f"/api/photos/files/{a['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "media_unmounted")
        self.assertNotIn("absent_file_ids", data)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)

    def test_bulk_delete_returns_source_missing_and_normal_delete_still_works(self):
        gone = self.add_photo([(1, "2024/a/GONE.JPG", 0)])    # 디스크에 없음
        old = self.add_photo([(1, "2024/b/OLD.JPG", 1)])      # missing=1 만
        live = self.add_photo([(1, "2024/c/LIVE.JPG", 0)], on_disk=[(1, "2024/c/LIVE.JPG")])
        self.make_admin(True)

        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [gone["id"]]})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "source_missing")
        self.assertEqual(data.get("absent_photo_ids"), [gone["id"]])
        self.assertEqual(data.get("absent_file_ids"), [gone["file_ids"][0]])
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (gone["file_ids"][0],)), 0)

        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [old["id"]]})
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "source_missing")
        self.assertEqual(data.get("absent_photo_ids"), [old["id"]])
        self.assertEqual(data.get("absent_file_ids"), [old["file_ids"][0]])

        # 정상 파일은 예전처럼 정리함으로 이동
        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [live["id"]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data.get("moved"), 1)
        self.assertNotIn("source_missing", data.get("code", ""))
        self.assertTrue((self.ssd_dir / ".photo_trash" / data["batch"] / "2024/c/LIVE.JPG").is_file())

        # 섞음: 정상 1장 + 없는 1장 → 200 이지만 source_missing 정보를 함께 돌려줍니다
        live2 = self.add_photo([(1, "2024/c/LIVE2.JPG", 0)], on_disk=[(1, "2024/c/LIVE2.JPG")])
        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [live2["id"], gone["id"]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data.get("moved"), 1)
        self.assertEqual(data.get("code"), "source_missing")
        self.assertEqual(data.get("absent_photo_ids"), [gone["id"]])
        self.assertEqual(data.get("absent_file_ids"), [gone["file_ids"][0]])

        # 없는 파일은 absent purge 로 DB 정리 → 사진이 사라집니다
        res = self.call("post", "/api/photos/absent/purge", json={"file_ids": [gone["file_ids"][0]]})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True)[:300])
        self.assertEqual((res.get_json()["deleted_files"], res.get_json()["deleted_photos"]), (1, 1))
        self.assertEqual(self.call("get", f"/api/photos/{gone['id']}").status_code, 404)


class PhotoAbsentPurgeTemplateTest(unittest.TestCase):
    """dashboard.html 배선: file_not_found DB 삭제 버튼 · verify-absent 호출 · source_missing 후속 확인."""

    def test_wiring_strings(self):
        for needle in ("/api/photos/absent/purge", "data-verify-absent", "verifyAbsent",
                       "const verifyAbsent = btn.dataset.verifyAbsent === '1';",
                       "verifyAbsent ? '/api/photos/absent/purge' : '/api/photos/missing/purge'",
                       "원본 파일이 이미 없습니다. DB에서 이 사진 기록을 삭제할까요?",
                       "code === 'source_missing'", "source_missing",
                       "async function promptBulkAbsentPurge(photoIds, fileIds)",
                       "async function confirmPurgeAbsentFiles(fileIds)",
                       "function advanceAfterViewerPurge(photoId)",
                       "async function purgeAbsentFromViewer(photoId, fileIds)",
                       "err.data = data;",
                       "d.disconnect_reason === 'file_not_found' || d.disconnect_reason === 'missing_in_db'",
                       "await promptBulkAbsentPurge(ed.absent_photo_ids || [], ed.absent_file_ids || []);",
                       "await purgeAbsentFromViewer(photoId, absentIds);"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        notice = _fn("photoMissingNoticeHtml")
        # media_unmounted 는 계속 버튼 없음 + 다시 확인 유지
        self.assertIn("const btn = photoState.admin && ids && !mediaUnmounted", notice)
        self.assertIn("🔄 다시 확인", notice)
        # file_not_found 는 exists=false 인 연결 매체 파일을 검증 대상으로 (missing=0 행)
        self.assertIn("f.exists === false && f.media_connected !== false", notice)

    def test_esprima_main_script_passes(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_notice_shows_verify_absent_button_for_file_not_found_admin(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoState = { admin: true };")
        ctx.eval(_fn("photoMissingNoticeHtml"))
        html = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'file_not_found', "
                        "has_live_file: false, files: [{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/GONE.JPG', "
                        "media_connected: true, exists: false}]})")
        self.assertIn("원본 파일을 찾을 수 없습니다", html)
        self.assertIn("DB에서 삭제", html)
        self.assertIn('data-file-ids="9"', html)
        self.assertIn('data-photo-id="12"', html)
        self.assertIn('data-disconnected="1"', html)
        self.assertIn('data-verify-absent="1"', html)
        # media_unmounted 는 file_not_found 와 달리 버튼 없음 + 다시 확인
        unmounted = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'media_unmounted', "
                             "has_live_file: false, unmounted_media: ['SSD'], files: [{id: 9, missing: 0, media: 'SSD', "
                             "rel_path: '2024/a/IMG.JPG', media_connected: false, exists: false}]})")
        self.assertIn("🔄 다시 확인", unmounted)
        self.assertNotIn("DB에서 삭제", unmounted)
        self.assertNotIn("data-verify-absent", unmounted)
        # 비관리자는 file_not_found 여도 버튼 없음
        ctx.eval("photoState.admin = false;")
        user_html = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'file_not_found', "
                             "has_live_file: false, files: [{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/GONE.JPG', "
                             "media_connected: true, exists: false}]})")
        self.assertNotIn("DB에서 삭제", user_html)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_purge_photo_missing_switches_endpoint_for_verify_absent(self):
        src = _fn("purgePhotoMissing")
        self.assertIn("verifyAbsent ? '/api/photos/absent/purge' : '/api/photos/missing/purge'", src)
        self.assertIn("원본 파일이 이미 없습니다. DB에서 이 사진 기록을 삭제할까요?", src)


if __name__ == "__main__":
    unittest.main()
