#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사무실 대기 작업 자동 출근 워처(Face·Scribe·Pixel) 테스트

- 미스캔 인물 사진이 있으면 Face 가, 미변환 동영상이 있으면 Scribe 가, 미분석 사진이 있으면 Pixel 이 자동으로 출근합니다.
- 한 번 점검(틱)에 최대 한 명만 새로 깨웁니다 (GPU 부담 최소화). 순서는 Face → Scribe → Pixel.
- 이미 스캔·인식·분석 중이거나 쿨다운·환경변수 옵트아웃·PC 잠듦·대기 0건이면 조용히 건너뜁니다.
- 워처 스레드는 TESTING / unittest / DASHBOARD_OFFICE_AUTO_DISPATCH=0 이면 띄우지 않습니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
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
import _login_helper  # noqa: E402,F401  실제 일시 정지 기록과 분리
import faces as faces_api  # noqa: E402
import office  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402

ENGINE_OK = {"reachable": True, "available": True, "loaded": True, "model": "buffalo_l",
             "providers": ["CUDAExecutionProvider", "CPUExecutionProvider"]}
WOL_CFG = {"enabled": True, "mac": "AA:BB:CC:DD:EE:FF", "broadcast": "10.0.0.255", "port": 9,
           "wait_seconds": 45}
STT_CFG = {"base_url": "http://127.0.0.1:8770/v1", "token": "t" * 32, "skip_sensitive": False,
           "stt_model": "whisper-large-v3-turbo", "stt_language": "ko"}
AI_CFG = {"base_url": "http://127.0.0.1:8770/v1", "token": "t" * 32, "skip_sensitive": True,
          "use_hints": True, "max_tags": 12, "max_side": 1024, "gemini_max_side": 1536,
          "timeout": 180, "concurrency": None}


class AutoDispatchTestBase(unittest.TestCase):
    def setUp(self):
        office._handoffs.clear()
        office._handoff_seq = 0
        office._cache["data"] = None
        office._cache["at"] = 0.0
        office._seen_busy.clear()
        office._called.clear()
        office.reset_auto_dispatch_state()
        self.addCleanup(office.reset_auto_dispatch_state)
        self._reset_faces()
        self.addCleanup(self._reset_faces)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (office.AUTO_DISPATCH_ENV, office.AUTO_DISPATCH_INTERVAL_ENV, office.AUTO_DISPATCH_DELAY_ENV,
                     office.SCRIBE_AUTO_START_ENV, office.SCRIBE_AUTO_COOLDOWN_ENV,
                     office.PIXEL_AUTO_START_ENV, office.PIXEL_AUTO_COOLDOWN_ENV,
                     faces_api.AUTO_SCAN_ENV, faces_api.AUTO_SCAN_COOLDOWN_ENV, faces_api.AUTO_SCAN_CONTINUOUS_ENV,
                     office.FACE_AUTO_WAKE_ENV, office.FACE_WAKE_COOLDOWN_ENV):
            os.environ.pop(name, None)

        self.stt_locked = False
        self.ai_locked = False

        def fresh_db():
            c = pix.connect(self.db_path)
            return c, {"media": [], "db_path": self.db_path}

        def fake_is_locked(path, fallback):
            if path == photo_stt.STT_LOCK:
                return bool(self.stt_locked)
            if path == photo_ai.AI_LOCK:
                return bool(self.ai_locked)
            return False

        patches = [
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_is_locked", side_effect=fake_is_locked),
            mock.patch.object(office, "_running_under_test_runner", return_value=False),
            mock.patch.object(office, "_medium_connected", return_value=True),
            mock.patch.object(faces_api, "_running_under_test_runner", return_value=False),
            mock.patch.object(photo_stt, "load_stt_config", return_value=dict(STT_CFG)),
            mock.patch.object(photo_ai, "load_ai_config", return_value=dict(AI_CFG)),
            mock.patch.object(photo_ai, "llm_host_reachable", return_value=True),
            mock.patch.object(photo_stt, "start_background", return_value="process"),
            mock.patch.object(pf, "remote_engine_status", return_value=dict(ENGINE_OK)),
            mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "photo_faces_scanned.json"),
            mock.patch.object(office.wol, "load_wol_config", return_value=dict(WOL_CFG)),
            mock.patch.object(office.wol, "COOLDOWN_PATH", Path(self.tmp.name) / "wol_cooldown.json"),
            mock.patch.object(office.wol, "wake_now", return_value={"mac": WOL_CFG["mac"]}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _reset_faces(self):
        thread = faces_api._scan_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.clear()
            faces_api._scan_state.update(faces_api._default_scan_state())
            faces_api._scan_thread = None
        faces_api.reset_auto_scan_state()

    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = faces_api.get_face_scan_state()
            if not st.get("running"):
                return st
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {faces_api.get_face_scan_state()}")

    def add_photo(self, sha, media_type="image", person=False, subtitle=None, error=None,
                  sensitive=False, hidden=False, missing=0, duration=10, analyzed=True):
        conn = pix.connect(self.db_path)
        try:
            photo_id = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, duration, error, first_indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sha, 10, "JPEG" if media_type == "image" else "MP4", media_type, duration, error,
                 pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (photo_id, f"dir/{sha[:8]}.bin", f"{sha[:8]}.bin", missing))
            if analyzed:
                # Pixel(이미지 분석) 대기로 세지 않도록 기본은 분석 완료 사진으로 둡니다
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, analyzed_at) VALUES (?, 'vision', '분석됨', ?)",
                             (sha, pix.now_iso()))
            if person:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')", (sha, "인물"))
            if subtitle is not None:
                conn.execute("UPDATE photos SET subtitle = ?, subtitle_at = ? WHERE id = ?",
                             (subtitle, pix.now_iso(), photo_id))
            if sensitive or hidden:
                conn.execute("INSERT INTO photo_flags (sha256, sensitive, hidden) VALUES (?, ?, ?)",
                             (sha, 1 if sensitive else 0, 1 if hidden else 0))
            conn.commit()
            return photo_id
        finally:
            conn.close()

    def fast_execute(self, seen=None):
        def fake_execute(limit, only_people, redo, progress, log):
            if seen is not None:
                seen.update(limit=limit, only_people=only_people, redo=redo)
            progress({"done": 1, "total": 1, "faces": 2, "matched": 0, "failed": 0, "stopped": False})
            return {"scanned": 1, "faces": 2, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}
        return fake_execute


