#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🐛 비관리자 사진 0장 · 랜덤 글 숨기기 버튼 회귀 테스트

1) 사진이 0장으로 보이던 원인
   - `afdaff0` 에서 서비스 상태 카드(관리자 전용)를 일반 사용자 HTML 에서 통째로 뺐는데,
     `refreshPhotoAdmin()` 이 사진 탭을 열 때마다 `document.getElementById('homeHealthRefresh').style ...` 를
     널 체크 없이 읽어 TypeError 가 났습니다. 그 예외 때문에 `initPhotos()` 가 `await refreshPhotoAdmin()`
     다음 줄(loadPhotoFacets · reloadPhotos)에 닿지 못해 사진 탭이 영영 비어 있었습니다.
     → 널 체크를 추가하고, 관리자 상태 확인이 실패해도 사진 목록은 불러오도록 initPhotos 를 try/catch 로 감쌉니다.
   - 서버 쪽은 `fungkmuri` 처럼 allowed_tags(["선우","서준","신미현","박세진"]) 가 설정된 계정에도
     그 태그가 붙은 사진을 정상적으로 돌려줍니다(0장 아님) — API 로 확인합니다.

2) 일반 사용자에게 보이던 랜덤 글 '🚫 숨김' 버튼
   - `renderHomePost`·`renderDiscoverItem`·`renderPosts` 가 관리자 여부와 무관하게 숨김 버튼을 그렸고,
     비관리자가 누르면 `/api/toggle-hide` 가 403 을 돌려주지만 화면에는 아무 일도 일어나지 않았습니다.
     → 숨김 버튼 HTML 과 `togglePostHide` 함수를 `is_admin_user` 로 감싸 일반 사용자 HTML 에서 아예 빼고,
       실패 응답(resp.ok 아님 · data.success 아님)은 화면을 바꾸지 않고 오류를 알리도록 고칩니다.
   - 백엔드 `/api/toggle-hide` 는 이미 관리자 전용(403 admin_required)이고 DB 도 바뀌지 않음을 확인합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_nonadmin_photos_and_random_hide.py' -v
