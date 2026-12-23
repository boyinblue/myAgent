#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""파일명·폴더명 자동 날짜 추정 회귀 테스트

- EXIF 촬영일(taken_at)이 비어 있는 사진만 파일명 → 폴더명(안쪽부터) 순으로 촬영일(YYYY-MM-DD 또는 이름의 시각)을 추정.
- 파일명: YYYYMMDD · YYYY-MM-DD/YYYY_MM_DD/YYYY.MM.DD · YYMMDD(2000+YY)
- 폴더명: 가장 안쪽 폴더부터 역순, 050117~050201·080211-15 같은 기간 폴더는 시작일.
- 오탐 방지: 851439459_120807.jpg(숫자 ID 뒤 6자리) · IMG_20269999.jpg(무효 날짜) · 20291231_test.jpg(미래) → 무시.
- 이미 EXIF 촬영일이 있는 사진은 파일명·폴더명이 달라도 EXIF 그대로.
- 자동 추정으로 채운 경우 photo_history 에 date_changed(actor='scanner', detail='파일명/폴더명에서 촬영일 자동 추정 (...)') 기록.
- 채운 날짜에 맞는 양력 기념일 자동 태그(source='date_auto', 예: 2025-12-25 → 크리스마스)도 붙음.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_index as pix  # noqa: E402

KST = pix.UNIX_FILENAME_TZ
NOW = datetime(2026, 12, 24, 1, 0, tzinfo=KST)


def _image(path: Path, color=(10, 20, 30), fmt="JPEG"):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), color).save(path, fmt)
    return path


def _jpeg(path: Path, color=(10, 20, 30)):
    return _image(path, color, "JPEG")


def _png(path: Path, color=(10, 20, 30)):
    return _image(path, color, "PNG")


class AutoDateFromNameTest(unittest.TestCase):
    """auto_date_from_name — 파일명·폴더명 한 조각의 엄격한 날짜 추출."""

    def test_filename_dates(self):
        cases = {
            "20261220_Gemini_Generated_Image_활쏘기과녁.png": "2026-12-20",
            "IMG_2023-09-22-22564507.jpg": "2023-09-22",
            "2012-10-07 삼정수산.jpg": "2012-10-07",
            "2021_07_07 17_41.mp4": "2021-07-07",
            "2023.12.04 여행.jpg": "2023-12-04",
            "20160602_삼성전자인재개발원.jpg": "2016-06-02",
            "20140104_산다솜봉사활동.jpg": "2014-01-04",
            "230615_foo.jpg": "2023-06-15",
            "Me_041227.jpg": "2004-12-27",
            "MT_050114.jpg": "2005-01-14",
        }
        for name, day in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.auto_date_from_name(name, now=NOW), day)

    def test_folder_dates(self):
        cases = {
            "060123_중국여행": "2006-01-23",
            "050117~050201(해외봉사활동)": "2005-01-17",
            "080211-15_상담관교육": "2008-02-11",
            "20261115_남이섬": "2026-11-15",
            "2026_12_24 성탄": "2026-12-24",
        }
        for name, day in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.auto_date_from_name(name, now=NOW), day)

    def test_rejects_false_positives(self):
        rejected = [
            "851439459_120807.jpg",      # 숫자 ID 뒤 6자리 (달력에는 맞지만 오탐)
            "IMG_20269999.jpg",          # 무효 날짜
            "20291231_test.jpg",         # 미래 날짜
            "19991231_old.jpg",          # 2000-01-01 미만
            "imgout_23176814.jpg",       # 8자리 숫자열 (20xx 아님)
            "P1080245(1030).jpg",        # 7자리 카메라 번호
            "PB120050(9193).jpg",        # 글자에 붙은 6자리
            "S2010025.JPG",              # 7자리 카메라 번호
            "00008140",                  # 8자리 숫자열 폴더
            "1610_삼성전자프린팅사업부매각관련",   # YYMM 4자리
            "2307",                      # 연-월 폴더 (일 없음)
            "202612",                    # 연-월 6자리
            "IMG_0001.png", "DSC001.JPG", "no-date.jpg", "", None,
        ]
        for name in rejected:
            with self.subTest(name=name):
                self.assertIsNone(pix.auto_date_from_name(name, now=NOW))

    def test_estimate_priority_filename_before_folder(self):
        est = pix.estimate_taken_at_from_path(
            "230615_foo.jpg", "2005/050117~050201(해외봉사활동)/230615_foo.jpg", now=NOW)
        self.assertEqual(est["taken_at"], "2023-06-15")
        self.assertEqual(est["source"], "filename")
        self.assertIn("파일명에서 촬영일 자동 추정", est["detail"])

        est = pix.estimate_taken_at_from_path("DSC001.JPG", "2005/050117~050201(해외봉사활동)/DSC001.JPG", now=NOW)
        self.assertEqual(est["taken_at"], "2005-01-17")
        self.assertEqual(est["source"], "folder")
        self.assertIn("폴더명에서 촬영일 자동 추정", est["detail"])

    def test_estimate_innermost_folder_first(self):
        est = pix.estimate_taken_at_from_path(
            "IMG_1.JPG", "060123_중국여행/080211-15_상담관교육/IMG_1.JPG", now=NOW)
        self.assertEqual(est["taken_at"], "2008-02-11")
        self.assertEqual(est["matched"], "080211-15_상담관교육")

    def test_estimate_none_for_no_date(self):
        self.assertIsNone(pix.estimate_taken_at_from_path("IMG_0001.png", "2026/01/IMG_0001.png", now=NOW))


