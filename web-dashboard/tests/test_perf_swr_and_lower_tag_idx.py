#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""성능 1차 최적화 회귀 테스트 — LOWER(tag) 표현 인덱스 + facets · faces/people · faces/status SWR 캐시

- photo_tags(LOWER(tag), sha256) 표현 인덱스가 새 DB 와 예전(인덱스가 빠진) DB 양쪽에서 만들어지고,
  LOWER(tag) IN (...) 조회가 그 인덱스를 탄다 (EXPLAIN QUERY PLAN).
- swr_cache: TTL 이 지난 값은 기다리지 않고 바로 돌려주며 백그라운드 스레드 하나로 갱신(같은 키에
  갱신 스레드는 언제나 하나), 캐시가 빈 첫 요청은 동시 요청이 한 번만 계산(singleflight),
  무효화하면 진행 중이던 계산 결과는 버린다.
- /api/photos/facets · /api/faces/people · /api/faces/status 는 캐시가 있으면 즉시(stale) 응답하고
  백그라운드에서 갱신합니다. 얼굴 변경 API(PATCH 이름 변경 등)와 photos._invalidate_caches() 는
  캐시를 바로 비워 다음 요청이 새 값을 동기 계산으로 돌려줍니다(바로 반영).
  /api/faces/status 의 scan 같은 실시간 필드는 캐시와 상관없이 늘 새 값입니다.

실행: cd web-dashboard && PYTHONPATH=tests python3 -m unittest tests.test_perf_swr_and_lower_tag_idx -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import swr_cache  # noqa: E402

ANN, BOB, STRANGER = ([1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0])


def face(vec, x=0.1):
    return {"bbox": [x, 0.1, 0.2, 0.2], "score": 0.9, "embedding": vec}


