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
        # 3원칙: JPG 에만 있는 얼굴 이름은 병합(carry_over)하므로 'same', 자르기 편집은 병합할 수 없어 'check'
        self.assertEqual([self.pairs()[p][1] for p in (face, crop)], ["same", "check"])

    def test_similar_api_exposes_heic_tab_count(self):
        self.add("202506/IMG_1.HEIC")
        self.add("2506/1.JPG")
        data = self.client.get("/api/photos/similar", environ_base=LOCAL).get_json()
        self.assertEqual(data["counts"]["heic"], 1)
        self.assertIn("heic", data["counts"])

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
                             ((None, None, None), "비율")):
            self.conn.execute("DELETE FROM photo_pair_checks")
            self.conn.commit()
            self.compare.return_value = result
            _, kind, reasons = self.pairs()[jpg]
            self.assertEqual((kind, len(reasons)), ("check", 1), result)
            self.assertIn(word, reasons[0])
        # 3원칙: 그림 방향이 달라도(turn) 회전 병합으로 화면 방향을 맞출 수 있으면 'same'
        self.conn.execute("DELETE FROM photo_pair_checks")
        self.conn.commit()
        self.compare.return_value = (270, 0.3, 1.0)
        self.assertEqual(self.pairs()[jpg][1:], ("same", []))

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
        # 3원칙: 이름 붙인 폴더(20250611_여행)가 날짜 폴더(202506)보다 위치가 좋으므로
        # 확인 필요가 아니라, HEIC 원본을 그 폴더로 옮겨 남기는 'same' 후보가 됩니다.
        heic = self.add("202506/IMG_1.HEIC")
        jpg = self.add("20250611_여행/1.JPG")
        self.check()
        _, kind, reasons = self.pairs()[jpg]
        self.assertEqual((kind, reasons), ("same", []))
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], res["skipped"]), (1, []))
        self.assertFalse((self.root / "202506/IMG_1.HEIC").exists())
        self.assertTrue((self.root / "20250611_여행/IMG_1.HEIC").exists())   # HEIC 원본이 이름 붙인 폴더로 이동
        self.assertFalse((self.root / "20250611_여행/1.JPG").exists())
        frow = self.conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0", (heic,)).fetchone()
        self.assertEqual(frow[0], "20250611_여행/IMG_1.HEIC")

    def test_jpg_only_rotation_needs_check(self):
        heic = self.add("202506/IMG_1.HEIC")
        jpg = self.add("2506/1.JPG")
        self.conn.execute("INSERT INTO photo_flags (sha256, rotation) VALUES (?, 270)", (self.sha(jpg),))
        self.conn.commit()
        # 3원칙: JPG 에만 있는 보기 회전은 확인 필요가 아니라 HEIC 로 병합됩니다
        self.check()
        self.assertEqual(self.pairs()[jpg][1:], ("same", []))
        res = self.clean(jpg).get_json()
        self.assertEqual((res["moved"], res["skipped"]), (1, []))
        self.assertEqual(self.conn.execute("SELECT rotation FROM photo_flags WHERE sha256 = ?",
                                           (self.sha(heic),)).fetchone()[0], 270)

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
        # 직접 쓴 태그(user)와 AI 태그 모두 남길 사진으로 병합됩니다
        self.assertEqual(sorted(r[0] for r in self.conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (hs,))),
                         ["가족", "자동"])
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
        # 3원칙: 방향이 다른 사본은 회전 병합으로 처리하므로 확인 필요 사유가 비어 있습니다
        self.assertIsNone(self.reason(self.img.rotate(90, expand=True)))

    def test_ultra_wide_panorama_thumbnail_rounding_is_not_a_ratio_mismatch(self):
        """아주 긴 파노라마는 1000px 썸네일의 정수 반올림(1000×270 vs 1000×271) 때문에 '가로세로 비율이 다름'
        으로 떨어지지 않고 픽셀 비교를 합니다 (2024-10-27 IMG_0802 ↔ HEIC 파노라마)."""
        from PIL import Image
        heic = Image.new("RGB", (1000, 270), (120, 120, 120))
        jpg = Image.new("RGB", (1000, 271), (120, 120, 120))
        self.assertEqual(hp._diff_images(heic, jpg)[0], 0)
        cropped = Image.new("RGB", (1000, 240), (120, 120, 120))     # 실제로 비율이 다른 그림은 계속 제외
        self.assertIsNone(hp._diff_images(heic, cropped)[0])


