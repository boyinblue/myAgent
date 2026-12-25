#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🗑️ 상세보기 중복 사본 파일별 삭제 · 상세보기 바깥 스크롤 잠금 회귀 테스트

1) POST /api/photos/<photo_id>/files/<file_id>/delete (관리자 전용 · 정리함 이동)
   · 비로그인 401 login_required · 비관리자 403 admin_required · CSRF(다른 출처) 403 csrf_failed
   · file_id 가 다른 사진 소속이면 404 not_found (아무것도 바꾸지 않음)
   · 살아 있는 사본이 2개 이상이면 하나를 정리함(.photo_trash/<batch>/…)으로 옮기고 나머지는 유지
     — 응답에 남은 파일 목록 · remaining_live_count · kept_photo_id · kept_rel_path
     — photo_trash 행에 kept_photo_id · kept_rel_path · reason='manual' 기록 (복원 가능)
   · 마지막 살아 있는 원본(삭제하면 0개가 되는 경우)은 409 last_file 로 차단
   · 이미 missing=1 인 행은 409 already_missing 으로 차단
2) dashboard.html
   · #photoViewer 파일 위치 목록은 photoViewerFilesHtml 로 그리고, 관리자이며 살아 있는 파일이
     2개 이상일 때만 각 파일 줄에 🗑️(.photo-viewer-file-del) 버튼을 붙입니다.
   · confirm 문구에 삭제할 정확한 경로(media:rel_path)와 '나머지 N개 … 유지 … 정리함 … 되돌릴 수 있음' 안내.
   · 삭제 성공 시 d.files 에서 그 파일을 빼고 refreshPhotoViewerFiles 로 즉시 다시 그립니다.
   · openPhotoViewer 는 body.photo-viewer-open 을 붙이고 closePhotoViewer 는 반드시 뗍니다.
   · 바깥 스크롤 잠금 CSS(body.photo-viewer-open overflow:hidden) 와 overscroll-behavior: contain.
   · 🔒 민감 보기 · 🙈 숨김 보기 버튼은 ON/OFF 모두 32×30px 아이콘 전용(문구는 aria-label·title).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_duplicate_file_delete_and_viewer_scroll.py' -v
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
from _login_helper import login_viewer, logout  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoDuplicateFileDeleteApiTest(unittest.TestCase):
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
        sha = hashlib.sha256(f"dup-delete-{self._n}".encode()).hexdigest()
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

    def row(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    # ---- 1. 권한 · 소속 검증 · CSRF ----

    def test_requires_login_and_admin(self):
        a = self.add_photo([(1, "2024/a/IMG.JPG", 0), (2, "backup/IMG.JPG", 0)],
                           on_disk=[(1, "2024/a/IMG.JPG"), (2, "backup/IMG.JPG")])
        path = f"/api/photos/{a['id']}/files/{a['file_ids'][0]}/delete"
        logout(self.client)
        resp = self.call("post", path, json={})
        self.assertEqual(resp.status_code, 401, resp.get_data(as_text=True)[:200])
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")
        # 비관리자 로그인 → 403 admin_required
        login_viewer(self.client)
        self.make_user()
        resp = self.call("post", path, json={})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual((resp.get_json() or {}).get("error"), ADMIN_ERROR)
        # 아무것도 바뀌지 않았습니다
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_trash"), 0)

    def test_csrf_rejects_cross_origin_browser_post(self):
        a = self.add_photo([(1, "2024/a/IMG.JPG", 0), (2, "backup/IMG.JPG", 0)],
                           on_disk=[(1, "2024/a/IMG.JPG"), (2, "backup/IMG.JPG")])
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{a['id']}/files/{a['file_ids'][0]}/delete", json={},
                         headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "csrf_failed")
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_trash"), 0)

    def test_rejects_file_id_belonging_to_other_photo(self):
        a = self.add_photo([(1, "2024/a/A.JPG", 0), (2, "backup/A.JPG", 0)],
                           on_disk=[(1, "2024/a/A.JPG"), (2, "backup/A.JPG")])
        b = self.add_photo([(1, "2024/b/B.JPG", 0), (2, "backup/B.JPG", 0)],
                           on_disk=[(1, "2024/b/B.JPG"), (2, "backup/B.JPG")])
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{a['id']}/files/{b['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 404, resp.get_data(as_text=True)[:200])
        self.assertEqual((resp.get_json() or {}).get("code"), "not_found")
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (b["file_ids"][0],)), 0)
        self.assertTrue((self.ssd_dir / "2024/b/B.JPG").is_file())
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_trash"), 0)

    # ---- 2. 중복 사본 하나만 정리함 이동 · 나머지 유지 ----

    def test_deletes_one_duplicate_to_trash_and_keeps_other(self):
        a = self.add_photo([(1, "2024/a/DUP.JPG", 0), (2, "backup/DUP.JPG", 0)],
                           on_disk=[(1, "2024/a/DUP.JPG"), (2, "backup/DUP.JPG")])
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{a['id']}/files/{a['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["moved"], 1)
        self.assertEqual(data["deleted_file_id"], a["file_ids"][0])
        self.assertEqual(data["remaining_live_count"], 1)
        self.assertEqual(data["kept_photo_id"], a["id"])
        self.assertEqual(data["kept_rel_path"], "backup/DUP.JPG")
        self.assertEqual(len(data["files"]), 2)
        missing_by_id = {f["id"]: f["missing"] for f in data["files"]}
        self.assertEqual(missing_by_id[a["file_ids"][0]], 1)
        self.assertEqual(missing_by_id[a["file_ids"][1]], 0)
        # DB: 정리함 이동 · kept 기록 · 나머지 유지
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 1)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][1],)), 0)
        tr = self.row("SELECT * FROM photo_trash WHERE photo_id = ?", (a["id"],))
        self.assertEqual(tr["reason"], "manual")
        self.assertEqual(tr["rel_path"], "2024/a/DUP.JPG")
        self.assertEqual(tr["kept_photo_id"], a["id"])
        self.assertEqual(tr["kept_rel_path"], "backup/DUP.JPG")
        # 파일: 원본 자리에서 사라지고 .photo_trash/<batch>/ 아래에 그대로 있음 (복원 가능)
        self.assertFalse((self.ssd_dir / "2024/a/DUP.JPG").exists())
        self.assertTrue((self.ssd_dir / tr["trash_rel_path"]).is_file())
        self.assertTrue((self.hdd_dir / "backup/DUP.JPG").is_file())
        # 사진 기록은 남아 있고 상세 API files 에도 반영됩니다
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertEqual({f["id"]: f["missing"] for f in d["files"]}[a["file_ids"][0]], 1)
        self.assertEqual(d["connected_live_count"], 1)

    # ---- 3. 마지막 살아 있는 원본 · 이미 정리된 행 차단 ----

    def test_blocks_deleting_last_live_file(self):
        a = self.add_photo([(1, "2024/a/ONLY.JPG", 0)], on_disk=[(1, "2024/a/ONLY.JPG")])
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{a['id']}/files/{a['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "last_file")
        self.assertEqual(data.get("live_count"), 1)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)
        self.assertTrue((self.ssd_dir / "2024/a/ONLY.JPG").is_file())
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_trash"), 0)

    def test_blocks_when_only_one_live_copy_remains_even_with_missing_row(self):
        a = self.add_photo([(1, "2024/a/LIVE.JPG", 0), (2, "backup/OLD.JPG", 1)],
                           on_disk=[(1, "2024/a/LIVE.JPG")])
        self.make_admin(True)
        # 살아 있는 마지막 1개는 차단
        resp = self.call("post", f"/api/photos/{a['id']}/files/{a['file_ids'][0]}/delete", json={})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual((resp.get_json() or {}).get("code"), "last_file")
        # 이미 missing=1 인 행은 already_missing
        resp = self.call("post", f"/api/photos/{a['id']}/files/{a['file_ids'][1]}/delete", json={})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual((resp.get_json() or {}).get("code"), "already_missing")
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (a["file_ids"][0],)), 0)


