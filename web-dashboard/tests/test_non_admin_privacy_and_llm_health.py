#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""비관리자 민감·숨김 사진 완전 비노출 + LLM 서버 Health Check 회귀 테스트

1) 비관리자(로그인한 일반 사용자·비로그인)에게는 민감·숨김 사진 기능의 존재를 알 수 있는
   화면 요소·API 응답 필드가 전혀 없어야 합니다.
   - 렌더링된 /dashboard HTML: 민감/숨김 사진 관련 버튼·필터·배지·관리 화면이 없음
   - API JSON: sensitive·hidden 필드/카운트/상태 힌트가 없음 (관리자는 그대로 동작)
2) LLM 서버(llm-dashboard) 마지막 요청 성공·마지막 응답 끊김 시각을 기록하고
   Health Check(설정 탭 + 메인 미니) 에 LLM 서버 항목으로 보여 줍니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import llm_health  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
DAY = "2026-12-18"


class NonAdminPrivacyApiTest(unittest.TestCase):
    """비관리자 API 응답에 민감·숨김 사진 힌트가 새지 않는지 실제 Flask client 로 확인."""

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
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, taken_at=f"{DAY}T09:00:00", *, sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"privacy-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha256": sha}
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

    def test_non_admin_responses_have_no_sensitive_or_hidden_hints(self):
        normal = self.add_photo()
        sensitive = self.add_photo(sensitive=True)
        hidden = self.add_photo(hidden=True)
        self.make_admin(False)

        resp = self.call("get", "/api/photos?per_page=60")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual([it["id"] for it in data["items"]], [normal["id"]])
        item = data["items"][0]
        self.assertNotIn("sensitive", item)
        self.assertNotIn("hidden", item)

        # 상세에도 민감·숨김 필드 없음
        resp = self.call("get", f"/api/photos/{normal['id']}")
        self.assertEqual(resp.status_code, 200)
        detail = resp.get_json()
        self.assertNotIn("sensitive", detail)
        self.assertNotIn("hidden", detail)
        # 민감·숨김 사진은 404
        self.assertEqual(self.call("get", f"/api/photos/{sensitive['id']}").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{hidden['id']}").status_code, 404)

        # 목록·선택지·하루씩·태그·일별 개수 응답에 sensitive/hidden 힌트 없음
        for path in ("/api/photos/facets", "/api/photos/days", "/api/photos/tags",
                     f"/api/photos/daily-counts?from={DAY}&to={DAY}",
                     f"/api/photos/day-hidden-count?day={DAY}"):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, 200)
                text = resp.get_data(as_text=True).lower()
                self.assertNotIn("sensitive", text)
                self.assertNotIn("hidden_count", text)
                self.assertNotIn('"hidden"', text)

        # 관리자 상태 응답에도 민감 사진 관련 필드가 없음
        status = self.call("get", "/api/admin/status").get_json()
        for key in ("sensitive_unlocked", "sensitive_configured", "sensitive_seconds_left"):
            self.assertNotIn(key, status)

    def test_admin_still_gets_sensitive_and_hidden_fields_and_actions(self):
        normal = self.add_photo()
        sensitive = self.add_photo(sensitive=True)
        hidden = self.add_photo(hidden=True)
        self.make_admin(True)

        data = self.call("get", "/api/photos?per_page=60&show_hidden=1").get_json()
        by_id = {it["id"]: it for it in data["items"]}
        self.assertIn(normal["id"], by_id)
        self.assertIn(hidden["id"], by_id)
        self.assertNotIn(sensitive["id"], by_id)   # show_sensitive 없이는 민감 사진 제외
        self.assertIs(by_id[normal["id"]]["sensitive"], False)
        self.assertIs(by_id[normal["id"]]["hidden"], False)
        self.assertIs(by_id[hidden["id"]]["hidden"], True)

        detail = self.call("get", f"/api/photos/{normal['id']}").get_json()
        self.assertIs(detail["sensitive"], False)
        self.assertIs(detail["hidden"], False)

        status = self.call("get", "/api/admin/status").get_json()
        self.assertTrue(status["sensitive_unlocked"])
        self.assertGreater(status["sensitive_seconds_left"], 0)


