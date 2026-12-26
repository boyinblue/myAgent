#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""매체 밖 아카이브(MyPassport 등)로 옮긴 원본을 가리키는 심볼릭 링크 읽기 허용 테스트

- config.json photo_index.linked_roots 에 적은 루트 안으로 resolve 되는 심볼릭 링크만 원본으로 인정합니다.
- linked_roots 밖을 가리키는 링크, 깨진 링크, ../ 경로 탈출은 거부합니다 (None).
- 매체 안 실제 파일은 linked_roots 설정과 무관하게 그대로 동작합니다.

실행: cd web-dashboard && python3 -m unittest tests.test_photo_linked_roots -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photos  # noqa: E402


class LinkedRootsMediaPathTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "ssd"
        self.archive = base / "mypassport" / "Videos"
        self.other = base / "secret"
        self.root.mkdir(parents=True)
        self.archive.mkdir(parents=True)
        self.other.mkdir(parents=True)
        (self.archive / "big.mp4").write_bytes(b"video-bytes")
        (self.other / "key.txt").write_text("secret", encoding="utf-8")
        (self.root / "Pictures").mkdir()
        os.symlink(self.archive / "big.mp4", self.root / "Pictures" / "big.mp4")
        os.symlink(self.other / "key.txt", self.root / "Pictures" / "escape.mp4")
        os.symlink(self.archive / "missing.mp4", self.root / "Pictures" / "broken.mp4")
        (self.root / "Pictures" / "plain.jpg").write_text("plain", encoding="utf-8")
        self.cfg = {"linked_roots": [str(self.archive)]}

    def test_allowed_symlink_into_linked_root(self):
        path = photos._media_file_path(self.root, "Pictures/big.mp4", self.cfg)
        self.assertEqual(path, (self.archive / "big.mp4").resolve())

    def test_symlink_outside_linked_roots_is_rejected(self):
        self.assertIsNone(photos._media_file_path(self.root, "Pictures/escape.mp4", self.cfg))

    def test_allowed_symlink_rejected_without_config(self):
        self.assertIsNone(photos._media_file_path(self.root, "Pictures/big.mp4", {}))
        self.assertIsNone(photos._media_file_path(self.root, "Pictures/big.mp4", {"linked_roots": []}))

    def test_broken_symlink_is_rejected(self):
        self.assertIsNone(photos._media_file_path(self.root, "Pictures/broken.mp4", self.cfg))

    def test_plain_file_inside_media_root(self):
        self.assertEqual(photos._media_file_path(self.root, "Pictures/plain.jpg", self.cfg),
                         (self.root / "Pictures" / "plain.jpg").resolve())

    def test_traversal_is_rejected(self):
        self.assertIsNone(photos._media_file_path(self.root, "../mypassport/Videos/big.mp4", self.cfg))
        self.assertIsNone(photos._media_file_path(self.root, "/etc/passwd", self.cfg))

    def test_source_path_uses_linked_root(self):
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [{"rel_path": "Pictures/big.mp4"}]
        with mock.patch.object(photos.pix, "awake_first", side_effect=lambda files, media: files), \
             mock.patch.object(photos, "_media_root", return_value=self.root.resolve()):
            self.assertEqual(photos._source_path(conn, self.cfg, 1), (self.archive / "big.mp4").resolve())
            self.assertIsNone(photos._source_path(conn, {}, 1))


if __name__ == "__main__":
    unittest.main()
