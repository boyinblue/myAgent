#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🗑 휴지통(photo_trash) 파일 보기 · 동영상 재생 · 한 장씩 되돌리기 · 비우기

실행: cd web-dashboard/tests && python3 -m unittest test_photo_trash_viewer -v
"""

import hashlib
import io
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from PIL import Image  # noqa: E402

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

VIDEO_BYTES = b"0123456789" * 50


class PhotoTrashViewerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "ssd"
        self.root.mkdir()
        self.db_path = base / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root), "allow_root_filesystem": True}],
                    "db_path": self.db_path}
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        for p in (mock.patch.object(photos, "_db", side_effect=self._fresh_db),
                  mock.patch.object(pix, "THUMB_DIR", base / "thumbs"),
                  mock.patch.object(pix, "VIDEO_COMPAT_DIR", base / "compat"),
                  mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"})):
            p.start()
            self.addCleanup(p.stop)
        self.client = login_viewer(dashboard_app.app.test_client())
        self.set_admin(True)

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        return conn, self.cfg

    def set_admin(self, on):
        with self.client.session_transaction() as sess:
            if on:
                sess.update(admin_authenticated=True, admin_last_active=time.time())
            else:
                sess.pop("admin_authenticated", None)

    def get(self, path):
        return self.client.get("/api/photos/trash" + path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def restore(self, body):
        return self.client.post("/api/photos/trash/restore", json=body, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def add(self, *names, batch="20261220-010203-manual", sensitive=False):
        """파일을 만들어 색인한 뒤 실제 trash_files 로 버립니다. 정리함 id 목록을 돌려줍니다."""
        file_ids = []
        for name in names:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            video = path.suffix in pix.VIDEO_EXTENSIONS
            if video:
                path.write_bytes(VIDEO_BYTES + name.encode())
            else:
                Image.new("RGB", (80, 60), hashlib.md5(name.encode()).hexdigest()[:6].join(("#", ""))).save(path)
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            pid = self.conn.execute(
                "INSERT INTO photos (sha256, size_bytes, media_type, first_indexed_at) VALUES (?, ?, ?, ?)",
                (sha, path.stat().st_size, "video" if video else "image", pix.now_iso())).lastrowid
            file_ids.append(self.conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) VALUES (?, 1, ?, ?, ?, 0)",
                (pid, name, path.name, path.stat().st_size)).lastrowid)
            if sensitive:
                self.conn.execute("INSERT INTO photo_flags (sha256, sensitive, updated_at) VALUES (?, 1, ?)", (sha, pix.now_iso()))
        self.conn.commit()
        res = pix.trash_files(self.conn, self.cfg, file_ids, "manual", batch)
        self.assertEqual(res["moved"], len(names), res)
        return [r[0] for r in self.conn.execute("SELECT id FROM photo_trash ORDER BY id DESC LIMIT ?", (len(names),))][::-1]

    def test_list_filters_and_paging(self):
        a, b, v = self.add("a/1.jpg", "a/2.jpg", "a/3.mp4")
        other, = self.add("b/4.jpg", batch="20261221-010203-manual")
        first = self.get("/files?limit=2").get_json()
        self.assertEqual([i["id"] for i in first["items"]], [other, v])
        self.assertEqual(first["total"], 4)
        rest = self.get(f"/files?limit=2&before={first['next']}").get_json()
        self.assertEqual([i["id"] for i in rest["items"]], [b, a])
        self.assertIsNone(rest["next"])
        self.assertEqual([i["id"] for i in self.get("/files?kind=video").get_json()["items"]], [v])
        self.assertEqual(self.get("/files?kind=image").get_json()["total"], 3)
        self.assertEqual([i["id"] for i in self.get("/files?batch=20261221-010203-manual").get_json()["items"]], [other])
        self.assertEqual(rest["items"][1]["rel_path"], "a/1.jpg")
        self.assertTrue(rest["items"][1]["connected"])

    def test_batches_paging(self):
        for i in range(52):
            self.conn.execute("INSERT INTO photo_trash (batch, reason, sha256, media_id, rel_path, trash_rel_path, moved_at) "
                              "VALUES (?, 'manual', 'x', 1, 'x.jpg', 'x', '2026-12-20')", (f"b{i:03}",))
        self.conn.commit()
        first = self.get("").get_json()
        self.assertEqual(len(first["batches"]), 50)
        rest = self.get(f"?before={first['next']}").get_json()
        self.assertEqual([b["batch"] for b in rest["batches"]], ["b001", "b000"])
        self.assertIsNone(rest["next"])

    def test_image_preview_and_disconnected_fallback(self):
        tid, = self.add("a/1.jpg")
        resp = self.get(f"/{tid}/image?size=l")
        self.assertEqual((resp.status_code, resp.mimetype), (200, "image/jpeg"))
        self.assertEqual(Image.open(io.BytesIO(resp.data)).size, (80, 60))
        self.cfg["media"] = []   # 매체가 빠져도 만들어 둔 미리보기는 보입니다
        self.assertEqual(self.get(f"/{tid}/image?size=s").status_code, 200)
        self.assertEqual(self.get(f"/{tid}/file").status_code, 404)

    def test_video_range_and_photo_download(self):
        photo, video = self.add("a/1.jpg", "a/3.mp4")
        resp = self.client.get(f"/api/photos/trash/{video}/file", headers={"Range": "bytes=2-5"},
                               environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual((resp.status_code, resp.data, resp.mimetype), (206, b"2345", "video/mp4"))
        self.assertIn("attachment", self.get(f"/{photo}/file").headers["Content-Disposition"])

    def test_compat_conversion_uses_trash_file(self):
        photo, video = self.add("a/1.jpg", "a/3.avi")
        self.assertEqual(self.get(f"/{photo}/compat/status").status_code, 404)
        with mock.patch.object(photos.threading, "Thread") as thread:
            resp = self.get(f"/{video}/compat/status")
        sha, src, _ = thread.call_args.kwargs["args"]
        self.addCleanup(photos._compat_jobs.pop, sha, None)
        self.assertEqual(resp.get_json()["state"], "queued")
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertIn(pix.TRASH_DIR, src.parts)
        pix.compat_path(sha).parent.mkdir(parents=True)
        pix.compat_path(sha).write_bytes(b"mp4")
        self.assertTrue(self.get(f"/{video}/compat/status").get_json()["ready"])
        self.assertEqual(self.get(f"/{video}/compat").data, b"mp4")

    def test_admin_only(self):
        tid, = self.add("a/1.jpg")
        self.set_admin(False)
        for path in ("/files", f"/{tid}/image", f"/{tid}/file", f"/{tid}/compat/status", f"/{tid}/compat"):
            self.assertEqual(self.get(path).status_code, 403, path)
        self.assertEqual(self.restore({"ids": [tid]}).status_code, 403)

    def test_sensitive_is_locked_even_without_photo_row(self):
        tid, = self.add("a/secret.jpg", sensitive=True)
        self.conn.execute("DELETE FROM photo_files")
        self.conn.execute("DELETE FROM photos")
        self.conn.commit()
        resp = self.get("/files")
        self.assertTrue(resp.get_json()["items"][0]["locked"])
        self.assertNotIn("secret", resp.get_data(as_text=True))
        self.assertEqual(self.get(f"/{tid}/image").status_code, 404)
        self.assertEqual(self.get(f"/{tid}/file").status_code, 404)
        shown = self.get(f"/{tid}/image?show_sensitive=1")
        self.assertEqual((shown.status_code, shown.headers["Cache-Control"]), (200, "no-store"))

    def test_path_outside_trash_is_refused(self):
        tid, = self.add("a/3.mp4")
        (self.root / "live.mp4").write_bytes(b"live")
        self.conn.execute("UPDATE photo_trash SET trash_rel_path = '.photo_trash/../live.mp4' WHERE id = ?", (tid,))
        self.conn.commit()
        self.assertEqual(self.get(f"/{tid}/file").status_code, 404)

    def test_restore_one_keeps_rest_of_batch(self):
        a, b = self.add("a/1.jpg", "a/2.jpg")
        out = self.restore({"ids": [a]}).get_json()
        self.assertEqual((out["restored"], out["unindexed"], out["skipped"]), (1, 0, []))
        self.assertTrue((self.root / "a/1.jpg").is_file())
        self.assertFalse((self.root / "a/2.jpg").exists())
        self.assertEqual([i["id"] for i in self.get("/files").get_json()["items"]], [b])
        self.assertEqual(self.get(f"/{a}/image").status_code, 404)
        self.assertEqual(dict(self.conn.execute("SELECT rel_path, missing FROM photo_files").fetchall()),
                         {"a/1.jpg": 0, "a/2.jpg": 1})
        self.assertEqual(self.restore({"batch": "20261220-010203-manual"}).get_json()["restored"], 1)
        self.assertFalse((self.root / pix.TRASH_DIR / "20261220-010203-manual").exists())

    def test_restore_without_photo_record_and_existing_target(self):
        a, b = self.add("a/1.jpg", "a/2.jpg")
        self.conn.execute("DELETE FROM photo_files")
        self.conn.commit()
        self.assertEqual(self.restore({"ids": [a]}).get_json()["unindexed"], 1)
        (self.root / "a/2.jpg").write_bytes(b"new")
        out = self.restore({"ids": [b]}).get_json()
        self.assertEqual((out["restored"], len(out["skipped"])), (0, 1))
        self.assertEqual((self.root / "a/2.jpg").read_bytes(), b"new")

    def test_restore_rejects_bad_input(self):
        for body in ({}, {"ids": []}, {"ids": ["1"]}, {"ids": [True]}, {"ids": 3}, {"ids": [1], "batch": "x"}):
            self.assertEqual(self.restore(body).status_code, 400, body)

    def purge(self, body):
        return self.client.post("/api/photos/trash/purge", json=body, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def plan(self, days=0):
        return self.get(f"/purge?days={days}").get_json()

    def age(self, trash_id, days):
        old = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE photo_trash SET moved_at = ? WHERE id = ?", (old, trash_id))
        self.conn.commit()

    def trash_file(self, trash_id):
        return self.root / self.conn.execute("SELECT trash_rel_path FROM photo_trash WHERE id = ?", (trash_id,)).fetchone()[0]

    def test_purge_only_old_files_and_preview_changes_nothing(self):
        old, new = self.add("a/1.jpg", "a/2.jpg")
        self.age(old, 31)
        plan = self.plan(30)
        self.assertEqual((plan["count"], plan["no_copy"], plan["disconnected"]), (1, 1, 0))
        self.assertEqual(plan["bytes"], self.trash_file(old).stat().st_size)
        self.assertEqual(self.get("/files").get_json()["total"], 2)
        out = self.purge({"cutoff": plan["cutoff"], "max_id": plan["max_id"]}).get_json()
        self.assertEqual((out["purged"], out["failed"]), (1, 0))
        self.assertFalse(self.trash_file(old).exists())
        self.assertTrue(self.trash_file(new).is_file())
        self.assertEqual([i["id"] for i in self.get("/files").get_json()["items"]], [new])
        self.assertEqual(self.restore({"ids": [old]}).get_json()["restored"], 0)

    def test_purge_all_skips_files_trashed_or_restored_after_preview(self):
        a, b = self.add("a/1.jpg", "a/2.jpg")
        plan = self.plan()
        later, = self.add("b/3.jpg", batch="20261221-010203-manual")
        self.restore({"ids": [b]})
        self.assertEqual(self.purge({"cutoff": plan["cutoff"], "max_id": plan["max_id"]}).get_json()["purged"], 1)
        self.assertTrue((self.root / "a/2.jpg").is_file())
        self.assertTrue(self.trash_file(later).is_file())
        self.assertFalse((self.root / pix.TRASH_DIR / "20261220-010203-manual").exists())

    def test_purge_preview_counts_remaining_copy(self):
        tid, = self.add("a/1.jpg")
        self.conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                          "SELECT id, 1, 'copy/1.jpg', '1.jpg', size_bytes, 0 FROM photos")
        self.conn.commit()
        self.assertEqual((self.plan()["count"], self.plan()["no_copy"]), (1, 0))

    def test_purge_keeps_disconnected_and_outside_paths(self):
        a, b = self.add("a/1.jpg", "a/2.jpg")
        plan = self.plan()
        body = {"cutoff": plan["cutoff"], "max_id": plan["max_id"]}
        media, self.cfg["media"] = self.cfg["media"], []
        self.assertEqual((self.plan()["count"], self.plan()["disconnected"]), (0, 2))
        out = self.purge(body).get_json()
        self.assertEqual((out["purged"], out["disconnected"]), (0, 2))
        self.assertTrue(self.trash_file(a).is_file())
        self.cfg["media"] = media
        (self.root / "live.mp4").write_bytes(b"live")
        self.conn.execute("UPDATE photo_trash SET trash_rel_path = '.photo_trash/../live.mp4' WHERE id = ?", (b,))
        self.conn.commit()
        out = self.purge(body).get_json()
        self.assertEqual((out["purged"], out["failed"]), (1, 1))
        self.assertEqual((self.root / "live.mp4").read_bytes(), b"live")
        self.assertEqual([i["id"] for i in self.get("/files").get_json()["items"]], [b])

    def test_purge_rejects_bad_input_and_non_admin(self):
        tid, = self.add("a/1.jpg")
        plan = self.plan()
        for q in ("", "?days=-1", "?days=x"):
            self.assertEqual(self.get("/purge" + q).status_code, 400, q)
        for body in ({}, {"cutoff": plan["cutoff"]}, {"max_id": 1}, {"cutoff": "zzz", "max_id": 1},
                     {"cutoff": plan["cutoff"], "max_id": True}, {"cutoff": plan["cutoff"], "max_id": 0}):
            self.assertEqual(self.purge(body).status_code, 400, body)
        self.set_admin(False)
        self.assertEqual(self.get("/purge?days=0").status_code, 403)
        self.assertEqual(self.purge({"cutoff": plan["cutoff"], "max_id": plan["max_id"]}).status_code, 403)
        self.assertTrue(self.trash_file(tid).is_file())

    def photo(self, trash_id):
        return self.conn.execute("SELECT p.id FROM photos p JOIN photo_trash t ON t.sha256 = p.sha256 WHERE t.id = ?", (trash_id,)).fetchone()[0]

    def live(self, photo_id, rel):
        self.conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) VALUES (?, 1, ?, 'x', 1, 0)",
                          (photo_id, rel))
        self.conn.commit()

    def test_copy_and_similar_marks_and_filters(self):
        copied, by_hash, by_kept, gif, gone, plain = self.add(*(f"a/{i}.jpg" for i in range(6)))
        other = self.conn.execute("INSERT INTO photos (sha256, media_type) VALUES ('other', 'image')").lastrowid
        dead = self.conn.execute("INSERT INTO photos (sha256, media_type) VALUES ('dead', 'image')").lastrowid
        self.live(other, "live/o.jpg")
        self.live(self.photo(copied), "live/c.jpg")
        self.conn.execute("INSERT INTO photo_similar_pairs VALUES (?, ?, 4)", (self.photo(by_hash), other))
        self.conn.execute("INSERT INTO photo_similar_pairs VALUES (?, ?, 6)", (self.photo(plain), other))   # 우연히 비슷한 무관한 사진
        self.conn.execute("INSERT INTO photo_similar_pairs VALUES (?, ?, 1)", (self.photo(gone), dead))   # 살아 있지 않은 사진
        self.conn.execute("UPDATE photo_trash SET kept_photo_id = ?, reason = 'similar' WHERE id = ?", (other, by_kept))
        self.conn.execute("UPDATE photo_trash SET kept_photo_id = ?, reason = 'gif' WHERE id = ?", (other, gif))
        self.conn.execute("DELETE FROM photo_files WHERE photo_id = ?", (self.photo(by_kept),))
        self.conn.execute("DELETE FROM photos WHERE id = ?", (self.photo(by_kept),))   # 사진 기록이 지워져도 남긴 사진으로 판단
        self.conn.execute("UPDATE photos SET phash = '0' WHERE id = ?", (self.photo(plain),))
        self.conn.commit()
        items = {i["id"]: i for i in self.get("/files").get_json()["items"]}
        self.assertEqual((items[copied]["copy"], items[copied]["copy_path"], items[copied]["similar_id"]), (True, "live/c.jpg", None))
        self.assertEqual([items[i]["similar_id"] for i in (by_hash, by_kept, gif, gone, plain)], [other, other, None, None, None])
        self.assertEqual([items[i]["similar_known"] for i in (by_kept, gone, plain)], [True, False, True])
        for match, want in (("copy", {copied}), ("similar", {by_hash, by_kept}), ("none", {gif, gone, plain})):
            self.assertEqual({i["id"] for i in self.get(f"/files?match={match}").get_json()["items"]}, want, match)
            self.assertEqual(self.get(f"/files?match={match}").get_json()["total"], len(want))
        plan = self.plan()
        self.assertEqual((plan["count"], plan["no_copy"], plan["unique"]), (6, 5, 3))

    def test_purge_selected_only(self):
        a, b, c = self.add("a/1.jpg", "a/2.jpg", "a/3.jpg")
        plan = self.purge({"ids": [a, b], "dry_run": True}).get_json()
        self.assertEqual((plan["count"], plan["unique"]), (2, 2))
        self.assertTrue(self.trash_file(a).is_file())
        self.restore({"ids": [b]})
        self.assertEqual(self.purge({"ids": [a, b]}).get_json()["purged"], 1)
        self.assertFalse(self.trash_file(a).exists())
        self.assertTrue((self.root / "a/2.jpg").is_file())
        self.assertTrue(self.trash_file(c).is_file())
        for body in ({"ids": []}, {"ids": ["1"]}, {"ids": [True]}, {"ids": 1}, {"ids": [c], "cutoff": "x"},
                     {"ids": [c], "max_id": 9}, {"ids": [c], "dry_run": "true"}, {"dry_run": True}):
            self.assertEqual(self.purge(body).status_code, 400, body)
        self.assertTrue(self.trash_file(c).is_file())

    def bulk_delete(self, **body):
        return self.client.post("/api/photos/bulk/delete", json=body, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def test_permanent_delete_skips_trash(self):
        a, b, c = self.add("a/1.jpg", "a/2.jpg", "a/3.jpg")
        self.restore({"ids": [a, b]})
        pa, pb = self.photo(a), self.photo(b)
        plan = self.bulk_delete(ids=[pa], permanent=True, dry_run=True).get_json()
        self.assertEqual((plan["photos"], plan["files"], plan["disconnected"]), (1, 1, 0))
        self.assertTrue((self.root / "a/1.jpg").is_file())
        with mock.patch.object(pix, "new_batch", return_value="20261220-010203-manual"):   # 같은 이름의 묶음이 있어도
            res = self.bulk_delete(ids=[pa], permanent=True).get_json()
        self.assertEqual((res["purged"], res["left_in_trash"], res["deleted_photo_ids"]), (1, 0, [pa]))
        self.assertFalse((self.root / "a/1.jpg").exists())
        self.assertTrue((self.root / "a/2.jpg").is_file())
        self.assertTrue(self.trash_file(c).is_file())   # 전에 버린 파일은 그대로
        self.assertEqual([i["id"] for i in self.get("/files").get_json()["items"]], [c])
        # 그냥 삭제는 예전처럼 휴지통으로
        self.assertNotIn("permanent", self.bulk_delete(ids=[pb]).get_json())
        self.assertEqual(self.get("/files").get_json()["total"], 2)

    def test_permanent_delete_failure_stays_in_trash_and_guards(self):
        a, = self.add("a/1.jpg")
        self.restore({"ids": [a]})
        pid = self.photo(a)
        for body in ({"permanent": "true"}, {"permanent": 1}, {"dry_run": True}):
            self.assertEqual(self.bulk_delete(ids=[pid], **body).status_code, 400)
        with mock.patch.object(Path, "unlink", side_effect=OSError("읽기 전용")):
            res = self.bulk_delete(ids=[pid], permanent=True).get_json()
        self.assertEqual((res["purged"], res["left_in_trash"]), (0, 1))
        self.assertEqual(self.get("/files").get_json()["total"], 1)
        self.set_admin(False)
        self.assertEqual(self.bulk_delete(ids=[pid], permanent=True).status_code, 403)

    def test_locked_sensitive_is_marked_and_hides_copy_path(self):
        plain, = self.add("a/1.jpg")
        secret, = self.add("a/s.jpg", batch="20261221-010203-manual", sensitive=True)
        self.live(self.photo(secret), "live/secret-copy.jpg")
        locked = lambda q="": {i["id"]: bool(i.get("locked")) for i in self.get("/files" + q).get_json()["items"]}
        self.assertEqual(locked(), {secret: True, plain: False})
        self.assertEqual(locked("?show_sensitive=1"), {secret: False, plain: False})
        self.assertNotIn("secret-copy", self.get("/files").get_data(as_text=True))
        self.set_admin(False)
        self.assertEqual(self.get("/files").status_code, 403)
        self.assertEqual(self.purge({"ids": [plain]}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
