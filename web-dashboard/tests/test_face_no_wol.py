#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""얼굴 인식 WoL 금지 · PC 오프라인 시 로컬 전용 실행 회귀 테스트

- 얼굴 인식(스캔·재분석·사무실 자동 출근·faces 경로 요청)은 PC 가 꺼져 있어도
  Wake-on-LAN(send_magic_packet · wake_now · wake_llm_pc)을 한 번도 호출하지 않습니다.
- PC 오프라인 프로브 결과면 scan_faces 가 local_only 로 실행됩니다 (원격 detect 시도 자체가 없음).
- PC 온라인일 때는 기존대로 PC GPU + Pi CPU 병렬로 돕니다.
- 원격 연결 실패·ReadTimeout 이면 WoL 없이 Pi CPU 로 폴백해 끝까지 처리합니다.
- photo_ai(이미지 분석 등)의 기존 WoL 동작은 그대로 유지됩니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import requests  # noqa: E402

import _login_helper  # noqa: E402,F401  실제 일시 정지 기록과 분리
import faces as faces_api  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import wol  # noqa: E402

DAY = "2026-12-18"


def make_jpeg(width=100, height=80, color=(20, 40, 60)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG")
    return buf.getvalue()


def unit_vec(i=0, n=512):
    v = [0.0] * n
    v[i] = 1.0
    return v


def fake_face(bbox=(10.0, 20.0, 110.0, 120.0), score=0.9, embedding=None):
    return SimpleNamespace(bbox=bbox, det_score=score,
                           normed_embedding=embedding if embedding is not None else unit_vec(0),
                           age=33, sex="M")


class FakeLocalEngine:
    """InsightFace FaceAnalysis 대용 — get(bgr) 만 구현."""

    def __init__(self, faces=None, error=None):
        self.faces = list(faces or [])
        self.error = error
        self.calls = []

    def get(self, bgr):
        self.calls.append({"shape": tuple(getattr(bgr, "shape", ())), "thread": threading.get_ident()})
        if self.error is not None:
            raise self.error
        return list(self.faces)


def installed_packages(present=True):
    wanted = set(pf.LOCAL_REQUIRED_PACKAGES) if present else set()
    return lambda name: name in wanted


@contextlib.contextmanager
def local_packages(present=True):
    with mock.patch.object(pf, "_package_installed", side_effect=installed_packages(present)):
        yield


@contextlib.contextmanager
def local_engine(faces=None, error=None):
    engine = FakeLocalEngine(faces=faces, error=error)
    pf.set_local_engine(engine)
    try:
        yield engine
    finally:
        pf.reset_local_engine()


def base_settings(**overrides):
    settings = dict(pf.FACE_SETTINGS_DEFAULTS)
    settings["local_sleep_seconds"] = 0.0
    settings["local_transcode_wait_seconds"] = 0.0
    settings["local_transcode_poll_seconds"] = 0.05
    settings.update(overrides)
    return settings


class FaceNoWolTestBase(unittest.TestCase):
    """임시 photo_index DB · 설정 · 로컬 엔진 mock 공통 준비 + WoL 스파이."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (pf.LOCAL_FALLBACK_ENV, "PHOTO_FACES_MODEL_DIR",
                     faces_api.AUTO_SCAN_ENV, faces_api.AUTO_SCAN_COOLDOWN_ENV,
                     faces_api.AUTO_SCAN_CONTINUOUS_ENV, office.AUTO_DISPATCH_ENV):
            os.environ.pop(name, None)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.cfg_path.write_text(json.dumps({}), encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)

        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.media_dir = Path(self.tmp.name) / "media"
        self.media_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        self.settings = base_settings()
        p = mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pf, "load_face_settings", side_effect=lambda: dict(self.settings))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pf, "_transcode_running", return_value=False)
        p.start()
        self.addCleanup(p.stop)

        pf.reset_local_engine()
        self.addCleanup(pf.reset_local_engine)

        # WoL 스파이 — 얼굴 경로에서는 0회여야 합니다
        p = mock.patch.object(wol, "send_magic_packet")
        self.send_magic = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wol, "wake_now")
        self.wake_now = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photo_ai, "wake_llm_pc")
        self.wake_llm_pc = p.start()
        self.addCleanup(p.stop)
        self._n = 0

    def add_photo(self, n=1):
        from PIL import Image
        pids = []
        for _ in range(n):
            self._n += 1
            idx = self._n
            sha = hashlib.sha256(f"face-no-wol-{idx}".encode()).hexdigest()
            rel = f"d/img_{idx}.jpg"
            dest = self.media_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64), ((idx * 17) % 255, 30, 60)).save(dest, "JPEG")
            conn = pix.connect(self.db_path)
            try:
                pid = conn.execute(
                    "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                    "VALUES (?, 10, 'JPEG', 'image', ?, ?)",
                    (sha, f"{DAY}T12:{idx % 60:02d}:00", pix.now_iso())).lastrowid
                conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                             "VALUES (?, 1, ?, ?, 0)", (pid, rel, Path(rel).name))
                conn.commit()
                pids.append(pid)
            finally:
                conn.close()
        return pids

    def db_snapshot(self):
        conn = sqlite3.connect(str(self.db_path))
        try:
            faces = conn.execute("SELECT COUNT(*) FROM photo_faces").fetchone()[0]
            scanned = conn.execute("SELECT COUNT(DISTINCT sha256) FROM photo_faces").fetchone()[0]
        finally:
            conn.close()
        return faces, scanned

    @contextlib.contextmanager
    def scan_db(self):
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        try:
            yield conn
        finally:
            conn.close()

    def scan(self, detect_fn=None, **kw):
        logs, events = [], []
        with self.scan_db() as conn:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res = pf.scan_faces(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                    {"base_url": "http://10.0.0.5:8770/v1"}, log=logs.append,
                                    progress=events.append, detect_fn=detect_fn, only_people=False, **kw)
        return res, logs, events

    def assert_no_wol(self):
        self.assertEqual(self.send_magic.call_count, 0, "얼굴 경로에서 WoL 매직 패킷이 전송되었습니다")
        self.assertEqual(self.wake_now.call_count, 0, "얼굴 경로에서 wol.wake_now 가 호출되었습니다")
        self.assertEqual(self.wake_llm_pc.call_count, 0, "얼굴 경로에서 photo_ai.wake_llm_pc 가 호출되었습니다")


class ScanFacesNoWolTest(FaceNoWolTestBase):
    def test_local_only_scan_never_calls_remote_or_wol(self):
        self.add_photo(3)
        remote_calls = []

        def detect(jpeg, base_url, timeout=60, token=None):
            remote_calls.append(1)
            raise AssertionError("local_only 스캔은 원격 검출을 시도하면 안 됩니다")

        with local_packages(True), local_engine([fake_face()]) as engine:
            res, logs, _events = self.scan(detect_fn=detect, local_only=True, concurrency=2)

        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["faces"], 3)
        self.assertEqual(res["engine"], pf.LOCAL_ENGINE)
        self.assertEqual(remote_calls, [])
        self.assertEqual(len(engine.calls), 3)
        self.assertTrue(any("Pi CPU 폴백" in m for m in logs), logs)
        self.assert_no_wol()

    def test_offline_remote_fatal_falls_back_to_local_without_wol(self):
        self.add_photo(3)
        attempts = []

        def detect(jpeg, base_url, timeout=60, token=None):
            attempts.append(timeout)
            raise pf.FaceRemoteError("LLM Dashboard 에 연결하지 못했습니다: ReadTimeout", fatal=True)

        with local_packages(True), local_engine([fake_face(score=0.9)]) as engine:
            res, logs, events = self.scan(detect_fn=detect, concurrency=2)

        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["faces"], 3)
        self.assertEqual(res["engine"], pf.LOCAL_ENGINE)
        self.assertEqual(len(engine.calls), 3)
        self.assertLessEqual(len(attempts), 2)     # 병렬 창(2)까지만 원격 시도 후 원격 워커 중단
        self.assertEqual(set(attempts), {pf.SCAN_DETECT_TIMEOUT})
        self.assertEqual(events[-1]["engine"], pf.LOCAL_ENGINE)
        self.assertTrue(any("로컬 CPU(buffalo_l) 폴백으로 전환합니다" in m for m in logs), logs)
        self.assert_no_wol()

    def test_online_runs_parallel_pc_and_pi_as_before(self):
        self.add_photo(4)
        remote_workers = []

        def detect(jpeg, base_url, timeout=60, token=None):
            remote_workers.append(threading.get_ident())
            return {"faces": [{"bbox": [10, 20, 60, 70], "norm_bbox": [0.1, 0.2, 0.5, 0.6],
                               "score": 0.9, "embedding": unit_vec(1)}]}

        with local_packages(True), local_engine([fake_face(embedding=unit_vec(0))]) as engine:
            res, logs, events = self.scan(detect_fn=detect, concurrency=2)

        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["engine"], pf.PARALLEL_ENGINE)
        self.assertGreater(res["workers"]["remote"], 0)
        self.assertGreater(res["workers"]["local"], 0)
        self.assertEqual(res["workers"]["remote"] + res["workers"]["local"], 4)
        self.assertGreater(len(remote_workers), 0)
        self.assertGreater(len(engine.calls), 0)
        self.assertEqual(events[-1]["engine"], pf.PARALLEL_ENGINE)
        self.assert_no_wol()

    def test_scan_worker_timeout_and_connect_timeout_are_short(self):
        self.assertLessEqual(pf.SCAN_DETECT_TIMEOUT, 90)
        self.assertLessEqual(pf.FACE_CONNECT_TIMEOUT, 5.0)


class DetectFacesRemoteNoWolTest(FaceNoWolTestBase):
    def test_read_timeout_is_fatal_and_uses_wol_free_short_timeout(self):
        with mock.patch.object(pf.llm_health, "record_disconnect") as rec,\
             mock.patch.object(pf.llm_health, "record_success"):
            with mock.patch("requests.post", side_effect=requests.ReadTimeout("read timed out")) as post:
                with self.assertRaises(pf.FaceRemoteError) as ctx:
                    pf.detect_faces_remote(make_jpeg(), "http://10.0.0.5:8770/v1", timeout=pf.SCAN_DETECT_TIMEOUT)
        self.assertTrue(ctx.exception.fatal)
        self.assertEqual(rec.call_args.args[0], "faces")
        self.assertEqual(post.call_args.kwargs["timeout"], (pf.FACE_CONNECT_TIMEOUT, pf.SCAN_DETECT_TIMEOUT))
        self.assert_no_wol()

    def test_requests_post_timeout_tuple_has_short_connect_timeout(self):
        resp = mock.Mock(status_code=200, text=json.dumps({"ok": True, "faces": []}))
        with mock.patch("requests.post", return_value=resp) as post,\
             mock.patch.object(pf.llm_health, "record_success"):
            pf.detect_faces_remote(make_jpeg(), "http://10.0.0.5:8770/v1", timeout=45)
        self.assertEqual(post.call_args.kwargs["timeout"], (pf.FACE_CONNECT_TIMEOUT, 45.0))
        self.assert_no_wol()

    def test_rescan_photo_falls_back_to_local_on_fatal_without_wol(self):
        pids = self.add_photo(1)

        def detect(jpeg, base_url, timeout=45, token=None):
            raise pf.FaceRemoteError("LLM Dashboard 에 연결하지 못했습니다: ReadTimeout", fatal=True)

        with self.scan_db() as conn, local_packages(True), local_engine([fake_face()]) as engine:
            res = pf.rescan_photo(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                  {"base_url": "http://10.0.0.5:8770/v1"}, pids[0],
                                  detect_fn=detect, log=lambda *a, **k: None)
        self.assertEqual(res["engine"], pf.LOCAL_ENGINE)
        self.assertEqual(res["faces"], 1)
        self.assertEqual(len(engine.calls), 1)
        self.assert_no_wol()


class FacesAutoScanLocalOnlyTest(FaceNoWolTestBase):
    def setUp(self):
        super().setUp()
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        faces_api.reset_auto_scan_state()
        self.addCleanup(faces_api.reset_auto_scan_state)
        office.reset_auto_dispatch_state()
        self.addCleanup(office.reset_auto_dispatch_state)

    def _engine_offline_with_local(self):
        return {"reachable": False, "available": False, "loaded": False,
                "error": "ConnectTimeout", "local_fallback_available": True,
                "effective": pf.LOCAL_ENGINE, "parallel_with_remote": False,
                "local_engine": {"available": True, "installed": True, "enabled": True}}

    def _fake_db(self):
        # _begin_face_scan 의 DB 존재 확인용 — 실제 스캔은 pf.scan_faces mock 이 받습니다
        return sqlite3.connect(str(self.db_path)), {"media": [], "db_path": self.db_path}

    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = faces_api.get_face_scan_state()
            if not st.get("running"):
                return st
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {faces_api.get_face_scan_state()}")

    def test_begin_face_scan_offline_passes_local_only_to_scan_faces(self):
        done = {"scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False, "engine": pf.LOCAL_ENGINE}
        with mock.patch.object(pf, "remote_engine_status", return_value=self._engine_offline_with_local()), \
             mock.patch.object(faces_api, "_db", side_effect=self._fake_db), \
             mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://pc:8770/v1"}), \
             mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value=None), \
             mock.patch.object(pf, "scan_faces", return_value=done) as scan_faces:
            status, payload = faces_api._begin_face_scan(limit=5, only_people=True, redo=False)
            self.assertEqual(status, 202, payload)
            self.assertEqual(payload["scan"]["engine"], pf.LOCAL_ENGINE)
            st = self.wait_scan_finished()
        self.assertEqual(st["engine"], pf.LOCAL_ENGINE)
        scan_faces.assert_called_once()
        self.assertTrue(scan_faces.call_args.kwargs.get("local_only"))
        self.assert_no_wol()

    def test_auto_trigger_offline_starts_small_local_batch_without_wol(self):
        done = {"scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False, "engine": pf.LOCAL_ENGINE}
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
             mock.patch.object(pf, "remote_engine_status", return_value=self._engine_offline_with_local()), \
             mock.patch.object(faces_api, "_db", side_effect=self._fake_db), \
             mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://pc:8770/v1"}), \
             mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value=None), \
             mock.patch.object(office, "record_handoff"), \
             mock.patch.object(pf, "scan_faces", return_value=done) as scan_faces:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1], source="pixel", limit=200)
            self.assertTrue(res["started"], res)
            self.assertEqual(res["engine"], pf.LOCAL_ENGINE)
            self.assertIn("Pi 로컬 CPU", res["message"])
            st = self.wait_scan_finished()
        self.assertEqual(st["limit"], faces_api.SCAN_DEFAULT_LIMIT)   # Pi CPU 폴백은 50장 묶음
        self.assertEqual(st["engine"], pf.LOCAL_ENGINE)
        scan_faces.assert_called_once()
        self.assertTrue(scan_faces.call_args.kwargs.get("local_only"))
        self.assert_no_wol()

    def test_office_auto_dispatch_face_offline_starts_local_without_wol(self):
        self.add_photo(1)
        done = {"scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False, "engine": pf.LOCAL_ENGINE}
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
             mock.patch.object(pf, "remote_engine_status", return_value=self._engine_offline_with_local()), \
             mock.patch.object(faces_api, "_db", side_effect=self._fake_db), \
             mock.patch.object(office, "photos") as photos_mod, \
             mock.patch.object(office, "_pending_person_photo_rows", return_value=[{"id": 1}]), \
             mock.patch.object(office, "record_handoff"), \
             mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://pc:8770/v1"}), \
             mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value=None), \
             mock.patch.object(pf, "scan_faces", return_value=done) as scan_faces:
            photos_mod._db.side_effect = self._fake_db
            out = office._auto_dispatch_face(app=None)
            self.assertTrue(out["started"], out)
            self.assertEqual(out["engine"], pf.LOCAL_ENGINE)
            self.assertNotIn("wake", out)
            self.wait_scan_finished()
        scan_faces.assert_called_once()
        self.assertTrue(scan_faces.call_args.kwargs.get("local_only"))
        self.assert_no_wol()

    def test_office_auto_dispatch_face_unreachable_no_local_never_wakes(self):
        self.add_photo(1)
        unreachable = {"reachable": False, "available": False, "loaded": False,
                       "error": "ConnectTimeout"}
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
             mock.patch.object(pf, "remote_engine_status", return_value=unreachable), \
             mock.patch.object(faces_api, "_db", side_effect=self._fake_db), \
             mock.patch.object(office, "_pending_person_photo_rows", return_value=[{"id": 1}]), \
             mock.patch.object(office, "photos") as photos_mod:
            photos_mod._db.side_effect = self._fake_db
            out = office._auto_dispatch_face(app=None)
        self.assertFalse(out["started"])
        self.assertEqual(out["reason"], "engine_unreachable")
        self.assertNotIn("wake", out)
        self.assert_no_wol()


class PhotoAiWolUnchangedTest(FaceNoWolTestBase):
    def cfg(self):
        return {"base_url": "http://10.0.0.5:8770/v1", "token": "t" * 32, "timeout": 5}

    def test_faces_request_path_never_wakes_pc(self):
        err = requests.ConnectionError("refused")
        with mock.patch("requests.request", side_effect=err), \
             mock.patch.object(photo_ai.llm_health, "record_disconnect"), \
             mock.patch.object(photo_ai.llm_health, "record_success"), \
             mock.patch.object(photo_ai, "wake_llm_pc", return_value=True) as wake:
            with self.assertRaises(photo_ai.LLMError) as ctx:
                photo_ai._request(self.cfg(), "POST", "/faces/detect", json={})
        self.assertTrue(ctx.exception.fatal)
        wake.assert_not_called()
        self.assert_no_wol()

        with mock.patch("requests.request", side_effect=err), \
             mock.patch.object(photo_ai.llm_health, "record_disconnect"), \
             mock.patch.object(photo_ai, "wake_llm_pc", return_value=True) as wake:
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._request(self.cfg(), "POST", "/v1/anything", source="faces")
        wake.assert_not_called()

    def test_allow_wol_false_blocks_wol_for_any_path(self):
        with mock.patch("requests.request", side_effect=requests.ConnectionError("refused")), \
             mock.patch.object(photo_ai.llm_health, "record_disconnect"), \
             mock.patch.object(photo_ai, "wake_llm_pc", return_value=True) as wake:
            with self.assertRaises(photo_ai.LLMError):
                photo_ai._request(self.cfg(), "POST", "/chat/completions", json={}, allow_wol=False)
        wake.assert_not_called()

    def test_photo_ai_regular_path_still_wakes_pc_as_before(self):
        calls = {"n": 0}

        def fake_request(method, url, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.ConnectionError("refused")
            resp = mock.Mock(status_code=200, text='{"ok": true}')
            resp.json.return_value = {"ok": True}
            return resp

        with mock.patch("requests.request", side_effect=fake_request), \
             mock.patch.object(photo_ai.llm_health, "record_disconnect"), \
             mock.patch.object(photo_ai.llm_health, "record_success"), \
             mock.patch.object(photo_ai, "wake_llm_pc", return_value=True) as wake:
            data = photo_ai._request(self.cfg(), "POST", "/chat/completions", json={})
        self.assertEqual(data, {"ok": True})
        wake.assert_called_once()
        self.assertEqual(calls["n"], 2)   # 깨운 뒤 한 번 더 보냅니다


if __name__ == "__main__":
    unittest.main()
