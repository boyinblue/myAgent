#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 상세보기 이전/다음 — 촬영일(taken_at) 시간순 이웃 API 회귀 테스트

`/api/photos/<id>/neighbors` 는 지금 목록의 필터를 그대로 받아 촬영 시간순으로 이웃한 사진을 돌려줍니다.
(섞어서·선호순·최근 업데이트순 같은 시간순이 아닌 목록, 'N년 전 오늘'처럼 시간이 떨어진 목록에서도
 다음/이전이 시간 연속성을 지키게 하는 데 씁니다.)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402


class PhotoNeighborsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        # 일부러 id 순서와 촬영 시각 순서를 어긋나게 넣습니다
        self.c = self.add_photo("2026-12-18T11:00:00", tags=["가족"], file_name="C.JPG")
        self.a = self.add_photo("2026-12-18T09:00:00", tags=["가족"], file_name="A.JPG")
        self.b = self.add_photo("2026-12-18T10:00:00", tags=["여행"], file_name="B.JPG")
        self.other_day = self.add_photo("2025-05-05T12:00:00", tags=["가족"], file_name="OLD.JPG")
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def add_photo(self, taken_at, *, tags=(), file_name=None, caption=None, sensitive=False, missing=0):
        sha = hashlib.sha256(f"neighbors-{taken_at}-{file_name}-{len(tags)}".encode()).hexdigest()
        # 같은 taken_at 으로 여러 장을 넣을 수 있게 파일 이름까지 해시에 넣습니다
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            fname = file_name or f"IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, f"2026/12/{fname}", fname, missing))
            if caption:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'm', ?, ?)",
                             (sha, caption, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True, sensitive=False):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            if sensitive:
                sess["sensitive_until"] = time.time() + 600
            else:
                sess.pop("sensitive_until", None)

    def call(self, path, local=True):
        env = {"DASHBOARD_LOCAL_MODE": "1" if local else "0"}
        with mock.patch.dict(os.environ, env):
            return self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def nb(self, photo_id, query=""):
        resp = self.call(f"/api/photos/{photo_id}/neighbors{('?' + query) if query else ''}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    # ---- 방향·인접성 ----

    def test_ascending_neighbors_are_time_adjacent(self):
        # 화면 순서가 아니라 촬영 시각 순서: OLD(2025) → A(09:00) → B(10:00) → C(11:00)
        mid = self.nb(self.b, "order=asc")
        self.assertEqual(mid["prev"]["id"], self.a)
        self.assertEqual(mid["next"]["id"], self.c)
        self.assertTrue(mid["in_scope"])

        first = self.nb(self.other_day, "order=asc")
        self.assertIsNone(first["prev"])
        self.assertEqual(first["next"]["id"], self.a)

        last = self.nb(self.c, "order=asc")
        self.assertEqual(last["prev"]["id"], self.b)
        self.assertIsNone(last["next"])

    def test_descending_order_reverses_direction(self):
        mid = self.nb(self.b, "order=desc")
        self.assertEqual(mid["order"], "desc")
        self.assertEqual(mid["prev"]["id"], self.c)   # 더 최신
        self.assertEqual(mid["next"]["id"], self.a)   # 더 오래됨
        newest = self.nb(self.c, "order=desc")
        self.assertIsNone(newest["prev"])
        self.assertEqual(newest["next"]["id"], self.b)

    # ---- 상세보기 아래 미리보기 줄 (이전 2장 · 현재 · 다음 2장) ----

    def strip(self, photo_id, query=""):
        d = self.nb(photo_id, query)
        self.assertEqual(d["current"]["id"], photo_id)
        self.assertEqual(d["prev"], d["prev_items"][0] if d["prev_items"] else None)
        self.assertEqual(d["next"], d["next_items"][0] if d["next_items"] else None)
        return [i["id"] for i in d["prev_items"]], [i["id"] for i in d["next_items"]]

    def test_strip_items_are_two_nearest_first(self):
        self.assertEqual(self.strip(self.b, "order=asc"), ([self.a, self.other_day], [self.c]))
        self.assertEqual(self.strip(self.b, "order=desc"), ([self.c], [self.a, self.other_day]))
        self.assertEqual(self.strip(self.other_day, "order=asc"), ([], [self.a, self.b]))   # 최대 2장

    def test_strip_items_cross_into_undated_photos(self):
        u1 = self.add_photo(None, file_name="U1.JPG")
        u2 = self.add_photo(None, file_name="U2.JPG")
        self.assertEqual(self.strip(self.c, "order=asc")[1], [u1, u2])
        self.assertEqual(self.strip(u1, "order=asc"), ([self.c, self.b], [u2]))
        self.assertEqual(self.strip(u2, "order=asc"), ([u1, self.c], []))
        self.assertEqual(self.strip(u1, "order=desc"), ([u2, self.other_day], []))

    def test_default_order_is_ascending(self):
        mid = self.nb(self.b)
        self.assertEqual(mid["order"], "asc")
        self.assertEqual(mid["next"]["id"], self.c)

    def test_same_taken_at_breaks_tie_by_id(self):
        x = self.add_photo("2026-12-18T10:00:00", file_name="X.JPG")
        y = self.add_photo("2026-12-18T10:00:00", file_name="Y.JPG")
        # 같은 시각이면 id 오름차순: B → X → Y → C
        self.assertEqual(self.nb(self.b, "order=asc")["next"]["id"], x)
        self.assertEqual(self.nb(x, "order=asc")["next"]["id"], y)
        self.assertEqual(self.nb(y, "order=asc")["next"]["id"], self.c)
        self.assertEqual(self.nb(y, "order=desc")["next"]["id"], x)

    # ---- 필터 존중 ----

    def test_filters_are_respected(self):
        # 가족 태그만: OLD → A → C
        data = self.nb(self.a, "tag=가족&order=asc")
        self.assertEqual(data["prev"]["id"], self.other_day)
        self.assertEqual(data["next"]["id"], self.c)   # B(여행)는 건너뜀

        # 2026년만: A → B → C
        data = self.nb(self.a, "year=2026&order=asc")
        self.assertIsNone(data["prev"])
        self.assertEqual(data["next"]["id"], self.b)

        # 연도·월 필터 밖의 사진은 in_scope=false → 화면 목록 순서로 대체
        data = self.nb(self.b, "year=2025")
        self.assertFalse(data["in_scope"])
        self.assertIsNone(data["next"])

    def test_day_scope_matches_day_page(self):
        # 그날 보기: from=to=2026-12-18 & taken_asc → A → B → C. 다른 날(OLD)은 빠짐
        data = self.nb(self.a, "from=2026-12-18&to=2026-12-18&order=asc")
        self.assertIsNone(data["prev"])
        self.assertEqual(data["next"]["id"], self.b)
        data = self.nb(self.c, "from=2026-12-18&to=2026-12-18&order=asc")
        self.assertEqual(data["prev"]["id"], self.b)
        self.assertIsNone(data["next"])

    def test_folder_dir_filter_is_respected(self):
        # openPhotoFolder 가 넘기는 dir=<media_id>:<폴더> 필터
        data = self.nb(self.a, "dir=1:2026/12&order=asc")
        self.assertTrue(data["in_scope"])
        self.assertEqual(data["next"]["id"], self.b)

    def test_photo_with_missing_file_is_not_a_neighbor(self):
        gone = self.add_photo("2026-12-18T09:30:00", file_name="GONE.JPG", missing=1)
        data = self.nb(self.a, "order=asc")
        self.assertEqual(data["next"]["id"], self.b)   # 사라진 파일(GONE)은 건너뜀
        self.assertNotEqual(data["next"]["id"], gone)

    def test_query_search_filter_is_respected(self):
        self.add_photo("2026-12-18T09:10:00", file_name="D.JPG", caption="바다에서 찍은 사진")
        self.add_photo("2026-12-18T09:20:00", file_name="E.JPG", caption="바다 일몰")
        data = self.nb(self.a, "q=바다&order=asc")   # A 는 q=바다에 걸리지 않아 in_scope=false
        self.assertFalse(data["in_scope"])

    # ---- 촬영일이 없는 사진 ----

    def test_null_taken_at_photos_are_last_in_both_orders(self):
        n1 = self.add_photo(None, file_name="N1.JPG")
        n2 = self.add_photo(None, file_name="N2.JPG")
        # asc: OLD → A → B → C → n1 → n2
        self.assertEqual(self.nb(self.c, "order=asc")["next"]["id"], n1)
        self.assertEqual(self.nb(n1, "order=asc")["next"]["id"], n2)
        self.assertEqual(self.nb(n1, "order=asc")["prev"]["id"], self.c)
        self.assertEqual(self.nb(n2, "order=asc")["prev"]["id"], n1)
        self.assertIsNone(self.nb(n2, "order=asc")["next"])
        # desc: C → B → A → OLD → n2 → n1
        self.assertEqual(self.nb(self.other_day, "order=desc")["next"]["id"], n2)
        self.assertEqual(self.nb(n2, "order=desc")["next"]["id"], n1)
        self.assertEqual(self.nb(n2, "order=desc")["prev"]["id"], self.other_day)
        self.assertEqual(self.nb(n1, "order=desc")["prev"]["id"], n2)
        self.assertIsNone(self.nb(n1, "order=desc")["next"])

    # ---- 권한·민감 사진 ----

    def test_requires_authentication(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            with self.client.session_transaction() as sess:
                sess.clear()
            resp = self.client.get(f"/api/photos/{self.a}/neighbors")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

    def test_get_works_for_authenticated_non_admin(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess.pop("admin_authenticated", None)
        resp = self.call(f"/api/photos/{self.a}/neighbors")
        self.assertEqual(resp.status_code, 200)

    def test_sensitive_photo_is_hidden_from_neighbors_until_admin(self):
        secret = self.add_photo("2026-12-18T09:30:00", file_name="SECRET.JPG", sensitive=True)
        # 관리자가 아니면 민감 사진은 이웃에서 빠지고, 현재 사진도 보이지 않아 404 · has=sensitive 는 403 admin_required
        self.assertEqual(self.nb(self.a)["next"]["id"], self.b)
        resp = self.call(f"/api/photos/{secret}/neighbors")
        self.assertEqual(resp.status_code, 404)
        resp = self.call(f"/api/photos/{self.a}/neighbors?has=sensitive")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        # 관리자이면 2차 비밀번호 없이 show_sensitive=1 로 이웃에 나옵니다
        self.make_admin(True)
        self.assertEqual(self.nb(self.a, "show_sensitive=1")["next"]["id"], secret)
        self.assertEqual(self.nb(secret, "show_sensitive=1")["next"]["id"], self.b)
        # 조건 필터 has=sensitive 도 관리자는 200 으로 받고, 민감 사진만 범위에 듭니다
        scoped = self.nb(secret, "has=sensitive")
        self.assertTrue(scoped["in_scope"])
        self.assertIsNone(scoped["next"])

    def test_unknown_photo_returns_404(self):
        resp = self.call("/api/photos/999999/neighbors")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
