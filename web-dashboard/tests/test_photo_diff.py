#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔍 비슷한 사진끼리 무엇이 다른지 · 🟰 그림이 같은 사본

실행: cd web-dashboard/tests && python3 -m unittest test_photo_diff -v
"""

import json
import unittest

from PIL import Image, ImageDraw

import test_photo_burst_gif as base
import admin_notifications  # noqa: E402
import photo_diff  # noqa: E402  (경로는 위 모듈이 넣습니다)
import photo_heic_pairs as hp  # noqa: E402

NOON = "2026-10-01T12:00:00"


class PhotoDiffTest(base.BurstTestCase):
    def shot(self, taken_at, size=(640, 480), text=None, turn=0, folder=None, **kw):
        """무늬가 있는 사진. text 를 주면 그림에 글자를 넣은 편집본이 됩니다."""
        pid = self.add(taken_at, size=size, **kw)
        path = self.path_of(pid)
        img = Image.radial_gradient("L").resize((640, 480)).convert("RGB")
        ImageDraw.Draw(img).rectangle((60, 60, 260, 200), fill=(200, 60, 40))
        if text:
            ImageDraw.Draw(img).rectangle((350, 300, 600, 440), fill=(255, 255, 255))
        img.resize(size if not turn else size[::-1], Image.LANCZOS).rotate(turn, expand=True).save(path, "JPEG", quality=95, comment=str(pid).encode())
        rel = path.relative_to(self.root).as_posix()
        if folder:
            rel = f"Pictures/{folder}/{path.name}"
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            path.rename(self.root / rel)
        self.conn.execute("UPDATE photo_files SET rel_path = ?, size_bytes = ? WHERE photo_id = ?",
                          (rel, (self.root / rel).stat().st_size, pid))
        self.conn.execute("UPDATE photos SET sha256 = ?, size_bytes = ? WHERE id = ?",
                          (base.pix.sha256_file(self.root / rel), (self.root / rel).stat().st_size, pid))
        self.conn.commit()
        return pid

    def get(self, query=""):
        return self.call("get", "/api/photos/similar" + query).get_json()

    def compare(self, **body):
        return self.call("post", "/api/photos/similar/compare", json=body)

    def notes(self, *ids, distance=0):
        """첫 사진을 기준으로 비교를 마친 뒤의 설명들."""
        for pid in ids[1:]:
            self.pair(ids[0], pid, distance)
        diffs = self.compare(pairs=[[ids[0], pid] for pid in ids[1:]]).get_json()["diffs"]
        return [(diffs[str(pid)]["kind"], diffs[str(pid)]["text"]) for pid in ids[1:]]

    def setUp(self):
        super().setUp()
        base.photos._invalidate_caches()   # 사진·쌍 수가 같은 앞 테스트의 묶음이 남지 않게
        self.admin()

    def test_same_picture_tells_what_is_missing(self):
        a = self.shot(NOON)
        got = self.notes(a, self.shot(NOON), self.shot(None), self.shot(NOON, folder="돌잔치"), self.shot(NOON, folder="202610"))
        self.assertEqual([k for k, _ in got], ["same"] * 4)
        spec = r"^🟰 그림 같음 · JPG · 640×480 · \d+KB$"
        for _, text in got:
            self.assertRegex(text.split(" · 촬영 시각 없음")[0].split(" · 📁 돌잔치")[0], spec)
        self.assertEqual(got[1][1], f"🟰 그림 같음 · JPG · 640×480 · {got[1][1].split(' · ')[3]} · 촬영 시각 없음")
        self.assertTrue(got[2][1].endswith(" · 📁 돌잔치"))
        self.assertNotIn("파일 정보만 다름", got[0][1])

    def test_resized_turned_edited_and_cropped(self):
        a = self.shot(NOON)
        got = self.notes(a, self.shot(NOON, size=(480, 360)), self.shot(NOON, size=(480, 640), turn=90),
                         self.shot(NOON, text="x"), self.shot(NOON, size=(480, 480)))
        self.assertEqual(got[0][0], "resized")
        self.assertRegex(got[0][1], r"^📐 줄인 사본 · JPG · 480×360 · \d+KB$")
        self.assertEqual(got[1][0], "same")
        self.assertRegex(got[1][1], r"^🟰 그림 같음 · JPG · 480×640 · \d+KB · ↻ 방향이 다르게 저장됨$")
        self.assertEqual(got[2][0], "other")
        self.assertRegex(got[2][1], r"^그림이 다름 · JPG · 640×480 · \d+KB · 같은 초에 찍음$")
        self.assertEqual(got[3][0], "other")
        self.assertRegex(got[3][1], r"^가로세로 비율이 다름 \(잘라 냈거나 다른 사진\) · JPG · 480×480 · \d+KB · 같은 초에 찍음$")

    def test_gap_texts(self):
        a = self.shot(NOON)
        got = self.notes(a, *(self.shot(t, text="x") for t in ("2026-10-01T12:05:00", "2026-10-01T09:00:00", "2026-11-01T12:00:00", None)))
        # 모든 사진이 '판정 · 형식 · 해상도 · 용량 · (그 밖의 이유)' 순서로 같은 자리에 표시됩니다
        self.assertEqual([t.split(" · ")[4] for _, t in got], ["5분 뒤", "3시간 앞", "다른 날 찍음", "촬영 시각 모름"])

    def test_burst_notes_use_subsecond_and_extra_names_its_frame(self):
        sub = lambda v: json.dumps({"SubsecTimeOriginal": v})
        a, b = self.shot(NOON, exif=sub("100")), self.shot(NOON, text="x", exif=sub("600"))
        c = self.shot("2026-10-01T12:00:03", exif=sub("100"))
        copy = self.shot(NOON, size=(320, 240), exif=sub("100"))
        self.pair(a, b, 2), self.pair(b, c, 2), self.pair(a, copy, 0)
        g = self.get()["groups"][0]
        texts = [g["diffs"][str(i)]["text"] for i in (a, b, c)]
        self.assertEqual([t.split(" · ")[0] for t in texts], ["첫 장", "+0.5초", "+3.0초"])
        self.assertTrue(all(" · JPG · 640×480 · " in t for t in texts))
        d = g["diffs"][str(copy)]
        self.assertTrue(d["text"].startswith("1번째 장과 비교: 그림 비교 중… · JPG · 320×240 · "))
        self.assertTrue(d["text"].endswith(" · 같은 시각"))
        self.assertEqual((d["pending"], d["ref"]), (True, a))
        after = self.compare(pairs=[[a, copy]]).get_json()["diffs"][str(copy)]["text"]
        self.assertRegex(after, r"^📐 줄인 사본 · JPG · 320×240 · \d+KB$")
        self.assertEqual(self.get()["groups"][0]["diffs"][str(copy)]["text"], f"1번째 장과 비교: {after}")

    def test_smaller_copy_is_not_recommended(self):
        big, small = self.shot(NOON, sharpness=300), self.shot(NOON, size=(320, 240), sharpness=3000)
        self.pair(big, small, 0)
        self.assertEqual(self.get()["groups"][0]["best_id"], big)
        self.conn.execute("INSERT INTO photo_flags (sha256, liked) SELECT sha256, 1 FROM photos WHERE id = ?", (small,))
        self.conn.commit()
        self.assertEqual(self.get()["groups"][0]["best_id"], small)   # 좋아요가 먼저

    def as_heic(self, *ids):
        """색인에 HEIC 로 적힌 사진으로 바꿉니다 (확장자가 .HEIC 든 .heif 든 색인의 format 은 HEIF)."""
        self.conn.executemany("UPDATE photos SET format = 'HEIF' WHERE id = ?", [(i,) for i in ids])
        self.conn.commit()

    def flag(self, pid, column, value):
        self.conn.execute(f"INSERT INTO photo_flags (sha256, {column}) SELECT sha256, ? FROM photos WHERE id = ?", (value, pid))
        self.conn.commit()

    def best(self, query=""):
        return self.get(query)["groups"][0]["best_id"]

    def test_heic_is_recommended_when_only_one_of_two(self):
        jpg, heic = self.shot(NOON, sharpness=3000), self.shot(NOON, sharpness=300)
        self.pair(jpg, heic, 0)
        self.assertEqual(self.best(), jpg)    # 둘 다 HEIC 가 아니면 지금까지의 기준
        self.as_heic(heic)
        self.assertEqual(self.best(), heic)   # 같은 해상도의 정상 원본이면 HEIC 우선 (덜 선명해도)
        self.flag(jpg, "liked", 1)
        self.assertEqual(self.best(), jpg)    # 좋아요가 먼저
        self.flag(heic, "liked", 1)
        self.assertEqual(self.best(), heic)
        self.conn.execute("DELETE FROM photo_flags")
        self.as_heic(jpg)
        self.assertEqual(self.best(), jpg)    # 둘 다 HEIC 면 지금까지의 기준

    def test_heic_is_recommended_in_two_photo_burst(self):
        heic, jpg = self.shot(NOON, sharpness=900), self.shot("2026-10-01T12:00:02", text="x", sharpness=3000)
        self.pair(heic, jpg, 2)
        self.assertEqual((self.get()["groups"][0]["burst"], self.best()), (True, jpg))
        self.as_heic(heic)
        self.assertEqual(self.best(), heic)

    def test_heic_is_recommended_among_three_photos_and_videos_are_not_heic(self):
        # 추천 규칙 통일: 묶음 장수와 관계없이 HEIC > 고해상도(날짜 있음) 원본 JPG > 줄인 사본
        a, b, heic = self.shot(NOON, sharpness=3000), self.shot(None, sharpness=200), self.shot(None, sharpness=300)
        self.as_heic(heic)
        self.pair(a, b, 0), self.pair(a, heic, 0)
        self.assertEqual((self.get()["groups"][0]["count"], self.best()), (3, heic))
        photo = lambda pid, fmt, media="image": {"id": pid, "format": fmt, "media_type": media}
        self.assertEqual(photo_diff.heic_of_two([photo(1, "JPEG"), photo(2, "HEIF")]), 2)
        self.assertIsNone(photo_diff.heic_of_two([photo(1, "MP4", "video"), photo(2, "HEIF")]))

    def test_original_jpg_beats_resized_copy_and_heic_beats_original_in_any_view(self):
        big = self.shot(NOON, sharpness=200)
        small = self.shot(NOON, size=(320, 240), sharpness=4000)
        heic = self.shot(None, size=(640, 480), sharpness=100)
        self.as_heic(heic)
        self.pair(big, small, 0), self.pair(big, heic, 0)
        self.assertEqual(self.best(), heic)                    # HEIC 가 가장 낮은 선명도·날짜 없음이어도 먼저
        self.conn.execute("UPDATE photos SET format = 'JPEG' WHERE id = ?", (heic,))
        self.conn.commit()
        self.assertEqual(self.best(), big)                     # HEIC 가 없으면 고해상도 원본 JPG > 선명한 줄인 사본
        # 3원칙: HEIC 우선은 리사이즈·저해상도가 아닌 정상 원본 기준 — 작은 HEIC(1000×750)보다 큰 JPG(4032×3024)가 먼저
        self.assertEqual(photo_diff.best_keep([
            {"id": 1, "format": "JPEG", "media_type": "image", "taken_at": NOON, "width": 4032, "height": 3024},
            {"id": 2, "format": "HEIF", "media_type": "image", "taken_at": None, "width": 1000, "height": 750},
        ]), 1)

    def test_heic_is_recommended_in_same_view(self):
        jpg, heic = self.shot(NOON), self.shot(None)
        self.as_heic(heic)
        self.pair(jpg, heic, 0)
        self.compare(same=True)
        self.assertEqual(self.best("?view=same"), heic)   # 촬영 시각이 없어도 HEIC
        self.flag(jpg, "note", "메모")
        self.assertEqual(self.best("?view=same"), heic)   # 직접 쓴 설명은 버리지 않고 남길 사진으로 병합 — 대표는 HEIC 그대로

    def test_same_view_lists_only_identical_pictures(self):
        a, stripped, edited = self.shot(NOON), self.shot(None, sharpness=5000), self.shot(NOON, text="x")
        small = self.shot(NOON, size=(320, 240))
        for pid in (stripped, edited, small):
            self.pair(a, pid, 0)
        first = self.get("?view=same")
        self.assertEqual((first["total"], first["same_pending"]), (0, 2))   # 크기가 다른 사본은 후보가 아님
        self.assertEqual(self.compare(same=True).get_json()["same_pending"], 0)
        data = self.get("?view=same")
        g = data["groups"][0]
        self.assertEqual((data["counts"]["same"], data["same_pending"], g["count"], g["best_id"]), (1, 0, 2, a))
        self.assertEqual([p["id"] for p in g["photos"]], [a, stripped])
        self.assertGreater(data["same_bytes"], 0)
        res = self.call("post", "/api/photos/cleanup/similar", json={"keep_id": a, "remove_ids": [stripped]}).get_json()
        self.assertEqual(res["skipped"], [])
        self.assertEqual((res["moved"], self.get("?view=same")["total"]), (1, 0))

    def test_consecutive_shots_are_not_same_candidates(self):
        sub = lambda v: json.dumps({"SubsecTimeOriginal": v})
        a, b = self.shot(NOON, exif=sub("100")), self.shot(NOON, exif=sub("400"))
        c = self.shot("2026-10-01T12:00:02", text="x")
        self.pair(a, b, 0), self.pair(a, c, 0)
        self.assertEqual(photo_diff.same_candidates(self.conn, {a, b, c}), [])

    def test_own_text_is_shown_and_preferred(self):
        a, b = self.shot(NOON), self.shot(None)
        self.conn.execute("INSERT INTO photo_flags (sha256, note) SELECT sha256, '메모' FROM photos WHERE id = ?", (b,))
        self.conn.commit()
        got = self.notes(a, b)
        self.assertEqual(len(got), 1)
        kind, text = got[0]
        self.assertEqual(kind, "same")
        self.assertRegex(text, r"^🟰 그림 같음 · JPG · 640×480 · \d+KB · 촬영 시각 없음 · ✏️ 직접 쓴 설명·태그 있음$")
        # 설명은 남길 사진으로 병합하므로 대표를 바꾸지 않습니다 (같은 화질·같은 폴더면 먼저 등록된 쪽)
        self.assertEqual(self.get("?view=same")["groups"][0]["best_id"], a)

    def test_three_principles_image_size_then_location(self):
        # 3원칙: 어떤 이미지를 쓸지는 HEIC·용량, 화질이 비슷하면 어디에 있는지(이름 붙인 폴더 > 날짜 > 자동 올리기)
        small_auto = self.shot(NOON, folder="자동 올리기")
        big_date = self.shot(NOON, folder="21년도/202110")
        self.conn.execute("UPDATE photos SET size_bytes = 1200000 WHERE id = ?", (small_auto,))
        self.conn.execute("UPDATE photos SET size_bytes = 2800000 WHERE id = ?", (big_date,))
        self.conn.commit()
        self.pair(small_auto, big_date, 0)
        self.compare(same=True)
        self.assertEqual(self.best("?view=same"), big_date)   # 자동 올리기 1.2MB vs 날짜 폴더 2.8MB → 큰 용량

        # 용량 차이가 2% 안이면 같은 화질 → 이름 붙인 폴더 > 날짜 폴더 > 자동 올리기
        self.conn.execute("UPDATE photos SET size_bytes = 2810000 WHERE id = ?", (small_auto,))
        self.conn.commit()
        self.assertEqual(self.best("?view=same"), big_date)   # 자동 올리기는 이름 붙인 폴더가 아님 → 날짜 폴더 우선
        moved = self.shot(NOON, folder="제주여행")
        self.conn.execute("UPDATE photos SET size_bytes = 2810000 WHERE id = ?", (moved,))
        self.conn.commit()
        self.pair(big_date, moved, 0)
        self.pair(small_auto, moved, 0)
        self.compare(same=True)
        self.assertEqual(self.best("?view=same"), moved)       # 이름 붙인 폴더 > 날짜 폴더
        self.assertEqual(photo_diff.location_pick([
            {"id": 1, "folders": {"Pictures/자동 올리기"}, "files": [{"id": 1, "media_id": 1, "rel_path": "Pictures/자동 올리기/a.jpg", "first_seen_at": "2026-01-01"}]},
            {"id": 2, "folders": {"Pictures/21년도/202110"}, "files": [{"id": 2, "media_id": 1, "rel_path": "Pictures/21년도/202110/b.jpg", "first_seen_at": "2026-01-02"}]},
        ]), 2)

    def test_unreadable_original_is_reported_once(self):
        a, b = self.shot(NOON), self.shot(NOON)
        self.path_of(b).write_bytes(b"broken")
        kind, text = self.notes(a, b)[0]
        self.assertEqual((kind, text.split(" · ")[0]), ("other", "원본을 읽지 못해 그림을 비교하지 못함"))
        self.assertEqual(self.compare(pairs=[[a, b]]).get_json()["done"], 0)

    def test_sensitive_photos_stay_out_of_same_view(self):
        a, b = self.shot(NOON), self.shot(NOON)
        self.notes(a, b)
        self.assertEqual(self.get()["counts"]["same"], 1)
        self.conn.execute("INSERT INTO photo_flags (sha256, sensitive, updated_at) SELECT sha256, 1, '2026' FROM photos WHERE id = ?", (b,))
        self.conn.commit()
        self.assertEqual(self.get()["counts"]["same"], 0)

    def test_compare_is_admin_only_and_checks_input(self):
        for bad in ([[1]], [["1", 2]], [[True, 2]], "x", [[1, 2]] * 201):
            self.assertEqual(self.compare(pairs=bad).status_code, 400)
        self.assertEqual(self.compare(pairs=[[9998, 9999]]).get_json()["diffs"], {})
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated")
        self.assertEqual(self.compare(same=True).status_code, 403)

    def scan(self):
        return base.pix.find_same_copies_after_scan(self.conn, self.cfg)

    def notices(self):
        return admin_notifications._same_copy_notifications(base.time.time())

    def log(self):
        return self.conn.execute("SELECT photo_id, detail FROM photo_auto_log WHERE action = 'same_copy_found' ORDER BY id").fetchall()

    def test_scan_finds_copies_and_notifies_until_cleaned(self):
        a, copy, edited = self.shot(NOON), self.shot(None), self.shot(NOON, text="x")
        self.pair(a, copy, 0), self.pair(a, edited, 0)
        self.assertEqual(self.notices(), [])
        self.scan()
        self.assertEqual([(r["photo_id"], r["detail"].split()[0]) for r in self.log()], [(copy, f"#{a}")])   # 편집본은 빼고
        self.assertTrue(all(self.path_of(i).exists() for i in (a, copy, edited)))   # 옮기지 않음
        n = self.notices()[0]
        self.assertEqual((n["title"], n["sticky"], n["target"]["open"]), ("그림이 같은 사본 1장을 새로 찾음", True, "openSamePictureView"))
        self.scan()
        self.assertEqual((len(self.log()), self.notices()[0]["id"]), (1, n["id"]))   # 다시 스캔해도 새 알림이 아님
        self.call("post", "/api/photos/cleanup/similar", json={"keep_id": a, "remove_ids": [copy]})
        self.assertEqual(self.notices(), [])

    def test_known_copies_do_not_notify(self):
        a, copy = self.shot(NOON), self.shot(NOON)
        self.notes(a, copy)   # 화면에서 이미 비교한 사본
        self.scan()
        self.assertEqual((len(self.log()), self.notices()), (0, []))

    def test_new_find_changes_notice_id(self):
        a, b = self.shot(NOON), self.shot(NOON)
        self.pair(a, b, 0)
        self.scan()
        first = self.notices()[0]["id"]
        c = self.shot(None)
        self.pair(a, c, 0)
        self.scan()
        n = self.notices()[0]
        self.assertNotEqual(n["id"], first)
        self.assertIn("2장", n["title"])

    def test_hidden_photos_and_old_finds_do_not_notify(self):
        a, b = self.shot(NOON), self.shot(NOON)
        self.pair(a, b, 0)
        self.scan()
        self.conn.execute("INSERT INTO photo_flags (sha256, hidden) SELECT sha256, 1 FROM photos WHERE id = ?", (b,))
        self.conn.commit()
        self.assertEqual(self.notices(), [])
        self.conn.execute("DELETE FROM photo_flags")
        self.conn.commit()
        self.assertEqual(len(self.notices()), 1)
        self.conn.execute("UPDATE photo_auto_log SET created_at = '2020-01-01T00:00:00+00:00'")
        self.conn.commit()
        self.assertEqual(self.notices(), [])

    def test_time_limit_leaves_rest_for_next_scan(self):
        a, b, c = self.shot(NOON), self.shot(NOON), self.shot(None)
        self.pair(a, b, 0), self.pair(a, c, 0)
        find = lambda: photo_diff.find_new_copies(self.conn, self.path_of, budget=0)
        self.assertEqual([find(), find(), find()], [(1, 1, 1), (1, 1, 0), (0, 0, 0)])

    def test_scan_survives_compare_failure(self):
        with base.mock.patch.object(photo_diff, "find_new_copies", side_effect=RuntimeError("x")):
            self.scan()   # 예외가 밖으로 나오지 않아야 함

    def test_pair_order_puts_heic_first(self):
        heic, jpg = {"format": "HEIF", "sha256": "f"}, {"format": "JPEG", "sha256": "a"}
        self.assertEqual(photo_diff.pair_order(jpg, heic), (heic, jpg))
        self.assertGreater(photo_diff.RESIZED_DIFF, hp.MAX_DIFF)


if __name__ == "__main__":
    unittest.main()