class AutoDispatchTickTest(AutoDispatchTestBase):
    def test_face_triggers_when_unscanned_person_photos_exist_and_scribe_has_no_work(self):
        person_id = self.add_photo("a" * 64, person=True)
        self.add_photo("b" * 64)   # 사람이 아닌 사진은 스캔 대기로 세지 않습니다
        seen = {}
        with mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute(seen)), \
             mock.patch.object(photo_stt, "start_background") as stt_start, \
             mock.patch.object(faces_api, "auto_trigger_face_scan",
                               wraps=faces_api.auto_trigger_face_scan) as trigger:
            res = office.run_auto_dispatch_tick()
            self.assertEqual(res["dispatched"], "face")
            self.assertTrue(res["face"]["started"], res)
            self.assertEqual(res["face"]["reason"], "started")
            self.assertTrue(res["face"]["checked"])
            self.assertEqual(res["face"]["count"], 1)
            # 한 틱에 한 명만: Scribe 는 점검하지 않습니다
            self.assertFalse(res["scribe"]["started"])
            self.assertFalse(res["scribe"]["checked"])
            self.assertEqual(res["scribe"]["reason"], "face_dispatched")
            trigger.assert_called_once()
            kwargs = trigger.call_args.kwargs
            self.assertEqual(kwargs["limit"], 200)
            self.assertTrue(kwargs["only_people"])
            self.assertEqual(kwargs["reason"], "backlog")
            self.assertEqual(kwargs["photo_ids"], [person_id])
            stt_start.assert_not_called()
            self.wait_scan_finished()
        self.assertEqual(seen, {"limit": 200, "only_people": True, "redo": False})

    def test_finished_auto_scan_chains_next_batch_without_cooldown(self):
        self.add_photo("a" * 64, person=True)
        office._tick_now_event.clear()
        self.addCleanup(office._tick_now_event.clear)
        with mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()):
            res = office.run_auto_dispatch_tick()
            self.assertEqual(res["dispatched"], "face")
            self.wait_scan_finished()
        deadline = time.time() + 2
        while time.time() < deadline and not office._tick_now_event.is_set():
            time.sleep(0.02)
        self.assertTrue(office._tick_now_event.is_set(), "끝나면 워처를 바로 깨워야 합니다")
        self.assertEqual(faces_api.auto_scan_status()["cooldown_remaining"], 0)
        with mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()):
            again = office.run_auto_dispatch_tick()
            self.assertEqual(again["dispatched"], "face")                 # 쉬지 않고 다음 묶음
            self.wait_scan_finished()

    def test_continuous_scan_clusters_in_background_and_throttles(self):
        for i in range(3):
            self.add_photo(f"{i}" * 64, person=True)

        def full_batch(limit, only_people, redo, progress, log):
            return {"scanned": limit, "faces": 2, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}

        with mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value={"cluster_count": 1}) as cl, \
             mock.patch.object(faces_api, "_execute_scan", side_effect=full_batch):
            office.run_auto_dispatch_tick()
            st = self.wait_scan_finished()
            self.assertIn("배경", st["last_message"])           # 스캔은 묶기를 기다리지 않고 끝남
            faces_api._cluster_state["thread"].join(timeout=3)
            self.assertEqual(cl.call_count, 1)                   # 처음엔 바로 한 번

            office.run_auto_dispatch_tick()                      # 10분 안의 다음 묶음은 묶기 건너뜀
            st = self.wait_scan_finished()
            self.assertIn("나중에", st["last_message"])
            self.assertEqual(cl.call_count, 1)

        # 대기분을 다 끝낸 묶음(50장을 못 채움)은 간격과 상관없이 바로 묶기
        with mock.patch.object(faces_api, "_auto_cluster_after_scan", return_value={"cluster_count": 1}) as cl, \
             mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()):
            res = office.run_auto_dispatch_tick()
            self.assertTrue(res["face"]["started"], res)          # 묶음이 끝나자마자 쿨다운 없이 다음 묶음
            self.wait_scan_finished()
            faces_api._cluster_state["thread"].join(timeout=3)
            self.assertEqual(cl.call_count, 1)

    def test_manual_or_failed_scan_does_not_chain_and_opt_out_keeps_cooldown(self):
        self.add_photo("a" * 64, person=True)
        office._tick_now_event.clear()
        self.addCleanup(office._tick_now_event.clear)

        def all_failed(limit, only_people, redo, progress, log):
            return {"scanned": 1, "faces": 0, "matched": 0, "failed": 1, "no_source": 0, "stopped": False}

        with mock.patch.object(faces_api, "_execute_scan", side_effect=all_failed):
            office.run_auto_dispatch_tick()
            self.wait_scan_finished()
        self.assertFalse(office._tick_now_event.is_set())
        self.assertGreater(faces_api.auto_scan_status()["cooldown_remaining"], 0)

        faces_api.reset_auto_scan_state()
        with mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_CONTINUOUS_ENV: "0"}), \
             mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()):
            office.run_auto_dispatch_tick()
            self.wait_scan_finished()
        self.assertFalse(office._tick_now_event.is_set())
        self.assertGreater(faces_api.auto_scan_status()["cooldown_remaining"], 0)

    def test_face_cooldown_blocks_repeat_dispatch(self):
        self.add_photo("a" * 64, person=True)
        faces_api._record_auto_attempt("started", "x", started=True)
        # Face 자동 출근 쿨다운(기본 300초) 안에는 다시 깨우지 않습니다
        with mock.patch.object(pf, "remote_engine_status") as engine, \
             mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger_again:
            again = office.run_auto_dispatch_tick()
        self.assertIsNone(again["dispatched"])
        self.assertFalse(again["face"]["started"])
        self.assertEqual(again["face"]["reason"], "cooldown")
        engine.assert_not_called()
        trigger_again.assert_not_called()

    def test_scribe_triggers_when_untranscribed_videos_exist_and_face_has_no_work(self):
        self.add_photo("c" * 64, media_type="video", duration=5)
        with mock.patch.object(photo_stt, "start_background", return_value="process") as stt_start, \
             mock.patch.object(photo_ai, "llm_host_reachable", return_value=True) as reach:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["dispatched"], "scribe")
        self.assertFalse(res["face"]["started"])
        self.assertEqual(res["face"]["reason"], "no_work")
        self.assertTrue(res["scribe"]["started"])
        self.assertEqual(res["scribe"]["reason"], "started")
        self.assertTrue(res["scribe"]["checked"])
        self.assertEqual(res["scribe"]["count"], 1)
        self.assertEqual(res["pixel"]["reason"], "scribe_dispatched")   # 한 틱에 한 명만
        self.assertFalse(res["pixel"]["checked"])
        stt_start.assert_called_once()
        reach.assert_called_once()
        self.assertEqual(reach.call_args.args[0], STT_CFG["base_url"])

        # Scribe 쿨다운(기본 300초) 안에는 다시 시작하지 않습니다
        with mock.patch.object(photo_stt, "start_background") as stt_start2, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach2:
            again = office.run_auto_dispatch_tick()
        self.assertIsNone(again["dispatched"])
        self.assertEqual(again["scribe"]["reason"], "cooldown")
        self.assertGreater(again["scribe"]["retry_after"], 0)
        stt_start2.assert_not_called()
        reach2.assert_not_called()

    def test_face_respects_running_scan_and_cooldown(self):
        self.add_photo("a" * 64, person=True)
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.update(running=True, started_at=pix.now_iso())
        with mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger, \
             mock.patch.object(photo_stt, "start_background") as stt_start:
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertFalse(res["face"]["started"])
        self.assertEqual(res["face"]["reason"], "already_running")
        self.assertIsNone(res["face"]["count"])   # 이미 돌고 있으면 DB 도 세지 않습니다
        trigger.assert_not_called()
        stt_start.assert_not_called()

        self._reset_faces()
        faces_api._auto_scan_state["last_attempt_at"] = time.time()
        with mock.patch.object(pf, "remote_engine_status") as engine, \
             mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger2:
            res2 = office.run_auto_dispatch_tick()
        self.assertEqual(res2["face"]["reason"], "cooldown")
        self.assertFalse(res2["face"]["started"])
        self.assertIsNone(res2["face"]["count"])
        engine.assert_not_called()
        trigger2.assert_not_called()

    def test_scribe_respects_lock_and_cooldown_and_cooldown_can_be_tuned(self):
        self.add_photo("c" * 64, media_type="video")
        self.stt_locked = True
        with mock.patch.object(photo_stt, "start_background") as stt_start, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["scribe"]["reason"], "already_running")
        self.assertIsNone(res["scribe"]["count"])
        stt_start.assert_not_called()
        reach.assert_not_called()

        self.stt_locked = False
        office._auto_dispatch_state["last_scribe_started_at"] = time.time()
        with mock.patch.object(photo_stt, "start_background") as stt_start2, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach2:
            res2 = office.run_auto_dispatch_tick()
        self.assertEqual(res2["scribe"]["reason"], "cooldown")
        self.assertGreater(res2["scribe"]["retry_after"], 0)
        self.assertIsNone(res2["scribe"]["count"])
        stt_start2.assert_not_called()
        reach2.assert_not_called()

        # DASHBOARD_SCRIBE_AUTO_COOLDOWN=0 이면 쿨다운 없이 바로 시작합니다
        with mock.patch.dict(os.environ, {office.SCRIBE_AUTO_COOLDOWN_ENV: "0"}), \
             mock.patch.object(photo_stt, "start_background", return_value="systemd") as stt_start3:
            res3 = office.run_auto_dispatch_tick()
        self.assertTrue(res3["scribe"]["started"], res3)
        self.assertEqual(res3["scribe"]["reason"], "started")
        self.assertEqual(res3["scribe"]["via"], "systemd")
        stt_start3.assert_called_once()

    def test_skips_cleanly_when_no_todo(self):
        self.add_photo("b" * 64)   # 사람 아닌 사진 한 장뿐 — Face·Scribe 모두 할 일 없음
        with mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger, \
             mock.patch.object(photo_stt, "start_background") as stt_start, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach:
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertEqual(res["face"]["reason"], "no_work")
        self.assertTrue(res["face"]["checked"])
        self.assertEqual(res["face"]["count"], 0)
        self.assertEqual(res["scribe"]["reason"], "no_work")
        self.assertTrue(res["scribe"]["checked"])
        self.assertEqual(res["scribe"]["count"], 0)
        self.assertEqual(res["pixel"]["reason"], "no_work")
        self.assertTrue(res["pixel"]["checked"])
        self.assertEqual(res["pixel"]["count"], 0)
        trigger.assert_not_called()
        stt_start.assert_not_called()
        reach.assert_not_called()   # 대기 0건이면 PC 연결도 확인하지 않습니다

    def test_skips_when_pc_unreachable(self):
        self.add_photo("c" * 64, media_type="video")
        with mock.patch.object(photo_ai, "llm_host_reachable", return_value=False) as reach, \
             mock.patch.object(photo_stt, "start_background") as stt_start:
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertEqual(res["scribe"]["reason"], "pc_unreachable")
        self.assertEqual(res["scribe"]["count"], 1)
        reach.assert_called_once()
        stt_start.assert_not_called()

    def test_face_wakes_pc_when_engine_unreachable_with_backlog(self):
        self.add_photo("d" * 64, person=True)
        unreachable = {"reachable": False, "available": False, "loaded": False, "error": "연결하지 못했습니다"}
        with mock.patch.object(pf, "remote_engine_status", return_value=unreachable), \
             mock.patch.object(office.wol, "wake_now") as wake:
            res = office.run_auto_dispatch_tick()
            self.assertEqual(res["face"]["reason"], "engine_unreachable")
            self.assertEqual(res["face"]["wake"], {"sent": True, "reason": "sent"})
            wake.assert_called_once()

            # 30분 안에는 다시 보내지 않음 (얼굴 스캔 쿨다운도 풀어 둔 상태로 확인)
            faces_api.reset_auto_scan_state()
            res = office.run_auto_dispatch_tick()
            self.assertEqual(res["face"]["wake"]["reason"], "cooldown")
            wake.assert_called_once()

    def test_face_wake_skipped_when_disabled_or_unconfigured_or_no_backlog(self):
        unreachable = {"reachable": False, "available": False, "loaded": False, "error": "x"}
        with mock.patch.object(pf, "remote_engine_status", return_value=unreachable), \
             mock.patch.object(office.wol, "wake_now") as wake:
            res = office.run_auto_dispatch_tick()                     # 대기 사진 없음 → 깨우지 않음
            self.assertEqual(res["face"]["reason"], "no_work")
            self.assertNotIn("wake", res["face"])

            self.add_photo("e" * 64, person=True)
            with mock.patch.dict(os.environ, {office.FACE_AUTO_WAKE_ENV: "0"}):
                res = office.run_auto_dispatch_tick()
            self.assertEqual(res["face"]["wake"]["reason"], "disabled")

            faces_api.reset_auto_scan_state()
            with mock.patch.object(office.wol, "load_wol_config", return_value=dict(WOL_CFG, mac="")):
                res = office.run_auto_dispatch_tick()
            self.assertEqual(res["face"]["wake"]["reason"], "not_configured")
            wake.assert_not_called()

    def test_opt_out_envs_disable_dispatch(self):
        self.add_photo("a" * 64, person=True)
        self.add_photo("c" * 64, media_type="video")
        self.add_photo("b" * 64, analyzed=False)
        with mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_ENV: "0", office.SCRIBE_AUTO_START_ENV: "0",
                                          office.PIXEL_AUTO_START_ENV: "0"}), \
             mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger, \
             mock.patch.object(photo_stt, "start_background") as stt_start, \
             mock.patch.object(photo_ai, "start_background") as ai_start, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach:
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertEqual(res["face"]["reason"], "disabled")
        self.assertEqual(res["scribe"]["reason"], "disabled")
        self.assertEqual(res["pixel"]["reason"], "disabled")
        self.assertFalse(res["face"]["checked"])
        self.assertFalse(res["scribe"]["checked"])
        self.assertFalse(res["pixel"]["checked"])
        trigger.assert_not_called()
        stt_start.assert_not_called()
        ai_start.assert_not_called()
        reach.assert_not_called()

    def test_skips_when_scribe_config_missing_or_broken(self):
        self.add_photo("c" * 64, media_type="video")
        with mock.patch.object(photo_stt, "load_stt_config", return_value={"base_url": ""}), \
             mock.patch.object(photo_stt, "start_background") as stt_start:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["scribe"]["reason"], "not_configured")
        self.assertFalse(res["scribe"]["checked"])
        stt_start.assert_not_called()
        with mock.patch.object(photo_stt, "load_stt_config", side_effect=OSError("config broken")), \
             mock.patch.object(photo_stt, "start_background") as stt_start2:
            res2 = office.run_auto_dispatch_tick()
        self.assertEqual(res2["scribe"]["reason"], "config_error")
        self.assertIn("OSError", res2["scribe"]["message"])
        stt_start2.assert_not_called()

    def test_zero_face_record_prevents_repeat_face_dispatch(self):
        sha = "a" * 64
        self.add_photo(sha, person=True)
        Path(pf.FACE_SCAN_STATE).write_text(json.dumps({"zero_face": {sha: pix.now_iso()}}), encoding="utf-8")
        with mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger:
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertFalse(res["face"]["started"])
        self.assertEqual(res["face"]["reason"], "no_work")
        self.assertEqual(res["face"]["count"], 0)
        trigger.assert_not_called()

    def test_sensitive_person_photo_not_counted_but_hidden_is(self):
        self.add_photo("d" * 64, person=True, sensitive=True)
        with mock.patch.object(faces_api, "auto_trigger_face_scan") as trigger:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["face"]["reason"], "no_work")
        self.assertEqual(res["face"]["count"], 0)
        trigger.assert_not_called()
        # 숨김 사진은 얼굴 스캔·라벨링 대상에 포함되므로 Face 가 할 일로 셉니다
        office.reset_auto_dispatch_state()
        self.add_photo("e" * 64, person=True, hidden=True)
        started = {"started": True, "reason": "started", "message": "ok"}
        with mock.patch.object(faces_api, "auto_trigger_face_scan", return_value=started) as trigger2:
            res2 = office.run_auto_dispatch_tick()
        self.assertTrue(res2["face"]["started"])
        self.assertEqual(res2["face"]["reason"], "started")
        self.assertEqual(res2["face"]["count"], 1)
        trigger2.assert_called_once()

    def test_at_most_one_new_dispatch_per_tick(self):
        self.add_photo("a" * 64, person=True)
        self.add_photo("c" * 64, media_type="video")
        with mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()), \
             mock.patch.object(photo_stt, "start_background") as stt_start:
            res = office.run_auto_dispatch_tick()
            self.assertEqual(res["dispatched"], "face")
            self.assertTrue(res["face"]["started"])
            self.assertEqual(res["scribe"]["reason"], "face_dispatched")
            stt_start.assert_not_called()
            self.wait_scan_finished()

        # Face 엔진을 쓸 수 없으면 그 틱에서는 Scribe 를 대신 깨웁니다
        self._reset_faces()
        office.reset_auto_dispatch_state()
        engine_down = {"reachable": True, "available": False, "loaded": False, "error": "insightface 없음"}
        with mock.patch.object(pf, "remote_engine_status", return_value=engine_down), \
             mock.patch.object(photo_stt, "start_background", return_value="process") as stt_start2:
            res2 = office.run_auto_dispatch_tick()
        self.assertFalse(res2["face"]["started"])
        self.assertEqual(res2["face"]["reason"], "engine_unavailable")
        self.assertEqual(res2["dispatched"], "scribe")
        self.assertTrue(res2["scribe"]["started"])
        stt_start2.assert_called_once()

    def test_pixel_triggers_when_unanalyzed_photos_exist(self):
        self.add_photo("b" * 64, analyzed=False)
        with mock.patch.object(photo_ai, "start_background", return_value="systemd") as ai_start, \
             mock.patch.object(photo_ai, "llm_host_reachable", return_value=True) as reach:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["dispatched"], "pixel")
        self.assertEqual(res["face"]["reason"], "no_work")
        self.assertEqual(res["scribe"]["reason"], "no_work")
        self.assertTrue(res["pixel"]["checked"])
        self.assertTrue(res["pixel"]["started"])
        self.assertEqual(res["pixel"]["reason"], "started")
        self.assertEqual(res["pixel"]["count"], 1)
        self.assertEqual(res["pixel"]["via"], "systemd")
        ai_start.assert_called_once()
        reach.assert_called_once()
        self.assertEqual(reach.call_args.args[0], AI_CFG["base_url"])

        # Pixel 쿨다운(기본 60초) 안에는 다시 시작하지 않습니다
        with mock.patch.object(photo_ai, "start_background") as ai_start2, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach2:
            again = office.run_auto_dispatch_tick()
        self.assertIsNone(again["dispatched"])
        self.assertEqual(again["pixel"]["reason"], "cooldown")
        self.assertGreater(again["pixel"]["retry_after"], 0)
        ai_start2.assert_not_called()
        reach2.assert_not_called()

    def test_pixel_respects_lock_medium_unreachable_and_config(self):
        self.add_photo("b" * 64, analyzed=False)
        # 이미 분석 중이면 세지도 시작하지도 않습니다
        self.ai_locked = True
        with mock.patch.object(photo_ai, "start_background") as ai_start:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["pixel"]["reason"], "already_running")
        self.assertIsNone(res["pixel"]["count"])
        ai_start.assert_not_called()
        self.ai_locked = False

        # Data 디스크가 연결되지 않았으면 쉬는 중 (시작하지 않음)
        with mock.patch.object(office, "_medium_connected", return_value=False), \
             mock.patch.object(photo_ai, "start_background") as ai_start2:
            res2 = office.run_auto_dispatch_tick()
        self.assertEqual(res2["pixel"]["reason"], "no_medium")
        ai_start2.assert_not_called()

        # PC 가 잠들어 있으면 건너뜁니다
        with mock.patch.object(photo_ai, "llm_host_reachable", return_value=False), \
             mock.patch.object(photo_ai, "start_background") as ai_start3:
            res3 = office.run_auto_dispatch_tick()
        self.assertEqual(res3["pixel"]["reason"], "pc_unreachable")
        self.assertEqual(res3["pixel"]["count"], 1)
        ai_start3.assert_not_called()

        # base_url 설정이 없으면 not_configured, 설정이 깨졌으면 config_error
        with mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": ""}), \
             mock.patch.object(photo_ai, "start_background") as ai_start4:
            res4 = office.run_auto_dispatch_tick()
        self.assertEqual(res4["pixel"]["reason"], "not_configured")
        self.assertFalse(res4["pixel"]["checked"])
        ai_start4.assert_not_called()
        with mock.patch.object(photo_ai, "load_ai_config", side_effect=OSError("config broken")), \
             mock.patch.object(photo_ai, "start_background") as ai_start5:
            res5 = office.run_auto_dispatch_tick()
        self.assertEqual(res5["pixel"]["reason"], "config_error")
        self.assertIn("OSError", res5["pixel"]["message"])
        ai_start5.assert_not_called()

    def test_pixel_cooldown_can_be_tuned_and_counts_todo(self):
        self.add_photo("b" * 64, analyzed=False)
        self.add_photo("c" * 64, media_type="video", analyzed=False, subtitle="자막 완료")   # Scribe 대기는 아님
        self.add_photo("d" * 64, analyzed=False, sensitive=True)   # 민감 사진은 skip_sensitive 로 제외
        office._auto_dispatch_state["last_pixel_started_at"] = time.time()
        with mock.patch.object(photo_ai, "start_background") as ai_start, \
             mock.patch.object(photo_ai, "llm_host_reachable") as reach:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["pixel"]["reason"], "cooldown")
        self.assertIsNone(res["pixel"]["count"])
        ai_start.assert_not_called()
        reach.assert_not_called()

        # DASHBOARD_PIXEL_AUTO_COOLDOWN=0 이면 쿨다운 없이 바로 시작합니다
        with mock.patch.dict(os.environ, {office.PIXEL_AUTO_COOLDOWN_ENV: "0"}), \
             mock.patch.object(photo_ai, "start_background", return_value="process") as ai_start2:
            res2 = office.run_auto_dispatch_tick()
        self.assertTrue(res2["pixel"]["started"], res2)
        self.assertEqual(res2["pixel"]["reason"], "started")
        self.assertEqual(res2["pixel"]["via"], "process")
        self.assertEqual(res2["pixel"]["count"], 2)   # 영상 대표 장면도 포함, 민감 사진은 제외
        ai_start2.assert_called_once()

    def test_pixel_auto_enabled_guards(self):
        fake_app = type("FakeApp", (), {"config": {}})()
        testing_app = type("TestingApp", (), {"config": {"TESTING": True}})()
        self.assertTrue(office.pixel_auto_enabled(fake_app))
        self.assertFalse(office.pixel_auto_enabled(testing_app))
        with mock.patch.dict(os.environ, {office.PIXEL_AUTO_START_ENV: "0"}):
            self.assertFalse(office.pixel_auto_enabled(fake_app))
        with mock.patch.object(office, "_running_under_test_runner", return_value=True):
            self.assertFalse(office.pixel_auto_enabled(fake_app))

    def test_pc_awake_dispatches_next_worker_on_following_tick(self):
        # Face 가 이미 돌고 있어도 이번 점검에서 대기분이 있는 다음 직원(Pixel) 한 명을 이어서 출근시킵니다
        self.add_photo("a" * 64, person=True)
        self.add_photo("b" * 64, analyzed=False)
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.update(running=True, started_at=pix.now_iso())
        with mock.patch.object(photo_ai, "start_background", return_value="systemd") as ai_start, \
             mock.patch.object(photo_stt, "start_background") as stt_start:
            res = office.run_auto_dispatch_tick()
        self.assertEqual(res["face"]["reason"], "already_running")
        self.assertEqual(res["scribe"]["reason"], "no_work")
        self.assertEqual(res["dispatched"], "pixel")
        self.assertTrue(res["pixel"]["started"])
        ai_start.assert_called_once()
        stt_start.assert_not_called()

    def test_round_robin_starts_face_scribe_pixel_in_order_without_rest(self):
        # 세 직원 모두 대기가 있을 때 한 틱에 하나씩, 다음 틱은 그 다음 직원부터 돌아 이어서 깨웁니다
        self.add_photo("a" * 64, person=True)
        self.add_photo("c" * 64, media_type="video", subtitle=None)     # 자막 대기 (Scribe)
        self.add_photo("b" * 64, analyzed=False)                         # 분석 대기 (Pixel)
        with mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_execute()), \
             mock.patch.object(photo_stt, "start_background", return_value="process") as stt_start, \
             mock.patch.object(photo_ai, "start_background", return_value="systemd") as ai_start:
            first = office.run_auto_dispatch_tick()
            self.assertEqual(first["dispatched"], "face")
            self.assertEqual(first["scribe"]["reason"], "face_dispatched")
            self.assertEqual(first["pixel"]["reason"], "face_dispatched")
            self.wait_scan_finished()

            second = office.run_auto_dispatch_tick()                     # 순환: Scribe 부터
            self.assertEqual(second["dispatched"], "scribe")
            self.assertEqual(second["scribe"]["reason"], "started")
            self.assertEqual(second["face"]["reason"], "scribe_dispatched")
            self.assertEqual(second["pixel"]["reason"], "scribe_dispatched")
            stt_start.assert_called_once()
            ai_start.assert_not_called()

            third = office.run_auto_dispatch_tick()                      # 순환: Pixel 부터
            self.assertEqual(third["dispatched"], "pixel")
            self.assertEqual(third["pixel"]["reason"], "started")
            self.assertEqual(third["face"]["reason"], "pixel_dispatched")
            self.assertEqual(third["scribe"]["reason"], "pixel_dispatched")
            ai_start.assert_called_once()
        self.assertEqual(office._auto_dispatch_state["last_dispatched"], "pixel")

    def test_tick_never_raises_when_internals_fail(self):
        with mock.patch.object(office, "_auto_dispatch_face", side_effect=RuntimeError("face boom")), \
             mock.patch.object(office, "_auto_dispatch_scribe", side_effect=RuntimeError("scribe boom")), \
             mock.patch.object(office, "_auto_dispatch_pixel", side_effect=RuntimeError("pixel boom")):
            res = office.run_auto_dispatch_tick()
        self.assertIsNone(res["dispatched"])
        self.assertEqual(res["face"]["reason"], "error")
        self.assertIn("RuntimeError", res["face"]["message"])
        self.assertEqual(res["scribe"]["reason"], "error")
        self.assertIn("RuntimeError", res["scribe"]["message"])
        self.assertEqual(res["pixel"]["reason"], "error")
        self.assertIn("RuntimeError", res["pixel"]["message"])


