#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👥 POST /api/faces/rescan — 전역 클러스터링 배경 분리 회귀 테스트

예전에는 한 장 재스캔(rescan_photo)이 끝에서 미분류 얼굴 전체(수만 개)를 동기로 다시 묶어
(cluster_unassigned_faces) Pi 5 에서 몇 분이 걸려 응답이 늦어졌습니다. 지금은

1) tools/photo_faces.py rescan_photo(…, run_cluster=True)
   - 기본값 True 는 기존 그대로 동기 묶기(CLI·기존 호출 호환).
   - run_cluster=False 면 검출·저장·이력만 하고 묶기는 하지 않으며 cluster 는 None.
2) web-dashboard/faces.py api_faces_rescan()
   - rescan_photo(…, run_cluster=False) 로 바로 응답하고,
   - 완료 직후 _schedule_background_cluster() 로 묶기를 배경 스레드에 맡깁니다.
   - 응답 JSON: rescan.cluster == None · cluster_scheduled · cluster_state · cluster_note, message 안내.
   - 배경 묶기가 이미 진행 중이면 cluster_state "running", 쿨다운이면 "cooldown"(cluster_scheduled False).
   - 묶기 예약이 실패해도 재스캔 결과(200)는 그대로 돌려줍니다.
   - 비관리자 403 · 잘못된 요청 400/404/409 · 엔진 오류 502/503 · DB 잠김 503 에서는 예약하지 않습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p "test_face_rescan_async.py" -v
