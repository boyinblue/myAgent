#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""카카오톡 등 유닉스 타임스탬프 파일 이름 → 촬영일(KST) 인식 회귀 테스트

- 13자리 밀리초(kakaotalk_1404707634212.jpg) · 10자리 초(1404707634_1.jpg)를 KST(UTC+9) 시각으로.
- 안전 범위: 2010-01-01 00:00:00 KST ~ 현재 시각+1일 — 범위 밖 숫자 ID·1970년은 거부.
- 기존 파일 이름 날짜(20190823_212041 등)는 그대로 filename 출처.
- 유닉스 타임스탬프 이름은 받은·저장한 시각일 수 있어 원본 EXIF 에는 절대 쓰지 않고 DB taken_at 추정값으로만 남깁니다.
  (_fill_exif_before_hash · fill_exif_file 멈춤, index_file 은 DB taken_at 만 채움)
- 이미 EXIF 촬영일이 있는 사진은 절대 덮어쓰지 않습니다 (_fill_exif_before_hash·backfill 모두).
- backfill_unix_filename_dates(conn): taken_at 이 비어 있는 카톡 사진의 DB 촬영일을 채우고
  photo_auto_log 에 date_source=filename_unix 로 기록, 두 번째 실행은 멱등(0).
- name_day·is_old_photo 도 KST 유닉스 날짜를 인식.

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
NOW = datetime(2026, 12, 21, 1, 0, tzinfo=KST)
MS_NAME = "kakaotalk_1404707634212.jpg"       # 2014-07-07 13:33:54 KST
EXPECTED = "2014-07-07T13:33:54"


