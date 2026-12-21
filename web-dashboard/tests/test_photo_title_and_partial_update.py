#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 제목 편집 · 삭제/회전 부분 DOM 갱신 회귀 테스트

- photo_index.migrate(): 예전 photo_flags 표에 user_title 컬럼을 보탭니다.
- POST/PATCH /api/photos/<id>/title (관리자 전용):
  · 사람이 붙인 제목이 목록 라벨·상세 제목에서 가장 먼저 보이고,
  · 빈 문자열은 사용자 제목 해제(설명·폴더·태그 기본 제목으로 되돌림),
  · 200자 제한, 잘못된 본문 400,
  · AI 재분석(photo_ai.save_result)이 사용자 제목을 덮어쓰지 않습니다.
- 삭제 응답(일괄 삭제·사라진 파일 DB 정리)에 deleted_photo_ids 가 함께 옵니다.
- dashboard.html 배선: photoState.items 추적, 회전/삭제 뒤 전체 재로딩 없이 카드만 갱신,
  관리자 전용 제목 편집(✏️, Enter 저장·Esc 취소) UI.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import json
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
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-18"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class MigrateUserTitleTest(unittest.TestCase):
    def test_migrate_adds_user_title_to_old_photo_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE photo_flags (sha256 TEXT PRIMARY KEY, sensitive INTEGER DEFAULT 0, "
                "rotation INTEGER DEFAULT 0, liked INTEGER DEFAULT 0, note TEXT, view_count INTEGER DEFAULT 0, "
                "click_count INTEGER DEFAULT 0, updated_at TEXT)")
            conn.execute("INSERT INTO photo_flags (sha256, note) VALUES ('legacy', '메모')")
            conn.commit()
            conn.close()

            conn = pix.connect(db_path)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
                self.assertIn("user_title", cols)
                row = conn.execute("SELECT note, user_title FROM photo_flags WHERE sha256 = 'legacy'").fetchone()
                self.assertEqual((row["note"], row["user_title"]), ("메모", None))
            finally:
                conn.close()