"""

import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (str(WEB_DASHBOARD_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import faces as faces_api  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
from test_face_rescan_and_enhance import ADMIN_ERROR, _ApiBase, axis, blend  # noqa: E402


def detect_result():
    """얼굴 3개: 이름 없는 새 얼굴 2개 + '선우'(manual, axis(0))와 자동 일치 1개."""
    return {"ok": True, "width": 40, "height": 30, "count": 3, "faces": [
        {"norm_bbox": [0.20, 0.50, 0.20, 0.20], "score": 0.85, "embedding": axis(4)},
        {"norm_bbox": [0.60, 0.10, 0.20, 0.20], "score": 0.9, "embedding": blend(0, 1, 0.05)},
        {"norm_bbox": [0.10, 0.10, 0.20, 0.20], "score": 0.8, "embedding": axis(2)},
    ]}


class FaceRescanAsyncApiTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(faces_api.reset_auto_scan_state)
        faces_api.reset_auto_scan_state()
        p = mock.patch.object(photo_ai, "load_ai_config",
                              return_value={"base_url": "http://llm.test:8770/v1", "token": None})
        p.start()
        self.addCleanup(p.stop)

    def _make_photo(self):
        person = self.add_person("선우")
        return self.add_photo(tags=("가족",), faces=[
            {"bbox": (0.5, 0.5, 0.2, 0.2), "embedding": axis(0), "person_id": person, "source": "manual"},
        ])

    def _join_worker(self, timeout=5):
        worker = faces_api._cluster_state.get("thread")
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)

    def test_rescan_responds_immediately_while_background_cluster_is_blocked(self):
        """응답은 묶기를 기다리지 않습니다 — 배경 스레드가 cluster_unassigned_faces 에서 멈춰 있어도 바로 200."""
        p = self._make_photo()
        self.make_admin(True)
        entered = threading.Event()
        release = threading.Event()

        def slow_cluster(conn, threshold=None):
            entered.set()
            release.wait(5)
            return {"clustered": 2, "cluster_count": 1, "singleton_count": 0}

        try:
            # 패치는 배경 스레드가 cluster_unassigned_faces 에 들어간 것을 확인하고 끝낼 때까지 유지합니다
            with mock.patch.object(pf, "detect_faces_remote", return_value=detect_result()), \
                    mock.patch.object(pf, "cluster_unassigned_faces", side_effect=slow_cluster) as cluster, \
                    mock.patch.object(faces_api, "_schedule_background_cluster",
                                      wraps=faces_api._schedule_background_cluster) as sched:
                t0 = time.time()
                resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
                elapsed = time.time() - t0
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
                data = resp.get_json()
                # 동기 묶기를 기다리지 않고 응답이 먼저 왔습니다
                self.assertLess(elapsed, 1.0)
                self.assertEqual(data["rescan"]["faces"], 3)
                self.assertEqual(data["rescan"]["matched"], 1)
                self.assertIsNone(data["rescan"]["cluster"])     # 동기 묶기 결과 없음
                self.assertTrue(data["cluster_scheduled"])
                self.assertEqual(data["cluster_state"], "started")
                self.assertIn("배경", data["message"])
                self.assertIn("이름 없는 얼굴 그룹 묶기는 배경에서 진행 중", data["message"])
                # _schedule_background_cluster 에 새로 저장된 이름 없는 얼굴 수(3 - 자동 일치 1 = 2)를 넘김
                self.assertEqual(sched.call_count, 1)
                self.assertEqual(sched.call_args.args[0], 2)
                # 배경 스레드가 실제로 묶기를 시작했고, 그 사이 응답은 이미 끝났습니다
                self.assertTrue(entered.wait(5))
                self.assertEqual(cluster.call_count, 1)
                self.assertTrue(faces_api._cluster_state["running"])
                release.set()
                self._join_worker()
                self.assertEqual(cluster.call_count, 1)
        finally:
            release.set()
            self.addCleanup(self._join_worker)
            self._join_worker()
        self.assertFalse(faces_api._cluster_state["running"])

    def test_rescan_background_thread_clusters_faces_end_to_end(self):
        """배경 스레드가 끝나면 이름 없는 얼굴에 cluster_id 가 붙습니다 (실제 군집 함수)."""
        p = self._make_photo()
        self.make_admin(True)
        with mock.patch.object(pf, "detect_faces_remote", return_value=detect_result()):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self._join_worker()
        conn = pix.connect(self.db_path)
        try:
            rows = conn.execute("SELECT person_id, cluster_id, source FROM photo_faces "
                                "WHERE sha256 = ? AND COALESCE(ignored, 0) = 0", (p["sha256"],)).fetchall()
        finally:
            conn.close()
        unlabeled = [r for r in rows if r["person_id"] is None]
        self.assertEqual(len(unlabeled), 2)
        self.assertTrue(all(r["cluster_id"] is not None for r in unlabeled))

    def test_rescan_skips_scheduling_during_cooldown(self):
        """방금 전역 묶기가 끝났으면(쿨다운) 응답은 그대로 주고 배경 묶기는 시작하지 않습니다."""
        p = self._make_photo()
        self.make_admin(True)
        with faces_api._cluster_lock:
            faces_api._cluster_state["last_at"] = time.time()
        with mock.patch.object(pf, "detect_faces_remote", return_value=detect_result()), \
                mock.patch.object(pf, "cluster_unassigned_faces") as cluster:
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertFalse(data["cluster_scheduled"])
        self.assertEqual(data["cluster_state"], "cooldown")
        self.assertIn("나중에 한꺼번에", data["cluster_note"])
        self.assertNotIn("배경에서 진행 중", data["message"])
        self.assertIsNone(faces_api._cluster_state.get("thread"))
        self.assertFalse(faces_api._cluster_state["running"])
        self.assertEqual(cluster.call_count, 0)

    def test_rescan_reports_running_when_background_cluster_already_in_progress(self):
        p = self._make_photo()
        self.make_admin(True)
        with faces_api._cluster_lock:
            faces_api._cluster_state["running"] = True
        with mock.patch.object(pf, "detect_faces_remote", return_value=detect_result()), \
                mock.patch.object(pf, "cluster_unassigned_faces") as cluster:
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["cluster_scheduled"])
        self.assertEqual(data["cluster_state"], "running")
        self.assertIn("이미 배경에서 진행 중", data["message"])
        self.assertEqual(cluster.call_count, 0)

    def test_rescan_still_succeeds_when_scheduling_raises(self):
        p = self._make_photo()
        self.make_admin(True)
        with mock.patch.object(pf, "detect_faces_remote", return_value=detect_result()), \
                mock.patch.object(faces_api, "_schedule_background_cluster",
                                  side_effect=RuntimeError("thread boom")):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertFalse(data["cluster_scheduled"])
        self.assertEqual(data["cluster_state"], "off")
        self.assertEqual(data["cluster_note"], "")
        self.assertIn("인물 다시 분석 완료", data["message"])
        self.assertEqual(len(data["faces"]), 4)   # manual 1 + auto 3

    def test_rescan_without_new_unassigned_faces_does_not_cluster(self):
        """검출된 얼굴이 모두 이름과 자동 일치하면 무거운 재묶기를 시작하지 않습니다."""
        person = self.add_person("선우")
        p = self.add_photo(faces=[
            {"bbox": (0.5, 0.5, 0.2, 0.2), "embedding": axis(0), "person_id": person, "source": "manual"},
        ])
        self.make_admin(True)
        all_matched = {"faces": [{"norm_bbox": [0.60, 0.10, 0.20, 0.20], "score": 0.9,
                                  "embedding": blend(0, 1, 0.05)}]}
        with mock.patch.object(pf, "detect_faces_remote", return_value=all_matched), \
                mock.patch.object(pf, "cluster_unassigned_faces") as cluster:
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
            self._join_worker()
        self.assertEqual(resp.get_json()["rescan"]["matched"], 1)
        self.assertEqual(cluster.call_count, 0)

    def test_non_admin_403_does_not_schedule(self):
        p = self._make_photo()
        self.make_admin(False)
        with mock.patch.object(faces_api, "_schedule_background_cluster") as sched:
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(resp.get_json()["error"], ADMIN_ERROR)
        self.assertEqual(sched.call_count, 0)
        self.assertIsNone(faces_api._cluster_state.get("thread"))

    def test_validation_and_engine_errors_do_not_schedule(self):
        p = self._make_photo()
        video = self.add_photo(rel="2026/12/VID.MP4", media_type="video", on_disk=False)
        gone = self.add_photo(rel="2026/12/GONE.JPG", on_disk=False)
        self.make_admin(True)
        with mock.patch.object(faces_api, "_schedule_background_cluster") as sched:
            self.assertEqual(self.call("post", "/api/faces/rescan", json={}).status_code, 400)
            self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": "abc"}).status_code, 400)
            self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": True}).status_code, 400)
            self.assertEqual(self.call("post", "/api/faces/rescan",
                                       json={"photo_id": 999999}).status_code, 404)
            self.assertEqual(self.call("post", "/api/faces/rescan",
                                       json={"photo_id": video["id"]}).status_code, 400)
            self.assertEqual(self.call("post", "/api/faces/rescan",
                                       json={"photo_id": gone["id"]}).status_code, 409)
            with mock.patch.object(pf, "detect_faces_remote",
                                   side_effect=pf.FaceRemoteError("LLM 연결 실패", fatal=True)):
                resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.get_json()["code"], "engine_unreachable")
            with mock.patch.object(pf, "detect_faces_remote",
                                   side_effect=pf.FaceRemoteError("ReadTimeout", fatal=True)):
                resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.get_json()["code"], "engine_timeout")
            with mock.patch.object(pf, "detect_faces_remote",
                                   side_effect=pf.FaceRemoteError("검출 요청 오류 400", fatal=False)):
                resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(resp.get_json()["code"], "face_detect_failed")
        self.assertEqual(sched.call_count, 0)
        self.assertIsNone(faces_api._cluster_state.get("thread"))

    def test_locked_db_503_does_not_schedule(self):
        p = self._make_photo()
        self.make_admin(True)
        with mock.patch.object(faces_api, "_schedule_background_cluster") as sched, \
                mock.patch.object(pf, "rescan_photo", side_effect=sqlite3.OperationalError("database is locked")):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["code"], "db_busy")
        self.assertEqual(sched.call_count, 0)
        self.assertIsNone(faces_api._cluster_state.get("thread"))


class RescanPhotoRunClusterParamTest(_ApiBase):
    """tools/photo_faces.py rescan_photo(run_cluster=…) 회귀 — 기본값 True 는 예전처럼 동기 묶기."""

    def setUp(self):
        super().setUp()
        self.pcfg = {"media": [{"name": "SSD", "path": str(self.ssd_dir)}]}
        self.ai_cfg = {"base_url": "http://llm.test:8770/v1", "token": None}

    def _rescan(self, photo, **kw):
        conn = pix.connect(self.db_path)
        try:
            return pf.rescan_photo(conn, self.pcfg, self.ai_cfg, photo["id"],
                                   detect_fn=lambda jpeg, base_url, timeout=60, token=None: detect_result(),
                                   log=lambda *a, **k: None, **kw)
        finally:
            conn.close()

    def test_default_run_cluster_true_clusters_synchronously(self):
        p = self.add_photo()
        fake = {"clustered": 2, "cluster_count": 1, "singleton_count": 0}
        with mock.patch.object(pf, "cluster_unassigned_faces", return_value=fake) as cluster, \
                mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json"):
            res = self._rescan(p)
        self.assertEqual(res["faces"], 3)
        self.assertEqual(res["cluster"], fake)
        self.assertEqual(cluster.call_count, 1)

    def test_run_cluster_false_skips_cluster_and_returns_none(self):
        p = self.add_photo()
        with mock.patch.object(pf, "cluster_unassigned_faces") as cluster, \
                mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json"):
            res = self._rescan(p, run_cluster=False)
        self.assertEqual(res["faces"], 3)
        self.assertIsNone(res["cluster"])
        self.assertEqual(cluster.call_count, 0)
        # 얼굴 저장과 이력(face_scanned)은 그대로 남습니다
        conn = pix.connect(self.db_path)
        try:
            n = conn.execute("SELECT COUNT(*) FROM photo_history WHERE sha256 = ? AND event_type = 'face_scanned'",
                             (p["sha256"],)).fetchone()[0]
            faces = conn.execute("SELECT COUNT(*) FROM photo_faces WHERE sha256 = ?",
                                 (p["sha256"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)
        self.assertEqual(faces, 3)


if __name__ == "__main__":
    unittest.main()