class UnixFilenameDatetimeTest(unittest.TestCase):
    def test_13_digit_milliseconds_with_prefix_suffix_or_alone(self):
        for name in (MS_NAME, "1404707634212.jpg", "photo_1404707634212_edit.png",
                     "IMG-1404707634212.JPG", "kakaotalk_1404707634212"):
            with self.subTest(name=name):
                self.assertEqual(pix.unix_filename_datetime(name, now=NOW), EXPECTED)

    def test_10_digit_seconds_with_suffix_or_alone(self):
        for name in ("kakaotalk_1404707634.jpg", "1404707634.jpg", "1404707634_1.jpg",
                     "1404707634-2.png"):
            with self.subTest(name=name):
                self.assertEqual(pix.unix_filename_datetime(name, now=NOW), EXPECTED)

    def test_kst_conversion_crosses_utc_date(self):
        # 2014-07-06 16:00 UTC = 2014-07-07 01:00 KST
        self.assertEqual(pix.unix_filename_datetime("kakaotalk_1404662400.jpg", now=NOW),
                         "2014-07-07T01:00:00")
        self.assertEqual(pix.name_day("kakaotalk_1404662400.jpg"), "2014-07-07")

    def test_rejects_out_of_range_and_wrong_length_numbers(self):
        rejected = [
            "1000000000.jpg", "1234567890.jpg", "1000000000000.jpg",   # 2010년 이전 (2001·2009)
            "140470763.jpg", "14047076342.jpg", "140470763421.jpg",    # 9·11·12자리
            "14047076342120.jpg", "11404707634212.jpg",               # 14자리·앞자리 추가
            "9999999999999.jpg", "IMG_123456.jpg", "0000000001.jpg",  # 먼 미래·일반 숫자
        ]
        for name in rejected:
            with self.subTest(name=name):
                self.assertIsNone(pix.unix_filename_datetime(name, now=NOW))

    def test_range_boundaries(self):
        min_ok = int(datetime(2010, 1, 1, 0, 0, 0, tzinfo=KST).timestamp())      # 1262271600
        self.assertEqual(pix.unix_filename_datetime(f"{min_ok}.jpg", now=NOW), "2010-01-01T00:00:00")
        self.assertIsNone(pix.unix_filename_datetime(f"{min_ok - 1}.jpg", now=NOW))
        plus_one_day = int((NOW.replace(microsecond=0)).timestamp()) + 86400
        self.assertEqual(pix.unix_filename_datetime(f"{plus_one_day}.jpg", now=NOW),
                         "2026-12-22T01:00:00")
        self.assertIsNone(pix.unix_filename_datetime(f"{plus_one_day + 1}.jpg", now=NOW))

    def test_existing_filename_date_keeps_filename_source(self):
        self.assertEqual(pix.filename_datetime_with_source("20190823_212041.jpg"),
                         ("2019-08-23T21:20:41", "filename"))
        self.assertEqual(pix.filename_datetime_with_source("kakaotalk_1404707634212.jpg", now=NOW),
                         (EXPECTED, "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("1404707634_1.jpg", now=NOW),
                         (EXPECTED, "filename_unix"))
        self.assertEqual(pix.filename_datetime_with_source("no-date-here.jpg", now=NOW), (None, None))
        self.assertEqual(pix._name_datetime("kakaotalk_1404707634212.jpg", now=NOW), EXPECTED)

    def test_name_day_and_is_old_photo_use_unix_kst(self):
        self.assertEqual(pix.name_day("kakaotalk_1404707634212.jpg"), "2014-07-07")
        self.assertEqual(pix.name_day("1404707634_1.jpg"), "2014-07-07")
        self.assertIsNone(pix.name_day("1234567890.jpg"))         # 2009 — 범위 밖
        self.assertTrue(pix.is_old_photo(None, [("2014/kakaotalk_1404707634212.jpg", None)], 2015))
        self.assertFalse(pix.is_old_photo(None, [("2014/1404707634_1.jpg", None)], 2013))


class UnixFilenameExifAndBackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.log_path = self.root / "photo_auto.log"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.log_path)
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        self.conn.commit()

    def _jpeg(self, name, *, exif_taken=None):
        from PIL import Image
        path = self.root / name
        Image.new("RGB", (40, 30), (10, 20, 30)).save(path, "JPEG")
        if exif_taken:
            pix.write_datetime_original(path, exif_taken)
        return path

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

    def test_fill_exif_before_hash_does_not_write_exif_for_unix_name(self):
        # 카카오톡 파일 이름의 유닉스 타임스탬프는 받은·저장한 시각일 수 있어 원본 EXIF 를 건드리지 않습니다
        for name in (MS_NAME, "1404707634_1.jpg", "1434865622435.jpeg"):
            with self.subTest(name=name):
                path = self._jpeg(name)
                before = path.read_bytes()
                self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
                self.assertEqual(path.read_bytes(), before)
                self.assertIsNone(pix.exif_taken_at(path)["taken_at"])

    def test_fill_exif_file_skips_unix_name(self):
        pid, _ = self._add_photo("KakaoTalk/1404707634212.jpg", taken_at=None, file_name=MS_NAME)
        file_id = self.conn.execute("SELECT id FROM photo_files WHERE photo_id = ?", (pid,)).fetchone()["id"]
        res = pix.fill_exif_file(self.conn, {}, file_id)
        self.assertEqual(res["status"], "skipped")
        self.assertIn("EXIF", res["reason"])

    def test_index_file_fills_db_taken_at_without_writing_exif_for_unix_name(self):
        from PIL import Image
        media_dir = self.root / "media"
        media_dir.mkdir()
        path = media_dir / MS_NAME
        Image.new("RGB", (40, 30), (10, 20, 30)).save(path, "JPEG")
        before = path.read_bytes()
        photo_id = pix.index_file(self.conn, {"fill_exif_dates": True}, {"name": "SSD"},
                                  media_dir.resolve(), 1, path)
        self.assertTrue(photo_id)
        self.assertEqual(self._taken_at(photo_id), EXPECTED)     # DB taken_at 추정값만
        self.assertEqual(path.read_bytes(), before)                # 원본 파일·EXIF 는 그대로
        self.assertIsNone(pix.exif_taken_at(path)["taken_at"])

    def test_fill_exif_before_hash_never_overwrites_existing_exif(self):
        path = self._jpeg("1404707634_1.jpg", exif_taken="2012-05-06T07:08:09")
        self.assertIsNone(pix._fill_exif_before_hash(path, ".jpg"))
        self.assertEqual(pix.exif_taken_at(path)["taken_at"], "2012-05-06T07:08:09")

    def test_fill_exif_before_hash_honours_db_taken_at_and_ignores_non_unix(self):
        p1 = self._jpeg("photo_1404707634212.jpg")
        self.assertIsNone(pix._fill_exif_before_hash(p1, ".jpg", db_taken_at="2011-01-02T03:04:05"))
        self.assertIsNone(pix.exif_taken_at(p1)["taken_at"])
        p2 = self._jpeg("IMG_123456.jpg")
        self.assertIsNone(pix._fill_exif_before_hash(p2, ".jpg"))
        self.assertIsNone(pix.exif_taken_at(p2)["taken_at"])

    def test_backfill_fills_only_empty_taken_at_and_logs_source(self):
        empty_id, empty_sha = self._add_photo("KakaoTalk/1404707634212.jpg", taken_at=None,
                                               file_name=MS_NAME)
        kept_id, _ = self._add_photo("KakaoTalk/1404707634_1.jpg", taken_at="2012-05-06T07:08:09",
                                      file_name="1404707634_1.jpg")
        plain_id, _ = self._add_photo("Camera/IMG_1234.jpg", taken_at=None)
        old_id, _ = self._add_photo("KakaoTalk/1234567890.jpg", taken_at=None)     # 2009 — 범위 밖
        missing_id, _ = self._add_photo("KakaoTalk/1404707634212_copy.jpg", taken_at=None,
                                         missing=1, file_name=MS_NAME)

        # 미리보기는 아무것도 바꾸지 않습니다
        preview = pix.backfill_unix_filename_dates(self.conn, dry_run=True, now=NOW)
        self.assertEqual(preview["candidates"], 1)
        self.assertEqual(preview["updated"], 0)
        self.assertEqual(preview["items"][0]["photo_id"], empty_id)
        self.assertEqual(preview["items"][0]["date_source"], "filename_unix")
        self.assertIsNone(self._taken_at(empty_id))

        res = pix.backfill_unix_filename_dates(self.conn, now=NOW)
        self.assertEqual(res["candidates"], 1)
        self.assertEqual(res["updated"], 1)
        self.assertEqual(self._taken_at(empty_id), EXPECTED)
        # 이미 촬영일이 있는 사진은 절대 덮어쓰지 않습니다
        self.assertEqual(self._taken_at(kept_id), "2012-05-06T07:08:09")
        self.assertIsNone(self._taken_at(plain_id))
        self.assertIsNone(self._taken_at(old_id))          # 범위 밖
        self.assertIsNone(self._taken_at(missing_id))      # missing=1 제외

        log = self.conn.execute(
            "SELECT action, photo_id, sha256, target, detail FROM photo_auto_log ORDER BY id DESC").fetchall()
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["action"], "exif_fill")
        self.assertEqual(log[0]["photo_id"], empty_id)
        self.assertEqual(log[0]["sha256"], empty_sha)
        self.assertIn("date_source=filename_unix", log[0]["detail"])
        self.assertIn(EXPECTED, log[0]["detail"])

        # 두 번째 실행은 멱등 — 이미 채워진 사진은 후보에서 빠집니다
        again = pix.backfill_unix_filename_dates(self.conn, now=NOW)
        self.assertEqual((again["candidates"], again["updated"]), (0, 0))

    def test_backfill_limit_and_no_db_commit_changes_existing(self):
        ids = [self._add_photo(f"KakaoTalk/{name}.jpg", taken_at=None)[0]
               for name in ("1404707634", "1404707634212")]
        res = pix.backfill_unix_filename_dates(self.conn, limit=1, now=NOW)
        self.assertEqual(res["candidates"], 1)
        self.assertEqual(res["updated"], 1)
        self.assertEqual([self._taken_at(i) for i in ids], [EXPECTED, None])

    def test_cli_parser_has_backfill_unix_dates(self):
        # argparse 에 하위 명령이 등록돼 있고 함수가 있다
        self.assertTrue(callable(getattr(pix, "cmd_backfill_unix_dates", None)))
        src = (TOOLS_DIR / "photo_index.py").read_text(encoding="utf-8")
        self.assertIn('"backfill-unix-dates"', src)
        self.assertIn("backfill_unix_filename_dates", src)

    def _taken_at(self, photo_id):
        row = self.conn.execute("SELECT taken_at FROM photos WHERE id = ?", (photo_id,)).fetchone()
        return row["taken_at"] if row else None


if __name__ == "__main__":
    unittest.main()
