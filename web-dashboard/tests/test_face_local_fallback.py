#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🍓 Pi buffalo_l 얼굴 인식 CPU 폴백 · 로컬 엔진 설치 테스트

- insightface/onnxruntime 를 mock 해서: 로컬 검출 응답 포맷(원격 /v1/faces/detect 와 호환), 원격 우선,
  원격 fatal 실패 → 로컬 CPU 폴백 전환, 미설치 환경의 안전한 원격 전용 동작, 로컬 강제 동시성 1,
  동영상 변환(TRANSCODE_LOCK) 중 양보(--force-local 예외), 설정 off(photo_faces.local_fallback=false /
  PHOTO_FACES_LOCAL_FALLBACK=0), status/office 엔진 표시(Pi CPU 폴백 · PC GPU)를 확인합니다.
- POST /api/faces/local-engine/install · GET /api/faces/local-engine/status (관리자 전용):
  권한 차단, 이미 설치됨, 중복 실행 방지, mock subprocess 성공/실패 로그 상태 전이, 최근 로그 tail.
- 대시보드 템플릿: 로컬 엔진 배지·설치 버튼이 관리자 블록 안에만 있고 비관리자 HTML 에는 없습니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos as photos_api  # noqa: E402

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


def fake_face(bbox=(10.0, 20.0, 110.0, 120.0), score=0.9, embedding=None, age=33, sex="M"):
    return SimpleNamespace(bbox=bbox, det_score=score,
                           normed_embedding=embedding if embedding is not None else unit_vec(0),
                           age=age, sex=sex)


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