class ThumbCompareTest(unittest.TestCase):
    """🖼 썸네일 우선 비교 — 확실할 때만 빠르게, 경계값·규약 불일치·썸네일 없음은 원본으로 폴백."""

    def setUp(self):
        import pillow_heif
        from PIL import Image, ImageDraw
        pillow_heif.register_heif_opener()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "ssd"
        self.root.mkdir()
        self.thumb_dir = self.base / "thumbs"
        patcher = mock.patch.object(pix, "THUMB_DIR", self.thumb_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.conn = pix.connect(self.base / "photo_index.db")
        self.addCleanup(self.conn.close)
        img = Image.effect_noise((160, 120), 60).resize((1600, 1200), Image.BICUBIC).convert("RGB")
        draw = ImageDraw.Draw(img)
        for i in range(12):
            x, y = (i * 113) % 1400, (i * 197) % 1000
            draw.rectangle((x, y, x + 200, y + 120), fill=((i * 47) % 255, (i * 89) % 255, (i * 31) % 255))
        img.save(self.root / "a.heic", quality=90)
        img.save(self.root / "same.jpg", quality=92)
        from PIL import ImageEnhance
        ImageEnhance.Brightness(img).enhance(1.2).save(self.root / "bright.jpg", quality=92)
        img.rotate(90, expand=True).save(self.root / "turn.jpg", quality=92)
        self.heic = self.add("a.heic", 1)

    def add(self, name, pid, *, thumb=True, **kw):
        path = self.root / name
        sha = pix.sha256_file(path)
        if thumb:
            pix.make_thumbnail(str(path), str(pix.thumb_path(sha, "s")), "s")
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return {"id": pid, "sha256": sha, "width": kw.get("width", w), "height": kw.get("height", h), "name": name}

    def compare_pair(self, heic, jpg):
        return hp.compare_pair(self.conn, heic, jpg, self.root / heic["name"], self.root / jpg["name"])

    def test_clear_same_and_clear_different_use_thumbnail_without_original_decode(self):
        same = self.add("same.jpg", 2)
        bright = self.add("bright.jpg", 3)
        with mock.patch.object(hp, "compare_images", side_effect=AssertionError("원본 비교를 부르면 안 됨")):
            got_same = self.compare_pair(self.heic, same)
            got_bright = self.compare_pair(self.heic, bright)
        self.assertEqual(got_same[0], 0)
        self.assertLessEqual(got_same[1], hp.MAX_DIFF)
        self.assertLessEqual(got_same[2], hp.MAX_LOCAL_DIFF)
        self.assertGreater(got_bright[1], hp.MAX_DIFF)
        self.assertGreater(got_bright[2], hp.MAX_LOCAL_DIFF)
        # 실제 그림 비교와 같은 판정
        orig_same = hp.compare_images(self.root / "a.heic", self.root / "same.jpg")
        self.assertEqual(hp._picture_reason({"version": hp.CHECK_VERSION, "error": None, "turn": orig_same[0],
                                              "diff": orig_same[1], "local_diff": orig_same[2]})[0], None)

    def test_borderline_score_falls_back_to_original(self):
        same = self.add("same.jpg", 2)
        with mock.patch.object(hp, "_diff_images", return_value=(0, 0.9, 3.0)) as coarse, \
                mock.patch.object(hp, "compare_images", return_value=(0, 0.2, 1.0)) as original:
            got = self.compare_pair(self.heic, same)
        self.assertEqual(got, (0, 0.2, 1.0))
        self.assertEqual(original.call_count, 1)
        # 1차(100px)는 '같음' 후보여도 320px 국소 확인에서 차이가 크면 원본으로 폴백
        with mock.patch.object(hp, "_diff_images", side_effect=[(0, 0.4, 2.0), (0, 1.0, 8.0)]) as coarse, \
                mock.patch.object(hp, "compare_images", return_value=(0, 0.3, 1.0)) as original:
            self.assertEqual(self.compare_pair(self.heic, same), (0, 0.3, 1.0))
        self.assertEqual(original.call_count, 1)
        # 썸네일이 서로 다른 시점에 만들어져 조금 다르게 보여도(원본은 같음) 경계값이면 원본으로 확인
        with mock.patch.object(hp, "_diff_images", return_value=(0, 2.418, 8.0)), \
                mock.patch.object(hp, "compare_images", return_value=(0, 0.416, 1.0)) as original:
            self.assertEqual(self.compare_pair(self.heic, same), (0, 0.416, 1.0))
        self.assertEqual(original.call_count, 1)

    def test_missing_thumbnail_edit_flags_and_aspect_mismatch_fall_back(self):
        same = self.add("same.jpg", 2)
        other = self.add("same.jpg", 3)   # 같은 sha → 아래에서 지운 썸네일을 따로 만들지 않음
        same_path = pix.thumb_path(same["sha256"], "s")
        same_path.unlink()
        with mock.patch.object(hp, "compare_images", return_value=(0, 0.2, 1.0)) as original:
            self.assertEqual(self.compare_pair(self.heic, same), (0, 0.2, 1.0))
            self.assertEqual(original.call_count, 1)
        pix.make_thumbnail(str(self.root / "same.jpg"), str(same_path), "s")
        for flag in ({"rotation": 90}, {"crop_json": '{"x":0.1,"y":0.1,"w":0.8,"h":0.8}'}, {"highlights_json": '[{"x":0.1,"y":0.1,"w":0.2,"h":0.2}]'}):
            self.conn.execute("DELETE FROM photo_flags WHERE sha256 = ?", (same["sha256"],))
            self.conn.execute("INSERT INTO photo_flags (sha256, %s) VALUES (?, ?)" % next(iter(flag)),
                              (same["sha256"], next(iter(flag.values()))))
            self.conn.commit()
            with mock.patch.object(hp, "compare_images", return_value=(0, 0.2, 1.0)) as original:
                self.assertEqual(self.compare_pair(self.heic, same), (0, 0.2, 1.0))
                self.assertEqual(original.call_count, 1)
        self.conn.execute("DELETE FROM photo_flags")
        self.conn.commit()
        wrong_ratio = dict(other, width=1600, height=900)
        with mock.patch.object(hp, "compare_images", return_value=(0, 0.2, 1.0)) as original:
            self.compare_pair(self.heic, wrong_ratio)
            self.assertEqual(original.call_count, 1)

    def test_rotated_pair_keeps_original_turn_verdict(self):
        turned = self.add("turn.jpg", 2)
        got = self.compare_pair(self.heic, turned)
        orig = hp.compare_images(self.root / "a.heic", self.root / "turn.jpg")
        self.assertNotIn(orig[0], (0, None))
        self.assertEqual(got[0], orig[0])
        self.assertIsNone(hp._picture_reason({"version": hp.CHECK_VERSION, "error": None, "turn": got[0],
                                              "diff": got[1], "local_diff": got[2]})[0])

    def test_check_pairs_saves_thumbnail_result_and_budget(self):
        same = self.add("same.jpg", 2)
        paths = {1: self.root / "a.heic", 2: self.root / "same.jpg"}
        with mock.patch.object(hp, "compare_images", side_effect=AssertionError("원본 비교를 부르면 안 됨")):
            done = hp.check_pairs(self.conn, [(self.heic, same)], lambda pid: paths[pid], budget=10)
        self.assertEqual(done, 1)
        row = self.conn.execute("SELECT * FROM photo_pair_checks").fetchone()
        self.assertIsNone(row["error"])
        self.assertEqual(row["turn"], 0)
        self.assertLessEqual(row["diff"], hp.MAX_DIFF)
        self.assertLessEqual(row["local_diff"], hp.MAX_LOCAL_DIFF)
        self.assertIsNone(hp._picture_reason(row)[0])


if __name__ == "__main__":
    unittest.main()
