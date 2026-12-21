#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""민감 사진 자동 해제 차단 · 복구 · 관리자 승인 추천 · 사람 사진 판정 강화 회귀 테스트

- AI 분석(save_result)은 민감 표시를 1 → 0 으로 자동으로 풀지 않습니다 (auto_unmark_sensitive 기록도 없음)
- AI 분석이 sensitive=true 이면 지금처럼 sensitive=1 로 잠급니다 (auto_mark_sensitive)
- restore_auto_unmarked: dry-run 은 DB 를 바꾸지 않고, apply 는 sensitive=1 로 되돌리고 restore_sensitive 기록
- 새 API(/api/photos/sensitive/...) 는 관리자(is_admin)만 부를 수 있습니다 — 2차 비밀번호 없음 (비관리자·일반 role → 403 admin_required)
- 관리자는 아무 2차 잠금 해제 없이도 민감 사진 보기·필터·검토·복구·승인·해제를 할 수 있습니다
- unmark-approve 는 명시한 sha256 만 풀고 나머지는 sensitive=1 로 둠 (빈 목록 400)
- unmark-dismiss 는 sensitive=1 을 유지하고 추천 목록에서 뺌
- 사람 사진 판정 강화: 복합 category('풍경·인물'), has_person, caption fallback, 사람 관련 태그(셀카·커플·웨딩·아내·친구들)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import json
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
from _login_helper import login_viewer  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
NEW_ENDPOINTS = (
    ("get", "/api/photos/sensitive/auto-unmarked"),
    ("get", "/api/photos/sensitive/unmark-candidates"),
    ("post", "/api/photos/sensitive/restore"),
    ("post", "/api/photos/sensitive/auto-unmarked-dismiss"),
    ("post", "/api/photos/sensitive/unmark-approve"),
    ("post", "/api/photos/sensitive/unmark-dismiss"),
)


def _raw(caption, category="풍경", has_person=False, people=None, tags=None, sensitive=False):
    return json.dumps({"caption": caption, "category": category, "has_person": has_person,
                       "people": people if people is not None else [], "tags": tags or [],
                       "sensitive": sensitive}, ensure_ascii=False)