class PhotoTitleApiTest(unittest.TestCase):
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
        photos._schema_ready.clear()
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

    def add_photo(self, *, note=None, tags=(), sensitive=False, video=False, on_disk=True, missing=False):
        self._n += 1
        sha = hashlib.sha256(f"title-test-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', ?, ?, ?)",
                (sha, "video" if video else "image", f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            rel = f"2026/12/IMG_{pid}.JPG"
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel, rel.rsplit("/", 1)[-1], 1 if missing else 0)).lastrowid
            if note is not None:
                conn.execute("INSERT INTO photo_flags (sha256, note, updated_at) VALUES (?, ?, ?)",
                             (sha, note, pix.now_iso()))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            conn.commit()
            if on_disk and not missing and not video:
                p = self.ssd_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "sha256": sha, "file_id": fid, "rel": rel}
        finally:
            conn.close()

    # ---- 권한 ----

    def test_non_admin_cannot_edit_title(self):
        p = self.add_photo()
        self.make_admin(False)
        for method in ("post", "patch"):
            resp = self.call(method, f"/api/photos/{p['id']}/title", json={"title": "가로채기"})
            self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
            data = resp.get_json()
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)

    # ---- 저장·표시 우선순위 ----

    def test_set_title_prioritized_in_list_and_detail(self):
        p = self.add_photo(note="메모 첫 줄\n둘째 줄", tags=("여행",))
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"title": "  제주도 가족여행  "})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["title"], "제주도 가족여행")
        self.assertEqual(data["user_title"], "제주도 가족여행")
        self.assertEqual(data["label"], {"text": "제주도 가족여행", "kind": "title"})

        listed = self.call("get", "/api/photos?per_page=60").get_json()["items"][0]
        self.assertEqual(listed["title"], "제주도 가족여행")
        self.assertEqual(listed["user_title"], "제주도 가족여행")
        self.assertEqual(listed["label"], {"text": "제주도 가족여행", "kind": "title"})

        detail = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertEqual(detail["title"], "제주도 가족여행")
        self.assertEqual(detail["user_title"], "제주도 가족여행")
        self.assertEqual(detail["label"]["kind"], "title")

        # PATCH 도 같은 방식으로 동작합니다
        resp = self.call("patch", f"/api/photos/{p['id']}/title", json={"title": "새 제목"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["title"], "새 제목")

    def test_admin_can_title_sensitive_photo_without_show_sensitive(self):
        p = self.add_photo(sensitive=True)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"title": "민감 사진 제목"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["title"], "민감 사진 제목")
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT user_title FROM photo_flags WHERE sha256 = ?", (p["sha256"],)).fetchone()[0],
                             "민감 사진 제목")
        finally:
            conn.close()

    def test_empty_title_clears_to_default_title(self):
        p = self.add_photo(note="메모 첫 줄\n둘째 줄", tags=("여행",))
        self.make_admin(True)
        self.assertEqual(self.call("post", f"/api/photos/{p['id']}/title", json={"title": "임시"}).status_code, 200)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"title": "   "})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["user_title"], "")
        self.assertEqual(data["title"], "메모 첫 줄")
        self.assertEqual(data["label"], {"text": "메모 첫 줄", "kind": "note"})
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertIsNone(conn.execute("SELECT user_title FROM photo_flags WHERE sha256 = ?", (p["sha256"],)).fetchone()[0])
        finally:
            conn.close()

    def test_title_validation_limit_and_bad_body(self):
        p = self.add_photo()
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"title": "가" * 201})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("200자", resp.get_json()["error"])
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"nope": "x"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json=[1, 2])
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", f"/api/photos/{p['id']}/title", json={"title": {"a": 1}})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/photos/999999/title", json={"title": "없음"})
        self.assertEqual(resp.status_code, 404)

    def test_reanalysis_does_not_overwrite_user_title(self):
        p = self.add_photo()
        self.make_admin(True)
        self.call("post", f"/api/photos/{p['id']}/title", json={"title": "내가 붙인 제목"})
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "test-model", result={
                "caption": "AI 가 새로 쓴 설명", "text": "", "raw": "{}", "tags": ["바다", "여행"],
                "hints": [], "comment": "", "sensitive": False,
            })
        finally:
            conn.close()
        detail = self.call("get", f"/api/photos/{p['id']}").get_json()
        self.assertEqual(detail["user_title"], "내가 붙인 제목")
        self.assertEqual(detail["title"], "내가 붙인 제목")
        self.assertEqual(detail["ai"]["caption"], "AI 가 새로 쓴 설명")


