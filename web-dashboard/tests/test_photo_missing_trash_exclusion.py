#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🧹 Disconnected 필터에서 정상 정리함(photo_trash) 파일 제외 회귀 테스트

- 정상 삭제(manual)·GIF 정리(gif) 등으로 현재 활성 정리함(photo_trash: restored_at IS NULL AND purged_at IS NULL)에
  있는 missing = 1 파일은 Disconnected / 사라진 파일에서 빠집니다:
    · 사진 목록 has=missing · has=disconnected (그리고 하루씩 보기 /api/photos/days)
    · /api/photos/missing 목록·missing_files_count·orphan_photos_count (in_trash_count 로만 제외 수를 셈)
    · 사진 목록·상세의 missing_file_count · missing_file_ids · disconnected
- photo_trash 에 없는 진짜 missing = 1 파일은 기존처럼 Disconnected / 사라진 파일로 잡힙니다.
- 완전 삭제(purged_at) 또는 되돌림(restored_at) 표시가 된 정리함 행은 활성 정리가 아니라서 다시 사라진 파일로 보입니다
  (둘 다 NULL 인 행만 활성 정리함).
- 같은 photo_id 에 살아 있는 사본(missing = 0)이 있는 사진은 그대로 목록에 보이고, 정리함 사본은 사라진 파일로 세지 않습니다.
- 동영상 자르기 원본 교체의 trim 백업 행(reason='trim')은 옛 원본을 보관만 하는 행이라 활성 정리함이 아닙니다:
  살아 있는 새 파일(missing = 0)은 in_trash = 0, trim 행만 있는 missing = 1 파일은 진짜 사라진 파일로 봅니다.
- DB 정리(POST /api/photos/missing/purge · /api/photos/absent/purge)는 활성 정리함 파일 행을 건너뛰고(skipped_in_trash),
  정리함 탭(GET /api/photos/trash · restore)은 그대로 동작합니다.

