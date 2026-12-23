#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""파이프라인 병렬화 테스트 — tools/photo_faces.py scan_faces · tools/photo_ai.py _analyze_rows

- scan_faces: 기본 동시 2 로 Pi 이미지 준비(photo_ai.prepare_image)와 원격 검출(detect)을
  ThreadPoolExecutor 로 병렬(프리페치) 실행합니다.
  SQLite 쓰기(store_detected_faces)·zero_face 상태 저장·progress 콜백·연속 실패 중단은 메인 스레드에서만 합니다.
  concurrency=1 · PHOTO_FACES_CONCURRENCY=1 이면 예전처럼 한 장씩 직렬입니다.
- photo_ai._analyze_rows: 로컬 LLM Dashboard(base_url)면 기본 동시 2, Gemini 는 항상 1(직렬).
  SQLite 쓰기(save_result)·stats·person_ids 는 메인 스레드에서만 하고, fatal 오류나
  STOP_AFTER_CONSECUTIVE_FAILURES 연속 실패면 새 작업 제출을 멈추고 대기 중인 것을 취소합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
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
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _login_helper  # noqa: E402,F401  실제 일시 정지 기록과 분리
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.media_dir = self.root / "media"
        self.media_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (pf.SCAN_CONCURRENCY_ENV,):
            os.environ.pop(name, None)

    def add_photo(self, taken=None):
        """실제 작은 JPEG 파일 + photos/photo_files 행을 하나 만듭니다."""
        from PIL import Image
        self._n += 1
        idx = self._n
        sha = hashlib.sha256(f"parallel-{idx}".encode()).hexdigest()
        rel = f"d/img_{idx}.jpg"
        dest = self.media_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), ((idx * 37) % 255, (idx * 53) % 255, (idx * 71) % 255)).save(dest, "JPEG")
        conn = pix.connect(self.db_path)
        try:
            photo_id = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 10, 'JPEG', 'image', ?, ?)",
                (sha, taken or f"2026-12-18T12:{idx:02d}:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (photo_id, rel, Path(rel).name))
            conn.commit()
            return photo_id, sha
        finally:
            conn.close()


# ---------------------------------------------------------------- photo_faces.scan_faces

class ScanConcurrencySettingTest(unittest.TestCase):
    def test_scan_concurrency_default_env_arg_and_clamp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(pf.SCAN_CONCURRENCY_ENV, None)
        self.assertEqual(pf.DEFAULT_SCAN_CONCURRENCY, 2)
        self.assertEqual(pf.scan_concurrency(), 2)
        self.assertEqual(pf.scan_concurrency(None), 2)
        self.assertEqual(pf.scan_concurrency(1), 1)
        self.assertEqual(pf.scan_concurrency(4), 4)
        self.assertEqual(pf.scan_concurrency(100), pf.MAX_SCAN_CONCURRENCY)
        self.assertEqual(pf.scan_concurrency(0), 1)
        self.assertEqual(pf.scan_concurrency("bad"), 2)
        with mock.patch.dict(os.environ, {pf.SCAN_CONCURRENCY_ENV: "3"}):
            self.assertEqual(pf.scan_concurrency(), 3)
            self.assertEqual(pf.scan_concurrency(1), 1)   # CLI 인자가 환경변수보다 우선
        with mock.patch.dict(os.environ, {pf.SCAN_CONCURRENCY_ENV: "nope"}):
            self.assertEqual(pf.scan_concurrency(), 2)


class ScanFacesParallelTest(_Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(pf, "FACE_SCAN_STATE", self.root / "photo_faces_scanned.json")
        p.start()
        self.addCleanup(p.stop)
        self.main_ident = threading.get_ident()

    def _face(self):
        return [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": [1.0, 0.0, 0.0, 0.0]}]

    def test_parallel_prefetch_runs_detect_concurrently_and_db_writes_on_main_thread(self):
        pids = [self.add_photo()[0] for _ in range(4)]
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        barrier = threading.Barrier(2)   # 두 검출이 동시에 도는 것만 통과 (직렬이면 시간 초과로 실패)
        detect_idents = []
        logs, events, store_idents, progress_idents = [], [], [], []

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            detect_idents.append(threading.get_ident())
            self.assertEqual(timeout, pf.SCAN_DETECT_TIMEOUT)
            barrier.wait(timeout=5)
            return {"faces": self._face()}

        real_store = pf.store_detected_faces

        def spy_store(c, sha, faces, auto_match_threshold=pf.AUTO_MATCH_THRESHOLD, rotation=0):
            store_idents.append(threading.get_ident())
            return real_store(c, sha, faces, auto_match_threshold=auto_match_threshold, rotation=rotation)

        def progress(ev):
            progress_idents.append(threading.get_ident())
            events.append(dict(ev))

        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}), \
                 mock.patch.object(pf, "store_detected_faces", side_effect=spy_store), \
                 mock.patch.object(pf, "_save_scan_state", wraps=pf._save_scan_state) as save_state:
                res = pf.scan_faces(conn, {"media": [{"name": "SSD", "path": str(self.media_dir)}]},
                                    {"base_url": "http://127.0.0.1:8770/v1", "token": "t"},
                                    only_people=False, log=logs.append, detect_fn=detect_fn, progress=progress)
                save_state.assert_called()   # 스캔이 끝나면 메인 스레드에서 상태를 저장합니다
            rows = conn.execute(
                "SELECT p.id AS photo_id, COUNT(*) AS n FROM photo_faces f JOIN photos p ON p.sha256 = f.sha256 "
                "GROUP BY p.id").fetchall()
        finally:
            conn.close()
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["faces"], 4)
        self.assertEqual(res["failed"], 0)
        self.assertFalse(res["stopped"])
        self.assertEqual(sorted(r["photo_id"] for r in rows), sorted(pids))
        self.assertTrue(all(r["n"] == 1 for r in rows))
        # 검출은 워커 스레드에서, 결과 처리는 제출 순서대로 메인 스레드에서
        self.assertEqual(len(detect_idents), 4)
        self.assertTrue(all(i != self.main_ident for i in detect_idents))
        self.assertLessEqual(len(set(detect_idents)), 2)
        self.assertTrue(store_idents and all(i == self.main_ident for i in store_idents))
        self.assertTrue(progress_idents and all(i == self.main_ident for i in progress_idents))
        self.assertEqual([e["done"] for e in events], [1, 2, 3, 4])
        self.assertEqual([e["total"] for e in events], [4, 4, 4, 4])
        self.assertEqual(events[-1]["faces"], 4)

    def test_parallel_saves_zero_face_state_for_photo_without_faces(self):
        self.add_photo()
        self.add_photo()
        conn = pix.connect(self.db_path)
        calls = {"n": 0}
        lock = threading.Lock()

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            with lock:
                calls["n"] += 1
                n = calls["n"]
            return {"faces": self._face() if n == 1 else []}

        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res = pf.scan_faces(conn, {"media": []}, {"base_url": "http://x/v1"},
                                    only_people=False, log=lambda *_: None, detect_fn=detect_fn, concurrency=2)
        finally:
            conn.close()
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["faces"], 1)
        zero_face = pf._load_scan_state().get("zero_face") or {}
        self.assertEqual(len(zero_face), 1)

    def test_concurrency_one_and_env_one_run_serially_on_main_thread(self):
        for _ in range(3):
            self.add_photo()
        detect_idents, store_idents, events = [], [], []

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            detect_idents.append(threading.get_ident())
            return {"faces": self._face()}

        real_store = pf.store_detected_faces

        def spy_store(c, sha, faces, auto_match_threshold=pf.AUTO_MATCH_THRESHOLD, rotation=0):
            store_idents.append(threading.get_ident())
            return real_store(c, sha, faces, auto_match_threshold=auto_match_threshold, rotation=rotation)

        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}), \
                 mock.patch.object(pf, "store_detected_faces", side_effect=spy_store):
                res = pf.scan_faces(conn, {"media": []}, {"base_url": "http://x/v1"}, only_people=False,
                                    log=lambda *_: None, detect_fn=detect_fn, progress=events.append,
                                    concurrency=1)
        finally:
            conn.close()
        self.assertEqual(res["scanned"], 3)
        self.assertEqual(detect_idents, [self.main_ident] * 3)   # 예전처럼 직렬
        self.assertEqual(store_idents, [self.main_ident] * 3)
        self.assertEqual([e["done"] for e in events], [1, 2, 3])

        # PHOTO_FACES_CONCURRENCY=1 환경변수도 직렬로 동작합니다
        detect_idents.clear()
        for _ in range(2):
            self.add_photo()
        conn = pix.connect(self.db_path)
        try:
            with mock.patch.dict(os.environ, {pf.SCAN_CONCURRENCY_ENV: "1"}), \
                 mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res2 = pf.scan_faces(conn, {"media": []}, {"base_url": "http://x/v1"}, only_people=False,
                                     log=lambda *_: None, detect_fn=detect_fn)
        finally:
            conn.close()
        self.assertEqual(res2["scanned"], 2)
        self.assertEqual(detect_idents, [self.main_ident] * 2)

    def test_fatal_error_stops_submitting_new_work(self):
        for _ in range(8):
            self.add_photo()
        conn = pix.connect(self.db_path)
        calls = []
        lock = threading.Lock()

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            with lock:
                calls.append(threading.get_ident())
                n = len(calls)
            time.sleep(0.05)
            raise pf.FaceRemoteError("엔진 연결 끊김", fatal=True)

        events = []
        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res = pf.scan_faces(conn, {"media": []}, {"base_url": "http://x/v1"}, only_people=False,
                                    log=lambda *_: None, detect_fn=detect_fn, progress=events.append, concurrency=3)
            count = conn.execute("SELECT COUNT(*) FROM photo_faces").fetchone()[0]
        finally:
            conn.close()
        self.assertTrue(res["stopped"])
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(count, 0)
        self.assertGreaterEqual(len(calls), 1)
        self.assertLessEqual(len(calls), 3)   # 첫 창(3장)까지만 제출되고 나머지는 취소
        self.assertTrue(events[-1]["stopped"])

    def test_consecutive_failures_stop_submitting_new_work(self):
        for _ in range(12):
            self.add_photo()
        conn = pix.connect(self.db_path)
        calls = []
        lock = threading.Lock()

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            with lock:
                calls.append(jpeg)
            raise pf.FaceRemoteError("요청 오류 400", fatal=False)

        events = []
        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}):
                res = pf.scan_faces(conn, {"media": []}, {"base_url": "http://x/v1"}, only_people=False,
                                    log=lambda *_: None, detect_fn=detect_fn, progress=events.append, concurrency=2)
        finally:
            conn.close()
        self.assertTrue(res["stopped"])
        self.assertEqual(res["failed"], photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES)
        self.assertEqual(res["scanned"], 0)
        # 5장 실패로 중단 — 창(2)만큼 미리 제출된 것까지만 호출되고 나머지는 제출되지 않습니다
        self.assertLessEqual(len(calls), photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES + 1)
        self.assertLess(len(calls), 12)
        self.assertEqual(len(events), photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES)


