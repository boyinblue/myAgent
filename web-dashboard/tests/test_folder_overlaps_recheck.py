#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""겹치는 폴더 🔄 다시 확인 (POST /api/photos/folder-overlaps/recheck) 회귀 테스트

- 관리자 전용: 비관리자는 403 admin_required.
- 매체가 연결되어 있지 않으면 아무것도 바꾸지 않고 409 media_unmounted.
- 지정한 dirs 아래의 photo_files(missing=0) 행만 stat() 으로 확인해
  FileNotFoundError(또는 중간 폴더 없음)인 것만 missing=1 로 표시합니다.
  PermissionError 같은 다른 오류는 건드리지 않습니다.
- 사라진 파일이 반영되면 겹침 목록에서 해당 줄이 사라지고 newly_missing 으로 건수를 돌려줍니다.
- 존재하는 파일은 그대로 두고 목록도 유지됩니다.
- dashboard.html: 각 줄에 관리자용 🔄 다시 확인 버튼 + 전체 재로딩 없이 목록 즉시 갱신·문구 표시.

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


class FolderOverlapsRecheckApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.ssd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self._schema_ok = True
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

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, files, on_disk=()):
        """files: [(media_id, rel_path)] · on_disk: 실제 파일을 만들 rel_path 목록(SSD 기준)."""
        self._n += 1
        sha = hashlib.sha256(f"overlap-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            file_ids = []
            for media_id, rel in files:
                fid = conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, ?, ?, ?, 0)",
                    (pid, media_id, rel, rel.rsplit("/", 1)[-1])).lastrowid
                file_ids.append(fid)
            conn.commit()
            for rel in on_disk:
                p = self.ssd_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "sha256": sha, "file_ids": file_ids}
        finally:
            conn.close()

    def file_row(self, file_id):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return dict(conn.execute("SELECT * FROM photo_files WHERE id = ?", (file_id,)).fetchone())
        finally:
            conn.close()

    def test_non_admin_cannot_recheck(self):
        p = self.add_photo([(1, "2024/a/X.JPG"), (1, "2024/b/X.JPG")], on_disk=["2024/a/X.JPG", "2024/b/X.JPG"])
        self.make_admin(False)
        resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                         json={"media_id": 1, "dirs": ["2024/a", "2024/b"]})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "admin_required")
        self.assertEqual(data.get("error"), ADMIN_ERROR)
        # 비관리자 호출은 아무것도 바꾸지 않습니다
        for fid in p["file_ids"]:
            self.assertEqual(self.file_row(fid)["missing"], 0)

    def test_missing_file_marked_and_row_removed_from_overlaps(self):
        overlapped = self.add_photo([(1, "2024/a/X.JPG"), (1, "2024/b/X.JPG")],
                                    on_disk=["2024/a/X.JPG", "2024/b/X.JPG"])
        only_a = self.add_photo([(1, "2024/a/Y.JPG")], on_disk=["2024/a/Y.JPG"])
        self.make_admin(True)
        # 처음에는 a-b 겹침 1장이 보입니다
        pairs = self.call("get", "/api/photos/folder-overlaps").get_json()["pairs"]
        self.assertEqual([(p["a"], p["b"], p["shared"]) for p in pairs], [("2024/a", "2024/b", 1)])

        # a 폴더의 X.JPG 가 디스크에서 사라졌습니다
        (self.ssd_dir / "2024/a/X.JPG").unlink()
        resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                         json={"media_id": 1, "dirs": ["2024/a", "2024/b"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["newly_missing"], 1)
        self.assertEqual(data["checked"], 3)      # a 폴더 2개 + b 폴더 1개
        self.assertEqual(data["dirs"], ["2024/a", "2024/b"])
        self.assertEqual(data["pairs"], [])       # 겹침 줄이 목록에서 사라집니다
        self.assertEqual(self.file_row(overlapped["file_ids"][0])["missing"], 1)   # a/X.JPG → missing
        self.assertEqual(self.file_row(overlapped["file_ids"][1])["missing"], 0)   # b/X.JPG 는 그대로
        self.assertEqual(self.file_row(only_a["file_ids"][0])["missing"], 0)       # Y.JPG 도 그대로

    def test_existing_files_stay_and_overlap_row_remains(self):
        p = self.add_photo([(1, "2024/c/Z.JPG"), (1, "2024/d/Z.JPG")],
                           on_disk=["2024/c/Z.JPG", "2024/d/Z.JPG"])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                         json={"media_id": 1, "dirs": ["2024/c", "2024/d"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["newly_missing"], 0)
        self.assertEqual(data["checked"], 2)
        self.assertEqual([(x["a"], x["b"], x["shared"]) for x in data["pairs"]], [("2024/c", "2024/d", 1)])
        self.assertEqual(data["pairs"][0]["a_key"], "1:2024/c")
        self.assertEqual(data["pairs"][0]["b_key"], "1:2024/d")
        for fid in p["file_ids"]:
            self.assertEqual(self.file_row(fid)["missing"], 0)

    def test_other_errors_do_not_mark_missing(self):
        p = self.add_photo([(1, "2024/e/P.JPG"), (1, "2024/f/P.JPG")],
                           on_disk=["2024/e/P.JPG", "2024/f/P.JPG"])
        self.make_admin(True)
        real = photos._file_absent_on_disk

        def fake(root, rel_path):
            if rel_path == "2024/e/P.JPG":
                return "error"     # PermissionError 등 — 사라진 것으로 보지 않음
            return real(root, rel_path)

        with mock.patch.object(photos, "_file_absent_on_disk", side_effect=fake):
            resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                             json={"media_id": 1, "dirs": ["2024/e", "2024/f"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["newly_missing"], 0)
        for fid in p["file_ids"]:
            self.assertEqual(self.file_row(fid)["missing"], 0)
        self.assertEqual([(x["a"], x["b"]) for x in data["pairs"]], [("2024/e", "2024/f")])

    def test_unmounted_media_rejected_with_409_and_nothing_changed(self):
        p = self.add_photo([(1, "2024/a/Q.JPG"), (1, "2024/b/Q.JPG")],
                           on_disk=["2024/a/Q.JPG", "2024/b/Q.JPG"])
        (self.ssd_dir / "2024/a/Q.JPG").unlink()   # 사라진 파일이 있지만 매체가 빠지면 반영하면 안 됩니다
        self.media[0]["path"] = str(Path(self.tmp.name) / "ssd_unmounted")
        photos.forget_mounts()
        self.make_admin(True)
        resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                         json={"media_id": 1, "dirs": ["2024/a", "2024/b"]})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "media_unmounted")
        for fid in p["file_ids"]:
            self.assertEqual(self.file_row(fid)["missing"], 0)

    def test_validation_and_same_dir_pair(self):
        self.add_photo([(1, "2024/a/DUP.JPG"), (1, "2024/a/DUP2.JPG")],
                       on_disk=["2024/a/DUP.JPG", "2024/a/DUP2.JPG"])
        self.make_admin(True)
        self.assertEqual(self.call("post", "/api/photos/folder-overlaps/recheck", json={}).status_code, 400)
        self.assertEqual(self.call("post", "/api/photos/folder-overlaps/recheck",
                                   json={"media_id": 1, "dirs": []}).status_code, 400)
        self.assertEqual(self.call("post", "/api/photos/folder-overlaps/recheck",
                                   json={"media_id": 1, "dirs": [1, 2]}).status_code, 400)
        self.assertEqual(self.call("post", "/api/photos/folder-overlaps/recheck",
                                   json={"media_id": 999, "dirs": ["2024/a"]}).status_code, 404)
        # 같은 폴더 안의 사본(a == b)도 [a, a] 로 다시 확인할 수 있습니다
        resp = self.call("post", "/api/photos/folder-overlaps/recheck",
                         json={"media_id": 1, "dirs": ["2024/a", "2024/a"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["dirs"], ["2024/a"])
        self.assertEqual(resp.get_json()["newly_missing"], 0)


class FolderOverlapsRecheckTemplateTest(unittest.TestCase):
    def test_each_overlap_row_has_admin_recheck_button(self):
        html_fn = _fn("folderOverlapsHtml")
        for needle in ("photoState.admin", "photo-recheck-btn", "🔄 다시 확인",
                       "recheckFolderOverlap(${i})", "photoOverlapsBox", "photoOverlapsStatus"):
            self.assertIn(needle, html_fn, needle)
        # 두 폴더 줄과 같은 폴더 안 사본 줄 모두에 버튼이 붙습니다
        self.assertGreaterEqual(html_fn.count("${recheck(i)}"), 2)
        body = _fn("recheckFolderOverlap")
        for needle in ("/api/photos/folder-overlaps/recheck", "media_id: o.media_id",
                       "dirs: [o.a, o.b]", "newly_missing", "redrawFolderOverlaps()",
                       "setFolderOverlapsNotice(photoState.overlapsNotice)",
                       "건 사라진 파일로 반영됨", "🔄 확인 중…"):
            self.assertIn(needle, body, needle)
        self.assertNotIn("reloadPhotos", body)
        self.assertNotIn("refreshAfterBulk", body)
        self.assertIn("photoState.overlaps = data.pairs || [];", body)
        self.assertIn("photoState.overlaps = data.pairs || [];", _fn("renderFolderOverlaps"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_overlap_rows_show_recheck_only_for_admin(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var folderLabel = function (media, dir) { return media + ':' + (dir || '(최상위)'); };")
        ctx.eval("var photoState = { admin: true, overlapsNotice: '' };")
        ctx.eval(_fn("folderOverlapsHtml"))
        ctx.eval("photoState.overlaps = [{media_id: 1, media: 'SSD', a: '2024/a', b: '2024/b', "
                 "a_key: '1:2024/a', b_key: '1:2024/b', shared: 3, a_count: 5, b_count: 4}, "
                 "{media_id: 1, media: 'SSD', a: '2024/c', b: '2024/c', a_key: '1:2024/c', "
                 "b_key: '1:2024/c', shared: 2, a_count: 4, b_count: 4}];")
        admin_html = ctx.eval("folderOverlapsHtml()")
        self.assertEqual(admin_html.count("🔄 다시 확인"), 2)
        self.assertIn("recheckFolderOverlap(0)", admin_html)
        self.assertIn("recheckFolderOverlap(1)", admin_html)
        self.assertIn("cleanupFolderOverlap(0, 'a')", admin_html)
        ctx.eval("photoState.admin = false;")
        user_html = ctx.eval("folderOverlapsHtml()")
        self.assertNotIn("🔄 다시 확인", user_html)
        self.assertNotIn("recheckFolderOverlap", user_html)
        self.assertNotIn("photo-recheck-btn", user_html)


if __name__ == "__main__":
    unittest.main()