class SensitiveReviewApiTest(unittest.TestCase):
    """실제 Flask test client 로 새 API 와 photo_ai 도우미를 부릅니다."""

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
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

    # ---- 도우미 ----

    def add_photo(self, caption, ai_tags=(), user_tags=(), raw=None, sensitive=False, file_name=None):
        self._n += 1
        sha = hashlib.sha256(f"sensitive-review-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            fname = file_name or f"IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/{fname}", fname))
            raw_text = raw if raw is not None else _raw(caption, tags=list(ai_tags))
            conn.execute("INSERT INTO photo_ai (sha256, model, caption, raw, analyzed_at) VALUES (?, 'm', ?, ?, ?)",
                         (sha, caption, raw_text, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in ai_tags])
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')",
                             [(sha, t) for t in user_tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def record_auto_unmark_log(self, p):
        conn = pix.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO photo_auto_log (created_at, action, photo_id, sha256, target, detail) "
                "VALUES (?, 'auto_unmark_sensitive', ?, ?, ?, ?)",
                (pix.now_iso(), p["id"], p["sha256"], f"SSD:2026/12/IMG_{p['id']}.JPG", "AI 비인물 사진 민감 해제"))
            conn.commit()
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)
            sess.pop("sensitive_until", None)   # 2차 비밀번호는 없어졌습니다 — 세션에 남아 있어도 쓰지 않습니다

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def is_sensitive(self, sha):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT sensitive FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            return bool(row and row["sensitive"])
        finally:
            conn.close()

    def auto_log(self, action=None):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            if action:
                return conn.execute("SELECT * FROM photo_auto_log WHERE action = ? ORDER BY id", (action,)).fetchall()
            return conn.execute("SELECT * FROM photo_auto_log ORDER BY id").fetchall()
        finally:
            conn.close()

    # ---- 1. 자동 민감 해제 차단 ----

    def test_ai_non_person_result_never_auto_unmarks_sensitive_photo(self):
        raw = _raw("바다 풍경", tags=["바다"])
        p = self.add_photo("바다 풍경", ai_tags=["바다"], raw=raw, sensitive=True)
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "model", {
                "caption": "바다 풍경", "text": None, "raw": raw, "tags": ["풍경", "바다"], "sensitive": False,
            }, photo_id=p["id"])
        finally:
            conn.close()
        self.assertTrue(self.is_sensitive(p["sha256"]))                  # 그대로 잠겨 있음
        self.assertEqual(self.auto_log("auto_unmark_sensitive"), [])     # 자동 해제 기록 없음
        # 추천 목록에는 올라갑니다 (관리자 승인 후에만 해제)
        conn = pix.connect(self.db_path)
        try:
            self.assertIn(p["sha256"], photo_ai.non_people_sensitive(conn))
            self.assertIn(p["sha256"], photo_ai.unmark_candidates(conn))
        finally:
            conn.close()

    def test_ai_non_person_result_does_not_touch_non_sensitive_photo(self):
        raw = _raw("바다 풍경", tags=["바다"])
        p = self.add_photo("바다 풍경", ai_tags=["바다"], raw=raw, sensitive=False)
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "model", {
                "caption": "바다 풍경", "text": None, "raw": raw, "tags": ["풍경", "바다"], "sensitive": False,
            }, photo_id=p["id"])
        finally:
            conn.close()
        self.assertFalse(self.is_sensitive(p["sha256"]))
        self.assertEqual(self.auto_log(), [])

    def test_ai_sensitive_true_still_marks_photo(self):
        p = self.add_photo("물놀이 사진", ai_tags=["물놀이"], sensitive=False)
        conn = pix.connect(self.db_path)
        try:
            photo_ai.save_result(conn, p["sha256"], "model", {
                "caption": "물놀이 사진", "text": None, "raw": "{}", "tags": ["물놀이"], "sensitive": True,
            }, photo_id=p["id"])
        finally:
            conn.close()
        self.assertTrue(self.is_sensitive(p["sha256"]))
        logs = self.auto_log("auto_mark_sensitive")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["sha256"], p["sha256"])

    # ---- 2. 자동 해제된 사진 복구 ----

    def test_restore_auto_unmarked_dry_run_then_apply(self):
        p = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=False)
        self.record_auto_unmark_log(p)
        conn = pix.connect(self.db_path)
        try:
            items = photo_ai.auto_unmarked_photos(conn)
            self.assertEqual([it["sha256"] for it in items], [p["sha256"]])
            self.assertEqual(items[0]["photo_id"], p["id"])
            self.assertIn("path", items[0])
            self.assertIn("caption", items[0])
            self.assertIn("tags", items[0])
            self.assertIn("logged_at", items[0])
            self.assertIn("detail", items[0])

            dry = photo_ai.restore_auto_unmarked(conn, None, dry_run=True)
            self.assertEqual(dry["count"], 1)
            self.assertEqual(dry["restored"], 0)
            self.assertFalse(self.is_sensitive(p["sha256"]))            # dry-run 은 바꾸지 않음
            self.assertEqual(self.auto_log("restore_sensitive"), [])

            res = photo_ai.restore_auto_unmarked(conn, [p["sha256"]], dry_run=False)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["restored"], 1)
        finally:
            conn.close()
        self.assertTrue(self.is_sensitive(p["sha256"]))
        logs = self.auto_log("restore_sensitive")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["sha256"], p["sha256"])
        # 다시 잠겼으니 복구 목록에서는 빠집니다
        conn = pix.connect(self.db_path)
        try:
            self.assertEqual(photo_ai.auto_unmarked_photos(conn), [])
        finally:
            conn.close()

    def test_auto_unmarked_api_and_restore_endpoint(self):
        p = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=False)
        self.record_auto_unmark_log(p)
        self.make_admin(True)
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertEqual(item["sha256"], p["sha256"])
        self.assertEqual(item["photo_id"], p["id"])
        self.assertTrue(item["path"].startswith("SSD:"))
        self.assertEqual(item["caption"], "바다 풍경")
        self.assertIn("바다", item["tags"])
        self.assertTrue(item["logged_at"])
        self.assertIn("detail", item)

        # 이미 다시 잠긴 사진은 목록에서 빠집니다
        p2 = self.add_photo("바다 풍경 2", ai_tags=["바다"], sensitive=True)
        self.record_auto_unmark_log(p2)
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual([it["sha256"] for it in data["items"]], [p["sha256"]])

        resp = self.call("post", "/api/photos/sensitive/restore", json={"sha256s": [p["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["restored"], 1)
        self.assertTrue(self.is_sensitive(p["sha256"]))
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual(data["total"], 0)

    def test_auto_unmarked_dismiss_endpoint_validation_and_persistent_removal(self):
        p = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=False)
        other = self.add_photo("파스타", ai_tags=["파스타"], sensitive=False)
        self.record_auto_unmark_log(p)
        self.record_auto_unmark_log(other)
        self.make_admin(True)

        # 잘못된 목록·빈 목록은 400 (암묵 전체 처리 없음)
        for body in ({}, {"sha256s": []}, {"sha256s": "all"}, {"all": True}, {"sha256s": ["not-a-sha"]}):
            with self.subTest(body=body):
                resp = self.call("post", "/api/photos/sensitive/auto-unmarked-dismiss", json=body)
                self.assertEqual(resp.status_code, 400)
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual(data["total"], 2)

        resp = self.call("post", "/api/photos/sensitive/auto-unmarked-dismiss", json={"sha256s": [p["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        out = resp.get_json()
        self.assertTrue(out["ok"])
        self.assertEqual(out["dismissed"], 1)
        self.assertFalse(self.is_sensitive(p["sha256"]))          # 민감 표시는 풀린 상태 그대로
        # 다시 불러와도 빠져 있습니다 (sensitive 가 0 인데도)
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual([it["sha256"] for it in data["items"]], [other["sha256"]])
        conn = pix.connect(self.db_path)
        try:
            self.assertIn(p["sha256"], photo_ai.dismissed_auto_unmarked_shas(conn))
            self.assertEqual([it["sha256"] for it in photo_ai.auto_unmarked_photos(conn)], [other["sha256"]])
        finally:
            conn.close()
        # 이미 뺀 사진을 또 뺴도 오류 없이 dismissed 0
        resp = self.call("post", "/api/photos/sensitive/auto-unmarked-dismiss", json={"sha256s": [p["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["dismissed"], 0)

    def test_restore_and_dismiss_remove_auto_unmarked_items_on_reload(self):
        restore_me = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=False)
        dismiss_me = self.add_photo("파스타", ai_tags=["파스타"], sensitive=False)
        self.record_auto_unmark_log(restore_me)
        self.record_auto_unmark_log(dismiss_me)
        self.make_admin(True)
        resp = self.call("post", "/api/photos/sensitive/restore", json={"sha256s": [restore_me["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["restored"], 1)
        resp = self.call("post", "/api/photos/sensitive/auto-unmarked-dismiss",
                         json={"sha256s": [dismiss_me["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        data = self.call("get", "/api/photos/sensitive/auto-unmarked").get_json()
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["items"], [])
        self.assertTrue(self.is_sensitive(restore_me["sha256"]))

    # ---- 3. 권한: 비관리자 → 403 admin_required ----

    def test_all_new_endpoints_require_admin(self):
        cand = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        self.make_admin(False)
        for method, path in NEW_ENDPOINTS:
            kw = {"json": {}} if method == "post" else {}
            with self.subTest(method=method, path=path):
                resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 403)
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertTrue(self.is_sensitive(cand["sha256"]))   # 아무것도 바뀌지 않음
        self.assertEqual(self.auto_log(), [])

    def test_role_user_is_rejected_even_with_admin_flag(self):
        """역할이 'user' 인 계정은 admin_authenticated 가 True 여도 관리자가 아닙니다."""
        cand = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = True
        for method, path in NEW_ENDPOINTS:
            kw = {"json": {"sha256s": [cand["sha256"]]}} if method == "post" else {}
            with self.subTest(method=method, path=path):
                resp = self.call(method, path, **kw)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertTrue(self.is_sensitive(cand["sha256"]))
        self.assertEqual(self.auto_log(), [])

    def test_admin_without_any_second_password_can_use_all_sensitive_endpoints(self):
        """관리자(is_admin)이기만 하면 2차 비밀번호 없이 검토 API 를 모두 쓸 수 있습니다."""
        cand = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        cand2 = self.add_photo("파스타", ai_tags=["파스타"], sensitive=True)
        p = self.add_photo("바다 풍경 2", ai_tags=["바다"], sensitive=False)
        self.record_auto_unmark_log(p)
        self.make_admin(True)   # 2차 비밀번호 잠금 해제(sensitive_until) 없이 관리자 로그인만

        resp = self.call("get", "/api/photos/sensitive/auto-unmarked")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([it["sha256"] for it in resp.get_json()["items"]], [p["sha256"]])

        resp = self.call("post", "/api/photos/sensitive/restore", json={"sha256s": [p["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["restored"], 1)
        self.assertTrue(self.is_sensitive(p["sha256"]))

        resp = self.call("get", "/api/photos/sensitive/unmark-candidates")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(cand["sha256"], [it["sha256"] for it in resp.get_json()["items"]])

        resp = self.call("post", "/api/photos/sensitive/unmark-approve", json={"sha256s": [cand["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["unmarked"], 1)
        self.assertFalse(self.is_sensitive(cand["sha256"]))

        resp = self.call("post", "/api/photos/sensitive/unmark-dismiss", json={"sha256s": [cand2["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["dismissed"], 1)
        self.assertTrue(self.is_sensitive(cand2["sha256"]))

    def test_sensitive_unlock_endpoint_is_admin_only_compat_shim(self):
        self.make_admin(False)
        resp = self.call("post", "/api/admin/sensitive/unlock", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.make_admin(True)
        resp = self.call("post", "/api/admin/sensitive/unlock", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        self.assertGreater(resp.get_json()["seconds_left"], 0)

    def test_admin_views_and_filters_sensitive_photos_without_second_password(self):
        secret = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        normal = self.add_photo("공원 풍경", ai_tags=["공원"], sensitive=False)

        # 비관리자: 민감 사진은 목록·상세·이미지 어디에도 없고, 민감 필터는 403 admin_required
        self.make_admin(False)
        status = self.call("get", "/api/admin/status").get_json()
        # 비관리자 응답에는 민감 사진 기능을 알 수 있는 상태 필드를 넣지 않습니다
        for key in ("sensitive_unlocked", "sensitive_configured", "sensitive_seconds_left"):
            self.assertNotIn(key, status)
        ids = [it["id"] for it in self.call("get", "/api/photos?per_page=60").get_json()["items"]]
        self.assertEqual(ids, [normal["id"]])
        ids = [it["id"] for it in self.call("get", "/api/photos?show_sensitive=1&per_page=60").get_json()["items"]]
        self.assertEqual(ids, [normal["id"]])   # 비관리자의 show_sensitive=1 은 무시
        for path in ("/api/photos?sensitive_only=1", "/api/photos?has=sensitive",
                     "/api/photos/geo?has=sensitive", "/api/photos/days?has=sensitive",
                     f"/api/photos/{normal['id']}/neighbors?has=sensitive"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        resp = self.call("get", f"/api/photos/{secret['id']}")
        self.assertEqual(resp.status_code, 404)
        resp = self.call("get", f"/api/photos/{secret['id']}/image?size=s")
        self.assertEqual(resp.status_code, 404)
        resp = self.call("post", "/api/photos/sensitive", json={"ids": [secret["id"]], "sensitive": False})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.assertTrue(self.is_sensitive(secret["sha256"]))

        # 관리자: 2차 비밀번호(잠금 해제) 없이 보기·필터·상세·해제 모두 허용
        self.make_admin(True)
        status = self.call("get", "/api/admin/status").get_json()
        self.assertTrue(status["sensitive_unlocked"])
        self.assertTrue(status["sensitive_configured"])
        self.assertGreater(status["sensitive_seconds_left"], 0)
        ids = [it["id"] for it in self.call("get", "/api/photos?sensitive_only=1&per_page=60").get_json()["items"]]
        self.assertEqual(ids, [secret["id"]])
        ids = [it["id"] for it in self.call("get", "/api/photos?has=sensitive&per_page=60").get_json()["items"]]
        self.assertEqual(ids, [secret["id"]])
        ids = [it["id"] for it in self.call("get", "/api/photos?show_sensitive=1&per_page=60").get_json()["items"]]
        self.assertIn(secret["id"], ids)
        self.assertEqual(self.call("get", "/api/photos/geo?has=sensitive").status_code, 200)
        self.assertEqual(self.call("get", "/api/photos/days?has=sensitive").status_code, 200)
        self.assertEqual(self.call("get", f"/api/photos/{secret['id']}?show_sensitive=1").status_code, 200)
        resp = self.call("get", f"/api/photos/{secret['id']}/image?size=s&show_sensitive=1")
        self.assertNotEqual((resp.get_json() or {}).get("error"), "not found")
        resp = self.call("post", "/api/photos/sensitive", json={"ids": [secret["id"]], "sensitive": False})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.is_sensitive(secret["sha256"]))

    # ---- 4. 추천 목록 · 승인 · 유지 ----

    def test_unmark_candidates_excludes_people_and_approve_only_explicit_list(self):
        sea = self.add_photo("바다와 하늘 풍경", ai_tags=["바다", "하늘"], sensitive=True)
        food = self.add_photo("테이블 위의 파스타와 커피", ai_tags=["파스타", "커피"], sensitive=True)
        person = self.add_photo("웃고 있는 두 남자", ai_tags=["공원"], raw=_raw("웃고 있는 두 남자", tags=["공원"]),
                                sensitive=True)
        self.make_admin(True)

        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        shas = [it["sha256"] for it in data["items"]]
        self.assertEqual(data["total"], 2)
        self.assertIn(sea["sha256"], shas)
        self.assertIn(food["sha256"], shas)
        self.assertNotIn(person["sha256"], shas)
        item = next(it for it in data["items"] if it["sha256"] == sea["sha256"])
        self.assertEqual(item["photo_id"], sea["id"])
        self.assertEqual(item["caption"], "바다와 하늘 풍경")
        self.assertIn("바다", item["ai_tags"])
        self.assertTrue(item["path"].startswith("SSD:"))

        # 명시한 한 장만 승인 → 나머지는 그대로 잠김
        resp = self.call("post", "/api/photos/sensitive/unmark-approve", json={"sha256s": [sea["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        out = resp.get_json()
        self.assertEqual(out["unmarked"], 1)
        self.assertFalse(self.is_sensitive(sea["sha256"]))
        self.assertTrue(self.is_sensitive(food["sha256"]))
        self.assertTrue(self.is_sensitive(person["sha256"]))
        logs = self.auto_log("manual_approve_unmark_sensitive")
        self.assertEqual([row["sha256"] for row in logs], [sea["sha256"]])

        # 사람 사진을 억지로 승인해도 풀리지 않음 (비인물 판정만 승인 가능)
        resp = self.call("post", "/api/photos/sensitive/unmark-approve", json={"sha256s": [person["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["unmarked"], 0)
        self.assertTrue(self.is_sensitive(person["sha256"]))

        # 남은 추천은 food 한 장
        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        self.assertEqual([it["sha256"] for it in data["items"]], [food["sha256"]])

    def test_unmark_approve_and_restore_require_explicit_sha_list(self):
        self.make_admin(True)
        for path in ("/api/photos/sensitive/unmark-approve", "/api/photos/sensitive/restore",
                     "/api/photos/sensitive/unmark-dismiss"):
            for body in ({}, {"sha256s": []}, {"sha256s": "all"}, {"all": True}, {"sha256s": ["not-a-sha"]}):
                with self.subTest(path=path, body=body):
                    resp = self.call("post", path, json=body)
                    self.assertEqual(resp.status_code, 400)

    def test_unmark_dismiss_keeps_locked_and_hides_from_candidates(self):
        sea = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        food = self.add_photo("파스타", ai_tags=["파스타"], sensitive=True)
        self.make_admin(True)
        resp = self.call("post", "/api/photos/sensitive/unmark-dismiss", json={"sha256s": [sea["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["dismissed"], 1)
        self.assertTrue(self.is_sensitive(sea["sha256"]))       # 잠금 유지
        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        self.assertEqual([it["sha256"] for it in data["items"]], [food["sha256"]])
        conn = pix.connect(self.db_path)
        try:
            self.assertIn(sea["sha256"], photo_ai.dismissed_review_shas(conn))
            self.assertNotIn(sea["sha256"], photo_ai.unmark_candidates(conn))
            self.assertIn(sea["sha256"], photo_ai.non_people_sensitive(conn))   # 판정 자체는 비인물
        finally:
            conn.close()

    def test_unmark_approve_and_dismiss_remove_items_from_candidates_on_reload(self):
        sea = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        food = self.add_photo("파스타", ai_tags=["파스타"], sensitive=True)
        self.make_admin(True)
        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        self.assertEqual(data["total"], 2)

        resp = self.call("post", "/api/photos/sensitive/unmark-approve", json={"sha256s": [sea["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["unmarked"], 1)
        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        self.assertEqual([it["sha256"] for it in data["items"]], [food["sha256"]])
        self.assertEqual(data["total"], 1)

        resp = self.call("post", "/api/photos/sensitive/unmark-dismiss", json={"sha256s": [food["sha256"]]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["dismissed"], 1)
        data = self.call("get", "/api/photos/sensitive/unmark-candidates").get_json()
        self.assertEqual(data["items"], [])
        self.assertEqual(data["total"], 0)

    def test_candidates_pagination(self):
        items = [self.add_photo(f"바다 풍경 {i}", ai_tags=["바다"], sensitive=True) for i in range(3)]
        self.make_admin(True)
        data = self.call("get", "/api/photos/sensitive/unmark-candidates?limit=2&offset=0").get_json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["items"]), 2)
        data2 = self.call("get", "/api/photos/sensitive/unmark-candidates?limit=2&offset=2").get_json()
        self.assertEqual(len(data2["items"]), 1)
        got = {it["sha256"] for it in data["items"] + data2["items"]}
        self.assertEqual(got, {it["sha256"] for it in items})

    # ---- 5. CLI 일괄 해제는 기본 미리보기 ----

    def test_cli_unmark_defaults_to_dry_run_and_logs_admin_approval(self):
        p = self.add_photo("바다 풍경", ai_tags=["바다"], sensitive=True)
        conn = pix.connect(self.db_path)
        try:
            res = photo_ai.unmark_non_people_sensitive(conn)     # 기본 dry_run=True
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["unmarked"], 0)
            self.assertTrue(self.is_sensitive(p["sha256"]))
            res = photo_ai.unmark_non_people_sensitive(conn, dry_run=False)
            self.assertEqual(res["unmarked"], 1)
        finally:
            conn.close()
        self.assertFalse(self.is_sensitive(p["sha256"]))
        self.assertEqual(self.auto_log("auto_unmark_sensitive"), [])
        logs = self.auto_log("manual_approve_unmark_sensitive")
        self.assertEqual([row["sha256"] for row in logs], [p["sha256"]])

    # ---- 6. 화면 배선 ----

    def test_dashboard_template_has_sensitive_review_ui(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        for needle in ("photoSensitiveReviewBox", "photoRestoreList", "photoRestoreApply", "photoRestoreDismiss",
                       "photoUnmarkCandidatesList", "photoUnmarkApprove", "photoUnmarkDismiss",
                       "/api/photos/sensitive/auto-unmarked", "/api/photos/sensitive/unmark-candidates",
                       "/api/photos/sensitive/restore", "/api/photos/sensitive/unmark-approve",
                       "/api/photos/sensitive/unmark-dismiss", "/api/photos/sensitive/auto-unmarked-dismiss",
                       "검토 완료 (목록에서 빼기)", "applyAutoUnmarkedDismiss", "applyAutoUnmarkedDismissOne",
                       "applyUnmarkDismissOne", "removeSensitiveReviewItems", "남은 검토 대상이 없습니다."):
            self.assertIn(needle, html)
        # 예전 '전체 비인물 민감 해제' 버튼·엔드포인트는 없어졌습니다 (승인 없이 모두 풀던 경로)
        self.assertNotIn("photoUnmarkNonPeopleBtn", html)
        self.assertNotIn("/api/photos/unmark-non-people", html)
        # 일회성 '민감 사진 전부 숨김으로 전환' 버튼·함수는 없어졌습니다
        self.assertNotIn("photoSensitiveToHiddenBtn", html)
        self.assertNotIn("applySensitiveToHidden", html)

    def test_dashboard_template_removes_reviewed_items_immediately(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        m = re.search(r"function removeSensitiveReviewItems\(.*?\n  \}", html, flags=re.S)
        self.assertIsNotNone(m, "removeSensitiveReviewItems 함수를 찾지 못했습니다")
        self.assertIn("renderSensitiveReview()", m.group(0))
        # 복구(restore) · 검토 완료(auto-unmarked-dismiss) · 승인(unmark-approve) · 추천 제외(unmark-dismiss)
        # 모두 처리한 항목을 같은 도우미로 즉시 화면에서 뺍니다 (서버에도 반영되어 다시 불러와도 없음)
        for fn in ("applyRestoreSensitive", "dismissAutoUnmarkedShas", "applyUnmarkApprove", "dismissUnmarkCandidatesShas"):
            fm = re.search(rf"async function {fn}\(.*?\n  \}}", html, flags=re.S)
            self.assertIsNotNone(fm, f"{fn} 함수를 찾지 못했습니다")
            self.assertIn("removeSensitiveReviewItems(", fm.group(0), fn)
        # 항목별 빠른 버튼(검토 완료 / 제외)도 있습니다
        self.assertIn("applyAutoUnmarkedDismissOne('", html)
        self.assertIn("applyUnmarkDismissOne('", html)

    def test_dashboard_template_has_no_second_sensitive_password_prompt(self):
        html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        m = re.search(r"async function unlockSensitive\(\)\s*\{.*?\n  \}", html, flags=re.S)
        self.assertIsNotNone(m, "unlockSensitive 함수를 찾지 못했습니다")
        body = m.group(0)
        self.assertNotIn("askPassword", body)        # 2차 비밀번호 창을 띄우지 않습니다
        self.assertNotIn("sensitive_configured", body)
        self.assertIn("adminLogin", body)            # 관리자가 아니면 일반 관리자 로그인 창만
        self.assertNotIn("민감 사진 비밀번호", html)
        self.assertNotIn("/api/admin/sensitive/unlock", html)
        self.assertIn('id="restartServerBtn"', html)


class PersonDetectionTest(unittest.TestCase):
    """사람 사진 판정 강화 단위 테스트."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def add_sensitive(self, caption, ai_tags=(), user_tags=(), raw_obj=None):
        self._n += 1
        sha = hashlib.sha256(f"person-detection-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/P_{pid}.jpg", f"P_{pid}.jpg"))
            raw = json.dumps(raw_obj, ensure_ascii=False) if raw_obj is not None else None
            conn.execute("INSERT INTO photo_ai (sha256, model, caption, raw, analyzed_at) VALUES (?, 'm', ?, ?, ?)",
                         (sha, caption, raw, pix.now_iso()))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in ai_tags])
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')",
                             [(sha, t) for t in user_tags])
            pix.mark_sensitive(conn, [sha])
            conn.commit()
            return sha
        finally:
            conn.close()

    # ---- 복합 category ----

    def test_compound_category_preserves_person(self):
        tags = photo_ai.tags_from_parsed({"category": "풍경·인물", "people": [], "tags": ["바다"]}, 12)
        self.assertIn("인물", tags)
        tags = photo_ai.tags_from_parsed({"category": "인물/음식", "people": [], "tags": []}, 12)
        self.assertIn("인물", tags)
        tags = photo_ai.tags_from_parsed({"category": "음식·풍경", "people": [], "tags": ["파스타"]}, 12)
        self.assertEqual(tags[0], "음식")
        self.assertNotIn("인물", tags)

    # ---- has_person ----

    def test_has_person_true_adds_person_tag_even_with_scenery_category(self):
        tags = photo_ai.tags_from_parsed({"category": "풍경", "has_person": True, "people": [], "tags": ["바다"]}, 12)
        self.assertIn("인물", tags)
        tags = photo_ai.tags_from_parsed({"category": "음식", "has_person": "true", "people": [], "tags": ["파스타"]}, 12)
        self.assertIn("인물", tags)
        tags = photo_ai.tags_from_parsed({"category": "풍경", "people": ["아이"], "tags": []}, 12)
        self.assertIn("아이", tags)
        # has_person false + 사람 낱말 없음 → 인물 없음
        tags = photo_ai.tags_from_parsed({"category": "풍경", "has_person": False, "people": [], "tags": ["바다"]}, 12)
        self.assertNotIn("인물", tags)

    # ---- caption fallback ----

    def test_caption_fallback(self):
        self.assertTrue(photo_ai._caption_has_person("웃고 있는 두 남자"))
        self.assertTrue(photo_ai._caption_has_person("아이와 엄마가 공원에 있다"))
        self.assertFalse(photo_ai._caption_has_person("사람이 없는 해변 풍경"))
        self.assertFalse(photo_ai._caption_has_person("테이블 위의 파스타와 커피"))
        self.assertFalse(photo_ai._caption_has_person("인물이 없는 풍경"))
        self.assertFalse(photo_ai._caption_has_person("사람이 없는 빈 방"))
        self.assertFalse(photo_ai._caption_has_person("아이스크림과 딸기 케이크"))
        self.assertFalse(photo_ai._caption_has_person(""))

    # ---- 사람 관련 태그 ----

    def test_person_tag_synonyms(self):
        for tag in ("셀카", "커플", "웨딩", "아내", "친구들", "남자", "사람", "할머니", "결혼식",
                    "인물사진", "단체사진", "프로필", "신랑", "군인", "학생", "아들", "딸", "엄마", "아빠", "육아"):
            self.assertTrue(photo_ai._has_person_tag([tag]), tag)
        for tag in ("풍경", "바다", "아이스크림", "딸기", "형광등", "파스타", "커피"):
            self.assertFalse(photo_ai._has_person_tag([tag]), tag)

    # ---- non_people_sensitive: raw/caption/tag 종합 ----

    def test_non_people_sensitive_excludes_people_in_raw_caption_or_tags(self):
        blocked_has_person = self.add_sensitive(
            "바다가 보이는 풍경", ["바다"],
            raw_obj={"caption": "바다가 보이는 풍경", "category": "풍경", "has_person": True,
                     "people": [], "tags": ["바다"], "sensitive": False})
        blocked_people = self.add_sensitive(
            "바다 풍경", ["바다"],
            raw_obj={"caption": "바다 풍경", "category": "풍경", "has_person": False,
                     "people": ["아이"], "tags": [], "sensitive": False})
        blocked_cat = self.add_sensitive(
            "바다 풍경", ["바다"],
            raw_obj={"caption": "바다 풍경", "category": "풍경·인물", "people": [],
                     "tags": [], "sensitive": False})
        blocked_caption = self.add_sensitive(
            "아이와 엄마가 공원에 있다", ["공원"],
            raw_obj={"caption": "아이와 엄마가 공원에 있다", "category": "풍경", "has_person": False,
                     "people": [], "tags": ["공원"], "sensitive": False})
        blocked_tag = self.add_sensitive(
            "바다 풍경", ["바다", "셀카"],
            raw_obj={"caption": "바다 풍경", "category": "풍경", "people": [],
                     "tags": ["바다", "셀카"], "sensitive": False})
        blocked_user_tag = self.add_sensitive(
            "바다 풍경", ["바다"], user_tags=["친구들"],
            raw_obj={"caption": "바다 풍경", "category": "풍경", "people": [],
                     "tags": ["바다"], "sensitive": False})
        blocked_raw_tag = self.add_sensitive(
            "바다 풍경", ["바다"],
            raw_obj={"caption": "바다 풍경", "category": "풍경", "people": [],
                     "tags": ["바다", "남자"], "sensitive": False})   # '남자' 는 TAG_STOPWORDS 로 DB 태그에서 빠짐
        blocked_nude = self.add_sensitive(
            "바다 풍경", ["바다"],
            raw_obj={"caption": "바다 풍경", "category": "풍경", "people": [],
                     "tags": ["바다"], "sensitive": True})
        ok_scenery = self.add_sensitive(
            "사람이 없는 해변 풍경", ["바다", "해변"],
            raw_obj={"caption": "사람이 없는 해변 풍경", "category": "풍경", "has_person": False,
                     "people": [], "tags": ["바다", "해변"], "sensitive": False})
        ok_food = self.add_sensitive(
            "테이블 위의 파스타와 커피", ["파스타", "커피"],
            raw_obj={"caption": "테이블 위의 파스타와 커피", "category": "음식", "has_person": False,
                     "people": [], "tags": ["파스타", "커피"], "sensitive": False})
        conn = pix.connect(self.db_path)
        try:
            got = set(photo_ai.non_people_sensitive(conn))
        finally:
            conn.close()
        for sha in (blocked_has_person, blocked_people, blocked_cat, blocked_caption,
                    blocked_tag, blocked_user_tag, blocked_raw_tag, blocked_nude):
            self.assertNotIn(sha, got)
        self.assertIn(ok_scenery, got)
        self.assertIn(ok_food, got)


if __name__ == "__main__":
    unittest.main()