class AutoDispatchWatcherTest(AutoDispatchTestBase):
    def test_watcher_opt_out_and_thread_singleton(self):
        fake_app = type("FakeApp", (), {"config": {}})()
        testing_app = type("TestingApp", (), {"config": {"TESTING": True}})()

        self.assertFalse(office.auto_dispatch_watcher_enabled(testing_app))
        self.assertIsNone(office.start_auto_dispatch_watcher(testing_app))

        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_ENV: "0"}):
            self.assertFalse(office.auto_dispatch_watcher_enabled(fake_app))
            self.assertIsNone(office.start_auto_dispatch_watcher(fake_app))

        with mock.patch.object(office, "_running_under_test_runner", return_value=True):
            self.assertFalse(office.auto_dispatch_watcher_enabled(fake_app))
            self.assertIsNone(office.start_auto_dispatch_watcher(fake_app))

        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_DELAY_ENV: "0",
                                          office.AUTO_DISPATCH_INTERVAL_ENV: "5"}), \
             mock.patch.object(office, "run_auto_dispatch_tick", return_value={"dispatched": None}) as tick:
            first = office.start_auto_dispatch_watcher(fake_app)
            second = office.start_auto_dispatch_watcher(fake_app)
            try:
                self.assertIsNotNone(first)
                self.assertIs(second, first, "워처 스레드는 하나만 떠야 합니다")
                self.assertTrue(first.daemon)
                self.assertTrue(first.is_alive())
                self.assertEqual(first.name, "office-auto-dispatch-watcher")
                deadline = time.time() + 2
                while time.time() < deadline and tick.call_count < 1:
                    time.sleep(0.02)
                self.assertGreaterEqual(tick.call_count, 1)
            finally:
                self.assertTrue(office.stop_auto_dispatch_watcher())
        self.assertFalse(first.is_alive())

    def test_watcher_skips_first_tick_during_initial_delay(self):
        fake_app = type("FakeApp", (), {"config": {}})()
        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_DELAY_ENV: "30",
                                          office.AUTO_DISPATCH_INTERVAL_ENV: "5"}), \
             mock.patch.object(office, "run_auto_dispatch_tick", return_value={"dispatched": None}) as tick:
            thread = office.start_auto_dispatch_watcher(fake_app)
            try:
                self.assertIsNotNone(thread)
                time.sleep(0.15)
                self.assertEqual(tick.call_count, 0, "첫 점검은 초기 지연 뒤에 해야 합니다")
                self.assertTrue(thread.is_alive())
            finally:
                office.stop_auto_dispatch_watcher()

    def test_watcher_survives_tick_exception(self):
        fake_app = type("FakeApp", (), {"config": {}})()
        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_DELAY_ENV: "0",
                                          office.AUTO_DISPATCH_INTERVAL_ENV: "1"}), \
             mock.patch.object(office, "run_auto_dispatch_tick", side_effect=RuntimeError("boom")) as tick:
            thread = office.start_auto_dispatch_watcher(fake_app)
            try:
                deadline = time.time() + 2
                while time.time() < deadline and tick.call_count < 1:
                    time.sleep(0.02)
                self.assertTrue(thread.is_alive())
                self.assertGreaterEqual(tick.call_count, 1)
            finally:
                office.stop_auto_dispatch_watcher()

    def test_interval_delay_and_cooldown_defaults_and_env(self):
        # 워처 주기·쿨다운 기본값 (2026-12-22 가속: 주기 60초 · Face 쿨다운 60초 · Pixel 쿨다운 60초 · 한 묶음 200장)
        self.assertEqual(office.auto_dispatch_interval(), 60.0)
        self.assertEqual(office.AUTO_DISPATCH_INTERVAL_SECONDS, 60.0)
        self.assertEqual(office.auto_dispatch_initial_delay(), 20.0)
        self.assertEqual(office.scribe_auto_cooldown(), 300.0)
        self.assertEqual(office.pixel_auto_cooldown(), 60.0)
        self.assertEqual(office.PIXEL_AUTO_COOLDOWN_SECONDS, 60)
        self.assertEqual(office.FACE_DISPATCH_LIMIT, 200)
        self.assertEqual(faces_api.AUTO_SCAN_COOLDOWN_SECONDS, 60)
        self.assertEqual(faces_api.auto_scan_cooldown(), 60.0)
        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_INTERVAL_ENV: "2.5",
                                          office.AUTO_DISPATCH_DELAY_ENV: "0",
                                          office.SCRIBE_AUTO_COOLDOWN_ENV: "10",
                                          office.PIXEL_AUTO_COOLDOWN_ENV: "15",
                                          faces_api.AUTO_SCAN_COOLDOWN_ENV: "20"}):
            self.assertEqual(office.auto_dispatch_interval(), 2.5)
            self.assertEqual(office.auto_dispatch_initial_delay(), 0.0)
            self.assertEqual(office.scribe_auto_cooldown(), 10.0)
            self.assertEqual(office.pixel_auto_cooldown(), 15.0)
            self.assertEqual(faces_api.auto_scan_cooldown(), 20.0)
        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_INTERVAL_ENV: "bad",
                                          office.AUTO_DISPATCH_DELAY_ENV: "bad",
                                          office.SCRIBE_AUTO_COOLDOWN_ENV: "bad",
                                          office.PIXEL_AUTO_COOLDOWN_ENV: "bad",
                                          faces_api.AUTO_SCAN_COOLDOWN_ENV: "bad"}):
            self.assertEqual(office.auto_dispatch_interval(), 60.0)
            self.assertEqual(office.auto_dispatch_initial_delay(), 20.0)
            self.assertEqual(office.scribe_auto_cooldown(), 300.0)
            self.assertEqual(office.pixel_auto_cooldown(), 60.0)
            self.assertEqual(faces_api.auto_scan_cooldown(), 60.0)
        with mock.patch.dict(os.environ, {office.AUTO_DISPATCH_INTERVAL_ENV: "0",
                                          office.AUTO_DISPATCH_DELAY_ENV: "-5",
                                          office.SCRIBE_AUTO_COOLDOWN_ENV: "-1",
                                          office.PIXEL_AUTO_COOLDOWN_ENV: "-1"}):
            self.assertEqual(office.auto_dispatch_interval(), 1.0)
            self.assertEqual(office.auto_dispatch_initial_delay(), 0.0)
            self.assertEqual(office.scribe_auto_cooldown(), 0.0)
            self.assertEqual(office.pixel_auto_cooldown(), 0.0)

    def test_scribe_profile_reflects_auto_backlog_pickup(self):
        hours = office.PROFILES["scribe"]["hours"]
        self.assertIn("자동", hours)
        self.assertIn("호출", hours)
        self.assertEqual(hours, "동영상 대기 시 자동 · 호출 가능")
        self.assertEqual(office._profile("scribe")["hours"], hours)


