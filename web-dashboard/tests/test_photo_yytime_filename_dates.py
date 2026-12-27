#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""두 자리 연도 + 시각 파일 이름 → 촬영일 시각 회귀 테스트

- `_210213_163653_425.jpg` (_YYMMDD_HHMMSS_mmm) · `21-03-14-21-01-17-956_deco.jpg` (YY-MM-DD-HH-MM-SS-mmm)
  → filename_yymmdd_hms (초까지, 밀리초는 버림)
- `Untitled_31012018_081523_002.jpg` (Untitled_일월년_시분초) → filename_ddmmyyyy_hms
- `0406161702513010852612.jpeg` (숫자만 있는 긴 이름의 앞 12자리 YYMMDDHHMMSS) → filename_yymmddhhmmss
- 달력·시계에 없는 값, 2000년 미만, 지금(KST)+1일보다 뒤(미래), 긴 숫자열의 일부는 거부.
- `20130624001086_0_59_20130624181902.jpeg` 처럼 앞쪽 숫자열이 잘못된 시각이어도 뒤의 정상 시각을 읽음.
- 이 이름들의 시각은 원본 EXIF 에 쓰지 않고(저장 시각일 수 있음) DB taken_at 에만 씁니다.
- backfill_filename_time_dates: taken_at 이 빈 사진만 채움(파일 이름의 시각 — 4자리 연도·유닉스·새 두 자리 연도 형식) ·
  dry-run · 멱등 · photo_auto_log + photo_history(date_changed). 날짜만 있는 이름(filename_ms·filename_yymmdd)은 건너뜀.
- backfill_filename_time_after_scan: 스캔 뒤 자동 채움, 실패해도 예외를 올리지 않음.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import sqlite3
import sys
import tempfile
import unittest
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
NOW = datetime(2026, 12, 28, 2, 40, tzinfo=KST)


def _jpeg(path: Path, color=(10, 20, 30)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), color).save(path, "JPEG")
    return path


