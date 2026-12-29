#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🗑 사라진 파일 (원본 없음 · missing = 1) 현황 · DB 정리 회귀 테스트

- GET /api/photos/missing: 관리자 전용(비관리자·비로그인 403 admin_required),
  missing_files_count · orphan_photos_count · in_trash_count · items
  (file_id·photo_id·rel_path·media_id·media·last_seen_at·orphan·in_trash·size_bytes·taken_at·format·media_type) · limit/offset.
  활성 정리함(photo_trash: restored_at IS NULL AND purged_at IS NULL)에 있는 missing = 1 파일은
  정상 정리한 파일이라 목록·개수에서 제외하고 in_trash_count(제외한 수)로만 셉니다.
- POST /api/photos/missing/purge: file_ids 지정/생략(전체) 정리. missing = 0 인 살아 있는 파일과
  활성 정리함(photo_trash)에 있어 되돌릴 수 있는 파일은 절대 건드리지 않습니다.
  살아 있는 사본이 남은 사진은 절대 건드리지 않습니다. 남은 파일이 없어진 사진은 photos 와
  딸린 정보(photo_ai·photo_flags·photo_tags·photo_links·photo_similar_pairs·photo_faces)까지
  한 트랜잭션에서 정리하고 캐시를 비웁니다.
- 서버 안전 가드(verify: true 또는 file_ids 지정): 매체 연결 fresh 확인 실패는 409 media_unmounted,
  파일이 아직 있으면 409 file_present, 설정 밖 매체·매체 밖 경로·권한/I/O 오류는 409 verify_failed 로
  아무것도 지우지 않고 거부합니다. 통과한 absent 대상만 정리합니다.
- dashboard.html 배선(체크박스·전체 선택·선택 항목 정리·verify 전송·사진 관리 페이지 · 관리자 블록 · JS 구문) 확인.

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

try:
    import quickjs
except Exception:  # pragma: no cover
    quickjs = None

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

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