class NonAdminPrivacyTemplateTest(unittest.TestCase):
    """렌더링된 dashboard.html (비관리자/관리자) 에서 민감·숨김 사진 UI 가 완전히 갈리는지 확인."""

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

    def _body_markup(self, html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_non_admin_dashboard_markup_has_no_sensitive_hidden_photo_ui(self):
        html = self._render(False)
        body = self._body_markup(html)
        for needle in ('id="photoAdminBar"', 'id="photoFolderMarkBtn"', 'id="photoSensitiveBtn"',
                       'id="dayHiddenBar"', 'id="photoSelAdmin"', 'markSelectedPhotos(true)',
                       'markSelectedHidden(true)', 'togglePhotoSensitive()',
                       '<option value="sensitive">', '<option value="hidden">',
                       'id="photoHiddenRulesBox"', 'id="photoSensitiveReviewBox"',
                       'id="settingsPhotoManageGroup"', 'id="photoManageSensitiveBtn"',
                       'id="settingsCardPhotoCleanup"', 'id="settingsCardPhotoMissing"',
                       'id="settingsCardPhotoFaces"', 'id="settingsCardPlugins"',
                       'id="settingsFaceLocalBadge"', 'plugin-item'):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 남아 있습니다")
        self.assertNotIn("민감", body)
        self.assertNotIn("숨김 사진", body)
        # 관리자 버튼·관리자 전용 제목·숨김 글 도구도 일반 사용자 HTML 에는 아예 렌더되지 않습니다
        for needle in ('id="photoAdminLoginBtn"', 'id="hiddenPostsToggleBtn"', 'id="hideCandidatesBtn"',
                       'id="hideCandidatesPanel"', '🔐 관리자 전용', 'id="adminLoginModal"'):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 남아 있습니다")
        self.assertNotIn("관리자", body)

    def test_admin_dashboard_markup_keeps_sensitive_hidden_photo_ui(self):
        html = self._render(True)
        body = self._body_markup(html)
        for needle in ('id="photoAdminBar"', 'id="photoFolderMarkBtn"', 'id="photoSensitiveBtn"',
                       'id="dayHiddenBar"', 'id="photoSelAdmin"', 'markSelectedPhotos(true)',
                       'markSelectedHidden(true)', 'togglePhotoSensitive()',
                       '<option value="sensitive">', '<option value="hidden">',
                       'id="photoHiddenRulesBox"', 'id="photoSensitiveReviewBox"',
                       'id="settingsPhotoManageGroup"', 'id="photoAdminLoginBtn"', 'id="hiddenPostsToggleBtn"',
                       'id="hideCandidatesBtn"', 'id="hideCandidatesPanel"', '🔐 관리자 전용',
                       'id="adminLoginModal"'):
            self.assertIn(needle, body, f"관리자 화면에 {needle} 가 없습니다")
        # 설정 탭 안의 🛠 사진 관리 카드 그룹은 템플릿의 관리자 전용 블록 안에 있습니다
        group = TEMPLATE.index('id="settingsPhotoManageGroup"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, group)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, group)
        self.assertLess(group, close_if)
        self.assertLess(body.index('id="tab-settings"'), body.index('id="settingsPhotoManageGroup"'))

    def test_day_hidden_controls_and_fetch_are_admin_gated(self):
        m = re.search(r"async function loadDayHiddenStatus\(\)\s*\{.*?\n  \}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m)
        body = m.group(0)
        guard = body.find("if (!photoState.admin)")
        fetch = body.find("/api/photos/day-hidden-count")
        self.assertGreaterEqual(guard, 0)
        self.assertLess(guard, fetch, "비관리자가 day-hidden-count 를 요청할 수 있습니다")
        m = re.search(r"function renderDayHiddenControls\(\)\s*\{.*?\n  \}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m)
        self.assertIn("if (!admin) { bar.innerHTML = ''; bar.style.display = 'none'; return; }", m.group(0))

    def test_non_admin_js_does_not_reference_removed_elements_unguarded(self):
        # 비관리자 HTML 에서 빠지는 관리자 전용 요소는 JS 가 없어도 안전하게(null 검사) 다룹니다
        self.assertIn("const adminBar = document.getElementById('photoAdminBar');\n    if (adminBar)", TEMPLATE)
        self.assertIn("const selAdmin = document.getElementById('photoSelAdmin');\n    if (selAdmin)", TEMPLATE)

    def test_template_admin_guards_wrap_sensitive_hidden_ui(self):
        for needle in ('id="photoSensitiveBtn"', 'id="photoAdminBar"', 'id="dayHiddenBar"',
                       'id="photoSelAdmin"', '<option value="sensitive">', '<option value="hidden">',
                       'id="photoHiddenRulesBox"', 'id="photoSensitiveReviewBox"'):
            idx = TEMPLATE.index(needle)
            open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
            close_if = TEMPLATE.index("{% endif %}", open_if)
            self.assertLess(open_if, idx)
            self.assertLess(idx, close_if, f"{needle} 가 관리자 블록 안에 없습니다")


class LlmHealthRecordTest(unittest.TestCase):
    """llm_health 기록·영속화·독립 타임스탬프·동시성."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "llm_health.json"
        llm_health.reset_probe_cache()

    def _state(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_success_and_disconnect_timestamps_are_independent(self):
        t1 = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
        t2 = t1 + timedelta(minutes=5)
        t3 = t2 + timedelta(minutes=5)
        self.assertTrue(llm_health.record_success("photo_ai", latency_ms=1234, path=self.path, now=t1))
        llm_health.record_disconnect("faces", "ConnectionError: refused", path=self.path, now=t2)
        state = self._state()
        self.assertEqual(state["last_success_at"], t1.isoformat(timespec="seconds"))
        self.assertEqual(state["last_disconnect_at"], t2.isoformat(timespec="seconds"))
        self.assertEqual(state["last_source"], "photo_ai")
        self.assertEqual(state["latency_ms"], 1234)
        self.assertEqual(state["last_disconnect_source"], "faces")
        self.assertIn("ConnectionError", state["last_error"])

        # 이후 성공이 와도 끊김 시각은 그대로 남고 성공 시각만 갱신됩니다
        llm_health.record_success("stt", latency_ms=500, path=self.path, now=t3)
        state = self._state()
        self.assertEqual(state["last_success_at"], t3.isoformat(timespec="seconds"))
        self.assertEqual(state["last_disconnect_at"], t2.isoformat(timespec="seconds"))

    def test_probe_failure_updates_disconnect_but_never_overwrites_success(self):
        t1 = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
        t2 = t1 + timedelta(seconds=45)
        llm_health.record_success("photo_ai", path=self.path, now=t1)
        llm_health.record_probe(False, latency_ms=2500, error="ReadTimeout", path=self.path, now=t2)
        state = self._state()
        self.assertEqual(state["last_success_at"], t1.isoformat(timespec="seconds"))
        self.assertEqual(state["last_disconnect_at"], t2.isoformat(timespec="seconds"))
        self.assertEqual(state["last_disconnect_source"], "health")
        self.assertFalse(state["probe_ok"])
        self.assertEqual(state["probe_error"], "ReadTimeout")

        # 프로브 성공도 실패 기록을 지우지 않고 probe_ok 만 바꿉니다
        t3 = t2 + timedelta(seconds=45)
        llm_health.record_probe(True, latency_ms=20, path=self.path, now=t3)
        state = self._state()
        self.assertTrue(state["probe_ok"])
        self.assertEqual(state["probe_error"], "")
        self.assertEqual(state["last_success_at"], t1.isoformat(timespec="seconds"))

    def test_io_failure_never_raises(self):
        # 경로가 디렉터리라 쓰기가 실패해도 예외를 던지지 않습니다
        self.assertFalse(llm_health.record_success("x", path=self.tmp.name))
        self.assertFalse(llm_health.record_disconnect("x", "err", path=self.tmp.name))
        self.assertFalse(llm_health.record_probe(False, error="err", path=self.tmp.name))
        self.assertEqual(llm_health._load(self.tmp.name), {})

    def test_concurrent_writes_keep_valid_json(self):
        errors = []

        def worker(i):
            try:
                for j in range(15):
                    if (i + j) % 3 == 0:
                        llm_health.record_disconnect(f"w{i}", f"err {j}", path=self.path)
                    else:
                        llm_health.record_success(f"w{i}", latency_ms=i * 10 + j, path=self.path)
            except Exception as exc:   # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        state = self._state()
        self.assertTrue(state.get("last_success_at"))
        self.assertTrue(state.get("last_disconnect_at"))
        # tmp 파일이 남지 않습니다 (원자적 교체)
        leftovers = [p.name for p in Path(self.tmp.name).iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class LlmHealthServiceStatusTest(unittest.TestCase):
    """Health Check LLM 서버 상태·배지·프로브 캐시."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "llm_health.json"
        llm_health.reset_probe_cache()
        self.base = "http://llm.test:8770/v1"
        self.token = "tok"

    def _probe(self, ok, checked_at=None, latency=15, error="", cached=False):
        return {"configured": True, "ok": ok, "status_code": 200 if ok else None, "latency_ms": latency,
                "error": error, "checked_at": checked_at, "cached": cached}

    def test_not_configured_and_pending_labels(self):
        svc = llm_health.service_status(base_url="", token="", path=self.path)
        self.assertEqual((svc["name"], svc["status"], svc["short"]), ("LLM 서버", "not_configured", "미설정"))
        self.assertIn("마지막 성공 기록 없음", svc["detail"])
        self.assertIn("마지막 끊김 기록 없음", svc["detail"])

        svc = llm_health.service_status(base_url=self.base, token=self.token, path=self.path,
                                        probe_result=self._probe(None, checked_at=None))
        self.assertEqual((svc["status"], svc["short"]), ("unknown", "대기"))

    def test_healthy_and_unhealthy_labels_follow_latest_evidence(self):
        t1 = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
        llm_health.record_success("photo_ai", latency_ms=800, path=self.path, now=t1)
        svc = llm_health.service_status(base_url=self.base, token=self.token, path=self.path,
                                        probe_result=self._probe(True, checked_at=t1.isoformat()))
        self.assertEqual((svc["status"], svc["short"]), ("healthy", "정상"))
        self.assertEqual(svc["llm_health"]["last_success_at"], t1.isoformat(timespec="seconds"))
        self.assertIsNone(svc["llm_health"]["last_disconnect_at"])
        self.assertIn("마지막 성공", svc["detail"])
        self.assertIn("마지막 끊김 기록 없음", svc["detail"])

        t2 = t1 + timedelta(minutes=3)
        llm_health.record_disconnect("photo_ai", "ConnectionError: refused", path=self.path, now=t2)
        svc = llm_health.service_status(base_url=self.base, token=self.token, path=self.path,
                                        probe_result=self._probe(False, checked_at=t2.isoformat(), error="ReadTimeout"))
        self.assertEqual((svc["status"], svc["short"]), ("unhealthy", "응답 없음"))
        self.assertEqual(svc["llm_health"]["last_success_at"], t1.isoformat(timespec="seconds"))
        self.assertEqual(svc["llm_health"]["last_disconnect_at"], t2.isoformat(timespec="seconds"))
        self.assertIn("오류:", svc["detail"])

        t3 = t2 + timedelta(minutes=2)
        llm_health.record_success("faces", path=self.path, now=t3)
        svc = llm_health.service_status(base_url=self.base, token=self.token, path=self.path,
                                        probe_result=self._probe(True, checked_at=t3.isoformat()))
        self.assertEqual((svc["status"], svc["short"]), ("healthy", "정상"))
        self.assertEqual(svc["llm_health"]["last_disconnect_at"], t2.isoformat(timespec="seconds"))

    def test_probe_is_cached_and_records_disconnect_without_touching_success(self):
        t1 = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
        llm_health.record_success("photo_ai", path=self.path, now=t1)
        ok_resp = mock.Mock(status_code=200)
        with mock.patch("requests.get", return_value=ok_resp) as get:
            first = llm_health.probe(self.base, self.token, path=self.path, cache_seconds=60)
            second = llm_health.probe(self.base, self.token, path=self.path, cache_seconds=60)
        self.assertTrue(first["ok"])
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], self.base + "/models")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(get.call_args.kwargs["timeout"], llm_health.PROBE_TIMEOUT)

        # 캐시를 비우고 연결 실패 → 응답 없음: 끊김 시각은 갱신, 성공 시각은 유지
        llm_health.reset_probe_cache()
        with mock.patch("requests.get", side_effect=ConnectionError("refused")):
            bad = llm_health.probe(self.base, self.token, path=self.path, cache_seconds=60)
        self.assertFalse(bad["ok"])
        self.assertIn("ConnectionError", bad["error"])
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["last_success_at"], t1.isoformat(timespec="seconds"))
        self.assertTrue(state["last_disconnect_at"])
        self.assertEqual(state["last_disconnect_source"], "health")

    def test_health_api_exposes_llm_service_with_times_to_admin_and_non_admin(self):
        t1 = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
        llm_health.record_success("photo_ai", latency_ms=700, path=self.path, now=t1)
        svc = llm_health.service_status(base_url=self.base, token=self.token, path=self.path,
                                        probe_result=self._probe(True, checked_at=t1.isoformat()))
        fake = {"checked_at": "2026-12-20T10:00:00", "services": [svc]}
        saved = dict(dashboard_app._health_cache)
        try:
            with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}), \
                    mock.patch.object(dashboard_app, "_check_services", return_value=fake), \
                    mock.patch.object(llm_health, "service_status", return_value=svc):
                dashboard_app._health_cache["data"] = None
                dashboard_app._health_cache["at"] = 0.0
                client = dashboard_app.app.test_client()
                login_viewer(client)
                with client.session_transaction() as sess:
                    sess.pop("admin_authenticated", None)
                resp = client.get("/api/health", environ_base={"REMOTE_ADDR": "127.0.0.1"})
                self.assertEqual(resp.status_code, 200)
                got = next(s for s in resp.get_json()["services"] if s["name"] == "LLM 서버")
                self.assertEqual(got["short"], "정상")
                self.assertEqual(got["llm_health"]["last_success_at"], t1.isoformat(timespec="seconds"))
                self.assertIn("last_disconnect_at", got["llm_health"])

                with client.session_transaction() as sess:
                    sess["admin_authenticated"] = True
                resp = client.get("/api/health?refresh=1", environ_base={"REMOTE_ADDR": "127.0.0.1"})
                self.assertEqual(resp.status_code, 200)
                got = next(s for s in resp.get_json()["services"] if s["name"] == "LLM 서버")
                self.assertIn("마지막 성공", got["detail"])
        finally:
            dashboard_app._health_cache.update(saved)

    def test_photo_ai_request_records_success_and_disconnect(self):
        cfg = {"base_url": self.base, "token": self.token, "timeout": 5}
        ok = mock.Mock(status_code=200)
        ok.json.return_value = {"ok": True}
        with mock.patch.object(photo_ai, "llm_health") as health, \
                mock.patch("requests.request", return_value=ok):
            self.assertEqual(photo_ai._request(cfg, "POST", "/chat/completions", source="photo_ai"), {"ok": True})
        health.record_success.assert_called_once()
        self.assertEqual(health.record_success.call_args.args[0], "photo_ai")
        self.assertIsNotNone(health.record_success.call_args.kwargs["latency_ms"])

        err = mock.Mock(status_code=503, text="unavailable")
        with mock.patch.object(photo_ai, "llm_health") as health, \
                mock.patch("requests.request", return_value=err):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._request(cfg, "POST", "/audio/transcriptions", source="stt")
        health.record_disconnect.assert_called_once()
        self.assertEqual(health.record_disconnect.call_args.args[0], "stt")
        self.assertIn("503", health.record_disconnect.call_args.args[1])

        with mock.patch.object(photo_ai, "llm_health") as health, \
                mock.patch.object(photo_ai, "wake_llm_pc", return_value=False), \
                mock.patch("requests.request", side_effect=photo_ai_timeout()):
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._request(cfg, "POST", "/chat/completions")
        health.record_disconnect.assert_called_once()
        self.assertEqual(health.record_disconnect.call_args.args[0], "photo_ai")   # 기본 출처
        self.assertIn("Timeout", health.record_disconnect.call_args.args[1])


