# -*- coding: utf-8 -*-
"""tools/drive_backup.py copy_db: 큰 DB 의 느린 복사는 성공, 정말 잠긴 DB 만 실패 (임시 폴더만 사용)."""

import itertools
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import drive_backup as drive  # noqa: E402


class CopyDbTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src, self.dest = Path(tmp.name, "src.db"), Path(tmp.name, "dest.db")
        self.write(self.src, "새 내용")

    def write(self, path, text):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE t (x)")
            conn.execute("INSERT INTO t VALUES (?)", (text,))
            conn.commit()

    def read(self, path):
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT x FROM t").fetchone()[0]

    def test_slow_copy_is_not_an_error(self):
        clock = itertools.count(0, 1000)   # 시계를 볼 때마다 1000초가 지난 것처럼
        with mock.patch.object(drive.time, "time", side_effect=lambda: next(clock)):
            drive.copy_db(self.src, self.dest)
        self.assertEqual(self.read(self.dest), "새 내용")

    def test_locked_dest_fails_and_keeps_content(self):
        self.write(self.dest, "예전 내용")
        connect = sqlite3.connect
        with closing(connect(self.dest, isolation_level=None)) as other:
            other.execute("BEGIN EXCLUSIVE")
            with mock.patch.object(drive, "DB_LOCK_WAIT", 0.3), \
                 mock.patch.object(drive.sqlite3, "connect", side_effect=lambda *a, **k: connect(*a, **{**k, "timeout": 0.05})), \
                 self.assertRaisesRegex(drive.BackupError, "계속 쓰고 있어"):
                drive.copy_db(self.src, self.dest)
            other.execute("ROLLBACK")
        self.assertEqual(self.read(self.dest), "예전 내용")


if __name__ == "__main__":
    unittest.main()
