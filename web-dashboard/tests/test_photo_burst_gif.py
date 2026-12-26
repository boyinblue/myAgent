#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 연속 사진 → GIF · 🪞 비슷한 사진 정리 묶음 회귀 테스트

- 묶음 기준: 촬영 간격·카메라·어둡거나 흐린 사진의 엄격한 기준·같은 컷 사본 제외.
- POST /api/photos/bursts/gif: 촬영 순서, 민감·숨김 이어받기, 대표만 남기기(정리함), 실패하면 원본 유지.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_photo_burst_gif.py -v
"""

import os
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
import photo_burst  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from PIL import Image  # noqa: E402

RED, GREEN, BLUE = (220, 30, 30), (30, 200, 30), (30, 30, 220)


class BurstTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "ssd"
        (self.root / "Pictures").mkdir(parents=True)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path,
                    "sensitive_until_year": 2015}
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        pix.register_functions(self.conn)
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        self.conn.commit()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        for p in (mock.patch.object(photos, "_db", side_effect=self._fresh_db),
                  mock.patch.object(photos, "_media_root", return_value=self.root),
                  mock.patch.object(pix, "check_medium", return_value=(True, None, {})),
                  mock.patch.object(pix, "AUTO_LOG_PATH", Path(self.tmp.name) / "auto.log")):
            p.start()
            self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, self.cfg

    def admin(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add(self, taken_at, color=RED, *, phash="0" * 16, dhash="0" * 16, camera="CAM", brightness=120,
            sharpness=900, size=(320, 240), exif=None, media_type="image", fmt="JPEG", is_animated=0, ext=".jpg"):
        self._n += 1
        rel = f"Pictures/IMG_{self._n:04d}{ext}"
        if media_type == "video":
            (self.root / rel).write_bytes(b"\x00\x00\x00\x18ftypmp42" + str(self._n).encode())
        else:
            Image.new("RGB", size, color).save(self.root / rel, format=fmt, quality=95, comment=str(self._n).encode())
        path = self.root / rel
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                   phash, dhash, brightness, sharpness, clipped_ratio, exif_json, is_animated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
            (pix.sha256_file(path), path.stat().st_size, fmt, media_type, taken_at, camera, *size, phash, dhash,
             brightness, sharpness, exif, is_animated)).lastrowid
        self.conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
                             VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, path.name, path.stat().st_size))
        self.conn.commit()
        return pid

    def pair(self, a, b, distance=2):
        self.conn.execute("INSERT INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, ?)",
                          (min(a, b), max(a, b), distance))
        self.conn.commit()

    def path_of(self, pid):
        return self.root / self.conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()[0]

    def groups(self, **kw):
        return [g["ids"] for g in photo_burst.burst_groups(self.conn, **kw)]


class BurstGroupTest(BurstTestCase):
    def two(self, second="2026-12-19T10:00:05", distance=2, first=None, other=None):
        a = self.add("2026-12-19T10:00:00", **(first or {}))
        b = self.add(second, **(other or first or {}))
        self.pair(a, b, distance)
        return a, b

    def test_close_shots_are_grouped_in_time_order(self):
        late = self.add("2026-12-19T10:00:09")
        early = self.add("2026-12-19T10:00:00+09:00")   # 시간대 표시가 섞여 있어도 비교
        self.pair(late, early)
        self.assertEqual(self.groups(), [[early, late]])

    def test_far_apart_shots_are_not_grouped(self):
        self.two("2026-12-19T10:05:00")
        self.assertEqual(self.groups(), [])

    def test_unknown_time_is_not_grouped(self):
        self.two("2026-12-19")
        a, b = self.add(None), self.add(None)
        self.pair(a, b, 0)
        self.assertEqual(self.groups(), [])

    def test_different_camera_is_not_grouped(self):
        self.two(first={"camera": "A"}, other={"camera": "B"})
        self.assertEqual(self.groups(), [])

    def test_dark_or_blurry_needs_stricter_match(self):
        for weak in ({"brightness": 20}, {"sharpness": 50}):
            with self.subTest(weak=weak):
                self.conn.execute("DELETE FROM photo_similar_pairs")
                ok = self.two(first=weak)
                self.two("2026-12-19T10:00:20", first=weak)                       # 10초 넘음
                self.two(first=weak, other={**weak, "dhash": "f" * 16})           # dHash 가 다름
                self.assertEqual(self.groups(max_distance=4), [list(ok)])

    def near(self, seconds, bits, **kw):
        """첫 사진과 pHash 가 bits 만큼 다른 사진을 seconds 초 뒤에 (쌍 표에는 없음)."""
        kw = {"phash": f"{(1 << bits) - 1:016x}", **kw}
        first = {k: v for k, v in kw.items() if k in ("brightness", "sharpness")}
        a = self.add("2026-12-19T10:00:00", **first)
        b = self.add(f"2026-12-19T10:00:{seconds:02d}", **kw)
        found = [g for g in photo_burst.burst_groups(self.conn) if g["ids"] == [a, b]]
        self.conn.execute("DELETE FROM photo_files")
        self.conn.commit()
        return found

    def test_closer_shots_may_look_less_similar(self):
        self.pair(self.add(None), self.add(None))   # 쌍 표가 비면 다시 계산하므로 채워 둠
        for seconds, bits, expected in ((2, 18, True), (2, 19, False), (8, 14, True), (8, 15, False), (12, 8, False)):
            with self.subTest(seconds=seconds, bits=bits):
                found = self.near(seconds, bits)
                self.assertEqual(bool(found), expected)
                if found:
                    self.assertTrue(found[0]["loose"])
        self.assertTrue(self.near(2, 18, brightness=20))           # 어두워도 바로 이어 찍었으면 묶음
        self.assertFalse(self.near(12, 0, brightness=20))
        self.assertFalse(self.near(2, 18, dhash="f" * 16))
        self.assertFalse(self.near(2, 18, camera="OTHER"))
        self.assertFalse(self.near(0, 10, size=(160, 120)))        # 같은 순간의 잘라 낸 사본

    def test_strict_setting_and_gap_limit_turn_off_loose_match(self):
        a, b = self.two()
        self.assertFalse(photo_burst.burst_groups(self.conn)[0]["loose"])
        c = self.add("2026-12-19T10:00:07", phash=f"{(1 << 12) - 1:016x}")
        self.assertEqual(self.groups(), [[a, b, c]])
        self.assertEqual(self.groups(max_distance=4), [[a, b]])
        self.assertEqual(self.groups(max_gap=1), [])

    def test_resized_copy_is_left_out(self):
        a = self.add("2026-12-19T10:00:00")
        copy = self.add("2026-12-19T10:00:00", size=(160, 120))
        self.pair(a, copy, 0)
        self.assertEqual(self.groups(), [])
        b = self.add("2026-12-19T10:00:02")
        self.pair(a, b)
        self.pair(copy, b)
        self.assertEqual(photo_burst.burst_groups(self.conn)[0]["ids"], [a, b])
        self.assertEqual(photo_burst.burst_groups(self.conn)[0]["copies"], 1)

    def test_same_second_burst_uses_subsec(self):
        b = self.add("2026-12-19T10:00:00", exif='{"SubsecTimeOriginal": "700"}')
        a = self.add("2026-12-19T10:00:00", exif='{"SubsecTimeOriginal": "100"}')
        self.pair(a, b, 0)
        self.assertEqual(self.groups(), [[a, b]])


class GifDirectionTest(unittest.TestCase):
    """장면마다 방향이 달라도 대표 사진 방향으로 맞춥니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def scene(self, shift=0):
        img = Image.new("RGB", (400, 300), (40, 40, 40))
        img.paste((230, 230, 230), (0, 0, 400, 90))              # 위쪽이 밝음
        img.paste((230, 30, 30), (30 + shift, 180, 110 + shift, 260))
        return img

    def gif(self, images, keep, rotations=None):
        frames = []
        for i, img in enumerate(images):
            img.save(self.dir / f"{i}.png")
            frames.append((self.dir / f"{i}.png", (rotations or [0] * len(images))[i]))
        photo_burst.make_gif(frames, self.dir / "o.gif", keep=keep)
        with Image.open(self.dir / "o.gif") as gif:
            out = []
            for i in range(gif.n_frames):
                gif.seek(i)
                out.append(gif.convert("RGB"))
        return out

    def assert_upright(self, frames, size=(400, 300)):
        for i, f in enumerate(frames):
            self.assertEqual(f.size, size)
            self.assertGreater(min(f.getpixel((200, 30))), 200, i)     # 위쪽이 밝고
            self.assertLess(max(f.getpixel((200, 285))), 70, i)        # 아래쪽이 어두움

    def test_turned_frames_follow_representative(self):
        images = [self.scene(0).rotate(90, expand=True), self.scene(10), self.scene(20).rotate(-90, expand=True),
                  self.scene(30).rotate(180)]
        frames = self.gif(images, keep=1)
        self.assertEqual(len(frames), 4)
        self.assert_upright(frames)

    def test_representative_view_rotation_decides_direction(self):
        images = [self.scene(0), self.scene(10)]
        frames = self.gif(images, keep=0, rotations=[90, 0])   # 대표만 대시보드에서 돌려 둔 경우
        self.assertEqual({f.size for f in frames}, {(300, 400)})
        for f in frames:
            self.assertGreater(min(f.getpixel((285, 200))), 200)

    def test_unclear_direction_is_left_alone(self):
        flat = Image.new("RGB", (400, 300), (10, 10, 10))
        self.assertEqual(photo_burst.turn_to_match(self.scene(), flat), 0)
        self.assertEqual(photo_burst.turn_to_match(self.scene(), self.scene(40)), 0)