class PhotoMissingApiTest(unittest.TestCase):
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

    def unmount_media(self, name):
        for m in self.media:
            if m["name"] == name:
                m["path"] = str(Path(self.tmp.name) / f"{name}_unmounted")
        photos.forget_mounts()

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

    def add_photo(self, files, *, flags=False, tags=(), ai=False, links=(), faces=0, trash=False, on_disk=()):
        """files: [(media_id, rel_path, missing)] — 한 사진(같은 sha256)에 파일 행들을 붙입니다.
        on_disk: 실제 파일을 만들 (media_id, rel_path) 목록."""
        self._n += 1
        sha = hashlib.sha256(f"missing-photo-{self._n}".encode()).hexdigest()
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
                if trash and missing:
                    conn.execute(
                        "INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, "
                        "trash_rel_path, moved_at) VALUES ('20261219-01-manual', 'manual', ?, ?, ?, ?, ?, ?)",
                        (sha, pid, media_id, rel, f".photo_trash/20261219-01-manual/{rel}", pix.now_iso()))
            if flags:
                conn.execute("INSERT INTO photo_flags (sha256, liked, note, updated_at) VALUES (?, 1, '메모', ?)",
                             (sha, pix.now_iso()))
            for tag in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
            if ai:
                conn.execute("INSERT INTO photo_ai (sha256, caption, analyzed_at) VALUES (?, '설명', ?)",
                             (sha, pix.now_iso()))
            for url in links:
                conn.execute("INSERT INTO photo_links (sha256, url, title, created_at) VALUES (?, ?, '링크', ?)",
                             (sha, url, pix.now_iso()))
            now = pix.now_iso()
            for _ in range(faces):
                conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, created_at, updated_at) "
                    "VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.9, ?, ?)", (sha, now, now))
            conn.commit()
            roots = {1: self.ssd_dir, 2: self.hdd_dir}
            for media_id, rel in on_disk:
                fp = roots[media_id] / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "sha256": sha, "file_ids": file_ids}
        finally:
            conn.close()

    def scalar(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    # ---- 1. 관리자 전용 (비관리자 · 비로그인 403 admin_required) ----

    def test_endpoints_require_admin(self):
        self.add_photo([(1, "2024/a/IMG_1.JPG", 1)])
        self.make_user()
        checks = [("get", "/api/photos/missing", {}),
                  ("post", "/api/photos/missing/purge", {"json": {}})]
        for method, path, kw in checks:
            resp = self.call(method, path, **kw)
            self.assertEqual(resp.status_code, 403, f"{method} {path}: {resp.status_code}")
            data = resp.get_json() or {}
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE missing = 1"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 1)
        # 비로그인 + 로컬 모드 꺼짐도 같은 403
        self.make_admin(False)
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            for method, path, kw in checks:
                resp = getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "203.0.113.9"}, **kw)
                self.assertEqual(resp.status_code, 403, f"{method} {path}: {resp.status_code}")
                self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 1)

    # ---- 2. missing_files_count · orphan_photos_count · items 정확성 ----

    def test_counts_and_items_orphan_vs_live_copy(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 1), (2, "2024/a/IMG_1.JPG", 0)])   # 사라진 행 + 살아 있는 사본
        b = self.add_photo([(1, "2024/b/IMG_2.JPG", 1)])                                # 사라진 행 하나뿐 (단독 원본)
        c = self.add_photo([(1, "2024/c/IMG_3.JPG", 0)])                                # 살아 있는 행만
        d = self.add_photo([(1, "2024/d/IMG_4.JPG", 1), (2, "backup/IMG_4.JPG", 1)])    # 사라진 행 둘뿐
        self.make_admin(True)
        resp = self.call("get", "/api/photos/missing")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["missing_files_count"], 4)   # a 1 + b 1 + d 2
        self.assertEqual(data["orphan_photos_count"], 2)   # b, d (a 는 살아 있는 사본이 있음)
        self.assertEqual(len(data["items"]), 4)
        by_file = {it["file_id"]: it for it in data["items"]}
        for item in data["items"]:
            for key in ("file_id", "photo_id", "rel_path", "media_id", "media", "last_seen_at", "orphan", "in_trash",
                        "size_bytes", "taken_at", "format", "media_type"):
                self.assertIn(key, item)
        a_item = by_file[a["file_ids"][0]]
        self.assertFalse(a_item["orphan"])
        self.assertEqual(a_item["photo_id"], a["id"])
        self.assertEqual(a_item["media"], "SSD")
        self.assertEqual(a_item["rel_path"], "2024/a/IMG_1.JPG")
        self.assertEqual(a_item["last_seen_at"], "2026-12-19T10:00:00")
        self.assertFalse(a_item["in_trash"])
        self.assertEqual(a_item["size_bytes"], 1234)
        self.assertEqual(a_item["taken_at"], "2026-12-18T09:00:00")
        self.assertEqual(a_item["format"], "JPEG")
        self.assertEqual(a_item["media_type"], "image")
        self.assertTrue(by_file[b["file_ids"][0]]["orphan"])
        self.assertTrue(by_file[d["file_ids"][0]]["orphan"])
        self.assertTrue(by_file[d["file_ids"][1]]["orphan"])
        self.assertEqual(by_file[d["file_ids"][1]]["media"], "HDD")
        self.assertNotIn(c["file_ids"][0], by_file)
        # 단독 원본이 먼저, limit/offset 으로 나눠 보기
        page1 = self.call("get", "/api/photos/missing?limit=2").get_json()
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(page1["limit"], 2)
        self.assertTrue(all(it["orphan"] for it in page1["items"]))
        page2 = self.call("get", "/api/photos/missing?limit=2&offset=2").get_json()
        self.assertEqual(len(page2["items"]), 2)
        self.assertEqual({it["file_id"] for it in page1["items"]} & {it["file_id"] for it in page2["items"]}, set())
        self.assertEqual({it["file_id"] for it in page1["items"] + page2["items"]}, set(by_file))
        # limit 은 최대 500 (잘못된 값은 기본값)
        self.assertEqual(self.call("get", "/api/photos/missing?limit=99999").get_json()["limit"], 500)
        self.assertEqual(self.call("get", "/api/photos/missing?limit=abc").get_json()["limit"], 100)

    # ---- 3. 정리는 살아 있는 파일(missing=0) · 살아 있는 사본이 남은 사진을 절대 건드리지 않음 ----

    def test_purge_never_touches_live_files_or_photos_with_live_copy(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 1), (2, "2024/a/IMG_1.JPG", 0)],
                           flags=True, tags=["가족"])
        b = self.add_photo([(1, "2024/b/IMG_2.JPG", 1)], flags=True)
        c = self.add_photo([(1, "2024/c/IMG_3.JPG", 0)], flags=True)
        self.make_admin(True)
        # 살아 있는 파일 id 를 섞어 보내도 missing = 1 인 행만 지웁니다
        resp = self.call("post", "/api/photos/missing/purge",
                         json={"file_ids": [a["file_ids"][0], c["file_ids"][0], 999999]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["deleted_files"], 1)
        self.assertEqual(data["deleted_photos"], 0)          # a 에는 살아 있는 사본이 남음
        self.assertEqual(data["remaining_missing_files"], 1)  # b 는 아직
        # 살아 있는 파일·사진·정보는 그대로
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (c["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (a["file_ids"][1],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (a["sha256"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?", (a["sha256"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (b["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (b["sha256"],)), 1)
        # 이제 전체 정리: 남은 b 의 사라진 행만 지우고 b 의 사진 정보까지 정리합니다
        data = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual(data["deleted_files"], 1)
        self.assertEqual(data["deleted_photos"], 1)
        self.assertEqual(data["remaining_missing_files"], 0)
        self.assertEqual(data["remaining_orphan_photos"], 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (b["id"],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (b["sha256"],)), 0)
        # 살아 있던 c 와 a 의 사본·정보는 그대로
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (c["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE photo_id = ?", (a["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (c["sha256"],)), 1)

    # ---- 4. file_ids 일부 정리 · 전체 정리 · 멱등성 · 입력 검증 ----

    def test_purge_specific_file_ids_then_all(self):
        d = self.add_photo([(1, "2024/d/IMG_4.JPG", 1), (2, "backup/IMG_4.JPG", 1)])
        self.make_admin(True)
        data = self.call("post", "/api/photos/missing/purge", json={"file_ids": [d["file_ids"][0]]}).get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["remaining_missing_files"]),
                         (1, 0, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (d["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE photo_id = ?", (d["id"],)), 1)
        # file_ids 생략(또는 빈 목록) = missing = 1 전체 정리
        data = self.call("post", "/api/photos/missing/purge", json={"file_ids": []}).get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["remaining_missing_files"]),
                         (1, 1, 0))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (d["id"],)), 0)
        # 다시 부르면 아무것도 지우지 않습니다 (idempotent)
        data = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["remaining_missing_files"]),
                         (0, 0, 0))

    def test_purge_validates_body(self):
        self.add_photo([(1, "2024/a/IMG_1.JPG", 1)])
        self.make_admin(True)
        for body in ({"file_ids": "1"}, {"file_ids": [True]}, {"file_ids": ["abc"]}, {"file_ids": [{"x": 1}]}):
            resp = self.call("post", "/api/photos/missing/purge", json=body)
            self.assertEqual(resp.status_code, 400, f"{body!r} → {resp.status_code}")
        resp = self.call("post", "/api/photos/missing/purge", json=[1, 2])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE missing = 1"), 1)

    # ---- 5. 고아 사진 + 딸린 정보 정리 · 캐시 무효화 ----

    def test_purge_cleans_dependent_rows_and_invalidates_caches(self):
        victim = self.add_photo([(1, "2024/x/IMG_1.JPG", 1)], flags=True, tags=["여행"],
                                ai=True, links=["https://example.com/1"], faces=2)
        live = self.add_photo([(1, "2024/y/IMG_2.JPG", 0)], flags=True, tags=["여행"],
                              ai=True, links=["https://example.com/2"], faces=1)
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, 3)", (victim["id"], live["id"]))
        conn.commit()
        conn.close()
        # 캐시에 값이 남아 있는 상태를 만듭니다
        photos._similar_cache["x"] = [1]
        photos._facets_cache[("x",)] = (9e18, {"total": 1})
        photos._tags_cache[("x",)] = (9e18, {"tags": []})
        photos._tag_weights_cache[("x",)] = (9e18, {"weights": {}})
        self.make_admin(True)
        data = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"]), (1, 1))
        self.assertGreaterEqual(data["deleted_extras"], 1 + 1 + 1 + 1 + 2)   # 링크·AI·태그·플래그·얼굴 2
        for table in ("photo_ai", "photo_flags", "photo_tags", "photo_links", "photo_faces"):
            self.assertEqual(self.scalar(f"SELECT COUNT(*) FROM {table} WHERE sha256 = ?", (victim["sha256"],)),
                             0, table)
            self.assertGreaterEqual(
                self.scalar(f"SELECT COUNT(*) FROM {table} WHERE sha256 = ?", (live["sha256"],)), 1, table)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_similar_pairs WHERE a = ? OR b = ?",
                                     (victim["id"], victim["id"])), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (live["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (live["file_ids"][0],)), 1)
        # 캐시 무효화
        self.assertNotIn("x", photos._similar_cache)
        self.assertEqual(photos._facets_cache, {})
        self.assertEqual(photos._tags_cache, {})
        self.assertEqual(photos._tag_weights_cache, {})

    def test_active_trash_entry_is_excluded_and_purge_skips_it(self):
        """활성 정리함(photo_trash: 되돌릴 수 있는)에 있는 missing = 1 파일은 사라진 파일로 세지 않고,
        DB 정리(전체·file_ids)에서도 건너뜁니다 (되돌리면 photo_files 행이 missing = 0 으로 되살아나야 함).
        영구 삭제(purged_at) 뒤에도 photo_files.missing = 1 이 남아 있으면 다시 사라진 파일로 보입니다."""
        t = self.add_photo([(1, "2024/t/IMG_1.JPG", 1)], flags=True, tags=["복구"], trash=True)
        self.make_admin(True)
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual(data["missing_files_count"], 0)
        self.assertEqual(data["orphan_photos_count"], 0)
        self.assertEqual(data["in_trash_count"], 1)
        self.assertEqual(data["items"], [])
        # 전체 정리 · file_ids 정리 모두 활성 정리함 행은 건너뜁니다
        res = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (0, 0, 1))
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [t["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (0, 0, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (t["file_ids"][0],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (t["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (t["sha256"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?", (t["sha256"],)), 1)
        # 영구 삭제(purged_at) 뒤에는 다시 사라진 파일로 보이고 정리할 수 있습니다
        conn = pix.connect(self.db_path)
        conn.execute("UPDATE photo_trash SET purged_at = ? WHERE photo_id = ?", (pix.now_iso(), t["id"]))
        conn.commit()
        conn.close()
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["orphan_photos_count"], data["in_trash_count"]),
                         (1, 1, 0))
        self.assertEqual(data["items"][0]["file_id"], t["file_ids"][0])
        self.assertFalse(data["items"][0]["in_trash"])
        res = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (1, 1, 0))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (t["id"],)), 0)

    # ---- 6. 서버 안전 가드 (verify: true 또는 file_ids 지정) ----

    def test_verify_rejects_file_present_all_or_nothing(self):
        """verify=true 또는 file_ids 지정 시 디스크에 파일이 아직 있으면 409 file_present 로 거부하고
        아무것도 지우지 않습니다 (한 요청 안의 다른 대상 파일 행도 그대로)."""
        a = self.add_photo([(1, "2024/a/STILL.JPG", 1)], on_disk=[(1, "2024/a/STILL.JPG")])
        b = self.add_photo([(1, "2024/b/GONE.JPG", 1)])
        self.make_admin(True)
        for body in ({"verify": True},
                     {"file_ids": [a["file_ids"][0], b["file_ids"][0]], "verify": True},
                     {"file_ids": [a["file_ids"][0]]}):
            resp = self.call("post", "/api/photos/missing/purge", json=body)
            self.assertEqual(resp.status_code, 409, f"{body!r} → {resp.get_data(as_text=True)[:300]}")
            data = resp.get_json()
            self.assertEqual(data.get("code"), "file_present")
            self.assertEqual(data.get("present_file_ids"), [a["file_ids"][0]])
        self.assertTrue((self.ssd_dir / "2024/a/STILL.JPG").is_file())
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE missing = 1"), 2)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 2)

    def test_verify_rejects_media_unmounted_all_or_nothing(self):
        a = self.add_photo([(1, "2024/a/SSD.JPG", 1)])
        b = self.add_photo([(2, "2024/b/HDD.JPG", 1)])
        self.make_admin(True)
        self.unmount_media("SSD")
        for body in ({"verify": True},
                     {"file_ids": [a["file_ids"][0], b["file_ids"][0]], "verify": True}):
            resp = self.call("post", "/api/photos/missing/purge", json=body)
            self.assertEqual(resp.status_code, 409, f"{body!r} → {resp.get_data(as_text=True)[:300]}")
            data = resp.get_json()
            self.assertEqual(data.get("code"), "media_unmounted")
            self.assertEqual(data.get("unmounted_file_ids"), [a["file_ids"][0]])
        # 연결된 HDD 쪽 대상도 함께 지우지 않습니다 (검증 통과 전 거부)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE missing = 1"), 2)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 2)

    def test_verify_failed_for_unknown_media_outside_path_and_oserror(self):
        nas = self.add_photo([(3, "2024/a/NAS.JPG", 1)])            # config.media 에 없는 매체
        escape = self.add_photo([(1, "../escape.JPG", 1)])          # 매체 루트 밖 경로
        noperm = self.add_photo([(1, "2024/a/NOPERM.JPG", 1)])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/missing/purge", json={"file_ids": [nas["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:300])
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        self.assertEqual(resp.get_json().get("unverified_file_ids"), [nas["file_ids"][0]])
        resp = self.call("post", "/api/photos/missing/purge", json={"file_ids": [escape["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:300])
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        self.assertEqual(resp.get_json().get("unverified_file_ids"), [escape["file_ids"][0]])
        target = (self.ssd_dir / "2024/a/NOPERM.JPG").resolve()
        orig_stat = Path.stat

        def fake_stat(self_path, *args, **kwargs):
            if str(self_path) == str(target):
                raise PermissionError(13, "Permission denied")
            return orig_stat(self_path, *args, **kwargs)

        with mock.patch.object(Path, "stat", fake_stat):
            resp = self.call("post", "/api/photos/missing/purge", json={"verify": True})
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True)[:300])
        self.assertEqual((resp.get_json() or {}).get("code"), "verify_failed")
        unverified = resp.get_json().get("unverified_file_ids") or []
        self.assertIn(noperm["file_ids"][0], unverified)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE missing = 1"), 3)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 3)

    def test_verify_selected_partial_purge_keeps_remaining(self):
        """선택한 항목만 verify 통과 후 지우고, 선택하지 않은 사라진 파일은 그대로 남습니다."""
        a = self.add_photo([(1, "2024/a/ONE.JPG", 1)])
        b = self.add_photo([(1, "2024/b/TWO.JPG", 1)])
        c = self.add_photo([(1, "2024/c/THREE.JPG", 1)])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/missing/purge",
                         json={"file_ids": [a["file_ids"][0], b["file_ids"][0]], "verify": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["verified_absent"])
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["remaining_missing_files"],
                          data["remaining_orphan_photos"]), (2, 2, 1, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (a["id"],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (b["id"],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (c["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (c["file_ids"][0],)), 1)
        # 남은 c 를 verify 전체 정리로 마저 지웁니다
        resp = self.call("post", "/api/photos/missing/purge", json={"verify": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["remaining_missing_files"]),
                         (1, 1, 0))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos"), 0)

    def test_verify_never_touches_missing_zero_or_active_trash(self):
        """살아 있는 파일(missing=0, 디스크에 실제 존재)과 활성 정리함 행은 verify 정리에서도 건드리지 않습니다."""
        live = self.add_photo([(1, "2024/a/LIVE.JPG", 0)], on_disk=[(1, "2024/a/LIVE.JPG")])
        trash = self.add_photo([(1, "2024/t/TRASH.JPG", 1)], trash=True)
        gone = self.add_photo([(1, "2024/g/GONE.JPG", 1)])
        self.make_admin(True)
        resp = self.call("post", "/api/photos/missing/purge",
                         json={"file_ids": [live["file_ids"][0], trash["file_ids"][0], gone["file_ids"][0]],
                               "verify": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["verified_absent"])
        self.assertEqual((data["deleted_files"], data["deleted_photos"], data["skipped_in_trash"]), (1, 1, 1))
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (live["file_ids"][0],)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (trash["file_ids"][0],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (live["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (trash["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (gone["id"],)), 0)
        self.assertTrue((self.ssd_dir / "2024/a/LIVE.JPG").is_file())


class PhotoMissingTemplateTest(unittest.TestCase):
    """dashboard.html 배선 확인 (사진 관리 페이지 · 관리자 전용 블록 안)."""

    def test_box_and_note_inside_admin_settings_photo_manage_group(self):
        # 설정 탭 🛠 사진 관리 카드 그룹(#settingsPhotoManageGroup, 관리자 전용) 안으로 옮겨졌습니다
        html = TEMPLATE
        group = html.index('id="settingsPhotoManageGroup"')
        box = html.index('id="photoMissingBox"')
        self.assertEqual(html.count('id="photoMissingBox"'), 1)
        self.assertLess(group, box)
        self.assertLess(html.index('id="tab-settings"'), group)
        self.assertIn('id="settingsCardPhotoMissing"', html)
        open_if = html.rfind('{% if is_admin_user %}', 0, group)
        close_if = html.index('{% endif %}', open_if)
        self.assertLess(open_if, group)
        self.assertLess(box, close_if, "사라진 파일 카드가 관리자 블록 밖에 있습니다")
        note = html.index('id="photoManageMissingNote"')
        self.assertLess(group, note)
        self.assertLess(note, close_if, "원본 없음 알림줄이 관리자 블록 밖에 있습니다")
        start = html.index('id="photoMissingBox"')
        box_html = html[start:html.index('<!-- 🏷 폴더 키워드', start)]
        for needle in ('🗑️ 사라진 파일 (원본 없음)', 'id="photoMissingCount"',
                       'Data 디스크를 잠깐 뺀 상태라면 정리하지 마시고 다시 연결 후 스캔해 주세요',
                       '다른 사본이 없는 항목(<b>단독 원본</b>)만 DB 사진 정보까지 함께 정리됩니다',
                       'loadPhotoMissing(true)', 'purgeMissingFiles()', 'id="photoMissingPurgeAll"',
                       'id="photoMissingList"', 'id="photoMissingStatus"',
                       'loadPhotoMissing()'):
            self.assertIn(needle, box_html, f"사라진 파일 카드에 {needle!r} 가 없습니다")

    def test_js_functions_and_endpoints_wiring(self):
        for needle in ("let photoMissing =", "function resetPhotoMissing()",
                       "async function loadPhotoMissing(force = false, more = false)",
                       "function renderPhotoMissing()", "function openPhotoMissingBox()",
                       "async function purgeMissingFiles(mode = null)",
                       "fetch(`/api/photos/missing?${p}`", "fetch('/api/photos/missing/purge'",
                       "if (!photoState.admin)", "사라진 파일이 없습니다 ✓", "단독 원본", "다른 사본 있음",
                       "휴지통에 있음", "if (!confirm(msg)) return;",
                       "사라진 파일 ${count.toLocaleString()}건의 DB 행을 정리할까요?",
                       "loadPhotoMissing();", "loadPhotoMissing(true);", "resetPhotoMissing();"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")

    def test_checkbox_select_all_and_verify_wiring(self):
        html = TEMPLATE
        start = html.index('id="photoMissingBox"')
        box_html = html[start:html.index('<!-- 🏷 폴더 키워드', start)]
        for needle in ('id="photoMissingCheckAll"', 'id="photoMissingSelCount"', '전체 선택',
                       'id="photoMissingPurgeSelected"', "purgeMissingFiles('selected')",
                       '선택 항목 DB 정리', 'id="photoMissingPurgeAll"'):
            self.assertIn(needle, box_html, f"사라진 파일 카드에 {needle!r} 가 없습니다")
        for needle in ("selected: new Set()", "photoMissing.selected", "indeterminate",
                       "function updatePhotoMissingSelectionUi()", "function togglePhotoMissingItem(el)",
                       "function togglePhotoMissingCheckAll(checked)",
                       'class="photo-missing-check"', 'data-file-id="${fileId}"',
                       'class="photo-missing-meta"', "photoMissingSize(it.size_bytes)",
                       "String(it.taken_at).slice(0, 10)",
                       "async function purgeMissingFiles(mode = null)",
                       "const selectedMode = mode === 'selected';",
                       "선택한 사라진 파일 ${count.toLocaleString()}건의 DB 행을 정리할까요?",
                       "단독 원본 ${orphanSelected.toLocaleString()}건은 사진의 DB 정보",
                       "원본 파일은 디스크에서 지우지 않고 DB 행만 정리합니다",
                       "async function photoDbPurgeRequest(endpoint, ids, useAdminSend, verify = false)",
                       "if (verify) request.body = JSON.stringify({ file_ids: ids, verify: true });",
                       "!!opts.verify", "verify: true",
                       "{ total: totalFiles, keepProgress: true, verify: true }",
                       "photoMissing.selected.delete(Number(id))"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_selection_state_and_check_all_indeterminate(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var els = {
            photoMissingCheckAll: { checked: false, indeterminate: false, disabled: true },
            photoMissingSelCount: { textContent: '' },
            photoMissingPurgeSelected: { disabled: true }
          };
          var checkboxEls = [];
          var document = {
            getElementById: function (id) { return els[id] || null; },
            querySelectorAll: function () { return checkboxEls; }
          };
          var photoMissing = { loaded: true, loading: false, items: [
            {file_id: 11, orphan: true}, {file_id: 12, orphan: false}, {file_id: 13, orphan: false}
          ], total: 3, orphan: 1, inTrash: 0, limit: 100, selected: new Set() };
        """)
        for name in ("updatePhotoMissingSelectionUi", "togglePhotoMissingItem", "togglePhotoMissingCheckAll"):
            ctx.eval(_fn(name))
        ctx.eval("updatePhotoMissingSelectionUi()")
        self.assertEqual(ctx.eval("els.photoMissingSelCount.textContent"), "선택 0건")
        self.assertTrue(ctx.eval("els.photoMissingPurgeSelected.disabled"))
        self.assertFalse(ctx.eval("els.photoMissingCheckAll.checked"))
        self.assertFalse(ctx.eval("els.photoMissingCheckAll.indeterminate"))
        # 하나 선택 → 부분 선택 indeterminate · 선택 N건 · 버튼 활성
        ctx.eval("togglePhotoMissingItem({checked: true, dataset: {fileId: '11'}})")
        self.assertEqual(ctx.eval("els.photoMissingSelCount.textContent"), "선택 1건")
        self.assertFalse(ctx.eval("els.photoMissingPurgeSelected.disabled"))
        self.assertTrue(ctx.eval("els.photoMissingCheckAll.indeterminate"))
        self.assertFalse(ctx.eval("els.photoMissingCheckAll.checked"))
        # 전체 선택 → checked · indeterminate 해제 · 선택 3건
        ctx.eval("togglePhotoMissingCheckAll(true)")
        self.assertEqual(ctx.eval("els.photoMissingSelCount.textContent"), "선택 3건")
        self.assertTrue(ctx.eval("els.photoMissingCheckAll.checked"))
        self.assertFalse(ctx.eval("els.photoMissingCheckAll.indeterminate"))
        # 하나 해제 → 다시 indeterminate
        ctx.eval("togglePhotoMissingItem({checked: false, dataset: {fileId: '12'}})")
        self.assertEqual(ctx.eval("els.photoMissingSelCount.textContent"), "선택 2건")
        self.assertTrue(ctx.eval("els.photoMissingCheckAll.indeterminate"))
        # 전체 선택 해제 → 0건 · 버튼 비활성
        ctx.eval("togglePhotoMissingCheckAll(false)")
        self.assertEqual(ctx.eval("els.photoMissingSelCount.textContent"), "선택 0건")
        self.assertTrue(ctx.eval("els.photoMissingPurgeSelected.disabled"))

    def test_main_script_passes_esprima(self):
        import esprima
        import re
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
