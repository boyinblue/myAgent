#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📎 HEIC·JPG 짝 찾기와 정리

실행: cd web-dashboard/tests && python3 -m unittest test_photo_heic_pairs -v
"""

import hashlib
import json
import sqlite3
import sys
import re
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


class SelectBarStickyTest(unittest.TestCase):
    def test_container_does_not_break_sticky_select_bar(self):
        """바깥 상자가 스크롤 상자(overflow: hidden)가 되면 정리 버튼이 목록 맨 끝에 가야만 보입니다."""
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        css = re.search(r"\n    \.container \{(.*?)\n    \}", html, re.S).group(1)
        self.assertEqual(re.findall(r"overflow: (\w+);", css)[-1], "clip")
        bar = re.search(r"\.photo-trash-select-bar \{([^}]*)\}", html).group(1)
        self.assertIn("position: sticky", bar)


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
        # 가짜 파일이라 그림 비교는 '같음'으로 둡니다 (실제 비교는 PictureCheckTest)
        self.compare = mock.patch.object(hp, "compare_images", return_value=(0, 0.2, 1.0)).start()
        self.addCleanup(mock.patch.stopall)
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

    def check(self):
        todo = [(g["heic"], j) for g in hp.find_pairs(self.conn) for j in g["jpgs"] if j["unchecked"]]
        return hp.check_pairs(self.conn, todo, lambda pid: self.root / self.conn.execute(
            "SELECT rel_path FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()[0], budget=60)

    def pairs(self):
        self.check()
        return {j["id"]: (g["heic"]["id"], j["kind"], j["reasons"]) for g in hp.find_pairs(self.conn) for j in g["jpgs"]}

    def clean(self, *ids):
        return self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": list(ids)}, environ_base=LOCAL)

    def test_pairs_need_same_subsecond_and_camera(self):
        heic = self.add("202506/IMG_1.HEIC")
        other = self.add("202506/IMG_2.HEIC", sub="456")          # 같은 초의 연속 촬영 컷
        jpg = self.add("2506/ABCD.JPG")                          # 이름·폴더가 달라도 짝
        jpg2 = self.add("2506/IMG_2.JPG", sub="456")
        self.add("2506/IMG_3.JPG", sub="789")
        self.add("2506/IMG_4.JPG", sub=None)
        self.add("2506/IMG_5.JPG", camera="iPhone 11")
        self.assertEqual(self.pairs(), {jpg: (heic, "same", []), jpg2: (other, "same", [])})

    def test_rotated_is_same_and_edited_needs_check(self):
        self.add("202506/IMG_1.HEIC", phash="ffffffff00000000", variants="00000000000000ff,0f0f0f0f0f0f0f0f")
        rotated = self.add("2506/1.JPG")
        edited = self.add("2506/IMG_E0001.JPG")
        cropped = self.add("2506/2.JPG", phash="123456789abcdef0")
        bigger = self.add("2506/3.JPG", size=(8000, 6000))
        got = self.pairs()
        self.assertEqual(got[rotated][1], "same")
        for pid in (edited, cropped, bigger):
            self.assertEqual((got[pid][1], len(got[pid][2])), ("check", 1))

    def test_jpg_only_info_needs_check(self):
        self.add("202506/IMG_1.HEIC")
        face, crop = self.add("2506/1.JPG"), self.add("2506/2.JPG")
        self.conn.execute("""INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, person_id, source, created_at, updated_at)
                             VALUES (?, 0, 0, 1, 1, 7, 'manual', ?, ?)""", (self.sha(face), T, T))
        self.conn.execute("INSERT INTO photo_flags (sha256, crop_json) VALUES (?, '{}')", (self.sha(crop),))
        self.conn.commit()
        self.assertEqual([self.pairs()[p][1] for p in (face, crop)], ["check", "check"])

    def test_unchecked_pair_is_never_same(self):
        self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        j = hp.find_pairs(self.conn)[0]["jpgs"][0]
        self.assertEqual((j["id"], j["kind"], j["unchecked"]), (jpg, "check", True))
        self.assertEqual(self.pairs()[jpg][1], "same")
        self.assertEqual(self.check(), 0)                       # 한 번 비교한 짝은 다시 읽지 않음
        self.assertEqual(self.compare.call_count, 1)

    def test_picture_difference_needs_check(self):
        self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        for result, word in (((0, 1.9, 7.0), "그림이 다름"), ((0, 0.3, 70.0), "그림이 다름"),
                             ((270, 0.3, 1.0), "방향"), ((None, None, None), "비율")):
            self.conn.execute("DELETE FROM photo_pair_checks")
            self.conn.commit()
            self.compare.return_value = result
            _, kind, reasons = self.pairs()[jpg]
            self.assertEqual((kind, len(reasons)), ("check", 1), result)
            self.assertIn(word, reasons[0])

    def test_unreadable_original_needs_check_and_is_retried_later(self):
        self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        self.compare.side_effect = OSError("손상")
        self.assertEqual(self.pairs()[jpg][1], "check")
        self.assertEqual(self.check(), 0)                       # 바로 다시 시도하지는 않음
        self.compare.side_effect = None
        self.conn.execute("UPDATE photo_pair_checks SET checked_at = '2025-01-01T00:00:00+00:00'")
        self.conn.commit()
        self.assertEqual(self.pairs()[jpg][1], "same")

    def test_event_folder_without_heic_needs_check(self):
        heic = self.add("202506/IMG_1.HEIC")
        jpg = self.add("20250611_여행/1.JPG")
        _, kind, reasons = self.pairs()[jpg]
        self.assertEqual(kind, "check")
        self.assertIn("20250611_여행", reasons[0])
        self.conn.execute("UPDATE photo_files SET rel_path = '20250611_여행/IMG_1.HEIC' WHERE photo_id = ?", (heic,))
        self.conn.commit()
        self.assertEqual(hp.find_pairs(self.conn)[0]["jpgs"][0]["kind"], "same")

    def test_jpg_only_rotation_needs_check(self):
        heic = self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        self.conn.execute("INSERT INTO photo_flags (sha256, rotation) VALUES (?, 270)", (self.sha(jpg),))
        self.conn.commit()
        self.assertEqual(self.pairs()[jpg][1:], ("check", ["JPG 에만 보기 회전이 있음"]))
        self.conn.execute("INSERT INTO photo_flags (sha256, rotation) VALUES (?, 270)", (self.sha(heic),))
        self.conn.commit()
        self.assertEqual(self.pairs()[jpg][1], "same")

    def test_list_api_compares_within_budget_and_reports_pending(self):
        self.add("202506/IMG_1.HEIC")
        for n in range(3):
            self.add(f"2506/{n}.JPG")
        get = lambda: self.client.get("/api/photos/heic-pairs", environ_base=LOCAL).get_json()
        real = hp.check_pairs
        with mock.patch.object(hp, "check_pairs", lambda *a: real(*a, budget=-1)):
            got = [(d["pending"], d["counts"]["same"]) for d in (get(), get(), get(), get())]
        self.assertEqual(got, [(2, 1), (1, 2), (0, 3), (0, 3)])

    def test_only_same_skips_jpg_that_became_check(self):
        self.add("202506/IMG_1.HEIC")
        good, edited = self.add("2506/1.JPG"), self.add("2506/IMG_E0001.JPG")
        self.check()
        res = self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": [good, edited], "only_same": True},
                               environ_base=LOCAL).get_json()
        self.assertEqual((res["moved"], [s["path"] for s in res["skipped"]]), (1, ["2506/IMG_E0001.JPG"]))
        self.assertTrue((self.root / "2506/IMG_E0001.JPG").exists())

    def test_list_api(self):
        self.add("202506/IMG_1.HEIC")
        self.add("2506/1.JPG")
        self.add("2506/IMG_E0001.JPG")
        get = lambda q="": self.client.get("/api/photos/heic-pairs" + q, environ_base=LOCAL)
        data = get("?kind=check").get_json()
        self.assertEqual((data["total"], data["counts"]), (1, {"same": 1, "check": 1}))
        self.assertEqual([j["photo"]["file_name"] for j in data["groups"][0]["jpgs"]], ["IMG_E0001.JPG"])
        self.assertEqual(get("?kind=x").status_code, 400)
        self.set_admin(False)
        self.assertEqual(get().status_code, 403)
        self.assertEqual(self.clean(2).status_code, 403)

    def test_cleanup_moves_only_picked_jpg_and_carries_info(self):
        heic = self.add("202506/IMG_1.HEIC")
        jpg, stay = self.add("2506/1.JPG"), self.add("2506/2.JPG")
        hs, js = self.sha(heic), self.sha(jpg)
        self.conn.execute("INSERT INTO photo_flags (sha256, user_title) VALUES (?, 'HEIC 제목')", (hs,))
        self.conn.execute("INSERT INTO photo_flags (sha256, note, liked, sensitive) VALUES (?, '메모', 1, 0)", (js,))
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '가족', 'user'), (?, '자동', 'ai')", (js, js))
        self.conn.commit()
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], res["skipped"]), (1, []))
        self.assertTrue((self.root / "202506/IMG_1.HEIC").exists() and (self.root / "2506/2.JPG").exists())
        self.assertFalse((self.root / "2506/1.JPG").exists())
        self.assertEqual(list(self.pairs()), [stay])
        self.assertEqual(tuple(self.conn.execute(
            "SELECT note, user_title, liked FROM photo_flags WHERE sha256 = ?", (hs,)).fetchone()), ("메모", "HEIC 제목", 1))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (hs,))], ["가족"])
        t = self.conn.execute("SELECT id, reason, kept_photo_id FROM photo_trash").fetchone()
        self.assertEqual((t["reason"], t["kept_photo_id"]), ("heic", heic))
        self.client.post("/api/photos/trash/restore", json={"ids": [t["id"]]}, environ_base=LOCAL)
        self.assertTrue((self.root / "2506/1.JPG").exists())

    def test_permanent_cleanup_carries_info_then_deletes(self):
        heic, jpg = self.add("202506/IMG_1.HEIC"), self.add("2506/1.JPG")
        self.conn.execute("INSERT INTO photo_flags (sha256, note) VALUES (?, '메모')", (self.sha(jpg),))
        self.conn.commit()
        post = lambda **b: self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": [jpg], **b}, environ_base=LOCAL)
        self.assertEqual(post(permanent="true").status_code, 400)
        self.assertTrue((self.root / "2506/1.JPG").exists())
        res = post(permanent=True).get_json()
        self.assertEqual((res["purged"], res["left_in_trash"], res["skipped"]), (1, 0, []))
        self.assertEqual([p.name for p in self.root.rglob("*") if p.is_file()], ["IMG_1.HEIC"])
        self.assertEqual(self.conn.execute("SELECT note FROM photo_flags WHERE sha256 = ?", (self.sha(heic),)).fetchone()[0], "메모")
        row = self.conn.execute("SELECT reason, purged_at FROM photo_trash").fetchone()
        self.assertEqual((row["reason"], row["purged_at"] is not None), ("heic", True))

    def test_permanent_cleanup_keeps_jpg_when_heic_is_damaged(self):
        self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        (self.root / "202506/IMG_1.HEIC").write_bytes(b"broken")
        res = self.client.post("/api/photos/cleanup/heic-pairs", json={"jpg_ids": [jpg], "permanent": True}, environ_base=LOCAL).get_json()
        self.assertEqual((res["purged"], len(res["skipped"])), (0, 1))
        self.assertTrue((self.root / "2506/1.JPG").exists())

    def test_cleanup_refuses_non_pairs_and_damaged_heic(self):
        heic = self.add("202506/IMG_1.HEIC")
        jpg, lone = self.add("2506/1.JPG"), self.add("2506/9.JPG", sub="999")
        self.assertEqual(self.clean(jpg, lone).status_code, 409)
        self.assertEqual(self.clean(heic).status_code, 409)
        self.assertEqual(self.clean().status_code, 400)
        (self.root / "202506/IMG_1.HEIC").write_bytes(b"broken")
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], len(res["skipped"])), (0, 1))
        self.assertTrue((self.root / "2506/1.JPG").exists())


class PictureCheckTest(unittest.TestCase):
    """실제 그림 파일로 compare_images 를 확인합니다."""

    def setUp(self):
        import pillow_heif
        from PIL import Image, ImageDraw
        pillow_heif.register_heif_opener()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        img = Image.effect_noise((40, 30), 90).resize((1600, 1200), Image.BICUBIC).convert("RGB")
        ImageDraw.Draw(img).rectangle((100, 100, 700, 500), fill=(200, 80, 40))
        self.img, self.heic = img, self.dir / "a.heic"
        img.save(self.heic, quality=95)

    def reason(self, img):
        path = self.dir / "b.jpg"
        img.save(path, quality=92)
        turn, diff, local = hp.compare_images(self.heic, path)
        return hp._picture_reason({"version": hp.CHECK_VERSION, "error": None, "turn": turn, "diff": diff, "local_diff": local})[0]

    def test_converted_copy_is_same(self):
        self.assertIsNone(self.reason(self.img))

    def test_edits_are_found(self):
        from PIL import ImageDraw, ImageEnhance
        text = self.img.copy()
        ImageDraw.Draw(text).rectangle((1200, 60, 1330, 110), fill=(255, 255, 255))   # 작은 글자 크기
        self.assertIn("그림이 다름", self.reason(text))
        self.assertIn("그림이 다름", self.reason(ImageEnhance.Brightness(self.img).enhance(1.06)))
        self.assertIn("비율", self.reason(self.img.crop((0, 0, 1600, 900))))
        self.assertIn("방향", self.reason(self.img.rotate(90, expand=True)))


if __name__ == "__main__":
    unittest.main()
