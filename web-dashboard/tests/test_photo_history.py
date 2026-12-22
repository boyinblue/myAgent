#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🕒 사진별 상세 히스토리 (photo_history) 회귀 테스트

- photo_index.db 자동 마이그레이션: 새 DB·예전 DB 모두 photo_history 표와
  idx_photo_history_photo_id(photo_id, created_at DESC) 인덱스가 생깁니다.
- 공용 헬퍼 record_photo_history(conn, photo_id, event_type, *, actor, model, detail) — 실패해도 본 작업을 깨지 않습니다.
- 기록 지점: 등록/스캔(index_file) · 회전 · 촬영일 수정 · 메모/제목 수정 · 태그 수정 · 민감/숨김 ·
  AI 분석(model 필수) · 얼굴 인식 스캔(모델: PC GPU · buffalo_l / Pi CPU · buffalo_l) · 인물 이름/제외.
- GET /api/photos/<id>/history — 상세보기와 같은 권한(로그인·민감 show_sensitive·숨김·허용 태그) 적용, 최신순 반환.
- dashboard.html: 접을 수 있는 '🕒 이 사진의 기록' 섹션과 타임라인 렌더 코드.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_history.py' -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _make_png(path: Path, color=(30, 120, 210)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), color).save(path, "PNG")


