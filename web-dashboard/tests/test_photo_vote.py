#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사진 투표(👍 좋아요 / 👎 비추천) · 헬스체크 '사진 날짜' 링크 · 가상 직원 업무 보고 팝업 회귀 테스트

- POST /api/photos/<id>/vote  body {vote: 1|-1|0} — 👍/👎 상호 배타, 같은 값을 다시 보내면 0(해제)
- POST /api/photos/<id>/like  (예전 호환) — liked=true 면 disliked=0, liked=false 면 좋아요만 해제
- POST /api/photos/bulk/like  — vote 1/-1/0 지원 + 예전 liked: true|false 호환
- 기존 DB 의 photo_flags.liked=1 데이터가 migrate() 뒤에도 그대로 보존되고 👍 로 보임
- sort=weight 베이지안 점수: 👍는 가점, 👎는 감점
- 모두 관리자 전용 (비관리자 403 admin_required)
- 헬스체크 '사진 날짜' 카드는 직접 처리 버튼 없이 🛠 사진 관리로 가는 링크만 보여 줍니다 (link_tab=photo-manage)
- 가상 직원 클릭은 바로 호출하지 않고 업무 보고 팝업을 엽니다 (office.js)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import sqlite3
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

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


class PhotoVoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        self.a = self.add_photo("2026-12-18T09:00:00", ["가족"], "A.JPG")
        self.b = self.add_photo("2026-12-18T10:00:00", ["가족"], "B.JPG")
        self.c = self.add_photo("2026-12-18T11:00:00", ["가족"], "C.JPG")
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def add_photo(self, taken_at, tags=(), file_name=None, liked=0):
        sha = hashlib.sha256(f"vote-{taken_at}-{file_name}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            fname = file_name or f"IMG_{pid}.JPG"
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, f"2026/12/{fname}", fname))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", [(sha, t) for t in tags])
            if liked:
                conn.execute("INSERT INTO photo_flags (sha256, liked, updated_at) VALUES (?, 1, ?)", (sha, pix.now_iso()))
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def flags(self, photo_id):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT liked, disliked FROM photo_flags fl JOIN photos p ON p.sha256 = fl.sha256 WHERE p.id = ?",
                               (photo_id,)).fetchone()
            return (row["liked"], row["disliked"]) if row else None
        finally:
            conn.close()

    # ---- 관리자 잠금 ----

    def test_vote_and_bulk_vote_require_admin(self):
        self.make_admin(False)
        resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(resp.get_json()["error"], ADMIN_ERROR)
        self.assertIsNone(self.flags(self.a))   # 기록이 바뀌지 않음

        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [self.a], "vote": -1})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertIsNone(self.flags(self.a))

    # ---- 👍 / 👎 상호 배타 · 해제 ----

    def test_vote_like_dislike_mutually_exclusive_and_clear(self):
        self.make_admin(True)

        resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["vote"], 1)
        self.assertTrue(data["liked"])
        self.assertFalse(data["disliked"])
        self.assertEqual(self.flags(self.a), (1, 0))

        # 👎 를 누르면 👍 는 풀립니다
        resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": -1})
        data = resp.get_json()
        self.assertEqual(data["vote"], -1)
        self.assertFalse(data["liked"])
        self.assertTrue(data["disliked"])
        self.assertEqual(self.flags(self.a), (0, 1))

        # 다시 👍 → 👎 풀리고 👍 만
        resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})
        self.assertEqual(self.flags(self.a), (1, 0))

        # 해제(0) → 둘 다 0
        resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 0})
        data = resp.get_json()
        self.assertEqual(data["vote"], 0)
        self.assertFalse(data["liked"])
        self.assertFalse(data["disliked"])
        self.assertEqual(self.flags(self.a), (0, 0))

        # 상세 응답에도 disliked 가 들어갑니다
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": -1})
        detail = self.call("get", f"/api/photos/{self.a}").get_json()
        self.assertFalse(detail["liked"])
        self.assertTrue(detail["disliked"])

    def test_invalid_vote_is_rejected(self):
        self.make_admin(True)
        for bad in (2, -2, "yes", None, True):
            resp = self.call("post", f"/api/photos/{self.a}/vote", json={"vote": bad})
            self.assertEqual(resp.status_code, 400, f"vote={bad!r}")
            self.assertIsNone(self.flags(self.a))

    # ---- 예전 like API 호환 ----

    def test_legacy_like_endpoint_compatible_and_clears_dislike(self):
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": -1})
        self.assertEqual(self.flags(self.a), (0, 1))

        # 예전 like(liked=true) → 👍 로 바뀌고 👎 는 풀림
        resp = self.call("post", f"/api/photos/{self.a}/like", json={"liked": True})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["liked"])
        self.assertFalse(data["disliked"])
        self.assertEqual(self.flags(self.a), (1, 0))

        # 좋아요 해제는 비추천을 건드리지 않습니다
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": -1})
        self.call("post", f"/api/photos/{self.a}/like", json={"liked": False})
        self.assertEqual(self.flags(self.a), (0, 1))

        resp = self.call("post", f"/api/photos/{self.a}/like", json={"liked": False})
        self.assertFalse(resp.get_json()["liked"])

    # ---- 일괄 투표 ----

    def test_bulk_vote_and_legacy_bulk_like(self):
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})

        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [self.a, self.b], "vote": -1})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["photos"], 2)
        self.assertEqual(data["vote"], -1)
        self.assertTrue(data["disliked"])
        self.assertFalse(data["liked"])
        self.assertEqual(self.flags(self.a), (0, 1))
        self.assertEqual(self.flags(self.b), (0, 1))

        # 예전 방식 {liked: true} → 👍 이고 👎 는 풀림
        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [self.a, self.b], "liked": True})
        self.assertEqual(resp.get_json()["liked"], True)
        self.assertEqual(self.flags(self.a), (1, 0))
        self.assertEqual(self.flags(self.b), (1, 0))

        # vote 0 → 해제
        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [self.a, self.b], "vote": 0})
        self.assertEqual(resp.get_json()["vote"], 0)
        self.assertEqual(self.flags(self.a), (0, 0))
        self.assertEqual(self.flags(self.b), (0, 0))

        resp = self.call("post", "/api/photos/bulk/like", json={"ids": [self.a], "vote": 9})
        self.assertEqual(resp.status_code, 400)

    # ---- 기존 liked 데이터 보존 ----

    def test_existing_liked_data_preserved_after_migrate(self):
        old_db = Path(self.tmp.name) / "old_photo_index.db"
        conn = sqlite3.connect(old_db)
        # disliked 컬럼이 없던 예전 photo_flags
        conn.execute("""CREATE TABLE photo_flags (
            sha256 TEXT PRIMARY KEY, sensitive INTEGER DEFAULT 0, rotation INTEGER DEFAULT 0,
            liked INTEGER DEFAULT 0, note TEXT, view_count INTEGER DEFAULT 0, click_count INTEGER DEFAULT 0, updated_at TEXT)""")
        conn.execute("INSERT INTO photo_flags (sha256, liked) VALUES ('legacy-sha', 1)")
        conn.commit()
        conn.close()

        conn = pix.connect(old_db)   # SCHEMA + migrate()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertIn("disliked", cols)
            row = conn.execute("SELECT liked, disliked FROM photo_flags WHERE sha256 = 'legacy-sha'").fetchone()
            self.assertEqual((row["liked"], row["disliked"]), (1, 0))   # 예전 👍 는 그대로 👍

            # 이 DB 를 쓰는 API 에서도 liked=true, disliked=false 로 보입니다
            conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES ('legacy-sha', 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (pix.now_iso(),)).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, 'a.jpg', 'a.jpg', 0)",
                         (pid,))
            conn.commit()
        finally:
            conn.close()

        def fresh_old():
            return pix.connect(old_db), {"media": [], "db_path": old_db}

        with mock.patch.object(photos, "_db", side_effect=fresh_old):
            detail = self.call("get", f"/api/photos/{pid}").get_json()
            self.assertTrue(detail["liked"])
            self.assertFalse(detail["disliked"])
            listed = self.call("get", f"/api/photos?liked=1").get_json()
            self.assertEqual([it["id"] for it in listed["items"]], [pid])

    # ---- 가중치(weight) 반영 ----

    def test_weight_score_likes_up_dislikes_down(self):
        # 세 사진 모두 노출수·클릭수 0. a=👍, b=중립, c=👎
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})
        self.call("post", f"/api/photos/{self.c}/vote", json={"vote": -1})
        conn = sqlite3.connect(self.db_path)
        # 태그 가중치도 따로 보기 위해 사진마다 태그를 다르게: 👍=칭찬, 중립=보통, 👎=별로
        conn.execute("DELETE FROM photo_tags")
        for pid, tag in ((self.a, "칭찬"), (self.b, "보통"), (self.c, "별로")):
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) SELECT sha256, ?, 'ai' FROM photos WHERE id = ?",
                         (tag, pid))
        conn.commit()
        conn.close()

        # 직접 계산: 👍 > 중립 > 👎
        neutral = photos._photo_weight(0, 0, 0, photos.GLOBAL_CTR_DEFAULT)
        liked = photos._photo_weight(0, 1, 0, photos.GLOBAL_CTR_DEFAULT)
        disliked = photos._photo_weight(0, 0, 0, photos.GLOBAL_CTR_DEFAULT, 1)
        self.assertGreater(liked, neutral)
        self.assertLess(disliked, neutral)

        data = self.call("get", "/api/photos?sort=weight&per_page=60").get_json()
        self.assertEqual([it["id"] for it in data["items"]], [self.a, self.b, self.c])
        weights = {it["id"]: it["weight"] for it in data["items"]}
        self.assertGreater(weights[self.a], weights[self.b])
        self.assertLess(weights[self.c], weights[self.b])
        self.assertTrue(data["items"][0]["liked"])
        self.assertTrue(data["items"][2]["disliked"])

        # 태그 가중치에도 👍 가점 · 👎 감점이 들어갑니다
        with mock.patch.object(photos, "_show_sensitive", return_value=False):
            conn = pix.connect(self.db_path)
            try:
                tag_weights = photos._compute_tag_weights(conn)["weights"]
            finally:
                conn.close()
        self.assertGreater(tag_weights["칭찬"], tag_weights["보통"])
        self.assertLess(tag_weights["별로"], tag_weights["보통"])
        self.assertGreaterEqual(tag_weights["별로"], 0.0)

    def test_facets_count_disliked(self):
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.c}/vote", json={"vote": -1})
        self.call("post", f"/api/photos/{self.a}/vote", json={"vote": 1})
        data = self.call("get", "/api/photos/facets").get_json()
        self.assertEqual(data["liked"], 1)
        self.assertEqual(data["disliked"], 1)


class HealthPhotoDateLinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_name = self.tmp.name
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        dashboard_app._health_cache["data"] = None
        dashboard_app._health_cache["at"] = 0.0
        self.addCleanup(lambda: dashboard_app._health_cache.update({"data": None, "at": 0.0}))

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def test_photo_date_warning_has_link_only(self):
        warnings = [{"day": "2026-12-18", "count": 24, "folders": ["SSD:/사진/카메라"]}]
        db = Path(self.tmp_name) / "photo_index.db"
        pix.connect(db).close()
        with mock.patch.object(pix, "load_config", return_value={"db_path": db, "media": []}), \
                mock.patch.object(pix, "bulk_date_warnings", return_value=warnings):
            service = dashboard_app._check_photo_dates()
        self.assertEqual(service["name"], "사진 날짜")
        self.assertEqual(service["status"], "warning")
        self.assertIn("2026-12-18 24장", service["detail"])
        # 카드 안에서 직접 처리하는 버튼(로그·재시작 등)이 없고, 사진 관리로 가는 링크 표시만 있습니다
        self.assertEqual(service.get("link_tab"), "photo-manage")
        self.assertNotIn("restart_key", service)
        self.assertNotIn("log_key", service)

        # 경고가 없을 때는 healthy 이고 링크 표시(link_tab)는 그대로 있습니다
        with mock.patch.object(pix, "load_config", return_value={"db_path": db, "media": []}), \
                mock.patch.object(pix, "bulk_date_warnings", return_value=[]):
            ok = dashboard_app._check_photo_dates()
        self.assertEqual(ok["status"], "healthy")
        self.assertEqual(ok.get("link_tab"), "photo-manage")

    def test_health_api_exposes_link_tab(self):
        service = {"name": "사진 날짜", "status": "warning", "detail": "복사한 날로 보이는 날짜: 2026-12-18 24장",
                   "link_tab": "photo-manage"}
        fake = {"services": [service], "checked_at": "2026-12-19T16:30:00",
                "git": {}, "git_head": {}}
        self.make_admin(True)
        with mock.patch.object(dashboard_app, "_check_services", return_value=fake):
            resp = self.call("get", "/api/health?refresh=1")
        self.assertEqual(resp.status_code, 200)
        got = next(s for s in resp.get_json()["services"] if s["name"] == "사진 날짜")
        self.assertEqual(got["link_tab"], "photo-manage")

        # 비관리자에게도 링크 표시는 남고 상세 문구만 빠집니다
        self.make_admin(False)
        dashboard_app._health_cache["data"] = fake
        dashboard_app._health_cache["at"] = time.time()
        resp = self.call("get", "/api/health")
        got = next(s for s in resp.get_json()["services"] if s["name"] == "사진 날짜")
        self.assertEqual(got["link_tab"], "photo-manage")
        self.assertEqual(got["detail"], "")

    def test_templates_and_scripts_wiring(self):
        root = WEB_DASHBOARD_DIR
        html = (root / "templates" / "dashboard.html").read_text(encoding="utf-8")
        # 헬스체크 카드: link_tab 이 있는 서비스만 이동 링크 (직접 처리 버튼 없음)
        self.assertIn("service.link_tab === 'photo-manage'", html)
        self.assertIn("openPhotoDateManage()", html)
        self.assertIn("openPhotoNoDateFilter()", html)
        self.assertIn("🛠 사진 관리에서 처리", html)
        self.assertIn("📅 날짜 없는 사진 보기", html)
        self.assertIn("class=\"health-link\"", html)
        # 사진 관리 화면의 📅 파일명 날짜 채우기는 그대로 있고, 링크가 그 버튼으로 안내합니다
        self.assertIn("openPhotoManagePage();", html)
        self.assertIn("photoExifFillBtn", html)
        self.assertIn("document.getElementById('photoHas').value = 'no_date'", html)
        # 사진 UI: 하트 대신 👍/👎
        self.assertIn('id="photoViewerLike"', html)
        self.assertIn('id="photoViewerDislike"', html)
        self.assertIn("photo-dislike-btn", html)
        self.assertIn("toggleDislike(", html)
        self.assertIn("/vote`", html)
        self.assertNotIn("👍 좋아요만", html)   # 좋아요만·비추천만 필터는 없앴습니다
        self.assertNotIn("👎 비추천만", html)
        self.assertIn("👎 비추천", html)
        self.assertNotIn("♥ 좋아요", html)
        # 가상 직원: 자리 클릭은 업무 보고 팝업을 엽니다 (바로 callStaff 하지 않음)
        js = (root / "static" / "office.js").read_text(encoding="utf-8")
        self.assertIn("openStaffReport(w.key)", js)
        self.assertNotIn("if (w) callStaff(w.key, w.name)", js)
        self.assertIn("부르기 (출근시키기)", js)
        self.assertIn("최근 전달 내역", js)
        self.assertIn("aria-modal", js)
        for key in ("crawler", "pixel", "scout", "reel", "cloud", "scribe"):
            self.assertIn(f"'{key}'", js)


if __name__ == "__main__":
    unittest.main()