# ---------------------------------------------------------------- photo_ai.resolve_concurrency

class AnalyzeConcurrencySettingTest(unittest.TestCase):
    def test_resolve_concurrency_rules(self):
        local = {"base_url": "http://127.0.0.1:8770/v1", "concurrency": None}
        self.assertEqual(photo_ai.resolve_concurrency(local, None, "vision"), 2)
        self.assertEqual(photo_ai.resolve_concurrency({"base_url": "", "concurrency": None}, None, "vision"), 1)
        self.assertEqual(photo_ai.resolve_concurrency({}, None, "vision"), 1)
        # Gemini 는 rate limit 민감 — 설정과 상관없이 항상 1
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency=4), None, photo_ai.GEMINI), 1)
        self.assertEqual(photo_ai.resolve_concurrency(local, SimpleNamespace(concurrency=4), photo_ai.GEMINI), 1)
        # config.json photo_ai.concurrency / CLI --concurrency
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency=3), None, "vision"), 3)
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency=3),
                                                      SimpleNamespace(concurrency=1), "vision"), 1)
        self.assertEqual(photo_ai.resolve_concurrency(local, SimpleNamespace(concurrency=99), "vision"),
                         photo_ai.MAX_CONCURRENCY)
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency="bad"), None, "vision"), 2)
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency=0), None, "vision"), 1)
        self.assertEqual(photo_ai.resolve_concurrency(dict(local, concurrency=""), None, "vision"), 2)