class CleanupGroupsTest(BurstTestCase):
    """🪞 비슷한 사진 정리: 연속 촬영과 그 밖의 비슷한 사진을 한 목록으로."""

    def merged(self):
        return [(g["burst"], g["ids"], g["extra"], g["far"]) for g in photo_burst.cleanup_groups(self.conn)]

    def get(self, query=""):
        return self.call("get", "/api/photos/similar" + query).get_json()

    def scene(self):
        """연속 2장(+같은 날·다른 날 비슷한 사진) · 다른 연속 2장 · 시각이 먼 비슷한 2장"""
        a = [self.add("2026-12-19T10:00:00"), self.add("2026-12-19T10:00:04")]
        near, far = self.add("2026-12-19T15:00:00"), self.add("2026-11-01T10:00:00")
        b = [self.add("2026-12-20T10:00:00"), self.add("2026-12-20T10:00:04")]
        other = [self.add("2026-10-01T10:00:00"), self.add("2026-10-02T10:00:00")]
        for x, y, d in ((*a, 2), (a[0], near, 3), (near, far, 5), (*b, 2), (a[1], b[0], 4), (*other, 1)):
            self.pair(x, y, d)
        return a, near, far, b, other

    def test_each_photo_is_in_one_group_and_bursts_stay_apart(self):
        a, near, far, b, other = self.scene()
        self.assertEqual(self.merged(), [(True, b, [], []), (True, a, [far, near], [far]), (False, other, [], [])])

    def test_api_views_offset_and_photo_order(self):
        self.admin()
        a, near, far, b, other = self.scene()
        data = self.get()
        self.assertEqual((data["total"], data["counts"]), (3, {"all": 3, "burst": 2, "other": 1, "same": 0, "heic": 0}))
        g = data["groups"][1]
        self.assertEqual(([p["id"] for p in g["photos"]], g["frames"], g["count"], g["skip"]), ([*a, far, near], 2, 4, [far]))
        self.assertIn(g["best_id"], a)                          # 대표는 GIF 장면 가운데서
        self.assertEqual([x["burst"] for x in self.get("?view=burst")["groups"]], [True, True])
        got = self.get("?view=other")["groups"][0]
        self.assertEqual((got["burst"], got["days"], [p["id"] for p in got["photos"]]), (False, 2, other))
        self.assertEqual([g["photos"][0]["id"] for g in self.get("?offset=1&per_page=1")["groups"]], [a[0]])
        self.assertEqual(self.call("get", "/api/photos/similar?view=x").status_code, 400)

    def test_list_is_fresh_after_cleanup(self):
        self.admin()
        a, near, far, b, other = self.scene()
        self.assertEqual(self.get()["total"], 3)
        res = self.call("post", "/api/photos/cleanup/similar", json={"keep_id": other[0], "remove_ids": [other[1]]}).get_json()
        self.assertEqual((res["moved"], self.get()["counts"]["other"]), (1, 0))
        res = self.call("post", "/api/photos/bulk/delete", json={"ids": b}).get_json()
        self.assertEqual((res["moved"], self.get()["total"]), (2, 1))

    def test_cleanup_accepts_less_similar_burst_but_not_unrelated(self):
        self.admin()
        a = self.add("2026-12-19T10:00:00")
        b = self.add("2026-12-19T10:00:01", phash="0" * 13 + "fff", dhash="0" * 14 + "ff")   # 덜 비슷해 쌍 목록에는 없음
        self.pair(self.add("2025-01-01T10:00:00"), self.add("2025-01-01T10:00:05"))
        stranger = self.add("2024-01-01T10:00:00")
        self.assertEqual(self.merged()[0][1], [a, b])
        clean = lambda pid: self.call("post", "/api/photos/cleanup/similar", json={"keep_id": a, "remove_ids": [pid]})
        self.assertEqual(clean(stranger).status_code, 400)
        self.assertTrue(self.path_of(stranger).exists())
        self.assertEqual(clean(b).get_json()["moved"], 1)


