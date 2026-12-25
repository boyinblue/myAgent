#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⬆️ 사진 탭 기본 정렬 '최근 업로드순' 회귀 테스트

- GET /api/photos (sort 없음) 기본 정렬 = 최근 업로드순(uploaded_desc):
  first_indexed_at(보관함에 처음 등록된 시각) 내림차순, 같으면 id 내림차순.
- ?sort=uploaded_desc 도 같은 순서. 촬영순(빈 값 · taken_asc) · 파일명순은 그대로 동작.
- dashboard.html: #photoSort 기본 선택이 uploaded_desc, 필터 초기화·필터 개수 기본값도 uploaded_desc.

실행: cd web-dashboard && python3 -m unittest tests.test_photo_default_sort -v
"""

import hashlib
import os
import re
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

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoDefaultSortApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def add_photo(self, taken_at, indexed_at, file_name):
        sha = hashlib.sha256(f"default-sort-{taken_at}-{indexed_at}-{file_name}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, indexed_at)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/p{pid}/{file_name}", file_name))
            conn.commit()
            return pid
        finally:
            conn.close()

    def get_photos(self, query=""):
        env = {"DASHBOARD_LOCAL_MODE": "1"}
        with mock.patch.dict(os.environ, env):
            resp = self.client.get(f"/api/photos{('?' + query) if query else ''}",
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def ids(self, data):
        return [it["id"] for it in data["items"]]

    def test_default_api_sort_is_recently_uploaded(self):
        # 촬영일과 등록(업로드) 시각을 일부러 어긋나게 넣습니다
        taken_newest = self.add_photo("2026-12-20T10:00:00", "2026-12-10T01:00:00+00:00", "taken_newest.jpg")
        uploaded_newest = self.add_photo("2021-01-01T10:00:00", "2026-12-24T11:11:11+00:00", "uploaded_newest.jpg")
        uploaded_mid = self.add_photo("2022-05-05T10:00:00", "2026-12-15T09:00:00+00:00", "uploaded_mid.jpg")
        uploaded_old = self.add_photo("2025-01-01T10:00:00", "2026-12-13T00:00:00+00:00", "uploaded_old.jpg")

        expected_uploaded = [uploaded_newest, uploaded_mid, uploaded_old, taken_newest]
        self.assertEqual(self.ids(self.get_photos("")), expected_uploaded)
        self.assertEqual(self.ids(self.get_photos("sort=uploaded_desc")), expected_uploaded)

        # 최신 촬영순(taken_desc)·올드된 촬영순·파일명순은 그대로 남아 있습니다
        self.assertEqual(self.ids(self.get_photos("sort=taken_desc")), [taken_newest, uploaded_old, uploaded_mid, uploaded_newest])
        self.assertEqual(self.ids(self.get_photos("sort=taken_asc")),
                         list(reversed(self.ids(self.get_photos("sort=taken_desc")))))
        self.assertEqual([it["file_name"] for it in self.get_photos("sort=name_asc")["items"]],
                         ["taken_newest.jpg", "uploaded_mid.jpg", "uploaded_newest.jpg", "uploaded_old.jpg"])

    def test_tie_breaks_by_id_desc_and_missing_first_indexed_falls_back(self):
        a = self.add_photo("2024-01-01T10:00:00", "2026-12-20T10:00:00+00:00", "a.jpg")
        b = self.add_photo("2024-01-02T10:00:00", "2026-12-20T10:00:00+00:00", "b.jpg")   # 같은 시각 → 나중 id 먼저
        self.assertEqual(self.ids(self.get_photos("")), [b, a])
        # first_indexed_at 이 비어 있는 옛 행은 뒤로 밀립니다
        conn = pix.connect(self.db_path)
        conn.execute("UPDATE photos SET first_indexed_at = NULL WHERE id = ?", (b,))
        conn.commit()
        conn.close()
        self.assertEqual(self.ids(self.get_photos("")), [a, b])

    def test_dashboard_default_sort_option_and_helpers(self):
        m = re.search(r'<select id="photoSort"[^>]*>(.*?)</select>', TEMPLATE, re.S)
        self.assertIsNotNone(m)
        select_html = m.group(1)
        self.assertIn('<option value="uploaded_desc" selected>⬆️ 최근 업로드순</option>', select_html)
        # 기존 정렬 옵션들은 그대로
        for opt in ('<option value="random">', '<option value="weight">', '<option value="updated">',
                    '<option value="taken_desc">최신 촬영순</option>', '<option value="taken_asc">오래된 촬영순</option>',
                    '<option value="size_desc">💾 큰 파일순</option>', '<option value="name_asc">',
                    '<option value="name_desc">'):
            self.assertIn(opt, select_html, opt)
        # 필터 초기화는 일반 목록에서 최근 업로드순, 하루씩 보기에서 오래된 촬영순
        self.assertIn("document.getElementById('photoSort').value = photoState.mode === 'days' ? 'taken_asc' : 'uploaded_desc';",
                      TEMPLATE)
        # 기본 정렬은 필터 개수에 세지 않습니다
        fn = TEMPLATE.split("function activePhotoFilterCount()", 1)[1].split("function updatePhotoFilterBadge()", 1)[0]
        self.assertIn("const defaultSort = photoState.mode === 'days' ? 'taken_asc' : 'uploaded_desc';", fn)
        self.assertIn("if (sortVal && sortVal !== defaultSort && sortVal !== 'random') n += 1;", fn)


if __name__ == "__main__":
    unittest.main()
