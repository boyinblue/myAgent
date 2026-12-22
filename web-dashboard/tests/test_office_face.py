#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""사무실 9번째 직원 Face(인물 라벨링·자동 그룹화) 테스트

- /api/office 가 직원 9명(face 포함)의 프로필·얼굴/그룹 현황을 돌려줍니다.
- office._face() 상태: 스캔 중 working → 끝난 직후 working → NAP_SECONDS 지나면 off.
- POST /api/office/call {"key": "face"} 가 얼굴 스캔을 시작하고(이미 진행 중·엔진 문제 포함)
  안내만 돌려주거나 깔끔한 한국어 메시지를 냅니다.
- office.js 레이아웃(5칸 × 2줄)에 Face 자리가 겹치지 않고, 구문 검사(esprima·quickjs)를 통과합니다.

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
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import iphone_usb  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402


def reset_office_state():
    """테스트 사이에 office 모듈의 전달 기록·캐시를 초기화합니다."""
    office._handoffs.clear()
    office._handoff_seq = 0
    office._cache["data"] = None
    office._cache["at"] = 0.0
    office.reset_face_progress_cache()
    office._seen_busy.clear()
    office._called.clear()
    with phone_upload._activity_lock:
        phone_upload._activity["in_flight"] = 0
        phone_upload._activity["last_activity"] = 0.0


def iso_ago(seconds):
    return datetime.fromtimestamp(time.time() - seconds).astimezone().isoformat(timespec="seconds")


def idle_usb():
    return {
        "available": True, "active": False, "state": "idle", "udid": "", "device_name": "",
        "alias": "", "subfolder": "", "display_name": "", "status_name": "", "connected_name": "",
        "total": 0, "copied": 0, "skipped": 0, "failed": 0, "current_file": "",
        "updated_at": "", "last_error": None, "last_sync_at": None, "dry_run": False,
        "connected": [], "error": None,
    }


def force_reset_faces_state():
    """테스트용: 돌고 있는 얼굴 스캔 스레드가 있으면 끝날 때까지 기다린 뒤 상태를 초기화합니다."""
    thread = faces_api._scan_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)
    with faces_api._SCAN_LOCK:
        faces_api._scan_state.clear()
        faces_api._scan_state.update(faces_api._default_scan_state())
        faces_api._scan_thread = None


ENGINE_OK = {"reachable": True, "available": True, "loaded": True, "model": "buffalo_l",
             "providers": ["CUDAExecutionProvider", "CPUExecutionProvider"]}