class BurstGifApiTest(BurstTestCase):
    def burst(self, year=2026):
        # 등록 순서와 촬영 순서를 다르게
        blue = self.add(f"{year}-12-19T10:00:06", BLUE)
        red = self.add(f"{year}-12-19T10:00:00", RED)
        green = self.add(f"{year}-12-19T10:00:03", GREEN)
        self.pair(red, green)
        self.pair(green, blue)
        return red, green, blue

    def post(self, **body):
        return self.call("post", "/api/photos/bursts/gif", json=body)

    def test_admin_only(self):
        ids = self.burst()
        self.assertEqual(self.call("get", "/api/photos/similar").status_code, 403)
        self.assertEqual(self.post(ids=ids, keep_id=ids[0]).status_code, 403)

    def test_list_prefers_liked_photo(self):
        self.admin()
        red, green, blue = self.burst()
        self.conn.execute("INSERT INTO photo_flags (sha256, liked) SELECT sha256, 1 FROM photos WHERE id = ?", (blue,))
        self.conn.commit()
        data = self.call("get", "/api/photos/similar?view=burst").get_json()
        self.assertEqual(data["total"], 1)
        self.assertEqual([p["id"] for p in data["groups"][0]["photos"]], [red, green, blue])
        self.assertEqual(data["groups"][0]["best_id"], blue)

    def test_make_gif_and_keep_only_representative(self):
        self.admin()
        red, green, blue = self.burst()
        paths = {i: self.path_of(i) for i in (red, green, blue)}
        resp = self.post(ids=[blue, red, green], keep_id=green, cleanup=True, delay_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["frames"], data["moved"], data["skipped"]), (3, 2, []))
        gif_path = self.root / data["path"]
        self.assertEqual(gif_path.name, "20261219_100000_연속사진_3장.gif")
        with Image.open(gif_path) as gif:
            self.assertEqual((gif.n_frames, gif.info["duration"], gif.info["loop"]), (3, 150, 0))
            for i, color in enumerate((RED, GREEN, BLUE)):
                gif.seek(i)
                got = gif.convert("RGB").getpixel((100, 100))
                self.assertTrue(all(abs(x - y) < 12 for x, y in zip(got, color)), (i, got))
        self.assertEqual([paths[i].exists() for i in (red, green, blue)], [False, True, False])
        row = self.conn.execute("SELECT taken_at, is_animated, phash FROM photos WHERE id = ?", (data["gif_id"],)).fetchone()
        # 대표 사진(초록 10:00:03)의 촬영 시각을 그대로 승계합니다 (첫 장면 10:00:00 이 아님)
        self.assertEqual(tuple(row), ("2026-12-19T10:00:03", 1, None))
        self.assertEqual(list(gif_path.parent.glob(".burst-*")), [])
        anim = self.call("get", f"/api/photos/{data['gif_id']}/animation")
        self.assertEqual((anim.status_code, anim.mimetype), (200, "image/gif"))
        anim.close()
        # 정리함에서 되돌리기
        self.assertEqual(pix.restore_batch(self.conn, self.cfg, data["batch"])["restored"], 2)
        self.assertTrue(all(p.exists() for p in paths.values()))

    def test_ten_photos_make_ten_frame_gif_including_representative(self):
        """10장 → 대표 사진까지 들어간 10장면 GIF + 원본은 대표 1장만 남음."""
        self.admin()
        ids = [self.add(f"2026-12-19T10:00:{i:02d}", (20 + 22 * i, 120, 240 - 22 * i)) for i in range(10)]
        for a, b in zip(ids, ids[1:]):
            self.pair(a, b)
        paths = {i: self.path_of(i) for i in ids}
        keep = ids[4]
        data = self.post(ids=ids, keep_id=keep, cleanup=True).get_json()
        self.assertEqual((data["frames"], data["moved"], data["skipped"]), (10, 9, []))
        with Image.open(self.root / data["path"]) as gif:
            self.assertEqual(gif.n_frames, 10)
            gif.seek(4)   # 대표 사진 장면
            got = gif.convert("RGB").getpixel((100, 100))
            self.assertTrue(all(abs(x - y) < 12 for x, y in zip(got, (108, 120, 152))), got)
        self.assertEqual([i for i in ids if paths[i].exists()], [keep])

    def test_without_cleanup_keeps_originals_and_reuses_same_gif(self):
        self.admin()
        ids = self.burst()
        first = self.post(ids=ids, keep_id=ids[0]).get_json()
        again = self.post(ids=ids, keep_id=ids[0]).get_json()
        self.assertEqual((first["moved"], first["existing"], again["existing"]), (0, False, True))
        self.assertEqual(first["gif_id"], again["gif_id"])
        self.assertTrue(all(self.path_of(i).exists() for i in ids))
        self.assertEqual(len(list(self.root.rglob("*.gif"))), 1)

    def test_sensitive_and_hidden_are_inherited(self):
        self.admin()
        ids = self.burst()
        sha = [r[0] for r in self.conn.execute("SELECT sha256 FROM photos ORDER BY id")]
        pix.mark_sensitive(self.conn, sha[:1])
        pix.mark_hidden(self.conn, sha[1:2])
        self.conn.commit()
        data = self.post(ids=ids, keep_id=ids[0]).get_json()
        flags = self.conn.execute("""SELECT sensitive, hidden FROM photo_flags WHERE sha256 =
                                     (SELECT sha256 FROM photos WHERE id = ?)""", (data["gif_id"],)).fetchone()
        self.assertEqual(tuple(flags), (1, 1))
        self.assertEqual(self.call("get", f"/api/photos/{data['gif_id']}/animation").status_code, 404)

    def test_old_unlocked_photos_do_not_become_sensitive_or_hidden(self):
        self.admin()
        ids = self.burst(year=2014)
        data = self.post(ids=ids, keep_id=ids[0]).get_json()
        flags = self.conn.execute("""SELECT COALESCE(sensitive, 0), COALESCE(hidden, 0) FROM photo_flags WHERE sha256 =
                                       (SELECT sha256 FROM photos WHERE id = ?)""", (data["gif_id"],)).fetchone()
        self.assertEqual(tuple(flags), (0, 0))   # 오래된 사진 자동 숨김 규칙보다 원본 상태를 따름

    def test_failure_leaves_originals(self):
        self.admin()
        ids = self.burst()
        with mock.patch.object(photo_burst, "make_gif", side_effect=OSError("깨진 파일")):
            self.assertEqual(self.post(ids=ids, keep_id=ids[0], cleanup=True).status_code, 500)
        self.assertTrue(all(self.path_of(i).exists() for i in ids))
        self.path_of(ids[1]).unlink()
        self.assertEqual(self.post(ids=ids, keep_id=ids[0], cleanup=True).status_code, 409)
        self.assertTrue(self.path_of(ids[2]).exists())
        self.assertEqual(list(self.root.rglob("*.gif")), [])

    # ---- 메타데이터 기록·간격·저장 위치·대표 승계 ----

    def note_of(self, photo_id):
        row = self.conn.execute(
            "SELECT note FROM photo_flags WHERE sha256 = (SELECT sha256 FROM photos WHERE id = ?)",
            (photo_id,)).fetchone()
        return (row[0] if row else "") or ""

    def history_of(self, photo_id, event_type="gif_created"):
        return self.conn.execute("SELECT actor, detail FROM photo_history WHERE photo_id = ? AND event_type = ? ORDER BY id",
                                 (photo_id, event_type)).fetchall()

    def test_metadata_note_and_history_recorded(self):
        self.admin()
        red, green, blue = self.burst()
        names = {r[0]: r[1] for r in self.conn.execute("SELECT photo_id, file_name FROM photo_files")}
        sizes = {r[0]: r[1] for r in self.conn.execute("SELECT id, size_bytes FROM photos")}
        resp = self.post(ids=[red, green, blue], keep_id=green, cleanup=True, frame_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["frame_ms"], data["delay_ms"], data["output_dir"]), (150, 150, "Pictures"))
        gif_path = self.root / data["path"]
        gif_bytes = gif_path.stat().st_size
        originals = sum(sizes[i] for i in (red, green, blue))
        note = self.note_of(data["gif_id"])
        self.assertEqual(data["note"], note)
        self.assertIn("myAgent 연속 사진 GIF", note)
        self.assertIn("KST", note)
        self.assertIn(f"원본(3장): {names[red]}, {names[green]}, {names[blue]}", note)
        self.assertIn(f"대표: {names[green]}", note)
        self.assertIn(f"정리함 이동(2장): {names[red]}, {names[blue]}", note)
        self.assertIn("프레임: 3장 · 0.15초(150ms) · 무한 반복 · 320×240", note)
        self.assertIn(f"용량: 원본 {originals:,} B → GIF {gif_bytes:,} B", note)
        self.assertIn("저장 폴더: Pictures", note)
        hist = self.history_of(data["gif_id"])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["actor"], "대시보드")
        for piece in ("myAgent 연속 사진 GIF", names[green], "정리함 이동(2장)", "150ms", "320×240",
                      f"GIF {gif_bytes:,} B"):
            self.assertIn(piece, hist[0]["detail"])

    def test_note_without_cleanup_has_no_trash_line(self):
        self.admin()
        red, green, blue = self.burst()
        data = self.post(ids=[red, green, blue], keep_id=red).get_json()
        note = self.note_of(data["gif_id"])
        self.assertNotIn("정리함 이동", note)
        keep_name = self.conn.execute("SELECT file_name FROM photo_files WHERE photo_id = ?", (red,)).fetchone()[0]
        self.assertIn(f"대표: {keep_name}", note)
        self.assertIn("저장 폴더: Pictures", note)

    def test_frame_ms_alias_range_and_backward_compatible_delay_ms(self):
        self.admin()
        ids = self.burst()
        # 예전 이름 delay_ms 도 그대로 동작 (기본 300ms)
        legacy = self.post(ids=ids, keep_id=ids[0], delay_ms=150).get_json()
        self.assertEqual(legacy["frame_ms"], 150)
        with Image.open(self.root / legacy["path"]) as gif:
            self.assertEqual((gif.n_frames, gif.info["duration"]), (3, 150))
        default = self.post(ids=ids, keep_id=ids[0]).get_json()
        self.assertEqual(default["frame_ms"], 300)
        self.assertEqual(self.post(ids=ids, keep_id=ids[0], duration_ms=90).get_json()["frame_ms"], 90)
        # frame_ms 별칭 + 자유 범위 (80~2000ms, GIF 저장 단위는 10ms)
        for ms in (80, 120, 2000):
            with self.subTest(ms=ms):
                resp = self.post(ids=ids, keep_id=ids[0], frame_ms=ms)
                self.assertEqual(resp.status_code, 200, resp.get_json())
                data = resp.get_json()
                self.assertEqual(data["frame_ms"], ms)
                with Image.open(self.root / data["path"]) as gif:
                    self.assertEqual((gif.n_frames, gif.info["duration"]), (3, ms))
        for bad in (79, 2001, 0, -5, "x", True):
            with self.subTest(bad=bad):
                self.assertEqual(self.post(ids=ids, keep_id=ids[0], frame_ms=bad).status_code, 400)
        self.assertEqual(self.post(ids=ids, keep_id=ids[0], delay_ms=50).status_code, 400)

    def test_output_dir_inside_media_and_path_escape_blocked(self):
        self.admin()
        ids = self.burst()
        ok = self.post(ids=ids, keep_id=ids[0], frame_ms=300, output_dir="Pictures/GIF/2026")
        data = ok.get_json()
        self.assertEqual(ok.status_code, 200, data)
        self.assertEqual(data["output_dir"], "Pictures/GIF/2026")
        self.assertTrue(data["path"].startswith("Pictures/GIF/2026/"))
        self.assertTrue((self.root / data["path"]).is_file())
        self.assertIn("저장 폴더: Pictures/GIF/2026", data["note"])
        root_ok = self.post(ids=ids, keep_id=ids[0], frame_ms=310, output_dir=".").get_json()  # 매체 최상위
        self.assertEqual(root_ok["output_dir"], "")
        self.assertNotIn("/", root_ok["path"])
        self.assertTrue((self.root / root_ok["path"]).is_file())
        for bad in ("../outside", "Pictures/../../outside", "/etc/evil", "C:/evil", "~", ".photo_trash",
                    "Pictures/.hidden", "Pictures/.."):
            with self.subTest(bad=bad):
                resp = self.post(ids=ids, keep_id=ids[0], frame_ms=320, output_dir=bad)
                self.assertEqual(resp.status_code, 400, resp.get_json())
                self.assertEqual(resp.get_json().get("error_code"), "bad_output_dir")
        for bad in (123, ["Pictures"]):
            self.assertEqual(self.post(ids=ids, keep_id=ids[0], output_dir=bad).status_code, 400)
        self.assertFalse((self.root.parent / "outside").exists())
        self.assertFalse((self.root.parent / "evil").exists())

    def test_representative_taken_at_user_tags_and_flags_inherited(self):
        self.admin()
        red, green, blue = self.burst()
        shas = {i: self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (i,)).fetchone()[0]
                for i in (red, green, blue)}
        # 대표(초록, 10:00:03)에만 사용자 태그, 모든 사진에 공통 AI 태그
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '추억', 'user')", (shas[green],))
        self.conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '공통', 'ai')",
                              [(shas[i],) for i in (red, green, blue)])
        self.conn.commit()
        data = self.post(ids=[red, green, blue], keep_id=green).get_json()
        self.assertEqual(self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (data["gif_id"],)).fetchone()[0],
                         "2026-12-19T10:00:03")
        gif_sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (data["gif_id"],)).fetchone()[0]
        tags = {(r[0], r[1]) for r in self.conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ?", (gif_sha,))}
        self.assertIn(("추억", "user"), tags)
        self.assertIn(("공통", "ai"), tags)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ? AND tag = '추억'",
                                           (gif_sha,)).fetchone()[0], 1)
        flags = self.conn.execute("""SELECT COALESCE(sensitive, 0), COALESCE(hidden, 0) FROM photo_flags WHERE sha256 = ?""",
                                  (gif_sha,)).fetchone()
        self.assertEqual(tuple(flags), (0, 0))   # 원본이 민감·숨김이 아니면 GIF 도 아님

    def test_rejects_unrelated_photo_and_bad_input(self):
        self.admin()
        ids = self.burst()
        other = self.add("2026-12-20T10:00:00")
        self.assertEqual(self.post(ids=[*ids, other], keep_id=ids[0]).status_code, 400)
        self.assertEqual(self.post(ids=ids, keep_id=other).status_code, 400)
        self.assertEqual(self.post(ids=ids[:1], keep_id=ids[0]).status_code, 400)
        self.assertEqual(self.post(ids=ids, keep_id=ids[0], size=99999).status_code, 400)
        self.assertEqual(self.post(ids="x", keep_id=ids[0]).status_code, 400)

    # ---- 우클릭 '🎞️ GIF 만들기' — 임의로 고른 사진(photo_ids) ----

    def selection(self, specs):
        """연속 촬영 묶음이 아닌(날짜·카메라가 제각각인) 사진들. [(taken_at, color, camera), ...]"""
        return [self.add(t, color, camera=camera) for t, color, camera in specs]

    def test_photo_ids_arbitrary_selection_makes_gif_in_shot_order(self):
        self.admin()
        # 등록 순서·선택 순서와 촬영 시각을 다르게 (서로 다른 날짜·카메라 — 연속 촬영 묶음이 아님)
        late = self.add("2026-12-21T10:00:00", BLUE, camera="B")
        early = self.add("2026-12-19T10:00:00", RED, camera="A")
        mid = self.add("2026-12-20T10:00:00", GREEN, camera="C")
        self.assertEqual(self.groups(), [])   # 기존 연속 촬영 묶음에는 없음
        resp = self.post(photo_ids=[late, early, mid], keep_id=mid, frame_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["frames"], data["moved"], data["existing"]), (3, 0, False))
        gif_path = self.root / data["path"]
        self.assertTrue(gif_path.is_file())
        with Image.open(gif_path) as gif:
            self.assertEqual((gif.n_frames, gif.info["duration"], gif.info["loop"]), (3, 150, 0))
            for i, color in enumerate((RED, GREEN, BLUE)):   # 촬영 시각 순
                gif.seek(i)
                got = gif.convert("RGB").getpixel((100, 100))
                self.assertTrue(all(abs(x - y) < 12 for x, y in zip(got, color)), (i, got))
        # 대표 사진(중간)의 촬영 시각·메타데이터를 승계하고 원본은 그대로 둡니다
        row = self.conn.execute("SELECT taken_at, is_animated, phash FROM photos WHERE id = ?", (data["gif_id"],)).fetchone()
        self.assertEqual(tuple(row), ("2026-12-20T10:00:00", 1, None))
        self.assertIn("myAgent 연속 사진 GIF", self.note_of(data["gif_id"]))
        self.assertIn("원본(3장)", self.note_of(data["gif_id"]))
        self.assertTrue(all(self.path_of(i).exists() for i in (late, early, mid)))

    def test_photo_ids_cleanup_and_output_dir(self):
        self.admin()
        early, mid, late = self.selection([("2026-12-19T10:00:00", RED, "A"),
                                            ("2026-12-20T10:00:00", GREEN, "B"),
                                            ("2026-12-21T10:00:00", BLUE, "C")])
        resp = self.post(photo_ids=[early, mid, late], keep_id=early, cleanup=True,
                         output_dir="Pictures/GIF/선택")
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["frames"], data["moved"], data["output_dir"]), (3, 2, "Pictures/GIF/선택"))
        self.assertTrue(data["path"].startswith("Pictures/GIF/선택/"))
        self.assertEqual([self.path_of(i).exists() for i in (early, mid, late)], [True, False, False])
        # 정리함에서 되돌리기
        self.assertEqual(pix.restore_batch(self.conn, self.cfg, data["batch"])["restored"], 2)
        self.assertTrue(all(self.path_of(i).exists() for i in (early, mid, late)))
        for bad in ("../outside", "Pictures/../../outside", "/etc/evil", ".photo_trash"):
            with self.subTest(bad=bad):
                r = self.post(photo_ids=[early, mid], keep_id=early, frame_ms=320, output_dir=bad)
                self.assertEqual(r.status_code, 400, r.get_json())
                self.assertEqual(r.get_json().get("error_code"), "bad_output_dir")
        self.assertFalse((self.root.parent / "outside").exists())

    def test_photo_ids_inherits_sensitive_hidden_and_requires_keep(self):
        self.admin()
        early, mid, late = self.selection([("2026-12-19T10:00:00", RED, "A"),
                                            ("2026-12-20T10:00:00", GREEN, "B"),
                                            ("2026-12-21T10:00:00", BLUE, "C")])
        shas = {i: self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (i,)).fetchone()[0] for i in (early, mid, late)}
        pix.mark_sensitive(self.conn, [shas[early]])
        pix.mark_hidden(self.conn, [shas[late]])
        self.conn.commit()
        data = self.post(photo_ids=[early, mid, late], keep_id=mid).get_json()
        flags = self.conn.execute("""SELECT sensitive, hidden FROM photo_flags WHERE sha256 =
                                     (SELECT sha256 FROM photos WHERE id = ?)""", (data["gif_id"],)).fetchone()
        self.assertEqual(tuple(flags), (1, 1))
        # 대표가 선택 안에 없거나 1장·빈 목록·잘못된 형식
        self.assertEqual(self.post(photo_ids=[early, mid], keep_id=late).status_code, 400)
        self.assertEqual(self.post(photo_ids=[early], keep_id=early).status_code, 400)
        self.assertEqual(self.post(photo_ids=[], keep_id=early).status_code, 400)
        self.assertEqual(self.post(photo_ids="x", keep_id=early).status_code, 400)
        self.assertEqual(self.post(photo_ids=[early, True], keep_id=early).status_code, 400)
        self.assertEqual(self.post(photo_ids=[early, mid], keep_id=early, frame_ms=50).status_code, 400)

    def test_photo_ids_rejects_unknown_video_animated_and_unauthorized(self):
        self.admin()
        early, mid = self.selection([("2026-12-19T10:00:00", RED, "A"),
                                      ("2026-12-20T10:00:00", GREEN, "B")])
        video = self.add("2026-12-21T10:00:00", BLUE, camera="C", media_type="video", fmt="MP4", ext=".mp4")
        animated = self.add("2026-12-22T10:00:00", RED, camera="D", fmt="GIF", is_animated=1, ext=".gif")
        # 존재하지 않는 사진 id
        r = self.post(photo_ids=[early, 987654], keep_id=early)
        self.assertEqual((r.status_code, r.get_json().get("error_code")), (400, "photo_not_found"))
        # 동영상·움직이는 GIF 는 재료로 쓸 수 없음
        for bad in (video, animated):
            with self.subTest(bad=bad):
                r = self.post(photo_ids=[early, mid, bad], keep_id=early)
                self.assertEqual((r.status_code, r.get_json().get("error_code")), (400, "not_image"))
        self.assertEqual(list(self.root.rglob("*_연속사진_*.gif")), [])
        # 로그인하지 않으면 401, 관리자가 아니면 403 admin_required
        anon = dashboard_app.app.test_client()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            r = anon.post("/api/photos/bursts/gif", json={"photo_ids": [early, mid], "keep_id": early},
                          environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r.status_code, 401, r.get_data(as_text=True)[:200])
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
        r = self.post(photo_ids=[early, mid], keep_id=early)
        self.assertEqual((r.status_code, r.get_json().get("code")), (403, "admin_required"))

    def test_photo_ids_without_shot_time_still_works(self):
        self.admin()
        a = self.add(None, RED, camera="A")
        b = self.add(None, GREEN, camera="B")
        resp = self.post(photo_ids=[b, a], keep_id=a)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual(data["frames"], 2)
        self.assertTrue((self.root / data["path"]).is_file())
        with Image.open(self.root / data["path"]) as gif:
            self.assertEqual(gif.n_frames, 2)


if __name__ == "__main__":
    unittest.main()