class PhotoHistorySchemaTest(unittest.TestCase):
    """표·인덱스 자동 생성/마이그레이션과 공용 헬퍼."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"

    def test_new_db_has_photo_history_table_and_index(self):
        conn = pix.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertIn("photo_history", tables)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_history_photo_id", indexes)
            self.assertIn("photo_history", pix.SCHEMA_REQUIRED_TABLES)
            self.assertIn("photo_history", photos.SCHEMA_REQUIRED_TABLES)
        finally:
            conn.close()

    def test_old_db_without_table_is_migrated(self):
        conn = pix.connect(self.db_path)
        conn.execute("DROP TABLE photo_history")
        conn.commit()
        conn.close()
        conn = pix.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertIn("photo_history", tables)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertIn("idx_photo_history_photo_id", indexes)
        finally:
            conn.close()

    def test_record_and_list_newest_first_with_labels(self):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (7, 'abc', 't')")
            self.assertTrue(pix.record_photo_history(conn, 7, "registered", actor="스캔", detail="SSD:a.jpg",
                                                     created_at=1000.0))
            self.assertTrue(pix.record_photo_history(conn, 7, "ai_analyzed", actor="AI", model="gemma3:4b",
                                                     detail="설명·태그 갱신", created_at=2000.0))
            conn.commit()
            events = pix.list_photo_history(conn, 7)
            self.assertEqual([e["event_type"] for e in events], ["ai_analyzed", "registered"])
            first = events[0]
            self.assertEqual(first["label"], "AI 분석")
            self.assertEqual(first["model"], "gemma3:4b")
            self.assertEqual(first["actor"], "AI")
            self.assertAlmostEqual(first["ts"], 2000.0)
            self.assertRegex(first["ts_text"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
            self.assertEqual(events[1]["label"], "등록")
            # 다른 사진의 기록은 섞이지 않습니다
            self.assertEqual(pix.list_photo_history(conn, 8), [])
        finally:
            conn.close()

    def test_helper_never_breaks_caller(self):
        conn = pix.connect(self.db_path)
        try:
            self.assertFalse(pix.record_photo_history(conn, None, "registered"))
            conn.close()
            # 닫힌 연결이어도 예외를 던지지 않고 False
            self.assertFalse(pix.record_photo_history(conn, 1, "rotated", detail="x"))
        finally:
            pass

    def test_record_by_sha_and_broken_table_is_safe(self):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (3, 'sha-3', 't')")
            self.assertTrue(pix.record_photo_history_by_sha(conn, "sha-3", "face_scanned", model="PC GPU · buffalo_l"))
            self.assertFalse(pix.record_photo_history_by_sha(conn, "nope", "face_scanned"))
            conn.commit()
            self.assertEqual(len(pix.list_photo_history(conn, 3)), 1)
            # 표가 없어도 list 는 빈 목록 (본 작업을 깨지 않음)
            conn.execute("DROP TABLE photo_history")
            self.assertEqual(pix.list_photo_history(conn, 3), [])
            self.assertFalse(pix.record_photo_history(conn, 3, "rotated"))
        finally:
            conn.close()


class PhotoHistoryRecordingTest(unittest.TestCase):
    """앞으로 일어나는 이벤트가 기록되는지 — index_file · AI 분석 · 얼굴 인식 · 인물 이름."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def events(self, photo_id):
        return pix.list_photo_history(self.conn, photo_id)

    def test_index_file_records_registered_and_scanned(self):
        media = self.root / "media"
        first = media / "2026" / "01" / "IMG_0001.png"
        _make_png(first, (10, 20, 30))
        cfg = {"fill_exif_dates": False}
        m = {"name": "SSD", "path": str(media)}
        from collections import defaultdict
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, cfg, m, media, 1, first, prev=None, stats=stats)
        self.assertIsNotNone(pid)
        ev = self.events(pid)
        self.assertEqual(ev[0]["event_type"], "registered")
        self.assertEqual(ev[0]["label"], "등록")
        self.assertIn("IMG_0001.png", ev[0]["detail"])
        # 같은 사진이 다른 위치에서도 발견되면 '스캔' 기록
        copy = media / "2026" / "02" / "COPY_0001.png"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(first.read_bytes())
        pid2 = pix.index_file(self.conn, cfg, m, media, 1, copy, prev=None, stats=defaultdict(int))
        self.assertEqual(pid2, pid)
        kinds = [e["event_type"] for e in pix.list_photo_history(self.conn, pid)]
        self.assertIn("scanned", kinds)
        self.assertIn("등록", [e["label"] for e in pix.list_photo_history(self.conn, pid) if e["event_type"] == "registered"])

    def test_index_file_actor_is_recorded(self):
        media = self.root / "media"
        p = media / "2026" / "03" / "UPLOAD.png"
        _make_png(p, (200, 20, 30))
        m = {"name": "SSD", "path": str(media)}
        from collections import defaultdict
        pid = pix.index_file(self.conn, {"fill_exif_dates": False}, m, media, 1, p,
                             prev=None, stats=defaultdict(int), actor="iPhone 업로드")
        self.assertEqual(self.events(pid)[0]["actor"], "iPhone 업로드")

    def test_ai_analysis_records_model_and_auto_tags(self):
        self.conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (11, 'sha-ai', 't')")
        self.conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                          "VALUES (11, 1, '2026/IMG.png', 'IMG.png', 0)")
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        self.conn.commit()
        photo_ai.save_result(self.conn, "sha-ai", "gemma3:4b", {
            "caption": "공원에서 노는 아이들", "text": "", "raw": "{}",
            "tags": ["공원", "아이"], "sensitive": False,
        }, photo_id=11)
        ev = self.events(11)
        kinds = [e["event_type"] for e in ev]
        self.assertIn("ai_analyzed", kinds)
        self.assertIn("auto_tagged", kinds)
        ai = [e for e in ev if e["event_type"] == "ai_analyzed"][0]
        self.assertEqual(ai["model"], "gemma3:4b")
        self.assertEqual(ai["actor"], "AI")
        tag_ev = [e for e in ev if e["event_type"] == "auto_tagged"][0]
        self.assertIn("#공원", tag_ev["detail"])
        self.assertEqual(tag_ev["model"], "gemma3:4b")

    def test_face_scan_records_model_and_count(self):
        self.conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (12, 'sha-face', 't')")
        self.conn.commit()
        faces = [{"bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": [1.0, 0.0]},
                 {"bbox": [0.5, 0.5, 0.2, 0.2], "score": 0.8, "embedding": [0.0, 1.0]}]
        res = pf.store_detected_faces(self.conn, "sha-face", faces)
        self.assertEqual(res["stored"], 2)
        # scan_faces·rescan_photo 가 얼굴 저장 뒤 남기는 이력 (검출된 얼굴 수 · 엔진/모델)
        pf._record_face_scan_history(self.conn, "sha-face", res["stored"], res["matched"], pf.REMOTE_ENGINE)
        ev = self.events(12)
        scan = [e for e in ev if e["event_type"] == "face_scanned"][0]
        self.assertEqual(scan["model"], "PC GPU · buffalo_l")
        self.assertIn("얼굴 2개", scan["detail"])
        self.assertEqual(scan["label"], "얼굴 인식")
        # Pi CPU 폴백은 그 모델명으로 기록됩니다
        pf._record_face_scan_history(self.conn, "sha-face", 1, 1, pf.LOCAL_ENGINE)
        latest = [e for e in self.events(12) if e["event_type"] == "face_scanned"][0]
        self.assertEqual(latest["model"], "Pi CPU · buffalo_l")
        self.assertIn("자동 일치 1", latest["detail"])

    def test_face_model_labels(self):
        self.assertEqual(pf.face_history_model(pf.REMOTE_ENGINE), "PC GPU · buffalo_l")
        self.assertEqual(pf.face_history_model(pf.LOCAL_ENGINE), "Pi CPU · buffalo_l")
        self.assertEqual(pf.face_history_model(pf.PARALLEL_ENGINE), "PC GPU + Pi CPU · buffalo_l")

    def test_face_label_and_exclude_are_recorded(self):
        self.conn.execute("INSERT INTO photos (id, sha256, first_indexed_at) VALUES (13, 'sha-lbl', 't')")
        self.conn.commit()
        pf.store_detected_faces(self.conn, "sha-lbl", [{"bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9,
                                                        "embedding": [1.0, 0.0]}])
        fid = self.conn.execute("SELECT id FROM photo_faces WHERE sha256 = 'sha-lbl'").fetchone()[0]
        pf.assign_faces_to_person(self.conn, [fid], "선우")
        labeled = [e for e in self.events(13) if e["event_type"] == "face_labeled"]
        self.assertTrue(labeled)
        self.assertIn("선우", labeled[0]["detail"])
        pf.exclude_face_from_group(self.conn, fid)
        excluded = [e for e in self.events(13) if e["event_type"] == "face_excluded"]
        self.assertTrue(excluded)
        self.assertIn("그룹에서 제외", excluded[0]["detail"])


