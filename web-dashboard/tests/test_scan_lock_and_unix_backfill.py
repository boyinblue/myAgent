#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""스캔 중 DB 잠김 재시도(index_file_retry)와 스캔 뒤 유닉스 타임스탬프 촬영일 자동 백필 회귀 테스트

- 파일 하나를 넣다 database is locked 가 나면 그 파일만 되돌리고 다시 시도 → 스캔이 멈추지 않음.
- 되돌린 시도의 stats 는 원래대로 (새 사진 수가 두 번 세지지 않음).
- 잠김이 아닌 오류·재시도 소진은 그대로 올림.
- backfill_unix_after_scan: 촬영일 빈 카톡 사진을 채우고, 실패해도 예외를 올리지 않음.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import sqlite3
import sys
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_index as pix  # noqa: E402


class FakeConn:
    def __init__(self):
        self.in_transaction = True
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1
        self.in_transaction = False


class IndexFileRetryTest(unittest.TestCase):
    def call(self, side_effect, delays=(0.1, 0.2)):
        conn, stats, sleeps = FakeConn(), defaultdict(int), []
        with mock.patch.object(pix, "index_file", side_effect=side_effect) as idx:
            try:
                res = pix.index_file_retry(conn, {}, {"name": "SSD"}, "/r", 1, "/r/a.jpg", stats=stats,
                                           delays=delays, sleep_fn=sleeps.append)
            except Exception as exc:  # noqa: BLE001
                res = exc
        return res, conn, stats, sleeps, idx

    def test_retries_locked_then_succeeds_and_restores_stats(self):
        calls = []

        def effect(conn, cfg, m, root, media_id, path, prev=None, stats=None):
            calls.append(1)
            stats["new_photos"] += 1
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return 42

        res, conn, stats, sleeps, _ = self.call(effect)
        self.assertEqual(res, 42)
        self.assertEqual(stats["new_photos"], 1)       # 실패한 시도의 +1 은 되돌림
        self.assertEqual(sleeps, [0.1])
        self.assertEqual(conn.rollbacks, 1)

    def test_non_lock_error_is_raised_immediately(self):
        res, _, _, sleeps, idx = self.call(sqlite3.OperationalError("no such table: photos"))
        self.assertIsInstance(res, sqlite3.OperationalError)
        self.assertEqual(sleeps, [])
        self.assertEqual(idx.call_count, 1)

    def test_gives_up_after_all_delays(self):
        res, _, _, sleeps, idx = self.call(sqlite3.OperationalError("database is locked"))
        self.assertIsInstance(res, sqlite3.OperationalError)
        self.assertEqual(sleeps, [0.1, 0.2])
        self.assertEqual(idx.call_count, 3)


class BackfillAfterScanTest(unittest.TestCase):
    def test_reports_updated_count(self):
        with mock.patch.object(pix, "backfill_unix_filename_dates",
                               return_value={"candidates": 2, "updated": 2, "items": []}):
            self.assertEqual(pix.backfill_unix_after_scan(sqlite3.connect(":memory:")), 2)

    def test_failure_does_not_raise(self):
        with mock.patch.object(pix, "backfill_unix_filename_dates",
                               side_effect=sqlite3.OperationalError("no such table: photos")):
            self.assertEqual(pix.backfill_unix_after_scan(sqlite3.connect(":memory:")), 0)

    def test_real_db_fills_kakao_name(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            conn = pix.connect(Path(d) / "t.db")
            conn.execute("INSERT INTO media (name) VALUES ('SSD')")
            conn.execute("INSERT INTO photos (sha256, size_bytes) VALUES ('abc', 1)")
            conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, size_bytes)
                            VALUES (1, 1, 'k/kakaotalk_1404707634212.jpg', 'kakaotalk_1404707634212.jpg', '.jpg', 1)""")
            conn.commit()
            self.assertEqual(pix.backfill_unix_after_scan(conn), 1)
            self.assertEqual(conn.execute("SELECT taken_at FROM photos").fetchone()[0], "2014-07-07T13:33:54")
            self.assertEqual(pix.backfill_unix_after_scan(conn), 0)   # 두 번째는 멱등
            conn.close()


if __name__ == "__main__":
    unittest.main()