class IndexFileAutoDateTest(unittest.TestCase):
    """index_file 스캔에서 실제로 taken_at·photo_history·기념일 태그가 붙는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media_root = self.root / "media"
        self.media_root.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)

    def _index(self, rel_path, *, png=False, color=(10, 20, 30), fill=True):
        path = self.media_root / rel_path
        (_png if png else _jpeg)(path, color)
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, {"fill_exif_dates": fill}, {"name": "SSD"},
                             self.media_root.resolve(), 1, path.resolve(), prev=None, stats=stats)
        self.assertTrue(pid)
        return pid, path, stats

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None

    def _history(self, photo_id, event_type=None):
        sql = "SELECT event_type, actor, detail, sha256 FROM photo_history WHERE photo_id = ?"
        params = [photo_id]
        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        return self.conn.execute(sql + " ORDER BY id", params).fetchall()

    def test_filename_yyyymmdd_png_without_exif(self):
        pid, path, stats = self._index("20261220_Gemini_Generated_Image_활쏘기과녁.png", png=True)
        self.assertEqual(self._taken_at(pid), "2026-12-20")
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])    # 원본 EXIF 는 건드리지 않음
        ev = self._history(pid, "date_changed")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["actor"], "scanner")
        self.assertIn("파일명에서 촬영일 자동 추정", ev[0]["detail"])
        self.assertIn("20261220_Gemini_Generated_Image_활쏘기과녁.png", ev[0]["detail"])
        self.assertIn("2026-12-20", ev[0]["detail"])
        self.assertTrue(ev[0]["sha256"])
        self.assertEqual(stats.get("date_estimated"), 1)

    def test_filename_separated_date_with_trailing_digits(self):
        pid, _, _ = self._index("IMG_2023-09-22-22564507.jpg")
        self.assertEqual(self._taken_at(pid), "2023-09-22")
        ev = self._history(pid, "date_changed")
        self.assertEqual(len(ev), 1)
        self.assertIn("파일명에서 촬영일 자동 추정", ev[0]["detail"])

    def test_folder_name_date_when_filename_has_no_date(self):
        pid, _, _ = self._index("060123_중국여행/DSC001.JPG")
        self.assertEqual(self._taken_at(pid), "2006-01-23")
        ev = self._history(pid, "date_changed")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["actor"], "scanner")
        self.assertIn("폴더명에서 촬영일 자동 추정", ev[0]["detail"])
        self.assertIn("060123_중국여행", ev[0]["detail"])
        self.assertIn("2006-01-23", ev[0]["detail"])

    def test_period_folder_uses_start_date(self):
        pid, _, _ = self._index("050117~050201(해외봉사활동)/IMG_1.JPG")
        self.assertEqual(self._taken_at(pid), "2005-01-17")

    def test_false_positive_filenames_stay_null(self):
        for i, name in enumerate(("851439459_120807.jpg", "IMG_20269999.jpg", "20291231_test.jpg")):
            with self.subTest(name=name):
                pid, _, _ = self._index(name, color=(10 + i, 20, 30))
                self.assertIsNone(self._taken_at(pid))
                self.assertEqual(self._history(pid, "date_changed"), [])

    def test_exif_taken_at_is_never_overwritten(self):
        rel = "060123_중국여행/2005-01-17_photo.jpg"     # 파일명·폴더명 모두 다른 날짜
        path = self.media_root / rel
        _jpeg(path)
        pix.write_datetime_original(path, "2021-01-02T03:04:05")
        pid = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                             self.media_root.resolve(), 1, path.resolve(),
                             prev=None, stats=defaultdict(int))
        self.assertTrue(pid)
        self.assertEqual(self._taken_at(pid), "2021-01-02T03:04:05")
        self.assertEqual(self._history(pid, "date_changed"), [])

    def test_auto_date_gets_anniversary_tag(self):
        pid, _, stats = self._index("2025-12-25_christmas_party.jpg")
        self.assertEqual(self._taken_at(pid), "2025-12-25")
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()["sha256"]
        tags = {(r["tag"], r["source"]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        self.assertIn(("크리스마스", "date_auto"), tags)
        self.assertGreaterEqual(stats.get("date_tagged", 0), 1)

    def test_existing_photo_with_empty_taken_at_filled_but_not_overwritten(self):
        # 먼저 촬영일 없이 인덱싱된 사진(EXIF·파일명 날짜 없음)을 다른 경로(날짜 폴더)에서 다시 만나면 채움
        rel1 = "Pictures/기타/unknown.jpg"
        path1 = self.media_root / rel1
        _jpeg(path1)
        pid = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                             self.media_root.resolve(), 1, path1.resolve(),
                             prev=None, stats=defaultdict(int))
        self.assertIsNone(self._taken_at(pid))
        copy = self.media_root / "060123_중국여행/unknown.jpg"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(path1.read_bytes())
        pid2 = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                              self.media_root.resolve(), 1, copy.resolve(),
                              prev=None, stats=defaultdict(int))
        self.assertEqual(pid2, pid)
        self.assertEqual(self._taken_at(pid), "2006-01-23")


if __name__ == "__main__":
    unittest.main()