실행: cd web-dashboard/tests && python3 -m unittest test_photo_missing_trash_exclusion -v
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
DAY = "2026-12-18"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoMissingTrashExclusionTest(unittest.TestCase):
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

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, files, *, trash=(), flags=False, tags=(), day=DAY, on_disk=False):
        """files: [(media_id, rel_path, missing)]
        trash: [dict(media_id=..., rel_path=..., reason='manual', restored_at=None, purged_at=None)]
        on_disk=True 면 살아 있는 파일(missing=0)을 실제 매체 폴더에 만듭니다."""
        self._n += 1
        sha = hashlib.sha256(f"trash-exclusion-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', 'image', ?, ?)",
                (sha, f"{day}T09:00:00", pix.now_iso())).lastrowid
            file_ids = []
            roots = {1: self.ssd_dir, 2: self.hdd_dir}
            for media_id, rel, missing in files:
                file_ids.append(conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, media_id, rel, rel.rsplit("/", 1)[-1], missing,
                     "2026-12-19T10:00:00" if missing else "2026-12-20T09:00:00")).lastrowid)
                if on_disk and not missing:
                    p = roots[media_id] / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"\xff\xd8\xff\xd9")
            for t in trash:
                reason = t.get("reason", "manual")
                batch = t.get("batch", f"20261219-01-{reason}")
                conn.execute(
                    "INSERT INTO photo_trash (batch, reason, sha256, photo_id, media_id, rel_path, trash_rel_path, "
                    "moved_at, restored_at, purged_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (batch, reason, sha, pid, t["media_id"], t["rel_path"],
                     f".photo_trash/{batch}/{t['rel_path']}", pix.now_iso(),
                     t.get("restored_at"), t.get("purged_at")))
            if flags:
                conn.execute("INSERT INTO photo_flags (sha256, liked, note, updated_at) VALUES (?, 1, '메모', ?)",
                             (sha, pix.now_iso()))
            for tag in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
            conn.commit()
            return {"id": pid, "sha256": sha, "file_ids": file_ids}
        finally:
            conn.close()

    def scalar(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    def sql(self, query, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(query, params)
            conn.commit()
        finally:
            conn.close()

    def ids_of(self, path):
        resp = self.call("get", path)
        self.assertEqual(resp.status_code, 200, f"{path}: {resp.get_data(as_text=True)[:300]}")
        return {it["id"] for it in resp.get_json()["items"]}

    # ---- 1. 정리함(manual · gif) 파일은 Disconnected / 사라진 파일에서 빠지고, 진짜 사라진 파일만 남는다 ----

    def test_trash_files_excluded_from_missing_and_disconnected_filters(self):
        manual = self.add_photo([(1, "2024/a/IMG_1.JPG", 1)],
                                trash=[{"media_id": 1, "rel_path": "2024/a/IMG_1.JPG", "reason": "manual"}])
        gif = self.add_photo([(1, "2024/b/IMG_2.JPG", 1)],
                             trash=[{"media_id": 1, "rel_path": "2024/b/IMG_2.JPG", "reason": "gif"}])
        gone = self.add_photo([(2, "2024/c/IMG_3.JPG", 1)])   # photo_trash 에 없는 진짜 사라진 파일
        live = self.add_photo([(1, "2024/d/IMG_4.JPG", 0)], on_disk=True)
        self.make_admin(True)

        # 사진 목록: has=missing · has=disconnected 모두 진짜 사라진 파일만
        for cond in ("missing", "disconnected"):
            self.assertEqual(self.ids_of(f"/api/photos?has={cond}&per_page=60"), {gone["id"]}, cond)
        items = self.call("get", "/api/photos?has=disconnected&per_page=60").get_json()["items"]
        self.assertTrue(items[0]["disconnected"])
        self.assertEqual(items[0]["disconnect_reason"], "missing_in_db")
        self.assertEqual(items[0]["missing_file_count"], 1)
        self.assertEqual(items[0]["missing_file_ids"], [gone["file_ids"][0]])
        # 기본 목록은 기존처럼 살아 있는 파일이 있는 사진만
        self.assertEqual(self.ids_of("/api/photos?per_page=60"), {live["id"]})
        # 하루씩 보기 필터도 같은 기준 (정리함 2장 + 진짜 1장 → 1장)
        days = self.call("get", "/api/photos/days?has=missing").get_json()
        self.assertEqual(days["days"][0]["date"], DAY)
        self.assertEqual(days["days"][0]["count"], 1)
        self.assertEqual(self.call("get", "/api/photos/days?has=disconnected").get_json()["days"][0]["count"], 1)

        # /api/photos/missing: 진짜 사라진 파일 1개만, 정리함 파일 2개는 in_trash_count(제외 수)
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["missing_files_count"], 1)
        self.assertEqual(data["orphan_photos_count"], 1)
        self.assertEqual(data["in_trash_count"], 2)
        self.assertEqual([it["file_id"] for it in data["items"]], [gone["file_ids"][0]])
        self.assertFalse(data["items"][0]["in_trash"])

        # facets 에는 missing_count 같은 별도 사라진 파일 수가 없습니다 (있으면 0 이어야 함)
        facets = self.call("get", "/api/photos/facets").get_json()
        self.assertTrue(facets["available"])
        self.assertEqual(facets.get("missing_count", 0), 0)

        # 상세: 정리함에 있는 사진은 Disconnected 가 아니고 파일에 in_trash 표시
        dm = self.call("get", f"/api/photos/{manual['id']}").get_json()
        self.assertFalse(dm["disconnected"])
        self.assertIsNone(dm["disconnect_reason"])
        self.assertEqual(dm["missing_file_count"], 0)
        self.assertEqual(dm["missing_file_ids"], [])
        self.assertTrue(dm["files"][0]["in_trash"])
        self.assertEqual(dm["files"][0]["missing"], 1)
        dg = self.call("get", f"/api/photos/{gif['id']}").get_json()
        self.assertFalse(dg["disconnected"])
        self.assertEqual(dg["missing_file_count"], 0)
        self.assertTrue(dg["files"][0]["in_trash"])
        # 진짜 사라진 사진은 기존처럼 Disconnected
        dd = self.call("get", f"/api/photos/{gone['id']}").get_json()
        self.assertTrue(dd["disconnected"])
        self.assertEqual(dd["disconnect_reason"], "missing_in_db")
        self.assertEqual(dd["missing_file_count"], 1)
        self.assertFalse(dd["files"][0]["in_trash"])

    # ---- 2. 같은 사진의 살아 있는 사본(missing=0)은 그대로 — 정리함 사본은 사라진 파일로 세지 않음 ----

    def test_live_copy_kept_and_trash_copy_not_counted_as_missing(self):
        mixed = self.add_photo(
            [(1, "2024/e/IMG_5.JPG", 0), (2, "backup/IMG_5.JPG", 1)],
            trash=[{"media_id": 2, "rel_path": "backup/IMG_5.JPG", "reason": "manual"}], on_disk=True)
        partial = self.add_photo(
            [(1, "2024/f/IMG_6.JPG", 0), (2, "backup/IMG_6.JPG", 1)], on_disk=True)
        self.make_admin(True)

        data = self.call("get", "/api/photos?per_page=60").get_json()
        by_id = {it["id"]: it for it in data["items"]}
        self.assertEqual(set(by_id), {mixed["id"], partial["id"]})
        self.assertEqual(by_id[mixed["id"]]["missing_file_count"], 0)
        self.assertEqual(by_id[mixed["id"]]["missing_file_ids"], [])
        self.assertFalse(by_id[mixed["id"]]["disconnected"])
        self.assertEqual(by_id[mixed["id"]]["file_count"], 1)
        # 살아 있는 사본이 있는 부분 사라짐 사진은 기존처럼 has=missing 에는 잡히고 has=disconnected 에는 안 잡힘
        self.assertEqual(by_id[partial["id"]]["missing_file_count"], 1)
        self.assertEqual(by_id[partial["id"]]["missing_file_ids"], [partial["file_ids"][1]])
        self.assertFalse(by_id[partial["id"]]["disconnected"])
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), {partial["id"]})
        self.assertEqual(self.ids_of("/api/photos?has=disconnected&per_page=60"), set())
        # 정리함 사본만 있는 mixed 는 has=missing 에도 안 나옵니다
        dm = self.call("get", f"/api/photos/{mixed['id']}").get_json()
        self.assertEqual(dm["missing_file_count"], 0)
        self.assertFalse(dm["disconnected"])
        self.assertEqual([f["in_trash"] for f in dm["files"]], [False, True])
        dp = self.call("get", f"/api/photos/{partial['id']}").get_json()
        self.assertEqual(dp["missing_file_count"], 1)
        self.assertFalse(dp["disconnected"])
        self.assertEqual(dp["missing_file_ids"], [partial["file_ids"][1]])
        # /api/photos/missing 에는 partial 의 진짜 사라진 사본 1개만
        m = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual(m["missing_files_count"], 1)
        self.assertEqual(m["orphan_photos_count"], 0)
        self.assertEqual(m["in_trash_count"], 1)
        self.assertEqual([it["file_id"] for it in m["items"]], [partial["file_ids"][1]])
        self.assertFalse(m["items"][0]["orphan"])

    # ---- 3. 활성 정리함 조건: restored_at · purged_at 이 하나라도 있으면 다시 사라진 파일로 본다 ----

    def test_only_active_trash_rows_are_excluded(self):
        purged = self.add_photo(
            [(1, "2024/p/IMG_7.JPG", 1)],
            trash=[{"media_id": 1, "rel_path": "2024/p/IMG_7.JPG", "reason": "manual",
                    "purged_at": "2026-12-20T00:00:00"}])
        restored = self.add_photo(
            [(1, "2024/r/IMG_8.JPG", 1)],
            trash=[{"media_id": 1, "rel_path": "2024/r/IMG_8.JPG", "reason": "manual",
                    "restored_at": "2026-12-20T00:00:00"}])
        still = self.add_photo(
            [(1, "2024/s/IMG_9.JPG", 1)],
            trash=[{"media_id": 1, "rel_path": "2024/s/IMG_9.JPG", "reason": "manual",
                    "purged_at": "2026-12-19T00:00:00"},
                   {"media_id": 1, "rel_path": "2024/s/IMG_9.JPG", "reason": "manual",
                    "batch": "20261220-01-manual"}])   # 같은 파일의 활성 정리함 행이 하나라도 있으면 제외
        self.make_admin(True)
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), {purged["id"], restored["id"]})
        self.assertEqual(self.ids_of("/api/photos?has=disconnected&per_page=60"), {purged["id"], restored["id"]})
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual(data["missing_files_count"], 2)
        self.assertEqual(data["orphan_photos_count"], 2)
        self.assertEqual(data["in_trash_count"], 1)
        self.assertEqual({it["photo_id"] for it in data["items"]}, {purged["id"], restored["id"]})
        # 경로·매체가 같아도 다른 사진(photo_id)의 정리함 행은 남의 파일을 제외하지 않습니다
        other = self.add_photo([(1, "2024/q/IMG_10.JPG", 1)],
                               trash=[{"media_id": 1, "rel_path": "2024/q/IMG_10.JPG", "reason": "manual"}])
        self.sql("UPDATE photo_trash SET photo_id = ? WHERE photo_id = ?", (purged["id"], other["id"]))
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"),
                         {purged["id"], restored["id"], other["id"]})
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["in_trash_count"]), (3, 1))

    # ---- 4. DB 정리는 활성 정리함 파일 행을 건너뛴다 (전체 · file_ids · absent) ----

    def test_purge_skips_active_trash_rows(self):
        kept = self.add_photo([(1, "2024/k/IMG_1.JPG", 1)], flags=True, tags=["복구"],
                              trash=[{"media_id": 1, "rel_path": "2024/k/IMG_1.JPG", "reason": "manual"}])
        gone = self.add_photo([(1, "2024/g/IMG_2.JPG", 1)])
        self.make_admin(True)

        res = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (1, 1, 1))
        self.assertEqual((res["remaining_missing_files"], res["remaining_orphan_photos"]), (0, 0))
        # 정리함 사진의 파일 행·사진·내용 정보는 그대로 (되돌리기 가능)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (kept["file_ids"][0],)), 1)
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (kept["file_ids"][0],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (kept["id"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_flags WHERE sha256 = ?", (kept["sha256"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?", (kept["sha256"],)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (gone["id"],)), 0)
        # file_ids 로 직접 지정해도 활성 정리함 행은 건너뜁니다
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [kept["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (0, 0, 1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (kept["file_ids"][0],)), 1)
        # /api/photos/absent/purge 도 활성 정리함 행은 건너뜁니다
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [kept["file_ids"][0]]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        res = resp.get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (0, 0, [kept["file_ids"][0]]))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_files WHERE id = ?", (kept["file_ids"][0],)), 1)
        # 영구 삭제(purged_at) 뒤에는 정리함 행이 아니게 되어 다시 정리 대상
        self.sql("UPDATE photo_trash SET purged_at = ? WHERE photo_id = ?", (pix.now_iso(), kept["id"]))
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["orphan_photos_count"], data["in_trash_count"]), (1, 1, 0))
        res = self.call("post", "/api/photos/missing/purge", json={}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"], res["skipped_in_trash"]), (1, 1, 0))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photos WHERE id = ?", (kept["id"],)), 0)

    # ---- 5. 정리함 탭 목록 · 복원은 그대로 동작하고, 복원 후에는 사라진 파일 수가 0 ----

    def test_trash_tab_list_and_restore_still_work(self):
        photo = self.add_photo([(1, "2024/t/IMG_9.JPG", 0)], on_disk=True)
        self.make_admin(True)
        conn = pix.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            batch = "20261219-120000-manual"
            res = pix.trash_files(conn, {"media": self.media, "db_path": self.db_path},
                                  [photo["file_ids"][0]], "manual", batch)
        finally:
            conn.close()
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.ssd_dir / ".photo_trash" / batch / "2024/t/IMG_9.JPG").is_file())
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (photo["file_ids"][0],)), 1)
        # 정리함에 있는 동안 사진 목록 Disconnected · 사라진 파일에 안 잡힘
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), set())
        self.assertEqual(self.ids_of("/api/photos?has=disconnected&per_page=60"), set())
        self.assertEqual(self.ids_of("/api/photos?per_page=60"), set())
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["orphan_photos_count"], data["in_trash_count"]), (0, 0, 1))
        self.assertEqual(data["items"], [])
        # 정리함 탭 목록에는 그대로 보임
        batches = self.call("get", "/api/photos/trash").get_json()["batches"]
        row = next(b for b in batches if b["batch"] == batch)
        self.assertEqual((row["in_trash"], row["restored"], row["purged"]), (1, 0, 0))
        self.assertEqual(row["count"], 1)
        # 복원 → 살아 있는 파일로 돌아오고 정리함에서 빠짐
        out = self.call("post", "/api/photos/trash/restore", json={"batch": batch}).get_json()
        self.assertTrue(out["success"])
        self.assertEqual(out["restored"], 1)
        self.assertTrue((self.ssd_dir / "2024/t/IMG_9.JPG").is_file())
        self.assertEqual(self.scalar("SELECT missing FROM photo_files WHERE id = ?", (photo["file_ids"][0],)), 0)
        self.assertEqual(self.ids_of("/api/photos?per_page=60"), {photo["id"]})
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), set())
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["in_trash_count"]), (0, 0))
        batches = self.call("get", "/api/photos/trash").get_json()["batches"]
        row = next(b for b in batches if b["batch"] == batch)
        self.assertEqual((row["in_trash"], row["restored"]), (0, 1))

    # ---- 6. 동영상 자르기 원본 백업(reason='trim') 은 활성 정리함이 아니다 ----

    def test_trim_backup_row_does_not_mark_live_file_as_in_trash(self):
        """원본 교체 자르기 뒤 살아 있는 새 파일(missing=0)이 같은 경로의 trim 백업 행 때문에
        '(휴지통에 있음)'(in_trash=1)으로 보이지 않아야 합니다. 일반 삭제+missing=1 파일은 그대로 in_trash=1."""
        trimmed = self.add_photo(
            [(1, "2026/12/CLIP.mp4", 0)], on_disk=True,
            trash=[{"media_id": 1, "rel_path": "2026/12/CLIP.mp4", "reason": "trim",
                    "batch": "20261219-120000-trim"}])
        manual = self.add_photo(
            [(1, "2024/m/IMG_1.JPG", 1)],
            trash=[{"media_id": 1, "rel_path": "2024/m/IMG_1.JPG", "reason": "manual"}])
        self.make_admin(True)

        # 상세보기: 살아 있는 파일은 missing=0 · in_trash=0, 사진은 Disconnected 아님
        dt = self.call("get", f"/api/photos/{trimmed['id']}").get_json()
        self.assertEqual(dt["files"][0]["missing"], 0)
        self.assertFalse(dt["files"][0]["in_trash"])
        self.assertFalse(dt["disconnected"])
        self.assertEqual(dt["missing_file_count"], 0)
        # 사라진 파일 현황에도 잡히지 않고 in_trash_count 에도 세지 않습니다
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["orphan_photos_count"], data["in_trash_count"]), (0, 0, 1))
        self.assertEqual([it["file_id"] for it in data["items"]], [])
        # 일반 삭제 + missing=1 파일은 기존처럼 in_trash=1
        dm = self.call("get", f"/api/photos/{manual['id']}").get_json()
        self.assertTrue(dm["files"][0]["in_trash"])
        self.assertFalse(dm["disconnected"])
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), set())

    def test_trim_backup_row_alone_is_not_active_trash_for_missing_file(self):
        """missing=1 파일에 trim 백업 행만 있으면(잘린 파일이 사라진 경우) 활성 정리함이 아니라 진짜 사라진 파일입니다.
        같은 파일에 일반 삭제 행이 함께 있으면 그 행으로 활성 정리함(in_trash=1)입니다."""
        gone = self.add_photo(
            [(1, "2026/12/CLIP2.mp4", 1)],
            trash=[{"media_id": 1, "rel_path": "2026/12/CLIP2.mp4", "reason": "trim",
                    "batch": "20261219-130000-trim"}])
        both = self.add_photo(
            [(1, "2024/b/IMG_2.JPG", 1)],
            trash=[{"media_id": 1, "rel_path": "2024/b/IMG_2.JPG", "reason": "trim",
                    "batch": "20261219-130001-trim"},
                   {"media_id": 1, "rel_path": "2024/b/IMG_2.JPG", "reason": "manual",
                    "batch": "20261219-130002-manual"}])
        self.make_admin(True)

        dg = self.call("get", f"/api/photos/{gone['id']}").get_json()
        self.assertFalse(dg["files"][0]["in_trash"])
        self.assertTrue(dg["disconnected"])
        db = self.call("get", f"/api/photos/{both['id']}").get_json()
        self.assertTrue(db["files"][0]["in_trash"])
        self.assertFalse(db["disconnected"])
        self.assertEqual(self.ids_of("/api/photos?has=missing&per_page=60"), {gone["id"]})
        data = self.call("get", "/api/photos/missing").get_json()
        self.assertEqual((data["missing_files_count"], data["in_trash_count"]), (1, 1))
        self.assertEqual([it["file_id"] for it in data["items"]], [gone["file_ids"][0]])

    # ---- 7. 대시보드 배선 (뷰어 안내·파일 목록 라벨·사라진 파일 카드 문구) ----

    def test_template_wiring_for_trash_exclusion(self):
        for needle in ("const missing = files.filter((f) => f.missing && !f.in_trash);",
                       "f.in_trash ? ' (휴지통에 있음)'",
                       "정리함(휴지통)에 있어 제외",
                       "정리함(휴지통)에 있는 파일 ${photoMissing.inTrash.toLocaleString()}건은 제외했습니다",
                       "정리 대상에서 제외했습니다",
                       "photoMissing.inTrash"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_viewer_notice_ignores_files_in_active_trash(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoState = { admin: true };")
        ctx.eval(_fn("photoMissingNoticeHtml"))
        trashed = ctx.eval("photoMissingNoticeHtml({id: 12, has_live_file: false, files: ["
                           "{id: 5, missing: 1, in_trash: true, media: 'SSD', rel_path: '2024/a/IMG_1.JPG'}]})")
        self.assertEqual(trashed, "")
        mixed = ctx.eval("photoMissingNoticeHtml({id: 13, has_live_file: true, files: ["
                         "{id: 5, missing: 1, in_trash: true, media: 'SSD', rel_path: '2024/a/IMG_1.JPG'}, "
                         "{id: 6, missing: 1, in_trash: false, media: 'SSD', rel_path: '2024/b/IMG_2.JPG'}, "
                         "{id: 7, missing: 0, in_trash: false, media: 'SSD', rel_path: '2024/c/IMG_3.JPG'}]})")
        self.assertIn("사라진 파일 1개", mixed)
        self.assertIn('data-file-ids="6"', mixed)
        self.assertNotIn('data-file-ids="5"', mixed)
        still = ctx.eval("photoMissingNoticeHtml({id: 14, has_live_file: false, files: ["
                         "{id: 8, missing: 1, in_trash: false, media: 'SSD', rel_path: '2024/d/IMG_4.JPG'}]})")
        self.assertIn("🔌 Disconnected", still)
        self.assertIn('data-file-ids="8"', still)


if __name__ == "__main__":
    unittest.main()
