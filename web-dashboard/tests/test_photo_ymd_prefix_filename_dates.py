#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""앞자리 YYYY-MM-DD 날짜 파일 이름이 끝 10자리 숫자(키즈노트 첨부 ID)를 유닉스 초로 읽는 것보다 우선하도록 고친 회귀 테스트

- `2021-02-04_알림장_001_1507808687.jpg` → ('2021-02-04', 'filename_ymd') — 2017-10-12T20:44:47(T)가 아님
- `2021-05-26_알림장_001_1761108871.jpg` → ('2021-05-26', 'filename_ymd') — 2025-10-22 가 아님
- YYYY_MM_DD 앞자리도 같은 규칙.
- 날짜+시각(_NAME_DATETIME: 20210204_204447.jpg · 2021-02-04_142050.jpg)은 기존처럼 1순위 'filename'.
- 일반 유닉스 타임스탬프 이름(Resized_1507799590440.jpeg · 1507808687.jpg · kakaotalk_1404707634212.jpg)은 그대로 'filename_unix'.
- 날짜만 있는 앞자리 이름은 00:00:00 같은 시각을 지어 붙이지 않고 날짜만 taken_at 에 넣으며 원본 EXIF 에는 쓰지 않습니다.
- 달력에 없는 날짜·미래 날짜·이름 중간의 날짜는 앞자리 날짜로 보지 않습니다.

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
NOW = datetime(2026, 12, 31, 18, 0, tzinfo=KST)


def _jpeg(path: Path, color=(10, 20, 30)):
    from PIL import Image
    Image.new("RGB", (40, 30), color).save(path, "JPEG")
    return path