def photo_ai_timeout():
    import requests
    return requests.Timeout("read timed out")


class LlmHealthTemplateTest(unittest.TestCase):
    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_health_cards_show_slim_llm_server_with_hover_tooltip(self):
        # 본문에는 항목명 + 짧은 상태 배지만 (긴 마지막 성공/끊김 문구·별도 시각 블록 없음)
        settings = self._fn("loadHealth")
        self.assertIn("llmHealthTooltip(service.llm_health)", settings)
        self.assertNotIn("llmHealthTimesHtml", settings)
        home = self._fn("loadHomeHealth")
        self.assertIn("llmHealthTooltip(s.llm_health)", home)
        self.assertNotIn("llmNote", home)
        self.assertNotIn("llm-health-inline", home)
        self.assertNotIn("llmHealthTimesHtml", TEMPLATE)
        self.assertNotIn("llm-health-times", TEMPLATE)
        self.assertNotIn("llm-health-inline", TEMPLATE)
        helper = self._fn("llmHealthTimeText")
        self.assertIn("기록 없음", helper)
        self.assertIn("방금 전", helper)
        # 마우스를 올리면(title) 마지막 성공·마지막 실패 시각이 나옵니다
        tip = self._fn("llmHealthTooltip")
        self.assertIn("마지막 성공:", tip)
        self.assertIn("마지막 실패:", tip)
        self.assertIn("\\n", tip)
        self.assertIn("title=\"${escapeHtml(titleText)}\"", settings)
        self.assertIn("title=\"${escapeHtml(titleText)}\"", home)
        # LLM 서버 항목은 실제로 백엔드 _check_services 에 추가됩니다
        app_source = (WEB_DASHBOARD_DIR / "app.py").read_text(encoding="utf-8")
        self.assertIn("import llm_health", app_source)
        self.assertIn("services.append(llm_health.service_status())", app_source)
        self.assertIn("if any(s.get('name') == llm_health.SERVICE_NAME", app_source)
        self.assertIn("'llm_health': s['llm_health']", app_source)


if __name__ == "__main__":
    unittest.main()
