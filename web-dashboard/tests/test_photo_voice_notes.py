#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎤 사진 뷰어 음성 메모(녹음·재생·수동 STT) 회귀 테스트

- photo_index.db 자동 마이그레이션: photo_voice_notes 표 + idx_photo_voice_notes_sha256 인덱스
- GET  /api/photos/<id>/voice — 목록 (로그인 + 사진 열람 권한)
- POST /api/photos/<id>/voice — 업로드 (관리자, 15MB·확장자/MIME 화이트리스트, UUID 파일명, 경로 탈출 차단)
  · 업로드·목록·재생은 절대 STT(photo_stt)·Wake-on-LAN 을 부르지 않습니다.
- GET  /api/photos/<id>/voice/<voice_id>/audio — Range 스트리밍 (같은 사진 sha256 소유권)
- POST /api/photos/<id>/voice/<voice_id>/transcribe — 사용자가 눌렀을 때만 photo_stt 실행 (성공/실패)
- DELETE /api/photos/<id>/voice/<voice_id> — DB 행 + 파일 삭제 (관리자)
- 사진 내용(sha256) 기준이라 photo_id 가 바뀌어도·파일이 옮겨져도 음성 메모가 따라옵니다.
- photo_history voice_added / voice_transcribed / voice_deleted 기록.
- CSRF(같은 출처) 검증은 전역 미들웨어가 막습니다 (cross-site → 403 csrf_failed).
- dashboard.html: 🎤 녹음 버튼·MediaRecorder/getUserMedia·⏹️ 저장·취소·📝 텍스트로 변환·➕ 설명에 넣기·🗑️ UI.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_voice_notes.py' -v
"""

import hashlib
import io
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-24"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoVoiceSchemaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"

    def test_new_db_has_voice_table_and_index(self):
        conn = pix.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertIn("photo_voice_notes", tables)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_voice_notes_sha256", indexes)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(photo_voice_notes)")]
            for col in ("id", "sha256", "filename", "mime", "size_bytes", "duration_sec", "transcript",
                        "stt_status", "stt_error", "created_by", "created_at"):
                self.assertIn(col, cols)
            self.assertIn("photo_voice_notes", pix.SCHEMA_REQUIRED_TABLES)
            self.assertIn("photo_voice_notes", photos.SCHEMA_REQUIRED_TABLES)
        finally:
            conn.close()

    def test_old_db_without_voice_table_is_migrated(self):
        conn = pix.connect(self.db_path)
        conn.execute("DROP TABLE photo_voice_notes")
        conn.execute("DROP INDEX IF EXISTS idx_photo_voice_notes_sha256")
        conn.commit()
        conn.close()
        conn = pix.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("photo_voice_notes", tables)
            self.assertIn("idx_photo_voice_notes_sha256", indexes)
        finally:
            conn.close()

    def test_history_labels_for_voice_events(self):
        for event in ("voice_added", "voice_transcribed", "voice_deleted"):
            self.assertIn(event, pix.PHOTO_HISTORY_LABELS)
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["voice_added"][1], "🎤")
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["voice_deleted"][1], "🗑")


class PhotoVoiceApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.voice_root = Path(self.tmp.name) / "photo_voice_notes"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.ssd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        photos._schema_ready.clear()
        self.addCleanup(photos._schema_ready.clear)

        # 업로드·목록·재생이 STT·WoL 을 절대 부르지 않는지 감시 — 기본은 부르면 실패
        self.stt_load = mock.Mock(side_effect=AssertionError("STT 가 불렸습니다"))
        self.stt_transcribe = mock.Mock(side_effect=AssertionError("STT 가 불렸습니다"))
        self.wake = mock.Mock(side_effect=AssertionError("WoL 이 불렸습니다"))
        patchers = [
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(photos, "PHOTO_VOICE_ROOT", self.voice_root),
            mock.patch.object(photos.photo_stt, "load_stt_config", self.stt_load),
            mock.patch.object(photos.photo_stt, "transcribe", self.stt_transcribe),
            mock.patch.object(photo_ai, "wake_llm_pc", self.wake),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self._n = 0

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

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

    def add_photo(self, *, sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"voice-test-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', 'image', ?, ?)", (sha, f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            rel = f"2026/12/IMG_{pid}.JPG"
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, rel, rel.rsplit("/", 1)[-1]))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                conn.execute("INSERT INTO photo_flags (sha256, hidden, updated_at) VALUES (?, 1, ?)", (sha, pix.now_iso()))
            conn.commit()
            return {"id": pid, "sha256": sha, "rel": rel}
        finally:
            conn.close()

    def upload(self, photo_id, content=b"voice-bytes", filename="memo.webm", content_type="audio/webm", **form):
        data = {"file": (io.BytesIO(content), filename, content_type)}
        data.update({k: str(v) for k, v in form.items()})
        return self.call("post", f"/api/photos/{photo_id}/voice", data=data, content_type="multipart/form-data")

    def db_row(self, voice_id):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM photo_voice_notes WHERE id = ?", (voice_id,)).fetchone()
        finally:
            conn.close()

    def history_events(self, photo_id):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute("SELECT * FROM photo_history WHERE photo_id = ? ORDER BY id", (photo_id,)).fetchall()
        finally:
            conn.close()

    # ---- 스키마·권한 ----

    def test_upload_requires_login_and_admin(self):
        p = self.add_photo()
        logout(self.client)
        resp = self.upload(p["id"])
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        resp = self.upload(p["id"])
        self.assertEqual(resp.status_code, 403)
        body = resp.get_json()
        self.assertEqual(body["code"], "admin_required")
        self.assertEqual(body["error"], ADMIN_ERROR)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice").get_json()["count"], 0)

    # ---- 업로드·목록 ----

    def test_upload_saves_file_and_lists_for_any_logged_in_viewer(self):
        p = self.add_photo()
        self.make_admin()
        resp = self.upload(p["id"], content=b"voice-bytes-123", filename=" memo.webm ", content_type="audio/webm",
                           duration_sec="12.5")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["count"], 1)
        v = body["voice"]
        self.assertEqual(v["mime"], "audio/webm")
        self.assertEqual(v["size_bytes"], len(b"voice-bytes-123"))
        self.assertAlmostEqual(v["duration_sec"], 12.5)
        self.assertEqual(v["stt_status"], "none")
        self.assertIsNone(v["transcript"])
        self.assertIsNone(v["stt_error"])
        self.assertEqual(v["created_by"], "tester")
        self.assertEqual(v["audio_url"], f"/api/photos/{p['id']}/voice/{v['id']}/audio")

        # 파일: .runtime/photo_voice_notes/<sha256>/<uuid>.webm (UUID+확장자만), .part 잔여물 없음
        folder = self.voice_root / p["sha256"]
        files = list(folder.iterdir())
        self.assertEqual(len(files), 1, files)
        self.assertRegex(files[0].name, r"^[0-9a-f]{32}\.webm$")
        self.assertEqual(files[0].read_bytes(), b"voice-bytes-123")
        row = self.db_row(v["id"])
        self.assertEqual(row["sha256"], p["sha256"])
        self.assertEqual(row["filename"], files[0].name)
        self.assertNotIn("filename", v)   # 응답에 내부 파일명은 노출하지 않음

        # 목록: 일반 로그인 사용자도 재생할 수 있게 목록을 받습니다
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/{p['id']}/voice")
        self.assertEqual(resp.status_code, 200)
        listed = resp.get_json()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["notes"][0]["id"], v["id"])
        self.assertEqual(listed["sha256"], p["sha256"])

    def test_upload_rejects_bad_extension_mime_empty_and_oversize(self):
        p = self.add_photo()
        self.make_admin()
        self.assertEqual(self.upload(p["id"], filename="notes.txt", content_type="text/plain").status_code, 400)
        self.assertEqual(self.upload(p["id"], filename="memo.webm", content_type="application/pdf").status_code, 400)
        self.assertEqual(self.upload(p["id"], content=b"", filename="empty.webm").status_code, 400)
        with mock.patch.object(photos, "PHOTO_VOICE_MAX_BYTES", 8):
            resp = self.upload(p["id"], content=b"0123456789", filename="big.webm")
        self.assertEqual(resp.status_code, 413)
        # 잘못된 업로드가 파일을 남기지 않아야 합니다
        self.assertEqual([x for x in self.voice_root.rglob("*") if x.is_file()], [])
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice").get_json()["count"], 0)

    def test_upload_accepts_whitelisted_extensions(self):
        p = self.add_photo()
        self.make_admin()
        for ext, mime in ((".m4a", "audio/mp4"), (".mp4", "audio/mp4"), (".ogg", "audio/ogg"),
                          (".wav", "audio/wav"), (".mp3", "audio/mpeg")):
            resp = self.upload(p["id"], filename=f"memo{ext}", content_type=mime, content=b"data")
            self.assertEqual(resp.status_code, 200, f"{ext}: {resp.get_data(as_text=True)}")
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice").get_json()["count"], 5)

    def test_upload_never_calls_stt_or_wol(self):
        p = self.add_photo()
        self.make_admin()
        resp = self.upload(p["id"])
        self.assertEqual(resp.status_code, 200)
        self.stt_load.assert_not_called()
        self.stt_transcribe.assert_not_called()
        self.wake.assert_not_called()
        # 목록·재생도 마찬가지
        self.call("get", f"/api/photos/{p['id']}/voice").get_json()
        self.stt_load.assert_not_called()
        self.stt_transcribe.assert_not_called()
        self.wake.assert_not_called()

    def test_safe_filename_and_path_traversal_blocked(self):
        p = self.add_photo()
        self.make_admin()
        resp = self.upload(p["id"], filename="../../etc/evil.webm")
        self.assertEqual(resp.status_code, 200)
        v = resp.get_json()["voice"]
        row = self.db_row(v["id"])
        self.assertRegex(row["filename"], r"^[0-9a-f]{32}\.webm$")
        self.assertTrue((self.voice_root / p["sha256"] / row["filename"]).is_file())

        # DB 파일명이 악의적으로 바뀌어도 저장소 밖 파일을 읽거나 지우지 않습니다
        outside = Path(self.tmp.name) / "outside.wav"
        outside.write_bytes(b"secret")
        conn = pix.connect(self.db_path)
        conn.execute("UPDATE photo_voice_notes SET filename = ? WHERE id = ?", ("../../outside.wav", v["id"]))
        conn.commit()
        conn.close()
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice/{v['id']}/audio").status_code, 404)
        self.assertEqual(self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}").status_code, 200)
        self.assertTrue(outside.is_file())   # 저장소 밖 파일은 그대로

    # ---- 재생·권한 ----

    def test_audio_streams_with_range_and_checks_ownership(self):
        p = self.add_photo()
        other = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"], content=b"0123456789", filename="clip.m4a", content_type="audio/mp4").get_json()["voice"]

        logout(self.client)
        resp = self.call("get", f"/api/photos/{p['id']}/voice/{v['id']}/audio")
        self.assertEqual(resp.status_code, 401)

        login_viewer(self.client)
        resp = self.call("get", f"/api/photos/{p['id']}/voice/{v['id']}/audio")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"0123456789")
        self.assertEqual(resp.mimetype, "audio/mp4")
        resp.close()

        resp = self.call("get", f"/api/photos/{p['id']}/voice/{v['id']}/audio", headers={"Range": "bytes=0-3"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.data, b"0123")
        resp.close()

        # 다른 사진(다른 sha256)으로는 이 음성에 접근할 수 없습니다
        self.assertEqual(self.call("get", f"/api/photos/{other['id']}/voice/{v['id']}/audio").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{other['id']}/voice/{v['id']}/audio").get_json()["error"],
                         "음성 메모를 찾을 수 없습니다")
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice/99999/audio").status_code, 404)
        logout(self.client)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice").status_code, 401)

    def test_voice_list_follows_photo_visibility(self):
        sens = self.add_photo(sensitive=True)
        hidden = self.add_photo(hidden=True)
        self.make_admin()
        self.assertEqual(self.upload(sens["id"]).status_code, 200)
        self.assertEqual(self.upload(hidden["id"]).status_code, 200)

        # 비관리자: 민감·숨김 사진은 404 (목록·재생 모두)
        self.make_admin(False)
        self.assertEqual(self.call("get", f"/api/photos/{sens['id']}/voice").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{hidden['id']}/voice").status_code, 404)
        vid = self.call("get", f"/api/photos/{sens['id']}/voice?show_sensitive=1").status_code
        self.assertEqual(vid, 404)   # 비관리자는 show_sensitive=1 도 404

        # 관리자: 민감 사진은 show_sensitive=1 일 때만, 숨김 사진은 그냥
        self.make_admin()
        self.assertEqual(self.call("get", f"/api/photos/{sens['id']}/voice").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{sens['id']}/voice?show_sensitive=1").status_code, 200)
        self.assertEqual(self.call("get", f"/api/photos/{hidden['id']}/voice").status_code, 200)
        v = self.call("get", f"/api/photos/{sens['id']}/voice?show_sensitive=1").get_json()["notes"][0]
        self.assertEqual(self.call("get", f"/api/photos/{sens['id']}/voice/{v['id']}/audio").status_code, 404)
        resp = self.call("get", f"/api/photos/{sens['id']}/voice/{v['id']}/audio?show_sensitive=1")
        self.assertEqual(resp.status_code, 200)
        resp.close()

    # ---- sha256 연속성·히스토리 ----

    def test_voice_note_follows_sha256_when_photo_id_or_path_changes(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"]).get_json()["voice"]
        conn = pix.connect(self.db_path)
        conn.execute("UPDATE photo_files SET rel_path = ?, file_name = ?, missing = 0 WHERE photo_id = ?",
                     ("moved/renamed.webm", "renamed.webm", p["id"]))
        conn.execute("UPDATE photos SET id = 4242 WHERE id = ?", (p["id"],))
        conn.execute("UPDATE photo_files SET photo_id = 4242 WHERE photo_id = ?", (p["id"],))
        conn.commit()
        conn.close()
        notes = self.call("get", "/api/photos/4242/voice").get_json()
        self.assertEqual(notes["count"], 1)
        self.assertEqual(notes["notes"][0]["id"], v["id"])
        resp = self.call("get", f"/api/photos/4242/voice/{v['id']}/audio")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"voice-bytes")
        resp.close()

    def test_history_records_voice_added_transcribed_deleted_with_sha256(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"], duration_sec="3").get_json()["voice"]
        events = self.history_events(p["id"])
        self.assertEqual([e["event_type"] for e in events], ["voice_added"])
        self.assertEqual(events[0]["sha256"], p["sha256"])

        self.stt_load.side_effect = None
        self.stt_transcribe.side_effect = None
        self.stt_load.return_value = {"stt_model": "whisper", "timeout": 60, "stt_language": "ko"}
        self.stt_transcribe.return_value = "00:00:00.000 --> 00:00:01.000 안녕하세요"
        self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe")
        self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}")
        events = self.history_events(p["id"])
        self.assertEqual([e["event_type"] for e in events], ["voice_added", "voice_transcribed", "voice_deleted"])
        self.assertTrue(all(e["sha256"] == p["sha256"] for e in events))

    # ---- 텍스트 변환 (수동) ----

    def test_transcribe_requires_admin_and_does_not_call_stt(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"]).get_json()["voice"]
        self.make_admin(False)
        resp = self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.stt_transcribe.assert_not_called()
        self.wake.assert_not_called()

    def test_transcribe_success_stores_plain_transcript(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"], duration_sec="4.2").get_json()["voice"]
        self.stt_load.side_effect = None
        self.stt_transcribe.side_effect = None
        self.stt_load.return_value = {"stt_model": "whisper-large-v3-turbo", "timeout": 60, "stt_language": "ko"}
        self.stt_transcribe.return_value = "00:00:00.000 --> 00:00:02.000 안녕하세요\n00:00:02.000 --> 00:00:04.000 회의를 시작합니다"
        resp = self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["voice"]["transcript"], "안녕하세요 회의를 시작합니다")
        self.assertEqual(body["voice"]["stt_status"], "done")
        self.assertIsNone(body["voice"]["stt_error"])
        row = self.db_row(v["id"])
        self.assertEqual(row["transcript"], "안녕하세요 회의를 시작합니다")
        self.assertEqual(row["stt_status"], "done")
        # photo_stt 에 파일 경로와 안전 타임아웃을 넘겨 호출합니다
        called = self.stt_transcribe.call_args
        self.assertEqual(called.args[1], str(self.voice_root / p["sha256"] / row["filename"]))
        self.assertEqual(called.kwargs.get("timeout"), photos.PHOTO_VOICE_STT_TIMEOUT)
        # 다시 조회해도 유지됩니다
        listed = self.call("get", f"/api/photos/{p['id']}/voice").get_json()["notes"][0]
        self.assertEqual(listed["transcript"], "안녕하세요 회의를 시작합니다")
        self.assertEqual(listed["stt_status"], "done")

    def test_transcribe_failure_marks_error_and_keeps_file(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"]).get_json()["voice"]
        self.stt_load.side_effect = None
        self.stt_transcribe.side_effect = RuntimeError("LLM 꺼짐")
        resp = self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe")
        self.assertEqual(resp.status_code, 502)
        body = resp.get_json()
        self.assertIn("텍스트로 변환하지 못했습니다", body["error"])
        row = self.db_row(v["id"])
        self.assertEqual(row["stt_status"], "error")
        self.assertIn("RuntimeError: LLM 꺼짐", row["stt_error"])
        self.assertIsNone(row["transcript"])
        self.assertTrue((self.voice_root / p["sha256"] / row["filename"]).is_file())
        listed = self.call("get", f"/api/photos/{p['id']}/voice").get_json()["notes"][0]
        self.assertEqual(listed["stt_status"], "error")
        self.assertIn("LLM 꺼짐", listed["stt_error"])

    def test_transcribe_missing_voice_or_file_returns_404(self):
        p = self.add_photo()
        self.make_admin()
        self.assertEqual(self.call("post", f"/api/photos/{p['id']}/voice/999/transcribe").status_code, 404)
        v = self.upload(p["id"]).get_json()["voice"]
        row = self.db_row(v["id"])
        (self.voice_root / p["sha256"] / row["filename"]).unlink()
        resp = self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe")
        self.assertEqual(resp.status_code, 404)
        self.stt_transcribe.assert_not_called()

    def test_plain_voice_transcript_strips_timestamps(self):
        raw = "00:00:01.000 --> 00:00:02.500 첫째 줄\n00:00:02.500 --> 00:00:03.000 둘째 줄"
        self.assertEqual(photos._plain_voice_transcript(raw), "첫째 줄 둘째 줄")
        self.assertEqual(photos._plain_voice_transcript(""), "")
        self.assertEqual(photos._plain_voice_transcript("그냥 한 줄"), "그냥 한 줄")

    # ---- 삭제 ----

    def test_delete_is_admin_only_and_removes_row_and_file(self):
        p = self.add_photo()
        self.make_admin()
        v = self.upload(p["id"]).get_json()["voice"]
        row = self.db_row(v["id"])
        path = self.voice_root / p["sha256"] / row["filename"]
        self.assertTrue(path.is_file())

        self.make_admin(False)
        resp = self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertTrue(path.is_file())
        self.assertIsNotNone(self.db_row(v["id"]))

        self.make_admin()
        resp = self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["count"], 0)
        self.assertIsNone(self.db_row(v["id"]))
        self.assertFalse(path.exists())
        self.assertEqual(self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}").status_code, 404)

    # ---- CSRF ----

    def test_csrf_blocks_cross_site_upload_and_delete(self):
        p = self.add_photo()
        self.make_admin()
        resp = self.client.post(
            f"/api/photos/{p['id']}/voice",
            data={"file": (io.BytesIO(b"x"), "memo.webm", "audio/webm")},
            content_type="multipart/form-data",
            headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example",
                     "Host": "localhost"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/voice").get_json()["count"], 0)

        # 같은 출처(same-origin)는 통과합니다
        resp = self.call("post", f"/api/photos/{p['id']}/voice",
                         data={"file": (io.BytesIO(b"ok"), "memo.webm", "audio/webm")},
                         content_type="multipart/form-data", headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(resp.status_code, 200)
        v = resp.get_json()["voice"]

        resp = self.call("delete", f"/api/photos/{p['id']}/voice/{v['id']}",
                         headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        self.assertIsNotNone(self.db_row(v["id"]))

        resp = self.call("post", f"/api/photos/{p['id']}/voice/{v['id']}/transcribe",
                         headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "csrf_failed")
        self.stt_transcribe.assert_not_called()


class PhotoVoiceUiTest(unittest.TestCase):
    def test_dashboard_has_voice_ui_wiring(self):
        for needle in (
            "photoVoiceBoxHtml(d.id)",
            "loadViewerVoice(id, token)",
            "🎤 녹음",
            "⏹️ 저장",
            "취소",
            "📝 텍스트로 변환",
            "➕ 설명에 넣기",
            "🗑️",
            "MediaRecorder",
            "getUserMedia",
            "pickPhotoVoiceMime",
            "audio/webm;codecs=opus",
            "audio/mp4",
            '<audio controls preload="metadata"',
            "photoVoiceAudioUrl",
            "startPhotoVoiceRecording",
            "stopPhotoVoiceRecording",
            "transcribePhotoVoice",
            "deletePhotoVoice",
            "appendPhotoVoiceToNote",
            "confirm('이 음성 메모를 삭제할까요?",
            "Wake-on-LAN으로 깨우며",
            "cancelPhotoVoiceOnLeave",
            "formatVoiceClock",
        ):
            self.assertIn(needle, TEMPLATE, needle)
        # 설명칸(photoNotesBox) 근처에 음성 메모 상자가 들어갑니다
        viewer = _fn("openPhotoViewer")
        self.assertIn("photoNotesHtml(photoState.viewerNotes) + photoVoiceBoxHtml(d.id)", viewer)
        # 업로드는 multipart FormData (Content-Type 헤더를 직접 지정하지 않음)
        finish = _fn("finishPhotoVoiceRecording")
        self.assertIn("new FormData()", finish)
        self.assertIn("form.append('file'", finish)
        self.assertIn("adminSend(`/api/photos/${rec.photoId}/voice`", finish)
        # 수동 변환은 확인 창을 거쳐 POST .../transcribe
        transcribe = _fn("transcribePhotoVoice")
        self.assertIn("/voice/${voiceId}/transcribe", transcribe)
        self.assertIn("confirm(", transcribe)
        delete = _fn("deletePhotoVoice")
        self.assertIn("method: 'DELETE'", delete)
        # 라이트/다크 테마 토큰 사용
        self.assertIn(".photo-voice { border: 1px solid var(--border)", TEMPLATE)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_voice_item_html_renders_audio_and_actions(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoSensitiveOn = function () { return false; };")
        ctx.eval("var photoState = { admin: true, viewerVoice: { id: 5, notes: [], busy: '', notice: '' } };")
        for name in ("photoVoiceAudioUrl", "formatVoiceClock", "formatVoiceWhen", "photoVoiceItemHtml"):
            ctx.eval(_fn(name))
        html = ctx.eval("photoVoiceItemHtml(5, {id: 11, mime: 'audio/webm', size_bytes: 2048, duration_sec: 65, "
                        "transcript: null, stt_status: 'none', stt_error: null, created_by: 'tester', "
                        "created_at: '2026-12-24T12:00:00+00:00'})")
        self.assertIn('/api/photos/5/voice/11/audio', html)
        self.assertIn('<audio controls preload="metadata"', html)
        self.assertIn("1:05", html)
        self.assertIn("2KB", html)
        self.assertIn("📝 텍스트로 변환", html)
        self.assertIn("transcribePhotoVoice(11)", html)
        self.assertIn("deletePhotoVoice(11)", html)
        self.assertNotIn("➕ 설명에 넣기", html)

        done = ctx.eval("photoVoiceItemHtml(5, {id: 12, mime: 'audio/mp4', size_bytes: 512, duration_sec: 5, "
                        "transcript: '가족 여행 얘기', stt_status: 'done', stt_error: null, created_by: 'tester', "
                        "created_at: '2026-12-24T12:00:00+00:00'})")
        self.assertIn("photo-voice-transcript", done)
        self.assertIn("가족 여행 얘기", done)
        self.assertIn("➕ 설명에 넣기", done)
        self.assertIn("appendPhotoVoiceToNote(12)", done)
        self.assertNotIn("📝 텍스트로 변환", done)

        failed = ctx.eval("photoVoiceItemHtml(5, {id: 13, mime: 'audio/mp4', size_bytes: 512, duration_sec: 5, "
                          "transcript: null, stt_status: 'error', stt_error: 'RuntimeError: LLM 꺼짐', "
                          "created_by: 'tester', created_at: '2026-12-24T12:00:00+00:00'})")
        self.assertIn("변환 실패: RuntimeError: LLM 꺼짐", failed)
        self.assertIn("📝 텍스트로 변환", failed)


if __name__ == "__main__":
    unittest.main()