class YytimeFilenameDateTest(unittest.TestCase):
    def test_underscore_yymmdd_hhmmss_mmm(self):
        self.assertEqual(pix.filename_datetime_with_source("_210213_163653_425.jpg", now=NOW),
                         ("2021-02-13T16:36:53", "filename_yymmdd_hms"))
        self.assertEqual(pix.filename_datetime_with_source("_210213_163716_181.jpg", now=NOW),
                         ("2021-02-13T16:37:16", "filename_yymmdd_hms"))
        self.assertEqual(pix.filename_datetime_with_source(
            "Pictures/자동 올리기/_210213_163653_425.jpg", now=NOW),
            ("2021-02-13T16:36:53", "filename_yymmdd_hms"))
        self.assertEqual(pix.estimate_taken_at_from_path(
            "_210213_163653_425.jpg", "Pictures/자동 올리기/_210213_163653_425.jpg", now=NOW)["taken_at"],
            "2021-02-13T16:36:53")

    def test_dash_separated_yymmdd_hhmmss_mmm_deco(self):
        cases = {
            "21-03-14-21-01-17-956_deco.jpg": "2021-03-14T21:01:17",
            "17-11-24-09-49-15-432_deco.jpg": "2017-11-24T09:49:15",
            "18-01-11-09-32-56-202_deco.jpg": "2018-01-11T09:32:56",
        }
        for name, when in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.filename_datetime_with_source(name, now=NOW),
                                 (when, "filename_yymmdd_hms"))

    def test_untitled_ddmmyyyy_hhmmss(self):
        cases = {
            "Untitled_31012018_081523_002.jpg": "2018-01-31T08:15:23",
            "Untitled_31012018_081438_001.jpg": "2018-01-31T08:14:38",
            "Untitled_31012018_081523.jpg": "2018-01-31T08:15:23",
            "Untitled_15012018_103258.jpg": "2018-01-15T10:32:58",
            "Untitled_06042018_125757.jpg": "2018-04-06T12:57:57",
            "Untitled_07122017_084207.jpg": "2017-12-07T08:42:07",
        }
        for name, when in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.filename_datetime_with_source(name, now=NOW),
                                 (when, "filename_ddmmyyyy_hms"))

    def test_all_digit_compact_yymmddhhmmss(self):
        cases = {
            "0406161702513010852612.jpeg": "2004-06-16T17:02:51",
            "0405010921563010852612.jpeg": "2004-05-01T09:21:56",
            "0406091456421201085261.jpeg": "2004-06-09T14:56:42",
        }
        for name, when in cases.items():
            with self.subTest(name=name):
                self.assertEqual(pix.filename_datetime_with_source(name, now=NOW),
                                 (when, "filename_yymmddhhmmss"))

    def test_rejects_invalid_values_and_longer_digit_runs(self):
        rejected = [
            "_210213_163653_4251.jpg",       # 밀리초가 4자리
            "_210213_163653_42.jpg",         # 밀리초가 2자리
            "_210213_163653.jpg",            # 밀리초 없음 (YYMMDD_HHMMSS)
            "210213_163653_425.jpg",         # 앞 _ 없음
            "x210213_163653_425.jpg",        # 앞 경계 없음
            "1_210213_163653_425.jpg",       # _ 앞이 숫자
            "_211345_163653_425.jpg",        # 월 13
            "_210230_163653_425.jpg",        # 2월 30일
            "_210015_163653_425.jpg",        # 월 00
            "_210213_250000_425.jpg",        # 시 25
            "_210213_166100_425.jpg",        # 분 61
            "_210213_163661_425.jpg",        # 초 61
            "_300101_163653_425.jpg",        # 2030년 — 미래
            "_991231_235959_999.jpg",        # 2099년 — 미래
            "21-03-14-21-01-17-9561_deco.jpg",   # 밀리초 4자리
            "121-03-14-21-01-17-956_deco.jpg",   # 앞이 숫자열 일부
            "21-13-14-21-01-17-956_deco.jpg",    # 월 13
            "Untitled_32012018_081523.jpg",      # 일 32
            "Untitled_31012018_246000.jpg",      # 시 24
            "Untitled_31012018_081523x.jpg",     # 끝 경계 없음
            "Untitled_31012018_081523_abcd.jpg", # 일련번호가 숫자가 아님
            "Untitled_31012018_081523.jpg.jpg",  # 확장자 뒤 이상한 꼴 (경계)
            "0406161702513010852612x.jpeg",      # 숫자만 있는 이름이 아님
            "201405231441772803_537edff761331.jpeg",   # 앞 12자리가 유효한 YYMMDDHHMMSS 아님
            "IMG_1234.jpg", "no-date.jpg", "", None,
        ]
        for name in rejected:
            with self.subTest(name=name):
                self.assertEqual(pix.yytime_filename_datetime(name, now=NOW), (None, None))

    def test_priority_keeps_existing_sources_first(self):
        # 4자리 연도 시각·유닉스 타임스탬프·날짜만 이름은 기존 출처 그대로
        self.assertEqual(pix.filename_datetime_with_source("20190823_212041.jpg", now=NOW),
                         ("2019-08-23T21:20:41", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("kakaotalk_1404707634212.jpg", now=NOW),
                         ("2014-07-07T13:33:54", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("230615_foo.jpg", now=NOW),
                         ("2023-06-15", "filename_yymmdd"))
        self.assertEqual(pix.filename_datetime_with_source("1404707634212.jpeg", now=NOW),
                         ("2014-07-07T13:33:54", "filename_unix"))

    def test_invalid_earlier_match_does_not_block_later_valid_time(self):
        self.assertEqual(pix.filename_datetime_with_source(
            "20130624001086_0_59_20130624181902.jpeg", now=NOW),
            ("2013-06-24T18:19:02", "filename"))

    def test_future_boundary_allows_now_plus_one_day_only(self):
        self.assertEqual(pix.yytime_filename_datetime(
            "_210213_163653_425.jpg", now=datetime(2021, 2, 13, 12, 0, tzinfo=KST))[0],
            "2021-02-13T16:36:53")
        self.assertIsNone(pix.yytime_filename_datetime(
            "_210213_163653_425.jpg", now=datetime(2021, 2, 12, 12, 0, tzinfo=KST))[0])

    def test_name_day_recognizes_new_patterns(self):
        self.assertEqual(pix.name_day("_210213_163653_425.jpg"), "2021-02-13")
        self.assertEqual(pix.name_day("21-03-14-21-01-17-956_deco.jpg"), "2021-03-14")
        self.assertEqual(pix.name_day("Untitled_31012018_081523_002.jpg"), "2018-01-31")
        self.assertEqual(pix.name_day("0406161702513010852612.jpeg"), "2004-06-16")
        self.assertIsNone(pix.name_day("IMG_1234.jpg"))

    def test_estimate_detail_mentions_filename(self):
        est = pix.estimate_taken_at_from_path("_210213_163653_425.jpg", "Pictures/자동 올리기/_210213_163653_425.jpg", now=NOW)
        self.assertEqual(est["source"], "filename")
        self.assertEqual(est["date_source"], "filename_yymmdd_hms")
        self.assertIn("파일명에서 촬영일 자동 추정", est["detail"])
        self.assertIn("2021-02-13T16:36:53", est["detail"])

    def test_never_writes_exif_for_new_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("_210213_163653_425.jpg", "21-03-14-21-01-17-956_deco.jpg",
                         "Untitled_31012018_081523_002.jpg", "0406161702513010852612.jpeg"):
                with self.subTest(name=name):
                    path = _jpeg(Path(tmp) / name)
                    before = path.read_bytes()
                    self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
                    self.assertEqual(path.read_bytes(), before)
                    self.assertIsNone(pix.exif_taken_at(path)["taken_at"])


class YytimeBackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()

    def _add_photo(self, rel_path, taken_at=None, *, missing=0, file_name=None, exif_modified_at=None):
        sha = hashlib.sha256(rel_path.encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, exif_modified_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?, ?)", (sha, taken_at, exif_modified_at, pix.now_iso())).lastrowid
        name = file_name or rel_path.rsplit("/", 1)[-1]
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
            (pid, rel_path, name, missing))
        self.conn.commit()
        return int(pid), sha

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None

    def test_backfill_fills_only_empty_taken_at_with_history(self):
        u_id, u_sha = self._add_photo("_210213_163653_425.jpg", taken_at=None)
        d_id, _ = self._add_photo("21-03-14-21-01-17-956_deco.jpg", taken_at=None)
        t_id, _ = self._add_photo("Untitled_31012018_081523_002.jpg", taken_at=None)
        c_id, _ = self._add_photo("0406161702513010852612.jpeg", taken_at=None)
        f_id, _ = self._add_photo("20130624001086_0_59_20130624181902.jpeg", taken_at=None)
        s_id, _ = self._add_photo("Resized_Screenshot_20260107_133514_KakaoTalk.jpeg", taken_at=None)
        unix_id, _ = self._add_photo("kakaotalk_1404707634212.jpg", taken_at=None)
        kept_id, _ = self._add_photo("_210214_100000_111.jpg", taken_at="2020-01-01T09:00:00")
        plain_id, _ = self._add_photo("IMG_1234.jpg", taken_at=None)
        invalid_id, _ = self._add_photo("_211345_163653_425.jpg", taken_at=None)
        future_id, _ = self._add_photo("_300101_163653_425.jpg", taken_at=None)
        missing_id, _ = self._add_photo("_210217_163653_425.jpg", taken_at=None, missing=1)
        yymmdd_id, _ = self._add_photo("230615_foo.jpg", taken_at=None)        # 날짜만 이름 — 다른 백필 소관
        ms_id, _ = self._add_photo("img_20230324180337012.jpg", taken_at=None)  # 날짜만 이름 — 다른 백필 소관

        preview = pix.backfill_filename_time_dates(self.conn, dry_run=True, now=NOW)
        self.assertEqual(preview["candidates"], 7)
        self.assertEqual(preview["updated"], 0)
        self.assertEqual(preview["by_source"], {})
        self.assertEqual({i["photo_id"] for i in preview["items"]},
                         {u_id, d_id, t_id, c_id, f_id, s_id, unix_id})
        self.assertIsNone(self._taken_at(u_id))

        res = pix.backfill_filename_time_dates(self.conn, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (7, 7))
        self.assertEqual(res["by_source"],
                         {"filename_yymmdd_hms": 2, "filename_ddmmyyyy_hms": 1, "filename_yymmddhhmmss": 1,
                          "filename": 2, "filename_unix": 1})
        self.assertEqual(self._taken_at(u_id), "2021-02-13T16:36:53")
        self.assertEqual(self._taken_at(d_id), "2021-03-14T21:01:17")
        self.assertEqual(self._taken_at(t_id), "2018-01-31T08:15:23")
        self.assertEqual(self._taken_at(c_id), "2004-06-16T17:02:51")
        self.assertEqual(self._taken_at(f_id), "2013-06-24T18:19:02")
        self.assertEqual(self._taken_at(s_id), "2026-01-07T13:35:14")
        self.assertEqual(self._taken_at(unix_id), "2014-07-07T13:33:54")
        self.assertEqual(self._taken_at(kept_id), "2020-01-01T09:00:00")   # 덮어쓰지 않음
        for pid in (plain_id, invalid_id, future_id, missing_id, yymmdd_id, ms_id):
            self.assertIsNone(self._taken_at(pid))

        log = self.conn.execute(
            "SELECT action, photo_id, sha256, target, detail FROM photo_auto_log ORDER BY id").fetchall()
        self.assertEqual(len(log), 7)
        self.assertTrue(all(r["action"] == "exif_fill" for r in log))
        self.assertEqual(log[0]["photo_id"], u_id)
        self.assertEqual(log[0]["sha256"], u_sha)
        self.assertIn("date_source=filename_yymmdd_hms", log[0]["detail"])
        self.assertIn("2021-02-13T16:36:53", log[0]["detail"])

        hist = self.conn.execute(
            "SELECT photo_id, sha256, event_type, actor, detail FROM photo_history ORDER BY id").fetchall()
        self.assertEqual(len(hist), 7)
        self.assertEqual({r["photo_id"] for r in hist}, {u_id, d_id, t_id, c_id, f_id, s_id, unix_id})
        self.assertTrue(all(r["event_type"] == "date_changed" and r["actor"] == "자동" for r in hist))
        first = hist[0]
        self.assertEqual(first["sha256"], u_sha)
        self.assertIn("파일명에서 촬영일 자동 추정", first["detail"])
        self.assertIn("_210213_163653_425.jpg", first["detail"])
        self.assertIn("2021-02-13T16:36:53", first["detail"])

        again = pix.backfill_filename_time_dates(self.conn, now=NOW)
        self.assertEqual((again["candidates"], again["updated"]), (0, 0))   # 멱등

    def test_backfill_limit(self):
        ids = [self._add_photo(name, taken_at=None)[0]
               for name in ("_210213_163653_425.jpg", "21-03-14-21-01-17-956_deco.jpg")]
        res = pix.backfill_filename_time_dates(self.conn, limit=1, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (1, 1))
        self.assertEqual([self._taken_at(i) for i in ids], ["2021-02-13T16:36:53", None])

    def test_after_scan_fills_and_failure_does_not_raise(self):
        self._add_photo("_210213_163653_425.jpg", taken_at=None)
        self.assertEqual(pix.backfill_filename_time_after_scan(self.conn), 1)
        self.assertEqual(self.conn.execute("SELECT taken_at FROM photos").fetchone()[0], "2021-02-13T16:36:53")
        self.assertEqual(pix.backfill_filename_time_after_scan(self.conn), 0)
        with mock.patch.object(pix, "backfill_filename_time_dates",
                               side_effect=sqlite3.OperationalError("no such table: photos")):
            self.assertEqual(pix.backfill_filename_time_after_scan(sqlite3.connect(":memory:")), 0)

    def test_cli_parser_has_backfill_filename_time_dates_and_scan_hook(self):
        self.assertTrue(callable(getattr(pix, "cmd_backfill_filename_time_dates", None)))
        src = (TOOLS_DIR / "photo_index.py").read_text(encoding="utf-8")
        self.assertIn('"backfill-filename-time-dates"', src)
        self.assertIn("backfill_filename_time_dates", src)
        self.assertIn("backfill_filename_time_after_scan(conn)", src)

    def test_fill_exif_file_skips_new_pattern_name(self):
        pid, _ = self._add_photo("_210213_163653_425.jpg", taken_at=None)
        file_id = self.conn.execute("SELECT id FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()["id"]
        res = pix.fill_exif_file(self.conn, {}, file_id)
        self.assertEqual(res["status"], "skipped")
        self.assertIn("EXIF", res["reason"])

    def test_index_file_uses_taken_at_without_writing_exif(self):
        media_dir = self.root / "media"
        media_dir.mkdir()
        path = _jpeg(media_dir / "_210213_163653_425.jpg")
        photo_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                  media_dir.resolve(), 1, path)
        self.assertTrue(photo_id)
        self.assertEqual(self._taken_at(photo_id), "2021-02-13T16:36:53")
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])   # 원본 EXIF 는 그대로

        dash = _jpeg(media_dir / "21-03-14-21-01-17-956_deco.jpg", (30, 200, 90))
        dash_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                 media_dir.resolve(), 1, dash)
        self.assertEqual(self._taken_at(dash_id), "2021-03-14T21:01:17")

        # 이미 EXIF 촬영일이 있는 사진은 절대 덮어쓰지 않음
        exif_path = _jpeg(media_dir / "Untitled_31012018_081523_002.jpg", (90, 30, 200))
        pix.write_datetime_original(exif_path, "2021-01-02T03:04:05")
        exif_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                 media_dir.resolve(), 1, exif_path)
        self.assertEqual(self._taken_at(exif_id), "2021-01-02T03:04:05")


