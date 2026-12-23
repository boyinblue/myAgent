#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""💬 VOC → GitHub 이슈 자동 생성 회귀 테스트

- github_voc 설정 검증·병합 저장(다른 섹션 보존)·토큰 평문 비노출·토큰 우선순위
- GitHub API mock: 성공 / 422 라벨 폴백 / 네트워크 실패 시 로컬 기록 보존·토큰 마스킹 / gh CLI 폴백
- 재시도(failed/pending), 이미 생성된 항목 409, 없는 항목 404
- 권한: 비관리자는 config 조회·수정·재시도 403, 본인 VOC 만 조회
- 5초 쿨다운, 입력 검증(제목 120자·내용 4000자·유형)
- dashboard.html id 중복 없음 · 관리자 설정 영역 격리 · voc.js esprima 구문 검사

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import requests  # noqa: E402

import app as dashboard_app  # noqa: E402
import voc  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
VOC_JS = (WEB_DASHBOARD_DIR / "static" / "voc.js").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
SECRET_TOKEN = "ghp_TestSecretToken1234567890abcdef"


class FakeResponse:
    def __init__(self, status_code=201, data=None, text=""):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text

    def json(self):
        return self._data


class VocTestCase(unittest.TestCase):
    """config.json·voc_items.json 을 임시 폴더로 바꿔 실제 파일·네트워크를 건드리지 않습니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(json.dumps({
            "other_section": {"keep": "yes"},
            "log_level": "INFO",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.items_path = Path(self.tmp.name) / ".runtime" / "voc_items.json"

        patchers = [
            mock.patch.object(voc, "CONFIG_PATH", self.config_path),
            mock.patch.object(voc, "ITEMS_FILE", self.items_path),
            mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": "", "GITHUB_TOKEN": "",
                                         "DASHBOARD_LOCAL_MODE": "0"}),
            mock.patch.object(voc, "gh_available", return_value=False),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        voc.reset_cooldown()
        self.addCleanup(voc.reset_cooldown)

        self.client = dashboard_app.app.test_client()

    def login(self, username="viewer", user_id=2, role="user", admin=None, display_name=None):
        is_admin = (role == "admin") if admin is None else admin
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user_id"] = user_id
            sess["username"] = username
            sess["display_name"] = display_name or username
            sess["role"] = role
            sess["admin_authenticated"] = bool(is_admin)
            if is_admin:
                sess["admin_last_active"] = time.time()

    def post_voc(self, **overrides):
        payload = {
            "category": "bug",
            "title": "사진 탭이 느립니다",
            "body": "첫 화면에서 썸네일이 늦게 뜹니다.",
            "context": {"tab": "photos"},
        }
        payload.update(overrides)
        return self.client.post("/api/voc", json=payload)

    def mock_github_ok(self, number=42, url=None):
        return FakeResponse(201, {
            "number": number,
            "html_url": url or f"https://github.com/boyinblue/myAgent/issues/{number}",
        })

    def write_section(self, section):
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["github_voc"] = section
        self.config_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


class VocConfigTest(VocTestCase):
    def test_defaults_and_no_token(self):
        view = voc.config_view()
        self.assertTrue(view["enabled"])
        self.assertEqual(view["repo"], "boyinblue/myAgent")
        self.assertFalse(view["token_configured"])
        self.assertEqual(view["token_source"], "none")
        self.assertFalse(view["gh_available"])
        self.assertIn("voc", view["labels"])

    def test_token_priority_env_voc_over_env_github_over_config(self):
        self.write_section({"repo": "boyinblue/myAgent", "token": "config-token"})
        view = voc.config_view()
        self.assertEqual(view["token_source"], "config")
        self.assertTrue(view["token_configured"])

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "env-github-token"}):
            view = voc.config_view()
            self.assertEqual(view["token_source"], "env")
            self.assertTrue(view["token_configured"])

        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": "env-voc-token", "GITHUB_TOKEN": "env-github-token"}):
            token, source = voc.resolve_token()
            self.assertEqual(token, "env-voc-token")
            self.assertEqual(source, "env")

    def test_config_view_uses_gh_when_no_token_and_gh_available(self):
        with mock.patch.object(voc, "gh_available", return_value=True):
            view = voc.config_view()
        self.assertEqual(view["token_source"], "gh")
        self.assertTrue(view["gh_available"])
        self.assertFalse(view["token_configured"])

    def test_save_config_merges_and_preserves_other_sections(self):
        view = voc.save_config({"repo": "owner/repo", "enabled": False, "token": SECRET_TOKEN})
        self.assertEqual(view["repo"], "owner/repo")
        self.assertFalse(view["enabled"])
        self.assertTrue(view["token_configured"])
        self.assertEqual(view["token_source"], "config")
        self.assertNotIn(SECRET_TOKEN, json.dumps(view))

        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["other_section"], {"keep": "yes"})
        self.assertEqual(saved["log_level"], "INFO")
        self.assertEqual(saved["github_voc"]["repo"], "owner/repo")
        self.assertEqual(saved["github_voc"]["token"], SECRET_TOKEN)
        self.assertFalse(saved["github_voc"]["enabled"])
        self.assertIn("voc", saved["github_voc"]["labels"])

    def test_empty_token_keeps_existing_and_clear_token_removes_it(self):
        voc.save_config({"token": SECRET_TOKEN})
        voc.save_config({"token": "", "enabled": True})
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["github_voc"]["token"], SECRET_TOKEN)

        view = voc.save_config({"clear_token": True, "token": "ignored-when-clear"})
        self.assertFalse(view["token_configured"])
        self.assertEqual(view["token_source"], "none")
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("token", saved["github_voc"])

    def test_invalid_repo_rejected(self):
        for bad in ("owneronly", "a/b/c", "bad repo/name", "owner/", "/name", "한글/저장소", ""):
            with self.subTest(repo=bad):
                with self.assertRaises(ValueError):
                    voc.save_config({"repo": bad})

    def test_config_endpoints_admin_only_and_never_expose_token(self):
        voc.save_config({"token": SECRET_TOKEN})
        self.login("viewer", 2, role="user")
        self.assertEqual(self.client.get("/api/voc/config").status_code, 403)
        self.assertEqual(self.client.get("/api/voc/config").get_json().get("code"), "admin_required")
        resp = self.client.put("/api/voc/config", json={"enabled": False})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

        self.login("boss", 1, role="admin")
        resp = self.client.get("/api/voc/config")
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        self.assertNotIn(SECRET_TOKEN, text)
        data = resp.get_json()
        self.assertEqual(data["token_source"], "config")
        self.assertTrue(data["token_configured"])
        self.assertNotIn("token", data)

        resp = self.client.put("/api/voc/config", json={"repo": "boyinblue/myAgent", "enabled": True})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(SECRET_TOKEN, resp.get_data(as_text=True))
        self.assertTrue(resp.get_json()["enabled"])

        resp = self.client.put("/api/voc/config", json={"repo": "not-a-repo"})
        self.assertEqual(resp.status_code, 400)

    def test_config_endpoints_require_login(self):
        resp = self.client.get("/api/voc/config")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")


class VocGithubCreationTest(VocTestCase):
    def setUp(self):
        super().setUp()
        self.login("viewer", 2, role="user", display_name="일반 사용자")

    def test_post_voc_creates_github_issue_with_labels_and_saves_locally(self):
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", return_value=self.mock_github_ok(77)) as post:
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["github_status"], "created")
        self.assertEqual(data["issue_number"], 77)
        self.assertEqual(data["issue_url"], "https://github.com/boyinblue/myAgent/issues/77")
        self.assertEqual(data["error"], "")

        self.assertEqual(post.call_count, 1)
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.github.com/repos/boyinblue/myAgent/issues")
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {SECRET_TOKEN}")
        self.assertEqual(kwargs["headers"]["Accept"], "application/vnd.github+json")
        self.assertEqual(kwargs["headers"]["X-GitHub-Api-Version"], "2022-11-28")
        self.assertEqual(kwargs["timeout"], 10)
        payload = kwargs["json"]
        self.assertEqual(payload["labels"], ["voc", "bug"])
        self.assertIn("사진 탭이 느립니다", payload["title"])
        self.assertIn("첫 화면에서 썸네일이 늦게 뜹니다.", payload["body"])
        self.assertIn("photos", payload["body"])

        items = json.loads(self.items_path.read_text(encoding="utf-8"))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["author_username"], "viewer")
        self.assertEqual(item["author_name"], "일반 사용자")
        self.assertEqual(item["author_id"], 2)
        self.assertEqual(item["category"], "bug")
        self.assertEqual(item["title"], "사진 탭이 느립니다")
        self.assertEqual(item["context"], {"tab": "photos"})
        self.assertEqual(item["github_status"], "created")
        self.assertEqual(item["issue_number"], 77)

    def test_category_label_mapping_feature_and_other(self):
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", side_effect=[
                    self.mock_github_ok(1), self.mock_github_ok(2),
                ]) as post:
            self.assertEqual(self.post_voc(category="feature", title="기능 추가").status_code, 201)
            voc.reset_cooldown()
            self.assertEqual(self.post_voc(category="other", title="기타 의견").status_code, 201)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["labels"], ["voc", "enhancement"])
        self.assertEqual(post.call_args_list[1].kwargs["json"]["labels"], ["voc", "question"])

    def test_422_with_labels_retries_once_without_labels(self):
        responses = [
            FakeResponse(422, {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "labels"}]}),
            self.mock_github_ok(88),
        ]
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", side_effect=responses) as post:
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["github_status"], "created")
        self.assertEqual(data["issue_number"], 88)
        self.assertEqual(post.call_count, 2)
        first_payload = post.call_args_list[0].kwargs["json"]
        second_payload = post.call_args_list[1].kwargs["json"]
        self.assertIn("labels", first_payload)
        self.assertNotIn("labels", second_payload)
        self.assertEqual(first_payload["title"], second_payload["title"])

    def test_network_failure_preserves_local_record_and_masks_token(self):
        error = requests.ConnectionError(f"connection failed for token {SECRET_TOKEN}")
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", side_effect=error):
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["github_status"], "failed")
        self.assertIsNone(data["issue_number"])
        self.assertEqual(data["issue_url"], "")
        self.assertTrue(data["error"])
        self.assertNotIn(SECRET_TOKEN, json.dumps(data))

        items = json.loads(self.items_path.read_text(encoding="utf-8"))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["github_status"], "failed")
        self.assertNotIn(SECRET_TOKEN, items[0]["error"])
        self.assertEqual(items[0]["title"], "사진 탭이 느립니다")

        # 목록에서도 확인 가능
        listing = self.client.get("/api/voc").get_json()
        self.assertEqual(listing["items"][0]["github_status"], "failed")
        self.assertNotIn(SECRET_TOKEN, json.dumps(listing))

    def test_http_401_error_summary_never_leaks_token(self):
        fake = FakeResponse(401, {"message": f"Bad credentials: {SECRET_TOKEN}"})
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", return_value=fake):
            resp = self.post_voc()
        data = resp.get_json()
        self.assertEqual(data["github_status"], "failed")
        self.assertIn("401", data["error"])
        self.assertNotIn(SECRET_TOKEN, data["error"])

    def test_disabled_config_saves_pending_without_calling_github(self):
        self.write_section({"enabled": False, "repo": "boyinblue/myAgent"})
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post") as post:
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["github_status"], "pending")
        post.assert_not_called()

    def test_no_token_and_no_gh_fails_with_safe_message(self):
        resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["github_status"], "failed")
        self.assertIn("토큰", data["error"])
        self.assertEqual(len(json.loads(self.items_path.read_text(encoding="utf-8"))), 1)

    def test_gh_cli_fallback_creates_issue_and_parses_number(self):
        proc = mock.Mock(returncode=0, stdout="https://github.com/boyinblue/myAgent/issues/123\n", stderr="")
        with mock.patch.object(voc, "gh_available", return_value=True), \
                mock.patch.object(voc.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(voc.subprocess, "run", return_value=proc) as run:
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["github_status"], "created")
        self.assertEqual(data["issue_number"], 123)
        self.assertEqual(data["issue_url"], "https://github.com/boyinblue/myAgent/issues/123")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:4], ["/usr/bin/gh", "issue", "create", "--repo"])
        self.assertIn("boyinblue/myAgent", cmd)
        self.assertIn("--label", cmd)
        self.assertIn("voc,bug", cmd)

    def test_gh_cli_fallback_retries_without_labels_on_label_error(self):
        fail = mock.Mock(returncode=1, stdout="", stderr="could not add label: 'voc' not found")
        ok = mock.Mock(returncode=0, stdout="https://github.com/boyinblue/myAgent/issues/124\n", stderr="")
        with mock.patch.object(voc, "gh_available", return_value=True), \
                mock.patch.object(voc.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(voc.subprocess, "run", side_effect=[fail, ok]) as run:
            resp = self.post_voc()
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["issue_number"], 124)
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("--label", run.call_args_list[1].args[0])

    def test_retry_endpoint_admin_only_and_updates_item(self):
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", side_effect=requests.ConnectionError("boom")):
            first = self.post_voc().get_json()
        voc_id = first["id"]
        self.assertEqual(first["github_status"], "failed")

        # 비관리자는 재시도 불가
        resp = self.client.post(f"/api/voc/{voc_id}/retry")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

        self.login("boss", 1, role="admin")
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", return_value=self.mock_github_ok(99)) as post:
            resp = self.client.post(f"/api/voc/{voc_id}/retry")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["github_status"], "created")
        self.assertEqual(data["issue_number"], 99)
        self.assertEqual(post.call_count, 1)

        items = json.loads(self.items_path.read_text(encoding="utf-8"))
        self.assertEqual(items[0]["github_status"], "created")
        self.assertEqual(items[0]["issue_number"], 99)

        # 이미 생성된 항목은 409
        resp = self.client.post(f"/api/voc/{voc_id}/retry")
        self.assertEqual(resp.status_code, 409)

        # 없는 항목은 404
        resp = self.client.post("/api/voc/does-not-exist/retry")
        self.assertEqual(resp.status_code, 404)

    def test_retry_works_for_pending_item_when_disabled(self):
        self.write_section({"enabled": False, "repo": "boyinblue/myAgent"})
        first = self.post_voc().get_json()
        self.assertEqual(first["github_status"], "pending")
        self.login("boss", 1, role="admin")
        with mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN}), \
                mock.patch.object(voc.requests, "post", return_value=self.mock_github_ok(55)):
            resp = self.client.post(f"/api/voc/{first['id']}/retry")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["github_status"], "created")


class VocValidationAndCooldownTest(VocTestCase):
    def setUp(self):
        super().setUp()
        self.login("viewer", 2, role="user")
        post_patcher = mock.patch.object(voc.requests, "post", return_value=FakeResponse(201, {
            "number": 5, "html_url": "https://github.com/boyinblue/myAgent/issues/5"}))
        self.post = post_patcher.start()
        self.addCleanup(post_patcher.stop)
        env_patcher = mock.patch.dict(os.environ, {"GITHUB_VOC_TOKEN": SECRET_TOKEN})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_input_validation(self):
        cases = [
            {"title": ""},
            {"title": "x" * 121},
            {"body": ""},
            {"body": "y" * 4001},
            {"category": "invalid"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                resp = self.post_voc(**overrides)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.get_json())

        # 경계값은 통과
        self.assertEqual(self.post_voc(title="x" * 120, body="y" * 4000).status_code, 201)

    def test_context_is_sanitized_and_optional(self):
        resp = self.post_voc(context={"tab": "settings", "nested": {"a": 1}, "big": "z" * 1000})
        self.assertEqual(resp.status_code, 201)
        ctx = resp.get_json()["item"]["context"]
        self.assertEqual(ctx["tab"], "settings")
        self.assertNotIn("nested", ctx)
        self.assertLessEqual(len(ctx["big"]), voc.MAX_CONTEXT_VALUE_LEN)

        # context 없이도 등록됩니다
        voc.reset_cooldown()
        resp = self.post_voc(title="화면 정보 없음", context=None)
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.get_json()["item"]["context"], {})

    def test_cooldown_blocks_same_user_for_5_seconds_but_not_others(self):
        fake_now = [1_700_000_000.0]
        with mock.patch.object(voc, "_now", side_effect=lambda: fake_now[0]):
            self.assertEqual(self.post_voc().status_code, 201)
            resp = self.post_voc()
            self.assertEqual(resp.status_code, 429)
            self.assertIn("retry_after", resp.get_json())
            self.assertGreater(resp.get_json()["retry_after"], 0)
            self.assertTrue(resp.headers.get("Retry-After"))

            # 다른 사용자는 바로 등록 가능
            self.login("other", 3, role="user")
            self.assertEqual(self.post_voc(title="다른 사용자 글").status_code, 201)

            # 같은 사용자가 5초 뒤에는 다시 가능
            self.login("viewer", 2, role="user")
            fake_now[0] += voc.COOLDOWN_SECONDS + 0.1
            self.assertEqual(self.post_voc(title="5초 뒤 글").status_code, 201)

    def test_items_are_capped_at_200(self):
        for index in range(205):
            voc._insert_item({"id": f"id-{index}", "title": f"t{index}"})
        items = json.loads(self.items_path.read_text(encoding="utf-8"))
        self.assertEqual(len(items), 200)
        self.assertEqual(items[0]["id"], "id-204")


class VocAccessTest(VocTestCase):
    def setUp(self):
        super().setUp()
        items = [
            {"id": "a1", "created_at": "2026-12-20T10:00:00+00:00", "author_id": 2,
             "author_username": "viewer", "author_name": "일반 사용자", "category": "bug",
             "title": "내 글 1", "body": "내용 1", "context": {"tab": "photos"},
             "github_status": "created", "issue_number": 11,
             "issue_url": "https://github.com/boyinblue/myAgent/issues/11", "error": ""},
            {"id": "b1", "created_at": "2026-12-20T11:00:00+00:00", "author_id": 3,
             "author_username": "other", "author_name": "다른 사용자", "category": "feature",
             "title": "남의 글", "body": "내용 2", "context": {},
             "github_status": "failed", "issue_number": None, "issue_url": "", "error": "실패"},
        ]
        voc._save_items(items)

    def test_requires_login(self):
        self.assertEqual(self.client.get("/api/voc").status_code, 401)
        self.assertEqual(self.client.post("/api/voc", json={"title": "x", "body": "y"}).status_code, 401)
        self.assertEqual(self.client.post("/api/voc/a1/retry").status_code, 401)

    def test_non_admin_sees_only_own_items_and_no_sensitive_hidden_fields(self):
        self.login("viewer", 2, role="user")
        resp = self.client.get("/api/voc")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([item["id"] for item in data["items"]], ["a1"])
        text = resp.get_data(as_text=True).lower()
        self.assertNotIn('"sensitive"', text)
        self.assertNotIn('"hidden"', text)

    def test_admin_sees_all_items(self):
        self.login("boss", 1, role="admin")
        resp = self.client.get("/api/voc")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([item["id"] for item in resp.get_json()["items"]], ["a1", "b1"])
        self.assertEqual(resp.get_json()["count"], 2)


class VocTemplateAndJsTest(unittest.TestCase):
    """dashboard.html · voc.js 배선과 비관리자 격리 확인."""

    def _render(self, is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            return render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)

    def test_required_elements_and_wiring_exist(self):
        for needle in (
            'id="vocOpenBtn"', 'onclick="openVocModal()"',
            'id="vocModal"', 'id="vocForm"', 'id="vocCategoryInput"', 'id="vocTitleInput"',
            'id="vocBodyInput"', 'id="vocIncludeContext"', 'id="vocSubmitBtn"', 'id="vocFormNote"',
            'id="vocResult"', 'id="vocPanel"', 'id="vocStatusLine"', 'id="vocNewBtn"',
            'id="vocRefreshBtn"', 'id="vocList"', 'id="vocConfigBox"', 'id="vocRepoInput"',
            'id="vocEnabledInput"', 'id="vocTokenInput"', 'id="vocClearToken"',
            'id="vocTokenBadge"', 'id="vocGhBadge"', 'id="vocConfigSaveBtn"', 'id="vocConfigNote"',
            "filename='voc.js'", "window.vocPanel.open()",
        ):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle} 가 없습니다")

    def test_all_html_ids_are_unique(self):
        # 본문 마크업 끝은 메인 인라인 스크립트 앞입니다 (head 의 theme.js <script src> 는 본문 밖이므로 건너뜁니다)
        markup = TEMPLATE[:TEMPLATE.index("<script>\n")]
        ids = re.findall(r'\bid="([^"]+)"', markup)
        duplicates = sorted({value for value in ids if ids.count(value) > 1})
        self.assertEqual(duplicates, [], f"중복 id: {duplicates}")
        voc_ids = [value for value in ids if value.startswith("voc")]
        self.assertGreaterEqual(len(voc_ids), 20)

    def test_voc_config_box_isolated_in_admin_block(self):
        idx = TEMPLATE.index('id="vocConfigBox"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if, "VOC 설정/토큰 영역이 관리자 블록 안에 없습니다")
        # 토큰 입력·저장 버튼도 같은 관리자 블록 안에 있어야 합니다
        for needle in ('id="vocTokenInput"', 'id="vocRepoInput"', 'id="vocEnabledInput"',
                       'id="vocConfigSaveBtn"', 'id="vocClearToken"'):
            pos = TEMPLATE.index(needle)
            self.assertTrue(open_if < pos < close_if, f"{needle} 가 관리자 블록 밖에 있습니다")

    def test_non_admin_render_hides_admin_voc_config(self):
        html = self._render(False)
        self.assertIn('id="vocOpenBtn"', html)
        self.assertIn('id="vocModal"', html)
        self.assertNotIn('id="vocConfigBox"', html)
        self.assertNotIn('id="vocTokenInput"', html)
        self.assertNotIn("vocConfigSaveBtn", html)
        # 직전 커밋 원칙: 비관리자 화면에 민감·숨김 사진 관련 문구가 없어야 합니다
        body = html[html.index("</style>"):html.index("<script>\n")]
        self.assertNotIn("민감", body)
        self.assertNotIn("숨김 사진", body)

    def test_admin_render_shows_admin_voc_config(self):
        html = self._render(True)
        for needle in ('id="vocConfigBox"', 'id="vocTokenInput"', 'id="vocRepoInput"',
                       'id="vocEnabledInput"', 'id="vocConfigSaveBtn"', 'id="vocTokenBadge"'):
            self.assertIn(needle, html)

    def test_voc_js_uses_expected_endpoints_and_guards(self):
        for needle in (
            "fetch('/api/voc'", "fetch('/api/voc/config'", "/retry",
            "window.openVocModal =", "window.closeVocModal =", "window.vocPanel =",
            "data-voc-retry", "includeCtx", "ensureAdmin(",
        ):
            self.assertIn(needle, VOC_JS, f"voc.js 에 {needle} 가 없습니다")

    def test_voc_js_passes_esprima(self):
        import esprima
        js = VOC_JS.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    def test_main_script_still_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