class PhotoDuplicateFileDeleteUiTest(unittest.TestCase):
    def test_file_rows_render_delete_button_only_for_admin_with_two_live_files(self):
        fn = _fn("photoViewerFilesHtml")
        self.assertIn("const deletable = viewerDeletableFiles(d);", fn)
        self.assertIn("const canDelete = photoState.admin && deletable.length >= 2;", fn)
        self.assertIn("photo-viewer-file-del", fn)
        self.assertIn("deleteViewerFile(${Number(d.id)}, ${Number(f.id)})", fn)
        self.assertIn("photo-viewer-file-row", fn)
        self.assertIn("<dt>파일 위치 (${files.length})</dt>", fn)
        self.assertIn("class=\"photo-viewer-files\">${photoViewerFilesHtml(d)}</div>", TEMPLATE)
        # viewerDeletableFiles: missing · 매체 연결 끊김 · 파일 없음은 삭제 대상에서 뺍니다
        dl = _fn("viewerDeletableFiles")
        self.assertIn("!f.missing && f.media_connected !== false && f.exists !== false", dl)

    def test_delete_viewer_file_confirm_and_immediate_refresh(self):
        fn = _fn("deleteViewerFile")
        self.assertIn("ensurePhotoAdmin()", fn)
        self.assertIn("나머지 ${remain}개 파일은 그대로 유지되며", fn)
        self.assertIn("정리함(.photo_trash)으로 이동", fn)
        self.assertIn("되돌릴 수 있습니다", fn)
        self.assertIn("삭제: ${label}", fn)
        self.assertIn("const label = `${file.media}:${file.rel_path}`;", fn)
        self.assertIn("postJson(`/api/photos/${photoId}/files/${fileId}/delete`, {})", fn)
        self.assertIn("d.files = files.filter((f) => Number(f.id) !== Number(fileId));", fn)
        self.assertIn("refreshPhotoViewerFiles(d);", fn)
        self.assertIn("showPhotoToast(", fn)
        # 삭제 후 버튼 재그리기 → 남은 파일이 1개면 canDelete 가 false 라 나머지 버튼도 사라짐
        self.assertIn("box.innerHTML = photoViewerFilesHtml(d);", _fn("refreshPhotoViewerFiles"))


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class PhotoDuplicateFileDeleteBehaviorTest(unittest.TestCase):
    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval("var photoState = { admin: true }; function escapeHtml(s) { return String(s); }")
        ctx.eval(_fn("viewerDeletableFiles"))
        ctx.eval(_fn("photoViewerFilesHtml"))
        return ctx

    def test_two_live_files_show_two_buttons_one_file_shows_none(self):
        ctx = self._ctx()
        two = '[{"id":7,"media":"SSD","media_id":1,"rel_path":"a/X.JPG","missing":0,"exists":true,"media_connected":true},' \
              '{"id":8,"media":"HDD","media_id":2,"rel_path":"b/X.JPG","missing":0,"exists":true,"media_connected":true}]'
        html = ctx.eval(f"photoViewerFilesHtml({{id: 5, files: {two}}})")
        self.assertEqual(html.count("photo-viewer-file-del"), 2)
        self.assertIn("deleteViewerFile(5, 7)", html)
        self.assertIn("deleteViewerFile(5, 8)", html)
        self.assertIn("파일 위치 (2)", html)
        one = '[{"id":7,"media":"SSD","media_id":1,"rel_path":"a/X.JPG","missing":0,"exists":true,"media_connected":true}]'
        html = ctx.eval(f"photoViewerFilesHtml({{id: 5, files: {one}}})")
        self.assertNotIn("photo-viewer-file-del", html)
        self.assertIn("파일 위치 (1)", html)

    def test_non_admin_or_unusable_copy_hides_buttons(self):
        ctx = self._ctx()
        two = '[{"id":7,"media":"SSD","media_id":1,"rel_path":"a/X.JPG","missing":0,"exists":true,"media_connected":true},' \
              '{"id":8,"media":"HDD","media_id":2,"rel_path":"b/X.JPG","missing":0,"exists":true,"media_connected":true}]'
        html = ctx.eval(f"photoState.admin = false; photoViewerFilesHtml({{id: 5, files: {two}}})")
        self.assertNotIn("photo-viewer-file-del", html)
        # 한 장은 missing=1, 한 장은 exists=false → 살아 있는 파일이 1개 뿐이라 버튼 없음
        mixed = '[{"id":7,"media":"SSD","media_id":1,"rel_path":"a/X.JPG","missing":0,"exists":false,"media_connected":true},' \
                '{"id":8,"media":"HDD","media_id":2,"rel_path":"b/X.JPG","missing":1,"exists":false,"media_connected":true}]'
        html = ctx.eval(f"photoState.admin = true; photoViewerFilesHtml({{id: 5, files: {mixed}}})")
        self.assertNotIn("photo-viewer-file-del", html)
        self.assertIn("(파일 없음)", html)
        self.assertIn("(사라짐)", html)