class ExifModifiedBackfillTest(unittest.TestCase):
    """EXIF DateTime(306, exif_modified_at)으로 taken_at 이 빈 사진(DSC04266 같은 리사이즈 사본)을 살리는 백필."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()

    def _add_photo(self, rel_path, taken_at=None, *, missing=0, exif_modified_at=None):
        sha = hashlib.sha256(rel_path.encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, exif_modified_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?, ?)", (sha, taken_at, exif_modified_at, pix.now_iso())).lastrowid
        name = rel_path.rsplit("/", 1)[-1]
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
            (pid, rel_path, name, missing))
        self.conn.commit()
        return int(pid), sha

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None

    def test_exif_modified_datetime_validates(self):
        self.assertEqual(pix.exif_modified_datetime("2016-05-04T19:20:02", now=NOW), "2016-05-04T19:20:02")
        self.assertEqual(pix.exif_modified_datetime("2016-05-04T19:20:02+0900", now=NOW), "2016-05-04T19:20:02")
        for bad in ("1970-01-02T01:01:47", "0000-00-00T00:00:00", "2016-05-04", "", None,
                    "not-a-date", "2099-01-01T00:00:00", "1999-12-31T23:59:59"):
            with self.subTest(value=bad):
                self.assertIsNone(pix.exif_modified_datetime(bad, now=NOW))

    def test_backfill_fills_from_exif_modified_with_history(self):
        d1, d1_sha = self._add_photo("Pictures/자동 올리기/DSC04266.JPG", taken_at=None,
                                     exif_modified_at="2016-05-04T19:20:02")
        d2, _ = self._add_photo("Pictures/자동 올리기/DSC04268.JPG", taken_at=None,
                                exif_modified_at="2016-05-04T19:20:03")
        old, _ = self._add_photo("Pictures/03년도/시리즈1/001.JPG", taken_at=None,
                                 exif_modified_at="2003-09-08T23:59:05")
        kept, _ = self._add_photo("Pictures/자동 올리기/kept.JPG", taken_at="2020-01-01T09:00:00",
                                  exif_modified_at="2016-05-04T19:20:02")
        epoch, _ = self._add_photo("Pictures/자동 올리기/DSC_0050.JPG", taken_at=None,
                                   exif_modified_at="1970-01-02T01:01:47")
        future, _ = self._add_photo("Pictures/자동 올리기/future.JPG", taken_at=None,
                                    exif_modified_at="2099-01-01T00:00:00")
        none1, _ = self._add_photo("Pictures/자동 올리기/IMG_0001.JPG", taken_at=None)
        miss, _ = self._add_photo("Pictures/자동 올리기/miss.JPG", taken_at=None, missing=1,
                                  exif_modified_at="2013-10-13T14:04:36")

        preview = pix.backfill_exif_modified_dates(self.conn, dry_run=True, now=NOW)
        self.assertEqual(preview["candidates"], 3)
        self.assertEqual(preview["skipped_invalid"], 2)   # 1970 · 미래
        self.assertEqual(preview["updated"], 0)
        self.assertIsNone(self._taken_at(d1))

        res = pix.backfill_exif_modified_dates(self.conn, now=NOW)
        self.assertEqual((res["candidates"], res["updated"], res["skipped_invalid"]), (3, 3, 2))
        self.assertEqual(self._taken_at(d1), "2016-05-04T19:20:02")
        self.assertEqual(self._taken_at(d2), "2016-05-04T19:20:03")
        self.assertEqual(self._taken_at(old), "2003-09-08T23:59:05")
        self.assertEqual(self._taken_at(kept), "2020-01-01T09:00:00")     # 덮어쓰지 않음
        for pid in (epoch, future, none1, miss):
            self.assertIsNone(self._taken_at(pid))

        log = self.conn.execute(
            "SELECT action, photo_id, sha256, detail FROM photo_auto_log ORDER BY id").fetchall()
        self.assertEqual(len(log), 3)
        self.assertEqual(log[0]["action"], "exif_fill")
        self.assertEqual(log[0]["photo_id"], d1)
        self.assertEqual(log[0]["sha256"], d1_sha)
        self.assertIn("date_source=exif_modified", log[0]["detail"])
        self.assertIn("2016-05-04T19:20:02", log[0]["detail"])

        hist = self.conn.execute(
            "SELECT photo_id, sha256, event_type, actor, detail FROM photo_history ORDER BY id").fetchall()
        self.assertEqual(len(hist), 3)
        self.assertEqual({r["photo_id"] for r in hist}, {d1, d2, old})
        self.assertTrue(all(r["event_type"] == "date_changed" and r["actor"] == "자동" for r in hist))
        self.assertIn("EXIF 수정시각(DateTime)", hist[0]["detail"])
        self.assertIn("2016-05-04T19:20:02", hist[0]["detail"])
        self.assertEqual(hist[0]["sha256"], d1_sha)

        again = pix.backfill_exif_modified_dates(self.conn, now=NOW)
        self.assertEqual((again["candidates"], again["updated"]), (0, 0))   # 멱등

    def test_backfill_limit(self):
        ids = [self._add_photo(f"Pictures/자동 올리기/{n}.JPG", taken_at=None,
                               exif_modified_at=em)[0]
               for n, em in (("a", "2016-05-04T19:20:02"), ("b", "2016-05-04T19:20:03"))]
        res = pix.backfill_exif_modified_dates(self.conn, limit=1, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (1, 1))
        self.assertEqual([self._taken_at(i) for i in ids], ["2016-05-04T19:20:02", None])

    def test_cli_parser_has_backfill_exif_modified_dates(self):
        self.assertTrue(callable(getattr(pix, "cmd_backfill_exif_modified_dates", None)))
        src = (TOOLS_DIR / "photo_index.py").read_text(encoding="utf-8")
        self.assertIn('"backfill-exif-modified-dates"', src)
        self.assertIn("backfill_exif_modified_dates", src)


if __name__ == "__main__":
    unittest.main()
