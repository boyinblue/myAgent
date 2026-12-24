#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 오래된 사진 자동 지정 규칙 — 민감(sensitive) 대신 숨김(hidden)

- config.json 의 photo_index.hide_until_year(우선) 또는 예전 이름 sensitive_until_year(호환) 해까지 찍은
  새 사진은 스캔할 때 hidden = 1 로 지정하고 sensitive 는 건드리지 않습니다.
- 이미 photo_flags 행이 있는 사진(사람이 직접 바꾼 숨김 해제·민감·좋아요 등)은 덮어쓰지 않습니다.
- photo_history(hidden_changed, actor='자동') 와 photo_auto_log(old_mark_hidden) 에 남기고,
  예전 기록(old_mark_sensitive)의 라벨도 대시보드에서 계속 읽을 수 있습니다.
- mark-old 명령은 아직 photo_flags 행이 없는 오래된 사진만 숨김으로 지정합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_old_photo_hidden_rule.py' -v
"""

import contextlib
import io
import sys
import tempfile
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
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _jpeg(path: Path, color=(10, 20, 30)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), color).save(path, "JPEG")
    return path


class OldPhotoHiddenScanTest(unittest.TestCase):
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

    def _index(self, rel_path, cfg, *, color=(10, 20, 30)):
        path = _jpeg(self.media_root / rel_path, color)
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, {"fill_exif_dates": False, **cfg}, {"name": "SSD"},
                             self.media_root.resolve(), 1, path.resolve(), prev=None, stats=stats)
        self.assertTrue(pid)
        return pid, path, stats

    def _flags(self, sha):
        row = self.conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        return (int(row["sensitive"] or 0), int(row["hidden"] or 0)) if row else None

    def _sha(self, photo_id):
        return self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()["sha256"]

    def _auto_log(self, action):
        return self.conn.execute("SELECT * FROM photo_auto_log WHERE action = ? ORDER BY id", (action,)).fetchall()

    def _history(self, photo_id, event_type):
        return self.conn.execute("SELECT * FROM photo_history WHERE photo_id = ? AND event_type = ? ORDER BY id",
                                 (photo_id, event_type)).fetchall()

    def test_legacy_sensitive_until_year_marks_hidden_not_sensitive(self):
        cfg = {"sensitive_until_year": 2015}
        pid, _, stats = self._index("2014/20140101_old.jpg", cfg)
        sha = self._sha(pid)
        self.assertEqual(self._flags(sha), (0, 1))        # 숨김만, 민감은 아님
        self.assertEqual(stats["marked_hidden"], 1)
        self.assertEqual(stats["marked_sensitive"], 0)
        logs = self._auto_log("old_mark_hidden")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["photo_id"], pid)
        self.assertEqual(logs[0]["sha256"], sha)
        self.assertIn("2015년까지 찍은 사진이라 숨김 지정", logs[0]["detail"])
        self.assertEqual(self._auto_log("old_mark_sensitive"), [])
        hist = self._history(pid, "hidden_changed")
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["actor"], "자동")
        self.assertIn("숨김 지정 (2015년까지 찍은 사진)", hist[0]["detail"])
        self.assertEqual(self._history(pid, "sensitive_changed"), [])

        # 기준 해를 지난 사진은 건드리지 않습니다
        pid_new, _, stats_new = self._index("2023/20230101_new.jpg", cfg, color=(90, 90, 200))
        self.assertIsNone(self._flags(self._sha(pid_new)))
        self.assertEqual(stats_new["marked_hidden"], 0)
        self.assertEqual(len(self._auto_log("old_mark_hidden")), 1)

    def test_hide_until_year_takes_precedence_over_legacy_key(self):
        cfg = {"hide_until_year": 2010, "sensitive_until_year": 2020}
        pid_2014, _, stats_2014 = self._index("2014/20140101_tr.jpg", cfg)
        self.assertIsNone(self._flags(self._sha(pid_2014)))
        self.assertEqual(stats_2014["marked_hidden"], 0)
        pid_2009, _, stats_2009 = self._index("2009/20090101_tr.jpg", cfg, color=(20, 180, 20))
        self.assertEqual(self._flags(self._sha(pid_2009)), (0, 1))
        self.assertEqual(stats_2009["marked_hidden"], 1)

        # hide_until_year 를 비우면 예전 이름이 남아 있어도 적용하지 않습니다
        pid_off, _, stats_off = self._index("2014/20140102_off.jpg", {"hide_until_year": None, "sensitive_until_year": 2015},
                                            color=(180, 20, 180))
        self.assertIsNone(self._flags(self._sha(pid_off)))
        self.assertEqual(stats_off["marked_hidden"], 0)

    def test_existing_photo_flags_are_not_overwritten(self):
        cfg = {"sensitive_until_year": 2015}
        pre = {}

        def preseed(rel, color, sql, params):
            path = _jpeg(self.media_root / rel, color)
            sha = pix.sha256_file(path)
            self.conn.execute(sql, (*params, sha))
            self.conn.commit()
            pre[rel] = (sha, path)

        preseed("2014/20140101_sens.jpg", (200, 30, 30),
                "INSERT INTO photo_flags (sha256, sensitive, hidden) VALUES (?, 1, 0)", ())
        preseed("2014/20140102_unhidden.jpg", (30, 200, 30),
                "INSERT INTO photo_flags (sha256, sensitive, hidden) VALUES (?, 0, 0)", ())
        preseed("2014/20140103_liked.jpg", (30, 30, 200),
                "INSERT INTO photo_flags (sha256, liked) VALUES (?, 1)", ())

        stats = defaultdict(int)
        for rel, (sha, path) in pre.items():
            pid = pix.index_file(self.conn, {"fill_exif_dates": False, **cfg}, {"name": "SSD"},
                                 self.media_root.resolve(), 1, path.resolve(), prev=None, stats=stats)
            self.assertTrue(pid)
            self.assertEqual(self._sha(pid), sha)

        self.assertEqual(self._flags(pre["2014/20140101_sens.jpg"][0]), (1, 0))     # sensitive=1 그대로
        self.assertEqual(self._flags(pre["2014/20140102_unhidden.jpg"][0]), (0, 0))  # 수동 숨김 해제 유지
        self.assertEqual(self._flags(pre["2014/20140103_liked.jpg"][0]), (0, 0))     # 기존 행 유지
        self.assertEqual(stats["marked_hidden"], 0)
        self.assertEqual(self._auto_log("old_mark_hidden"), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_history WHERE event_type = 'hidden_changed'")
                         .fetchone()[0], 0)


class MarkOldCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = pix.connect(Path(self.tmp.name) / "photo_index.db")
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")

    def _photo(self, pid, sha, taken_at, flag_sql=None):
        self.conn.execute("INSERT INTO photos (id, sha256, taken_at, first_indexed_at) VALUES (?, ?, ?, 't')",
                          (pid, sha, taken_at))
        if flag_sql:
            self.conn.execute(flag_sql, (sha,))
        self.conn.commit()

    def _flags(self, sha):
        row = self.conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        return (int(row["sensitive"] or 0), int(row["hidden"] or 0)) if row else None

    def test_only_unset_old_photos_become_hidden_and_sensitive_is_untouched(self):
        self._photo(1, "a" * 64, "2012-05-01")
        self._photo(2, "b" * 64, "2013-05-01", "INSERT INTO photo_flags (sha256, sensitive, hidden) VALUES (?, 0, 0)")
        self._photo(3, "c" * 64, "2013-06-01", "INSERT INTO photo_flags (sha256, sensitive) VALUES (?, 1)")
        self._photo(4, "d" * 64, "2020-06-01")
        self._photo(5, "e" * 64, "2014-07-01", "INSERT INTO photo_flags (sha256, hidden) VALUES (?, 1)")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pix.cmd_mark_old(self.conn, {"sensitive_until_year": 2015}, False)   # 미리보기
        self.assertEqual(self._flags("a" * 64), None)
        self.assertIn("지정할 예정", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            pix.cmd_mark_old(self.conn, {"sensitive_until_year": 2015}, True)
        self.assertIn("숨김 사진으로 지정했습니다", out.getvalue())
        self.assertEqual(self._flags("a" * 64), (0, 1))      # 미설정 오래된 사진만 숨김
        self.assertEqual(self._flags("b" * 64), (0, 0))      # 기존 행 유지
        self.assertEqual(self._flags("c" * 64), (1, 0))      # 민감 사진 그대로
        self.assertIsNone(self._flags("d" * 64))             # 최근 사진 제외
        self.assertEqual(self._flags("e" * 64), (0, 1))


class OldMarkHiddenLabelsTest(unittest.TestCase):
    def test_auto_log_labels_and_template_keep_new_and_legacy_actions(self):
        self.assertIn("old_mark_hidden", photos.AUTO_LOG_LABELS)
        self.assertIn("숨김", photos.AUTO_LOG_LABELS["old_mark_hidden"])
        self.assertIn("old_mark_sensitive", photos.AUTO_LOG_LABELS)   # 예전 기록도 계속 읽힘
        self.assertIn('<option value="old_mark_hidden">', TEMPLATE)
        self.assertIn('<option value="old_mark_sensitive">', TEMPLATE)
        self.assertIn("old_mark_hidden: { label:", TEMPLATE)
        self.assertIn("old_mark_sensitive: { label:", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
