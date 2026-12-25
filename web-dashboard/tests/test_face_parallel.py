#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🍓⚡ 얼굴 검출 병렬화 — PC GPU(원격 llm-dashboard) + Pi CPU(로컬 buffalo_l) 동시 실행 테스트

- 설정: photo_faces.parallel_local_with_remote (기본 true · PHOTO_FACES_PARALLEL_LOCAL_WITH_REMOTE=0 으로 끔)
- 공유 큐: 원격 워커(동시 기본 2)와 Pi 로컬 워커(1개)가 서로 다른 사진을 가져가 한 사진을 두 번 분석하지 않습니다.
- Pi 로컬 워커는 onnxruntime/insightface 가 설치돼 있을 때만 참여하고, 미설치면 원격만 동작합니다.
- DB 쓰기(store_detected_faces)·progress·연속 실패 중단은 메인 스레드에서만 합니다.
- 원격 fatal(PC 꺼짐·연결 끊김) → Pi 로컬만으로 나머지를 계속 처리(기존 폴백 유지).
- 동영상 변환 중에는 Pi 로컬 워커만 양보하고 원격 워커는 계속 처리합니다.
- 원격과 로컬이 동시에 도는 것을 threading.Barrier 로 실제 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_face_parallel*" -v
"""

import hashlib
import json
import os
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
for _p in (str(WEB_DASHBOARD_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import faces as faces_api  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402

DAY = "2026-12-22"


def unit_vec(i=0, n=512):
    v = [0.0] * n
    v[i] = 1.0
    return v


def fake_face(bbox=(10.0, 20.0, 110.0, 120.0), score=0.9, embedding=None, age=33, sex="M"):
    return SimpleNamespace(bbox=bbox, det_score=score,
                           normed_embedding=embedding if embedding is not None else unit_vec(0),
                           age=age, sex=sex)


class FakeLocalEngine:
    """InsightFace FaceAnalysis 대용 — get(bgr) 만 구현."""

    def __init__(self, faces=None, error=None, barrier=None, delay=0.0):
        self.faces = list(faces if faces is not None else [fake_face()])
        self.error = error
        self.barrier = barrier
        self.delay = delay
        self.calls = []

    def get(self, bgr):
        self.calls.append({"thread": threading.get_ident()})
        if self.barrier is not None:
            self.barrier.wait(timeout=5)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return list(self.faces)


def base_settings(**overrides):
    settings = dict(pf.FACE_SETTINGS_DEFAULTS)
    settings["local_sleep_seconds"] = 0.0
    settings["local_transcode_wait_seconds"] = 0.0
    settings["local_transcode_poll_seconds"] = 0.02
    settings.update(overrides)
    return settings


class ParallelSettingsTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (pf.LOCAL_FALLBACK_ENV, pf.PARALLEL_ENV, "PHOTO_FACES_MODEL_DIR"):
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.cfg_path.write_text("{}", encoding="utf-8")
        p = mock.patch.object(pix, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)

    def write_config(self, photo_faces):
        self.cfg_path.write_text(json.dumps({"photo_faces": photo_faces}), encoding="utf-8")

    def test_parallel_default_true_and_can_be_disabled_by_config_or_env(self):
        st = pf.load_face_settings()
        self.assertTrue(st["parallel_local_with_remote"])
        self.assertTrue(pf.parallel_local_enabled())
        self.write_config({"parallel_local_with_remote": False})
        self.assertFalse(pf.load_face_settings()["parallel_local_with_remote"])
        self.write_config({"parallel_local_with_remote": True})
        with mock.patch.dict(os.environ, {pf.PARALLEL_ENV: "0"}):
            self.assertFalse(pf.load_face_settings()["parallel_local_with_remote"])
            self.assertFalse(pf.parallel_local_enabled())
        with mock.patch.dict(os.environ, {pf.PARALLEL_ENV: "1"}):
            self.write_config({"parallel_local_with_remote": False})
            self.assertTrue(pf.load_face_settings()["parallel_local_with_remote"])

    def test_local_engine_status_reports_parallel_with_remote(self):
        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: True):
            st = pf.local_engine_status(base_settings())
            self.assertTrue(st["parallel_with_remote"])
            st = pf.local_engine_status(base_settings(parallel_local_with_remote=False))
            self.assertFalse(st["parallel_with_remote"])
            st = pf.local_engine_status(base_settings(local_fallback=False))
            self.assertFalse(st["parallel_with_remote"])

    def test_remote_status_marks_parallel_available_when_both_ready(self):
        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: True):
            out = pf._with_local_engine_info({"reachable": True, "available": True, "loaded": True})
            self.assertTrue(out["parallel_with_remote"])
            out = pf._with_local_engine_info({"reachable": True, "available": True, "loaded": True})
            with mock.patch.object(pf, "parallel_local_enabled", return_value=False):
                out = pf._with_local_engine_info({"reachable": True, "available": True, "loaded": True})
            self.assertFalse(out["parallel_with_remote"])
            out = pf._with_local_engine_info({"reachable": False, "available": False, "loaded": False})
            self.assertFalse(out["parallel_with_remote"])
        self.assertEqual(pf._engine_label(pf.PARALLEL_ENGINE), "PC GPU + Pi CPU 병렬")


class _ParallelScanBase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (pf.LOCAL_FALLBACK_ENV, pf.PARALLEL_ENV, "PHOTO_FACES_MODEL_DIR"):
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.media_dir = Path(self.tmp.name) / "media"
        self.media_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.main_ident = threading.get_ident()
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
        p = mock.patch.object(pf, "_package_installed", side_effect=lambda name: name in pf.LOCAL_REQUIRED_PACKAGES)
        p.start()
        self.addCleanup(p.stop)
        pf.reset_local_engine()
        self.addCleanup(pf.reset_local_engine)

    def add_photo(self, n=1):
        from PIL import Image
        pids = []
        for _ in range(n):
            self._n += 1
            idx = self._n
            sha = hashlib.sha256(f"parallel-face-{idx}".encode()).hexdigest()
            rel = f"d/img_{idx}.jpg"
            dest = self.media_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64), ((idx * 17) % 255, 30, 60)).save(dest, "JPEG")
            conn = pix.connect(self.db_path)
            try:
                pid = conn.execute(
                    "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                    "VALUES (?, 10, 'JPEG', 'image', ?, ?)",
                    (sha, f"{DAY}T12:{idx:02d}:00", pix.now_iso())).lastrowid
                conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                             "VALUES (?, 1, ?, ?, 0)", (pid, rel, Path(rel).name))
                conn.commit()
                pids.append((pid, sha))
            finally:
                conn.close()
        return pids

    def use_local_engine(self, engine):
        pf.set_local_engine(engine)
        return engine

    def scan(self, detect_fn=None, **kw):
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        logs, events = [], []
        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res = pf.scan_faces(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                    {"base_url": "http://127.0.0.1:8770/v1"}, log=logs.append,
                                    progress=events.append, detect_fn=detect_fn, only_people=False, **kw)
        finally:
            conn.close()
        return res, logs, events

    def face_count(self):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM photo_faces").fetchone()[0]
        finally:
            conn.close()


class ParallelScanTest(_ParallelScanBase):
    def test_remote_and_local_run_concurrently_on_different_photos(self):
        photos = self.add_photo(4)
        all_shas = sorted(sha for _, sha in photos)
        barrier = threading.Barrier(2)   # 원격 검출과 Pi 로컬 검출이 동시에 도는 것만 통과
        remote_calls, store_idents, store_shas = [], [], []
        lock = threading.Lock()
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            with lock:
                remote_calls.append(threading.get_ident())
            barrier.wait(timeout=5)
            return {"faces": faces}

        engine = self.use_local_engine(FakeLocalEngine(barrier=barrier))
        real_store = pf.store_detected_faces

        def spy_store(conn_, sha, faces_, auto_match_threshold=pf.AUTO_MATCH_THRESHOLD, rotation=0):
            store_idents.append(threading.get_ident())
            store_shas.append(sha)
            return real_store(conn_, sha, faces_, auto_match_threshold=auto_match_threshold, rotation=rotation)

        with mock.patch.object(pf, "store_detected_faces", side_effect=spy_store):
            res, logs, events = self.scan(detect_fn=detect_fn, concurrency=1)

        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["faces"], 4)
        self.assertEqual(res["failed"], 0)
        self.assertFalse(res["stopped"])
        self.assertEqual(res["engine"], pf.PARALLEL_ENGINE)
        self.assertEqual(res["workers"], {"remote": 2, "local": 2})
        # 두 워커가 동시에 돌았고(배리어 통과), 한 사진을 두 번 분석하지 않았습니다
        self.assertEqual(len(remote_calls), 2)
        self.assertEqual(len(engine.calls), 2)
        self.assertTrue(all(i != self.main_ident for i in remote_calls))
        self.assertTrue(all(c["thread"] != self.main_ident for c in engine.calls))
        self.assertEqual(sorted(store_shas), all_shas)
        self.assertEqual(len(store_shas), len(set(store_shas)))
        self.assertEqual(self.face_count(), 4)
        # DB 쓰기와 progress 는 메인 스레드에서만
        self.assertTrue(store_idents and all(i == self.main_ident for i in store_idents))
        self.assertEqual([e["done"] for e in events], [1, 2, 3, 4])
        self.assertEqual(events[-1]["engine"], pf.PARALLEL_ENGINE)
        self.assertEqual(sum(events[0]["workers"].values()), 1)   # 첫 결과는 원격/로컬 중 먼저 끝난 쪽
        self.assertEqual(events[-1]["workers"], {"remote": 2, "local": 2})
        self.assertTrue(any("PC GPU + Pi CPU 병렬" in m for m in logs))
        self.assertTrue(any("Pi CPU 2장" in m for m in logs), logs)

    def test_remote_concurrency_two_plus_one_local_worker(self):
        self.add_photo(9)
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            time.sleep(0.02)
            return {"faces": faces}

        engine = self.use_local_engine(FakeLocalEngine(delay=0.03))
        res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=2)
        self.assertEqual(res["scanned"], 9)
        self.assertEqual(res["engine"], pf.PARALLEL_ENGINE)
        self.assertGreater(res["workers"]["remote"], 0)
        self.assertGreater(res["workers"]["local"], 0)
        self.assertEqual(res["workers"]["remote"] + res["workers"]["local"], 9)
        self.assertEqual(self.face_count(), 9)
        # Pi 로컬 추론은 한 번에 하나 (FakeLocalEngine 호출이 1개 스레드에서만 직렬로)
        self.assertEqual(len({c["thread"] for c in engine.calls}), 1)

    def test_remote_fatal_in_parallel_hands_remaining_to_local_worker(self):
        self.add_photo(5)
        attempts = []
        lock = threading.Lock()
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            with lock:
                attempts.append(1)
            time.sleep(0.02)
            raise pf.FaceRemoteError("LLM Dashboard 에 연결하지 못했습니다: ConnectionError", fatal=True)

        engine = self.use_local_engine(FakeLocalEngine())
        res, logs, events = self.scan(detect_fn=detect_fn, concurrency=2)
        self.assertEqual(res["scanned"], 5)
        self.assertEqual(res["faces"], 5)
        self.assertEqual(res["failed"], 0)
        self.assertFalse(res["stopped"])
        self.assertEqual(res["engine"], pf.LOCAL_ENGINE)
        self.assertEqual(res["workers"]["remote"], 0)
        self.assertEqual(res["workers"]["local"], 5)
        self.assertEqual(len(engine.calls), 5)          # 실패한 원격 사진도 Pi 로컬이 다시 처리
        self.assertEqual(self.face_count(), 5)
        self.assertLessEqual(len(attempts), 2)          # 원격 워커(2)만 시도하고 멈춤
        self.assertTrue(any("로컬 CPU(buffalo_l) 폴백으로 전환합니다" in m for m in logs), logs)
        self.assertEqual(events[-1]["engine"], pf.LOCAL_ENGINE)

    def test_local_fatal_in_parallel_remote_continues(self):
        self.add_photo(4)
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            time.sleep(0.03)
            return {"faces": faces}

        engine = self.use_local_engine(FakeLocalEngine(error=pf.FaceRemoteError("로컬 모델 로드 실패", fatal=True)))
        res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=2)
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["faces"], 4)
        self.assertFalse(res["stopped"])
        self.assertEqual(res["engine"], pf.REMOTE_ENGINE)
        self.assertEqual(res["workers"]["local"], 0)
        self.assertEqual(res["workers"]["remote"], 4)
        self.assertEqual(len(engine.calls), 1)          # Pi 로컬은 한 번 fatal 로 중단
        self.assertTrue(any("Pi 로컬 CPU 얼굴 엔진을 쓸 수 없어" in m for m in logs), logs)

    def test_transcode_running_yields_only_local_worker_while_remote_keeps_going(self):
        self.add_photo(4)
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            time.sleep(0.03)
            return {"faces": faces}

        engine = self.use_local_engine(FakeLocalEngine())
        with mock.patch.object(pf, "_transcode_running", return_value=True):
            res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=1)
        self.assertEqual(res["scanned"], 4)             # 원격은 계속 풀가동
        self.assertEqual(res["engine"], pf.REMOTE_ENGINE)
        self.assertEqual(res["workers"], {"remote": 4, "local": 0})
        self.assertEqual(engine.calls, [])              # Pi 로컬만 양보
        self.assertFalse(res["yielded"])                # 원격이 전부 처리했으므로 양보 아님
        self.assertTrue(any("PC GPU 는 계속" in m for m in logs), logs)
        self.assertIn("동영상 변환", "\n".join(logs))

    def test_transcode_wait_then_local_continues(self):
        self.add_photo(3)
        faces = [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]
        state = {"n": 0}

        def transcode():
            state["n"] += 1
            return state["n"] <= 2

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            time.sleep(0.05)
            return {"faces": faces}

        self.settings["local_transcode_wait_seconds"] = 1.0
        engine = self.use_local_engine(FakeLocalEngine(delay=0.01))
        with mock.patch.object(pf, "_transcode_running", side_effect=transcode):
            res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=1)
        self.assertEqual(res["scanned"], 3)
        self.assertFalse(res["yielded"])
        self.assertGreater(len(engine.calls), 0)
        self.assertEqual(res["workers"]["remote"] + res["workers"]["local"], 3)
        self.assertTrue(any("기다립니다" in m for m in logs), logs)
        self.assertTrue(any("이어서 시작합니다" in m for m in logs), logs)

    def test_transcode_yield_and_remote_dead_reports_yielded_for_next_scan(self):
        self.add_photo(3)

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            raise pf.FaceRemoteError("연결 실패", fatal=True)

        engine = self.use_local_engine(FakeLocalEngine())
        with mock.patch.object(pf, "_transcode_running", return_value=True):
            res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=1)
        self.assertTrue(res["yielded"])
        self.assertFalse(res["stopped"])
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(engine.calls, [])
        self.assertEqual(self.face_count(), 0)
        self.assertTrue(any("양보합니다" in m for m in logs), logs)

    def test_hold_stops_taking_new_photos_and_keeps_finished_ones(self):
        self.add_photo(6)
        state = {"flag": False}

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            state["flag"] = True   # 첫 사진을 시작하자마자 사무실에서 일시 정지
            return {"faces": []}

        class FlagEngine(FakeLocalEngine):
            def get(self, bgr):
                state["flag"] = True
                return []

        engine = self.use_local_engine(FlagEngine())
        res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=1,
                                       should_stop=lambda: state["flag"])
        self.assertTrue(res["held"])
        self.assertFalse(res["stopped"])
        # 이미 꺼낸 사진(워커 수 = 원격 1 + 로컬 1) 안에서만 저장하고 남은 사진은 시작하지 않습니다
        self.assertGreaterEqual(res["scanned"], 1)
        self.assertLessEqual(res["scanned"], 2)
        self.assertLess(res["scanned"], 6)
        self.assertEqual(res["scanned"], res["workers"]["remote"] + res["workers"]["local"])

    def test_parallel_setting_off_keeps_remote_only_calls(self):
        self.add_photo(3)
        self.settings["parallel_local_with_remote"] = False
        calls = []

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            calls.append(1)
            return {"faces": [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]}

        engine = self.use_local_engine(FakeLocalEngine())
        res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=2)
        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["engine"], pf.REMOTE_ENGINE)
        self.assertEqual(engine.calls, [])
        self.assertEqual(len(calls), 3)

    def test_uninstalled_local_engine_never_joins_parallel(self):
        self.add_photo(2)
        calls = []

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            calls.append(1)
            return {"faces": []}

        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: False):
            res, logs, _events = self.scan(detect_fn=detect_fn, concurrency=2)
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["engine"], pf.REMOTE_ENGINE)
        self.assertEqual(res["workers"], {"remote": 0, "local": 0})
        self.assertEqual(len(calls), 2)


class ParallelStatusDisplayTest(unittest.TestCase):
    def test_office_face_detail_shows_parallel_mode_and_worker_counts(self):
        conn = None
        now = pix.now_iso()
        scan = {"running": True, "done": 17, "total": 50, "faces_found": 21, "started_at": now,
                "finished_at": None, "last_message": "스캔 중", "stopped": False,
                "engine": pf.PARALLEL_ENGINE, "workers": {"remote": 12, "local": 5}}
        with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
            busy, _last, detail = office._face(conn)
        self.assertTrue(busy)
        self.assertEqual(detail, "얼굴 스캔 중 · PC GPU + Pi CPU 병렬 · PC 12장 · Pi 5장 · 17/50장 · 얼굴 21개 발견")
        # 워커 수가 없으면 예전처럼 모드만
        scan.pop("workers")
        with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
            _busy, _last, detail = office._face(conn)
        self.assertEqual(detail, "얼굴 스캔 중 · PC GPU + Pi CPU 병렬 · 17/50장 · 얼굴 21개 발견")

    def test_get_face_engine_state_parallel_label(self):
        with faces_api._SCAN_LOCK:
            faces_api._scan_state["engine"] = pf.PARALLEL_ENGINE
        self.addCleanup(faces_api._reset_scan_state)
        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: True):
            st = faces_api.get_face_engine_state()
        self.assertEqual(st["engine"], pf.PARALLEL_ENGINE)
        self.assertEqual(st["label"], "PC GPU + Pi CPU 병렬")

    def test_scan_worker_message_and_progress_include_parallel_engine_and_workers(self):
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.update(running=True, total=10)

        def fake_scan(limit, only_people, redo, progress, log):
            progress({"done": 10, "total": 10, "faces": 7, "matched": 1, "failed": 0, "stopped": False,
                      "engine": pf.PARALLEL_ENGINE, "workers": {"remote": 6, "local": 4}})
            return {"scanned": 10, "faces": 7, "matched": 1, "failed": 0, "no_source": 0, "stopped": False,
                    "engine": pf.PARALLEL_ENGINE, "workers": {"remote": 6, "local": 4}}

        with mock.patch.object(faces_api, "_execute_scan", side_effect=fake_scan), \
                mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value=None) as cluster:
            faces_api._scan_worker(10, False, False, auto=False)
        cluster.assert_called_once_with(7)   # 수동 스캔은 바로 묶습니다 (가짜로 바꿔 실제 사진 DB 를 건드리지 않음)
        st = faces_api.get_scan_state()
        self.assertEqual(st["engine"], pf.PARALLEL_ENGINE)
        self.assertEqual(st["workers"], {"remote": 6, "local": 4})
        self.assertIn("PC GPU + Pi CPU 병렬", st["last_message"])
        self.assertIn("PC 6장 · Pi 4장", st["last_message"])

    def test_office_js_shows_parallel_and_worker_counts(self):
        js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        for token in ("PC GPU + Pi CPU 병렬", "scan.engine === 'parallel'", "workers", "PC GPU ${wr.toLocaleString()}장 · Pi CPU ${wl.toLocaleString()}장"):
            self.assertIn(token, js)

    def test_config_example_documents_parallel_setting(self):
        cfg = json.loads((WEB_DASHBOARD_DIR.parent / "config.example.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg["photo_faces"]["parallel_local_with_remote"])


if __name__ == "__main__":
    unittest.main()
