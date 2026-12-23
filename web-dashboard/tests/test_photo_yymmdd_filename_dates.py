#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""YYMMDD 앞자리 파일 이름(230615_어쩌고.jpg) → 촬영일 날짜만(YYYY-MM-DD) 회귀 테스트

- yymmdd_filename_date: 파일 이름(경로 마지막 조각) 맨 앞 6자리 YYMMDD 만 날짜로.
  시간은 지어 붙이지 않고 날짜만 반환. 달력에 없는 날짜·미래(현재+1일 초과)는 거부.
- 우선순위: _NAME_DATETIME(날짜+시각) → 유닉스 타임스탬프 → YYMMDD(날짜만). 기존 시각 있는 파일은 덮어쓰지 않음.
- 스캔(index_file): EXIF 도 유닉스 타임스탬프도 없으면 YYMMDD 날짜만 taken_at 에 채움.
  YYMMDD 이름에는 원본 EXIF 를 쓰지 않음(00:00:00 같은 시각을 지어 넣지 않음).
- backfill_yymmdd_filename_dates: taken_at 이 빈 사진만 채움 · dry-run · 멱등 · photo_auto_log 기록.
- backfill_yymmdd_after_scan: 스캔 뒤 자동 채움, 실패해도 예외를 올리지 않음.
- 날짜만 있는 taken_at 이 필터·정렬·PHOTO_DAY_SQL·대시보드 표시에서 시간을 덧붙이지 않는지 확인.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import re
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

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

KST = pix.UNIX_FILENAME_TZ
NOW = datetime(2026, 12, 22, 1, 0, tzinfo=KST)
TEMPLATE_PATH = WEB_DASHBOARD_DIR / "templates" / "dashboard.html"


def _jpeg(path: Path, color=(10, 20, 30)):
    from PIL import Image
    Image.new("RGB", (40, 30), color).save(path, "JPEG")
    return path