class PartialUpdateApiTest(unittest.TestCase):
    """삭제 응답에 화면이 카드만 즉시 치울 수 있도록 deleted_photo_ids 가 옵니다."""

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
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()
            sess.pop("role", None)

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, rel_path, *, on_disk=True, missing=False):
        sha = hashlib.sha256(f"partial-{rel_path}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel_path, rel_path.rsplit("/", 1)[-1], 1 if missing else 0)).lastrowid
            conn.commit()
            if on_disk and not missing:
                p = self.ssd_dir / rel_path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "file_id": fid}
        finally:
            conn.close()

    def test_bulk_delete_returns_deleted_photo_ids(self):
        live = self.add_photo("2026/12/LIVE.JPG")
        gone = self.add_photo("2026/12/GONE.JPG", on_disk=False)
        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [live["id"]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json().get("deleted_photo_ids"), [live["id"]])
        # 원본이 이미 없는 사진은 아직 cards 에 남아 있으므로 deleted_photo_ids 에 없습니다 (409 → DB 삭제 단계로)
        resp = self.call("post", "/api/photos/bulk/delete", json={"ids": [gone["id"]]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json().get("code"), "source_missing")

    def test_missing_purge_and_absent_purge_return_deleted_photo_ids(self):
        orphan = self.add_photo("2026/12/OLD.JPG", missing=True)
        absent = self.add_photo("2026/12/ABSENT.JPG", on_disk=False)
        resp = self.call("post", "/api/photos/missing/purge", json={"file_ids": [orphan["file_id"]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json().get("deleted_photo_ids"), [orphan["id"]])
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [absent["file_id"]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json().get("deleted_photo_ids"), [absent["id"]])


class PartialUpdateTemplateTest(unittest.TestCase):
    def test_photo_state_tracks_items_and_total(self):
        body = _fn("photoCell")   # 템플릿이 정상 파싱되는지 확인용
        self.assertIn("photo-cell", body)
        self.assertIn("items: {}, total: 0", TEMPLATE)
        reload_body = _fn("reloadPhotos")
        self.assertIn("photoState.items = {};", reload_body)
        self.assertIn("photoState.total = 0;", reload_body)

    def test_rotate_updates_item_and_thumbnail_without_full_reload(self):
        body = _fn("rotatePhoto")
        self.assertIn("photoState.items[id].rotation = data.rotation;", body)
        self.assertIn('photo-cell[data-id="${id}"] img', body)
        self.assertIn('photo-day-cell[data-cover-id="${id}"] img', body)
        self.assertNotIn("reloadPhotos", body)
        self.assertNotIn("loadPhotos", body)

    def test_delete_flows_remove_only_cards_and_fix_counts(self):
        for name in ("bulkDeleteSelected", "purgeAbsentFromViewer", "purgePhotoMissing", "deletePhotoFile"):
            body = _fn(name)
            self.assertNotIn("reloadPhotos", body, name)
            self.assertNotIn("refreshAfterBulk", body, name)
            self.assertNotIn("loadPhotoFacets", body, name)
        self.assertIn("removePhotosFromView(gone)", _fn("bulkDeleteSelected"))
        self.assertIn("removePhotosFromView(gone)", _fn("purgeAbsentFromViewer"))
        self.assertIn("removePhotosFromView(gone)", _fn("purgePhotoMissing"))
        self.assertIn("removePhotosFromView([photoId])", _fn("deletePhotoFile"))
        helper = _fn("removePhotosFromView")
        for needle in ("delete photoState.items[id];", "photoState.selected.delete(id);",
                       "bumpPhotoTotal(-removed)", "bumpDayPhotoCount(-removed)",
                       ".photo-cell[data-id]"):
            self.assertIn(needle, helper, needle)

    def test_title_edit_ui_is_admin_only_and_updates_in_place(self):
        row = _fn("photoTitleRowHtml")
        self.assertIn("photoState.admin", row)
        self.assertIn("editPhotoTitle(${d.id})", row)
        self.assertIn("photoViewerTitleEdit", row)
        edit = _fn("editPhotoTitle")
        for needle in ("photoTitleInput", "photoTitleSave", "ev.key === 'Enter'", "ev.key === 'Escape'",
                       "savePhotoTitle(id)", "cancelPhotoTitleEdit(id)"):
            self.assertIn(needle, edit, needle)
        save = _fn("savePhotoTitle")
        self.assertIn("/api/photos/${id}/title${sens}", save)
        self.assertIn("applyPhotoTitleUpdate(id, data)", save)
        apply = _fn("applyPhotoTitleUpdate")
        for needle in ("photoState.viewerDetail.title = data.title || '';",
                       "photoState.items[id]", "it.label = data.label",
                       "cap.innerHTML = photoCapHtml(it)", "img.alt = photoDisplayTitle(it)"):
            self.assertIn(needle, apply, needle)
        self.assertIn("photoTitleRowHtml(d)", _fn("openPhotoViewer"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_title_row_hides_edit_for_non_admin(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoState = { admin: true };")
        ctx.eval(_fn("photoDisplayTitle"))
        ctx.eval(_fn("photoTitleRowHtml"))
        admin_html = ctx.eval("photoTitleRowHtml({id: 7, title: '가족 여행', user_title: '가족 여행', media_type: 'image'})")
        self.assertIn("가족 여행", admin_html)
        self.assertIn("editPhotoTitle(7)", admin_html)
        self.assertIn("✏️", admin_html)
        ctx.eval("photoState.admin = false;")
        user_html = ctx.eval("photoTitleRowHtml({id: 7, title: '가족 여행', user_title: '가족 여행', media_type: 'image'})")
        self.assertIn("가족 여행", user_html)
        self.assertNotIn("✏️", user_html)
        self.assertNotIn("editPhotoTitle", user_html)


if __name__ == "__main__":
    unittest.main()
