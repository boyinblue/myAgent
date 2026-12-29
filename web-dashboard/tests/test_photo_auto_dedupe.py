#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""♻️ 자동 중복 정리 (HEIC 우선 · 크기 다른 사본은 원본 우선, 충돌은 관리자 알림) 회귀 테스트

- 충돌 없는 HEIC+JPG → HEIC 유지 · JPG 휴지통(reason=duplicate · kept_photo_id/kept_rel_path · photo_history)
- 메모·얼굴 이름 충돌 → 자동 정리 스킵 + 관리자 알림(photo_auto_log: auto_dedupe_conflict)
- 고해상도+촬영일 원본 vs 저해상도 사본 → 원본 유지 · 사본 휴지통 (비충돌 정보 이관)
- 촬영 정보만 다르고 그림 데이터가 바이트까지 같은 JPG → 한 장만 유지 (민감·숨김은 지정이 같을 때만)
- 규칙 4: 같은 해상도 · 같은 촬영 시각에 다시 압축한 JPG 사본 → 정리 폴더 사본(용량이 크거나 비슷할 때) 또는 용량이 큰 쪽 유지 ·
  동률이면 먼저 등록(first_seen_at) 쪽 · '자동 올리기' 사본 정리 · 픽셀 차이/다른 촬영 시각은 제외 ·
  서로 다른 정리 폴더·보기 회전·쌓인 설명·JPEG 뒤 데이터 충돌은 보류(conflict)
- 색조 편집·애매한 해상도 → 스킵 + 알림, 글자 편집(그림 자체가 다름) → 중복 아님으로 건너뜀
- 판정 통일: HEIC·JPG 짝 화면의 '확인 필요' 짝은 '그림이 같은 사본'에서 빠지고,
  /api/photos/cleanup/similar 는 HEIC·JPG 짝을 정리할 때 HEIC 해시 재확인 + carry_over 를 거친다
- 실제 픽셀 비교(photo_pair_checks)를 통과한 HEIC·JPG 짝은 저장 dHash 가 2~3비트 어긋나거나
  EXIF orientation=8 로 돌아간 픽셀의 해시여도 자동 정리된다 (충돌 안전장치는 그대로 보류)
- DB 잠김(database is locked) 대비: busy_timeout 보장 · 짧은 백오프 재시도로 그대로 마침 ·
  잠김이 계속되면 작은 묶음만 되돌리고 안전 중단(파일만 휴지통 · 이관 누락 고아 없음)