class YymmddFilenameDateTest(unittest.TestCase):
    def test_matches_six_digit_date_prefix_with_separator(self):
        for name in ("230615_어쩌고 저쩌고.jpg", "230615_foo.jpg", "230615-bar.png",
                     "230615.foo.jpg", "230615 foo.jpg", "  230615_foo.jpg",
                     "2023/230615_foo.jpg", "media\\2023\\230615_foo.jpg"):
            with self.subTest(name=name):
                self.assertEqual(pix.yymmdd_filename_date(name, now=NOW), "2023-06-15")

    def test_millisecond_names_give_date_only(self):
        for name, day in (("img_20230324180337012.jpg", "2023-03-24"), ("20201023144626975.jpg", "2020-10-23"),
                          ("a/b/KakaoTalk_20160425_104122847.jpg", "2016-04-25"),
                          ("KakaoTalk_20221105_153012345_01.jpg", "2022-11-05")):
            with self.subTest(name=name):
                self.assertEqual(pix.filename_datetime_with_source(name, now=NOW), (day, "filename_ms"))
                self.assertEqual(pix.name_day(name), day)
        for name in ("img_20231324180337012.jpg", "img_20230230180337012.jpg", "img_20230324250337012.jpg",
                     "img_20300101120000000.jpg", "img_202303241803370123.jpg", "img_120230324180337012.jpg"):
            with self.subTest(name=name):
                self.assertIsNone(pix.ms_filename_date(name, now=NOW))
        # 초까지만 있는 이름은 지금처럼 시각까지 읽습니다
        self.assertEqual(pix.filename_datetime_with_source("20190823_212041.jpg", now=NOW),
                         ("2019-08-23T21:20:41", "filename"))

    def test_millisecond_name_never_writes_exif(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _jpeg(Path(tmp) / "img_20230324180337012.jpg")
            before = path.read_bytes()
            self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
            self.assertEqual(path.read_bytes(), before)

    def test_returns_date_only_without_time(self):
        value = pix.yymmdd_filename_date("230615_foo.jpg", now=NOW)
        self.assertEqual(value, "2023-06-15")
        self.assertEqual(len(value), 10)
        self.assertNotIn("T", value)
        self.assertNotIn("00:00", value)

    def test_rejects_invalid_calendar_dates_and_non_prefix_digits(self):
        rejected = [
            "991345_x.jpg",       # 월 13 — 달력에 없음
            "230230_x.jpg",       # 2월 30일 — 달력에 없음
            "230015_x.jpg",       # 월 00
            "300101_x.jpg",       # 2030-01-01 — 미래
            "230615x.jpg",        # 6자리 뒤 구분자 없음
            "IMG_230615.jpg",     # 이름 중간
            "20230615_123456.jpg",  # YYYYMMDD_HHMMSS (전체 시각 이름)
            "kakaotalk_1404707634212.jpg",   # 유닉스 타임스탬프
            "1404707634212.jpg",  # 유닉스 타임스탬프
            "no-date.jpg", "", None,
        ]
        for name in rejected:
            with self.subTest(name=name):
                self.assertIsNone(pix.yymmdd_filename_date(name, now=NOW))

    def test_future_boundary_allows_now_plus_one_day_only(self):
        self.assertEqual(pix.yymmdd_filename_date("230615_x.jpg", now=datetime(2023, 6, 14, 9, 0)), "2023-06-15")
        self.assertIsNone(pix.yymmdd_filename_date("230615_x.jpg", now=datetime(2023, 6, 13, 23, 59)))

    def test_priority_full_datetime_then_unix_then_yymmdd(self):
        self.assertEqual(pix.filename_datetime_with_source("20230615_123456.jpg"),
                         ("2023-06-15T12:34:56", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("20190823_212041.jpg"),
                         ("2019-08-23T21:20:41", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("kakaotalk_1404707634212.jpg", now=NOW),
                         ("2014-07-07T13:33:54", "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("230615_foo.jpg", now=NOW),
                         ("2023-06-15", "filename_yymmdd"))
        self.assertEqual(pix.filename_datetime_with_source("no-date-here.jpg", now=NOW), (None, None))

    def test_name_day_and_old_photo_recognize_yymmdd(self):
        self.assertEqual(pix.name_day("230615_foo.jpg"), "2023-06-15")
        self.assertEqual(pix.name_day("IMG_230615.jpg"), None)   # 중간 숫자는 날짜로 안 봄
        self.assertTrue(pix.is_old_photo(None, [("150615_foo.jpg", None)], 2015))
        self.assertFalse(pix.is_old_photo(None, [("230615_foo.jpg", None)], 2015))


class YymmddExifAndBackfillTest(unittest.TestCase):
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

    def _add_photo(self, rel_path, taken_at=None, *, missing=0, file_name=None):
        sha = hashlib.sha256(rel_path.encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
        name = file_name or rel_path.rsplit("/", 1)[-1]
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
            (pid, rel_path, name, missing))
        self.conn.commit()
        return int(pid), sha

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None

    def test_fill_exif_does_not_write_midnight_for_yymmdd_name(self):
        path = _jpeg(self.root / "230615_foo.jpg")
        self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])

    def test_fill_exif_file_skips_yymmdd_name(self):
        pid, _ = self._add_photo("230615_foo.jpg", taken_at=None)
        file_id = self.conn.execute("SELECT id FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()["id"]
        res = pix.fill_exif_file(self.conn, {}, file_id)
        self.assertEqual(res["status"], "skipped")
        self.assertIn("날짜만", res["reason"])

    def test_index_file_fills_date_only_for_yymmdd_name(self):
        media_dir = self.root / "media"
        media_dir.mkdir()
        path = _jpeg(media_dir / "230615_어쩌고 저쩌고.jpg")
        photo_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                  media_dir.resolve(), 1, path)
        self.assertTrue(photo_id)
        self.assertEqual(self._taken_at(photo_id), "2023-06-15")
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])   # 원본 EXIF 는 그대로

        # 전체 시각 이름은 기존처럼 시각까지 (YYMMDD 보다 우선)
        full = _jpeg(media_dir / "20230615_123456.jpg", (30, 200, 90))
        full_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                 media_dir.resolve(), 1, full)
        self.assertEqual(self._taken_at(full_id), "2023-06-15T12:34:56")

        # 이미 EXIF 촬영일이 있는 사진은 절대 덮어쓰지 않음
        exif_path = _jpeg(media_dir / "230615_exif.jpg", (90, 30, 200))
        pix.write_datetime_original(exif_path, "2021-01-02T03:04:05")
        exif_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                 media_dir.resolve(), 1, exif_path)
        self.assertEqual(self._taken_at(exif_id), "2021-01-02T03:04:05")

    def test_backfill_fills_only_empty_taken_at_and_logs_source(self):
        empty_id, empty_sha = self._add_photo("230615_어쩌고 저쩌고.jpg", taken_at=None)
        kept_id, _ = self._add_photo("230616_kept.jpg", taken_at="2021-01-02T03:04:05")
        plain_id, _ = self._add_photo("IMG_1234.jpg", taken_at=None)
        invalid_id, _ = self._add_photo("991345_x.jpg", taken_at=None)
        future_id, _ = self._add_photo("300101_x.jpg", taken_at=None)
        missing_id, _ = self._add_photo("230617_deleted.jpg", taken_at=None, missing=1)
        unix_id, _ = self._add_photo("kakaotalk_1404707634212.jpg", taken_at=None)

        preview = pix.backfill_yymmdd_filename_dates(self.conn, dry_run=True, now=NOW)
        self.assertEqual(preview["candidates"], 1)
        self.assertEqual(preview["updated"], 0)
        self.assertEqual(preview["items"][0]["photo_id"], empty_id)
        self.assertEqual(preview["items"][0]["taken_at"], "2023-06-15")
        self.assertEqual(preview["items"][0]["date_source"], "filename_yymmdd")
        self.assertIsNone(self._taken_at(empty_id))

        res = pix.backfill_yymmdd_filename_dates(self.conn, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (1, 1))
        self.assertEqual(self._taken_at(empty_id), "2023-06-15")
        self.assertEqual(self._taken_at(kept_id), "2021-01-02T03:04:05")   # 덮어쓰지 않음
        self.assertIsNone(self._taken_at(plain_id))
        self.assertIsNone(self._taken_at(invalid_id))
        self.assertIsNone(self._taken_at(future_id))
        self.assertIsNone(self._taken_at(missing_id))      # missing=1 제외
        self.assertIsNone(self._taken_at(unix_id))         # 유닉스 타임스탬프는 이 백필 대상이 아님

        log = self.conn.execute(
            "SELECT action, photo_id, sha256, target, detail FROM photo_auto_log ORDER BY id DESC").fetchall()
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["action"], "exif_fill")
        self.assertEqual(log[0]["photo_id"], empty_id)
        self.assertEqual(log[0]["sha256"], empty_sha)
        self.assertIn("date_source=filename_yymmdd", log[0]["detail"])
        self.assertIn("2023-06-15", log[0]["detail"])

        again = pix.backfill_yymmdd_filename_dates(self.conn, now=NOW)
        self.assertEqual((again["candidates"], again["updated"]), (0, 0))   # 멱등

    def test_backfill_fills_millisecond_names_with_date_only(self):
        """img_20230324180337012.jpg — 이름의 시각은 저장한 때라 날짜만 채웁니다."""
        img_id, _ = self._add_photo("img_20230324180337012.jpg", taken_at=None)
        kakao_id, _ = self._add_photo("KakaoTalk_20160425_104122847.jpg", taken_at=None)
        kept_id, _ = self._add_photo("img_20230404143041903.jpg", taken_at="2023-04-04T09:20:00")
        res = pix.backfill_yymmdd_filename_dates(self.conn, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (2, 2))
        self.assertEqual({i["date_source"] for i in res["items"]}, {"filename_ms"})
        self.assertEqual([self._taken_at(i) for i in (img_id, kakao_id, kept_id)],
                         ["2023-03-24", "2016-04-25", "2023-04-04T09:20:00"])

    def test_backfill_limit(self):
        ids = [self._add_photo(f"{name}.jpg", taken_at=None)[0] for name in ("230615_a", "230616_b")]
        res = pix.backfill_yymmdd_filename_dates(self.conn, limit=1, now=NOW)
        self.assertEqual((res["candidates"], res["updated"]), (1, 1))
        self.assertEqual([self._taken_at(i) for i in ids], ["2023-06-15", None])

    def test_after_scan_fills_and_failure_does_not_raise(self):
        self._add_photo("230615_foo.jpg", taken_at=None)
        self.assertEqual(pix.backfill_yymmdd_after_scan(self.conn), 1)
        self.assertEqual(self.conn.execute("SELECT taken_at FROM photos").fetchone()[0], "2023-06-15")
        self.assertEqual(pix.backfill_yymmdd_after_scan(self.conn), 0)
        with mock.patch.object(pix, "backfill_yymmdd_filename_dates",
                               side_effect=sqlite3.OperationalError("no such table: photos")):
            self.assertEqual(pix.backfill_yymmdd_after_scan(sqlite3.connect(":memory:")), 0)

    def test_cli_parser_has_backfill_yymmdd_dates_and_scan_hook(self):
        self.assertTrue(callable(getattr(pix, "cmd_backfill_yymmdd_dates", None)))
        src = (TOOLS_DIR / "photo_index.py").read_text(encoding="utf-8")
        self.assertIn('"backfill-yymmdd-dates"', src)
        self.assertIn("backfill_yymmdd_filename_dates", src)
        self.assertIn("backfill_yymmdd_after_scan(conn)", src)

    def test_date_only_taken_at_works_for_day_extraction_and_filters(self):
        pid, _ = self._add_photo("230615_foo.jpg", taken_at="2023-06-15")
        pix.register_functions(self.conn)
        row = self.conn.execute(
            f"SELECT {pix.PHOTO_DAY_SQL} AS day, substr(taken_at, 1, 4) AS y, substr(taken_at, 6, 2) AS m, "
            "substr(taken_at, 1, 7) AS ym, substr(taken_at, 6, 5) AS md FROM photos p WHERE p.id = ?",
            (pid,)).fetchone()
        self.assertEqual((row["day"], row["y"], row["m"], row["ym"], row["md"]),
                         ("2023-06-15", "2023", "06", "2023-06", "06-15"))
        # 'N년 전 오늘' 조건 substr(taken_at, 6, 5) = '06-15' 도 날짜만 값에서 그대로 맞음
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photos WHERE substr(taken_at, 6, 5) = '06-15'").fetchone()[0], 1)

    def test_clean_taken_at_keeps_date_only(self):
        import photos
        self.assertEqual(photos._clean_taken_at("2023-06-15"), "2023-06-15")
        self.assertEqual(photos._clean_taken_at("2023-06-15T13:05"), "2023-06-15T13:05:00")
        self.assertIsNone(photos._clean_taken_at(None))


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class FormatTakenAtDateOnlyJsTest(unittest.TestCase):
    def test_format_taken_at_date_only_does_not_add_time(self):
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        m = re.search(r"function formatTakenAt\(takenAt\) \{.*?\n  \}", template, flags=re.S)
        self.assertIsNotNone(m)
        ctx = quickjs.Context()
        ctx.eval(m.group(0))
        self.assertEqual(ctx.eval("formatTakenAt('2023-06-15')"), "2023-06-15")
        self.assertEqual(ctx.eval("formatTakenAt('2023-06-15T13:05:09')"), "2023-06-15 13:05:09")


if __name__ == "__main__":
    unittest.main()
