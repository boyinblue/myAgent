#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""💾 저장공간 부족 임시 저장(오버플로) · 자동 이동 회귀 테스트

- 보조 드라이브(overflow_dir)는 기본값이 비어 있고, 설정하지 않으면 평소처럼 원래 매체에 저장합니다.
- 원래 매체 여유가 min_free_gb 아래로 떨어지면 보조 드라이브에 저장하고 manifest 에 staged 로 기록합니다.
- 자동 이동은 임시 파일(*.part) 복사 → 크기·SHA-256 검증 → 원자적 os.replace 뒤에만 원본을 지웁니다.
  해시 불일치·공간 부족·대상에 다른 파일이 있으면 원본(보조 드라이브 파일)을 지우지 않습니다.
- 관리자 전용 API: GET/POST /api/storage/overflow, POST /api/storage/overflow/migrate (비관리자 403).
- 자동 이동 워처는 TESTING / unittest / DASHBOARD_OVERFLOW_WATCHER=0 이면 띄우지 않습니다.
- 실제 /api/phone/upload 로 원래 매체 부족 → 보조 드라이브 임시 저장 → 공간 회복 후 자동 이동·인덱싱까지 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for path in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402
import storage_overflow as so  # noqa: E402

GB = 1024 ** 3
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TOKEN = "o" * 32


class FakeDisk:
    """경로별 여유 공간을 흉내 냅니다. 가장 길게 일치하는 경로를 씁니다."""

    def __init__(self):
        self.free = {}

    def set(self, path, free_bytes):
        self.free[str(Path(path))] = int(free_bytes)

    def usage(self, path):
        p = Path(path)
        best = None
        for key, value in self.free.items():
            kp = Path(key)
            if p == kp or kp in p.parents:
                if best is None or len(str(kp)) > len(str(best[0])):
                    best = (kp, value)
        if best is None:
            raise OSError(f"disk_usage unknown path: {path}")
        return SimpleNamespace(free=best[1], total=best[1] * 2, used=best[1])


class StorageOverflowUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.primary = self.root / "primary"
        self.overflow = self.root / "overflow"
        self.primary.mkdir()
        self.overflow.mkdir()
        self.store = self.root / "storage_overflow.json"
        self.disk = FakeDisk()
        self.disk.set(self.primary, 50 * GB)
        self.disk.set(self.overflow, 100 * GB)
        self.patches = [
            mock.patch.object(so, "STORE_FILE", self.store),
            mock.patch.object(so, "disk_usage", side_effect=self.disk.usage),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        with so._hooks_lock:
            self._hooks_before = list(so._migration_hooks)
            so._migration_hooks[:] = []   # 단위 테스트는 실제 phone_upload 인덱싱 훅 없이 동작만 확인
        self.addCleanup(self._restore_hooks)

    def _restore_hooks(self):
        with so._hooks_lock:
            so._migration_hooks[:] = self._hooks_before

    def configure(self, **overrides):
        body = {"enabled": True, "overflow_dir": str(self.overflow), "min_free_gb": 5.0,
                "auto_migrate": True}
        body.update(overrides)
        return so.save_settings(body)

    def staged_file(self, rel="iPhone/iPhone/2026/12/IMG_0001.JPG", content=b"hello overflow",
                    sha=None, size=None):
        staging = self.overflow / rel
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(content)
        target = self.primary / rel
        item = so.record_staged(
            sha256=sha or hashlib.sha256(content).hexdigest(),
            staging_path=staging, target_path=target,
            size_bytes=len(content) if size is None else size,
            source="phone_upload", rel_path=rel, primary_dir=str(self.primary),
        )
        return item, staging, target

    # ---- 설정·경로 선택

    def test_default_settings_are_safe_and_do_not_overflow(self):
        s = so.load_settings()
        self.assertEqual(s["overflow_dir"], "")
        self.assertTrue(s["enabled"])          # 저장된 기본값은 켜짐이지만
        self.assertFalse(so.effective_enabled())   # 경로가 비어 실제로는 꺼진 상태
        self.assertEqual(s["min_free_gb"], 5.0)
        self.assertTrue(s["auto_migrate"])
        self.assertEqual(s["check_interval_seconds"], 300)
        self.disk.set(self.primary, 1 * GB)    # 원래 매체가 아주 낮아도
        target, overflowed = so.pick_target_dir(self.primary)
        self.assertEqual(target, self.primary)  # 경로 미설정이면 평소처럼 원래 매체
        self.assertFalse(overflowed)

    def test_primary_has_enough_space_writes_primary(self):
        self.configure()
        self.disk.set(self.primary, 50 * GB)
        target, overflowed = so.pick_target_dir(self.primary)
        self.assertEqual(target, self.primary)
        self.assertFalse(overflowed)

    def test_primary_below_threshold_writes_overflow(self):
        self.configure(min_free_gb=5.0)
        self.disk.set(self.primary, 2 * GB)
        target, overflowed = so.pick_target_dir(self.primary)
        self.assertEqual(target, self.overflow)
        self.assertTrue(overflowed)

    def test_overflow_also_low_falls_back_to_primary(self):
        self.configure(min_free_gb=5.0)
        self.disk.set(self.primary, 2 * GB)
        self.disk.set(self.overflow, 1 * GB)   # 기준 미만이고 원래보다도 적음
        target, overflowed = so.pick_target_dir(self.primary)
        self.assertEqual(target, self.primary)
        self.assertFalse(overflowed)

    def test_overflow_below_threshold_but_more_than_primary_is_used(self):
        self.configure(min_free_gb=5.0)
        self.disk.set(self.primary, 2 * GB)
        self.disk.set(self.overflow, 3 * GB)   # 기준 5GB 미만이지만 원래 2GB 보다는 많음
        target, overflowed = so.pick_target_dir(self.primary)
        self.assertEqual(target, self.overflow)
        self.assertTrue(overflowed)

    def test_overflow_disabled_or_unusable_falls_back_to_primary(self):
        self.configure(enabled=False)
        self.disk.set(self.primary, 1 * GB)
        self.assertEqual(so.pick_target_dir(self.primary), (self.primary, False))

        blocker = self.root / "not_a_dir"
        blocker.write_text("x")
        self.configure(enabled=True, overflow_dir=str(blocker / "child"))
        self.disk.set(self.primary, 1 * GB)
        self.assertEqual(so.pick_target_dir(self.primary), (self.primary, False))

    # ---- manifest·자동 이동

    def test_record_staged_saves_manifest_fields(self):
        item, staging, target = self.staged_file()
        for key in ("id", "sha256", "staging_path", "target_path", "size_bytes",
                    "created_at", "source", "status", "error"):
            self.assertIn(key, item)
        self.assertEqual(item["status"], "staged")
        self.assertIsNone(item["error"])
        self.assertEqual(item["source"], "phone_upload")
        raw = json.loads(self.store.read_text(encoding="utf-8"))
        self.assertEqual(raw["items"][0]["staging_path"], str(staging))
        self.assertEqual(raw["items"][0]["target_path"], str(target))

    def test_migration_moves_safely_and_removes_staging(self):
        self.configure(min_free_gb=5.0)
        content = b"family video bytes " * 100
        item, staging, target = self.staged_file(content=content)
        hooks = []
        so.add_migration_hook(hooks.append)
        self.disk.set(self.primary, 10 * GB)   # 기준 5GB + 파일 크기 이상

        res = so.run_migrate_tick()
        self.assertEqual(res["checked"], 1)
        self.assertEqual(res["migrated"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(staging.exists(), "검증 뒤에는 보조 드라이브의 임시 파일을 지워야 합니다")
        # 대상 폴더에 .part 임시 파일이 남지 않아야 합니다
        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".part")]
        self.assertEqual(leftovers, [])
        moved = json.loads(self.store.read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(moved["status"], "moved")
        self.assertIsNone(moved["error"])
        self.assertEqual([h["id"] for h in hooks], [item["id"]])
        self.assertEqual(hooks[0]["status"], "moved")

    def test_migration_refuses_hash_mismatch_and_keeps_staging(self):
        self.configure()
        item, staging, target = self.staged_file(content=b"tampered bytes", sha="0" * 64)
        res = so.run_migrate_tick()
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["migrated"], 0)
        self.assertTrue(staging.exists(), "해시가 다르면 원본 임시 파일을 지우면 안 됩니다")
        self.assertFalse(target.exists())
        self.assertEqual([p.name for p in target.parent.iterdir()] if target.parent.exists() else [], [])
        saved = json.loads(self.store.read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(saved["status"], "error")
        self.assertIn("SHA-256", saved["error"])

    def test_migration_waits_when_primary_low_space(self):
        self.configure(min_free_gb=5.0)
        content = b"abc" * 1000
        item, staging, target = self.staged_file(content=content)
        self.disk.set(self.primary, 5 * GB + len(content) - 1)   # 1바이트 부족
        res = so.run_migrate_tick()
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["migrated"], 0)
        self.assertEqual(res["reason"], "low_space")
        self.assertTrue(staging.exists())
        self.assertFalse(target.exists())
        saved = json.loads(self.store.read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(saved["status"], "staged")   # 다음 점검을 위해 staged 유지

        self.disk.set(self.primary, 5 * GB + len(content))   # 딱 맞게 생기면 이동
        res = so.run_migrate_tick()
        self.assertEqual(res["migrated"], 1)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(staging.exists())

    def test_migration_respects_auto_migrate_off_unless_forced(self):
        self.configure(auto_migrate=False)
        item, staging, target = self.staged_file()
        res = so.run_migrate_tick()
        self.assertEqual(res["reason"], "auto_migrate_off")
        self.assertEqual(res["migrated"], 0)
        self.assertTrue(staging.exists())
        self.assertFalse(target.exists())

        res = so.run_migrate_tick(force=True)   # '지금 옮기기' 버튼
        self.assertEqual(res["migrated"], 1)
        self.assertTrue(target.exists())
        self.assertFalse(staging.exists())

    def test_migration_refuses_to_overwrite_different_target(self):
        self.configure()
        item, staging, target = self.staged_file(content=b"new content")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"different existing file")
        res = so.run_migrate_tick()
        self.assertEqual(res["failed"], 1)
        self.assertEqual(target.read_bytes(), b"different existing file")
        self.assertTrue(staging.exists(), "대상에 다른 파일이 있으면 원본 임시 파일을 지우지 않습니다")
        saved = json.loads(self.store.read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(saved["status"], "error")
        self.assertIn("다른 파일", saved["error"])

    def test_migration_cleans_staging_when_identical_target_already_exists(self):
        self.configure()
        content = b"same bytes"
        item, staging, target = self.staged_file(content=content)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        res = so.run_migrate_tick()
        self.assertEqual(res["migrated"], 1)
        self.assertEqual(target.read_bytes(), content)
        self.assertFalse(staging.exists())

    def test_missing_staging_marks_error(self):
        self.configure()
        item, staging, target = self.staged_file()
        staging.unlink()
        res = so.run_migrate_tick()
        self.assertEqual(res["failed"], 1)
        saved = json.loads(self.store.read_text(encoding="utf-8"))["items"][0]
        self.assertEqual(saved["status"], "error")
        self.assertIn("없습니다", saved["error"])

    # ---- 관리자 API

    def test_admin_api_requires_admin_and_works(self):
        client = dashboard_app.app.test_client()
        login_viewer(client)

        def make_admin(on=True):
            with client.session_transaction() as sess:
                if on:
                    sess["admin_authenticated"] = True
                    sess["admin_last_active"] = time.time()
                else:
                    sess.pop("admin_authenticated", None)
                    sess.pop("admin_last_active", None)

        def call(method, path, **kw):
            with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
                return getattr(client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

        with mock.patch.object(so, "primary_media_dir", return_value=self.primary):
            # 비관리자: GET·POST·POST migrate 모두 일관된 403 admin_required
            make_admin(False)
            for method, path in (("get", "/api/storage/overflow"),
                                 ("post", "/api/storage/overflow"),
                                 ("post", "/api/storage/overflow/migrate")):
                resp = call(method, path, json={})
                self.assertEqual(resp.status_code, 403, f"{method} {path}")
                data = resp.get_json() or {}
                self.assertEqual(data.get("code"), "admin_required")
                self.assertEqual(data.get("error"), ADMIN_ERROR)

            make_admin(True)
            # 기본 상태
            resp = call("get", "/api/storage/overflow")
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            data = resp.get_json()
            self.assertEqual(data["settings"]["overflow_dir"], "")
            self.assertFalse(data["enabled"])
            self.assertEqual(data["primary_free_gb"], 50.0)
            self.assertEqual(data["staged_count"], 0)
            self.assertEqual(data["staged_bytes"], 0)
            self.assertEqual(data["recent"], [])

            # 설정 저장
            resp = call("post", "/api/storage/overflow", json={
                "enabled": True, "overflow_dir": str(self.overflow), "min_free_gb": 7.5, "auto_migrate": False})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            data = resp.get_json()
            self.assertTrue(data["success"])
            self.assertEqual(data["settings"]["overflow_dir"], str(self.overflow))
            self.assertTrue(data["settings"]["enabled"])
            self.assertTrue(data["enabled"])
            self.assertTrue(data["overflow_usable"])
            self.assertEqual(data["settings"]["min_free_gb"], 7.5)
            self.assertFalse(data["settings"]["auto_migrate"])
            self.assertEqual(data["overflow_free_gb"], 100.0)

            # 잘못된 값은 400
            for bad in ({"overflow_dir": "relative/path"}, {"overflow_dir": "/"},
                        {"min_free_gb": -1}, {"min_free_gb": "five"}, {"enabled": "yes"},
                        {"auto_migrate": 1}):
                resp = call("post", "/api/storage/overflow", json=bad)
                self.assertEqual(resp.status_code, 400, f"{bad} → {resp.status_code}")

            # 임시 저장 항목을 만들고 '지금 옮기기' (auto_migrate=False 여도 즉시 실행)
            self.disk.set(self.primary, 10 * GB)   # 7.5GB + 파일 크기 이상
            item, staging, target = self.staged_file(content=b"api migrate content")
            resp = call("post", "/api/storage/overflow/migrate", json={})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            data = resp.get_json()
            self.assertEqual(data["result"]["migrated"], 1)
            self.assertEqual(data["staged_count"], 0)
            self.assertEqual(data["moved_count"], 1)
            self.assertTrue(target.exists())
            self.assertFalse(staging.exists())
            # 최근 기록에 항목이 있습니다
            self.assertEqual(data["recent"][0]["status"], "moved")

    # ---- 워처 가드

    def test_watcher_disabled_under_testing_and_env_opt_out(self):
        self.assertTrue(so._running_under_test_runner())
        self.assertFalse(so.watcher_enabled())

        fake_app = type("FakeApp", (), {"config": {"TESTING": False}})()
        testing_app = type("TestingApp", (), {"config": {"TESTING": True}})()
        with mock.patch.dict(os.environ, {so.WATCHER_ENV: "0"}):
            self.assertFalse(so.watcher_enabled(fake_app))
            self.assertIsNone(so.start_auto_migrate_watcher(fake_app))
        with mock.patch.object(so, "_running_under_test_runner", return_value=False):
            self.assertIsNone(so.start_auto_migrate_watcher(testing_app))
            with mock.patch.dict(os.environ, {so.WATCHER_ENV: "1", so.POLL_ENV: "0.2"}):
                with mock.patch.object(so, "run_migrate_tick", return_value={"migrated": 0}) as tick:
                    first = so.start_auto_migrate_watcher(fake_app)
                    second = so.start_auto_migrate_watcher(fake_app)
                    try:
                        self.assertIsNotNone(first)
                        self.assertIs(first, second)   # 데몬 스레드는 하나만
                        self.assertTrue(first.is_alive())
                        deadline = time.time() + 2.0
                        while not tick.called and time.time() < deadline:
                            time.sleep(0.02)
                        self.assertTrue(tick.called)
                        self.assertEqual(first.name, "storage-overflow-watcher")
                    finally:
                        self.assertTrue(so.stop_auto_migrate_watcher())


def _jpeg_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (220, 120, 40)).save(buf, format="JPEG")
    return buf.getvalue()


def _reset_office_state():
    office._handoffs.clear()
    office._handoff_seq = 0
    office._cache["data"] = None
    office._cache["at"] = 0.0
    office._seen_busy.clear()
    office._called.clear()
    with phone_upload._activity_lock:
        phone_upload._activity["in_flight"] = 0
        phone_upload._activity["last_activity"] = 0.0


class PhoneUploadOverflowTest(unittest.TestCase):
    """실제 /api/phone/upload → 보조 드라이브 임시 저장 → 공간 회복 후 자동 이동·인덱싱."""

    def setUp(self):
        _reset_office_state()
        self.addCleanup(_reset_office_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / "media"
        self.media.mkdir()
        self.overflow = self.root / "overflow_drive"
        self.overflow.mkdir()
        self.store = self.root / "storage_overflow.json"
        self.db_path = self.root / "photo_index.db"
        config = self.root / "config.json"
        config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
            "phone_upload": {"dir": "Pictures", "medium": "TestMedia"},
            "photo_ai": {"base_url": "http://127.0.0.1:9/v1", "model": "", "skip_sensitive": False},
            "photo_stt": {"model": "whisper-large-v3-turbo", "language": "ko"},
        }), encoding="utf-8")

        self.disk = FakeDisk()
        self.disk.set(self.media, 50 * GB)
        self.disk.set(self.overflow, 100 * GB)
        self.patches = [
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(so, "STORE_FILE", self.store),
            mock.patch.object(so, "disk_usage", side_effect=self.disk.usage),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
            mock.patch.object(photo_ai, "start_background"),
            mock.patch.object(photo_stt, "start_background"),
            mock.patch.object(office, "record_handoff"),
            mock.patch.object(phone_upload, "_lock_held", return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.ai_start = photo_ai.start_background
        self.handoff = office.record_handoff
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        with so._hooks_lock:
            self._hooks_before = list(so._migration_hooks)
            if phone_upload._on_overflow_migrated not in so._migration_hooks:
                so._migration_hooks.append(phone_upload._on_overflow_migrated)
        self.addCleanup(self._restore_hooks)

    def _restore_hooks(self):
        with so._hooks_lock:
            so._migration_hooks[:] = self._hooks_before

    def upload(self, data, asset_id, file_name, created="2026-12-20T09:00:00+09:00"):
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "X-Device-Id": "device-1",
            "X-Device-Name": "iPhone",
            "X-Asset-Id": asset_id,
            "X-File-Name": file_name,
            "X-Created-At": created,
            "X-Content-Sha256": hashlib.sha256(data).hexdigest(),
        }
        return self.client.put("/api/phone/upload", data=data, headers=headers,
                               content_type="application/octet-stream")

    def db(self):
        conn = pix.connect(self.db_path)
        conn.executescript(phone_upload.SCHEMA)
        return conn

    def test_upload_with_enough_space_stays_on_primary(self):
        so.save_settings({"enabled": True, "overflow_dir": str(self.overflow), "min_free_gb": 5.0})
        self.disk.set(self.media, 50 * GB)
        data = _jpeg_bytes()
        resp = self.upload(data, "asset-primary", "IMG_0001.JPG")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertFalse(body.get("staged"))
        rel = body["path"]
        self.assertTrue(rel.startswith("Pictures/26년도/202612/"))
        self.assertTrue((self.media / rel).is_file())
        self.assertFalse((self.overflow / rel).exists())
        self.ai_start.assert_called_once()
        self.handoff.assert_called_once()
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_files WHERE missing = 0").fetchone()[0], 1)
        finally:
            conn.close()
        # manifest 에는 아무 기록도 없습니다
        self.assertEqual(json.loads(self.store.read_text(encoding="utf-8"))["items"], [])

    def test_upload_overflows_to_secondary_then_auto_migrates_and_indexes(self):
        so.save_settings({"enabled": True, "overflow_dir": str(self.overflow), "min_free_gb": 5.0})
        self.disk.set(self.media, 1 * GB)   # 원래 매체 여유가 기준 5GB 아래
        data = _jpeg_bytes()
        digest = hashlib.sha256(data).hexdigest()
        resp = self.upload(data, "asset-overflow", "IMG_0002.JPG")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        body = resp.get_json()
        self.assertEqual(body["status"], "saved")
        self.assertTrue(body.get("staged"))
        rel = body["path"]
        self.assertTrue(rel.startswith("Pictures/26년도/202612/"))

        # 보조 드라이브에 저장되고, 원래 매체에는 아직 없습니다
        staged_path = self.overflow / rel
        target_path = self.media / rel
        self.assertTrue(staged_path.is_file())
        self.assertEqual(staged_path.read_bytes(), data)
        self.assertFalse(target_path.exists())
        # 아직 인덱싱·분석 전입니다 (공간이 생겨 옮겨진 뒤에 시작)
        self.ai_start.assert_not_called()
        self.handoff.assert_not_called()
        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 0)
            row = conn.execute("SELECT rel_path, sha256 FROM phone_uploads WHERE asset_id = ?",
                               ("asset-overflow",)).fetchone()
            self.assertEqual(row["rel_path"], rel)
            self.assertEqual(row["sha256"], digest)
        finally:
            conn.close()

        manifest = json.loads(self.store.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["items"]), 1)
        item = manifest["items"][0]
        self.assertEqual(item["status"], "staged")
        self.assertEqual(item["sha256"], digest)
        self.assertEqual(item["staging_path"], str(staged_path))
        self.assertEqual(item["target_path"], str(target_path))
        self.assertEqual(item["size_bytes"], len(data))
        self.assertEqual(item["source"], "phone_upload")

        # 공간이 회복되면 자동 이동 + 그 자리에서 인덱싱·Pixel 전달
        self.disk.set(self.media, 50 * GB)
        res = so.run_migrate_tick()
        self.assertEqual(res["migrated"], 1)
        self.assertTrue(target_path.is_file())
        self.assertEqual(target_path.read_bytes(), data)
        self.assertFalse(staged_path.exists())
        manifest = json.loads(self.store.read_text(encoding="utf-8"))
        self.assertEqual(manifest["items"][0]["status"], "moved")
        self.assertIsNone(manifest["items"][0]["error"])

        conn = self.db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 1)
            p = conn.execute("SELECT id, sha256, media_type FROM photos").fetchone()
            self.assertEqual(p["sha256"], digest)
            self.assertEqual(p["media_type"], "image")
            pf = conn.execute("SELECT rel_path, missing FROM photo_files WHERE photo_id = ?", (p["id"],)).fetchone()
            self.assertEqual(pf["rel_path"], rel)
            self.assertEqual(pf["missing"], 0)
            photo_id = p["id"]
        finally:
            conn.close()
        self.ai_start.assert_called_once()
        self.handoff.assert_called_once_with(["pixel"], photo_id=photo_id, kind="photo")


if __name__ == "__main__":
    unittest.main()