class EngineStatusFallbackTest(unittest.TestCase):
    """llm-dashboard 가 /api/faces/status 를 허용된 PC 에만 열어 두면(403) /v1/faces/detect 로 확인합니다."""

    def setUp(self):
        pf._detect_probe_cache.update(key=None, at=0.0, result=None)
        self.addCleanup(pf._detect_probe_cache.update, key=None, at=0.0, result=None)

    def _resp(self, status, body):
        return mock.Mock(status_code=status, text=json.dumps(body, ensure_ascii=False))

    def test_forbidden_status_falls_back_to_detect_probe_and_caches(self):
        forbidden = self._resp(403, {"detail": "대시보드는 허용된 PC에서만 열 수 있습니다. API는 /v1 을 쓰세요."})
        with mock.patch("requests.get", return_value=forbidden), \
             mock.patch.object(pf, "detect_faces_remote", return_value={"ok": True, "count": 0}) as detect:
            st = pf.remote_engine_status("http://pc:8770/v1", token="t" * 32)
            self.assertTrue(st["reachable"] and st["available"] and st["loaded"])
            self.assertEqual(st["via"], "detect_probe")
            self.assertIsNone(faces_api._scan_engine_error(st))
            pf.remote_engine_status("http://pc:8770/v1", token="t" * 32)
        detect.assert_called_once()                                    # 두 번째는 캐시

    def test_detect_probe_failure_reports_unreachable(self):
        with mock.patch("requests.get", return_value=self._resp(404, {"detail": "Not Found"})), \
             mock.patch.object(pf, "detect_faces_remote", side_effect=pf.FaceRemoteError("연결 실패", fatal=True)):
            st = pf.remote_engine_status("http://pc:8770/v1")
        self.assertFalse(st["reachable"])
        self.assertIn("검출 확인 실패", st["error"])

    def test_other_http_errors_do_not_probe(self):
        with mock.patch("requests.get", return_value=self._resp(401, {"detail": "token"})), \
             mock.patch.object(pf, "detect_faces_remote") as detect:
            st = pf.remote_engine_status("http://pc:8770/v1")
        self.assertFalse(st["reachable"])
        detect.assert_not_called()


class AutoDispatchGuardTest(unittest.TestCase):
    def test_running_under_test_runner_detects_unittest(self):
        # 실제 unittest 실행 중에는 가드가 켜져 워처·자동 출근이 저절로 뜨지 않습니다
        self.assertTrue(office._running_under_test_runner())
        self.assertFalse(office.auto_dispatch_watcher_enabled())
        self.assertIsNone(office.start_auto_dispatch_watcher())


if __name__ == "__main__":
    unittest.main()
