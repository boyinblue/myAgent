#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📎 HEIC·JPG 짝 찾기와 정리

실행: cd web-dashboard/tests && python3 -m unittest test_photo_heic_pairs -v
"""

import hashlib
import json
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

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_heic_pairs as hp  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
T = "2025-06-11T22:14:10+09:00"


class HeicPairsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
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
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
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

    def add(self, rel, taken=T, sub="123", camera="iPhone 13 mini", phash="00000000000000ff", variants="", size=(4032, 3024)):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())
        exif = json.dumps({"SubsecTimeOriginal": sub} if sub else {})
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, width, height, taken_at, camera_model, phash, phash_variants,
                   exif_json, media_type, first_indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'image', ?)""",
            (hashlib.sha256(rel.encode()).hexdigest(), len(rel.encode()), "HEIF" if rel.endswith("HEIC") else "JPEG",
             *size, taken, camera, phash, variants, exif, T)).lastrowid
        self.conn.execute(
            """INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing, first_seen_at, last_seen_at)
               VALUES (?, 1, ?, ?, ?, 0, ?, ?)""", (pid, rel, path.name, len(rel.encode()), T, T))
        self.conn.commit()
        return pid

    def sha(self, pid):
        return self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]

    def pairs(self):
        return {j["id"]: (g["heic"]["id"], j["kind"], j["reasons"]) for g in hp.find_pairs(self.conn) for j in g["jpgs"]}

    def clean(self, *ids):
        return self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": list(ids)}, environ_base=LOCAL)

    def test_pairs_need_same_subsecond_and_camera(self):
        heic = self.add("a/IMG_1.HEIC")
        other = self.add("a/IMG_2.HEIC", sub="456")          # 같은 초의 연속 촬영 컷
        jpg = self.add("b/ABCD.JPG")                          # 이름·폴더가 달라도 짝
        jpg2 = self.add("b/IMG_2.JPG", sub="456")
        self.add("b/IMG_3.JPG", sub="789")
        self.add("b/IMG_4.JPG", sub=None)
        self.add("b/IMG_5.JPG", camera="iPhone 11")
        self.assertEqual(self.pairs(), {jpg: (heic, "same", []), jpg2: (other, "same", [])})

    def test_rotated_is_same_and_edited_needs_check(self):
        self.add("a/IMG_1.HEIC", phash="ffffffff00000000", variants="00000000000000ff,0f0f0f0f0f0f0f0f")
        rotated = self.add("b/1.JPG")
        edited = self.add("b/IMG_E0001.JPG")
        cropped = self.add("b/2.JPG", phash="123456789abcdef0")
        bigger = self.add("b/3.JPG", size=(8000, 6000))
        got = self.pairs()
        self.assertEqual(got[rotated][1], "same")
        for pid in (edited, cropped, bigger):
            self.assertEqual((got[pid][1], len(got[pid][2])), ("check", 1))

    def test_jpg_only_info_needs_check(self):
        self.add("a/IMG_1.HEIC")
        face, crop = self.add("b/1.JPG"), self.add("b/2.JPG")
        self.conn.execute("""INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, person_id, source, created_at, updated_at)
                             VALUES (?, 0, 0, 1, 1, 7, 'manual', ?, ?)""", (self.sha(face), T, T))
        self.conn.execute("INSERT INTO photo_flags (sha256, crop_json) VALUES (?, '{}')", (self.sha(crop),))
        self.conn.commit()
        self.assertEqual([self.pairs()[p][1] for p in (face, crop)], ["check", "check"])

    def test_list_api(self):
        self.add("a/IMG_1.HEIC")
        self.add("b/1.JPG")
        self.add("b/IMG_E0001.JPG")
        get = lambda q="": self.client.get("/api/photos/heic-pairs" + q, environ_base=LOCAL)
        data = get("?kind=check").get_json()
        self.assertEqual((data["total"], data["counts"]), (1, {"same": 1, "check": 1}))
        self.assertEqual([j["photo"]["file_name"] for j in data["groups"][0]["jpgs"]], ["IMG_E0001.JPG"])
        self.assertEqual(get("?kind=x").status_code, 400)
        self.set_admin(False)
        self.assertEqual(get().status_code, 403)
        self.assertEqual(self.clean(2).status_code, 403)

    def test_cleanup_moves_only_picked_jpg_and_carries_info(self):
        heic = self.add("a/IMG_1.HEIC")
        jpg, stay = self.add("b/1.JPG"), self.add("b/2.JPG")
        hs, js = self.sha(heic), self.sha(jpg)
        self.conn.execute("INSERT INTO photo_flags (sha256, user_title) VALUES (?, 'HEIC 제목')", (hs,))
        self.conn.execute("INSERT INTO photo_flags (sha256, note, liked, sensitive) VALUES (?, '메모', 1, 0)", (js,))
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '가족', 'user'), (?, '자동', 'ai')", (js, js))
        self.conn.commit()
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], res["skipped"]), (1, []))
        self.assertTrue((self.root / "a/IMG_1.HEIC").exists() and (self.root / "b/2.JPG").exists())
        self.assertFalse((self.root / "b/1.JPG").exists())
        self.assertEqual(list(self.pairs()), [stay])
        self.assertEqual(tuple(self.conn.execute(
            "SELECT note, user_title, liked FROM photo_flags WHERE sha256 = ?", (hs,)).fetchone()), ("메모", "HEIC 제목", 1))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (hs,))], ["가족"])
        t = self.conn.execute("SELECT id, reason, kept_photo_id FROM photo_trash").fetchone()
        self.assertEqual((t["reason"], t["kept_photo_id"]), ("heic", heic))
        self.client.post("/api/photos/trash/restore", json={"ids": [t["id"]]}, environ_base=LOCAL)
        self.assertTrue((self.root / "b/1.JPG").exists())

    def test_permanent_cleanup_carries_info_then_deletes(self):
        heic, jpg = self.add("a/IMG_1.HEIC"), self.add("b/1.JPG")
        self.conn.execute("INSERT INTO photo_flags (sha256, note) VALUES (?, '메모')", (self.sha(jpg),))
        self.conn.commit()
        post = lambda **b: self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": [jpg], **b}, environ_base=LOCAL)
        self.assertEqual(post(permanent="true").status_code, 400)
        self.assertTrue((self.root / "b/1.JPG").exists())
        res = post(permanent=True).get_json()
        self.assertEqual((res["purged"], res["left_in_trash"], res["skipped"]), (1, 0, []))
        self.assertEqual([p.name for p in self.root.rglob("*") if p.is_file()], ["IMG_1.HEIC"])
        self.assertEqual(self.conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (self.sha(heic),)).fetchone()[0], "메모")
        row = self.conn.execute("SELECT reason, purged_at FROM photo_trash").fetchone()
        self.assertEqual((row["reason"], row["purged_at"] is not None), ("heic", True))

    def test_permanent_cleanup_keeps_jpg_when_heic_is_damaged(self):
        self.add("a/IMG_1.HEIC")
        jpg = self.add("b/1.JPG")
        (self.root / "a/IMG_1.HEIC").write_bytes(b"broken")
        res = self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": [jpg], "permanent": True}, environ_base=LOCAL).get_json()
        self.assertEqual((res["purged"], len(res["skipped"])), (0, 1))
        self.assertTrue((self.root / "b/1.JPG").exists())

    def test_cleanup_refuses_non_pairs_and_damaged_heic(self):
        heic = self.add("a/IMG_1.HEIC")
        jpg, lone = self.add("b/1.JPG"), self.add("b/9.JPG", sub="999")
        self.assertEqual(self.clean(jpg, lone).status_code, 409)
        self.assertEqual(self.clean(heic).status_code, 409)
        self.assertEqual(self.clean().status_code, 400)
        (self.root / "a/IMG_1.HEIC").write_bytes(b"broken")
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], len(res["skipped"])), (0, 1))
        self.assertTrue((self.root / "b/1.JPG").exists())


if __name__ == "__main__":
    unittest.main()