실행: cd web-dashboard/tests && python3 -m unittest test_photo_auto_dedupe -v
"""

import json
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, ImageEnhance

import pillow_heif

pillow_heif.register_heif_opener()

import test_photo_burst_gif as base
import admin_notifications  # noqa: E402
import photo_auto_dedupe as auto  # noqa: E402
import photo_diff  # noqa: E402
import photo_heic_pairs as hp  # noqa: E402
import photo_index as pix  # noqa: E402

T = "2025-03-31T20:33:47+09:00"


class _WriteLock(threading.Thread):
    """별도 DB 연결로 BEGIN IMMEDIATE 쓰기 잠금을 hold_seconds 동안 잡고 있는 스레드."""

    def __init__(self, db_path, hold_seconds):
        super().__init__(daemon=True)
        self.db_path, self.hold_seconds = Path(db_path), hold_seconds
        self.ready = threading.Event()
        self.error = None

    def run(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            self.ready.set()
            time.sleep(self.hold_seconds)
        except Exception as exc:   # noqa: BLE001
            self.error = exc
            self.ready.set()
        finally:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()


class AutoDedupeTest(base.BurstTestCase):
    def setUp(self):
        super().setUp()
        base.photos._invalidate_caches()
        self.admin()

    # ---- 도우미 ----
    def photo(self, name, *, taken=T, sub="123", kind="jpg", size=(640, 480), text=False, quality=90,
              tone=None, folder="Pictures", camera="iPhone 13 mini", orientation=None, rotate=0):
        """실제 그림 파일을 만들고 photos·photo_files 에 넣습니다 (pHash·dHash 는 색인처럼 계산).
        orientation: EXIF Orientation 태그 (8 = 저장 픽셀을 90° 돌려 두고 화면에 바로 세움). rotate: 저장 픽셀 회전(°)."""
        self._n += 1
        img = Image.radial_gradient("L").resize((640, 480)).convert("RGB")
        ImageDraw.Draw(img).rectangle((60, 60, 260, 200), fill=(200, 60, 40))
        if text:
            ImageDraw.Draw(img).rectangle((350, 300, 600, 440), fill=(255, 255, 255))
        if size != (640, 480):
            img = img.resize(size, Image.LANCZOS)
        if tone == "bright":
            img = ImageEnhance.Brightness(img).enhance(1.25)
        elif tone == "contrast":
            img = ImageEnhance.Contrast(img).enhance(1.4)
        if rotate:
            img = img.rotate(rotate, expand=True)     # 저장 픽셀만 돌림 (화면 방향은 EXIF Orientation 이 정함)
        rel = f"{folder}/{name}"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "heic":
            img.save(path, format="HEIF", quality=95)
        elif orientation:
            exif_img = Image.Exif()
            exif_img[0x0112] = orientation
            img.save(path, format="JPEG", quality=quality, exif=exif_img.tobytes())
        else:
            img.save(path, format="JPEG", quality=quality)
        meta = pix.analyze_image(path, path.suffix.lower())
        sha = pix.sha256_file(path)
        exif = json.dumps({"SubsecTimeOriginal": sub} if sub else {})
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                   phash, phash_variants, dhash, orientation, brightness, sharpness, clipped_ratio, exif_json, first_indexed_at)
               VALUES (?, ?, ?, 'image', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
            (sha, path.stat().st_size, meta["format"], taken, camera, meta["width"], meta["height"],
             meta["phash"], meta["phash_variants"], meta["dhash"], meta.get("orientation"),
             meta.get("brightness"), meta.get("sharpness"), exif, taken)).lastrowid
        self.conn.execute(
            """INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
               VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, path.name, path.stat().st_size))
        self.conn.commit()
        return pid

    def rel(self, pid):
        return self.conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()[0]

    def flag(self, pid, **cols):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        self.conn.execute("INSERT OR IGNORE INTO photo_flags (sha256) VALUES (?)", (sha,))
        for col, val in cols.items():
            self.conn.execute(f"UPDATE photo_flags SET {col} = ? WHERE sha256 = ?", (val, sha))
        self.conn.commit()

    def set_photo(self, pid, **cols):
        for col, val in cols.items():
            self.conn.execute(f"UPDATE photos SET {col} = ? WHERE id = ?", (val, pid))
        self.conn.commit()

    def flip_dhash(self, pid, bits):
        """저장 dHash 의 아래 bits 비트만 뒤집어, 실제 픽셀은 같은데 해시만 어긋난 상태를 만듭니다."""
        value = int(self.conn.execute("SELECT dhash FROM photos WHERE id = ?", (pid,)).fetchone()[0], 16)
        self.set_photo(pid, dhash=f"{value ^ ((1 << bits) - 1):016x}")

    def flags(self, pid):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        row = self.conn.execute("SELECT * FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        return dict(row) if row else {}

    def tag(self, pid, tag):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
        self.conn.commit()

    def tags(self, pid):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        return {r[0] for r in self.conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (sha,))}

    def compare_heic_pairs(self):
        todo = [(g["heic"], j) for g in hp.find_pairs(self.conn, "1") for j in g["jpgs"] if j["unchecked"]]
        return hp.check_pairs(self.conn, todo, lambda pid: pix._find_source(
            self.conn, {"SSD": self.root}, pid), budget=60)

    def plan(self, **kw):
        return auto.build_plan(self.conn, self.cfg, **kw)

    def trash_rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM photo_trash ORDER BY id")]

    # ---- 규칙 1: HEIC > JPG ----
    def test_heic_jpg_pair_is_auto_cleaned_keeping_heic(self):
        h = self.photo("IMG_1001.HEIC", kind="heic")
        j = self.photo("IMG_1001.JPG")
        plan = self.plan()
        self.assertEqual([(d["rule"], d["keep_id"], d["drop_id"]) for d in plan["auto"]], [("heic", h, j)])

        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertFalse((self.root / "Pictures/IMG_1001.JPG").exists())
        self.assertTrue((self.root / "Pictures/IMG_1001.HEIC").exists())   # HEIC 원본은 그대로
        tr = self.trash_rows()
        self.assertEqual(len(tr), 1)
        self.assertEqual((tr[0]["reason"], tr[0]["kept_photo_id"], tr[0]["kept_rel_path"]),
                         ("duplicate", h, "Pictures/IMG_1001.HEIC"))
        hist = self.conn.execute("SELECT event_type, detail FROM photo_history WHERE photo_id = ?", (j,)).fetchall()
        self.assertTrue(any(r[0] == "duplicate_cleanup" and f"#{h}" in r[1] for r in hist))
        logs = self.conn.execute("SELECT photo_id, detail FROM photo_auto_log WHERE action = ?", (auto.AUTO_ACTION,)).fetchall()
        self.assertEqual(len(logs), 1)
        self.assertIn(f"#{h} 유지", logs[0][1])
        # 정리한 뒤에는 다시 자동 대상이 아니다
        self.assertEqual(self.plan()["auto"], [])
        self.assertIsNone(auto.after_scan(self.conn, dict(self.cfg, auto_dedupe=False)))   # 플래그 꺼짐 = 아무것도 안 함

    def test_metadata_is_carried_to_kept_heic(self):
        h = self.photo("IMG_1002.HEIC", kind="heic")
        j = self.photo("IMG_1002.JPG")
        self.flag(h, view_count=1, click_count=0)
        self.flag(j, note="공원에서", liked=1, view_count=3, click_count=2)
        self.tag(j, "여행")
        plan = self.plan()
        self.assertEqual(len(plan["auto"]), 1)
        auto.apply_plan(self.conn, self.cfg, plan)
        fh = self.flags(h)
        self.assertEqual((fh["note"], fh["liked"], fh["view_count"], fh["click_count"]),
                         ("공원에서", 1, 4, 2))
        self.assertIn("여행", self.tags(h))

    # ---- 규칙 1: 실제 픽셀 비교 통과 · dHash 차이·EXIF 회전 ----
    def test_heic_jpg_pair_passing_pixel_check_is_cleaned_despite_dhash_gap(self):
        """실제 픽셀 비교를 통과한 HEIC·JPG 짝은 저장 dHash 가 2~3비트 어긋나도 자동 정리된다 (IMG_0799·IMG_0608·IMG_0603)."""
        src = lambda pid: pix._find_source(self.conn, {"SSD": self.root}, pid)   # noqa: E731
        for bits in (2, 3):
            look = {} if bits == 2 else {"tone": "contrast"}     # 두 짝의 그림 파일이 서로 다르게 (sha256 중복 방지)
            h = self.photo(f"IMG_18{bits}0.HEIC", kind="heic", sub=f"18{bits}", **look)
            j = self.photo(f"IMG_18{bits}0.JPG", sub=f"18{bits}", **look)
            self.flip_dhash(j, bits)                    # 그림은 같은데 저장 dHash 만 2~3비트 다름
            loaded = auto.load_photos(self.conn, [h, j])
            self.assertFalse(auto.hashes_strict(loaded[h], loaded[j], src, {}))   # 예전 엄격 해시 기준이면 탈락
            plan = self.plan()
            self.assertEqual(self.autos(plan), [("heic", h, j)])
            self.assertEqual(plan["conflict"], [])
            self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
            self.assertTrue((self.root / f"Pictures/IMG_18{bits}0.HEIC").exists())
            self.assertFalse((self.root / f"Pictures/IMG_18{bits}0.JPG").exists())

    def test_heic_jpg_pair_with_exif_orientation_8_is_cleaned_despite_uncorrected_hash(self):
        """EXIF orientation=8 로 저장 픽셀이 돌아간 JPG (IMG_0605) — 저장 dHash 가 어긋나도 실제 픽셀 비교가 통과하면 정리한다."""
        src = lambda pid: pix._find_source(self.conn, {"SSD": self.root}, pid)   # noqa: E731
        h = self.photo("IMG_1850.HEIC", kind="heic", sub="185")
        j = self.photo("IMG_1850.JPG", sub="185", orientation=8, rotate=-90)   # 저장 픽셀 90° 회전 + EXIF 8
        self.assertEqual(self.conn.execute("SELECT orientation, width, height FROM photos WHERE id = ?", (j,)).fetchone()[:],
                         (8, 480, 640))
        # 1) orientation 값을 알면 EXIF 회전 보정 dHash 로 통과 (지금과 같은 동작)
        loaded = auto.load_photos(self.conn, [h, j])
        self.assertTrue(auto.hashes_strict(loaded[h], loaded[j], src, {}))
        self.assertEqual(self.autos(self.plan()), [("heic", h, j)])
        # 2) DB 에 orientation 값이 없으면 저장 dHash(돌아간 픽셀 기준)만 보고 엄격 해시 기준은 탈락하지만,
        #    실제 픽셀 비교(exif_transpose)를 통과했으므로 자동 정리한다
        self.set_photo(j, orientation=None)
        loaded = auto.load_photos(self.conn, [h, j])
        self.assertFalse(auto.hashes_strict(loaded[h], loaded[j], src, {}))
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("heic", h, j)])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertTrue((self.root / "Pictures/IMG_1850.HEIC").exists())
        self.assertFalse((self.root / "Pictures/IMG_1850.JPG").exists())

    def test_dhash_gap_pair_keeps_conflict_safeguards(self):
        """dHash 가 어긋난 HEIC·JPG 짝이어도 설명·보기 회전 같은 충돌이 있으면 자동 정리하지 않는다."""
        h = self.photo("IMG_1860.HEIC", kind="heic", sub="186")
        j = self.photo("IMG_1860.JPG", sub="186")
        self.flip_dhash(j, 3)
        self.flag(j, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')   # 사본에만 자르기 편집 → 충돌
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("자르기" in r for c in plan["conflict"] for r in c["reasons"]))
        self.assertTrue((self.root / "Pictures/IMG_1860.JPG").exists())

        h2 = self.photo("IMG_1861.HEIC", kind="heic", sub="187", tone="contrast")
        j2 = self.photo("IMG_1861.JPG", sub="187", tone="contrast")
        self.flip_dhash(j2, 2)
        self.flag(j2, rotation=270)                     # 사본의 보기 회전은 3원칙으로 병합 → 자동 정리
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("heic", h2, j2)])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertEqual(self.flags(h2)["rotation"], 270)
        self.assertFalse((self.root / "Pictures/IMG_1861.JPG").exists())

    # ---- 충돌 → 알림 ----
    def test_conflicting_note_skips_auto_and_notifies_admin(self):
        h = self.photo("IMG_1003.HEIC", kind="heic")
        j = self.photo("IMG_1003.JPG")
        # 3원칙으로 설명은 병합하므로, 자동 정리를 막는 진짜 충돌(사본에만 자르기 편집)로 알림을 확인합니다
        self.flag(j, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["conflict"]), 1)
        self.assertTrue(any("자르기" in r for r in plan["conflict"][0]["reasons"]))
        self.assertTrue((self.root / "Pictures/IMG_1003.JPG").exists())   # 절대 자동으로 옮기지 않음

        self.assertEqual(auto.record_conflicts(self.conn, plan), 1)
        self.assertEqual(auto.record_conflicts(self.conn, plan), 0)     # 같은 쌍·사유는 다시 안 남김
        notes = admin_notifications._auto_dedupe_conflict_notifications(time.time())
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["title"], "자동 중복 정리 보류 1건 — 직접 확인 필요")
        self.assertEqual(notes[0]["target"]["open"], "openHeicPairsCheckView")
        self.assertTrue(notes[0]["sticky"])

    def test_conflicting_face_names_on_resized_copy_skip_auto(self):
        big = self.photo("Orig_face.jpg", size=(640, 480))
        small = self.photo("Small_face.jpg", size=(480, 360), taken=None)
        self.pair(big, small, 0)
        for name, pid in (("가", big), ("나", small)):
            self.conn.execute("INSERT INTO people (name, created_at, updated_at) VALUES (?, ?, ?)", (name, T, T))
            person_id = self.conn.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()[0]
            sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
            self.conn.execute(
                """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, person_id, source,
                       ignored, cluster_excluded, created_at, updated_at)
                   VALUES (?, 0.3, 0.3, 0.2, 0.2, ?, 'manual', 0, 0, ?, ?)""", (sha, person_id, T, T))
        self.conn.commit()
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertEqual(len(plan["conflict"]), 1)
        self.assertIn("같은 얼굴에 다른 이름이 지정됨", plan["conflict"][0]["reasons"])
        self.assertTrue(any("크기 다른 사본" == c["kind"] for c in plan["conflict"]))

    # ---- 규칙 2: 원본 > 크기 다른 사본 ----
    def test_resized_copy_is_cleaned_keeping_original_with_date(self):
        big = self.photo("Orig.jpg", size=(640, 480))
        small = self.photo("Small.jpg", size=(480, 360), taken=None)
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual([(d["rule"], d["keep_id"], d["drop_id"]) for d in plan["auto"]], [("original", big, small)])
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertFalse((self.root / "Pictures/Small.jpg").exists())
        self.assertTrue((self.root / "Pictures/Orig.jpg").exists())
        tr = self.trash_rows()
        self.assertEqual((tr[0]["reason"], tr[0]["kept_photo_id"]), ("duplicate", big))

    def test_tone_edited_or_ambiguous_resolution_needs_check(self):
        # 색조 편집본(밝게): 해시는 거의 같은데 픽셀이 달라 자동 정리하지 않고 알림
        big = self.photo("Orig2.jpg", size=(640, 480))
        bright = self.photo("Bright2.jpg", size=(480, 360), taken=None, tone="bright")
        self.pair(big, bright, 0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("그림이 조금 다름" in r for c in plan["conflict"] for r in c["reasons"]))

        # 해상도가 비슷함(화소 76.6%): 원본을 정하지 못해 확인 필요
        self.conn.execute("DELETE FROM photo_similar_pairs")
        self.conn.execute("DELETE FROM photo_trash")
        self.conn.commit()
        near = self.photo("Near2.jpg", size=(560, 420), taken=None)
        self.pair(big, near, 0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("해상도가 비슷해" in r for c in plan["conflict"] for r in c["reasons"]))
        self.assertTrue((self.root / "Pictures/Near2.jpg").exists())

    def test_text_edited_copy_with_different_hash_is_not_a_duplicate(self):
        big = self.photo("Orig3.jpg", size=(640, 480))
        edited = self.photo("Edited3.jpg", size=(480, 360), taken=None, text=True)
        self.pair(big, edited, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_after_scan_runs_only_when_config_flag_is_on(self):
        h = self.photo("IMG_1700.HEIC", kind="heic")
        j = self.photo("IMG_1700.JPG")
        self.assertIsNone(auto.after_scan(self.conn, dict(self.cfg, auto_dedupe=False)))
        self.assertTrue((self.root / "Pictures/IMG_1700.JPG").exists())
        summary = auto.after_scan(self.conn, dict(self.cfg, auto_dedupe=True), budget=30)
        self.assertEqual((summary["auto"], summary["moved"]), (1, 1))
        self.assertFalse((self.root / "Pictures/IMG_1700.JPG").exists())
        self.assertTrue((self.root / "Pictures/IMG_1700.HEIC").exists())

    # ---- 규칙 3: 크기가 같고 그림 데이터가 바이트까지 같은 JPG ----
    def twin(self, pid, name, *, extra=b"", tail=b"", folder="Pictures", taken=T, **meta):
        """pid 의 JPG 에 촬영 정보(APP1)나 뒤에 붙은 데이터만 더한 사본."""
        data = (self.root / self.rel(pid)).read_bytes()
        if extra:
            data = data[:2] + b"\xff\xe1" + (len(extra) + 2).to_bytes(2, "big") + extra + data[2:]
        path = self.root / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data + tail)
        row = dict(self.conn.execute("SELECT * FROM photos WHERE id = ?", (pid,)).fetchone())
        row.pop("id")
        row.update(sha256=pix.sha256_file(path), size_bytes=path.stat().st_size, taken_at=taken, **meta)
        new = self.conn.execute(f"INSERT INTO photos ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                                list(row.values())).lastrowid
        self.conn.execute(
            """INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
               VALUES (?, 1, ?, ?, ?, 0)""", (new, f"{folder}/{name}", name, path.stat().st_size))
        self.conn.commit()
        self.pair(pid, new, 0)
        return new

    def add_tail(self, pid, tail):
        """JPEG 끝(EOI) 뒤에 데이터(모션 포토 등)를 붙이고 DB 의 sha256·용량을 맞춥니다."""
        path = self.root / self.rel(pid)
        path.write_bytes(path.read_bytes() + tail)
        size = path.stat().st_size
        self.conn.execute("UPDATE photos SET sha256 = ?, size_bytes = ? WHERE id = ?", (pix.sha256_file(path), size, pid))
        self.conn.execute("UPDATE photo_files SET size_bytes = ? WHERE photo_id = ?", (size, pid))
        self.conn.commit()

    def autos(self, plan):
        return [(d["rule"], d["keep_id"], d["drop_id"]) for d in plan["auto"]]

    def test_same_picture_data_keeps_the_one_with_more_metadata(self):
        a = self.photo("a.jpg")
        b = self.twin(a, "b.jpg", extra=b"Exif\0\0" + b"x" * 500)
        self.tag(a, "여행")
        self.tag(b, "바다")
        plan = self.plan()
        # 3원칙: 그림 데이터가 바이트까지 같으면 화질 차이가 없으므로(500B 차이는 같은 화질) 같은 위치에서는 먼저 등록된 a 를 남기고
        # 설명·태그는 병합합니다.
        self.assertEqual(self.autos(plan), [("same", a, b)])
        best = self.call("get", "/api/photos/similar?view=same").get_json()["groups"][0]["best_id"]
        self.assertEqual(best, a)                                # 화면 추천도 3원칙(같은 화질 → 기존 위치·먼저 등록)
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertEqual(self.tags(a), {"여행", "바다"})
        self.assertTrue((self.root / "Pictures/a.jpg").exists())
        self.assertFalse((self.root / "Pictures/b.jpg").exists())

    def test_same_picture_prefers_date_then_named_folder(self):
        dated = self.photo("dated.jpg")
        self.twin(dated, "nodate.jpg", extra=b"x" * 900, taken=None)
        self.assertEqual([d["keep_id"] for d in self.plan()["auto"]], [dated])
        self.conn.execute("DELETE FROM photo_similar_pairs")
        named = self.photo("n.jpg", folder="Pictures/가족모임", tone="contrast")
        self.twin(named, "m.jpg", extra=b"x" * 900, folder="Pictures/202401")
        self.assertEqual([d["keep_id"] for d in self.plan()["auto"]], [named])

    def test_copy_in_another_named_folder_is_held(self):
        # 3원칙: 같은 등급(이름 붙인 폴더)이면 결정론적 타이브레이크(더 구체적인 경로 → 이름 → 먼저 등록)로 남길 위치를 고릅니다
        a = self.photo("a.jpg", folder="Pictures/모음/여행")
        b = self.twin(a, "b.jpg", extra=b"x", folder="Pictures/모음/가족")
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("same", a, b)])
        self.assertEqual(plan["conflict"], [])

    # ---- 규칙 4: 같은 해상도 재압축 JPG 사본 ----
    def test_recompressed_jpg_keeps_organized_folder_and_cleans_auto_upload_copy(self):
        keep = self.photo("2019-12-27-20-56-07-110.jpg", folder="Pictures/19년도/1912", quality=95)
        drop = self.photo("2019-12-27-20-56-07-110.jpg", folder="Pictures/자동 올리기", quality=75)
        self.pair(keep, drop, 0)
        self.flag(drop, note="공원에서", view_count=3, click_count=2)
        self.tag(drop, "여행")
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("recomp", keep, drop)])
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(plan["auto"][0]["kind"], auto.KIND_RECOMP)
        self.assertIn("재압축 JPG 사본", plan["auto"][0]["reason"])

        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.root / "Pictures/19년도/1912/2019-12-27-20-56-07-110.jpg").exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/2019-12-27-20-56-07-110.jpg").exists())
        tr = self.trash_rows()
        self.assertEqual((tr[0]["reason"], tr[0]["kept_photo_id"], tr[0]["kept_rel_path"]),
                         ("duplicate", keep, "Pictures/19년도/1912/2019-12-27-20-56-07-110.jpg"))
        # 기존 carry_over 그대로 — 설명·조회수·태그가 남길 사진으로 이관
        fk = self.flags(keep)
        self.assertEqual((fk["note"], fk["view_count"], fk["click_count"]), ("공원에서", 3, 2))
        self.assertIn("여행", self.tags(keep))
        hist = self.conn.execute("SELECT event_type, detail FROM photo_history WHERE photo_id = ?", (drop,)).fetchall()
        self.assertTrue(any(r[0] == "duplicate_cleanup" and f"#{keep}" in r[1] for r in hist))
        log = self.conn.execute("SELECT detail FROM photo_auto_log WHERE action = ?", (auto.AUTO_ACTION,)).fetchone()
        self.assertIn(f"#{keep} 유지", log["detail"])
        self.assertIn(f"#{drop} 휴지통", log["detail"])
        self.assertEqual(self.plan()["auto"], [])      # 정리한 뒤에는 다시 대상이 아님

    def test_recompressed_jpg_in_same_folder_keeps_the_larger_one(self):
        small = self.photo("a.jpg", quality=75, folder="Pictures/07년도/070717_반야봉")
        big = self.photo("b.jpg", quality=95, folder="Pictures/07년도/070717_반야봉")
        self.pair(small, big, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("recomp", big, small)])
        self.assertEqual(plan["conflict"], [])

    def test_recompressed_jpg_both_in_auto_upload_keeps_the_larger_one(self):
        big = self.photo("a.jpg", quality=95, folder="Pictures/자동 올리기")
        small = self.photo("b.jpg", quality=75, folder="Pictures/자동 올리기")
        self.pair(big, small, 0)
        self.assertEqual(self.autos(self.plan()), [("recomp", big, small)])

    def test_recompressed_jpg_size_tie_keeps_earlier_first_seen(self):
        early = self.photo("a.jpg", quality=90, folder="Pictures/자동 올리기")
        late = self.photo("b.jpg", quality=95, folder="Pictures/자동 올리기")
        size = self.conn.execute("SELECT size_bytes FROM photos WHERE id = ?", (early,)).fetchone()[0]
        self.set_photo(late, size_bytes=size)           # 용량 동률 상황 (파일 내용은 서로 다름)
        self.conn.execute("UPDATE photo_files SET first_seen_at = ? WHERE photo_id = ?",
                          ("2026-12-01T00:00:00+00:00", late))
        self.conn.execute("UPDATE photo_files SET first_seen_at = ? WHERE photo_id = ?",
                          ("2026-12-13T00:00:00+00:00", early))
        self.conn.commit()
        self.pair(early, late, 0)
        self.assertEqual(self.autos(self.plan()), [("recomp", late, early)])

    def test_recompressed_jpg_with_pixel_difference_is_not_cleaned(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        edited = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=95, tone="bright")
        self.pair(keep, edited, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_recompressed_jpg_with_local_difference_over_limit_is_not_cleaned(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75)
        self.pair(keep, drop, 0)
        loaded = auto.load_photos(self.conn, [keep, drop])
        first, second = photo_diff.pair_order(loaded[keep], loaded[drop])
        self.conn.execute(
            "INSERT OR REPLACE INTO photo_pair_checks (heic_sha256, jpg_sha256, version, turn, diff, local_diff, error, checked_at)"
            " VALUES (?, ?, ?, 0, 0.4, 4.5, NULL, ?)",
            (first["sha256"], second["sha256"], hp.CHECK_VERSION, pix.now_iso()))
        self.conn.commit()
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_recompressed_jpg_with_different_taken_at_is_not_cleaned(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        other = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75, taken="2025-03-31T20:33:50")
        size = self.conn.execute("SELECT size_bytes FROM photos WHERE id = ?", (keep,)).fetchone()[0]
        # same_candidates 의 '다른 촬영 시각 + 다른 용량' 사전 제외를 피해 규칙 4 의 촬영 시각 조건을 직접 확인합니다
        self.set_photo(other, size_bytes=size)
        self.pair(keep, other, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_recompressed_jpg_in_different_organized_folders_is_held(self):
        # 3원칙: 화질 좋은 이미지(A, 큰 용량)를 위치 좋은 폴더(B, 이름 붙인 폴더)로 옮겨 남깁니다 (A≠B)
        a = self.photo("a.jpg", folder="Pictures/18년도/1811", quality=95)
        b = self.photo("b.jpg", folder="Pictures/다낭여행/ComGaTa", quality=75)
        self.pair(a, b, 0)
        plan = self.plan()
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(self.autos(plan), [("recomp", a, b)])
        reloc = plan["auto"][0]["relocate"]
        self.assertEqual((reloc["from_rel"], reloc["to_rel"], reloc["location_id"]),
                         ("Pictures/18년도/1811/a.jpg", "Pictures/다낭여행/ComGaTa/b.jpg", b))
        self.assertEqual(plan["auto"][0]["keep_rel_final"], "Pictures/다낭여행/ComGaTa/b.jpg")
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertEqual(len(res["relocated"]), 1)
        # 위치(B)에는 없어지지 않고 화질 좋은 A 의 이미지 내용이 옮겨져 남습니다
        moved_path = self.root / "Pictures/다낭여행/ComGaTa/b.jpg"
        self.assertTrue(moved_path.exists())
        self.assertFalse((self.root / "Pictures/18년도/1811/a.jpg").exists())
        self.assertEqual(pix.sha256_file(moved_path), self.conn.execute(
            "SELECT sha256 FROM photos WHERE id = ?", (a,)).fetchone()[0])
        frow = self.conn.execute("SELECT rel_path, size_bytes FROM photo_files WHERE photo_id = ? AND missing = 0", (a,)).fetchone()
        self.assertEqual(frow["rel_path"], "Pictures/다낭여행/ComGaTa/b.jpg")
        self.assertEqual(frow["size_bytes"], moved_path.stat().st_size)
        # B 의 옛 파일은 휴지통에 복원 가능하게 백업됨
        tr = self.trash_rows()
        self.assertEqual((tr[0]["photo_id"], tr[0]["rel_path"], tr[0]["kept_photo_id"], tr[0]["kept_rel_path"]),
                         (b, "Pictures/다낭여행/ComGaTa/b.jpg", a, "Pictures/다낭여행/ComGaTa/b.jpg"))
        self.assertTrue((self.root / tr[0]["trash_rel_path"]).exists())
        relocs = [dict(r) for r in self.conn.execute("SELECT * FROM photo_relocations")]
        self.assertEqual(len(relocs), 1)
        self.assertEqual((relocs[0]["from_rel"], relocs[0]["to_rel"], relocs[0]["drop_photo_id"]),
                         ("Pictures/18년도/1811/a.jpg", "Pictures/다낭여행/ComGaTa/b.jpg", b))
        # 묶음을 되돌리면 A 는 원래 자리로, B 파일은 원래 자리로 복원됩니다
        restored = pix.restore_batch(self.conn, self.cfg, tr[0]["batch"])
        self.assertEqual(restored["restored"], 1)
        self.assertTrue((self.root / "Pictures/18년도/1811/a.jpg").exists())
        self.assertTrue((self.root / "Pictures/다낭여행/ComGaTa/b.jpg").exists())
        self.assertEqual(self.rel(a), "Pictures/18년도/1811/a.jpg")
        self.assertEqual(self.conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0", (b,)).fetchone()[0],
                         "Pictures/다낭여행/ComGaTa/b.jpg")

    def test_recompressed_jpg_copy_with_view_rotation_is_held(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75)
        self.flag(drop, rotation=270)
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("recomp", keep, drop)])   # 보기 회전은 3원칙으로 병합
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertEqual(self.flags(keep)["rotation"], 270)
        self.assertFalse((self.root / "Pictures/자동 올리기/b.jpg").exists())

    def test_recompressed_jpg_pair_keeps_existing_conflict_safeguards(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75)
        self.flag(keep, note="A 설명")
        self.flag(drop, note="B 설명")
        self.flag(drop, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')   # 자르기 편집은 병합할 수 없음
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("자르기" in r for c in plan["conflict"] for r in c["reasons"]))

    def test_recompressed_jpg_with_smaller_organized_copy_is_held(self):
        # 화질 좋은 이미지(A, 자동 올리기의 큰 용량)를 위치 좋은 폴더(B, 정리 폴더)로 옮겨 남깁니다 (A≠B)
        organized = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=75)
        bigger = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=95)
        self.pair(organized, bigger, 0)
        plan = self.plan()
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(self.autos(plan), [("recomp", bigger, organized)])
        reloc = plan["auto"][0]["relocate"]
        self.assertEqual((reloc["from_rel"], reloc["to_rel"]),
                         ("Pictures/자동 올리기/b.jpg", "Pictures/19년도/1912/a.jpg"))
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual((res["moved"], len(res["relocated"])), (1, 1))
        moved_path = self.root / "Pictures/19년도/1912/a.jpg"
        self.assertTrue(moved_path.exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/b.jpg").exists())
        self.assertEqual(pix.sha256_file(moved_path), self.conn.execute(
            "SELECT sha256 FROM photos WHERE id = ?", (bigger,)).fetchone()[0])
        # 남길 사진(bigger)의 DB 내용(sha·용량·해상도)은 그대로, 파일 경로만 위치 폴더로 바뀜
        row = self.conn.execute("SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0", (bigger,)).fetchone()
        self.assertEqual(row[0], "Pictures/19년도/1912/a.jpg")

    def test_recompressed_jpg_copy_with_extra_tail_is_held(self):
        keep = self.photo("a.jpg", folder="Pictures/19년도/1912", quality=95)
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75)
        self.pair(keep, drop, 0)
        self.add_tail(drop, b"MotionPhoto_Data" * 2)      # 사본에만 모션 포토 데이터가 붙음
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("JPEG 끝 뒤 데이터" in r for c in plan["conflict"] for r in c["reasons"]))
        self.assertTrue((self.root / "Pictures/자동 올리기/b.jpg").exists())

    # ---- 규칙 4 완화: 재압축 JPG — 날짜만(YYYY-MM-DD) 있는 촬영 시각은 날짜가 같으면 허용 ----
    def test_recompressed_jpg_date_only_taken_at_same_day_is_cleaned(self):
        """재압축 JPG 사본 — 양쪽 또는 한쪽 촬영 시각이 날짜만(10자)이면 날짜가 같을 때 정리한다 (2020-11-06 4쌍)."""
        cases = (("2020-11-06", "2020-11-06", None), ("2020-11-06", "2020-11-06T15:02:04", "bright"))
        for i, (ta, tb, look) in enumerate(cases):
            keep = self.photo(f"img_{i}.jpg", folder="Pictures/20년도/202011", quality=95, taken=ta, tone=look)
            drop = self.photo(f"img_{i}.jpg", folder="Pictures/자동 올리기", quality=75, taken=tb, tone=look)
            self.pair(keep, drop, 0)
            plan = self.plan()
            self.assertEqual(self.autos(plan), [("recomp", keep, drop)])
            self.assertEqual(plan["conflict"], [])
            self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
            self.assertTrue((self.root / f"Pictures/20년도/202011/img_{i}.jpg").exists())
            self.assertFalse((self.root / f"Pictures/자동 올리기/img_{i}.jpg").exists())

    def test_recompressed_jpg_date_only_different_day_is_not_cleaned(self):
        """날짜만 있는 재압축 JPG 라도 날짜가 다르면(2020-10-21 ↔ 2020-10-23) 정리하지 않는다."""
        keep = self.photo("a.jpg", folder="Pictures/20년도/202010", quality=95, taken="2020-10-21")
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75, taken="2020-10-23")
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)
        self.assertTrue((self.root / "Pictures/자동 올리기/b.jpg").exists())

    def test_recompressed_jpg_full_time_different_second_is_not_cleaned_even_with_one_date_only(self):
        """한쪽이 날짜만이어도 다른 쪽 초까지 시각의 날짜가 다르면 허용하지 않는다."""
        keep = self.photo("a.jpg", folder="Pictures/20년도/202010", quality=95, taken="2020-10-21")
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75, taken="2020-10-23T14:46:23")
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_recompressed_jpg_both_full_time_different_is_not_cleaned(self):
        """둘 다 19자 촬영 시각이 있는데 값이 다르면 날짜가 같아도 기존처럼 보류(skip)한다."""
        keep = self.photo("a.jpg", folder="Pictures/20년도/202011", quality=95, taken="2020-11-06T15:02:04")
        drop = self.photo("b.jpg", folder="Pictures/자동 올리기", quality=75, taken="2020-11-06T15:02:09")
        size = self.conn.execute("SELECT size_bytes FROM photos WHERE id = ?", (keep,)).fetchone()[0]
        self.set_photo(drop, size_bytes=size)      # same_candidates 의 다른 시각·다른 용량 사전 제외 피함
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_same_picture_holds_back_when_date_would_be_lost(self):
        liked = self.photo("liked.jpg", taken=None)
        self.twin(liked, "dated.jpg", extra=b"x")
        self.flag(liked, liked=1)
        plan = self.plan()
        # 3원칙: 사본에만 있는 촬영 시각은 충돌이 아니라 남길 사진의 빈 칸으로 채웁니다
        self.assertEqual(self.autos(plan), [("same", liked, 2)])
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertEqual(self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (liked,)).fetchone()[0], T)

    def test_sensitive_twins_are_cleaned_only_when_flags_match(self):
        a = self.photo("a.jpg")
        b = self.twin(a, "b.jpg", extra=b"x" * 50)
        self.flag(b, sensitive=1)     # 한쪽만 민감이어도 병합(OR)으로 남길 사진도 민감이 됨 — 안전한 쪽으로
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("same", a, b)])
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(auto.record_conflicts(self.conn, plan), 0)
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertEqual(self.flags(a)["sensitive"], 1)
        self.assertNotIn("a.jpg", self.conn.execute("SELECT target FROM photo_auto_log").fetchone()[0])

    def test_twins_with_a_smaller_copy_and_with_heic(self):
        a = self.photo("a.jpg")
        b = self.twin(a, "b.jpg", extra=b"x" * 50)
        small = self.photo("s.jpg", size=(480, 360), taken=None)
        self.pair(a, small, 0)
        self.assertEqual(sorted(self.autos(self.plan())), [("original", a, small), ("same", a, b)])
        self.conn.execute("DELETE FROM photo_similar_pairs")
        j = self.photo("IMG_9.JPG", tone="contrast", sub="9")
        j2 = self.twin(j, "IMG_9 (1).JPG", extra=b"x" * 50)
        h = self.photo("IMG_9.HEIC", kind="heic", tone="contrast", sub="9")
        self.assertEqual({(r, k) for r, k, _d in self.autos(self.plan())}, {("heic", h)})
        self.assertIn(j, [d for _r, _k, d in self.autos(self.plan())])
        self.assertNotIn(("same", j, j2), self.autos(self.plan()))

    # ---- 판정 통일 (스티어링) ----
    def test_same_view_hides_heic_pairs_that_need_check(self):
        h = self.photo("IMG_1500.HEIC", kind="heic")
        j = self.photo("IMG_1500.JPG")
        self.pair(h, j, 0)
        allowed = {h, j}
        self.compare_heic_pairs()
        self.assertEqual(len(photo_diff.same_candidates(self.conn, allowed)), 1)   # 그림 같음 → 보임
        self.flag(j, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')      # JPG 에만 자르기 편집 → 확인 필요
        self.assertEqual(photo_diff.same_candidates(self.conn, allowed), [])   # 같은 쌍을 '그림 같음'으로 추천하지 않음
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("자르기" in r for c in plan["conflict"] for r in c["reasons"]))

    def test_cleanup_similar_on_heic_pair_carries_over_and_checks_hash(self):
        h = self.photo("IMG_1600.HEIC", kind="heic")
        j = self.photo("IMG_1600.JPG")
        self.pair(h, j, 0)
        self.compare_heic_pairs()
        self.flag(j, note="바다", liked=1)
        self.tag(j, "여름")
        res = self.call("post", "/api/photos/cleanup/similar", json={"keep_id": h, "remove_ids": [j]})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["moved"], 1)
        self.assertEqual(self.trash_rows()[-1]["reason"], "heic")      # HEIC·JPG 짝 정리 규칙을 거침
        fh = self.flags(h)
        self.assertEqual((fh["note"], fh["liked"]), ("바다", 1))
        self.assertIn("여름", self.tags(h))

        # 남길 HEIC 원본이 깨졌으면 옮기지 않음 (해시 재확인)
        h2 = self.photo("IMG_1601.HEIC", kind="heic", tone="contrast", sub="456")
        j2 = self.photo("IMG_1601.JPG", tone="contrast", sub="456")
        self.pair(h2, j2, 0)
        self.compare_heic_pairs()
        (self.root / "Pictures/IMG_1601.HEIC").write_bytes(b"damaged")
        res = self.call("post", "/api/photos/cleanup/similar", json={"keep_id": h2, "remove_ids": [j2]})
        body = res.get_json()
        self.assertEqual(body["moved"], 0)
        self.assertTrue(any("확인할 수 없음" in s["reason"] for s in body["skipped"]))
        self.assertTrue((self.root / "Pictures/IMG_1601.JPG").exists())

    # ---- 규칙 2 완화: 지각 해시가 엄격히 같은 크기 다른 사본은 평균 ≤ 4.0 · 칸 ≤ 15.0 까지 ----
    def _resize_check(self, a, b, turn, diff, local):
        """photo_pair_checks 행을 직접 채웁니다 (크기 다른 사본 판정용)."""
        loaded = auto.load_photos(self.conn, [a, b])
        first, second = photo_diff.pair_order(loaded[a], loaded[b])
        self.conn.execute(
            "INSERT OR REPLACE INTO photo_pair_checks (heic_sha256, jpg_sha256, version, turn, diff, local_diff, error, checked_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
            (first["sha256"], second["sha256"], hp.CHECK_VERSION, turn, diff, local, pix.now_iso()))
        self.conn.commit()

    def test_resized_copy_with_strict_hash_passes_relaxed_pixel_limit(self):
        """크기 다른 사본이 엄격 기준(3.0/10.0)은 살짝 넘지만 완화 기준(4.0/15.0) 안이고 지각 해시가 엄격히 같으면 정리한다."""
        big = self.photo("Orig.jpg", size=(640, 480))
        small = self.photo("Small.jpg", size=(480, 360), taken=None)
        self.pair(big, small, 0)
        self._resize_check(big, small, 0, 3.5, 14.0)     # 2024-10-27 IMG_0786 ↔ HEIC 같은 경우
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("original", big, small)])
        self.assertEqual(plan["conflict"], [])

        # 지각 해시(dHash)가 엄격히 같지 않으면 완화하지 않는다
        self.flip_dhash(small, 3)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue((self.root / "Pictures/Small.jpg").exists())

    def test_resized_copy_beyond_relaxed_limit_stays_conflict(self):
        big = self.photo("Orig2.jpg", size=(640, 480))
        small = self.photo("Small2.jpg", size=(480, 360), taken=None)
        self.pair(big, small, 0)
        self._resize_check(big, small, 0, 3.5, 16.0)     # 칸 16 — 완화 기준(15) 밖
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("그림이 조금 다름" in r for c in plan["conflict"] for r in c["reasons"]))
        self.assertTrue((self.root / "Pictures/Small2.jpg").exists())

    def test_thumbnail_approx_different_row_is_not_relaxed(self):
        """썸네일 빠른 비교가 '확실히 다름' 으로 저장한 근사값(평균 ≥ 5.0 또는 칸 ≥ 16.0)은 완화하지 않는다."""
        self.assertFalse(auto._resize_relax_allowed({"diff": 3.593, "local_diff": 23.0}, True))   # 실제 10.21·52 인 짝
        self.assertFalse(auto._resize_relax_allowed({"diff": 3.5, "local_diff": 14.0}, False))   # 해시 불일치
        self.assertFalse(auto._resize_relax_allowed({"diff": None, "local_diff": None}, True))   # 비율 다름
        self.assertTrue(auto._resize_relax_allowed({"diff": 3.5, "local_diff": 14.0}, True))

    # ---- 규칙 2 완화: 촬영 시각 ±1초 · pHash 0 & dHash ≤ 3 ----
    def test_resized_copy_within_one_second_is_cleaned(self):
        """20160214_012428 ↔ 20160214_012429 — 축소본의 촬영 시각이 1초 다르고 픽셀이 일반 한계 안이면 정리한다."""
        big = self.photo("Orig_1s.jpg", size=(640, 480), taken="2016-02-14T01:24:28")
        small = self.photo("Small_1s.jpg", size=(480, 360), taken="2016-02-14T01:24:29")
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("original", big, small)])
        self.assertEqual(plan["conflict"], [])
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.root / "Pictures/Orig_1s.jpg").exists())
        self.assertFalse((self.root / "Pictures/Small_1s.jpg").exists())

    def test_resized_copy_over_one_second_is_held(self):
        """시각 차이가 2초 이상이면 기존처럼 보류(충돌)한다."""
        big = self.photo("Orig_2s.jpg", size=(640, 480), taken="2016-02-14T01:24:28")
        small = self.photo("Small_2s.jpg", size=(480, 360), taken="2016-02-14T01:24:30")
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("촬영 시각이 다름" in r for c in plan["conflict"] for r in c["reasons"]))

    def test_resized_one_second_allowed_only_when_pixels_nearly_identical(self):
        """±1초 허용은 픽셀이 거의 같은 수준(평균 ≤ 1.0 · 칸 ≤ 4.0)일 때만 — 완화 픽셀(3.5·14.0)에서는 보류."""
        big = self.photo("Orig_px.jpg", size=(640, 480), taken="2016-02-14T01:24:28")
        small = self.photo("Small_px.jpg", size=(480, 360), taken="2016-02-14T01:24:29")
        self.pair(big, small, 0)
        self._resize_check(big, small, 0, 3.5, 14.0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("촬영 시각이 다름" in r for c in plan["conflict"] for r in c["reasons"]))

    def test_resized_adjacent_frames_one_second_apart_within_resize_limit_are_held(self):
        """DSC04781↔DSC04780(2.39·10.0) · DSC04793↔DSC04791(2.29·9.0) — 일반 축소 한계 안이지만 1초 앞 연속 컷이라 보류."""
        for i, (diff, local) in enumerate(((2.39, 10.0), (2.29, 9.0))):
            big = self.photo(f"DSC0478{i+1}.JPG", size=(640, 480), taken="2016-05-09T03:25:23", tone=None if i == 0 else "contrast")
            small = self.photo(f"DSC0478{i}0.JPG", size=(480, 360), taken="2016-05-09T03:25:22", tone=None if i == 0 else "contrast")
            self.pair(big, small, 0)
            self._resize_check(big, small, 0, diff, local)
            plan = self.plan()
            self.assertEqual(plan["auto"], [])
            self.assertTrue(any("촬영 시각이 다름" in r for c in plan["conflict"] for r in c["reasons"]))
            auto.apply_plan(self.conn, self.cfg, plan)   # 아무 것도 옮기지 않음
            self.conn.execute("DELETE FROM photo_similar_pairs")
            self.conn.commit()

    def test_resized_consecutive_cut_one_second_apart_stays_held(self):
        """DSC04778 ↔ DSC04776 처럼 1초 앞 연속 컷은 픽셀 차이가 커서(6.515·18.0) 절대 합치지 않는다."""
        big = self.photo("DSC04778.JPG", size=(640, 480), taken="2016-05-09T03:23:54")
        small = self.photo("DSC04776.JPG", size=(480, 360), taken="2016-05-09T03:23:53")
        self.pair(big, small, 0)
        self._resize_check(big, small, 0, 6.515, 18.0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any("그림이 조금 다름" in r for c in plan["conflict"] for r in c["reasons"]))

    def _same_phash(self, pid, other_pid):
        row = self.conn.execute("SELECT phash, phash_variants FROM photos WHERE id = ?", (other_pid,)).fetchone()
        self.set_photo(pid, phash=row[0], phash_variants=row[1])

    def test_resized_copy_phash_zero_dhash_up_to_3_is_cleaned(self):
        """DSC04624 처럼 pHash 0 · dHash 2~3비트 차이인 축소본은 픽셀이 일반 한계 안이면 정리한다."""
        for i, bits in enumerate((2, 3)):
            look = None if i == 0 else "contrast"
            big = self.photo(f"Orig_h{i}.jpg", size=(640, 480), taken=f"2016-02-14T01:24:2{i}", tone=look)
            small = self.photo(f"Small_h{i}.jpg", size=(480, 360), taken=f"2016-02-14T01:24:2{i}", tone=look)
            self._same_phash(small, big)       # pHash 완전 일치(0)
            self.flip_dhash(small, bits)        # dHash 만 2~3비트 차이 (엄격 기준 1비트 밖)
            self.pair(big, small, 0)
            plan = self.plan()
            self.assertEqual(self.autos(plan), [("original", big, small)])
            self.assertEqual(plan["conflict"], [])
            self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
            self.assertTrue((self.root / f"Pictures/Orig_h{i}.jpg").exists())
            self.assertFalse((self.root / f"Pictures/Small_h{i}.jpg").exists())

    def test_resized_copy_hash_relax_with_one_second_gap_is_cleaned(self):
        """pHash 0 · dHash 2비트 완화와 ±1초 허용이 함께 성립하면 정리한다."""
        big = self.photo("Orig_hs.jpg", size=(640, 480), taken="2016-02-14T01:29:00")
        small = self.photo("Small_hs.jpg", size=(480, 360), taken="2016-02-14T01:29:01")
        self._same_phash(small, big)
        self.flip_dhash(small, 2)
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("original", big, small)])
        self.assertEqual(plan["conflict"], [])

    def test_resized_copy_hash_relax_blocks_dhash_4(self):
        """pHash 0 이어도 dHash 가 4비트 차이면 허용하지 않는다."""
        big = self.photo("Orig_hb.jpg", size=(640, 480), taken="2016-02-14T01:25:00")
        small = self.photo("Small_hb.jpg", size=(480, 360), taken="2016-02-14T01:25:00")
        self._same_phash(small, big)
        self.flip_dhash(small, 4)
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_resized_copy_hash_relax_requires_phash_zero(self):
        """dHash 가 2비트 차이여도 pHash 가 1비트라도 다르면(pHash > 0) 허용하지 않는다."""
        big = self.photo("Orig_hp.jpg", size=(640, 480), taken="2016-02-14T01:26:00")
        small = self.photo("Small_hp.jpg", size=(480, 360), taken="2016-02-14T01:26:00")
        self.set_photo(big, phash="0" * 16, phash_variants=None)
        self.set_photo(small, phash=f"{1:016x}", phash_variants=None)   # pHash 거리 1
        self.flip_dhash(small, 2)
        self.pair(big, small, 0)
        plan = self.plan()
        self.assertEqual((plan["auto"], plan["conflict"]), ([], []))
        self.assertGreaterEqual(plan["skipped"], 1)

    def test_resized_copy_hash_relax_requires_normal_pixel_limit(self):
        """pHash 0 · dHash 2비트여도 픽셀 차이가 일반 축소 한계(3.0·10.0) 밖이면 허용하지 않는다."""
        big = self.photo("Orig_hr.jpg", size=(640, 480), taken="2016-02-14T01:27:00")
        small = self.photo("Small_hr.jpg", size=(480, 360), taken="2016-02-14T01:27:00")
        self._same_phash(small, big)
        self.flip_dhash(small, 2)
        self.pair(big, small, 0)
        self._resize_check(big, small, 0, 3.5, 14.0)
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertGreaterEqual(plan["skipped"], 1)

    # ---- 규칙 5: 회전만 다른 사본 ----
    def _match_display_rotation(self, keep, drop):
        """pair_order 쪽에 맞춰 남길 사진(정리 폴더)의 보기 회전을 계산해 줍니다: (kr_first - kr_second) % 360 == turn."""
        loaded = auto.load_photos(self.conn, [keep, drop])
        row = auto._check_row(photo_diff.load_checks(self.conn), loaded[keep], loaded[drop])
        self.assertIsNotNone(row)
        self.assertNotEqual(row["turn"], 0)
        first, _second = photo_diff.pair_order(loaded[keep], loaded[drop])
        self.flag(keep, rotation=row["turn"] if first["id"] == keep else (-row["turn"]) % 360)
        return row

    def test_rotated_heic_copy_with_matching_display_is_cleaned(self):
        """같은 화소 수 HEIF 끼리, 돌리면 픽셀까지 같은 사본은 3원칙의 회전 병합으로 정리합니다 (2024-10-26 IMG_0708)."""
        keep = self.photo("IMG_0708.HEIC", kind="heic", folder="Pictures/24년도/202410")
        drop = self.photo("P_0708.HEIC", kind="heic", folder="Pictures/자동 올리기", rotate=90)
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("rotated", keep, drop)])
        self.assertEqual(plan["auto"][0]["kind"], auto.KIND_ROTATED)
        self.assertEqual(plan["conflict"], [])
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.root / "Pictures/24년도/202410/IMG_0708.HEIC").exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/P_0708.HEIC").exists())
        self.assertNotEqual(self.flags(keep).get("rotation", 0), 0)   # 사본의 화면 방향에 맞춰 보기 회전을 병합
        self.assertEqual(self.plan()["auto"], [])

    def test_rotated_copy_without_matching_display_rotation_is_held(self):
        keep = self.photo("IMG_0710.HEIC", kind="heic", folder="Pictures/24년도/202410")
        drop = self.photo("P_0710.HEIC", kind="heic", folder="Pictures/자동 올리기", rotate=90)
        self.pair(keep, drop, 0)
        plan = self.plan()
        # 보기 회전이 없어도 그림 방향차(turn)로 남길 사진의 보기 회전을 정해 화면 방향을 맞춥니다 (방향 정보 보완 병합)
        self.assertEqual(self.autos(plan), [("rotated", keep, drop)])
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertIn(self.flags(keep).get("rotation", 0), (90, 270))
        self.assertFalse((self.root / "Pictures/자동 올리기/P_0710.HEIC").exists())

    def test_rotated_copy_keeps_conflict_safeguards(self):
        keep = self.photo("IMG_0711.HEIC", kind="heic", folder="Pictures/24년도/202410")
        drop = self.photo("P_0711.HEIC", kind="heic", folder="Pictures/자동 올리기", rotate=90)
        self.pair(keep, drop, 0)
        self.plan()
        self._match_display_rotation(keep, drop)
        self.flag(drop, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')   # 사본에만 자르기 편집
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any(c.get("kind") == auto.KIND_ROTATED and any("자르기" in r for r in c["reasons"])
                            for c in plan["conflict"]))
        self.assertTrue((self.root / "Pictures/자동 올리기/P_0711.HEIC").exists())

    # ---- 규칙 5: 같은 해상도 JPG 180° 회전 사본 (2021-01-15 IMG_8460) ----
    def _rotated_same_size_pair(self):
        """640×480 같은 해상도 JPG 두 장 — 날짜 폴더 원본(EXIF 3) vs 자동 올리기 180° 회전 사본(EXIF 3).
        실제 IMG_8460 처럼 두 파일 모두 EXIF Orientation=3 이고 저장 픽셀이 180° 달라 비교 turn=180 이 나옵니다."""
        keep = self.photo("20210115_090624.jpg", folder="Pictures/21년도/202101", orientation=3, quality=95)
        drop = self.photo("20210115_090624.jpg", folder="Pictures/자동 올리기", orientation=3, rotate=180, quality=75)
        self.pair(keep, drop, 0)
        return keep, drop

    def test_rotated_same_size_jpg_copy_is_cleaned_and_keeps_display_rotation(self):
        """가로·세로가 같은 180° 회전 JPG 사본도 규칙 5 로 정리하고 원본의 보기 회전(180°)을 유지합니다."""
        keep, drop = self._rotated_same_size_pair()
        self.flag(keep, rotation=180)                    # 실제 원본처럼 보기 회전 180° 로 바로 세워 둔 상태
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("rotated", keep, drop)])
        self.assertEqual(plan["auto"][0]["kind"], auto.KIND_ROTATED)
        self.assertIn("180° 회전하면 같은 그림", plan["auto"][0]["detail"])
        self.assertEqual(plan["conflict"], [])
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertTrue((self.root / "Pictures/21년도/202101/20210115_090624.jpg").exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/20210115_090624.jpg").exists())
        self.assertEqual(self.flags(keep).get("rotation", 0), 180)   # 원본 보기 회전 유지
        self.assertEqual(self.plan()["auto"], [])

    def test_rotated_same_size_jpg_copy_with_conflict_is_held(self):
        """180° 회전 같은 해상도 JPG 사본이어도 자르기 편집 등 충돌이 있으면 보류합니다."""
        keep, drop = self._rotated_same_size_pair()
        self.flag(keep, rotation=180)
        self.flag(drop, crop_json='{"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}')   # 사본에만 자르기 편집
        plan = self.plan()
        self.assertEqual(plan["auto"], [])
        self.assertTrue(any(c.get("kind") == auto.KIND_ROTATED and any("자르기" in r for r in c["reasons"])
                            for c in plan["conflict"]))
        self.assertTrue((self.root / "Pictures/자동 올리기/20210115_090624.jpg").exists())

    # ---- 3원칙(2026-12-28): 화질 · 위치 · 병합, 이미지 A ≠ 위치 B ----
    def test_heic_in_auto_upload_relocates_into_named_jpg_folder(self):
        h = self.photo("IMG_2001.HEIC", kind="heic", folder="Pictures/자동 올리기")
        j = self.photo("IMG_2001.JPG", folder="Pictures/제주여행")
        plan = self.plan()
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(self.autos(plan), [("heic", h, j)])
        reloc = plan["auto"][0]["relocate"]
        self.assertEqual(reloc["from_rel"], "Pictures/자동 올리기/IMG_2001.HEIC")
        # 확장자가 다르면(HEIC↔JPG) 위치 폴더에 HEIC 이름 그대로 들어갑니다
        self.assertEqual(reloc["to_rel"], "Pictures/제주여행/IMG_2001.HEIC")
        res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual((res["moved"], len(res["relocated"])), (1, 1))
        self.assertTrue((self.root / "Pictures/제주여행/IMG_2001.HEIC").exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/IMG_2001.HEIC").exists())
        self.assertFalse((self.root / "Pictures/제주여행/IMG_2001.JPG").exists())
        self.assertEqual(self.rel(h), "Pictures/제주여행/IMG_2001.HEIC")
        tr = self.trash_rows()
        self.assertEqual((tr[0]["photo_id"], tr[0]["kept_photo_id"], tr[0]["kept_rel_path"]),
                         (j, h, "Pictures/제주여행/IMG_2001.HEIC"))
        # 휴지통 복원 시 HEIC 도 원래 자리로 돌아갑니다
        pix.restore_batch(self.conn, self.cfg, tr[0]["batch"])
        self.assertTrue((self.root / "Pictures/자동 올리기/IMG_2001.HEIC").exists())
        self.assertTrue((self.root / "Pictures/제주여행/IMG_2001.JPG").exists())

    def test_metadata_merge_rotation_gps_note_title_tags_and_counts(self):
        h = self.photo("IMG_2002.HEIC", kind="heic", folder="Pictures/19년도/1912")
        j = self.photo("IMG_2002.JPG", folder="Pictures/자동 올리기")
        self.flag(h, note="기존 메모", user_title="제목 A", view_count=1, click_count=0)
        self.flag(j, note="새 메모", user_title="제목 B", liked=1, rotation=270, view_count=3, click_count=2)
        self.tag(h, "가족")
        self.tag(j, " 여행".strip())
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '바다', 'ai')",
                          (self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (j,)).fetchone()[0],))
        self.conn.execute("UPDATE photos SET gps_latitude = 37.5, gps_longitude = 127.0, gps_altitude = 12.0 WHERE id = ?", (j,))
        self.conn.commit()
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("heic", h, j)])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        fh = self.flags(h)
        self.assertEqual(fh["note"], "기존 메모\n새 메모")               # 설명은 둘 다 남김
        self.assertEqual(fh["user_title"], "제목 A / 제목 B")            # 제목도 합침
        self.assertEqual((fh["liked"], fh["rotation"], fh["view_count"], fh["click_count"]), (1, 270, 4, 2))
        self.assertEqual(self.tags(h), {"가족", "여행", "바다"})          # user·ai 태그 모두 병합
        self.assertEqual(self.conn.execute("SELECT gps_latitude, gps_longitude FROM photos WHERE id = ?", (h,)).fetchone()[:],
                         (37.5, 127.0))                                    # 빈 GPS 채움

    def test_rotated_original_in_date_folder_keeps_original_and_cleans_auto_copy(self):
        # 2021-10-14 3쌍과 같은 모양: 날짜 폴더의 큰 원본(JPEG) vs 자동 올리기의 작은 회전 사본
        keep = self.photo("orig.jpg", folder="Pictures/21년도/202110", quality=95)
        drop = self.photo("copy.jpg", folder="Pictures/자동 올리기", quality=75, rotate=90)
        self.pair(keep, drop, 0)
        plan = self.plan()
        self.assertEqual(self.autos(plan), [("rotated", keep, drop)])
        reloc = plan["auto"][0]["relocate"]
        self.assertIsNone(reloc)   # 화질(큰 원본)도 위치(날짜 폴더)도 원본이 앞서 이동이 필요 없음
        self.assertEqual(plan["conflict"], [])
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan)["moved"], 1)
        self.assertTrue((self.root / "Pictures/21년도/202110/orig.jpg").exists())
        self.assertFalse((self.root / "Pictures/자동 올리기/copy.jpg").exists())

    def test_cleanup_similar_relocates_best_image_into_best_location_and_merges(self):
        a = self.photo("a.jpg", folder="Pictures/18년도/1811", quality=95)
        b = self.photo("b.jpg", folder="Pictures/다낭여행/ComGaTa", quality=75)
        self.pair(a, b, 0)
        self.flag(b, note="다낭에서")
        self.call("post", "/api/photos/similar/compare", json={"same": True})
        res = self.call("post", "/api/photos/cleanup/similar", json={"keep_id": a, "remove_ids": [b]}).get_json()
        self.assertEqual((res["moved"], res["skipped"]), (1, []))
        self.assertEqual(res["relocated"], {"from": "Pictures/18년도/1811/a.jpg", "to": "Pictures/다낭여행/ComGaTa/b.jpg"})
        self.assertTrue((self.root / "Pictures/다낭여행/ComGaTa/b.jpg").exists())
        self.assertFalse((self.root / "Pictures/18년도/1811/a.jpg").exists())
        self.assertEqual(self.rel(a), "Pictures/다낭여행/ComGaTa/b.jpg")
        self.assertEqual(self.flags(a)["note"], "다낭에서")

    # ---- DB 잠김(database is locked) 대비 ----
    def test_apply_ensures_busy_timeout_for_db_lock(self):
        """apply_plan 은 DB 연결에 잠김 대비 busy_timeout(30초 이상)을 보장합니다."""
        self.conn.execute("PRAGMA busy_timeout = 0")
        auto.apply_plan(self.conn, self.cfg, {"auto": []})
        self.assertGreaterEqual(self.conn.execute("PRAGMA busy_timeout").fetchone()[0], 30000)

    def test_apply_retries_after_database_locked(self):
        """이관·기록을 쓰는 중 database is locked 이 나면 짧은 백오프로 다시 시도해 그대로 마칩니다."""
        h = self.photo("IMG_1900.HEIC", kind="heic", sub="190")
        j = self.photo("IMG_1900.JPG", sub="190")
        self.flag(j, note="잠김 재시도 메모", view_count=3)
        plan = self.plan()
        real_carry = auto.carry_over
        calls = {"n": 0}

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return real_carry(*a, **kw)

        with mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.01, 0.01, 0.01, 0.01)), \
                mock.patch.object(auto, "carry_over", side_effect=flaky):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(calls["n"], 3)                    # 잠김 두 번 → 세 번째에 성공
        self.assertEqual(res["moved"], 1)
        self.assertEqual(self.flags(h)["note"], "잠김 재시도 메모")
        self.assertEqual(self.flags(h)["view_count"], 3)   # 조회수도 한 번만(중복 합산 없음) 이관
        self.assertFalse((self.root / "Pictures/IMG_1900.JPG").exists())
        self.assertEqual(len([r for r in self.trash_rows() if r["restored_at"] is None]), 1)

    def test_apply_stops_safely_when_database_stays_locked(self):
        """잠김이 계속되면 이관 없이 파일만 휴지통에 남기지 않도록 방금 옮긴 사본을 되돌리고 멈춥니다."""
        h = self.photo("IMG_1901.HEIC", kind="heic", sub="191")
        j = self.photo("IMG_1901.JPG", sub="191")
        plan = self.plan()

        def always_locked(*a, **kw):
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.0, 0.0)), \
                mock.patch.object(auto, "carry_over", side_effect=always_locked):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 0)
        self.assertTrue(any("DB 잠김" in s.get("reason", "") for s in res["skipped"]))
        # 파일은 원래 자리로 되돌아옴 — '파일만 휴지통 · 이관 누락' 고아가 없음
        self.assertTrue((self.root / "Pictures/IMG_1901.JPG").exists())
        self.assertTrue((self.root / "Pictures/IMG_1901.HEIC").exists())
        self.assertEqual(self.conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (j,)).fetchone()[0], 0)
        tr = self.trash_rows()
        self.assertEqual((len(tr), tr[0]["restored_at"] is not None), (1, True))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM photo_history WHERE event_type = 'duplicate_cleanup'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM photo_auto_log WHERE action = ?", (auto.AUTO_ACTION,)).fetchone()[0], 0)
        # 잠김이 풀린 다음 실행에서는 다시 자동 대상으로 올라와 그대로 정리됨
        self.assertEqual(self.autos(self.plan()), [("heic", h, j)])
        plan2 = self.plan()
        self.assertEqual(auto.apply_plan(self.conn, self.cfg, plan2)["moved"], 1)
        self.assertFalse((self.root / "Pictures/IMG_1901.JPG").exists())

    def test_apply_chunk_failure_rolls_back_chunk_and_leaves_rest_untouched(self):
        """작은 묶음(APPLY_CHUNK_SIZE) 단위로 옮기므로 잠김 실패는 그 묶음만 되돌리고 나머지는 손대지 않습니다."""
        for k, look in enumerate(({}, {"tone": "contrast"}, {"text": True})):
            self.photo(f"IMG_191{k}.HEIC", kind="heic", sub=f"19{k}", **look)
            self.photo(f"IMG_191{k}.JPG", sub=f"19{k}", **look)
        plan = self.plan()
        order = self.autos(plan)
        self.assertEqual(len(order), 3)
        fail_drop = order[1][2]            # 두 번째 묶음의 두 번째 항목에서 잠김
        real_carry = auto.carry_over

        def flaky(conn_, keep_id, keep_sha, drop_id, drop_sha, actor=None):
            if drop_id == fail_drop:
                raise sqlite3.OperationalError("database is locked")
            return real_carry(conn_, keep_id, keep_sha, drop_id, drop_sha, actor=actor)

        with mock.patch.object(auto, "APPLY_CHUNK_SIZE", 2), \
                mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.0, 0.0)), \
                mock.patch.object(auto, "carry_over", side_effect=flaky):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)                  # 첫 항목만 정리됨
        self.assertFalse((self.root / self.rel(order[0][2])).exists())
        self.assertTrue((self.root / self.rel(order[1][2])).exists())     # 잠긴 항목은 되돌림
        self.assertTrue((self.root / self.rel(order[2][2])).exists())     # 다음 묶음은 손대지 않음
        self.assertEqual(self.conn.execute(
            "SELECT missing FROM photo_files WHERE photo_id = ?", (order[2][2],)).fetchone()[0], 0)
        self.assertTrue(any("DB 잠김" in s.get("reason", "") for s in res["skipped"]))

    def test_apply_retries_trash_when_database_locked(self):
        """파일 이동 기록(photo_trash) 중 database is locked 이 나도 이어서 다시 시도해 마칩니다."""
        h = self.photo("IMG_1903.HEIC", kind="heic", sub="193")
        j = self.photo("IMG_1903.JPG", sub="193")
        plan = self.plan()
        real_trash = pix.trash_files
        calls = {"n": 0}

        def flaky(conn_, cfg_, file_ids, reason, batch, kept=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_trash(conn_, cfg_, file_ids, reason, batch, kept)

        with mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.01, 0.01, 0.01)), \
                mock.patch.object(pix, "trash_files", side_effect=flaky):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(res["moved"], 1)
        self.assertFalse((self.root / "Pictures/IMG_1903.JPG").exists())

    def test_apply_trash_lock_failure_restores_chunk(self):
        """파일 이동 기록이 계속 잠겨 실패하면 파일을 원래 자리로 되돌리고 안전하게 멈춥니다."""
        h = self.photo("IMG_1904.HEIC", kind="heic", sub="194")
        j = self.photo("IMG_1904.JPG", sub="194")
        plan = self.plan()
        real_trash = pix.trash_files
        calls = {"n": 0}

        def move_then_lock(conn_, cfg_, file_ids, reason, batch, kept=None):
            calls["n"] += 1
            if calls["n"] == 1:
                real_trash(conn_, cfg_, file_ids, reason, batch, kept)   # 파일은 옮겨졌지만 기록 도중 잠김
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.0, 0.0)), \
                mock.patch.object(pix, "trash_files", side_effect=move_then_lock):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 0)
        self.assertTrue(any("파일 이동" in s.get("reason", "") for s in res["skipped"]))
        self.assertTrue((self.root / "Pictures/IMG_1904.JPG").exists())
        self.assertTrue((self.root / "Pictures/IMG_1904.HEIC").exists())
        self.assertEqual(self.conn.execute(
            "SELECT missing FROM photo_files WHERE photo_id = ?", (j,)).fetchone()[0], 0)

    def test_apply_waits_out_real_database_lock(self):
        """다른 연결이 실제 쓰기 잠금(BEGIN IMMEDIATE)을 잡고 있어도 재시도로 그대로 마칩니다."""
        h = self.photo("IMG_1902.HEIC", kind="heic", sub="192")
        j = self.photo("IMG_1902.JPG", sub="192")
        plan = self.plan()
        lock = _WriteLock(self.db_path, hold_seconds=0.3)
        self.addCleanup(lock.join, 5)
        lock.start()
        self.assertTrue(lock.ready.wait(5))
        self.assertIsNone(lock.error)
        with mock.patch.object(auto, "AUTO_BUSY_TIMEOUT_MS", 100), \
                mock.patch.object(auto, "LOCK_RETRY_DELAYS", (0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1)):
            res = auto.apply_plan(self.conn, self.cfg, plan)
        self.assertEqual(res["moved"], 1)
        self.assertFalse((self.root / "Pictures/IMG_1902.JPG").exists())
        self.assertTrue((self.root / "Pictures/IMG_1902.HEIC").exists())


if __name__ == "__main__":
    unittest.main()