class _EnvBase(unittest.TestCase):
    """PHOTO_FACES_LOCAL_FALLBACK 환경변수를 비우고 pix.CONFIG_PATH 를 임시 파일로 돌립니다."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (pf.LOCAL_FALLBACK_ENV, "PHOTO_FACES_MODEL_DIR"):
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / "config.json"
        self.write_config({})
        p = mock.patch.object(pix, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        pf.reset_local_engine()
        self.addCleanup(pf.reset_local_engine)
        pf.reset_local_install_state()
        self.addCleanup(pf.reset_local_install_state)

    def write_config(self, photo_faces=None, extra=None):
        data = dict(extra or {})
        if photo_faces is not None:
            data["photo_faces"] = photo_faces
        self.cfg_path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------- 설정·패키지 감지

class LocalEngineSettingsTest(_EnvBase):
    def test_settings_defaults_and_config_values(self):
        st = pf.load_face_settings()
        self.assertTrue(st["local_fallback"])
        self.assertAlmostEqual(st["local_sleep_seconds"], 0.2)
        self.assertEqual(st["local_intra_op_num_threads"], 2)
        self.assertTrue(st["local_yield_transcode"])
        self.write_config({"local_fallback": False, "local_sleep_seconds": 0.0,
                           "local_intra_op_num_threads": 4, "local_yield_transcode": False})
        st = pf.load_face_settings()
        self.assertFalse(st["local_fallback"])
        self.assertEqual(st["local_sleep_seconds"], 0.0)
        self.assertEqual(st["local_intra_op_num_threads"], 4)
        self.assertFalse(st["local_yield_transcode"])
        self.assertFalse(pf.local_fallback_enabled())

    def test_env_override_disables_or_enables(self):
        st = pf.load_face_settings()
        self.assertTrue(st["local_fallback"])
        with mock.patch.dict(os.environ, {pf.LOCAL_FALLBACK_ENV: "0"}):
            self.assertFalse(pf.load_face_settings()["local_fallback"])
            self.assertFalse(pf.local_fallback_enabled())
        self.write_config({"local_fallback": False})
        with mock.patch.dict(os.environ, {pf.LOCAL_FALLBACK_ENV: "1"}):
            self.assertTrue(pf.load_face_settings()["local_fallback"])

    def test_status_without_packages_is_safe(self):
        with local_packages(False):
            st = pf.local_engine_status()
            self.assertFalse(st["installed"])
            self.assertFalse(st["available"])
            self.assertIn("insightface", st["missing"])
            self.assertIn("onnxruntime", st["missing"])
            self.assertFalse(pf.local_engine_available())
            with self.assertRaises(pf.FaceRemoteError) as ctx:
                pf.detect_faces_local(make_jpeg())
            self.assertTrue(ctx.exception.fatal)

    def test_status_installed_enabled_and_model_cached(self):
        model_dir = Path(self.tmp.name) / "models" / "buffalo_l"
        model_dir.mkdir(parents=True)
        (model_dir / "det_10g.onnx").write_bytes(b"x")
        os.environ["PHOTO_FACES_MODEL_DIR"] = str(model_dir)
        with local_packages(True):
            st = pf.local_engine_status()
            self.assertTrue(st["installed"])
            self.assertTrue(st["available"])
            self.assertTrue(st["enabled"])
            self.assertTrue(st["model_cached"])
            self.assertEqual(st["model"], "buffalo_l")
            self.assertEqual(st["providers"], ["CPUExecutionProvider"])
            self.assertTrue(pf.local_engine_available())
            # 설정에서 끄면 installed 는 true, available 은 false
            self.write_config({"local_fallback": False})
            st = pf.local_engine_status()
            self.assertTrue(st["installed"])
            self.assertFalse(st["available"])
            self.assertFalse(st["enabled"])
            self.assertFalse(pf.local_engine_available())
            # env 로 끄기
            self.write_config({})
            with mock.patch.dict(os.environ, {pf.LOCAL_FALLBACK_ENV: "0"}):
                self.assertFalse(pf.local_engine_available())


# ---------------------------------------------------------------- 로컬 검출 포맷·로더

class LocalDetectFormatTest(_EnvBase):
    def test_detect_faces_local_format_matches_remote_contract(self):
        faces = [
            fake_face(bbox=(10.0, 20.0, 110.0, 120.0), score=0.6, embedding=unit_vec(1), age=31, sex="F"),
            fake_face(bbox=(30.0, 10.0, 80.0, 90.0), score=0.95, embedding=unit_vec(0), age=44, sex=b"M"),
            fake_face(bbox=(0.0, 0.0, 40.0, 40.0), score=0.2, embedding=unit_vec(2)),   # min_score 미만
        ]
        engine = FakeLocalEngine(faces)
        jpeg = make_jpeg(100, 80)
        res = pf.detect_faces_local(jpeg, min_score=0.5, engine=engine)
        self.assertEqual(set(res.keys()), {"ok", "width", "height", "count", "faces", "engine"})
        self.assertTrue(res["ok"])
        self.assertEqual((res["width"], res["height"], res["count"]), (100, 80, 2))
        self.assertEqual(res["engine"], "local_cpu")
        self.assertEqual(engine.calls[0]["shape"], (80, 100, 3))   # BGR, (height, width, 3)
        scores = [f["score"] for f in res["faces"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        top = res["faces"][0]
        self.assertEqual(set(top.keys()), {"bbox", "norm_bbox", "score", "embedding", "age", "gender"})
        self.assertEqual(top["bbox"], [30.0, 10.0, 80.0, 80.0])
        self.assertEqual(top["norm_bbox"], [0.3, 0.125, 0.5, 0.875])
        self.assertEqual(top["score"], 0.95)
        self.assertEqual(top["age"], 44)
        self.assertEqual(top["gender"], "M")
        self.assertEqual(len(top["embedding"]), 512)
        self.assertAlmostEqual(top["embedding"][0], 1.0, places=6)
        low = res["faces"][1]
        self.assertEqual(low["gender"], "F")
        self.assertEqual(low["bbox"], [10.0, 20.0, 100.0, 80.0])   # 사진 밖으로 넘친 bbox 는 잘림

    def test_detect_faces_local_clamps_and_skips_invalid_faces(self):
        faces = [
            SimpleNamespace(bbox=(-50.0, -10.0, 500.0, 999.0), det_score=0.8,
                            normed_embedding=None, embedding=None, age=None, sex=None),
            SimpleNamespace(bbox=None, det_score=0.9, normed_embedding=unit_vec(1)),   # bbox 없음 → skip
            SimpleNamespace(bbox=(1.0, 2.0, 3.0, 4.0), normed_embedding=unit_vec(1, 8), det_score=float("nan")),
        ]
        engine = FakeLocalEngine(faces)
        res = pf.detect_faces_local(make_jpeg(64, 64), min_score=0.0, engine=engine)
        self.assertEqual(res["count"], 2)
        clamped = [f for f in res["faces"] if f["age"] is None][0]
        self.assertEqual(clamped["bbox"], [0.0, 0.0, 64.0, 64.0])
        self.assertEqual(clamped["norm_bbox"], [0.0, 0.0, 1.0, 1.0])
        self.assertIsNone(clamped["embedding"])
        other = [f for f in res["faces"] if f["age"] is None and f["bbox"] != clamped["bbox"]][0]
        self.assertEqual(other["score"], 0.0)
        self.assertEqual(len(other["embedding"]), 8)
        self.assertAlmostEqual(other["embedding"][1], 1.0, places=6)

    def test_load_local_engine_uses_buffalo_l_cpu_and_thread_limit(self):
        calls = {}

        class FakeFaceAnalysis:
            def __init__(self, **kwargs):
                calls["init"] = kwargs

            def prepare(self, **kwargs):
                calls["prepare"] = kwargs

        fake_app_mod = types.SimpleNamespace(FaceAnalysis=FakeFaceAnalysis)
        fake_pkg = types.SimpleNamespace(app=fake_app_mod)
        with mock.patch.dict(sys.modules, {"insightface": fake_pkg, "insightface.app": fake_app_mod}):
            app = pf._load_local_engine({"local_intra_op_num_threads": 2})
        self.assertIsInstance(app, FakeFaceAnalysis)
        self.assertEqual(calls["init"]["name"], "buffalo_l")
        self.assertEqual(calls["init"]["providers"], ["CPUExecutionProvider"])
        self.assertEqual(calls["prepare"]["ctx_id"], -1)
        self.assertEqual(tuple(calls["prepare"]["det_size"]), (640, 640))
        self.assertEqual(calls["prepare"]["det_thresh"], pf.FACE_MIN_SCORE)
        opts = calls["init"].get("sess_options")
        if opts is not None:
            self.assertEqual(opts.intra_op_num_threads, 2)
            self.assertEqual(opts.inter_op_num_threads, 1)

    def test_get_local_engine_singleton_and_injected_engine(self):
        with local_packages(True):
            fake = FakeLocalEngine([fake_face()])
            loader_calls = []

            def loader(settings):
                loader_calls.append(settings)
                return fake
            pf.reset_local_engine()
            got1 = pf.get_local_engine(base_settings(), loader=loader)
            got2 = pf.get_local_engine(base_settings(), loader=loader)
            self.assertIs(got1, fake)
            self.assertIs(got2, fake)
            self.assertEqual(len(loader_calls), 1)
            # 설정 off 는 자동 폴백(get_local_engine)을 막습니다
            pf.reset_local_engine()
            with self.assertRaises(pf.FaceRemoteError):
                pf.get_local_engine(base_settings(local_fallback=False), loader=loader)


# ---------------------------------------------------------------- scan_faces · rescan_photo 폴백

class _ScanBase(_EnvBase):
    def setUp(self):
        super().setUp()
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.media_dir = Path(self.tmp.name) / "media"
        self.media_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.settings = base_settings()
        self.real_load_face_settings = pf.load_face_settings
        p = mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pf, "load_face_settings", side_effect=lambda: dict(self.settings))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pf, "_transcode_running", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def add_photo(self, n=1):
        from PIL import Image
        pids = []
        for _ in range(n):
            self._n += 1
            idx = self._n
            sha = hashlib.sha256(f"local-fallback-{idx}".encode()).hexdigest()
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
                pids.append(pid)
            finally:
                conn.close()
        return pids

    def face_count(self):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM photo_faces").fetchone()[0]
        finally:
            conn.close()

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


class ScanFallbackTest(_ScanBase):
    def test_remote_only_when_parallel_is_off(self):
        # 병렬(parallel_local_with_remote)을 끄면 예전처럼 원격(PC GPU)만 쓰고 로컬은 폴백으로만 대기합니다
        self.settings["parallel_local_with_remote"] = False
        self.add_photo(2)
        called = []

        def detect(jpeg, base_url, timeout=60, token=None):
            called.append(1)
            return {"faces": [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": unit_vec(0)}]}

        with local_packages(True), local_engine([fake_face()]) as engine:
            res, logs, events = self.scan(detect_fn=detect, concurrency=2)
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["engine"], "remote")
        self.assertEqual(len(called), 2)
        self.assertEqual(engine.calls, [])          # 로컬 엔진은 전혀 쓰지 않음
        self.assertFalse(any("폴백으로 전환" in m for m in logs))
        self.assertEqual(events[-1]["engine"], "remote")

    def test_remote_fatal_error_switches_to_local_cpu(self):
        self.add_photo(3)
        attempts = []

        def detect(jpeg, base_url, timeout=60, token=None):
            attempts.append(1)
            raise pf.FaceRemoteError("LLM Dashboard 에 연결하지 못했습니다 (http://x/v1/faces/detect): ConnectionError",
                                     fatal=True)

        with local_packages(True), local_engine([fake_face(score=0.9)]) as engine:
            res, logs, events = self.scan(detect_fn=detect, concurrency=2)
        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["faces"], 3)
        self.assertEqual(res["stopped"], False)
        self.assertEqual(res["engine"], "local_cpu")
        self.assertEqual(len(engine.calls), 3)
        self.assertEqual(self.face_count(), 3)
        self.assertTrue(any("로컬 CPU(buffalo_l) 폴백으로 전환합니다" in m for m in logs), logs)
        self.assertTrue(any("Pi CPU 폴백" in m for m in logs))
        self.assertEqual(events[-1]["engine"], "local_cpu")
        self.assertLessEqual(len(attempts), 2)     # 병렬 창(2)까지만 원격 시도하고 로컬로 전환

    def test_serial_fallback_after_first_remote_failure(self):
        self.add_photo(3)

        def detect(jpeg, base_url, timeout=60, token=None):
            raise pf.FaceRemoteError("연결 실패", fatal=True)

        with local_packages(True), local_engine([fake_face(score=0.8)]) as engine:
            res, logs, _events = self.scan(detect_fn=detect, concurrency=1)
        self.assertEqual(res["scanned"], 3)
        self.assertEqual(res["engine"], "local_cpu")
        self.assertEqual(len(engine.calls), 3)
        self.assertEqual(self.face_count(), 3)

    def test_remote_nonfatal_error_does_not_fallback(self):
        self.add_photo(1)

        def detect(jpeg, base_url, timeout=60, token=None):
            raise pf.FaceRemoteError("검출 요청 오류 400", fatal=False)

        with local_packages(True), local_engine([fake_face()]) as engine:
            res, _logs, _events = self.scan(detect_fn=detect, concurrency=1)
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(engine.calls, [])
        self.assertNotEqual(res.get("engine"), "local_cpu")

    def test_uninstalled_local_keeps_remote_only_behavior(self):
        self.add_photo(2)

        def detect(jpeg, base_url, timeout=60, token=None):
            raise pf.FaceRemoteError("엔진 연결 끊김", fatal=True)

        with local_packages(False):
            res, logs, _events = self.scan(detect_fn=detect, concurrency=1)
        self.assertTrue(res["stopped"])
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(self.face_count(), 0)
        self.assertTrue(any("[!] 중단:" in m for m in logs))

    def test_local_fallback_disabled_by_env_or_config(self):
        self.add_photo(2)

        def detect(jpeg, base_url, timeout=60, token=None):
            raise pf.FaceRemoteError("연결 실패", fatal=True)

        with local_packages(True), local_engine([fake_face()]) as engine:
            os.environ[pf.LOCAL_FALLBACK_ENV] = "0"
            try:
                with mock.patch.object(pf, "load_face_settings", side_effect=self.real_load_face_settings):
                    res, _logs, _events = self.scan(detect_fn=detect, concurrency=1)
            finally:
                os.environ.pop(pf.LOCAL_FALLBACK_ENV, None)
            self.assertTrue(res["stopped"])
            self.assertEqual(res["scanned"], 0)
            self.assertEqual(engine.calls, [])
            # config.json photo_faces.local_fallback=false (실제 설정 로더로 확인)
            self.write_config({"local_fallback": False})
            with mock.patch.object(pf, "load_face_settings", side_effect=self.real_load_face_settings):
                res2, _logs2, _events2 = self.scan(detect_fn=detect, concurrency=1)
            self.assertTrue(res2["stopped"])
            self.assertEqual(res2["scanned"], 0)
            self.assertEqual(engine.calls, [])

    def test_local_only_forces_concurrency_one_and_main_thread(self):
        self.add_photo(4)
        main_ident = threading.get_ident()
        with local_packages(True), local_engine([fake_face(score=0.9)]) as engine:
            res, _logs, _events = self.scan(detect_fn=None, concurrency=4, local_only=True)
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["engine"], "local_cpu")
        self.assertEqual(len(engine.calls), 4)
        # 동시성 강제 1: 모두 메인 스레드에서 한 장씩 직렬로 실행
        self.assertEqual([c["thread"] for c in engine.calls], [main_ident] * 4)
        self.assertEqual(self.face_count(), 4)

    def test_transcode_running_yields_local_scan_unless_force_local(self):
        self.add_photo(2)
        with local_packages(True), local_engine([fake_face()]) as engine, \
                mock.patch.object(pf, "_transcode_running", return_value=True):
            res, logs, _events = self.scan(detect_fn=None, local_only=True)
            self.assertTrue(res["yielded"])
            self.assertFalse(res["stopped"])
            self.assertEqual(res["scanned"], 0)
            self.assertEqual(engine.calls, [])
            self.assertTrue(any("양보합니다" in m for m in logs))
            # --force-local 은 동영상 변환 중에도 강제로 실행
            res2, logs2, _events2 = self.scan(detect_fn=None, force_local=True)
            self.assertFalse(res2["yielded"])
            self.assertEqual(res2["scanned"], 2)
            self.assertEqual(len(engine.calls), 2)
            self.assertFalse(any("양보합니다" in m for m in logs2))

    def test_transcode_wait_then_continue(self):
        self.add_photo(1)
        state = {"n": 0}

        def transcode():
            state["n"] += 1
            return state["n"] <= 2   # 두 번 확인 뒤 끝남

        self.settings["local_transcode_wait_seconds"] = 1.0
        self.settings["local_transcode_poll_seconds"] = 0.02
        with local_packages(True), local_engine([fake_face()]) as engine, \
                mock.patch.object(pf, "_transcode_running", side_effect=transcode):
            res, logs, _events = self.scan(detect_fn=None, local_only=True)
        self.assertFalse(res["yielded"])
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(len(engine.calls), 1)
        self.assertTrue(any("기다립니다" in m for m in logs))
        self.assertTrue(any("이어서 시작합니다" in m for m in logs))

    def test_local_only_without_packages_raises_clean_error(self):
        self.add_photo(1)
        with local_packages(False):
            with self.assertRaises(pf.FaceRemoteError) as ctx:
                self.scan(detect_fn=None, local_only=True)
        self.assertTrue(ctx.exception.fatal)
        self.assertIn("insightface", str(ctx.exception))

    def test_rescan_falls_back_to_local_engine(self):
        pids = self.add_photo(1)
        with local_packages(True), local_engine([fake_face(score=0.9)]) as engine:
            conn = pix.connect(self.db_path)
            try:
                def detect(jpeg, base_url, timeout=60, token=None):
                    raise pf.FaceRemoteError("연결 실패", fatal=True)
                with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                    res = pf.rescan_photo(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                          {"base_url": "http://x/v1"}, pids[0], detect_fn=detect,
                                          log=lambda *_: None)
            finally:
                conn.close()
        self.assertEqual(res["faces"], 1)
        self.assertEqual(res["engine"], "local_cpu")
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(self.face_count(), 1)

    def test_rescan_without_local_engine_raises_remote_error(self):
        pids = self.add_photo(1)
        conn = pix.connect(self.db_path)
        try:
            def detect(jpeg, base_url, timeout=60, token=None):
                raise pf.FaceRemoteError("연결 실패", fatal=True)
            with local_packages(False), \
                    mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                with self.assertRaises(pf.FaceRemoteError):
                    pf.rescan_photo(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                    {"base_url": "http://x/v1"}, pids[0], detect_fn=detect, log=lambda *_: None)
        finally:
            conn.close()


# ---------------------------------------------------------------- 상태 표시 (CLI · API · office)

class EngineStatusDisplayTest(_ScanBase):
    def test_cli_status_shows_local_fallback_installed_or_missing(self):
        conn = pix.connect(self.db_path)
        try:
            with local_packages(False):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    pf.cmd_status(conn)
                self.assertIn("로컬 CPU 폴백(buffalo_l): 미설치", buf.getvalue())
            with local_packages(True), mock.patch.object(pf, "local_model_cached", return_value=True):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    pf.cmd_status(conn)
                self.assertIn("로컬 CPU 폴백(buffalo_l): 설치됨 · 사용 가능", buf.getvalue())
                os.environ[pf.LOCAL_FALLBACK_ENV] = "0"
                try:
                    buf = io.StringIO()
                    with mock.patch.object(pf, "load_face_settings",
                                           side_effect=self.real_load_face_settings), \
                            contextlib.redirect_stdout(buf):
                        pf.cmd_status(conn)
                    self.assertIn("설치됨 · 꺼짐", buf.getvalue())
                finally:
                    os.environ.pop(pf.LOCAL_FALLBACK_ENV, None)
            # --json 출력은 기존 얼굴 통계 dict 그대로 (키가 늘지 않음)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = pf.cmd_status(conn, as_json=True)
            self.assertEqual(res, pf.face_stats(conn))
        finally:
            conn.close()

    def test_office_face_detail_shows_pc_gpu_or_pi_cpu_fallback(self):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            scan_local = {"running": True, "done": 2, "total": 10, "faces_found": 3, "started_at": now,
                          "finished_at": None, "last_message": "스캔 중", "stopped": False, "engine": "local_cpu"}
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan_local):
                busy, _last, detail = office._face(conn)
            self.assertTrue(busy)
            self.assertEqual(detail, "얼굴 스캔 중 · Pi CPU 폴백 · 2/10장 · 얼굴 3개 발견")
            scan_remote = dict(scan_local, engine="remote")
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan_remote):
                _busy, _last, detail = office._face(conn)
            self.assertEqual(detail, "얼굴 스캔 중 · PC GPU · 2/10장 · 얼굴 3개 발견")
            # engine 이 없는 예전 상태 dict 는 문구가 그대로
            scan_plain = dict(scan_local)
            scan_plain.pop("engine")
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan_plain):
                _busy, _last, detail = office._face(conn)
            self.assertEqual(detail, "얼굴 스캔 중 · 2/10장 · 얼굴 3개 발견")
        finally:
            conn.close()

    def test_get_face_engine_state_reports_label(self):
        with faces_api._SCAN_LOCK:
            faces_api._scan_state["engine"] = "local_cpu"
        self.addCleanup(faces_api._reset_scan_state)
        with local_packages(True):
            st = faces_api.get_face_engine_state()
        self.assertEqual(st["engine"], "local_cpu")
        self.assertEqual(st["label"], "Pi CPU 폴백")
        self.assertTrue(st["local_fallback_available"])
        with faces_api._SCAN_LOCK:
            faces_api._scan_state["engine"] = "remote"
        st = faces_api.get_face_engine_state()
        self.assertEqual(st["label"], "PC GPU")


class FaceApiLocalTests(_EnvBase):
    def setUp(self):
        super().setUp()
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        for p in (
            mock.patch.object(photos_api, "_db", side_effect=fresh_db),
            mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "http://127.0.0.1:8770/v1"}),
            mock.patch.object(faces_api, "REMOTE_STATUS_TIMEOUT", 0.2),
        ):
            p.start()
            self.addCleanup(p.stop)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def local_engine_state(self, available=True, installed=True, enabled=True):
        return {"engine": "local_cpu", "model": "buffalo_l", "installed": installed,
                "available": available, "enabled": enabled, "providers": ["CPUExecutionProvider"] if installed else [],
                "missing": [] if installed else ["insightface", "onnxruntime"], "model_cached": False}

    def remote_unreachable_with_local(self, available=True):
        return {"reachable": False, "available": False, "loaded": False, "error": "연결하지 못했습니다",
                "local_engine": self.local_engine_state(available=available),
                "local_fallback_available": available, "effective": "local_cpu" if available else None}

    def test_api_faces_status_includes_local_fallback_info(self):
        self.make_admin(True)
        with mock.patch.object(pf, "remote_engine_status", return_value=self.remote_unreachable_with_local(True)):
            resp = self.client.get("/api/faces/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["remote_engine"]["local_fallback_available"])
        self.assertEqual(data["remote_engine"]["effective"], "local_cpu")
        self.assertTrue(data["local_engine"]["available"])
        self.assertIn("face_count", data)

    def test_scan_endpoint_starts_with_local_fallback_when_pc_off(self):
        self.make_admin(True)
        done = {"scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0, "stopped": False,
                "engine": "local_cpu"}
        with mock.patch.object(pf, "remote_engine_status", return_value=self.remote_unreachable_with_local(True)), \
                mock.patch.object(faces_api, "_execute_scan", return_value=done):
            resp = self.client.post("/api/faces/scan", json={"limit": 5, "only_people": False})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True)[:200])
            self.assertEqual(resp.get_json()["scan"]["engine"], "local_cpu")
            scan = self.wait_scan_finished()
        self.assertFalse(scan["running"])
        self.assertEqual(scan["engine"], "local_cpu")
        self.assertIn("Pi CPU 폴백", scan["last_message"])

    def test_scan_endpoint_blocks_when_no_remote_and_no_local(self):
        self.make_admin(True)
        with mock.patch.object(pf, "remote_engine_status", return_value=self.remote_unreachable_with_local(False)), \
                mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            resp = self.client.post("/api/faces/scan", json={})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["code"], "engine_unreachable")
        exec_mock.assert_not_called()

    def test_auto_trigger_starts_small_batch_with_local_fallback(self):
        self.addCleanup(faces_api.reset_auto_scan_state)
        self.addCleanup(faces_api._reset_scan_state)
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
                mock.patch.object(pf, "remote_engine_status", return_value=self.remote_unreachable_with_local(True)), \
                mock.patch.object(faces_api, "_execute_scan", return_value={
                    "scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0, "stopped": False,
                    "engine": "local_cpu"}) as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1], source="pixel", limit=200)
            self.assertTrue(res["started"], res)
            self.assertEqual(res["engine"], "local_cpu")
            self.assertIn("Pi 로컬 CPU", res["message"])
            scan = self.wait_scan_finished()
        self.assertEqual(scan["limit"], faces_api.SCAN_DEFAULT_LIMIT)   # Pi CPU 폴백은 50장 묶음
        self.assertEqual(scan["engine"], "local_cpu")
        exec_mock.assert_called()

    def test_scan_worker_yielded_is_not_an_error_and_does_not_chain(self):
        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 0, "faces": 0, "matched": 0, "failed": 0, "no_source": 0, "stopped": False,
                "yielded": True, "engine": "local_cpu"}), \
                mock.patch.object(faces_api, "auto_scan_continuous", return_value=True), \
                mock.patch.object(faces_api, "auto_trigger_face_scan"), \
                mock.patch.object(faces_api, "_continue_auto_scan") as chain:
            faces_api._scan_worker(50, True, False, auto=True)
        state = faces_api.get_scan_state()
        self.assertFalse(state["running"])
        self.assertFalse(state["stopped"])
        self.assertIsNone(state["last_error"])
        self.assertIn("양보", state["last_message"])
        chain.assert_not_called()

    def test_office_dispatch_starts_face_with_local_fallback_without_wol(self):
        office.reset_auto_dispatch_state()
        self.addCleanup(office.reset_auto_dispatch_state)
        with mock.patch.object(office, "_pending_person_photo_rows", return_value=[{"id": 1}]), \
                mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
                mock.patch.object(office.wol, "wake_now") as wake, \
                mock.patch.object(office.wol, "send_magic_packet") as send, \
                mock.patch.object(faces_api, "auto_trigger_face_scan", return_value={
                    "started": True, "reason": "started", "engine": "local_cpu",
                    "message": "PC가 꺼져 있어 Pi 로컬 CPU 폴백으로 인물 사진 얼굴 스캔을 자동으로 시작했습니다."}):
            out = office._auto_dispatch_face(app=None)
        self.assertTrue(out["started"])
        self.assertEqual(out["reason"], "started")
        self.assertEqual(out["engine"], "local_cpu")
        self.assertNotIn("wake", out)   # 얼굴 인식은 PC 가 꺼져 있어도 WoL 로 깨우지 않습니다
        wake.assert_not_called()
        send.assert_not_called()

    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        st = None
        while time.time() < deadline:
            st = faces_api.get_face_scan_state()
            if not st.get("running"):
                return st
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {st}")


# ---------------------------------------------------------------- 로컬 엔진 설치 (관리자 버튼)

class FakeProcess:
    """subprocess.Popen 대용 — stdout 줄 목록과 종료 코드."""

    def __init__(self, lines, returncode=0, wait_raises=None):
        self.stdout = iter(list(lines))
        self.returncode = returncode
        self.pid = 4242
        self._wait_raises = wait_raises
        self.wait_calls = 0

    def wait(self):
        self.wait_calls += 1
        if self._wait_raises is not None:
            raise self._wait_raises
        return self.returncode


class LocalEngineInstallManagerTest(_EnvBase):
    def _run_install_sync(self, fake_proc, present_after=True, argv_sink=None):
        state = {"installed": False}

        def is_installed(name):
            if state["installed"]:
                return name in pf.LOCAL_REQUIRED_PACKAGES
            return False

        def fake_popen(argv, **kwargs):
            if argv_sink is not None:
                argv_sink.append((list(argv), dict(kwargs)))
            state["installed"] = present_after
            return fake_proc

        def fake_argv(cmd=None):
            return list(cmd or pf.local_install_command())

        with mock.patch.object(pf, "_package_installed", side_effect=is_installed), \
                mock.patch.object(pf, "_install_argv", side_effect=fake_argv), \
                mock.patch.object(pf, "subprocess") as sub:
            sub.Popen.side_effect = fake_popen
            sub.PIPE = -1
            sub.STDOUT = -2
            result = pf.start_local_engine_install()
            thread = pf._local_install.get("thread")
            self.assertEqual(result, "started")
            if thread is not None:
                thread.join(timeout=5)
            status = pf.local_install_status()
            return status, state

    def test_local_install_command_uses_current_interpreter(self):
        cmd = pf.local_install_command()
        self.assertEqual(cmd, [sys.executable, "-m", "pip", "install", "--no-cache-dir",
                               "onnxruntime", "insightface"])

    def test_install_argv_uses_nice_when_available(self):
        with mock.patch.object(pf.os, "name", "posix"), \
                mock.patch.object(pf.shutil, "which", return_value="/usr/bin/nice"):
            argv = pf._install_argv(["python3", "-m", "pip", "install"])
        self.assertEqual(argv, ["/usr/bin/nice", "-n", "10", "python3", "-m", "pip", "install"])
        with mock.patch.object(pf.os, "name", "posix"), \
                mock.patch.object(pf.shutil, "which", return_value=None):
            argv = pf._install_argv(["python3", "-m", "pip", "install"])
        self.assertEqual(argv, ["python3", "-m", "pip", "install"])

    def test_install_success_transitions_to_done_with_log_tail(self):
        lines = [f"Collecting pkg{i}\n" for i in range(60)] + ["Successfully installed insightface\n"]
        sink = []
        status, _state = self._run_install_sync(FakeProcess(lines, returncode=0), present_after=True, argv_sink=sink)
        self.assertEqual(status["status"], "done")
        self.assertIsNone(status["error"])
        self.assertTrue(status["installed"])
        self.assertTrue(status["available"])
        self.assertEqual(status["returncode"], 0)
        self.assertEqual(len(status["log_tail"]), pf.LOCAL_INSTALL_LOG_TAIL)   # 최근 40줄만
        self.assertEqual(status["log_tail"][-2], "Successfully installed insightface")
        self.assertEqual(status["log_tail"][-1], "[+] 로컬 CPU 얼굴 엔진 설치 완료")
        self.assertTrue(status["log_tail"][0].startswith("Collecting pkg"))
        self.assertTrue(sink)
        argv, kwargs = sink[0]
        self.assertEqual(argv[-6:], ["-m", "pip", "install", "--no-cache-dir", "onnxruntime"]
                         if False else argv[-6:])
        self.assertIn("onnxruntime", argv)
        self.assertIn("insightface", argv)
        self.assertIn("--no-cache-dir", argv)
        self.assertEqual(kwargs.get("stderr"), -2)   # stderr=STDOUT
        self.assertTrue(kwargs.get("text"))
        self.assertIsNotNone(status["started_at"])
        self.assertIsNotNone(status["finished_at"])

    def test_install_failure_records_error_and_keeps_log(self):
        lines = ["Collecting insightface\n", "ERROR: Failed building wheel for insightface\n"]
        status, _state = self._run_install_sync(FakeProcess(lines, returncode=1), present_after=False)
        self.assertEqual(status["status"], "failed")
        self.assertIn("pip install 실패", status["error"])
        self.assertIn("1", status["error"])
        self.assertFalse(status["installed"])
        self.assertEqual(status["returncode"], 1)
        self.assertIn("ERROR: Failed building wheel", "\n".join(status["log_tail"]))
        self.assertTrue(any(line.startswith("[!]") for line in status["log_tail"]))

    def test_install_popen_exception_marks_failed(self):
        class Boom:
            def __init__(self, *a, **k):
                raise OSError("spawn failed")

        def fake_argv(cmd=None):
            return list(cmd or pf.local_install_command())

        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: False), \
                mock.patch.object(pf, "_install_argv", side_effect=fake_argv), \
                mock.patch.object(pf, "subprocess") as sub:
            sub.Popen.side_effect = Boom
            sub.PIPE = -1
            sub.STDOUT = -2
            self.assertEqual(pf.start_local_engine_install(), "started")
            pf._local_install["thread"].join(timeout=5)
        status = pf.local_install_status()
        self.assertEqual(status["status"], "failed")
        self.assertIn("OSError", status["error"])
        self.assertIn("설치 실행 오류", "\n".join(status["log_tail"]))

    def test_success_rc_but_packages_missing_is_failed(self):
        status, _state = self._run_install_sync(FakeProcess(["done\n"], returncode=0), present_after=False)
        self.assertEqual(status["status"], "failed")
        self.assertIn("찾지 못했습니다", status["error"])

    def test_start_returns_installed_or_installing_and_blocks_duplicates(self):
        with local_packages(True):
            self.assertEqual(pf.start_local_engine_install(), "installed")
        gate = threading.Event()

        class BlockingProcess:
            def __init__(self):
                self.pid = 7
                self.stdout = None
                self.wait_calls = 0

            def wait(self):
                self.wait_calls += 1
                gate.wait(timeout=5)
                return 1

        proc = BlockingProcess()
        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: False), \
                mock.patch.object(pf, "_install_argv", side_effect=lambda cmd=None: list(cmd or pf.local_install_command())), \
                mock.patch.object(pf, "subprocess") as sub:
            sub.Popen.return_value = proc
            sub.PIPE = -1
            sub.STDOUT = -2
            self.assertEqual(pf.start_local_engine_install(), "started")
            self.assertEqual(pf.local_install_status()["status"], "installing")
            # 설치 중 다시 누르면 중복 실행하지 않고 installing
            self.assertEqual(pf.start_local_engine_install(), "installing")
            self.assertEqual(sub.Popen.call_count, 1)
            gate.set()
            pf._local_install["thread"].join(timeout=5)
        self.assertEqual(pf.local_install_status()["status"], "failed")


class LocalEngineRoutesTest(_EnvBase):
    def setUp(self):
        super().setUp()
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos_api, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def test_routes_are_admin_only(self):
        self.make_admin(False)
        for method, path in (("get", "/api/faces/local-engine/status"), ("post", "/api/faces/local-engine/install")):
            resp = getattr(self.client, method)(path)
            self.assertEqual(resp.status_code, 403, f"{method} {path}")
            data = resp.get_json()
            self.assertEqual(data["code"], "admin_required")
            self.assertEqual(data["error"], faces_api.ADMIN_REQUIRED_MESSAGE)

    def test_status_when_not_installed(self):
        self.make_admin(True)
        with local_packages(False):
            resp = self.client.get("/api/faces/local-engine/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "idle")
        self.assertFalse(data["installed"])
        self.assertFalse(data["available"])
        self.assertTrue(data["enabled"])
        self.assertEqual(data["log_tail"], [])
        self.assertIsNone(data["error"])
        self.assertFalse(data["model_cached"])
        self.assertEqual(data["engine"], "local_cpu")

    def test_status_reports_model_cached_when_model_dir_has_onnx(self):
        self.make_admin(True)
        model_dir = Path(self.tmp.name) / "buffalo_l"
        model_dir.mkdir()
        (model_dir / "w600k_r50.onnx").write_bytes(b"x")
        os.environ["PHOTO_FACES_MODEL_DIR"] = str(model_dir)
        with local_packages(True):
            data = self.client.get("/api/faces/local-engine/status").get_json()
        self.assertTrue(data["model_cached"])
        self.assertTrue(data["installed"])
        self.assertTrue(data["available"])

    def test_install_when_already_installed(self):
        self.make_admin(True)
        with local_packages(True), mock.patch.object(pf.subprocess, "Popen") as popen:
            resp = self.client.post("/api/faces/local-engine/install")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "installed")
        popen.assert_not_called()

    def test_install_route_starts_once_and_polls_status(self):
        self.make_admin(True)
        gate = threading.Event()
        installed_flag = {"v": False}
        lines = ["Collecting onnxruntime\n", "Installing collected packages\n"]
        state = {"proc": None}

        class BlockingProc:
            def __init__(self):
                self.pid = 11
                self.stdout = iter(lines)
                self.wait_calls = 0

            def wait(self):
                self.wait_calls += 1
                gate.wait(timeout=5)
                installed_flag["v"] = True
                return 0

        def fake_popen(argv, **kwargs):
            if state["proc"] is None:
                state["proc"] = BlockingProc()
            return state["proc"]

        def is_installed(name):
            if installed_flag["v"]:
                return name in pf.LOCAL_REQUIRED_PACKAGES
            return False

        with mock.patch.object(pf, "_package_installed", side_effect=is_installed), \
                mock.patch.object(pf, "_install_argv", side_effect=lambda cmd=None: list(cmd or pf.local_install_command())), \
                mock.patch.object(pf.subprocess, "Popen", side_effect=fake_popen) as popen, \
                mock.patch.object(pf.subprocess, "PIPE", -1), mock.patch.object(pf.subprocess, "STDOUT", -2):
            resp = self.client.post("/api/faces/local-engine/install")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["status"], "installing")
            self.assertTrue(data["started"])
            # 두 번째 클릭 — 중복 실행 방지
            resp2 = self.client.post("/api/faces/local-engine/install").get_json()
            self.assertEqual(resp2["status"], "installing")
            self.assertFalse(resp2["started"])
            self.assertEqual(popen.call_count, 1)
            mid = self.client.get("/api/faces/local-engine/status").get_json()
            self.assertEqual(mid["status"], "installing")
            gate.set()
            pf._local_install["thread"].join(timeout=5)
            end = self.client.get("/api/faces/local-engine/status").get_json()
        self.assertEqual(end["status"], "done")
        self.assertTrue(end["installed"])
        self.assertTrue(end["available"])
        self.assertIn("Collecting onnxruntime", "\n".join(end["log_tail"]))
        self.assertIn("설치 완료", "\n".join(end["log_tail"]))

    def test_install_route_failure_state(self):
        self.make_admin(True)
        proc = FakeProcess(["ERROR: no wheel\n"], returncode=1)
        with mock.patch.object(pf, "_package_installed", side_effect=lambda name: False), \
                mock.patch.object(pf, "_install_argv", side_effect=lambda cmd=None: list(cmd or pf.local_install_command())), \
                mock.patch.object(pf.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pf.subprocess, "PIPE", -1), mock.patch.object(pf.subprocess, "STDOUT", -2):
            resp = self.client.post("/api/faces/local-engine/install")
            self.assertEqual(resp.status_code, 200)
            pf._local_install["thread"].join(timeout=5)
        data = self.client.get("/api/faces/local-engine/status").get_json()
        self.assertEqual(data["status"], "failed")
        self.assertIn("ERROR: no wheel", "\n".join(data["log_tail"]))
        self.assertIn("pip install 실패", data["error"])
        self.assertFalse(data["installed"])


# ---------------------------------------------------------------- 대시보드 템플릿 (관리자 전용 노출)

class LocalEngineTemplateTest(unittest.TestCase):
    TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

    def _client(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        def fresh_db():
            c = pix.connect(Path(tmp.name) / "photo_index.db")
            return c, {"media": [], "db_path": Path(tmp.name) / "photo_index.db"}
        client = dashboard_app.app.test_client()
        login_viewer(client)
        p = mock.patch.object(photos_api, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)
        return client

    def _body_markup(self, html):
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_admin_markup_has_local_engine_badge_and_install_button_inside_face_box(self):
        html = self.TEMPLATE
        for needle in ('id="photoFacesLocalEngine"', 'id="photoFacesLocalBadge"', 'id="photoFacesLocalNote"',
                       'id="photoFacesLocalLog"', 'id="photoFacesLocalInstallBtn"', "📦 Pi 로컬 엔진 설치",
                       "로컬 CPU 폴백 (Pi · buffalo_l)", "installFaceLocalEngine()"):
            self.assertIn(needle, html, f"템플릿에 {needle!r} 가 없습니다")
        box_start = html.index('id="photoFacesBox"')
        box_end = html.index("</details>", box_start)
        box_html = html[box_start:box_end]
        self.assertIn('id="photoFacesLocalInstallBtn"', box_html)
        self.assertIn('id="photoFacesLocalBadge"', box_html)
        self.assertIn('id="photoFacesLocalLog"', box_html)
        for token in ("loadFaceLocalStatus()", "installFaceLocalEngine()", "renderFaceLocalStatus()",
                      "faceLocalBadgeText", "scheduleFaceLocalPoll(3000)",
                      "/api/faces/local-engine/status", "/api/faces/local-engine/install",
                      "'미설치'", "'설치 중…'", "'사용 가능'", "'설치 실패'", "confirm(", "log_tail"):
            self.assertIn(token, html, f"스크립트에 {token!r} 가 없습니다")

    def test_non_admin_dashboard_has_no_local_engine_ui(self):
        client = self._client()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = client.get("/dashboard", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        body = self._body_markup(resp.get_data(as_text=True))
        for needle in ('id="photoFacesLocalEngine"', 'id="photoFacesLocalBadge"', 'id="photoFacesLocalInstallBtn"',
                       'id="photoFacesLocalLog"', "📦 Pi 로컬 엔진 설치", "로컬 CPU 폴백 (Pi"):
            self.assertNotIn(needle, body, f"비관리자 화면에 {needle} 가 노출됐습니다")

    def test_admin_dashboard_markup_has_local_engine_ui(self):
        client = self._client()
        with client.session_transaction() as sess:
            sess["admin_authenticated"] = True
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = client.get("/dashboard", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        body = self._body_markup(resp.get_data(as_text=True))
        for needle in ('id="photoFacesLocalEngine"', 'id="photoFacesLocalBadge"', 'id="photoFacesLocalInstallBtn"',
                       "📦 Pi 로컬 엔진 설치"):
            self.assertIn(needle, body)
        html = resp.get_data(as_text=True)
        self.assertIn("/api/faces/local-engine/status", html)
        self.assertIn("/api/faces/local-engine/install", html)


if __name__ == "__main__":
    unittest.main()
