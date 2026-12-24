#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎙 아이폰 음성 메모 업로드 API 회귀 테스트

- 업로드 인증: Bearer PHONE_UPLOAD_TOKEN(아이폰 앱) 또는 로그인 세션(로컬 모드 포함), 없으면 401
- multipart 저장: 확장자 검증·100MB 상한·빈 파일·원자적 쓰기(.part 잔여물 없음)·YYYY-MM 폴더
- 같은 내용(SHA-256) 중복 업로드는 기존 항목을 돌려줌
- 목록(GET /api/voice/list)·스트리밍(GET /api/voice/<id>/audio, Range 206)·삭제(DELETE)·
  수동 재전사(POST /api/voice/<id>/transcribe)는 관리자 전용 — 비로그인 401 login_required, 비관리자 403 admin_required
- Whisper(photo_stt) 백그라운드 전사: 성공 done/transcript, 실패 failed — 업로드 자체는 항상 200
  · 수동 재전사는 사용자가 눌렀을 때만 돌고, 같은 녹음을 두 번 전사하면 409

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import io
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
import voice  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TOKEN = "0123456789abcdef-voice-token"


class VoiceApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.voice_root = Path(self.tmp.name) / "voice_notes"
        patchers = [
            mock.patch.object(voice, "VOICE_ROOT", self.voice_root),
            mock.patch.dict(os.environ, {
                "DASHBOARD_LOCAL_MODE": "0",
                "PHONE_UPLOAD_TOKEN": TOKEN,
                "DASHBOARD_VOICE_STT": "0",
            }),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = dashboard_app.app.test_client()

    # ---- 도우미 ----

    def login(self, role="user", username="viewer", user_id=2):
        admin = role == "admin"
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user_id"] = user_id
            sess["username"] = username
            sess["display_name"] = username
            sess["role"] = role
            sess["admin_authenticated"] = admin
            if admin:
                sess["admin_last_active"] = time.time()

    def logout(self):
        with self.client.session_transaction() as sess:
            sess.clear()

    def post_audio(self, content=b"fake-m4a-bytes", filename="voice.m4a", headers=None, **form):
        data = {"file": (io.BytesIO(content), filename)}
        data.update({k: str(v) for k, v in form.items()})
        return self.client.post("/api/voice/upload", data=data, content_type="multipart/form-data",
                                headers=headers or {})

    def bearer(self):
        return {"Authorization": f"Bearer {TOKEN}"}

    # ---- 업로드 인증 ----

    def test_upload_requires_bearer_token_or_login(self):
        resp = self.post_audio()
        self.assertEqual(resp.status_code, 401)
        self.assertIn("토큰", resp.get_json()["error"])

        resp = self.post_audio(headers={"Authorization": "Bearer wrong-token-0123456789"})
        self.assertEqual(resp.status_code, 401)

        resp = self.post_audio(headers=self.bearer())
        self.assertEqual(resp.status_code, 200)

        self.logout()
        self.login(role="user")
        resp = self.post_audio(filename="by-session.m4a")
        self.assertEqual(resp.status_code, 200)

    def test_upload_with_no_token_configured_returns_503(self):
        with mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": ""}):
            resp = self.post_audio()
        self.assertEqual(resp.status_code, 503)

    # ---- 저장·검증 ----

    def test_upload_saves_file_and_metadata_atomically(self):
        resp = self.post_audio(content=b"hello-voice", filename="2026-12-21 음성메모.m4a",
                               headers=self.bearer(), title="회의 메모", duration_sec="12.5",
                               recorded_at="2026-12-21T09:30:15+09:00")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "saved")
        entry = body["entry"]
        self.assertEqual(entry["title"], "회의 메모")
        self.assertEqual(entry["original_name"], "2026-12-21 음성메모.m4a")
        self.assertAlmostEqual(entry["duration_sec"], 12.5)
        self.assertEqual(entry["size_bytes"], len(b"hello-voice"))
        self.assertEqual(entry["stt_status"], "pending")
        self.assertEqual(entry["content_type"], "audio/mp4")
        self.assertTrue(entry["recorded_at"].startswith("2026-12-21T09:30:15"))

        folder = self.voice_root / "2026-12"
        files = list(folder.iterdir())
        self.assertEqual(len(files), 1, files)
        self.assertEqual(files[0].read_bytes(), b"hello-voice")
        self.assertTrue(files[0].name.endswith(".m4a"))
        self.assertFalse(any(p.name.startswith(".") for p in files))   # .part 잔여물 없음

        index = json.loads((self.voice_root / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index["items"]), 1)
        self.assertEqual(index["items"][0]["id"], entry["id"])
        self.assertFalse(any(p.name.endswith(".tmp") for p in self.voice_root.iterdir()))

    def test_upload_defaults_title_from_filename_and_accepts_mp3_wav_aac(self):
        for ext in (".mp3", ".wav", ".aac"):
            resp = self.post_audio(content=f"data-{ext}".encode(), filename=f"memo{ext}", headers=self.bearer())
            self.assertEqual(resp.status_code, 200, f"{ext}: {resp.get_data(as_text=True)}")
            self.assertEqual(resp.get_json()["entry"]["title"], "memo")
        resp = self.post_audio(filename="녹음 1.m4a", headers=self.bearer())
        self.assertEqual(resp.get_json()["entry"]["title"], "녹음 1")

    def test_upload_rejects_bad_extension_empty_file_and_oversize(self):
        resp = self.post_audio(filename="notes.txt", headers=self.bearer())
        self.assertEqual(resp.status_code, 400)
        resp = self.post_audio(content=b"", filename="empty.m4a", headers=self.bearer())
        self.assertEqual(resp.status_code, 400)
        with mock.patch.object(voice, "MAX_UPLOAD_BYTES", 8):
            resp = self.post_audio(content=b"0123456789", filename="big.m4a", headers=self.bearer())
        self.assertEqual(resp.status_code, 413)
        # 크기 초과로 남은 임시 파일이 없어야 합니다
        self.assertEqual(list(self.voice_root.rglob("*.part")), [])

    def test_upload_missing_file_field_returns_400(self):
        resp = self.client.post("/api/voice/upload", data={"title": "x"}, headers=self.bearer(),
                                content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)

    def test_duplicate_content_returns_existing_entry(self):
        first = self.post_audio(content=b"same-bytes", filename="a.m4a", headers=self.bearer()).get_json()
        second = self.post_audio(content=b"same-bytes", filename="b.m4a", headers=self.bearer())
        self.assertEqual(second.status_code, 200)
        body = second.get_json()
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(body["id"], first["id"])
        items = json.loads((self.voice_root / "index.json").read_text(encoding="utf-8"))["items"]
        self.assertEqual(len(items), 1)

    # ---- 목록·재생·삭제 ----

    def test_list_requires_login_and_returns_newest_first(self):
        self.post_audio(content=b"one", filename="one.m4a", headers=self.bearer(),
                        recorded_at="2026-12-20T08:00:00+09:00", title="어제")
        self.post_audio(content=b"two", filename="two.m4a", headers=self.bearer(),
                        recorded_at="2026-12-21T08:00:00+09:00", title="오늘")

        resp = self.client.get("/api/voice/list")
        self.assertEqual(resp.status_code, 401)   # 로그인 관문
        self.assertEqual(resp.get_json().get("code"), "login_required")

        # 로그인한 비관리자 — 개인 녹음이라 목록은 관리자 전용입니다
        self.login(role="user")
        resp = self.client.get("/api/voice/list")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

        self.login(role="admin", username="admin", user_id=1)
        resp = self.client.get("/api/voice/list")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["total"], 2)
        self.assertEqual([item["title"] for item in body["items"]], ["오늘", "어제"])
        for item in body["items"]:
            self.assertNotIn("path", item)
            for key in ("id", "filename", "title", "duration_sec", "size_bytes", "recorded_at",
                        "stt_status", "transcript"):
                self.assertIn(key, item)

    def test_audio_streams_with_range_support(self):
        entry = self.post_audio(content=b"0123456789", filename="clip.m4a", headers=self.bearer()).get_json()["entry"]
        resp = self.client.get(f"/api/voice/{entry['id']}/audio")
        self.assertEqual(resp.status_code, 401)   # 로그인 관문
        self.assertEqual(resp.get_json().get("code"), "login_required")

        self.login(role="user")
        resp = self.client.get(f"/api/voice/{entry['id']}/audio")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

        self.login(role="admin", username="admin", user_id=1)
        resp = self.client.get(f"/api/voice/{entry['id']}/audio")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"0123456789")
        self.assertEqual(resp.mimetype, "audio/mp4")
        resp.close()

        resp = self.client.get(f"/api/voice/{entry['id']}/audio", headers={"Range": "bytes=0-3"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.data, b"0123")
        resp.close()

        resp = self.client.get("/api/voice/nope/audio")
        self.assertEqual(resp.status_code, 404)

    def test_delete_is_admin_only_and_removes_file(self):
        entry = self.post_audio(content=b"delete-me", filename="del.m4a", headers=self.bearer()).get_json()["entry"]

        resp = self.client.delete(f"/api/voice/{entry['id']}")
        self.assertEqual(resp.status_code, 401)   # 비로그인
        self.assertEqual(resp.get_json().get("code"), "login_required")

        self.login(role="user")
        resp = self.client.delete(f"/api/voice/{entry['id']}")
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertEqual(data["code"], "admin_required")
        self.assertEqual(data["error"], ADMIN_ERROR)
        self.login(role="admin", username="admin", user_id=1)
        self.assertEqual(self.client.get("/api/voice/list").get_json()["count"], 1)

        resp = self.client.delete(f"/api/voice/{entry['id']}")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])
        self.assertEqual(self.client.get("/api/voice/list").get_json()["count"], 0)
        self.assertEqual(list(self.voice_root.rglob("*.m4a")), [])
        self.assertEqual(self.client.delete(f"/api/voice/{entry['id']}").status_code, 404)

    # ---- 수동 재전사 (관리자 전용) ----

    def test_manual_transcribe_is_admin_only(self):
        entry = self.post_audio(content=b"manual", filename="m.m4a", headers=self.bearer()).get_json()["entry"]
        resp = self.client.post(f"/api/voice/{entry['id']}/transcribe")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

        self.login(role="user")
        resp = self.client.post(f"/api/voice/{entry['id']}/transcribe")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json().get("code"), "admin_required")

        self.login(role="admin", username="admin", user_id=1)
        self.assertEqual(self.client.post("/api/voice/nope/transcribe").status_code, 404)

    def test_manual_transcribe_runs_whisper_on_demand_and_blocks_duplicate_run(self):
        import threading
        entry = self.post_audio(content=b"manual-ok", filename="m.m4a", headers=self.bearer()).get_json()["entry"]
        started, release = threading.Event(), threading.Event()
        raw = "00:00:00.000 --> 00:00:02.000 다시 전사한 글"

        def fake_transcribe(path):
            started.set()
            release.wait(3)
            return "다시 전사한 글", raw

        with mock.patch.object(voice, "transcribe_audio", side_effect=fake_transcribe):
            try:
                self.login(role="admin", username="admin", user_id=1)
                resp = self.client.post(f"/api/voice/{entry['id']}/transcribe")
                self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
                self.assertEqual(resp.get_json()["entry"]["stt_status"], "pending")
                self.assertTrue(started.wait(2))
                # 같은 녹음을 또 누르면 두 번 돌리지 않고 409
                again = self.client.post(f"/api/voice/{entry['id']}/transcribe")
                self.assertEqual(again.status_code, 409)
                self.assertEqual(again.get_json().get("code"), "transcribe_running")
            finally:
                release.set()
            done = self._wait_for_stt(entry["id"])
        self.assertEqual(done["stt_status"], "done")
        self.assertEqual(done["transcript"], "다시 전사한 글")
        self.assertIsNone(done["stt_error"])

    def test_manual_transcribe_failure_keeps_previous_transcript(self):
        with mock.patch.object(voice, "transcribe_audio", return_value=("처음 전사", "")):
            entry = self.post_audio(content=b"manual-fail", filename="m.m4a", headers=self.bearer()).get_json()["entry"]
            # 첫 전사는 자동 전사가 꺼져 있으므로(_STT=0) 직접 한 번 돌립니다
            self.login(role="admin", username="admin", user_id=1)
            self.assertEqual(self.client.post(f"/api/voice/{entry['id']}/transcribe").status_code, 200)
            first = self._wait_for_stt(entry["id"])
        self.assertEqual((first["stt_status"], first["transcript"]), ("done", "처음 전사"))
        with mock.patch.object(voice, "transcribe_audio", side_effect=RuntimeError("Whisper 꺼짐")):
            resp = self.client.post(f"/api/voice/{entry['id']}/transcribe")
            self.assertEqual(resp.status_code, 200)
            failed = self._wait_for_stt(entry["id"])
        self.assertEqual(failed["stt_status"], "failed")
        self.assertIn("Whisper 꺼짐", failed["stt_error"])
        self.assertEqual(failed["transcript"], "처음 전사")   # 실패해도 읽을 글이 남아 있습니다

    # ---- 백그라운드 Whisper 전사 ----

    def _wait_for_stt(self, voice_id, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            items = json.loads((self.voice_root / "index.json").read_text(encoding="utf-8"))["items"]
            entry = next(item for item in items if item["id"] == voice_id)
            if entry["stt_status"] != "pending":
                return entry
            time.sleep(0.02)
        return entry

    def test_background_stt_success_sets_done_and_plain_transcript(self):
        raw = "00:00:00.000 --> 00:00:02.000 안녕하세요\n00:00:02.000 --> 00:00:04.000 회의를 시작합니다"
        with mock.patch.dict(os.environ, {"DASHBOARD_VOICE_STT": "1"}), \
                mock.patch.object(voice, "transcribe_audio", return_value=("안녕하세요 회의를 시작합니다", raw)):
            entry = self.post_audio(content=b"stt-ok", filename="stt.m4a", headers=self.bearer()).get_json()["entry"]
            done = self._wait_for_stt(entry["id"])
        self.assertEqual(done["stt_status"], "done")
        self.assertEqual(done["transcript"], "안녕하세요 회의를 시작합니다")
        self.assertIsNone(done["stt_error"])

        self.login(role="admin", username="admin", user_id=1)
        listed = self.client.get("/api/voice/list").get_json()["items"][0]
        self.assertEqual(listed["transcript"], "안녕하세요 회의를 시작합니다")

    def test_background_stt_failure_keeps_upload_and_marks_failed(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_VOICE_STT": "1"}), \
                mock.patch.object(voice, "transcribe_audio", side_effect=RuntimeError("LLM 꺼짐")):
            resp = self.post_audio(content=b"stt-fail", filename="stt.m4a", headers=self.bearer())
            self.assertEqual(resp.status_code, 200)
            entry = resp.get_json()["entry"]
            failed = self._wait_for_stt(entry["id"])
        self.assertEqual(failed["stt_status"], "failed")
        self.assertIn("LLM 꺼짐", failed["stt_error"])
        self.assertEqual(len(list(self.voice_root.rglob("*.m4a"))), 1)   # 음성 파일은 안전하게 남아 있음

    def test_plain_transcript_strips_timestamps(self):
        raw = "00:00:01.000 --> 00:00:02.500 첫째 줄\n00:00:02.500 --> 00:00:03.000 둘째 줄"
        self.assertEqual(voice._plain_transcript(raw), "첫째 줄 둘째 줄")
        self.assertEqual(voice._plain_transcript(""), "")


if __name__ == "__main__":
    unittest.main()