class YmdPrefixFilenameDateTest(unittest.TestCase):
    def test_kidsnote_date_prefix_beats_trailing_attachment_id(self):
        cases = {
            "2021-02-04_알림장_001_1507808687.jpg": "2021-02-04",     # 1507808687 = 2017-10-12 20:44:47 (오인)
            "2021-02-04_알림장_002_1507808689.jpg": "2021-02-04",
            "2021-05-26_알림장_001_1761108871.jpg": "2021-05-26",     # 1761108871 = 2025-10-22 (오인)
            "2021-06-02_알림장_001_1781853399.jpg": "2021-06-02",     # 1781853399 = 2026-06-19 (오인)
            "2020-06-19_6월 3주 놀이사진_005_1427471217.jpg": "2020-06-19",
            "Pictures/21년도/202102/2021-02-04_알림장_001_1507808687.jpg": "2021-02-04",
            "2021_02_04_알림장_001_1507808687.jpg": "2021-02-04",     # YYYY_MM_DD
            "2025-12-25_christmas_1404707634.jpg": "2025-12-25",
        }
        for name, day in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.filename_datetime_with_source(name, now=NOW),
                                 (day, "filename_ymd"))
                self.assertNotIn("T", day)
        self.assertEqual(pix.ymd_prefix_filename_date("2021-02-04_알림장_001_1507808687.jpg", now=NOW),
                         "2021-02-04")
        self.assertIn(pix.DATE_SOURCE_FILENAME_YMD, pix.DATE_ONLY_SOURCES)
        # 날짜만 있는 출처라 이름 시각 백필(backfill_filename_time_dates)의 대상이 아닙니다
        self.assertNotIn(pix.DATE_SOURCE_FILENAME_YMD, pix.FILENAME_TIME_NO_EXIF_SOURCES)

    def test_date_and_time_in_name_still_first(self):
        self.assertEqual(pix.filename_datetime_with_source("20210204_204447.jpg", now=NOW),
                         ("2021-02-04T20:44:47", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("2021-02-04_204447.jpg", now=NOW),
                         ("2021-02-04T20:44:47", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("20190823_212041.jpg", now=NOW),
                         ("2019-08-23T21:20:41", "filename"))

    def test_plain_unix_timestamp_names_keep_working(self):
        self.assertEqual(pix.filename_datetime_with_source("Resized_1507799590440.jpeg", now=NOW),
                         ("2017-10-12T18:13:10", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("1507808687.jpg", now=NOW),
                         ("2017-10-12T20:44:47", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("kakaotalk_1404707634212.jpg", now=NOW),
                         ("2014-07-07T13:33:54", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("1404707634_1.jpg", now=NOW),
                         ("2014-07-07T13:33:54", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("230615_foo.jpg", now=NOW),
                         ("2023-06-15", "filename_yymmdd"))
        self.assertEqual(pix.filename_datetime_with_source("no-date-here.jpg", now=NOW), (None, None))

    def test_only_valid_leading_date_wins(self):
        # 달력에 없는 날짜 — 앞자리 날짜로 보지 않고 기존처럼 유닉스 타임스탬프로 넘어갑니다
        self.assertEqual(pix.filename_datetime_with_source("2021-02-30_foo_1507808687.jpg", now=NOW),
                         ("2017-10-12T20:44:47", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("2021-13-04_foo_1507808687.jpg", now=NOW),
                         ("2017-10-12T20:44:47", "filename_unix"))
        # 미래 날짜·2000년 미만
        self.assertEqual(pix.filename_datetime_with_source("2099-01-01_foo_1507808687.jpg", now=NOW),
                         ("2017-10-12T20:44:47", "filename_unix"))
        self.assertIsNone(pix.ymd_prefix_filename_date("1998-02-04_foo.jpg", now=NOW))
        # 맨 앞이 아니거나 날짜 뒤에 숫자가 붙으면 해당 없음
        self.assertEqual(pix.filename_datetime_with_source("IMG_2021-02-04_foo_1507808687.jpg", now=NOW),
                         ("2017-10-12T20:44:47", "filename_unix"))
        self.assertIsNone(pix.ymd_prefix_filename_date("2021-02-041_foo.jpg", now=NOW))
        self.assertIsNone(pix.ymd_prefix_filename_date("2021-02_04_foo.jpg", now=NOW))   # 구분자 혼용
        self.assertIsNone(pix.ymd_prefix_filename_date("", now=NOW))
        self.assertIsNone(pix.ymd_prefix_filename_date(None, now=NOW))

    def test_estimate_uses_prefix_date_and_name_day_agrees(self):
        est = pix.estimate_taken_at_from_path("2021-02-04_알림장_001_1507808687.jpg",
                                              "Pictures/21년도/202102/2021-02-04_알림장_001_1507808687.jpg",
                                              now=NOW)
        self.assertEqual(est["taken_at"], "2021-02-04")
        self.assertEqual(est["source"], "filename")
        self.assertEqual(est["date_source"], "filename_ymd")
        self.assertIn("2021-02-04_알림장_001_1507808687.jpg", est["detail"])
        self.assertEqual(pix.name_day("2021-02-04_알림장_001_1507808687.jpg"), "2021-02-04")
        self.assertEqual(pix.name_day("2021-05-26_알림장_001_1761108871.jpg"), "2021-05-26")


class YmdPrefixIndexFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media_root = self.root / "media"
        self.media_root.mkdir()
        self.db_path = self.root / "photo_index.db"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'data2', 'u1', 'ext4', 'data2')")
        self.conn.commit()

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None

    def test_scan_indexes_kidsnote_name_with_prefix_date_only_without_writing_exif(self):
        name = "2021-02-04_알림장_001_1507808687.jpg"
        path = _jpeg(self.media_root / name)
        before = path.read_bytes()
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "data2"},
                             self.media_root.resolve(), 1, path.resolve(), prev=None, stats=stats)
        self.assertTrue(pid)
        self.assertEqual(self._taken_at(pid), "2021-02-04")
        self.assertEqual(path.read_bytes(), before)                 # 원본 파일·EXIF 는 그대로
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])
        ev = self.conn.execute(
            "SELECT actor, detail FROM photo_history WHERE photo_id = ? AND event_type = 'date_changed'",
            (pid,)).fetchall()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["actor"], "scanner")
        self.assertIn("2021-02-04", ev[0]["detail"])
        self.assertNotIn("2017-10-12", ev[0]["detail"])
        self.assertEqual(stats.get("date_estimated"), 1)

    def test_fill_exif_before_hash_does_not_write_midnight_for_prefix_date_name(self):
        for name in ("2021-02-04_알림장_001_1507808687.jpg", "2021_02_04_foo_1507808687.jpg"):
            with self.subTest(name=name):
                path = _jpeg(self.root / name)
                before = path.read_bytes()
                self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
                self.assertEqual(path.read_bytes(), before)
                self.assertIsNone(pix.exif_taken_at(path)["taken_at"])

    def test_fill_exif_before_hash_still_writes_for_plain_unix_name(self):
        # 기존 유닉스 타임스탬프 이름은 지금처럼 EXIF 를 쓰지 않습니다
        path = _jpeg(self.root / "Resized_1507799590440.jpeg", (1, 2, 3))
        before = path.read_bytes()
        self.assertIsNone(pix._fill_exif_before_hash(path, ".jpeg"))
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
