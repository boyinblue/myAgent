#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔖 사용자별 허용 사진 태그(allowed_tags) 회귀 테스트

- users.db 자동 마이그레이션(예전 테이블에 allowed_tags 컬럼 추가, 기본 '[]' = 제한 없음)
- 태그 정규화(트림·빈 값/중복 제거·순서 유지) 및 관리자 API(PUT /api/admin/users/<id>/photo-tags)
- 비관리자 allowed_tags 가 비어 있으면 기존과 동일하게 전체 비민감·비숨김 사진 열람
- allowed_tags=["선우"] 이면 "선우" 태그 사진만 목록·days·geo·facets·tags·daily-counts·neighbors·day-summary 에 노출
- 허용 태그 없는 사진의 상세/썸네일/동영상/compat 직접 접근은 404
- 허용 태그가 붙어도 민감(sensitive)·숨김(hidden) 사진은 여전히 차단, 관리자는 allowed_tags 와 무관하게 전체 열람
- 관리자 변경은 재로그인 없이 같은 세션의 다음 요청부터 즉시 반영

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_user_photo_tags.py' -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
DAY = "2026-12-18"


class AllowedTagsStoreTest(unittest.TestCase):
    """users.py — 정규화·자동 마이그레이션·조회/저장."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"

    def test_normalize_allowed_tags(self):
        self.assertEqual(users.normalize_allowed_tags(" 선우 , 가족,선우,  "), ["선우", "가족"])
        self.assertEqual(users.normalize_allowed_tags(["가족", " 가족 ", "", None]), ["가족"])
        self.assertEqual(users.normalize_allowed_tags("Family, family"), ["Family"])   # 대소문자 중복 제거, 순서 유지
        self.assertEqual(users.normalize_allowed_tags([]), [])
        self.assertEqual(users.normalize_allowed_tags(None), [])
        with self.assertRaises(ValueError):
            users.normalize_allowed_tags({"bad": 1})

    def test_create_update_get_and_list_allowed_tags(self):
        u = users.create_user("sejin", "pw-123456", display_name="세진", role="user", db_path=self.users_db)
        self.assertEqual(u["allowed_tags"], [])
        updated = users.update_user(u["id"], allowed_tags=["선우", "가족"], db_path=self.users_db)
        self.assertEqual(updated["allowed_tags"], ["선우", "가족"])
        self.assertNotIn("password_hash", updated)
        self.assertEqual(users.get_user(u["id"], db_path=self.users_db)["allowed_tags"], ["선우", "가족"])
        self.assertEqual(users.get_allowed_tags(u["id"], db_path=self.users_db), ["선우", "가족"])
        self.assertEqual(users.get_allowed_tags(u["id"], db_path=self.users_db), ["선우", "가족"])  # 저장된 값
        # 다른 필드를 고쳐도 allowed_tags 는 그대로 유지됩니다
        renamed = users.update_user(u["id"], display_name="새 이름", db_path=self.users_db)
        self.assertEqual(renamed["allowed_tags"], ["선우", "가족"])
        # 빈 목록으로 바꾸면 제한 해제
        cleared = users.update_user(u["id"], allowed_tags=[], db_path=self.users_db)
        self.assertEqual(cleared["allowed_tags"], [])
        # 목록에도 실려 내려갑니다
        listed = {x["username"]: x for x in users.list_users(db_path=self.users_db)}
        self.assertEqual(listed["sejin"]["allowed_tags"], [])

    def test_old_users_db_migrates_allowed_tags_column(self):
        old = Path(self.tmp.name) / "old_users.db"
        c = sqlite3.connect(old)
        c.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, "
            "display_name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', "
            "is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT)"
        )
        c.execute(
            "INSERT INTO users (username, display_name, password_hash, role, is_active, created_at, updated_at) "
            "VALUES ('old', '', 'x', 'user', 1, 't', 't')"
        )
        c.commit()
        c.close()
        rows = users.list_users(old)
        self.assertEqual(rows[0]["allowed_tags"], [])
        updated = users.update_user(rows[0]["id"], allowed_tags="선우, 가족", db_path=old)
        self.assertEqual(updated["allowed_tags"], ["선우", "가족"])


class AllowedTagsApiTest(unittest.TestCase):
    """실제 Flask test client 로 photos.py 의 서버 측 강제를 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.env = {
            "DASHBOARD_LOCAL_MODE": "1",
            "USERS_DB_PATH": str(self.users_db),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        self.addCleanup(p.stop)
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.reset_auth_login_rate_limit()
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        self._n = 0
        self.admin = users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        self.viewer = users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)
        self.client = dashboard_app.app.test_client()

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    # ---- 도우미 ----

    def login(self, client, username, password):
        resp = client.post("/api/auth/login", json={"username": username, "password": password},
                           environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return resp

    def call(self, client, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(client, method)(path, **kw)

    def add_photo(self, tags=(), *, taken_at=f"{DAY}T09:00:00", sensitive=False, hidden=False,
                  caption=None, media_type="image", gps=None, subtitle=None):
        self._n += 1
        sha = hashlib.sha256(f"allowed-tags-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            lat, lon = gps if gps else (None, None)
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "gps_latitude, gps_longitude, subtitle) VALUES (?, 100, 'JPEG', ?, ?, ?, ?, ?, ?)",
                (sha, media_type, taken_at, pix.now_iso(), lat, lon, subtitle)
            ).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.{'MOV' if media_type == 'video' else 'JPG'}"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1])
            )
            if caption:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'm', ?, ?)",
                             (sha, caption, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def ids_in_list(self, client, path="/api/photos", **params):
        if params:
            path = f"{path}?{urlencode(params)}"
        resp = self.call(client, "get", path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        return [it["id"] for it in data["items"]], data

    def make_fixture(self):
        a = self.add_photo(["선우", "가족"], caption="공원에서 선우", gps=(37.5, 127.0))
        b = self.add_photo(["가족"], taken_at=f"{DAY}T10:00:00", caption="가족 나들이", gps=(37.5, 127.0))
        c = self.add_photo(["선우"], taken_at=f"{DAY}T11:00:00", sensitive=True)
        d = self.add_photo(["선우"], taken_at=f"{DAY}T12:00:00", hidden=True)
        e = self.add_photo(["다른사람"], taken_at="2026-12-19T09:00:00", caption="다른 날", gps=(37.5, 127.0))
        return {"a": a, "b": b, "c": c, "d": d, "e": e}

    # ---- 1. 제한 없음(기본) = 기존 동작 유지 ----

    def test_empty_allowed_tags_keeps_full_visible_set(self):
        f = self.make_fixture()
        self.login(self.client, "viewer", "viewer-pw-123")
        ids, _ = self.ids_in_list(self.client)
        self.assertEqual(set(ids), {f["a"]["id"], f["b"]["id"], f["e"]["id"]})
        facets = self.call(self.client, "get", "/api/photos/facets").get_json()
        self.assertEqual(facets["total"], 3)
        self.assertIn("다른사람", {t["value"] for t in facets["tags"]})
        # 기존처럼 허용 목록에 없는 사진 상세·이미지도 열립니다
        resp = self.call(self.client, "get", f"/api/photos/{f['e']['id']}")
        self.assertEqual(resp.status_code, 200)
        resp = self.call(self.client, "get", f"/api/photos/{f['e']['id']}/image?size=s")
        self.assertNotEqual((resp.get_json() or {}).get("error"), "not found")

    # ---- 2. allowed_tags=["선우"] → 모든 목록·집계·단건·파일 차단 ----

    def test_allowed_tags_restrict_list_days_geo_facets_tags_and_neighbors(self):
        f = self.make_fixture()
        # 같은 날 허용된 사진과 다른 사진이 같이 있어도 그날 요약 원문은 내려 주지 않습니다
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO day_summaries (date, summary, photo_count, updated_at, model) VALUES (?, ?, 2, 't', 'm')",
                     (DAY, "그날 전체 사진을 요약한 문장"))
        conn.commit()
        conn.close()
        users.update_user(self.viewer["id"], allowed_tags=["선우"], db_path=self.users_db)
        self.login(self.client, "viewer", "viewer-pw-123")

        ids, data = self.ids_in_list(self.client)
        self.assertEqual(ids, [f["a"]["id"]])
        self.assertEqual(data["total"], 1)
        # 태그 필터와도 AND 결합 — 가족 태그가 붙은 B(허용 태그 없음)는 여전히 빠집니다
        ids, _ = self.ids_in_list(self.client, tag="가족")
        self.assertEqual(ids, [f["a"]["id"]])

        days = self.call(self.client, "get", "/api/photos/days").get_json()
        self.assertEqual(days["total"], 1)
        self.assertEqual(days["days"][0]["cover"], f["a"]["id"])
        self.assertEqual(days["days"][0]["count"], 1)
        self.assertEqual(days["years"], [2026])

        geo = self.call(self.client, "get", "/api/photos/geo").get_json()
        self.assertEqual(geo["total"], 1)
        self.assertEqual([p[0] for p in geo["points"]], [f["a"]["id"]])

        facets = self.call(self.client, "get", "/api/photos/facets").get_json()
        self.assertEqual(facets["total"], 1)
        self.assertEqual(facets["duplicates"], 0)
        self.assertNotIn("다른사람", {t["value"] for t in facets["tags"]})
        # facets 의 폴더·매체·연도도 허용 사진 범위로만 집계됩니다
        self.assertEqual(len(facets["folders"]), 1)
        self.assertEqual([y["value"] for y in facets["years"]], ["2026"])

        tags_resp = self.call(self.client, "get", "/api/photos/tags").get_json()
        self.assertEqual([t["cover"] for t in tags_resp["tags"]], [f["a"]["id"]] * len(tags_resp["tags"]))
        self.assertNotIn("다른사람", {t["tag"] for t in tags_resp["tags"]})

        counts = self.call(self.client, "get", "/api/photos/daily-counts?from=2026-12-01&to=2026-12-31").get_json()
        self.assertEqual(counts["days"], {DAY: 1})

        hidden_count = self.call(self.client, "get", f"/api/photos/day-hidden-count?day={DAY}").get_json()
        self.assertEqual(hidden_count["visible_count"], 1)

        day_tags = self.call(self.client, "get", f"/api/photos/day-tags/{DAY}").get_json()
        self.assertEqual(day_tags["photos"], 1)

        summary = self.call(self.client, "get", f"/api/photos/day-summary/{DAY}").get_json()
        self.assertIsNone(summary["summary"])
        self.assertEqual(summary["current_photo_count"], 1)

        # 이웃 조회: 허용된 A 만 범위 안, 허용되지 않은 B 는 현재 사진으로도 404
        nb = self.call(self.client, "get", f"/api/photos/{f['a']['id']}/neighbors").get_json()
        self.assertTrue(nb["in_scope"])
        self.assertIsNone(nb["prev"])
        self.assertIsNone(nb["next"])
        resp = self.call(self.client, "get", f"/api/photos/{f['b']['id']}/neighbors")
        self.assertEqual(resp.status_code, 404)

        folders = self.call(self.client, "get", "/api/photos/folders").get_json()["folders"]
        self.assertEqual(len(folders), 1)
        self.assertEqual(folders[0]["cover"], f["a"]["id"])
        self.assertEqual(folders[0]["count"], 1)

    def test_disallowed_photo_detail_thumbnail_and_video_blocked(self):
        f = self.make_fixture()
        b_video = self.add_photo(["가족"], media_type="video", subtitle="1\n00:00:00,000 --> 00:00:02,000\n안녕\n")
        a_video = self.add_photo(["선우"], media_type="video", taken_at=f"{DAY}T15:00:00")
        users.update_user(self.viewer["id"], allowed_tags=["선우"], db_path=self.users_db)
        self.login(self.client, "viewer", "viewer-pw-123")

        # 허용 태그 없는 사진: 상세·썸네일·동영상·자막·compat 모두 404 not found
        for path in (
            f"/api/photos/{f['b']['id']}",
            f"/api/photos/{f['b']['id']}/image?size=s",
            f"/api/photos/{f['b']['id']}/image?size=l",
            f"/api/photos/{b_video['id']}/video",
            f"/api/photos/{b_video['id']}/video?download=1",
            f"/api/photos/{b_video['id']}/subtitle.vtt",
            f"/api/photos/{b_video['id']}/video/compat/status",
            f"/api/photos/{b_video['id']}/video/compat",
        ):
            with self.subTest(path=path):
                resp = self.call(self.client, "get", path)
                self.assertEqual(resp.status_code, 404, path)
                body = resp.get_data(as_text=True)
                if path.endswith("/subtitle.vtt") and resp.mimetype != "application/json":
                    pass
                else:
                    self.assertEqual((resp.get_json() or {}).get("error"), "not found", path)

        # 허용 태그가 붙은 사진은 상세 200, 이미지/동영상은 권한 검사를 통과해 원본 조회 단계까지 갑니다
        resp = self.call(self.client, "get", f"/api/photos/{f['a']['id']}")
        self.assertEqual(resp.status_code, 200)
        resp = self.call(self.client, "get", f"/api/photos/{f['a']['id']}/image?size=s")
        self.assertNotEqual((resp.get_json() or {}).get("error"), "not found")
        resp = self.call(self.client, "get", f"/api/photos/{a_video['id']}/video")
        self.assertNotEqual((resp.get_json() or {}).get("error"), "not found")

    def test_sensitive_and_hidden_stay_blocked_even_with_allowed_tag(self):
        f = self.make_fixture()
        users.update_user(self.viewer["id"], allowed_tags=["선우"], db_path=self.users_db)
        self.login(self.client, "viewer", "viewer-pw-123")
        ids, _ = self.ids_in_list(self.client)
        self.assertEqual(ids, [f["a"]["id"]])
        for target in (f["c"], f["d"]):
            with self.subTest(target=target["id"]):
                self.assertEqual(self.call(self.client, "get", f"/api/photos/{target['id']}").status_code, 404)
                resp = self.call(self.client, "get", f"/api/photos/{target['id']}/image?size=s")
                self.assertEqual(resp.status_code, 404)
                self.assertEqual((resp.get_json() or {}).get("error"), "not found")
        # 비관리자는 show_sensitive=1 / show_hidden=1 을 보내도 소용 없습니다
        ids, _ = self.ids_in_list(self.client, show_sensitive=1, show_hidden=1)
        self.assertEqual(ids, [f["a"]["id"]])

    def test_admin_ignores_allowed_tags_and_sees_all(self):
        f = self.make_fixture()
        users.update_user(self.admin["id"], allowed_tags=["다른사람"], db_path=self.users_db)
        self.login(self.client, "boss", "boss-pw-123")
        ids, _ = self.ids_in_list(self.client)
        self.assertEqual(set(ids), {f["a"]["id"], f["b"]["id"], f["e"]["id"]})
        ids, _ = self.ids_in_list(self.client, show_sensitive=1, show_hidden=1)
        self.assertEqual(set(ids), {f["a"]["id"], f["b"]["id"], f["c"]["id"], f["d"]["id"], f["e"]["id"]})
        self.assertEqual(self.call(self.client, "get", f"/api/photos/{f['b']['id']}").status_code, 200)

    # ---- 3. 관리자 API · 즉시 반영 · 비관리자 403 ----

    def test_non_admin_cannot_change_allowed_tags(self):
        self.login(self.client, "viewer", "viewer-pw-123")
        resp = self.call(self.client, "put", f"/api/admin/users/{self.viewer['id']}/photo-tags",
                         json={"allowed_tags": ["가족"]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        resp = self.call(self.client, "patch", f"/api/admin/users/{self.viewer['id']}", json={"allowed_tags": ["가족"]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(users.get_allowed_tags(self.viewer["id"], db_path=self.users_db), [])

    def test_admin_put_updates_and_viewer_sees_it_immediately_without_relogin(self):
        f = self.make_fixture()
        viewer_client = dashboard_app.app.test_client()
        admin_client = dashboard_app.app.test_client()
        self.login(viewer_client, "viewer", "viewer-pw-123")
        self.login(admin_client, "boss", "boss-pw-123")
        ids, _ = self.ids_in_list(viewer_client)
        self.assertEqual(set(ids), {f["a"]["id"], f["b"]["id"], f["e"]["id"]})

        resp = self.call(admin_client, "put", f"/api/admin/users/{self.viewer['id']}/photo-tags",
                         json={"allowed_tags": " 선우 , 선우, "})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["user"]["allowed_tags"], ["선우"])
        self.assertNotIn("password_hash", data["user"])

        # 관리자 목록에도 실립니다
        listed = self.call(admin_client, "get", "/api/admin/users").get_json()["users"]
        by_name = {u["username"]: u for u in listed}
        self.assertEqual(by_name["viewer"]["allowed_tags"], ["선우"])
        self.assertEqual(by_name["boss"]["allowed_tags"], [])

        # 같은 viewer 세션에서 재로그인 없이 다음 요청부터 바로 적용됩니다
        ids, _ = self.ids_in_list(viewer_client)
        self.assertEqual(ids, [f["a"]["id"]])
        self.assertEqual(self.call(viewer_client, "get", f"/api/photos/{f['b']['id']}").status_code, 404)

        # 빈 목록으로 저장하면 즉시 제한 해제 (전체 열람)
        resp = self.call(admin_client, "put", f"/api/admin/users/{self.viewer['id']}/photo-tags",
                         json={"allowed_tags": []})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["user"]["allowed_tags"], [])
        ids, _ = self.ids_in_list(viewer_client)
        self.assertEqual(set(ids), {f["a"]["id"], f["b"]["id"], f["e"]["id"]})

    def test_admin_patch_accepts_allowed_tags_and_put_validates(self):
        admin_client = dashboard_app.app.test_client()
        self.login(admin_client, "boss", "boss-pw-123")
        resp = self.call(admin_client, "patch", f"/api/admin/users/{self.viewer['id']}",
                         json={"allowed_tags": ["가족", "선우"]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["user"]["allowed_tags"], ["가족", "선우"])
        resp = self.call(admin_client, "put", f"/api/admin/users/{self.viewer['id']}/photo-tags", json={})
        self.assertEqual(resp.status_code, 400)
        resp = self.call(admin_client, "put", "/api/admin/users/99999/photo-tags", json={"allowed_tags": ["가족"]})
        self.assertEqual(resp.status_code, 404)

    def test_tag_with_quote_and_case_matching(self):
        p = self.add_photo(["Mom's trip"])
        users.update_user(self.viewer["id"], allowed_tags=["mom's trip"], db_path=self.users_db)
        self.login(self.client, "viewer", "viewer-pw-123")
        ids, _ = self.ids_in_list(self.client)
        self.assertEqual(ids, [p["id"]])

    # ---- 4. N년 전 오늘·월별 개수도 허용 태그 범위로 ----

    def test_monthly_counts_and_on_this_day_respect_allowed_tags(self):
        a = self.add_photo(["선우"], taken_at="2025-12-18T09:00:00")
        b = self.add_photo(["가족"], taken_at="2025-12-18T10:00:00")
        self.add_photo(["선우"], taken_at="2025-12-18T11:00:00", sensitive=True)
        self.add_photo(["선우"], taken_at="2025-12-18T12:00:00", hidden=True)
        with dashboard_app.app.test_request_context("/api/photos"):
            with mock.patch.dict(photos._auth, {"is_admin": lambda: False, "allowed_tags": lambda: ["선우"]}):
                self.assertEqual(photos.monthly_photo_counts(), {"2025-12": 1})
                found = photos.photos_on_this_day(date(2026, 12, 18))
                self.assertEqual(found[2025]["total"], 1)
                self.assertEqual([it["id"] for it in found[2025]["items"]], [a["id"]])
            with mock.patch.dict(photos._auth, {"is_admin": lambda: False, "allowed_tags": lambda: []}):
                self.assertEqual(photos.monthly_photo_counts(), {"2025-12": 2})
                found = photos.photos_on_this_day(date(2026, 12, 18))
                self.assertEqual(found[2025]["total"], 2)
                self.assertEqual({it["id"] for it in found[2025]["items"]}, {a["id"], b["id"]})

    def test_daily_memory_blocked_for_tag_restricted_viewer(self):
        users.update_user(self.viewer["id"], allowed_tags=["선우"], db_path=self.users_db)
        viewer_client = dashboard_app.app.test_client()
        self.login(viewer_client, "viewer", "viewer-pw-123")
        for path in ("/api/daily-memory/status", "/api/daily-memory/video"):
            resp = self.call(viewer_client, "get", path)
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual((resp.get_json() or {}).get("code"), "tag_restricted")
        admin_client = dashboard_app.app.test_client()
        self.login(admin_client, "boss", "boss-pw-123")
        resp = self.call(admin_client, "get", "/api/daily-memory/status")
        self.assertEqual(resp.status_code, 200)

    # ---- 5. 관리자 UI(HTML) ----

    def test_admin_ui_only_and_wired(self):
        self.assertIn("/photo-tags", TEMPLATE)
        self.assertIn("submitUserPhotoTags", TEMPLATE)
        self.assertIn("userPhotoTagsInput-", TEMPLATE)
        self.assertIn("허용 사진 태그", TEMPLATE)
        self.assertIn("전체 열람", TEMPLATE)
        idx = TEMPLATE.index("id=\"userAdminPanel\"")
        self.assertGreater(TEMPLATE.rfind("{% if is_admin_user %}", 0, idx), TEMPLATE.rfind("{% endif %}", 0, idx))
        # 비관리자 화면에는 관리자 전용 패널이 아예 내려가지 않습니다
        viewer_client = dashboard_app.app.test_client()
        self.login(viewer_client, "viewer", "viewer-pw-123")
        resp = self.call(viewer_client, "get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn('id="userAdminPanel"', html)
        # 관리자 화면에는 패널과 편집 UI(스크립트)가 함께 내려갑니다
        admin_client = dashboard_app.app.test_client()
        self.login(admin_client, "boss", "boss-pw-123")
        resp = self.call(admin_client, "get", "/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="userAdminPanel"', html)
        self.assertIn("submitUserPhotoTags", html)
        self.assertIn("userPhotoTagsInput-", html)


if __name__ == "__main__":
    unittest.main()
