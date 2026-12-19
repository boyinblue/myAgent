#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 숨김 사진(photo_flags.hidden) · 그날 전체 숨김 회귀 테스트

- 숨김 사진은 민감 사진(photo_flags.sensitive)과 완전히 별개입니다 (양방향).
- 예전 photo_flags 테이블에도 migrate() 가 hidden 컬럼을 추가합니다.
- 숨김 사진은 기본 목록·개수(facets)·하루씩(days)·일별 개수·지도·N년 전 오늘·월별 개수·
  상세 이웃(neighbors)·그날의 요약(AI) 에서 빠집니다.
- hidden_only=1 · has=hidden 은 관리자만 (403 admin_required, sensitive_locked 아님).
  관리자는 2차 민감 비밀번호 없이도 볼 수 있습니다.
- show_hidden=1 은 관리자에게만 통하고, 비관리자에게는 그냥 무시됩니다.
- 비관리자는 숨김 사진 상세·이미지를 404 로 받고, 관리자는 2차 비밀번호 없이 열 수 있습니다.
- POST /api/photos/hidden: 관리자 전용 (2차 비밀번호 없음), ids 또는 day,
  민감 2차 잠금 중에는 민감 사진을 건드리지 않고 존재도 드러내지 않습니다.
- 템플릿 배선: 그날 전체 숨김·숨김 보기·전체 숨김 해제·has=hidden 필터·뱃지·뷰어/일괄 버튼,
  그리고 민감 2차 비밀번호(unlockSensitive)와 섞이지 않았는지 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import os