# ---------------------------------------------------------------- photo_ai._analyze_rows

class AnalyzeRowsParallelTest(_Base):
    def setUp(self):
        super().setUp()
        self.main_ident = threading.get_ident()
        self.cfg = dict(photo_ai.DEFAULTS, base_url="http://127.0.0.1:8770/v1", model="vision",
                        max_side=64, gemini_max_side=64, max_tags=12, skip_sensitive=True, use_hints=True,
                        concurrency=None, timeout=5)
        self.args = SimpleNamespace(verbose=False)

    def _rows(self, n):
        return [{"id": self.add_photo()[0]} for _ in range(n)]

    def _patches(self):
        return [
            mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.media_dir}),
            mock.patch.object(pix, "_find_source",
                              side_effect=lambda conn, roots, pid: self.root / f"img{pid}.jpg"),
        ]

    def test_parallel_analyzes_concurrently_and_writes_db_on_main_thread_in_order(self):
        rows = self._rows(4)
        pids = [r["id"] for r in rows]
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        barrier = threading.Barrier(2)   # 두 원격 요청이 동시에 도는 것만 통과 (직렬이면 시간 초과로 실패)
        worker_idents, save_idents, set_current_idents, saved = [], [], [], []
        prepare_idents = []

        def fake_prepare(src, max_side, rotation=0):
            prepare_idents.append(threading.get_ident())
            return f"jpeg:{Path(src).stem}:{max_side}:{rotation}".encode()

        def fake_analyze_bytes(cfg, model, jpeg, hints=None, comment=None, previous=None,
                               want_location=False, ref=""):
            worker_idents.append(threading.get_ident())
            barrier.wait(timeout=5)
            pid = int(ref.split(":")[1])
            person = pid % 2 == 0
            return {"caption": f"사진 {pid} 설명", "tags": ["인물", "가족"] if person else ["풍경"],
                    "text": None, "sensitive": False, "has_person": person, "raw": "{}", "model": model}

        real_save = photo_ai.save_result

        def spy_save(c, sha, model, result=None, error=None, photo_id=None):
            save_idents.append(threading.get_ident())
            saved.append((photo_id, None if result is None else result["caption"], error))
            return real_save(c, sha, model, result=result, error=error, photo_id=photo_id)

        def spy_current(pid):
            set_current_idents.append(threading.get_ident())

        stats = {"done": 0, "person_ids": []}
        try:
            with self._patches()[0], self._patches()[1], \
                 mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                 mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze_bytes), \
                 mock.patch.object(photo_ai, "save_result", side_effect=spy_save), \
                 mock.patch.object(photo_ai, "set_current", side_effect=spy_current):
                finished = photo_ai._analyze_rows(conn, dict(self.cfg), {}, self.args, "vision", rows, stats=stats)
            db_rows = {r["sha256"]: r["caption"] for r in
                       conn.execute("SELECT sha256, caption FROM photo_ai").fetchall()}
            tag_rows = conn.execute(
                "SELECT sha256, tag FROM photo_tags WHERE source = 'ai' ORDER BY sha256, tag").fetchall()
        finally:
            conn.close()
        self.assertTrue(finished)
        self.assertEqual(stats["done"], 4)
        # 사람 사진(짝수 id)만 person_ids 에 쌓임 — 순서도 제출 순서 그대로
        self.assertEqual(stats["person_ids"], [pid for pid in pids if pid % 2 == 0])
        # 원격 요청·이미지 준비는 워커 스레드에서 병렬로
        self.assertEqual(len(worker_idents), 4)
        self.assertTrue(all(i != self.main_ident for i in worker_idents))
        self.assertGreaterEqual(len(set(worker_idents)), 2)
        self.assertTrue(all(i != self.main_ident for i in prepare_idents))
        # DB 쓰기·현재 사진 표시는 메인 스레드에서만, 제출 순서대로
        self.assertEqual(save_idents, [self.main_ident] * 4)
        self.assertEqual([s[0] for s in saved], pids)
        self.assertEqual([s[1] for s in saved], [f"사진 {pid} 설명" for pid in pids])
        self.assertTrue(all(s[2] is None for s in saved))
        self.assertTrue(set_current_idents and all(i == self.main_ident for i in set_current_idents))
        # DB 에 실제로 저장됐는지
        self.assertEqual(len(db_rows), 4)
        self.assertEqual(sorted(db_rows.values()), sorted(f"사진 {pid} 설명" for pid in pids))
        self.assertTrue(any(t["tag"] == "인물" for t in tag_rows))

    def test_gemini_stays_serial_on_main_thread_even_with_concurrency(self):
        rows = self._rows(2)
        seen = []

        def fake_reconnect(conn, cfg, photo_id, src, model):
            seen.append((threading.get_ident(), photo_id))
            return {"caption": "사진", "tags": ["풍경"], "has_person": False, "model": photo_ai.GEMINI}

        stats = {"done": 0, "person_ids": []}
        with self._patches()[0], self._patches()[1], \
             mock.patch.object(photo_ai, "set_current"), \
             mock.patch.object(photo_ai, "analyze_bytes") as analyze_bytes, \
             mock.patch.object(photo_ai, "_analyze_with_reconnect", side_effect=fake_reconnect):
            finished = photo_ai._analyze_rows(None, dict(self.cfg, concurrency=4), {}, self.args,
                                              photo_ai.GEMINI, rows, stats=stats)
        self.assertTrue(finished)
        self.assertEqual(stats["done"], 2)
        self.assertEqual([i for i, _ in seen], [self.main_ident, self.main_ident])
        analyze_bytes.assert_not_called()

    def test_concurrency_one_cli_uses_serial_path(self):
        rows = self._rows(2)
        seen = []

        def fake_reconnect(conn, cfg, photo_id, src, model):
            seen.append(threading.get_ident())
            return {"caption": "사진", "tags": ["인물"], "has_person": True, "model": "vision"}

        stats = {"done": 0, "person_ids": []}
        args = SimpleNamespace(verbose=False, concurrency=1)
        with self._patches()[0], self._patches()[1], \
             mock.patch.object(photo_ai, "set_current"), \
             mock.patch.object(photo_ai, "analyze_bytes") as analyze_bytes, \
             mock.patch.object(photo_ai, "_analyze_with_reconnect", side_effect=fake_reconnect):
            finished = photo_ai._analyze_rows(None, dict(self.cfg, concurrency=4), {}, args, "vision",
                                              rows, stats=stats)
        self.assertTrue(finished)
        self.assertEqual(seen, [self.main_ident, self.main_ident])
        self.assertEqual(stats, {"done": 2, "person_ids": [r["id"] for r in rows]})
        analyze_bytes.assert_not_called()

    def test_fatal_error_stops_submitting_and_records_nothing(self):
        rows = self._rows(8)
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        calls, save_calls = [], []
        lock = threading.Lock()

        def fake_prepare(src, max_side, rotation=0):
            return b"jpeg"

        def fake_analyze_bytes(cfg, model, jpeg, *a, **kw):
            with lock:
                calls.append(threading.get_ident())
            time.sleep(0.05)
            raise photo_ai.LLMError("토큰이 거부됐습니다 (403)", fatal=True)

        real_save = photo_ai.save_result

        def spy_save(c, sha, model, result=None, error=None, photo_id=None):
            save_calls.append(photo_id)
            return real_save(c, sha, model, result=result, error=error, photo_id=photo_id)

        stats = {"done": 0, "person_ids": []}
        try:
            with self._patches()[0], self._patches()[1], \
                 mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                 mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze_bytes), \
                 mock.patch.object(photo_ai, "save_result", side_effect=spy_save), \
                 mock.patch.object(photo_ai, "set_current"):
                finished = photo_ai._analyze_rows(conn, dict(self.cfg), {}, self.args, "vision", rows, stats=stats)
            count = conn.execute("SELECT COUNT(*) FROM photo_ai").fetchone()[0]
        finally:
            conn.close()
        self.assertFalse(finished)
        self.assertEqual(stats["done"], 0)
        self.assertEqual(save_calls, [])          # fatal 은 사진 탓이 아니라 기록하지 않음
        self.assertEqual(count, 0)
        self.assertGreaterEqual(len(calls), 1)
        self.assertLessEqual(len(calls), 2)       # 첫 창(2장)만 제출되고 나머지 6장은 제출 안 함
        self.assertLess(len(calls), 8)

    def test_consecutive_failures_stop_and_record_errors(self):
        rows = self._rows(12)
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        calls = []
        lock = threading.Lock()

        def fake_prepare(src, max_side, rotation=0):
            return b"jpeg"

        def fake_analyze_bytes(cfg, model, jpeg, *a, **kw):
            with lock:
                calls.append(1)
            raise photo_ai.LLMError("응답에서 JSON 을 찾지 못했습니다", fatal=False)

        stats = {"done": 0, "person_ids": []}
        try:
            with self._patches()[0], self._patches()[1], \
                 mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                 mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze_bytes), \
                 mock.patch.object(photo_ai, "set_current"):
                finished = photo_ai._analyze_rows(conn, dict(self.cfg), {}, self.args, "vision", rows, stats=stats)
            err_rows = conn.execute(
                "SELECT sha256, error FROM photo_ai WHERE caption IS NULL AND error IS NOT NULL").fetchall()
        finally:
            conn.close()
        self.assertFalse(finished)
        self.assertEqual(stats["done"], 0)
        self.assertEqual(len(err_rows), photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES)
        self.assertTrue(all("JSON" in r["error"] for r in err_rows))
        self.assertLessEqual(len(calls), photo_ai.STOP_AFTER_CONSECUTIVE_FAILURES + 1)
        self.assertLess(len(calls), 12)           # 나머지 사진은 제출하지 않음

    def test_image_prepare_failure_is_recorded_and_other_photos_continue(self):
        rows = self._rows(3)
        pids = [r["id"] for r in rows]
        conn = pix.connect(self.db_path)
        conn.execute("PRAGMA busy_timeout = 60000")
        bad = self.root / f"img{pids[0]}.jpg"

        def fake_prepare(src, max_side, rotation=0):
            if Path(src) == bad:
                raise OSError("truncated")
            return b"jpeg"

        def fake_analyze_bytes(cfg, model, jpeg, *a, **kw):
            return {"caption": "정상", "tags": ["풍경"], "text": None, "sensitive": False,
                    "has_person": False, "raw": "{}", "model": model}

        stats = {"done": 0, "person_ids": []}
        try:
            with self._patches()[0], self._patches()[1], \
                 mock.patch.object(photo_ai, "prepare_image", side_effect=fake_prepare), \
                 mock.patch.object(photo_ai, "analyze_bytes", side_effect=fake_analyze_bytes), \
                 mock.patch.object(photo_ai, "set_current"):
                finished = photo_ai._analyze_rows(conn, dict(self.cfg), {}, self.args, "vision", rows, stats=stats)
            db = {r["sha256"]: (r["caption"], r["error"]) for r in
                  conn.execute("SELECT sha256, caption, error FROM photo_ai").fetchall()}
            first_sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pids[0],)).fetchone()[0]
        finally:
            conn.close()
        self.assertTrue(finished)
        self.assertEqual(stats["done"], 2)
        self.assertEqual(len(db), 3)
        captions = sorted((v[0] or "") for v in db.values())
        self.assertEqual(captions, ["", "정상", "정상"])
        self.assertIsNone(db[first_sha][0])
        self.assertIn("이미지를 읽지 못했습니다", db[first_sha][1])
        errors = [v[1] for v in db.values() if v[1]]
        self.assertEqual(len(errors), 1)


if __name__ == "__main__":
    unittest.main()