class PhotoViewerScrollLockTest(unittest.TestCase):
    def test_body_scroll_lock_css_and_overscroll_contain(self):
        self.assertIn("html.photo-viewer-open, body.photo-viewer-open { overflow: hidden; overscroll-behavior: none; }", TEMPLATE)
        viewer_rule = TEMPLATE[TEMPLATE.index(".photo-viewer {"):]
        viewer_rule = viewer_rule[:viewer_rule.index("}")]
        self.assertIn("overscroll-behavior: contain;", viewer_rule)
        info_rule = TEMPLATE[TEMPLATE.index(".photo-viewer-info {"):]
        info_rule = info_rule[:info_rule.index("}")]
        self.assertIn("overflow-y: auto;", info_rule)
        self.assertIn("overscroll-behavior: contain;", info_rule)

    def test_viewer_open_locks_and_close_unlocks_body_scroll(self):
        opener = _fn("openPhotoViewer")
        self.assertIn("viewer.style.display = 'flex';", opener)
        self.assertIn("setPhotoViewerScrollLock(true);", opener)
        self.assertLess(opener.index("viewer.style.display = 'flex';"),
                        opener.index("setPhotoViewerScrollLock(true);"))
        lock_fn = _fn("setPhotoViewerScrollLock")
        self.assertIn("document.documentElement.classList.toggle('photo-viewer-open', !!on);", lock_fn)
        self.assertIn("document.body.classList.toggle('photo-viewer-open', !!on);", lock_fn)
        closer = _fn("closePhotoViewer")
        self.assertIn("document.getElementById('photoViewer').style.display = 'none';", closer)
        self.assertIn("setPhotoViewerScrollLock(false);", closer)
        # 뷰어를 직접 숨기는 곳은 closePhotoViewer 한 곳뿐이라 어떤 닫기 경로든 스크롤 잠금이 풀립니다
        self.assertEqual(TEMPLATE.count("getElementById('photoViewer').style.display = 'none'"), 1,
                         "뷰어를 직접 숨기는 코드가 closePhotoViewer 밖에 있는지 확인")
        # 배경 클릭 · ✕ 버튼 · Esc 모두 closePhotoViewer 를 부릅니다
        self.assertIn("onclick=\"if(event.target===this) closePhotoViewer()\"", TEMPLATE)
        self.assertIn("onclick=\"closePhotoViewer()\">✕</button>", TEMPLATE)
        self.assertIn("if (ev.key === 'Escape') closePhotoViewer();", TEMPLATE)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_scroll_lock_helper_toggles_both_document_and_body(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function __cls() { var s = {}; return { toggle: function (c, on) { s[c] = !!on; }, has: function (c) { return !!s[c]; } }; }
          var document = { documentElement: { classList: __cls() }, body: { classList: __cls() } };
        """)
        ctx.eval(_fn("setPhotoViewerScrollLock"))
        ctx.eval("setPhotoViewerScrollLock(true);")
        self.assertEqual(ctx.eval("document.documentElement.classList.has('photo-viewer-open')"), True)
        self.assertEqual(ctx.eval("document.body.classList.has('photo-viewer-open')"), True)
        ctx.eval("setPhotoViewerScrollLock(false);")
        self.assertEqual(ctx.eval("document.documentElement.classList.has('photo-viewer-open')"), False)
        self.assertEqual(ctx.eval("document.body.classList.has('photo-viewer-open')"), False)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class PhotoHiddenButtonIconOnlyBehaviorTest(unittest.TestCase):
    def test_hidden_button_is_icon_only_in_on_and_off_states(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var btn = { textContent: '', title: '', attrs: {}, classes: {},
            classList: { toggle: function (c, on) { this._on = !!on; }, contains: function () { return !!this._on; } },
            setAttribute: function (k, v) { this.attrs[k] = String(v); } };
          var document = { getElementById: function (id) { return id === 'photoHiddenBtn' ? btn : null; } };
          var photoState = { admin: true, showHidden: false };
          function photoHiddenOn() { return photoState.admin && !!photoState.showHidden; }
        """)
        ctx.eval(_fn("renderPhotoHiddenBtn"))
        ctx.eval("renderPhotoHiddenBtn();")
        self.assertEqual(ctx.eval("btn.textContent"), "🙈")
        self.assertEqual(ctx.eval("btn.attrs['aria-label']"), "숨김 사진 보기")
        self.assertEqual(ctx.eval("btn.attrs['aria-pressed']"), "false")
        ctx.eval("photoState.showHidden = true; renderPhotoHiddenBtn();")
        self.assertEqual(ctx.eval("btn.textContent"), "🙈")
        self.assertEqual(ctx.eval("btn.attrs['aria-label']"), "숨김 사진 보는 중")
        self.assertEqual(ctx.eval("btn.attrs['aria-pressed']"), "true")


if __name__ == "__main__":
    unittest.main()