class OfficeFaceTestBase(unittest.TestCase):
    def setUp(self):
        reset_office_state()
        self.addCleanup(reset_office_state)
        force_reset_faces_state()
        self.addCleanup(force_reset_faces_state)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        def fresh_db():
            c = pix.connect(self.db_path)
            return c, {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()

        login_viewer(self.client)
        patches = [
            mock.patch.object(office.photos, "_db", side_effect=fresh_db),
            mock.patch.object(office, "_storage", return_value=[]),
            mock.patch.object(office, "_medium_connected", return_value=False),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.object(photo_ai, "current_photo", return_value=None),
            mock.patch.object(iphone_usb, "get_porter_usb_status", return_value=idle_usb()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _reset_faces_state(self):   # 예전 이름 호환
        force_reset_faces_state()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def get_office(self):
        office._cache["data"] = None
        office._cache["at"] = 0.0
        resp = self.call("get", "/api/office")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def connect(self):
        return pix.connect(self.db_path)

    def add_photo_with_faces(self, clusters=None, *, sensitive=False, hidden=False):
        """얼굴을 가진 사진 하나를 DB 에 넣습니다. clusters: 얼굴마다 붙일 cluster_id 목록."""
        conn = self.connect()
        try:
            n = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] + 1
            sha = hashlib.sha256(f"office-face-{n}".encode()).hexdigest()
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, f"2026-12-20T09:{n:02d}:00", pix.now_iso())).lastrowid
            for cid in (clusters if clusters is not None else [None]):
                now = pix.now_iso()
                conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, 0.25, 0.25, 0.3, 0.3, 0.9, NULL, NULL, ?, 'auto', ?, ?)""",
                    (sha, cid, now, now))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def add_plain_photo(self, *, sensitive=False, hidden=False, missing=0, media_type="image", error=None):
        """얼굴은 아직 없는 사진 하나 (photo_files 포함)."""
        conn = self.connect()
        try:
            n = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] + 1
            sha = hashlib.sha256(f"office-plain-{n}".encode()).hexdigest()
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, error) "
                "VALUES (?, 100, 'JPEG', ?, ?, ?, ?)",
                (sha, media_type, f"2026-12-19T08:{n:02d}:00", pix.now_iso(), error)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG", missing))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def add_scanned_photo(self):
        """원본 파일이 있고 얼굴이 이미 저장된 사진 하나."""
        pid = self.add_plain_photo()
        conn = self.connect()
        try:
            sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
            now = pix.now_iso()
            conn.execute(
                """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                            person_id, cluster_id, source, created_at, updated_at)
                   VALUES (?, 0.25, 0.25, 0.3, 0.3, 0.9, NULL, NULL, NULL, 'auto', ?, ?)""",
                (sha, now, now))
            conn.commit()
            return pid
        finally:
            conn.close()

    def state_of(self, busy, last, now):
        state, leave_in = office.staff_state(busy, last, now)
        return state, leave_in


class FaceEmployeeDefinitionTest(OfficeFaceTestBase):
    def test_staff_has_ten_including_face_with_complete_profile(self):
        # 9번째 Face 뒤에 10번째로 보안관(guard)이 추가됐습니다
        self.assertEqual(len(office.STAFF), 10)
        self.assertEqual([row[0] for row in office.STAFF][-2:], ["face", "guard"])
        self.assertIn("face", office.CALLS)
        self.assertIn("face", office.THINK_PHOTO)
        self.assertIn("face", office.PROFILES)

        data = self.get_office()
        self.assertEqual(len(data["staff"]), 10)
        keys = [s["key"] for s in data["staff"]]
        self.assertEqual(keys, [row[0] for row in office.STAFF])
        face = data["staff"][keys.index("face")]
        self.assertEqual(face["name"], "Face")
        self.assertEqual(face["role"], "인물 라벨링")
        profile = face["profile"]
        for field in ("avatar", "role", "dept", "bio", "hours", "color"):
            self.assertIsInstance(profile.get(field), str, field)
            self.assertTrue(profile[field].strip(), field)
        self.assertRegex(profile["color"], r"^#[0-9a-fA-F]{6}$")
        self.assertTrue(2 <= len(profile["skills"]) <= 4)
        self.assertIn("인물 라벨링", profile["skills"])
        colors = [s["profile"]["color"].lower() for s in data["staff"]]
        self.assertEqual(len(colors), len(set(colors)), "직원마다 색이 겹치지 않아야 합니다")
        # 얼굴·그룹 현황과 스캔 스냅샷이 함께 옵니다
        self.assertEqual(face["face_stats"], {"faces": 0, "groups": 0, "people": 0, "labeled": 0, "unassigned": 0})
        self.assertIn("face_scan", face)
        for k in ("running", "done", "total", "faces_found", "matched", "errors", "started_at",
                  "finished_at", "last_message", "stopped"):
            self.assertIn(k, face["face_scan"])

    def test_profile_describes_face_work(self):
        profile = office.PROFILES["face"]
        self.assertIn("얼굴", profile["bio"])
        self.assertIn("그룹화", profile["dept"])
        self.assertIn("호출", profile["hours"])
        self.assertIn("자동", profile["hours"])
        self.assertEqual(office.PROFILES["face"]["hours"], "인물 사진 도착 시 자동 · 호출 가능")


class FaceStatesTest(OfficeFaceTestBase):
    def test_working_while_scan_running(self):
        conn = self.connect()
        try:
            now = time.time()
            scan = {"running": True, "done": 1, "total": 4, "faces_found": 5, "matched": 0, "errors": 0,
                    "started_at": iso_ago(3), "finished_at": None, "last_message": "스캔 중",
                    "stopped": False}
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
                busy, last, detail = office._face(conn)
            self.assertTrue(busy)
            self.assertAlmostEqual(last, now - 3, delta=2)
            self.assertEqual(detail, "얼굴 스캔 중 · 1/4장 · 얼굴 5개 발견")
            self.assertEqual(self.state_of(busy, last, now)[0], "working")
        finally:
            conn.close()

    def test_running_without_total_uses_last_message(self):
        conn = self.connect()
        try:
            now = time.time()
            scan = {"running": True, "done": 0, "total": 0, "faces_found": 0,
                    "started_at": iso_ago(1), "last_message": "스캔 준비 중…"}
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
                busy, _, detail = office._face(conn)
            self.assertTrue(busy)
            self.assertEqual(detail, "스캔 준비 중…")
        finally:
            conn.close()

    def test_after_finish_working_then_sleeping_then_off_with_db_summary(self):
        self.add_photo_with_faces([1, 1])          # 닮은 얼굴 2개 (그룹 1)
        self.add_photo_with_faces([2])             # 다른 얼굴 1개 (그룹 2)
        conn = self.connect()
        try:
            conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('선우', '', ?, ?)",
                         (pix.now_iso(), pix.now_iso()))
            conn.commit()
            now = time.time()
            done_msg = "완료 · 2장 중 얼굴 3개 발견 · 2개 그룹으로 묶음"

            # 끝난 지 5초: 아직 작업 중(LINGER_SECONDS 20초 안)이고 마지막 완료 메시지를 보여 줍니다
            scan = {"running": False, "finished_at": iso_ago(5), "last_message": done_msg,
                    "started_at": iso_ago(20)}
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
                busy, last, detail = office._face(conn)
            self.assertFalse(busy)
            self.assertEqual(detail, done_msg)
            self.assertEqual(self.state_of(busy, last, now)[0], "working")

            # 끝난 지 LINGER(20)+30 = 50초: 취침 중, 퇴근까지 남은 시간이 0보다 큽니다
            scan["finished_at"] = iso_ago(office.LINGER_SECONDS + 30)
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
                busy, last, detail = office._face(conn)
            state, leave_in = self.state_of(busy, last, now)
            self.assertEqual(state, "sleeping")
            self.assertGreater(leave_in, 0)
            self.assertEqual(detail, done_msg)

            # 끝난 지 LINGER+NAP+60: 퇴근하고, DB 요약(얼굴·그룹·이름)을 보여 줍니다
            scan["finished_at"] = iso_ago(office.LINGER_SECONDS + office.NAP_SECONDS + 60)
            with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
                busy, last, detail = office._face(conn)
            self.assertEqual(self.state_of(busy, last, now)[0], "off")
            self.assertEqual(detail, "얼굴 3개 · 그룹 2개 · 이름 1명")
        finally:
            conn.close()

    def test_off_without_faces_shows_standby(self):
        conn = self.connect()
        try:
            with mock.patch.object(faces_api, "get_face_scan_state", return_value={}):
                busy, last, detail = office._face(conn)
            self.assertFalse(busy)
            self.assertEqual(last, 0.0)
            self.assertEqual(detail, "대기 중")
        finally:
            conn.close()

    def test_face_summary_without_people_name(self):
        self.add_photo_with_faces([1, 1])
        conn = self.connect()
        try:
            self.assertEqual(office._face_summary(conn), "얼굴 2개 · 그룹 1개")
        finally:
            conn.close()

    def test_office_api_reflects_sleeping_state_and_stats(self):
        self.add_photo_with_faces([1, 1])
        self.add_photo_with_faces([2])
        scan = {"running": False, "finished_at": iso_ago(office.LINGER_SECONDS + 40),
                "last_message": "완료 · 2장 중 얼굴 3개 발견 · 2개 그룹으로 묶음"}
        with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
            data = self.get_office()
        face = {s["key"]: s for s in data["staff"]}["face"]
        self.assertEqual(face["state"], "sleeping")
        self.assertEqual(face["detail"], scan["last_message"])
        self.assertIsNotNone(face["leave_in"])
        self.assertEqual(face["face_stats"]["faces"], 3)
        self.assertEqual(face["face_stats"]["groups"], 2)
        self.assertEqual(face["face_stats"]["people"], 0)
        self.assertFalse(face["face_scan"]["running"])

    def test_office_api_shows_working_progress_and_bubble_photo(self):
        photo_id = self.add_photo_with_faces([1])
        scan = {"running": True, "done": 2, "total": 5, "faces_found": 7, "matched": 1, "errors": 0,
                "started_at": iso_ago(4), "finished_at": None, "last_message": "스캔 중",
                "stopped": False}
        with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
            data = self.get_office()
        face = {s["key"]: s for s in data["staff"]}["face"]
        self.assertEqual(face["state"], "working")
        self.assertEqual(face["detail"], "얼굴 스캔 중 · 2/5장 · 얼굴 7개 발견")
        self.assertEqual(face["photo_id"], photo_id)
        self.assertEqual(face["face_scan"]["done"], 2)
        self.assertEqual(face["face_scan"]["total"], 5)
        self.assertEqual(face["face_scan"]["faces_found"], 7)

    def test_face_bubble_photo_excludes_sensitive_and_hidden(self):
        self.add_photo_with_faces([1])
        sensitive_id = self.add_photo_with_faces([1], sensitive=True)
        conn = self.connect()
        try:
            # 민감 사진은 건너뛰고 그 전 사진을 보여 줍니다
            first = office._face_photo(conn)
            self.assertIsNotNone(first)
            self.assertNotEqual(first, sensitive_id)
            # 가장 최근 사진이 숨김 사진이면 그 전 사진
            hidden_id = self.add_photo_with_faces([1], hidden=True)
            self.assertNotEqual(office._face_photo(conn), hidden_id)
            # 평범한 사진이 생기면 그 사진
            normal_id = self.add_photo_with_faces([1])
            self.assertEqual(office._face_photo(conn), normal_id)
            self.assertIsNone(office._face_photo(None))
        finally:
            conn.close()

    def test_face_states_survive_broken_face_module(self):
        conn = self.connect()
        try:
            with mock.patch.object(faces_api, "get_face_scan_state", side_effect=RuntimeError("boom")):
                busy, last, detail = office._face(conn)
            self.assertFalse(busy)
            self.assertEqual(last, 0.0)
            self.assertEqual(detail, "대기 중")
        finally:
            conn.close()


class FaceCallTest(OfficeFaceTestBase):
    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        st = faces_api.get_face_scan_state()
        while time.time() < deadline:
            st = faces_api.get_face_scan_state()
            if not st.get("running"):
                return st
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {st}")

    def test_call_face_starts_face_scan_and_office_shows_working(self):
        self.make_admin(True)
        gate = threading.Event()
        called = {}

        def fake_scan(limit, only_people, redo, progress, log):
            called.update(limit=limit, only_people=only_people, redo=redo)
            progress({"done": 1, "total": 2, "faces": 2, "matched": 0, "failed": 0, "stopped": False})
            gate.wait(3)
            progress({"done": 2, "total": 2, "faces": 4, "matched": 0, "failed": 0, "stopped": False})
            return {"scanned": 2, "faces": 4, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}

        try:
            with mock.patch.object(pf, "remote_engine_status", return_value=ENGINE_OK), \
                 mock.patch.object(faces_api, "_execute_scan", side_effect=fake_scan):
                resp = self.call("post", "/api/office/call", json={"key": "face"})
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                body = resp.get_json()
                self.assertTrue(body["started"], body)
                self.assertIn("얼굴 스캔을 시작했습니다", body["message"])
                # 사무실 호출은 POST /api/faces/scan 과 같은 기본값(50장·인물 사진 우선)을 씁니다
                self.assertEqual(called, {"limit": 50, "only_people": True, "redo": False})

                deadline = time.time() + 2
                while time.time() < deadline and faces_api.get_scan_state()["done"] < 1:
                    time.sleep(0.02)
                data = self.get_office()
                face = {s["key"]: s for s in data["staff"]}["face"]
                self.assertEqual(face["state"], "working")
                self.assertIn("얼굴 스캔 중", face["detail"])
                self.assertTrue(face["face_scan"]["running"])

                # 스캔이 도는 동안에는 부르기가 '이미 일하고 있습니다'로 정리됩니다
                again = self.call("post", "/api/office/call", json={"key": "face"})
                self.assertEqual(again.status_code, 200)
                self.assertFalse(again.get_json()["started"])
                self.assertEqual(again.get_json()["message"], "이미 일하고 있습니다.")
                gate.set()
                scan = self.wait_scan_finished()
        finally:
            gate.set()
        self.assertIn("완료", scan["last_message"])
        self.assertEqual(scan["faces_found"], 4)

        # 끝난 직후 사무실 상태: working (LINGER_SECONDS 동안) → 상세는 완료 메시지
        data = self.get_office()
        face = {s["key"]: s for s in data["staff"]}["face"]
        self.assertEqual(face["state"], "working")
        self.assertEqual(face["detail"], scan["last_message"])

    def test_start_face_scan_from_office_while_running_is_clean_message(self):
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.update(running=True, done=1, total=4, faces_found=2,
                                         started_at=pix.now_iso(), last_message="스캔 중")
        ok, message = faces_api.start_face_scan_from_office()
        self.assertFalse(ok)
        self.assertIn("이미 얼굴 스캔이 진행 중", message)

    def test_call_face_engine_errors_are_clean_messages(self):
        self.make_admin(True)
        cases = [
            ({"reachable": False, "available": False, "loaded": False, "error": "연결 실패"}, "연결하지 못했습니다"),
            ({"reachable": True, "available": False, "loaded": False, "error": "insightface 없음",
              "install_hint": "pip install insightface onnxruntime"}, "InsightFace"),
            ({"reachable": True, "available": True, "loaded": False, "error": "모델 로드 실패"}, "모델 로드 실패"),
        ]
        for engine, needle in cases:
            with self.subTest(needle=needle), \
                 mock.patch.object(pf, "remote_engine_status", return_value=engine), \
                 mock.patch.object(faces_api, "_execute_scan") as exec_mock:
                self.assertFalse(faces_api.get_scan_state()["running"])
                resp = self.call("post", "/api/office/call", json={"key": "face"})
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                body = resp.get_json()
                self.assertFalse(body["started"])
                self.assertIn(needle, body["message"])
                exec_mock.assert_not_called()
                self.assertFalse(faces_api.get_scan_state()["running"])
                reset_office_state()   # _called 를 지워 다음 경우가 새 호출이 되게

    def test_start_face_scan_from_office_never_raises(self):
        with mock.patch.object(pf, "remote_engine_status", side_effect=RuntimeError("설정 파일 깨짐")):
            ok, message = faces_api.start_face_scan_from_office()
        self.assertFalse(ok)
        self.assertIn("연결하지 못했습니다", message)

        with mock.patch.object(faces_api, "_db", return_value=(None, {})):
            ok, message = faces_api.start_face_scan_from_office()
        self.assertFalse(ok)
        self.assertEqual(message, "photo index DB가 없습니다")

        with mock.patch.object(faces_api, "_begin_face_scan", side_effect=OSError("thread boom")):
            ok, message = faces_api.start_face_scan_from_office()
        self.assertFalse(ok)
        self.assertIn("얼굴 스캔을 시작하지 못했습니다", message)

    def test_call_face_requires_admin(self):
        self.make_admin(False)
        resp = self.call("post", "/api/office/call", json={"key": "face"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")


class FaceAutoScanTest(OfficeFaceTestBase):
    """Pixel 분석 완료 → Face 자동 출근(auto_trigger_face_scan) 테스트."""

    def setUp(self):
        super().setUp()
        faces_api.reset_auto_scan_state()
        self.addCleanup(faces_api.reset_auto_scan_state)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(faces_api.AUTO_SCAN_ENV, None)
        os.environ.pop(faces_api.AUTO_SCAN_COOLDOWN_ENV, None)
        # 다른 테스트(test_auth_page·test_users_auth)가 앱 전체에 남긴 TESTING=True 를 이 테스트 동안만 끕니다
        old_testing = dashboard_app.app.config.get("TESTING")
        dashboard_app.app.config["TESTING"] = False

        def restore_testing():
            if old_testing is None:
                dashboard_app.app.config.pop("TESTING", None)
            else:
                dashboard_app.app.config["TESTING"] = old_testing

        self.addCleanup(restore_testing)

    def allow_auto_scan(self):
        """단위 테스트 실행 중 가드(_running_under_test_runner)를 잠시 끄고 실제 동작을 확인합니다."""
        p = mock.patch.object(faces_api, "_running_under_test_runner", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def fast_scan(self):
        def fake_scan(limit, only_people, redo, progress, log):
            progress({"done": 1, "total": 1, "faces": 2, "matched": 0, "failed": 0, "stopped": False})
            return {"scanned": 1, "faces": 2, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}
        return fake_scan

    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        st = faces_api.get_face_scan_state()
        while time.time() < deadline:
            st = faces_api.get_face_scan_state()
            if not st.get("running"):
                return st
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {st}")

    def test_starts_scan_when_engine_available_and_cooldown_elapsed(self):
        self.allow_auto_scan()
        # 연속 처리(끝나면 쿨다운 해제)는 test_office_auto_dispatch 에서 따로 봅니다 — 여기선 쿨다운 동작만
        env = mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_CONTINUOUS_ENV: "0"})
        env.start()
        self.addCleanup(env.stop)
        gate = threading.Event()
        seen = {}

        def fake_scan(limit, only_people, redo, progress, log):
            seen.update(limit=limit, only_people=only_people, redo=redo)
            progress({"done": 1, "total": 2, "faces": 2, "matched": 0, "failed": 0, "stopped": False})
            gate.wait(3)
            return {"scanned": 1, "faces": 2, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}

        try:
            with mock.patch.object(pf, "remote_engine_status", return_value=ENGINE_OK) as engine_mock, \
                 mock.patch.object(faces_api, "_execute_scan", side_effect=fake_scan):
                res = faces_api.auto_trigger_face_scan(photo_ids=[3, 7], source="pixel")
                self.assertTrue(res["started"], res)
                self.assertEqual(res["reason"], "started")
                engine_mock.assert_called_once()
                self.assertEqual(seen, {"limit": 50, "only_people": True, "redo": False})
                self.assertTrue(faces_api.get_scan_state()["running"])
                # 3D 사무실 전달 애니메이션: Pixel → Face (마지막 인물 사진 id)
                handoff = office._handoffs[-1]
                self.assertEqual(handoff["from"], "pixel")
                self.assertEqual(handoff["to"], ["face"])
                self.assertEqual(handoff["photo_id"], 7)
                # 스캔이 도는 동안에는 또 시작하지 않고 깔끔하게 건너뜁니다
                again = faces_api.auto_trigger_face_scan(photo_ids=[8])
                self.assertFalse(again["started"])
                self.assertEqual(again["reason"], "already_running")
                gate.set()
                st = self.wait_scan_finished()
        finally:
            gate.set()
        self.assertIn("완료", st["last_message"])
        self.assertEqual(st["faces_found"], 2)

        # 쿨다운 안에는 엔진에 묻지도 않고 다시 시작하지 않습니다
        with mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            cooled = faces_api.auto_trigger_face_scan(photo_ids=[9])
        self.assertFalse(cooled["started"])
        self.assertEqual(cooled["reason"], "cooldown")
        self.assertGreater(cooled["retry_after"], 0)
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()

        # 상태 응답(/api/faces/status)에도 자동 출근 기록이 함께 나옵니다
        self.make_admin(True)
        auto = self.call("get", "/api/faces/status").get_json()["auto_scan"]
        self.assertTrue(auto["enabled"])
        self.assertEqual(auto["last_reason"], "started")
        self.assertTrue(auto["last_started_at"])
        self.assertTrue(auto["last_attempt_at"])
        self.assertGreater(auto["cooldown_remaining"], 0)
        self.assertEqual(auto["cooldown_seconds"], 60)   # 2026-12-22 가속: Face 자동 스캔 쿨다운 기본 60초

    def test_skips_when_already_running(self):
        self.allow_auto_scan()
        with faces_api._SCAN_LOCK:
            faces_api._scan_state.update(running=True, started_at=pix.now_iso())
        with mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
        self.assertFalse(res["started"])
        self.assertEqual(res["reason"], "already_running")
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()
        self.assertFalse(office._handoffs)

    def test_skips_within_cooldown_and_cooldown_can_be_tuned(self):
        self.allow_auto_scan()
        faces_api._auto_scan_state["last_attempt_at"] = time.time()
        with mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
        self.assertFalse(res["started"])
        self.assertEqual(res["reason"], "cooldown")
        self.assertIn("초 뒤", res["message"])
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()

        # DASHBOARD_FACE_AUTO_SCAN_COOLDOWN=0 이면 쿨다운 없이 바로 시작합니다
        with mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_COOLDOWN_ENV: "0"}), \
             mock.patch.object(pf, "remote_engine_status", return_value=ENGINE_OK), \
             mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_scan()):
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
            self.assertTrue(res["started"], res)
            self.wait_scan_finished()

    def test_skips_cleanly_when_engine_unreachable_or_unavailable(self):
        self.allow_auto_scan()
        cases = [
            ({"reachable": False, "available": False, "loaded": False, "error": "연결 실패"},
             "engine_unreachable", "연결하지 못했습니다"),
            ({"reachable": True, "available": False, "loaded": False, "error": "insightface 없음",
              "install_hint": "pip install insightface onnxruntime"}, "engine_unavailable", "InsightFace"),
            ({"reachable": True, "available": True, "loaded": False, "error": "모델 로드 실패"},
             "engine_error", "모델 로드 실패"),
        ]
        for engine, reason, needle in cases:
            with self.subTest(reason=reason):
                faces_api.reset_auto_scan_state()
                with mock.patch.object(pf, "remote_engine_status", return_value=engine), \
                     mock.patch.object(faces_api, "_execute_scan") as exec_mock:
                    res = faces_api.auto_trigger_face_scan(photo_ids=[1])
                    exec_mock.assert_not_called()
                self.assertFalse(res["started"])
                self.assertEqual(res["reason"], reason)
                self.assertIn(needle, res["message"])
                self.assertFalse(faces_api.get_scan_state()["running"])
                self.assertFalse(office._handoffs)

        # 엔진 상태 확인이 예외를 던져도 조용히 건너뜁니다
        faces_api.reset_auto_scan_state()
        with mock.patch.object(pf, "remote_engine_status", side_effect=RuntimeError("설정 파일 깨짐")):
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
        self.assertFalse(res["started"])
        self.assertEqual(res["reason"], "engine_unreachable")

    def test_opt_out_env_disables_auto_scan(self):
        self.allow_auto_scan()
        with mock.patch.dict(os.environ, {faces_api.AUTO_SCAN_ENV: "0"}), \
             mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
            self.assertFalse(faces_api.auto_scan_enabled())
        self.assertFalse(res["started"])
        self.assertEqual(res["reason"], "disabled")
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()
        self.assertFalse(faces_api.get_scan_state()["running"])
        self.assertFalse(office._handoffs)

    def test_never_spawns_thread_under_testing_or_unittest(self):
        # 단위 테스트 실행 중 가드(기본값)에서는 시작하지 않습니다
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=True), \
             mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1])
        self.assertEqual(res["reason"], "disabled")
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()
        # Flask app.config["TESTING"] 이어도 시작하지 않습니다
        fake_app = mock.Mock()
        fake_app.config = {"TESTING": True}
        with mock.patch.object(faces_api, "_running_under_test_runner", return_value=False), \
             mock.patch.object(pf, "remote_engine_status") as engine_mock, \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            res = faces_api.auto_trigger_face_scan(photo_ids=[1], app=fake_app)
        self.assertEqual(res["reason"], "disabled")
        engine_mock.assert_not_called()
        exec_mock.assert_not_called()
        self.assertFalse(faces_api.get_scan_state()["running"])

    def test_internal_auto_scan_endpoint_only_accepts_direct_loopback(self):
        self.allow_auto_scan()
        # 집 LAN(루프백 아님) 요청은 거부
        resp = self.client.post("/internal/faces/auto-scan", json={"photo_ids": [1]},
                                environ_base={"REMOTE_ADDR": "192.168.0.30"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "internal_only")
        # ngrok·Apache 프록시를 거친 루프백 요청도 거부
        with mock.patch.object(pf, "remote_engine_status", return_value=ENGINE_OK), \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            resp = self.client.post("/internal/faces/auto-scan", json={"photo_ids": [1]},
                                    environ_base={"REMOTE_ADDR": "127.0.0.1",
                                                  "HTTP_X_FORWARDED_FOR": "203.0.113.9"})
            self.assertEqual(resp.status_code, 403)
            exec_mock.assert_not_called()
        # 루프백에서 프록시 없이 직접 온 요청만 스캔을 시작합니다
        with mock.patch.object(pf, "remote_engine_status", return_value=ENGINE_OK), \
             mock.patch.object(faces_api, "_execute_scan", side_effect=self.fast_scan()):
            resp = self.client.post("/internal/faces/auto-scan", json={"photo_ids": [2, 5]},
                                    environ_base={"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
            body = resp.get_json()
            self.assertTrue(body["started"], body)
            self.assertEqual(body["reason"], "started")
        self.wait_scan_finished()
        handoff = office._handoffs[-1]
        self.assertEqual(handoff["from"], "pixel")
        self.assertEqual(handoff["to"], ["face"])
        self.assertEqual(handoff["photo_id"], 5)
        # 엔진이 꺼져 있으면 조용히 200 started=false
        faces_api.reset_auto_scan_state()
        with mock.patch.object(pf, "remote_engine_status",
                               return_value={"reachable": False, "available": False, "loaded": False}), \
             mock.patch.object(faces_api, "_execute_scan") as exec_mock:
            resp = self.client.post("/internal/faces/auto-scan", json={"photo_ids": [1]},
                                    environ_base={"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.get_json()["started"])
            self.assertEqual(resp.get_json()["reason"], "engine_unreachable")
            exec_mock.assert_not_called()

    def test_pixel_handoff_posts_only_for_person_photos_and_fails_silently(self):
        # 사람 사진이 없으면 요청하지 않습니다
        with mock.patch("urllib.request.urlopen") as urlopen_mock:
            res = photo_ai.handoff_person_photos_to_face({"done": 3, "person_ids": []})
        self.assertFalse(res["requested"])
        self.assertEqual(res["reason"], "no_person_photos")
        urlopen_mock.assert_not_called()
        # 중간에 멈췄으면 요청하지 않습니다
        with mock.patch("urllib.request.urlopen") as urlopen_mock:
            res = photo_ai.handoff_person_photos_to_face({"done": 3, "person_ids": [4]}, finished=False)
        self.assertFalse(res["requested"])
        self.assertEqual(res["reason"], "not_finished")
        urlopen_mock.assert_not_called()
        # 단위 테스트 실행 중에는 자동으로 부르지 않습니다
        with mock.patch.object(photo_ai, "_running_under_test_runner", return_value=True), \
             mock.patch("urllib.request.urlopen") as urlopen_mock:
            res = photo_ai.handoff_person_photos_to_face({"done": 1, "person_ids": [4]})
        self.assertFalse(res["requested"])
        self.assertEqual(res["reason"], "disabled")
        urlopen_mock.assert_not_called()
        # DASHBOARD_FACE_AUTO_SCAN=0 이면 끄기
        with mock.patch.object(photo_ai, "_running_under_test_runner", return_value=False), \
             mock.patch.dict(os.environ, {photo_ai.FACE_AUTO_SCAN_ENV: "0"}), \
             mock.patch("urllib.request.urlopen") as urlopen_mock:
            res = photo_ai.handoff_person_photos_to_face({"done": 1, "person_ids": [4]})
        self.assertFalse(res["requested"])
        self.assertEqual(res["reason"], "disabled")
        urlopen_mock.assert_not_called()

        # 사람 사진이 있으면 대시보드 내부 경로로 POST
        captured = {}

        class FakeResp:
            status = 202

            def __init__(self, payload):
                self.payload = payload

            def read(self, n=-1):
                return self.payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResp(json.dumps({"ok": True, "started": True, "reason": "started"}).encode())

        with mock.patch.object(photo_ai, "_running_under_test_runner", return_value=False), \
             mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = photo_ai.handoff_person_photos_to_face({"done": 2, "person_ids": [10, 11]},
                                                         dashboard_url="http://127.0.0.1:5000")
        self.assertTrue(res["requested"])
        self.assertTrue(res["ok"])
        self.assertEqual(captured["url"], "http://127.0.0.1:5000/internal/faces/auto-scan")
        self.assertEqual(captured["body"]["source"], "pixel")
        self.assertEqual(captured["body"]["photo_ids"], [10, 11])
        self.assertEqual(captured["body"]["person_count"], 2)
        self.assertEqual(captured["body"]["processed"], 2)
        # 대시보드가 꺼져 있어도 예외 없이 조용히 실패합니다
        with mock.patch.object(photo_ai, "_running_under_test_runner", return_value=False), \
             mock.patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            res = photo_ai.handoff_person_photos_to_face({"done": 1, "person_ids": [4]})
        self.assertTrue(res["requested"])
        self.assertFalse(res["ok"])

    def test_analyze_rows_and_cmd_analyze_hand_person_photos_to_face(self):
        # _analyze_rows: 사람 사진만 person_ids 에 쌓습니다
        def fake_analyze(conn, cfg, photo_id, src, model):
            if photo_id == 1:
                return {"caption": "공원에서 웃고 있는 가족", "tags": ["인물", "가족"], "has_person": True}
            return {"caption": "바다 풍경", "tags": ["풍경"], "has_person": False}

        stats = {"done": 0, "person_ids": []}
        # 직렬 경로 확인 — 병렬(기본 동시 2)은 test_pipeline_parallel 에서 따로 시험합니다
        args = SimpleNamespace(verbose=False, concurrency=1)
        with mock.patch.object(photo_ai.pix, "_connected_roots", return_value=[]), \
             mock.patch.object(photo_ai.pix, "_find_source",
                               side_effect=lambda conn, roots, pid: Path(f"/tmp/img{pid}.jpg")), \
             mock.patch.object(photo_ai, "set_current"), \
             mock.patch.object(photo_ai, "_analyze_with_reconnect", side_effect=fake_analyze):
            finished = photo_ai._analyze_rows(None, {"base_url": "http://x"}, {}, args, "vision",
                                              [{"id": 1}, {"id": 2}], stats=stats)
        self.assertTrue(finished)
        self.assertEqual(stats, {"done": 2, "person_ids": [1]})

        # cmd_analyze: 분석이 끝나면 모은 사람 사진을 Face handoff 로 넘깁니다
        handed = {}

        def fake_rows(conn, cfg, pcfg, args2, model, rows, stats=None):
            if stats is not None:
                stats["done"] = int(stats.get("done") or 0) + 1
                stats.setdefault("person_ids", []).append(7)
            return True

        def fake_handoff(st, finished=True):
            handed.update(st)
            handed["finished"] = finished
            return {"requested": True, "ok": True}

        with mock.patch.object(photo_ai, "pick_model", return_value="vision"), \
             mock.patch.object(photo_ai, "todo", return_value=[{"id": 7}]), \
             mock.patch.object(photo_ai, "_analyze_rows", side_effect=fake_rows), \
             mock.patch.object(photo_ai, "handoff_person_photos_to_face", side_effect=fake_handoff):
            photo_ai.cmd_analyze(None, {"base_url": "http://x"}, {},
                                 SimpleNamespace(model=None, limit=0))
        self.assertEqual(handed, {"done": 1, "person_ids": [7], "finished": True})


class FaceOverallProgressTest(OfficeFaceTestBase):
    """Face 팝업 전체 진행률 — 스캔 대상/완료/남은 장수와 ETA."""

    def setUp(self):
        super().setUp()
        office.reset_face_progress_cache()
        self.addCleanup(office.reset_face_progress_cache)
        self.scan_state_patch = mock.patch.object(pf, "FACE_SCAN_STATE",
                                                  Path(self.tmp.name) / "faces_scanned.json")
        self.scan_state_patch.start()
        self.addCleanup(self.scan_state_patch.stop)

    def face_entry(self):
        data = self.get_office()
        return {s["key"]: s for s in data["staff"]}["face"]

    def test_no_eligible_photos_returns_zero_progress(self):
        face = self.face_entry()
        self.assertEqual(face["face_progress"], {
            "scanned_total": 0, "eligible_total": 0, "remaining": 0,
            "overall_pct": 0.0, "eta_seconds": None})

    def test_partial_progress_counts_only_eligible_photos(self):
        self.add_scanned_photo()                  # 스캔 완료 (얼굴 저장)
        self.add_plain_photo()                    # 남은 대상
        self.add_plain_photo(hidden=True)         # 숨김 사진도 대상
        self.add_plain_photo(sensitive=True)      # 민감 제외
        self.add_plain_photo(missing=1)           # 원본 없는 파일 제외
        self.add_plain_photo(media_type="video")  # 동영상 제외
        self.add_plain_photo(error="boom")        # 오류 사진 제외
        prog = self.face_entry()["face_progress"]
        self.assertEqual(prog["eligible_total"], 3)
        self.assertEqual(prog["scanned_total"], 1)
        self.assertEqual(prog["remaining"], 2)
        self.assertAlmostEqual(prog["overall_pct"], 33.3, places=1)
        self.assertIsNone(prog["eta_seconds"])

    def test_zero_face_record_counts_as_scanned_and_all_done(self):
        pid = self.add_plain_photo()
        conn = self.connect()
        try:
            sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        finally:
            conn.close()
        Path(pf.FACE_SCAN_STATE).write_text(json.dumps({"zero_face": {sha: pix.now_iso()}}), encoding="utf-8")
        prog = self.face_entry()["face_progress"]
        self.assertEqual((prog["eligible_total"], prog["scanned_total"], prog["remaining"]), (1, 1, 0))
        self.assertEqual(prog["overall_pct"], 100.0)

    def test_eta_uses_running_batch_rate_and_hides_early(self):
        progress = {"remaining": 2000}
        now = time.time()
        started = datetime.fromtimestamp(now - 100).astimezone().isoformat(timespec="seconds")
        running = {"running": True, "done": 10, "started_at": started}
        self.assertAlmostEqual(office._face_eta_seconds(progress, running, now), 20000, delta=300)
        # 10초 미만이면 숨김
        early = dict(running, started_at=datetime.fromtimestamp(now - 5).astimezone().isoformat(timespec="seconds"))
        self.assertIsNone(office._face_eta_seconds(progress, early, now))
        # 처리량이 2장 미만이면 숨김
        self.assertIsNone(office._face_eta_seconds(progress, dict(running, done=1), now))
        # 비실행
        self.assertIsNone(office._face_eta_seconds(progress, {"running": False, "done": 10, "started_at": started}, now))
        # 남은 0장 → 0초
        self.assertEqual(office._face_eta_seconds({"remaining": 0}, running, now), 0)

    def test_api_exposes_eta_while_running(self):
        self.add_scanned_photo()
        self.add_plain_photo()
        self.add_plain_photo()
        now = time.time()
        scan = {"running": True, "done": 5, "total": 200, "faces_found": 2, "matched": 0, "errors": 0,
                "started_at": datetime.fromtimestamp(now - 50).astimezone().isoformat(timespec="seconds"),
                "finished_at": None, "last_message": "스캔 중 · 5/200장 · 얼굴 2개 발견", "stopped": False}
        with mock.patch.object(faces_api, "get_face_scan_state", return_value=scan):
            face = self.face_entry()
        prog = face["face_progress"]
        self.assertEqual(prog["remaining"], 2)
        # 5장/50초 = 0.1장/초 → 2장 남음 → 약 20초
        self.assertAlmostEqual(prog["eta_seconds"], 20, delta=6)
        self.assertEqual(face["face_scan"]["total"], 200)

    def test_progress_cache_reuses_recent_result(self):
        # 20초 안에는 같은 DB 결과를 다시 계산하지 않고, 무효화하면 새 값을 읽습니다
        conn = self.connect()
        try:
            t0 = 1000.0
            first = office._face_progress_base(conn, now=t0)
            self.assertEqual(first["eligible_total"], 0)
            self.add_plain_photo()
            cached = office._face_progress_base(conn, now=t0 + 5)
            self.assertEqual(cached["eligible_total"], 0)   # 캐시된 예전 값
            office.reset_face_progress_cache()
            fresh = office._face_progress_base(conn, now=t0 + 6)
            self.assertEqual(fresh["eligible_total"], 1)
            # TTL 이 지나면 다시 집계
            self.add_plain_photo()
            later = office._face_progress_base(conn, now=t0 + 6 + office.FACE_PROGRESS_CACHE_SECONDS + 1)
            self.assertEqual(later["eligible_total"], 2)
        finally:
            conn.close()


class FaceOfficeJsTest(unittest.TestCase):
    def setUp(self):
        self.js = (WEB_DASHBOARD_DIR / "static" / "office.js").read_text(encoding="utf-8")
        self.html = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

    def columns_rows(self):
        columns = [float(x) for x in re.search(r"const COLUMNS = \[([^\]]+)\]", self.js).group(1).split(",")]
        rows = [float(x) for x in re.search(r"const ROWS = \[([^\]]+)\]", self.js).group(1).split(",")]
        return columns, rows

    def test_ten_desks_fit_without_overlap_in_five_column_grid(self):
        columns, rows = self.columns_rows()
        self.assertEqual(len(columns), 5)
        self.assertEqual(len(rows), 2)
        keys = [row[0] for row in office.STAFF]
        self.assertEqual(len(keys), 10)
        self.assertLessEqual(len(keys), len(columns) * len(rows))
        positions = [(columns[i % len(columns)], rows[i // len(columns)]) for i in range(len(keys))]
        self.assertEqual(len(set(positions)), len(keys), "두 직원이 같은 자리에 앉으면 안 됩니다")
        gaps = [b - a for a, b in zip(columns, columns[1:])]
        self.assertGreaterEqual(min(gaps), 2.3, "보이지 않는 누르기 상자(폭 2.3)가 겹치지 않아야 합니다")
        # Face 는 둘째 줄 네 번째 칸, 보안관(guard)은 빈 마지막 칸(둘째 줄 다섯 번째)에 앉습니다
        face_x, face_z = positions[keys.index("face")]
        self.assertEqual((face_x, face_z), (columns[3], rows[1]))
        guard_x, guard_z = positions[keys.index("guard")]
        self.assertEqual((guard_x, guard_z), (columns[4], rows[1]))

    def test_looks_and_profile_colors_match(self):
        for key, *_ in office.STAFF:
            self.assertRegex(self.js, rf"\b{re.escape(key)}:\s*\{{ shirt:")
        color = re.search(r"\bface:\s*\{\s*shirt:\s*'([^']+)'", self.js).group(1)
        self.assertEqual(color.lower(), office.PROFILES["face"]["color"].lower())
        self.assertIn("face", self.js)
        self.assertRegex(self.js, r"const CALLABLE = \[[^\]]*'face'")

    def test_face_popup_has_stats_progress_call_and_labeling_link(self):
        for token in ("faceWorkHtml", "office-face-stats", "office-face-bar", "office-face-scanline",
                      "얼굴 · 그룹 현황", "data-open-face-labeling", "👥 인물 라벨링 열기", "openFaceLabeling",
                      "s.key === 'face'", "face_stats", "face_scan", "face_progress"):
            self.assertIn(token, self.js)
        # 전체 진행률 영역(완료/대상/남은 장수/%/ETA)과 이번 배치 구분 라벨
        for token in ("office-face-overall", "전체 진행", "이번 배치", "faceEtaText", "전체 완료!", "예상 "):
            self.assertIn(token, self.js)
        # 부르기 버튼은 관리자에게만 (office.js)
        self.assertIn("Boolean(window.dashboardAdminAuthenticated) && (s.state !== 'working' || Boolean(s.hold))", self.js)

    def test_face_eta_text_formats(self):
        import quickjs
        m = re.search(r"function faceEtaText\(seconds\)\s*\{.*?\n\}", self.js, flags=re.S)
        self.assertIsNotNone(m)
        ctx = quickjs.Context()
        ctx.eval(m.group(0) + "\nconst __eta = [faceEtaText(null), faceEtaText(undefined), faceEtaText(30),"
                           " faceEtaText(600), faceEtaText(3*3600 + 50*60), faceEtaText(2*3600),"
                           " faceEtaText(26*3600)];")
        out = json.loads(ctx.eval("JSON.stringify(__eta)"))
        self.assertEqual(out, ["", "", "곧 완료", "약 10분 남음", "약 3시간 50분 남음", "약 2시간 남음", "약 1일 2시간 남음"])
        # 대시보드 템플릿에 사진 관리 → 인물 라벨링 상자를 펼치는 함수가 있어야 합니다
        self.assertIn("function openFaceLabelingPage()", self.html)
        self.assertIn("openPhotoManagePage();", self.html)
        self.assertIn("photoFacesBox", self.html)
        self.assertIn("loadFacesPanel", self.html)

    def test_office_js_syntax_passes_esprima_and_quickjs(self):
        import esprima
        # esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣습니다
        check = self.js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(check)
        try:
            import quickjs
        except ImportError:
            quickjs = None
        if quickjs is not None:
            ctx = quickjs.Context()
            ctx.eval("function __officeSyntaxCheck() {\n" + self.js + "\n}")


if __name__ == "__main__":
    unittest.main()