class PhotoHistoryApiTest(unittest.TestCase):
    """GET /api/photos/<id>/history 권한·차단·응답 형태 + HTML 섹션."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        self._n = 0
        self.admin = users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        self.viewer = users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password):
        resp = self.call("post", "/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = bool(on)
            if on:
                sess["admin_last_active"] = time.time()

    def add_photo(self, tags=(), *, sensitive=False, hidden=False):
        self._n += 1
        sha = hashlib.sha256(f"history-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)", (sha, pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                         "VALUES (?, 1, ?, ?, 0)", (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            for t in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, t))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            pix.record_photo_history(conn, pid, "registered", actor="스캔", detail=f"SSD:2026/12/IMG_{pid}.JPG",
                                     created_at=1000.0)
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    # ---- 권한 ----

    def test_unauthenticated_gets_login_required(self):
        p = self.add_photo()
        resp = self.call("get", f"/api/photos/{p['id']}/history")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_viewer_can_read_history_of_visible_photo(self):
        p = self.add_photo()
        login_viewer(self.client)
        resp = self.call("get", f"/api/photos/{p['id']}/history")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["photo_id"], p["id"])
        self.assertEqual(data["count"], 1)
        ev = data["events"][0]
        for key in ("event_type", "label", "actor", "model", "detail", "ts", "ts_text"):
            self.assertIn(key, ev)
        self.assertEqual(ev["event_type"], "registered")
        self.assertEqual(ev["label"], "등록")

    def test_sensitive_photo_blocked_like_detail(self):
        p = self.add_photo(sensitive=True)
        login_viewer(self.client)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/history").status_code, 404)
        self.make_admin(True)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/history").status_code, 404)
        resp = self.call("get", f"/api/photos/{p['id']}/history?show_sensitive=1")
        self.assertEqual(resp.status_code, 200)

    def test_hidden_photo_blocked_for_viewer_admin_allowed(self):
        p = self.add_photo(hidden=True)
        login_viewer(self.client)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/history").status_code, 404)
        self.make_admin(True)
        self.assertEqual(self.call("get", f"/api/photos/{p['id']}/history").status_code, 200)

    def test_allowed_tags_restriction_applies_to_history(self):
        allowed = self.add_photo(tags=("선우",))
        other = self.add_photo(tags=("다른사람",))
        users.update_user(self.viewer["id"], allowed_tags=["선우"], db_path=self.users_db)
        self.login("viewer", "viewer-pw-123")
        self.assertEqual(self.call("get", f"/api/photos/{allowed['id']}/history").status_code, 200)
        self.assertEqual(self.call("get", f"/api/photos/{other['id']}/history").status_code, 404)

    # ---- 기록 지점 (API) ----

    def test_rotate_records_direction_and_angle(self):
        p = self.add_photo()
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 200)
        resp = self.call("post", f"/api/photos/{p['id']}/rotate", json={"degrees": -90})
        self.assertEqual(resp.status_code, 200)
        events = self.call("get", f"/api/photos/{p['id']}/history").get_json()["events"]
        rotated = [e for e in events if e["event_type"] == "rotated"]
        self.assertEqual(len(rotated), 2)
        self.assertIn("왼쪽 90°", rotated[0]["detail"])   # 최신순: 마지막으로 한 왼쪽 90° (90° → 0°)
        self.assertIn("오른쪽 90°", rotated[1]["detail"])
        self.assertEqual(rotated[0]["label"], "회전")

    def test_taken_at_notes_title_tags_sensitive_hidden_are_recorded(self):
        p = self.add_photo()
        self.make_admin(True)
        pid = p["id"]
        self.assertEqual(self.call("post", f"/api/photos/{pid}/taken-at",
                                   json={"taken_at": "2026-12-17 10:30"}).status_code, 200)
        self.assertEqual(self.call("put", f"/api/photos/{pid}/notes",
                                   json={"note": "오늘의 메모", "tags": ["가족", "여행"], "links": []}).status_code, 200)
        self.assertEqual(self.call("post", f"/api/photos/{pid}/title", json={"title": "공원 산책"}).status_code, 200)
        self.assertEqual(self.call("post", "/api/photos/bulk/tags",
                                   json={"ids": [pid], "add": ["주말"], "remove": ["여행"]}).status_code, 200)
        self.assertEqual(self.call("post", "/api/photos/sensitive",
                                   json={"ids": [pid], "sensitive": True}).status_code, 200)
        self.assertEqual(self.call("post", "/api/photos/hidden",
                                   json={"ids": [pid], "hidden": True}).status_code, 200)
        # 민감·숨김으로 바뀌었으니 이제는 상세보기처럼 show_sensitive=1 이 있어야 열립니다
        self.assertEqual(self.call("get", f"/api/photos/{pid}/history").status_code, 404)
        events = self.call("get", f"/api/photos/{pid}/history?show_sensitive=1").get_json()["events"]
        by_type = {}
        for e in events:
            by_type.setdefault(e["event_type"], []).append(e)
        self.assertIn("2026-12-17T10:30:00", by_type["date_changed"][0]["detail"])
        self.assertIn("→ 2026-12-17T10:30:00", by_type["date_changed"][0]["detail"])
        memo_details = " | ".join(e["detail"] for e in by_type["memo_updated"])
        self.assertIn("오늘의 메모", memo_details)
        self.assertIn("공원 산책", memo_details)
        tag_details = " | ".join(e["detail"] for e in by_type["tag_updated"])
        self.assertIn("#가족", tag_details)
        self.assertIn("#주말", tag_details)
        self.assertIn("삭제 #여행", tag_details)
        self.assertIn("민감 지정", by_type["sensitive_changed"][0]["detail"])
        self.assertIn("숨김 지정", by_type["hidden_changed"][0]["detail"])

    # ---- HTML ----

    def test_template_has_collapsible_history_section_and_empty_text(self):
        for needle in ('🕒 이 사진의 기록', 'id="photoHistoryBox"', 'id="photoHistoryList"',
                       'photo-history-timeline', '아직 기록된 이력이 없어요.',
                       '/api/photos/${id}/history', 'loadViewerHistory'):
            self.assertIn(needle, TEMPLATE)
        # 접을 수 있는 <details> 안에 있어야 합니다
        self.assertRegex(TEMPLATE, r"<details[^>]*id=\"photoHistoryBox\"")


if __name__ == "__main__":
    unittest.main()