import re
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
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoHiddenApiTest(unittest.TestCase):
    """실제 Flask test client 로 숨김 사진 API·권한·독립성을 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    # ---- 도우미 ----

    def add_photo(self, taken_at=f"{DAY}T09:00:00", *, sensitive=False, hidden=False, caption=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-hidden-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if caption:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'm', ?, ?)",
                             (sha, caption, pix.now_iso()))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def make_admin(self, on=True, sensitive=False):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)
            if sensitive:
                sess["sensitive_until"] = time.time() + 600
            else:
                sess.pop("sensitive_until", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def flags(self, sha):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            return (int(row["sensitive"] or 0), int(row["hidden"] or 0)) if row else (0, 0)
        finally:
            conn.close()

    def ids_in_list(self, **params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        resp = self.call("get", f"/api/photos?{q}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return [it["id"] for it in resp.get_json()["items"]], resp.get_json()

    # ---- 1. 숨김 vs 민감: 완전한 독립 ----

    def test_hidden_and_sensitive_flags_are_independent_in_db(self):
        a, b = self.add_photo(), self.add_photo()
        conn = pix.connect(self.db_path)
        try:
            pix.mark_hidden(conn, [a["sha256"]])
            conn.commit()
            self.assertEqual(self.flags(a["sha256"]), (0, 1))   # 숨김만 — 민감은 아님
            pix.mark_sensitive(conn, [b["sha256"]])
            conn.commit()
            self.assertEqual(self.flags(b["sha256"]), (1, 0))   # 민감만 — 숨김은 아님
            pix.unmark_hidden(conn, [b["sha256"]])
            self.assertEqual(self.flags(b["sha256"]), (1, 0))   # 숨김 해제가 민감을 건드리지 않음
            pix.mark_hidden(conn, [b["sha256"]])
            pix.unmark_sensitive(conn, [b["sha256"]])
            conn.commit()
            self.assertEqual(self.flags(b["sha256"]), (0, 1))   # 민감 해제가 숨김을 건드리지 않음
        finally:
            conn.close()

    def test_marking_hidden_does_not_touch_sensitive_flag_via_api(self):
        p = self.add_photo()
        self.make_admin(True, sensitive=False)
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(self.flags(p["sha256"]), (0, 1))
        resp = self.call("post", "/api/photos/sensitive", json={"ids": [p["id"]], "sensitive": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.flags(p["sha256"]), (1, 1))
        # 민감 해제(2차 비밀번호)는 숨김을 그대로 둔다
        self.make_admin(True, sensitive=True)
        resp = self.call("post", "/api/photos/sensitive", json={"ids": [p["id"]], "sensitive": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.flags(p["sha256"]), (0, 1))
        # 숨김 해제는 민감을 그대로 둔다
        self.make_admin(True, sensitive=False)
        self.call("post", "/api/photos/sensitive", json={"ids": [p["id"]], "sensitive": True})
        self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": True})
        self.assertEqual(self.flags(p["sha256"]), (1, 1))
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.flags(p["sha256"]), (1, 1))   # 잠긴 동안 민감 사진은 숨김 해제 대상이 아님

    # ---- 2. 스키마 마이그레이션 ----

    def test_migrate_adds_hidden_column_to_older_photo_flags(self):
        path = Path(self.tmp.name) / "old.db"
        old_schema = re.sub(r"^.*hidden INTEGER DEFAULT 0.*\n", "", pix.SCHEMA, flags=re.M)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(old_schema)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertNotIn("hidden", cols)
            conn.execute("INSERT INTO photo_flags (sha256, sensitive, note) VALUES ('legacy-sha', 1, '메모')")
            conn.commit()
            pix.migrate(conn)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertIn("hidden", cols)
            row = conn.execute("SELECT sensitive, hidden, note FROM photo_flags WHERE sha256 = 'legacy-sha'").fetchone()
            self.assertEqual(tuple(row), (1, 0, "메모"))
        finally:
            conn.close()

    def test_hidden_flag_survives_content_copy_and_carry_flags(self):
        a, b = self.add_photo(), self.add_photo()
        conn = pix.connect(self.db_path)
        try:
            pix.mark_hidden(conn, [a["sha256"]])
            conn.commit()
            new_sha = hashlib.sha256(b"new-content").hexdigest()
            pix._move_content_rows(conn, a["sha256"], new_sha, copy_only=True)
            conn.commit()
            row = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (new_sha,)).fetchone()
            self.assertEqual((row["sensitive"], row["hidden"]), (0, 1))
            # carry_flags: 경로의 파일 내용이 바뀐 경우에도 숨김 표시를 옮깁니다
            pix.mark_hidden(conn, [b["sha256"]])
            conn.commit()
            c = self.add_photo()
            self.assertTrue(pix.carry_flags(conn, b["id"], c["id"]))
            conn.commit()
            self.assertEqual(self.flags(c["sha256"]), (0, 1))
        finally:
            conn.close()

    # ---- 3. 기본 목록·개수 어디에서도 빠짐 ----

    def test_hidden_excluded_by_default_from_list_counts_days_daily_geo(self):
        v1 = self.add_photo(f"{DAY}T09:00:00")
        v2 = self.add_photo(f"{DAY}T10:00:00")
        h = self.add_photo(f"{DAY}T11:00:00", hidden=True)
        other = self.add_photo(f"{OTHER_DAY}T09:00:00")

        self.make_admin(False)
        ids, data = self.ids_in_list()
        self.assertEqual({it["id"] for it in data["items"]}, {v1["id"], v2["id"], other["id"]})
        self.assertTrue(all(it["hidden"] is False for it in data["items"]))
        self.assertEqual(data["total"], 3)

        facets = self.call("get", "/api/photos/facets").get_json()
        self.assertEqual(facets["total"], 3)

        days = self.call("get", "/api/photos/days").get_json()
        day_counts = {d["date"]: d["count"] for d in days["days"]}
        self.assertEqual(day_counts, {DAY: 2, OTHER_DAY: 1})
        # 하루씩 보기의 대표 사진도 숨김 사진이 아닙니다
        covers = {d["date"]: d["cover"] for d in days["days"]}
        self.assertNotEqual(covers[DAY], h["id"])

        dc = self.call("get", f"/api/photos/daily-counts?from={DAY}&to={OTHER_DAY}").get_json()["days"]
        self.assertEqual(dc, {DAY: 2, OTHER_DAY: 1})

        geo = self.call("get", "/api/photos/geo").get_json()
        self.assertEqual(geo["total"], 3)

        # 월별 개수·N년 전 오늘 헬퍼
        self.assertEqual(photos.monthly_photo_counts(), {"2026-12": 3})
        on_day = photos.photos_on_this_day(__import__("datetime").date(2027, 12, 18))
        self.assertEqual(sum(y["total"] for y in on_day.values()), 2)

    def test_hidden_excluded_from_day_summary_material_and_neighbors(self):
        a = self.add_photo(f"{DAY}T09:00:00", caption="첫 번째")
        b = self.add_photo(f"{DAY}T10:00:00", caption="숨긴 것", hidden=True)
        c = self.add_photo(f"{DAY}T11:00:00", caption="세 번째")
        conn = pix.connect(self.db_path)
        try:
            rows = photos._day_summary_photos(conn, DAY)
            self.assertEqual([r["caption"] for r in rows], ["첫 번째", "세 번째"])
            self.assertNotIn(b["id"], [r["id"] for r in rows])
        finally:
            conn.close()
        self.make_admin(False)
        summary = self.call("get", f"/api/photos/day-summary/{DAY}").get_json()
        self.assertEqual(summary["current_photo_count"], 2)
        nav = self.call("get", f"/api/photos/{a['id']}/neighbors?from={DAY}&to={DAY}&order=asc").get_json()
        self.assertTrue(nav["in_scope"])
        self.assertEqual(nav["next"]["id"], c["id"])   # 숨긴 b 를 건너뜀
        # 관리자가 show_hidden=1 로 보면 이웃에도 숨김 사진이 이어집니다
        self.make_admin(True, sensitive=False)
        nav = self.call("get", f"/api/photos/{a['id']}/neighbors?show_hidden=1&from={DAY}&to={DAY}&order=asc").get_json()
        self.assertEqual(nav["next"]["id"], b["id"])

    # ---- 4. hidden_only=1 · has=hidden · show_hidden=1 권한 ----

    def test_hidden_only_and_has_hidden_require_admin_but_not_sensitive_password(self):
        v = self.add_photo()
        h = self.add_photo(hidden=True)
        self.make_admin(False)
        for path in ("/api/photos?hidden_only=1", "/api/photos?has=hidden",
                     f"/api/photos/{v['id']}/neighbors?has=hidden", "/api/photos/geo?has=hidden",
                     "/api/photos/days?has=hidden"):
            resp = self.call("get", path)
            self.assertEqual(resp.status_code, 403, path)
            data = resp.get_json()
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)
            self.assertNotIn("sensitive_locked", data)
        # 비관리자 show_hidden=1 은 그냥 무시 — 숨김 사진이 여전히 빠짐
        ids, data = self.ids_in_list(show_hidden=1)
        self.assertEqual(ids, [v["id"]])
        # 관리자 (2차 민감 비밀번호 없이) 는 볼 수 있음
        self.make_admin(True, sensitive=False)
        for q in ("hidden_only=1", "has=hidden"):
            resp = self.call("get", f"/api/photos?{q}")
            self.assertEqual(resp.status_code, 200, f"{q}: {resp.get_data(as_text=True)[:200]}")
            data = resp.get_json()
            self.assertEqual([it["id"] for it in data["items"]], [h["id"]])
            self.assertIs(data["items"][0]["hidden"], True)
        ids, data = self.ids_in_list(show_hidden=1)
        self.assertEqual({it["id"] for it in data["items"]}, {v["id"], h["id"]})
        flags = {it["id"]: it["hidden"] for it in data["items"]}
        self.assertEqual(flags, {v["id"]: False, h["id"]: True})
        # facets 도 관리자 show_hidden=1 이면 숨김 사진을 포함
        self.assertEqual(self.call("get", "/api/photos/facets?show_hidden=1").get_json()["total"], 2)
        self.assertEqual(self.call("get", "/api/photos/facets").get_json()["total"], 1)

    def test_hidden_photo_detail_and_image_hidden_from_non_admin_but_open_to_admin(self):
        h = self.add_photo(hidden=True)
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/{h['id']}")
        self.assertEqual(resp.status_code, 404)
        resp = self.call("get", f"/api/photos/{h['id']}/image?size=s")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual((resp.get_json() or {}).get("error"), "not found")
        # 관리자 (2차 비밀번호 없이) 는 상세를 열 수 있고 hidden 값이 true
        self.make_admin(True, sensitive=False)
        resp = self.call("get", f"/api/photos/{h['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertIs(data["hidden"], True)
        self.assertNotIn("sensitive_locked", data)
        # 이미지 서빙도 권한 검사를 통과해 원본 조회 단계까지 갑니다 (원본 매체가 없어 오류 문구가 다름)
        resp = self.call("get", f"/api/photos/{h['id']}/image?size=s")
        self.assertNotEqual((resp.get_json() or {}).get("error"), "not found")

    # ---- 5. POST /api/photos/hidden ----

    def test_post_hidden_requires_admin_without_sensitive_lock(self):
        p = self.add_photo()
        self.make_admin(False)
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "admin_required")
        self.assertNotIn("sensitive_locked", data)
        # 관리자 + 2차 민감 비밀번호 잠김 상태에서도 숨김 지정은 됩니다
        self.make_admin(True, sensitive=False)
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["hidden"])
        self.assertEqual(data["updated"], 1)
        self.assertEqual(self.flags(p["sha256"]), (0, 1))
        # 되돌리기
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p["id"]], "hidden": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["updated"], 1)
        self.assertEqual(self.flags(p["sha256"]), (0, 0))

    def test_post_hidden_day_whole_day_hide_and_unhide(self):
        p1 = self.add_photo(f"{DAY}T09:00:00")
        p2 = self.add_photo(f"{DAY}T10:00:00")
        sens = self.add_photo(f"{DAY}T11:00:00", sensitive=True)
        other = self.add_photo(f"{OTHER_DAY}T09:00:00")
        self.make_admin(True, sensitive=False)   # 2차 민감 비밀번호 잠김

        resp = self.call("post", "/api/photos/hidden", json={"day": DAY, "hidden": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["updated"], 2)
        self.assertEqual(data["day"], DAY)
        self.assertTrue(data["hidden"])
        self.assertTrue(data["ok"])
        # 민감 사진은 건드리지 않고 존재도 드러내지 않음
        self.assertEqual(self.flags(sens["sha256"]), (1, 0))
        self.assertEqual(self.flags(p1["sha256"]), (0, 1))
        self.assertEqual(self.flags(p2["sha256"]), (0, 1))
        self.assertEqual(self.flags(other["sha256"]), (0, 0))

        # 잠금 중 '전체 숨김 해제' 도 민감 사진은 그대로 둠
        resp = self.call("post", "/api/photos/hidden", json={"day": DAY, "hidden": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["updated"], 2)
        self.assertEqual(self.flags(sens["sha256"]), (1, 0))
        self.assertEqual(self.flags(p1["sha256"]), (0, 0))
        self.assertEqual(self.flags(p2["sha256"]), (0, 0))

        # 2차 비밀번호를 풀면 민감 사진도 함께 숨길 수 있지만 sensitive 값은 그대로
        self.make_admin(True, sensitive=True)
        resp = self.call("post", "/api/photos/hidden", json={"day": DAY, "hidden": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["updated"], 3)
        self.assertEqual(self.flags(sens["sha256"]), (1, 1))
        self.assertEqual(self.flags(p1["sha256"]), (0, 1))

    def test_post_hidden_day_validates_strict_yyyy_mm_dd(self):
        self.add_photo(f"{DAY}T09:00:00")
        self.make_admin(True, sensitive=False)
        for bad in ("2026-1-1", "2026/12/18", "20261218", "2026-02-30", "abc", "", 20261218):
            resp = self.call("post", "/api/photos/hidden", json={"day": bad, "hidden": True})
            self.assertEqual(resp.status_code, 400, f"{bad!r} → {resp.status_code}")
        resp = self.call("post", "/api/photos/hidden", json={"hidden": True})
        self.assertEqual(resp.status_code, 400)

    def test_post_hidden_ids_skips_sensitive_while_locked(self):
        v = self.add_photo()
        sens = self.add_photo(sensitive=True)
        self.make_admin(True, sensitive=False)
        resp = self.call("post", "/api/photos/hidden", json={"ids": [v["id"], sens["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["updated"], 1)
        self.assertEqual(self.flags(v["sha256"]), (0, 1))
        self.assertEqual(self.flags(sens["sha256"]), (1, 0))
        self.make_admin(True, sensitive=True)
        resp = self.call("post", "/api/photos/hidden", json={"ids": [sens["id"]], "hidden": True})
        self.assertEqual(resp.get_json()["updated"], 1)
        self.assertEqual(self.flags(sens["sha256"]), (1, 1))

    def test_day_hidden_count_endpoint_admin_only_hidden_count(self):
        self.add_photo(f"{DAY}T09:00:00")
        self.add_photo(f"{DAY}T10:00:00")
        self.add_photo(f"{DAY}T11:00:00", hidden=True)
        self.add_photo(f"{DAY}T12:00:00", sensitive=True, hidden=True)
        self.add_photo(f"{OTHER_DAY}T09:00:00")
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/day-hidden-count?day={DAY}")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["visible_count"], 2)
        self.assertNotIn("hidden_count", data)   # 비관리자에게는 숨김 개수 없음
        self.assertFalse(data["admin"])
        resp = self.call("get", "/api/photos/day-hidden-count?day=2026-1-1")
        self.assertEqual(resp.status_code, 400)

        self.make_admin(True, sensitive=False)   # 2차 잠금 중 — 민감 사진은 숨김 개수에도 넣지 않음
        data = self.call("get", f"/api/photos/day-hidden-count?day={DAY}").get_json()
        self.assertEqual(data["visible_count"], 2)
        self.assertEqual(data["hidden_count"], 1)
        self.assertTrue(data["admin"])
        self.make_admin(True, sensitive=True)
        data = self.call("get", f"/api/photos/day-hidden-count?day={DAY}").get_json()
        self.assertEqual(data["hidden_count"], 2)


class PhotoHiddenTemplateTest(unittest.TestCase):
    """dashboard.html 템플릿 배선 확인 (버튼·필터·뱃지·민감 비밀번호와 분리)."""

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_day_page_wiring(self):
        self.assertIn('id="dayHiddenBar"', TEMPLATE)
        self.assertIn("🙈 그날 전체 숨김", TEMPLATE)
        self.assertIn("👁 전체 숨김 해제", TEMPLATE)
        self.assertIn("숨김 보기", TEMPLATE)
        self.assertIn("/api/photos/day-hidden-count", TEMPLATE)
        self.assertIn("/api/photos/hidden", TEMPLATE)
        hide = self._fn("hideWholeDay")
        self.assertIn("confirm(", hide)
        self.assertIn("postDayHidden(true)", hide)
        unhide = self._fn("unhideWholeDay")
        self.assertIn("confirm(", unhide)
        self.assertIn("postDayHidden(false)", unhide)

    def test_hidden_filter_and_badges_wiring(self):
        self.assertIn('<option value="hidden">🙈 숨김 사진</option>', TEMPLATE)
        self.assertIn("photo-hidden-badge", TEMPLATE)
        self.assertIn("markSelectedHidden", TEMPLATE)
        self.assertIn("toggleHidden", TEMPLATE)
        self.assertIn("photo-hidden-toggle", TEMPLATE)
        # 목록 항목의 hidden 값을 뱃지·클래스에 쓰는지
        self.assertIn("if (item.hidden) cls.push('hidden-photo')", TEMPLATE)

    def test_hidden_actions_never_trigger_sensitive_unlock(self):
        for name in ("hideWholeDay", "unhideWholeDay", "toggleHidden", "markSelectedHidden"):
            body = self._fn(name)
            self.assertNotIn("unlockSensitive", body, f"{name} 이 민감 2차 비밀번호를 부릅니다")
            self.assertNotIn("sensitive_locked", body, f"{name} 이 민감 잠금 오류를 다룹니다")
        # has=hidden 필터 선택 분기는 관리자 로그인만 받음
        m = re.search(r"if \(sel\.value === 'hidden' && !photoState\.admin\) \{(.*?)\}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("unlockSensitive", m.group(1))
        self.assertNotIn("sensitive", m.group(1))
        # 민감 사진 조건과 hidden 조건은 서로 다른 분기
        self.assertIn("if (sel.value === 'sensitive')", TEMPLATE)
        self.assertIn("resetHiddenHasFilter", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
