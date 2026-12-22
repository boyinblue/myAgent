#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 로그인 실패 누적 계정 잠금 + 텔레그램 리포팅 · 🛠️ config.json 웹 편집 회귀 테스트

1) 로그인 잠금
   - users.db 자동 마이그레이션 (failed_login_count · locked_until)
   - 1~4회 실패는 401 허용, 5회째(기본 MAX_FAILED_LOGINS) 실패 시 잠금 + 텔레그램 즉시 리포트
     (계정명 · 요청 IP · 연속 실패 횟수 · KST 잠금 해제 시각 — 비밀번호는 절대 포함하지 않음)
   - 잠금 중에는 비밀번호가 맞아도 423 Locked + 안내 문구
   - 잠금 시간이 지나고 로그인 성공하면 failed_login_count=0 · locked_until=NULL 초기화
   - 관리자 수동 잠금 해제 POST /api/admin/users/<id>/unlock (관리자 전용) + 사용자 계정 관리 UI
2) 🛠️ config.json 편집
   - GET /api/admin/config-file (관리자 전용, 기본 마스킹 · ?reveal=1 원본)
   - PUT /api/admin/config-file — 문법/최상위 dict 검증, ***REDACTED*** 센티널은 기존 원본 보존,
     config.json.bak 백업 + 임시 파일 → os.replace 원자적 저장, 관련 캐시 무효화
   - 설정 탭 관리자 전용 카드 UI + 비관리자 격리

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_login_lockout_and_config_editor.py' -v
"""

import json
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
import config_editor  # noqa: E402
import users  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class LoginLockoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "users.db"
        self.env = {
            "DASHBOARD_LOCAL_MODE": "0",
            "USERS_DB_PATH": str(self.db_path),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.reset_auth_login_rate_limit()
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        self.client = dashboard_app.app.test_client()
        # 텔레그램 발송은 외부 네트워크를 타지 않게 가로챕니다
        self.sent = []
        self._telegram = mock.patch.object(
            dashboard_app.external_access, "send_telegram",
            side_effect=lambda text, **kw: self.sent.append((text, kw)) or True)
        self._telegram.start()
        self.addCleanup(self._telegram.stop)

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password, **kw):
        return self.call("post", "/api/auth/login", json={"username": username, "password": password}, **kw)

    def make_user(self, username, password, role="user"):
        return users.create_user(username, password, display_name="", role=role, db_path=self.db_path)

    def make_admin_session(self, username="boss"):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = username
            sess["role"] = "admin"
            sess["admin_authenticated"] = True

    def make_viewer_session(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = False

    def wait_for_telegram(self, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.sent:
                return self.sent[0]
            time.sleep(0.01)
        return None

    def lock_direct(self, username, attempts=5, password="wrong"):
        result = None
        for _ in range(attempts):
            result = users.authenticate_ex(username, password, db_path=self.db_path)
        return result

    # ---- 1) 1~4회 실패 허용, 5회째 잠금 + 텔레그램 ----

    def test_failed_attempts_1_to_4_allowed_and_5th_locks_and_reports(self):
        user = self.make_user("sejin", "user-pw-123")
        # 1~4회: 401 (아직 잠금 아님)
        for i in range(4):
            resp = self.login("sejin", f"wrong-password-{i}")
            self.assertEqual(resp.status_code, 401, i)
            row = users.get_user(user["id"], db_path=self.db_path)
            self.assertFalse(row["is_locked"], f"{i + 1}회째에 벌써 잠겼습니다")
            self.assertEqual(row["failed_login_count"], i + 1)
            self.assertEqual(resp.get_json().get("remaining_attempts"), 4 - i)
        self.assertIsNone(self.wait_for_telegram(0.1))
        # 5회째: IP 시도 제한(429)과 함께 계정 잠금 + 텔레그램 리포트
        resp = self.login("sejin", "wrong-password-4")
        self.assertEqual(resp.status_code, 429)
        row = users.get_user(user["id"], db_path=self.db_path)
        self.assertTrue(row["is_locked"])
        self.assertEqual(row["failed_login_count"], 5)
        self.assertGreater(row["locked_until"], time.time() + 800)   # 기본 900초 잠금
        sent = self.wait_for_telegram()
        self.assertIsNotNone(sent, "5회째 실패 시 텔레그램 리포트가 발송되지 않았습니다")
        text, kw = sent
        self.assertIn("sejin", text)
        self.assertIn("127.0.0.1", text)
        self.assertIn("5회", text)
        self.assertIn("KST", text)
        self.assertIn("잠금 해제 예정", text)
        self.assertNotIn("wrong-password-4", text)   # 비밀번호는 절대 포함하지 않음
        self.assertEqual(kw.get("timeout"), 3)

    # ---- 2) 잠금 중에는 비밀번호가 맞아도 423 ----

    def test_locked_account_blocks_even_correct_password_with_423(self):
        self.make_user("sejin", "user-pw-123")
        self.lock_direct("sejin")
        self.assertTrue(users.get_user(1, db_path=self.db_path)["is_locked"])
        # 같은 IP 의 시도 제한 메모리를 비워(다른 IP·시간 경과와 같음) 계정 잠금 자체를 확인합니다
        dashboard_app.reset_auth_login_rate_limit()
        resp = self.login("sejin", "user-pw-123")
        self.assertEqual(resp.status_code, 423)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "account_locked")
        self.assertIn("로그인 실패가 누적되어 계정이 일시 잠겼습니다.", data.get("error", ""))
        self.assertIn("분 후 다시 시도해 주세요.", data.get("error", ""))
        self.assertIn("Retry-After", resp.headers)
        self.assertNotIn("user-pw-123", resp.get_data(as_text=True))
        # 비로그인 유지
        me = self.call("get", "/api/auth/me").get_json()
        self.assertFalse(me["authenticated"])

    def test_locked_account_blocks_from_another_ip_too(self):
        self.make_user("sejin", "user-pw-123")
        self.lock_direct("sejin")
        # 요청 IP 가 다르면 IP 시도 제한에 걸리지 않고 계정 잠금(423)이 그대로 보입니다
        resp = self.login("sejin", "user-pw-123", environ_base={"REMOTE_ADDR": "127.0.0.1"},
                          headers={"X-Forwarded-For": "10.9.8.7", "X-Forwarded-Proto": "https"})
        self.assertEqual(resp.status_code, 423)
        self.assertEqual(resp.get_json().get("code"), "account_locked")

    # ---- 3) 잠금 만료 후 성공 시 초기화 ----

    def test_lockout_expires_then_success_resets_counters(self):
        user = self.make_user("sejin", "user-pw-123")
        self.lock_direct("sejin")
        self.assertEqual(self.login("sejin", "user-pw-123").status_code, 423)
        # 잠금 시간이 지난 뒤로 맞춥니다
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE users SET locked_until = ? WHERE id = ?", (time.time() - 1, user["id"]))
        conn.commit()
        conn.close()
        dashboard_app.reset_auth_login_rate_limit()
        resp = self.login("sejin", "user-pw-123")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        row = users.get_user(user["id"], db_path=self.db_path)
        self.assertFalse(row["is_locked"])
        self.assertEqual(row["failed_login_count"], 0)
        self.assertIsNone(row["locked_until"])

    def test_env_overrides_threshold_and_lockout_seconds(self):
        self.make_user("sejin", "user-pw-123")
        with mock.patch.dict(os.environ, {"DASHBOARD_MAX_FAILED_LOGINS": "3", "DASHBOARD_LOCKOUT_SECONDS": "60"}):
            self.assertEqual(users.max_failed_logins(), 3)
            self.assertEqual(users.lockout_seconds(), 60)
            before = time.time()
            result = self.lock_direct("sejin", attempts=3)
            self.assertTrue(result.get("locked_now"))
            self.assertEqual(result.get("failed_count"), 3)
            self.assertGreaterEqual(result.get("locked_until"), before + 55)
            self.assertLessEqual(result.get("locked_until"), time.time() + 65)
        # 기본값 복귀
        self.assertEqual(users.max_failed_logins(), 5)
        self.assertEqual(users.lockout_seconds(), 900)

    # ---- 4) 관리자 로그인(/api/admin/login)도 계정 잠금을 따름 ----

    def test_admin_login_modal_returns_423_for_locked_admin_account(self):
        admin_user = self.make_user("boss", "boss-pw-123", role="admin")
        self.make_viewer_session()
        self.lock_direct("boss")
        self.assertTrue(users.get_user(admin_user["id"], db_path=self.db_path)["is_locked"])
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()
        resp = self.call("post", "/api/admin/login", json={"username": "boss", "password": "boss-pw-123"})
        self.assertEqual(resp.status_code, 423)
        self.assertEqual(resp.get_json().get("code"), "account_locked")
        self.assertFalse(self.call("get", "/api/admin/status").get_json()["authenticated"])

    # ---- 5) 관리자 수동 잠금 해제 ----

    def test_admin_unlock_endpoint_is_admin_only_and_clears_lock(self):
        user = self.make_user("sejin", "user-pw-123")
        self.lock_direct("sejin")
        self.assertTrue(users.get_user(user["id"], db_path=self.db_path)["is_locked"])

        # 비관리자 → 403 admin_required (로그인한 viewer)
        self.make_viewer_session()
        resp = self.call("post", f"/api/admin/users/{user['id']}/unlock", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        self.assertEqual(resp.get_json().get("error"), ADMIN_ERROR)

        # 관리자 → 200, 잠금 해제 + 같은 IP 시도 제한 메모리도 정리
        self.make_admin_session()
        resp = self.call("post", f"/api/admin/users/{user['id']}/unlock", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["user"]["is_locked"])
        self.assertEqual(data["user"]["failed_login_count"], 0)
        self.assertIsNone(data["user"]["locked_until"])
        self.assertNotIn("password_hash", data["user"])
        # 없는 계정 → 404 (관리자 세션 유지 중에 확인)
        self.assertEqual(self.call("post", "/api/admin/users/9999/unlock", json={}).status_code, 404)
        # 이제 정상 로그인 가능
        resp = self.login("sejin", "user-pw-123")
        self.assertEqual(resp.status_code, 200)

    def test_admin_unlock_requires_login_for_anonymous(self):
        resp = self.call("post", "/api/admin/users/1/unlock", json={})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

    def test_admin_users_list_exposes_lock_state_without_password_hash(self):
        user = self.make_user("sejin", "user-pw-123")
        self.lock_direct("sejin")
        self.make_admin_session()
        resp = self.call("get", "/api/admin/users")
        self.assertEqual(resp.status_code, 200)
        rows = {r["username"]: r for r in resp.get_json()["users"]}
        row = rows["sejin"]
        self.assertTrue(row["is_locked"])
        self.assertEqual(row["failed_login_count"], 5)
        self.assertIsNotNone(row["locked_until"])
        self.assertTrue(row["locked_until_iso"])
        self.assertGreater(row["lock_remaining_seconds"], 0)
        self.assertNotIn("password_hash", row)
        # 환경변수 관리자 줄도 같은 모양 (잠금 없음)
        env_rows = [r for r in resp.get_json()["users"] if r["source"] == "env"]
        self.assertEqual(env_rows, [])   # 이 테스트 env 에는 비밀번호 없음 → 노출 안 됨
        with mock.patch.dict(os.environ, {"DASHBOARD_ADMIN_PASSWORD": "env-secret-pw-9"}):
            rows2 = {r["username"]: r for r in self.call("get", "/api/admin/users").get_json()["users"]}
        self.assertFalse(rows2["admin"]["is_locked"])
        self.assertEqual(rows2["admin"]["failed_login_count"], 0)

    # ---- 6) 자동 마이그레이션 · 비밀번호 미기록 ----

    def test_old_users_db_migrates_lock_columns(self):
        old = Path(self.tmp.name) / "old_users.db"
        c = sqlite3.connect(old)
        c.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, "
            "display_name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', "
            "is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT)"
        )
        c.execute("INSERT INTO users (username, display_name, password_hash, role, is_active, created_at, updated_at) "
                  "VALUES ('old', '', 'x', 'user', 1, 't', 't')")
        c.commit()
        c.close()
        rows = users.list_users(old)
        self.assertEqual(rows[0]["failed_login_count"], 0)
        self.assertIsNone(rows[0]["locked_until"])
        self.assertFalse(rows[0]["is_locked"])
        # 컬럼이 실제로 추가됐는지
        c = sqlite3.connect(old)
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        c.close()
        self.assertIn("failed_login_count", cols)
        self.assertIn("locked_until", cols)

    def test_password_never_appears_in_responses_or_reports(self):
        self.make_user("sejin", "user-pw-123")
        secret_guess = "UltraSecretGuess-987"
        texts = []
        for line in range(5):
            resp = self.login("sejin", f"{secret_guess}-{line}")
            texts.append(resp.get_data(as_text=True))
        sent = self.wait_for_telegram()
        self.assertIsNotNone(sent)
        texts.append(sent[0])
        for text in texts:
            self.assertNotIn(secret_guess, text)
        self.assertNotIn(secret_guess, json.dumps(self.sent, ensure_ascii=False))

    def test_unknown_username_is_not_locked_out_per_account(self):
        # 없는 아이디 반복: 계정 잠금 대상이 없고, IP 시도 제한(429)만 기존처럼 동작합니다
        statuses = [self.login("ghost", f"nope-{i}").status_code for i in range(5)]
        self.assertEqual(statuses[:4], [401, 401, 401, 401])
        self.assertEqual(statuses[4], 429)
        self.assertIsNone(self.wait_for_telegram(0.1))
        self.assertIsNone(users.lock_state("ghost", db_path=self.db_path))

    def test_lockout_message_formats_kst_unlock_time(self):
        epoch = 1797920400.0   # 2026-12-22 (UTC) → KST
        text = dashboard_app.login_lockout_message("sejin", "1.2.3.4", 5, epoch, 900)
        self.assertIn("계정: sejin", text)
        self.assertIn("요청 IP: 1.2.3.4", text)
        self.assertIn("연속 실패: 5회", text)
        self.assertIn("약 15분 후", text)
        self.assertIn("KST", text)
        self.assertNotIn("password", text.lower().replace("비밀번호는 기록하지 않습니다", ""))


class ConfigEditorApiTest(unittest.TestCase):
    SAMPLE = {
        "photo_index": {"db": "/mnt/photo/photo_index.db",
                        "media": [{"name": "SSD", "path": "/mnt/data"}]},
        "voice": {"api_key": "SECRET-API-KEY-123", "token": "SECRET-TOKEN-456", "language": "ko"},
        "nested": {"deep": {"mySecret": "hunter2", "password": "p@ss-1234", "keep": "visible"}},
        "telegram": {"chat_id": "12345", "enabled": True},
        "crawler": {"interval_hours": 24},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        self.config_path.write_text(json.dumps(self.SAMPLE, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.env = {
            "DASHBOARD_LOCAL_MODE": "0",
            "USERS_DB_PATH": str(Path(self.tmp.name) / "users.db"),
            "PHOTO_INDEX_CONFIG": str(self.config_path),
            "DASHBOARD_ADMIN_PASSWORD": "",
        }
        self._env = mock.patch.dict(os.environ, self.env)
        self._env.start()
        self.addCleanup(self._env.stop)
        dashboard_app.app.config["TESTING"] = True
        self.client = dashboard_app.app.test_client()

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def as_admin(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True

    def as_viewer(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "viewer"
            sess["role"] = "user"
            sess["admin_authenticated"] = False

    def clear_session(self):
        with self.client.session_transaction() as sess:
            sess.clear()

    def disk(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    # ---- 권한 ----

    def test_get_and_put_are_admin_only(self):
        self.clear_session()
        self.assertEqual(self.call("get", "/api/admin/config-file").status_code, 401)
        self.assertEqual(self.call("put", "/api/admin/config-file", json={"text": "{}"}).status_code, 401)
        self.as_viewer()
        resp = self.call("get", "/api/admin/config-file")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        resp = self.call("put", "/api/admin/config-file", json={"text": "{}"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")
        # 파일은 그대로
        self.assertEqual(self.disk(), self.SAMPLE)

    # ---- GET 마스킹·reveal ----

    def test_get_masks_sensitive_keys_by_default_and_reveal_shows_originals(self):
        self.as_admin()
        resp = self.call("get", "/api/admin/config-file")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["masked"])
        self.assertTrue(data["exists"])
        self.assertEqual(data["redacted_value"], "***REDACTED***")
        body = resp.get_data(as_text=True)
        for secret in ("SECRET-API-KEY-123", "SECRET-TOKEN-456", "hunter2", "p@ss-1234"):
            self.assertNotIn(secret, body, f"기본 응답에 민감 값 {secret!r} 가 노출됐습니다")
        cfg = data["data"]
        self.assertEqual(cfg["voice"]["api_key"], "***REDACTED***")
        self.assertEqual(cfg["voice"]["token"], "***REDACTED***")
        self.assertEqual(cfg["voice"]["language"], "ko")             # 민감하지 않은 키는 그대로
        self.assertEqual(cfg["nested"]["deep"]["mySecret"], "***REDACTED***")
        self.assertEqual(cfg["nested"]["deep"]["password"], "***REDACTED***")
        self.assertEqual(cfg["nested"]["deep"]["keep"], "visible")
        self.assertEqual(cfg["photo_index"]["db"], "/mnt/photo/photo_index.db")
        self.assertEqual(cfg["telegram"]["chat_id"], "12345")

        # reveal=1 (관리자 인증 필수) → 원본 표시
        resp = self.call("get", "/api/admin/config-file?reveal=1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["masked"])
        self.assertEqual(data["data"]["voice"]["api_key"], "SECRET-API-KEY-123")
        self.assertEqual(data["data"]["nested"]["deep"]["mySecret"], "hunter2")
        # 비관리자는 reveal=1 도 거절
        self.as_viewer()
        self.assertEqual(self.call("get", "/api/admin/config-file?reveal=1").status_code, 403)

    def test_get_missing_file_returns_empty_view(self):
        self.config_path.unlink()
        self.as_admin()
        data = self.call("get", "/api/admin/config-file").get_json()
        self.assertFalse(data["exists"])
        self.assertEqual(data["data"], {})

    # ---- PUT 센티널 보존 · 백업 · 원자적 저장 ----

    def test_put_preserves_redacted_values_and_writes_backup_atomically(self):
        self.as_admin()
        view = self.call("get", "/api/admin/config-file").get_json()["data"]
        # 마스킹된 채로 일부 값만 고쳐 저장합니다
        view["photo_index"]["db"] = "/mnt/new/photo_index.db"
        view["crawler"]["interval_hours"] = 12
        new_key_added = dict(view, new_section={"hello": "world"})
        resp = self.call("put", "/api/admin/config-file", json={"text": json.dumps(new_key_added, ensure_ascii=False)})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        out = resp.get_json()
        self.assertTrue(out["masked"])
        self.assertNotIn("SECRET-API-KEY-123", resp.get_data(as_text=True))
        saved = self.disk()
        self.assertEqual(saved["photo_index"]["db"], "/mnt/new/photo_index.db")
        self.assertEqual(saved["crawler"]["interval_hours"], 12)
        self.assertEqual(saved["new_section"], {"hello": "world"})
        # 센티널 자리에는 기존 원본이 그대로 보존됩니다
        self.assertEqual(saved["voice"]["api_key"], "SECRET-API-KEY-123")
        self.assertEqual(saved["voice"]["token"], "SECRET-TOKEN-456")
        self.assertEqual(saved["nested"]["deep"]["mySecret"], "hunter2")
        self.assertEqual(saved["nested"]["deep"]["password"], "p@ss-1234")
        self.assertEqual(saved["nested"]["deep"]["keep"], "visible")
        # 백업 파일 · 임시 파일 정리
        backup = self.config_path.with_name("config.json.bak")
        self.assertTrue(backup.exists())
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), self.SAMPLE)
        self.assertFalse(self.config_path.with_name("config.json.tmp").exists())

    def test_put_with_revealed_values_can_change_secret(self):
        self.as_admin()
        revealed = self.call("get", "/api/admin/config-file?reveal=1").get_json()["data"]
        revealed["voice"]["api_key"] = "NEW-SECRET-KEY-999"
        resp = self.call("put", "/api/admin/config-file", json={"text": json.dumps(revealed), "reveal": True})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["masked"])
        self.assertEqual(self.disk()["voice"]["api_key"], "NEW-SECRET-KEY-999")
        self.assertEqual(self.disk()["voice"]["token"], "SECRET-TOKEN-456")

    def test_put_accepts_raw_config_object_and_data_wrapper(self):
        self.as_admin()
        # 본문 자체가 설정 JSON (전체 교체 — 센티널은 기존 원본으로 보존)
        raw = self.call("get", "/api/admin/config-file").get_json()["data"]
        raw["crawler"]["interval_hours"] = 6
        resp = self.call("put", "/api/admin/config-file", json=raw)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.disk()["crawler"]["interval_hours"], 6)
        self.assertEqual(self.disk()["voice"]["api_key"], "SECRET-API-KEY-123")   # 센티널은 기존 비밀 유지
        # {data: {...}} 래퍼
        resp = self.call("put", "/api/admin/config-file", json={"data": {"crawler": {"interval_hours": 8}}})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.disk()["crawler"]["interval_hours"], 8)

    def test_put_rejects_broken_json_and_non_dict_top_level(self):
        self.as_admin()
        original = self.config_path.read_text(encoding="utf-8")
        bad = [
            "{ this is not json",
            "[1, 2, 3]",
            "\"just a string\"",
        ]
        for text in bad:
            with self.subTest(text=text[:20]):
                resp = self.call("put", "/api/admin/config-file", json={"text": text})
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.get_json().get("code"), "invalid_json")
                self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
        resp = self.call("put", "/api/admin/config-file", json={"data": [1, 2]})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
        # .bak 도 생기지 않음
        self.assertFalse(self.config_path.with_name("config.json.bak").exists())

    def test_put_keeps_original_when_atomic_replace_fails(self):
        self.as_admin()
        original = self.config_path.read_text(encoding="utf-8")
        with mock.patch.object(config_editor.os, "replace", side_effect=OSError("disk full")):
            resp = self.call("put", "/api/admin/config-file", json={"text": json.dumps({"crawler": {"interval_hours": 1}})})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json().get("code"), "config_write_failed")
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
        self.assertFalse(self.config_path.with_name("config.json.tmp").exists())

    def test_put_invalidates_caches(self):
        self.as_admin()
        office_mod = sys.modules.get("office") or __import__("office")
        with mock.patch.object(office_mod, "invalidate_disk_cache") as inv:
            resp = self.call("put", "/api/admin/config-file", json={"text": json.dumps({"crawler": {"interval_hours": 5}})})
        self.assertEqual(resp.status_code, 200)
        inv.assert_called()

    def test_mask_and_restore_helpers_nested_lists(self):
        data = {"items": [{"token": "abc", "name": "x"}], "plain": "y"}
        masked = config_editor.mask_secrets(data)
        self.assertEqual(masked, {"items": [{"token": "***REDACTED***", "name": "x"}], "plain": "y"})
        restored = config_editor.restore_redacted(masked, data)
        self.assertEqual(restored, data)
        self.assertTrue(config_editor.is_sensitive_key("apiKey"))
        self.assertTrue(config_editor.is_sensitive_key("API_KEY"))
        self.assertFalse(config_editor.is_sensitive_key("monitor"))


class LockoutAndConfigTemplateTest(unittest.TestCase):
    def _render_body(self, is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            html = render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_config_editor_card_is_admin_only_and_wired(self):
        admin_body = self._render_body(True)
        for needle in ('id="settingsCardConfigFile"', "🛠️ config.json 편집", 'id="configEditorText"',
                       'id="configEditorReveal"', 'id="configEditorReloadBtn"', 'id="configEditorCheckBtn"',
                       'id="configEditorSaveBtn"', "loadConfigFile(true)", "checkConfigJson()",
                       "saveConfigFile()", "onConfigRevealChange()", "***REDACTED***"):
            self.assertIn(needle, admin_body, needle)
        non_body = self._render_body(False)
        for needle in ('id="settingsCardConfigFile"', "config.json 편집", 'id="configEditorText"',
                       "/api/admin/config-file", "configEditorText"):
            self.assertNotIn(needle, non_body, needle)
        # 템플릿에서 관리자 전용 블록 안 & 설정 탭 안
        idx = TEMPLATE.index('id="settingsCardConfigFile"')
        self.assertLess(TEMPLATE.index('id="tab-settings"'), idx)
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if)

    def test_config_editor_js_wiring_and_syntax(self):
        for needle in ("async function loadConfigFile(", "function checkConfigJson(",
                       "function onConfigRevealChange()", "async function saveConfigFile()",
                       "const reveal = !!document.getElementById('configEditorReveal')?.checked;",
                       "/api/admin/config-file${reveal ? '?reveal=1' : ''}",
                       "method: 'PUT'", "JSON.stringify({ text: ta.value, reveal: reveal })",
                       "JSON 문법 오류", "최상위는 JSON 객체", "configEditorDirty"):
            self.assertIn(needle, TEMPLATE, needle)
        # 설정 탭 진입 시 불러오기
        switch = TEMPLATE[TEMPLATE.index("function switchTab(tabName"):TEMPLATE.index("function switchTab(tabName") + 8000]
        self.assertIn("loadConfigFile();", switch)
        import esprima
        import re
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)

    def test_user_admin_ui_has_lock_badge_and_unlock_button(self):
        for needle in ("🔒 잠김 · ", " 해제", "🔓 잠금 해제", "unlockUserAccount(", "function unlockUserAccount(",
                       "/api/admin/users/${Number(id)}/unlock", "failed_login_count", "failedNote",
                       ".user-tag.locked", "user-row-actions button.unlock"):
            self.assertIn(needle, TEMPLATE, needle)
        self.assertIn("unlockUserAccount(${id})", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