def _wait_until(cond, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return bool(cond())


class _ApiBase(unittest.TestCase):
    """진짜 photos._db() 를 temp DB 로 향하게 하고(load_config 패치) API 를 부르는 헬퍼."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.cfg = {"db_path": self.db_path, "media": [{"name": "SSD", "path": str(Path(self.tmp.name) / "no-ssd")}],
                    "extensions": set()}
        p = mock.patch.object(pix, "load_config", side_effect=lambda: dict(self.cfg))
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        old_prop = dashboard_app.app.config.get("PROPAGATE_EXCEPTIONS")
        self.addCleanup(dashboard_app.app.config.__setitem__, "PROPAGATE_EXCEPTIONS", old_prop)
        dashboard_app.app.config["PROPAGATE_EXCEPTIONS"] = False
        self._reset_caches()
        self.addCleanup(self._reset_caches)
        self._n = 0
        with self.client.session_transaction() as s:
            s["authenticated"] = True
            s["username"] = "family"
            s["role"] = "user"
        self.make_admin(True)

    def _reset_caches(self):
        for cache in (photos._facets_cache, photos._tags_cache, photos._tag_weights_cache):
            cache.clear()
        with photos._facets_lock:
            photos._facets_inflight.clear()
            photos._facets_failed.clear()
        photos._data_stamp_cache["value"] = None
        photos._data_stamp_cache["path"] = None
        faces._invalidate_face_caches()

    def make_admin(self, on=True):
        with self.client.session_transaction() as s:
            if on:
                s["admin_authenticated"] = True
                s["admin_last_active"] = time.time()
                s["role"] = "admin"
            else:
                s.pop("admin_authenticated", None)
                s.pop("admin_last_active", None)

    def call(self, method, path, client=None, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(client or self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, *, taken_at="2026-12-18T09:00:00", tags=()):
        self._n += 1
        sha = hashlib.sha256(f"swr-test-{self._n}".encode()).hexdigest()
        now = pix.now_iso()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, now)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at, changed_at) "
                "VALUES (?, 1, ?, ?, 0, ?, ?)",
                (pid, f"2026/12/IMG_{self._n}.JPG", f"IMG_{self._n}.JPG", now, now))
            for t in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", (sha, t))
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()


# ------------------------------------------------------------------ 1) LOWER(tag) 표현 인덱스

class LowerTagIndexTest(_ApiBase):
    def _index_names(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        finally:
            conn.close()

    def test_schema_declares_lower_tag_index_on_new_db(self):
        self.assertIn("idx_photo_tags_lower_tag_sha", pix.SCHEMA_INDEXES)
        self.assertIn("idx_photo_tags_lower_tag_sha", self._index_names())
        conn = sqlite3.connect(self.db_path)
        try:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_photo_tags_lower_tag_sha'").fetchone()[0]
        finally:
            conn.close()
        self.assertIn("LOWER(tag)", sql)
        self.assertIn("sha256", sql)

    def test_old_db_without_index_gets_it_on_migrate(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP INDEX idx_photo_tags_lower_tag_sha")
        conn.commit()
        conn.close()
        self.assertNotIn("idx_photo_tags_lower_tag_sha", self._index_names())
        conn = pix.connect(self.db_path)   # migrate() 가 빠진 인덱스를 다시 만듭니다
        conn.close()
        self.assertIn("idx_photo_tags_lower_tag_sha", self._index_names())

    def test_explain_query_plan_uses_lower_tag_index(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [("a" * 64, "서준"), ("b" * 64, "SeoJun"), ("c" * 64, "여행")])
            conn.commit()
            plan = [r[3] for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT sha256 FROM photo_tags WHERE LOWER(tag) IN (?, ?)", ("서준", "seojun"))]
            joined = " | ".join(plan)
            self.assertIn("idx_photo_tags_lower_tag_sha", joined)
            self.assertNotIn("SCAN photo_tags", joined)
            # 대소문자 무시 조회가 실제로 두 행을 찾습니다
            shas = {r[0] for r in conn.execute(
                "SELECT sha256 FROM photo_tags WHERE LOWER(tag) IN (?, ?)", ("서준", "seojun"))}
            self.assertEqual(shas, {"a" * 64, "b" * 64})
        finally:
            conn.close()


# ------------------------------------------------------------------ 2) swr_cache 단위 동작

class SwrCacheUnitTest(unittest.TestCase):
    def setUp(self):
        self.entries, self.lock, self.inflight, self.failed = {}, threading.Lock(), {}, {}

    def get(self, key, compute, ttl=10.0, now_fn=time.time):
        return swr_cache.get_or_compute_swr(self.entries, self.lock, self.inflight, self.failed,
                                            key, ttl, 4, compute, wait=5.0, backoff=2.0, now_fn=now_fn)

    def test_fresh_entry_is_returned_without_compute(self):
        self.entries["k"] = (time.time() + 60, "fresh")
        calls = []
        self.assertEqual(self.get("k", lambda: calls.append(1) or "new"), "fresh")
        self.assertEqual(calls, [])

    def test_stale_entry_returns_immediately_and_refreshes_once_in_background(self):
        self.entries["k"] = (0.0, "old")
        started, release = threading.Event(), threading.Event()
        calls = []

        def compute():
            calls.append(1)
            started.set()
            release.wait(3.0)
            return "new"

        t0 = time.time()
        value = self.get("k", compute)
        elapsed = time.time() - t0
        self.assertEqual(value, "old")               # 기다리지 않고 예전 값 바로
        self.assertLess(elapsed, 0.2, f"stale 응답이 {elapsed:.2f}초 걸렸습니다")
        self.assertTrue(started.wait(1.0), "백그라운드 갱신이 시작되지 않았습니다")
        # 갱신이 도는 동안 들어온 요청도 예전 값을 바로 받고, 계산을 또 시작하지 않습니다
        self.assertEqual(self.get("k", compute), "old")
        self.assertEqual(calls, [1])
        release.set()
        self.assertTrue(_wait_until(lambda: self.entries["k"][1] == "new"), self.entries)
        self.assertEqual(calls, [1])
        self.assertEqual(self.inflight, {})
        self.assertEqual(self.get("k", compute), "new")   # 이제는 새 값, 추가 계산 없음
        self.assertEqual(calls, [1])

    def test_cold_cache_singleflight_computes_once_for_concurrent_requests(self):
        n = 6
        barrier = threading.Barrier(n)
        calls = []
        lock = threading.Lock()

        def compute():
            with lock:
                calls.append(1)
            time.sleep(0.15)
            return "computed"

        results = []

        def worker():
            barrier.wait()
            results.append(self.get("cold", compute))

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, ["computed"] * n)
        self.assertEqual(len(calls), 1, "동시 요청인데 계산이 여러 번 돌았습니다 (singleflight 실패)")

    def test_invalidate_discards_result_of_refresh_started_before_it(self):
        self.entries["k"] = (0.0, "old")
        started, release, done = threading.Event(), threading.Event(), threading.Event()

        def compute():
            started.set()
            release.wait(3.0)
            done.set()
            return "stale-after-invalidate"

        self.assertEqual(self.get("k", compute), "old")
        self.assertTrue(started.wait(1.0))
        swr_cache.invalidate(self.entries, self.lock, self.inflight, self.failed)
        self.assertEqual(self.entries, {})
        release.set()
        self.assertTrue(done.wait(1.0))
        time.sleep(0.05)
        self.assertNotIn("k", self.entries, "무효화 전에 시작한 계산 결과가 캐시에 다시 들어갔습니다")

    def test_failed_refresh_keeps_stale_value_and_backs_off(self):
        self.entries["k"] = (0.0, "old")
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("db locked")

        self.assertEqual(self.get("k", boom), "old")
        self.assertTrue(_wait_until(lambda: "k" in self.failed))
        self.assertEqual(self.entries["k"][1], "old")
        # backoff 동안은 다시 시도하지 않습니다
        self.assertEqual(self.get("k", boom), "old")
        self.assertEqual(len(calls), 1)
        # backoff 가 지나면 다시 갱신을 시도합니다
        self.failed["k"] = 0.0
        self.assertEqual(self.get("k", lambda: "recovered"), "old")
        self.assertTrue(_wait_until(lambda: self.entries["k"][1] == "recovered"))


# ------------------------------------------------------------------ 3) /api/photos/facets SWR

class FacetsSwrApiTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.add_photo(tags=("family",), taken_at="2026-12-18T09:00:00")
        self.add_photo(tags=("family", "trip"), taken_at="2026-12-19T09:00:00")

    @staticmethod
    def _expire_all(entries):
        for k in list(entries):
            entries[k] = (0.0, entries[k][1])

    def test_facets_returns_stale_immediately_and_refreshes_in_background(self):
        # 내용 서명은 테스트 동안 그대로 두어(긴 TTL) 같은 키로 갱신되는지 봅니다
        with mock.patch.object(photos, "DATA_STAMP_TTL", 600.0):
            photos._data_stamp_cache["value"] = None
            photos._data_stamp_cache["path"] = None
            first = self.call("get", "/api/photos/facets")
            self.assertEqual(first.status_code, 200, first.get_data(as_text=True)[:200])
            self.assertEqual(first.get_json()["total"], 2)

            orig = photos._facets_heavy
            started, release = threading.Event(), threading.Event()
            calls = []

            def slow(conn, *args, **kwargs):
                calls.append(1)
                started.set()
                release.wait(3.0)
                return orig(conn, *args, **kwargs)

            self._expire_all(photos._facets_cache)
            self.add_photo(tags=("family",), taken_at="2026-12-20T09:00:00")   # 새 사진 1장
            with mock.patch.object(photos, "_facets_heavy", side_effect=slow):
                t0 = time.time()
                resp = self.call("get", "/api/photos/facets")
                elapsed = time.time() - t0
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
                self.assertEqual(resp.get_json()["total"], 2, "예전 캐시 값을 바로 돌려줘야 합니다")
                self.assertLess(elapsed, 0.5, f"stale 응답이 {elapsed:.2f}초 걸렸습니다 (기다리면 안 됨)")
                self.assertTrue(started.wait(1.0), "백그라운드 facets 갱신이 시작되지 않았습니다")
                # 갱신이 도는 중에 들어온 요청도 즉시 예전 값, 계산은 한 번만
                again = self.call("get", "/api/photos/facets")
                self.assertEqual(again.get_json()["total"], 2)
                self.assertEqual(len(calls), 1)
                release.set()
                self.assertTrue(_wait_until(
                    lambda: any(v[1].get("total") == 3 for v in photos._facets_cache.values())),
                    "백그라운드 facets 갱신이 캐시를 새 값으로 바꾸지 않았습니다")
            after = self.call("get", "/api/photos/facets")
            self.assertEqual(after.get_json()["total"], 3)
            self.assertEqual(len(calls), 1, "새 값으로 바뀐 뒤에는 다시 계산하지 않아야 합니다")

    def test_facets_stamp_change_returns_previous_value_and_refreshes(self):
        # 스캐너·AI 처럼 캐시를 직접 무효화하지 않는 쪽이 DB 를 바꿔 내용 서명이 달라진 경우:
        # 같은 가시성·종류의 예전 값을 즉시 돌려주고 새 키를 백그라운드에서 계산합니다.
        with mock.patch.object(photos, "DATA_STAMP_TTL", 600.0):
            first = self.call("get", "/api/photos/facets")
            self.assertEqual(first.get_json()["total"], 2)
            self.add_photo(tags=("family",))   # DB 에 새 사진 → 내용 서명이 달라짐
            photos._data_stamp_cache["value"] = None
            photos._data_stamp_cache["path"] = None
            orig = photos._facets_heavy
            started, release = threading.Event(), threading.Event()
            calls = []

            def slow(conn, *args, **kwargs):
                calls.append(1)
                started.set()
                release.wait(3.0)
                return orig(conn, *args, **kwargs)

            with mock.patch.object(photos, "_facets_heavy", side_effect=slow):
                t0 = time.time()
                resp = self.call("get", "/api/photos/facets")
                elapsed = time.time() - t0
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["total"], 2, "서명이 바뀌어도 예전 값을 즉시 돌려줘야 합니다")
                self.assertLess(elapsed, 0.5, f"stale 응답이 {elapsed:.2f}초 걸렸습니다 (기다리면 안 됨)")
                self.assertTrue(started.wait(1.0), "새 키의 백그라운드 갱신이 시작되지 않았습니다")
                release.set()
            self.assertTrue(_wait_until(
                lambda: any(v[1].get("total") == 3 for v in photos._facets_cache.values())))
            after = self.call("get", "/api/photos/facets")
            self.assertEqual(after.get_json()["total"], 3)
            self.assertEqual(len(calls), 1)

    def test_invalidate_facets_discards_refresh_in_flight(self):
        with mock.patch.object(photos, "DATA_STAMP_TTL", 600.0):
            self.call("get", "/api/photos/facets")
            orig = photos._facets_heavy
            started, release, done = threading.Event(), threading.Event(), threading.Event()

            def slow(conn):
                started.set()
                release.wait(3.0)
                done.set()
                return orig(conn)

            self._expire_all(photos._facets_cache)
            with mock.patch.object(photos, "_facets_heavy", side_effect=slow):
                resp = self.call("get", "/api/photos/facets")
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(started.wait(1.0))
                photos._invalidate_facets()   # 변경 API 가 캐시를 비우는 상황
                self.assertEqual(photos._facets_cache, {})
                release.set()
                self.assertTrue(done.wait(1.0))
            time.sleep(0.05)
            self.assertEqual(photos._facets_cache, {}, "무효화 전 계산 결과가 캐시에 다시 들어갔습니다")


# ------------------------------------------------------------------ 4) /api/faces/people · /api/faces/status SWR

class FacesSwrApiTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.conn = pix.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.ann_sha = self._photo(face(ANN))
        self.both_sha = self._photo(face(ANN), face(BOB, 0.6))
        self.bob_sha = self._photo(face(BOB))
        pf.cluster_unassigned_faces(self.conn)
        self.ann_id = pf.assign_cluster_to_person(self.conn, self._cluster_of(self.ann_sha), "Ann")["person_id"]
        self.bob_id = pf.assign_cluster_to_person(self.conn, self._cluster_of(self.bob_sha), "Bob")["person_id"]
        faces._invalidate_face_caches()
        # 상태 API 의 원격 엔진 확인(HTTP)은 시험에서 부르지 않습니다
        engine = {"reachable": False, "available": False, "loaded": False, "local_engine": {},
                  "local_fallback_available": False, "effective": None}
        p = mock.patch.object(faces, "_remote_engine_state", side_effect=lambda *a, **k: dict(engine))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(faces._reset_scan_state)
        self.addCleanup(faces.reset_auto_scan_state)

    def _photo(self, *found):
        self._n += 1
        sha = hashlib.sha256(f"faces-swr-{self._n}".encode()).hexdigest()
        now = pix.now_iso()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, media_type, taken_at, first_indexed_at) VALUES (?, 'image', '2026-12-19T10:00:00', ?)",
            (sha, now)).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (pid, f"P/{pid}.jpg", f"{pid}.jpg"))
        self.conn.commit()
        pf.store_detected_faces(self.conn, sha, list(found))
        return sha

    def _cluster_of(self, sha):
        return self.conn.execute("SELECT cluster_id FROM photo_faces WHERE sha256 = ? AND person_id IS NULL",
                                 (sha,)).fetchone()[0]

    @staticmethod
    def _expire_all(entries):
        for k in list(entries):
            entries[k] = (0.0, entries[k][1])

    def _names(self, resp):
        data = resp.get_json()
        return [p["name"] for p in data["people"]]

    def test_people_stale_immediately_and_background_refresh(self):
        first = self.call("get", "/api/faces/people")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(sorted(self._names(first)), ["Ann", "Bob"])
        orig = faces._faces_people_json
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow(*args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(3.0)
            return orig()

        # 새 사람(직접 DB 에 추가) → 갱신이 끝나면 목록에 보여야 합니다
        self._photo(face(STRANGER))
        now = pix.now_iso()
        new_pid = self.conn.execute(
            "INSERT INTO people (name, note, created_at, updated_at) VALUES ('새사람', '', ?, ?)",
            (now, now)).lastrowid
        self.conn.execute("UPDATE photo_faces SET person_id = ? WHERE sha256 = (SELECT sha256 FROM photo_faces "
                          "WHERE person_id IS NULL ORDER BY id DESC LIMIT 1)", (new_pid,))
        self.conn.commit()
        self._expire_all(faces._face_people_cache)
        with mock.patch.object(faces, "_faces_people_json", side_effect=slow):
            t0 = time.time()
            resp = self.call("get", "/api/faces/people")
            elapsed = time.time() - t0
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(sorted(self._names(resp)), ["Ann", "Bob"], "예전 캐시 값을 바로 돌려줘야 합니다")
            self.assertLess(elapsed, 0.5, f"stale 응답이 {elapsed:.2f}초 걸렸습니다 (기다리면 안 됨)")
            self.assertTrue(started.wait(1.0), "백그라운드 people 갱신이 시작되지 않았습니다")
            again = self.call("get", "/api/faces/people")
            self.assertEqual(sorted(self._names(again)), ["Ann", "Bob"])
            self.assertEqual(len(calls), 1)
            release.set()
            self.assertTrue(_wait_until(
                lambda: any("새사람" in v[1] for v in faces._face_people_cache.values())),
                "백그라운드 people 갱신이 캐시를 새 값으로 바꾸지 않았습니다")
        after = self.call("get", "/api/faces/people")
        self.assertEqual(sorted(self._names(after)), ["Ann", "Bob", "새사람"])
        self.assertEqual(len(calls), 1, "새 값으로 바뀐 뒤에는 다시 계산하지 않아야 합니다")

    def test_people_mutation_invalidates_cache_immediately(self):
        self.assertEqual(sorted(self._names(self.call("get", "/api/faces/people"))), ["Ann", "Bob"])
        self.assertNotEqual(faces._face_people_cache, {})
        orig = faces._faces_people_json
        with mock.patch.object(faces, "_faces_people_json", side_effect=orig) as spy:
            resp = self.call("patch", f"/api/faces/people/{self.ann_id}", json={"name": "Ann2"})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
            self.assertEqual(faces._face_people_cache, {}, "얼굴 변경 뒤에는 캐시를 바로 비워야 합니다")
            self.assertEqual(faces._face_stats_cache, {})
            names = self._names(self.call("get", "/api/faces/people"))
            self.assertEqual(sorted(names), ["Ann2", "Bob"])   # 바로 반영 (동기 계산)
            self.assertEqual(spy.call_count, 1)

    def test_status_stale_stats_and_live_scan_fields(self):
        first = self.call("get", "/api/faces/status")
        self.assertEqual(first.status_code, 200)
        d0 = first.get_json()
        self.assertEqual(d0["face_count"], 4)
        self.assertEqual(d0["people_count"], 2)
        faces._scan_update(running=True, done=7, total=10)
        orig = faces._face_stats_fresh
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow(*args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(3.0)
            return orig()

        self._photo(face(STRANGER))   # 새 얼굴 1개 → 갱신 뒤 face_count 5
        self._expire_all(faces._face_stats_cache)
        with mock.patch.object(faces, "_face_stats_fresh", side_effect=slow):
            t0 = time.time()
            resp = self.call("get", "/api/faces/status")
            elapsed = time.time() - t0
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertEqual(data["face_count"], 4, "예전 숫자를 바로 돌려줘야 합니다")
            self.assertLess(elapsed, 0.5, f"stale 응답이 {elapsed:.2f}초 걸렸습니다 (기다리면 안 됨)")
            # scan 상태는 캐시와 상관없이 요청마다 새 값
            self.assertEqual(data["scan"]["done"], 7)
            self.assertTrue(data["scan"]["running"])
            self.assertTrue(started.wait(1.0), "백그라운드 status 갱신이 시작되지 않았습니다")
            faces._scan_update(done=8)
            data2 = self.call("get", "/api/faces/status").get_json()
            self.assertEqual(data2["scan"]["done"], 8)
            self.assertEqual(len(calls), 1)
            release.set()
            self.assertTrue(_wait_until(
                lambda: any(v[1].get("face_count") == 5 for v in faces._face_stats_cache.values())))
        faces._scan_update(running=False)
        del faces._scan_state["done"]
        faces._reset_scan_state()
        data3 = self.call("get", "/api/faces/status").get_json()
        self.assertEqual(data3["face_count"], 5)
        self.assertEqual(data3["scan"]["done"], 0)
        self.assertFalse(data3["scan"]["running"])
        self.assertEqual(len(calls), 1)

    def test_photos_invalidate_caches_also_clears_faces_caches(self):
        self.call("get", "/api/faces/people")
        self.call("get", "/api/faces/status")
        self.assertNotEqual(faces._face_people_cache, {})
        self.assertNotEqual(faces._face_stats_cache, {})
        photos._invalidate_caches()
        self.assertEqual(faces._face_people_cache, {})
        self.assertEqual(faces._face_stats_cache, {})


if __name__ == "__main__":
    unittest.main()
