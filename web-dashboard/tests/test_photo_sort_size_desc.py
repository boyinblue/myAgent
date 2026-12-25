#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💾 사진 탭 큰 파일순(sort=size_desc) 회귀 테스트

- GET /api/photos?sort=size_desc: 살아 있는 파일(missing = 0) 중 가장 큰 파일 크기 내림차순,
  같으면 id 내림차순. 사본이 여러 개면 그중 가장 큰 살아 있는 파일을 쓰고, 사라진(missing = 1) 사본 크기는 무시합니다.
- 사본이 모두 사라진 사진은 살아 있는 크기 0 으로 뒤로 밀리고(has=missing, 관리자), 기본 목록에는 나오지 않습니다.
- 다른 정렬 옵션과 필터(type=video · has=no_date · tag · q · year/month)와 함께 정상 동작합니다.
- dashboard.html #photoSort 에 <option value="size_desc">💾 큰 파일순</option> 이 있고,
  정렬 상태 저장·복원(하루씩 보기 sortBeforeDays)에도 그대로 쓰입니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_sort_size_desc.py' -v
"""

import hashlib
import os
import re
import sys
import tempfile
import time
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


class PhotoSortSizeDescTest(unittest.TestCase):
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
        self._n = 0

    def admin(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time() + 10 ** 6

    def add_photo(self, taken_at, files, *, media_type="image", fmt="JPEG", photo_size=100,
                  first_indexed_at="2026-12-20T10:00:00+00:00", tags=()):
        """files: [(size_bytes, missing), ...] — 파일 사본마다 크기·사라짐 여부."""
        self._n += 1
        name = files[0][2] if len(files[0]) > 2 else f"p{self._n}.jpg"
        sha = hashlib.sha256(f"size-sort-{self._n}-{name}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", (sha, photo_size, fmt, media_type, taken_at, first_indexed_at)).lastrowid
            for i, f in enumerate(files):
                size, missing = f[0], f[1]
                fname = f[2] if len(f) > 2 else f"p{pid}_{i}.jpg"
                conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                    "VALUES (?, 1, ?, ?, ?, ?)", (pid, f"2026/12/p{pid}/{fname}", fname, size, missing))
            for tag in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
            conn.commit()
            return pid
        finally:
            conn.close()

    def get_photos(self, query=""):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get(f"/api/photos{('?' + query) if query else ''}",
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def ids(self, query=""):
        return [it["id"] for it in self.get_photos(query)["items"]]

    def test_orders_by_size_across_images_and_videos(self):
        img_small = self.add_photo("2026-12-01T09:00:00", [(2_000_000, 0)])
        video_big = self.add_photo("2026-12-02T09:00:00", [(5_000_000_000, 0)], media_type="video", fmt="MP4")
        img_mid = self.add_photo("2026-12-03T09:00:00", [(10_000_000, 0)])
        video_small = self.add_photo("2026-12-04T09:00:00", [(300_000_000, 0)], media_type="video", fmt="MP4")
        self.assertEqual(self.ids("sort=size_desc"), [video_big, video_small, img_mid, img_small])
        # 다른 정렬은 그대로 (최신 촬영순)
        self.assertEqual(self.ids("sort=taken_desc"), [video_small, img_mid, video_big, img_small])

    def test_uses_largest_live_copy_ignores_missing_and_ties_by_id_desc(self):
        # p.size_bytes(대표 값)가 작아도 살아 있는 사본 중 가장 큰 파일 크기로 정렬합니다
        a = self.add_photo("2026-12-01T09:00:00", [(500, 0), (9_999_999_999, 1)], photo_size=100)
        b = self.add_photo("2026-12-02T09:00:00", [(500, 0)], photo_size=100)
        c = self.add_photo("2026-12-03T09:00:00", [(100, 0), (800, 0), (50_000, 1)], photo_size=50)
        d = self.add_photo("2026-12-04T09:00:00", [(400, 0), (900_000, 1)], photo_size=900_000)
        # c(800) → b(500, 큰 id 먼저) → a(500) → d(400). 사라진 사본(9,999,999,999 · 50,000 · 900,000)은 무시
        self.assertEqual(self.ids("sort=size_desc"), [c, b, a, d])

    def test_all_missing_photo_ranks_last_with_has_missing_for_admin(self):
        live_small = self.add_photo("2026-12-01T09:00:00", [(1_000, 0)], photo_size=1_000)
        ghost = self.add_photo("2026-12-02T09:00:00", [(9_000_000_000, 1)], photo_size=9_000_000_000)
        mixed = self.add_photo("2026-12-03T09:00:00", [(2_000, 0), (9_000_000_000, 1)], photo_size=2_000)
        # 기본 목록(살아 있는 파일만)에는 ghost 가 없고, mixed 는 사라진 사본이 아니라 살아 있는 2,000 으로 정렬
        self.assertEqual(self.ids("sort=size_desc"), [mixed, live_small])
        # 관리자 has=missing: 사본이 모두 사라진 사진은 살아 있는 크기 0 → 맨 뒤
        self.admin()
        self.assertEqual(self.ids("sort=size_desc&has=missing"), [mixed, ghost])

    def test_works_with_filters(self):
        big_video = self.add_photo("2026-11-01T09:00:00", [(900_000_000, 0)], media_type="video", fmt="MP4",
                                   first_indexed_at="2026-12-01T00:00:00+00:00")
        small_video = self.add_photo("2026-12-01T09:00:00", [(50_000_000, 0)], media_type="video", fmt="MP4")
        big_photo = self.add_photo("2026-12-05T09:00:00", [(40_000_000, 0)], first_indexed_at="2026-12-24T00:00:00+00:00")
        no_date_photo = self.add_photo(None, [(7_000_000, 0)])
        tagged = self.add_photo("2026-12-06T09:00:00", [(3_000_000, 0)], tags=("가족",))
        beach = self.add_photo("2026-12-07T09:00:00", [(2_500_000, 0)])
        # 검색어 q — 파일 이름에 beach 가 든 사진
        conn = pix.connect(self.db_path)
        conn.execute("UPDATE photo_files SET file_name = 'beach_big.jpg', rel_path = '2026/12/beach_big.jpg' WHERE photo_id = ?",
                     (beach,))
        conn.commit()
        conn.close()
        self.assertEqual(self.ids("sort=size_desc&type=video"), [big_video, small_video])
        self.assertEqual(self.ids("sort=size_desc&year=2026&month=12"), [small_video, big_photo, tagged, beach])
        self.assertEqual(self.ids("sort=size_desc&has=no_date"), [no_date_photo])
        self.assertEqual(self.ids("sort=size_desc&tag=가족"), [tagged])
        self.assertEqual(self.ids("sort=size_desc&q=beach"), [beach])
        # 최근 업로드순은 등록 시각 기준 그대로
        self.assertEqual(self.ids("sort=uploaded_desc")[:1], [big_photo])

    def test_dashboard_sort_option_and_state_restore(self):
        m = re.search(r'<select id="photoSort"[^>]*>(.*?)</select>', TEMPLATE, re.S)
        self.assertIsNotNone(m)
        self.assertIn('<option value="size_desc">💾 큰 파일순</option>', m.group(1))
        # 정렬을 바꾸면 reloadPhotos() 로 sort=size_desc 가 그대로 요청 파라미터에 실립니다 (photoParams)
        params = TEMPLATE.split("function photoParams(extra = {}) {", 1)[1].split("function photoSensitiveOn()", 1)[0]
        self.assertIn("['sort', 'photoSort']", params)
        # 하루씩 보기에 들어갈 때 원래 정렬을 저장하고 나올 때 되돌리므로 size_desc 도 그대로 복원됩니다
        self.assertIn("photoState.sortBeforeDays = sortSel.value;", TEMPLATE)
        self.assertIn("if (!keepSort && photoState.sortBeforeDays !== undefined) sortSel.value = photoState.sortBeforeDays;", TEMPLATE)
        # 기본값(uploaded_desc)이 아닌 정렬은 활성 필터 개수에 셉니다
        fn = TEMPLATE.split("function activePhotoFilterCount()", 1)[1].split("function updatePhotoFilterBadge()", 1)[0]
        self.assertIn("if (sortVal && sortVal !== defaultSort && sortVal !== 'random') n += 1;", fn)


if __name__ == "__main__":
    unittest.main()