"""

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest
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
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
# 운영 users.db 의 fungkmuri(신미현) 계정에 실제로 저장돼 있던 허용 태그
FUNG_TAGS = ["선우", "서준", "신미현", "박세진"]


def _render_dashboard(is_admin):
    with dashboard_app.app.test_request_context("/dashboard"):
        from flask import render_template, session
        session["authenticated"] = True
        session["username"] = "boss" if is_admin else "fungkmuri"
        session["display_name"] = "관리자" if is_admin else "신미현"
        session["role"] = "admin" if is_admin else "user"
        session["admin_authenticated"] = bool(is_admin)
        return render_template(
            "dashboard.html", server_git={},
            current_user={"username": session["username"], "display_name": session["display_name"],
                          "role": session["role"]},
            is_admin_user=is_admin, csrf_token="")


def _without_style(html):
    """공용 CSS(<style>)를 뺀 본문 + 스크립트 — 버튼이 실제로 HTML/JS 에 있는지만 봅니다."""
    return re.sub(r"<style>.*?</style>", "", html, flags=re.S)


def _fn(html, name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", html, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _parse_script(html):
    import esprima
    m = re.search(r"<script>\n(.*?)\n</script>", html, re.S)
    if m is None:
        raise AssertionError("메인 스크립트를 찾지 못했습니다")
    js = m.group(1).replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
    esprima.parseScript(js)


class NonAdminPhotoTabScriptTest(unittest.TestCase):
    """사진 탭이 관리자 상태 확인 예외로 멈추지 않는지 — 렌더된 HTML 기준."""

    def test_non_admin_html_has_no_health_refresh_and_refresh_guards_it(self):
        na = _render_dashboard(False)
        ad = _render_dashboard(True)
        self.assertNotIn('id="homeHealthRefresh"', na)
        self.assertIn('id="homeHealthRefresh"', ad)

        fn = _fn(na, "refreshPhotoAdmin")
        self.assertNotIn("document.getElementById('homeHealthRefresh').style", fn)
        self.assertIn("const healthRefreshBtn = document.getElementById('homeHealthRefresh');", fn)
        self.assertIn("if (healthRefreshBtn) healthRefreshBtn.style.display", fn)
        # 다른 관리자 전용 요소들도 계속 널 체크를 거칩니다
        self.assertIn("if (adminBar) adminBar.style.display", fn)
        self.assertIn("if (adminLoginBtn) adminLoginBtn.style.display", fn)

    def test_init_photos_loads_list_even_if_admin_status_check_fails(self):
        fn = _fn(_render_dashboard(False), "initPhotos")
        self.assertIn("try {\n      await refreshPhotoAdmin();\n    } catch (e) {", fn)
        idx_refresh = fn.index("await refreshPhotoAdmin();")
        idx_facets = fn.index("loadPhotoFacets();")
        idx_reload = fn.index("reloadPhotos();")
        self.assertLess(idx_refresh, idx_facets)
        self.assertLess(idx_facets, idx_reload)

    def test_rendered_scripts_parse_with_esprima(self):
        for is_admin in (False, True):
            with self.subTest(is_admin=is_admin):
                _parse_script(_render_dashboard(is_admin))


class RestrictedUserPhotoListTest(unittest.TestCase):
    """allowed_tags 가 설정된 일반 사용자(fungkmuri 와 같은 설정)도 사진을 정상적으로 봅니다."""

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
        self.user = users.create_user(
            "fungkmuri", "fung-pw-12345", display_name="신미현", role="user",
            allowed_tags=FUNG_TAGS, db_path=self.users_db)
        self.client = dashboard_app.app.test_client()

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password):
        resp = self.call("post", "/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def add_photo(self, tags=(), *, taken_at=f"{DAY}T09:00:00", sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"nonadmin-photo-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1]))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_fixture(self):
        a = self.add_photo(["선우", "가족"], taken_at=f"{DAY}T09:00:00")
        b = self.add_photo(["박세진"], taken_at=f"{DAY}T10:00:00")
        c = self.add_photo(["신미현", "서준"], taken_at=f"{DAY}T11:00:00")
        self.add_photo(["다른사람"], taken_at=f"{DAY}T12:00:00")          # 허용 태그 없음
        self.add_photo(["선우"], sensitive=True)                         # 민감 — 여전히 제외
        self.add_photo(["선우"], hidden=True)                            # 숨김 — 여전히 제외
        self.add_photo([], taken_at=f"{DAY}T13:00:00")                   # 태그 없음
        return [a, b, c]

    def test_restricted_user_sees_allowed_photos_not_zero(self):
        visible = self.make_fixture()
        self.login("fungkmuri", "fung-pw-12345")
        resp = self.call("get", "/api/photos?" + urlencode({"per_page": 50}))
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(sorted(it["id"] for it in data["items"]), sorted(visible))

    def test_restricted_user_home_random_photos_and_facets_return_items(self):
        visible = self.make_fixture()
        self.login("fungkmuri", "fung-pw-12345")
        # 대시보드 홈의 '랜덤 사진 · 동영상' 요청 모양
        resp = self.call("get", "/api/photos?" + urlencode(
            {"sort": "random", "type": "image", "per_page": 4, "seed": 12345}))
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        ids = {it["id"] for it in resp.get_json()["items"]}
        self.assertTrue(ids)
        self.assertTrue(ids <= set(visible))
        # 사진 탭이 처음 여는 facets — 0장이 아니라 허용 태그 기준 집계여야 합니다
        resp = self.call("get", "/api/photos/facets")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data.get("available"))
        self.assertEqual(data.get("total"), 3)


class NonAdminRandomHideButtonTest(unittest.TestCase):
    """일반 사용자 HTML 에서는 글 숨김 버튼·함수가 빠지고, 실패 응답은 성공처럼 보이지 않습니다."""

    HIDE_MARKERS = (
        "post-hide-btn", "togglePostHide", "/api/toggle-hide",
        "이 추천 글 숨기기", "이 글 숨기기", "포스트 숨기기/표시하기",
    )

    def test_non_admin_html_has_no_post_hide_button_or_handler(self):
        na = _render_dashboard(False)
        body = _without_style(na)
        for marker in self.HIDE_MARKERS:
            self.assertNotIn(marker, body, marker)
        self.assertIn("const SERVER_IS_ADMIN = false;", na)
        # 세 그리기 함수 모두 일반 사용자 HTML 에서는 숨김 버튼을 만들지 않습니다
        for name in ("renderHomePost", "renderDiscoverItem", "renderPosts"):
            fn = _fn(body, name)
            self.assertNotIn("post-hide-btn", fn, name)
            self.assertNotIn("togglePostHide", fn, name)

    def test_admin_html_keeps_post_hide_button_and_handler(self):
        ad = _render_dashboard(True)
        body = _without_style(ad)
        for marker in self.HIDE_MARKERS:
            self.assertIn(marker, body, marker)
        self.assertIn("const SERVER_IS_ADMIN = true;", ad)
        for name in ("renderHomePost", "renderDiscoverItem", "renderPosts"):
            fn = _fn(body, name)
            self.assertIn("post-hide-btn", fn, name)
            self.assertIn("togglePostHide", fn, name)

    def test_toggle_post_hide_checks_response_and_does_not_fake_success(self):
        fn = _fn(_render_dashboard(True), "togglePostHide")
        # 403 은 관리자 로그인 창으로 이어가는 기존 흐름 유지
        self.assertIn("if (resp.status === 403 && !retryAfterLogin)", fn)
        # 성공(resp.ok · data.success)일 때만 화면을 바꾸고, 실패는 오류로 알립니다
        self.assertIn("if (!resp.ok || !data.success)", fn)
        fail_at = fn.index("if (!resp.ok || !data.success)")
        branch = fn[fail_at:fn.index("const discoverItem")]
        self.assertIn("alert('오류: '", branch)
        self.assertIn("return;", branch)
        for mutation in (".remove(", "opacity", "textContent", "disabled"):
            self.assertNotIn(mutation, branch, mutation)
        # DOM 변경은 서버 응답을 읽은 뒤에만 일어납니다
        self.assertLess(fn.index("await readApiJson(resp)"), fn.index("discoverItem.remove()"))
        self.assertLess(fn.index("if (!resp.ok || !data.success)"), fn.index("discoverItem.remove()"))

    def test_template_still_has_the_three_render_functions(self):
        for name in ("renderHomePost", "renderDiscoverItem", "renderPosts", "togglePostHide"):
            self.assertIn(f"function {name}(", TEMPLATE, name)


class ToggleHidePermissionTest(unittest.TestCase):
    """백엔드 /api/toggle-hide 는 비관리자에게 403 admin_required, DB 는 그대로."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.archive_path = Path(self.tmp.name) / "archive.db"
        ac = sqlite3.connect(self.archive_path)
        ac.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY, is_hidden INTEGER)")
        ac.execute("INSERT INTO posts (id, is_hidden) VALUES (1, 0)")
        ac.commit()
        ac.close()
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

        def archive_conn():
            c = sqlite3.connect(self.archive_path)
            c.row_factory = sqlite3.Row
            return c

        p2 = mock.patch.object(dashboard_app, "get_db_connection", side_effect=archive_conn)
        p2.start()
        self.addCleanup(p2.stop)
        users.create_user("fungkmuri", "fung-pw-12345", display_name="신미현", role="user", db_path=self.users_db)
        self.client = dashboard_app.app.test_client()

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password):
        resp = self.call("post", "/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def post_hidden(self):
        conn = sqlite3.connect(self.archive_path)
        try:
            return conn.execute("SELECT is_hidden FROM posts WHERE id = 1").fetchone()[0]
        finally:
            conn.close()

    def test_non_admin_toggle_hide_is_403_and_posts_unchanged(self):
        self.login("fungkmuri", "fung-pw-12345")
        resp = self.call("post", "/api/toggle-hide", json={"id": 1})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "admin_required")
        self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertEqual(self.post_hidden(), 0)
        # 없는 글이어도 권한 검사가 먼저라 404 가 아니라 403 입니다
        resp = self.call("post", "/api/toggle-hide", json={"id": 999999})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

    def test_admin_toggle_hide_still_works(self):
        self.login("fungkmuri", "fung-pw-12345")
        with self.client.session_transaction() as sess:
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
        resp = self.call("post", "/api/toggle-hide", json={"id": 1})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("is_hidden"), 1)
        self.assertEqual(self.post_hidden(), 1)


if __name__ == "__main__":
    unittest.main()
