#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""개별 사진 👥 인물 다시 분석 · ✨ 자동 보정(llm-dashboard /v1/images/enhance) 회귀 테스트

1) POST /api/faces/rescan (관리자 전용):
   - 한 사진만 /v1/faces/detect 로 다시 검출하고
   - 기존 source='manual'(사람이 이름 붙인 얼굴)과 ignored=1(얼굴 아님으로 무시)은 보존한 채
     source='auto' 검출만 갱신 → 이름 없는 얼굴 자동 군집화(cluster_unassigned_faces) → 최신 얼굴 목록 반환.
   - 비관리자 403, 잘못된 photo_id 400, 없는 사진 404, 동영상 400, 원본 없음 409, 원격 오류 502/503.

2) POST /api/photos/<id>/enhance · GET /api/photos/<id>/enhanced (관리자 전용 · GET 은 로그인 사용자):
   - 원본 파일은 절대 바뀌지 않고 .runtime/enhanced_cache/ 에 보정본 JPEG 를 캐시합니다.
   - 같은 모드·강도·회전이면 캐시를 재사용(force=1 이면 재생성), 모드별 캐시가 따로입니다.
   - LLM 연결 실패/오류는 깔끔한 한국어 JSON 502/503 이고 llm_health.record_success/record_disconnect 에 기록합니다.
   - 캐시 용량 상한을 넘으면 오래된 보정본부터 정리하고, 민감 사진은 비관리자에게 404 입니다.

3) dashboard.html 배선: 관리자 전용 ✨ 자동 보정 버튼·모드 선택·배지, 👥 인물 다시 분석 버튼, 전체 재로딩 없음.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import io
import json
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
from _login_helper import login_viewer  # noqa: E402
import enhance as enhance_api  # noqa: E402
import faces as faces_api  # noqa: E402
import photo_ai  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-18"
DIM = 8


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def axis(i, n=DIM):
    v = [0.0] * n
    v[i] = 1.0
    return v


def blend(i, j, w=0.05, n=DIM):
    v = axis(i, n)
    v[j] = w
    return pf.normalize_vec(v)


class _FakeResp:
    def __init__(self, status_code=200, content=b"", headers=None, text="", json_data=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.text = text
        self._json = json_data

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _ApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.ssd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        photos._schema_ready.clear()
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

    def make_image_file(self, rel_path, size=(40, 30)):
        from PIL import Image
        p = self.ssd_dir / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, (10, 20, 30)).save(p, "JPEG")
        return p

    def add_photo(self, *, rel="2026/12/IMG_1.JPG", media_type="image", on_disk=True, sensitive=False,
                  rotation=0, tags=(), faces=()):
        self._n += 1
        sha = hashlib.sha256(f"face-enhance-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, orientation, "
                "taken_at, first_indexed_at) VALUES (?, 100, 'JPEG', ?, 40, 30, 1, ?, ?)",
                (sha, media_type, f"{DAY}T09:00:00", pix.now_iso())).lastrowid
            fid = conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1])).lastrowid
            if rotation:
                conn.execute("INSERT INTO photo_flags (sha256, rotation, updated_at) VALUES (?, ?, ?)",
                             (sha, rotation, pix.now_iso()))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            for spec in faces:
                emb = spec.get("embedding")
                blob = pf.pack_embedding(pf.normalize_vec(emb)) if emb else None
                bbox = spec.get("bbox", (0.1, 0.1, 0.2, 0.2))
                conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, "
                    "person_id, cluster_id, source, ignored, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sha, *bbox, float(spec.get("score", 0.9)), blob, spec.get("person_id"),
                     spec.get("cluster_id"), spec.get("source", "auto"), int(spec.get("ignored", 0)),
                     pix.now_iso(), pix.now_iso()))
            conn.commit()
            if on_disk and media_type == "image":
                self.make_image_file(rel)
            return {"id": pid, "sha256": sha, "file_id": fid, "rel": rel}
        finally:
            conn.close()

    def add_person(self, name):
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES (?, '', ?, ?)",
                               (name, pix.now_iso(), pix.now_iso())).lastrowid
            conn.commit()
            return int(pid)
        finally:
            conn.close()


class FaceRescanApiTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(faces_api.reset_auto_scan_state)
        faces_api.reset_auto_scan_state()

    def _detect_result(self):
        return {"ok": True, "width": 40, "height": 30, "count": 4, "faces": [
            {"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": axis(2)},
            # 무시한(ignored=1) 얼굴과 같은 자리 → 다시 저장하지 않습니다
            {"norm_bbox": [0.30, 0.70, 0.10, 0.10], "score": 0.8, "embedding": axis(3)},
            # manual 얼굴('선우')과 거의 같은 얼굴 → 자동 일치
            {"norm_bbox": [0.60, 0.10, 0.20, 0.20], "score": 0.9, "embedding": blend(0, 1, 0.05)},
            # 이름 없는 새 얼굴 → 미분류 군집
            {"norm_bbox": [0.20, 0.50, 0.20, 0.20], "score": 0.85, "embedding": axis(4)},
        ]}

    def test_non_admin_cannot_rescan(self):
        p = self.add_photo()
        self.make_admin(False)
        resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "admin_required")
        self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_admin_rescan_updates_auto_faces_preserves_manual_and_ignored(self):
        person = self.add_person("선우")
        p = self.add_photo(tags=("가족",), faces=[
            {"bbox": (0.1, 0.1, 0.2, 0.2), "embedding": axis(1), "source": "auto"},
            {"bbox": (0.5, 0.5, 0.2, 0.2), "embedding": axis(0), "person_id": person, "source": "manual"},
            {"bbox": (0.30, 0.70, 0.10, 0.10), "embedding": axis(5), "source": "auto", "ignored": 1},
        ])
        self.make_admin(True)
        with mock.patch.object(pf, "detect_faces_remote", return_value=self._detect_result()) as detect:
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(detect.call_count, 1)
        self.assertEqual(detect.call_args.kwargs.get("timeout"), faces_api.RESCAN_TIMEOUT_SECONDS)
        self.assertLessEqual(faces_api.RESCAN_TIMEOUT_SECONDS, 60)
        self.assertEqual(data["rescan"]["faces"], 3)     # ignored 자리 검출 1개는 빠짐
        self.assertEqual(data["rescan"]["matched"], 1)
        self.assertEqual(data["rescan"]["auto_removed"], 1)
        # 묶기(cluster_unassigned_faces)는 응답을 기다리게 하지 않고 배경 스레드로 분리됐습니다
        self.assertIsNone(data["rescan"]["cluster"])
        self.assertTrue(data["cluster_scheduled"])
        self.assertEqual(data["cluster_state"], "started")

        # 반환된 얼굴: manual 1 + 새 auto 3 = 4개 (ignored 제외), 그중 2개가 '선우'
        self.assertEqual(data["count"], 4)
        labeled = [f for f in data["faces"] if f["person_name"] == "선우"]
        self.assertEqual(len(labeled), 2)
        self.assertEqual(data["person_tags"], ["선우"])
        self.assertIn({"tag": "선우", "source": "face"}, data["tag_items"])
        self.assertIn("선우", data["tags"])
        self.assertIn("가족", data["tags"])
        self.assertIn("인물 다시 분석 완료", data["message"])
        self.assertIn("배경", data["message"])
        for f in data["faces"]:
            self.assertFalse(f["ignored"])
            self.assertEqual(f["photo_id"], p["id"])
            self.assertGreater(f["img_w"], 0)
        unassigned = [f for f in data["faces"] if not f["person_name"]]
        self.assertTrue(unassigned)
        # 응답은 묶기 전에 만들어지므로 이름 없는 얼굴의 cluster_id 는 아직 비어 있고,
        # 배경 스레드가 끝나면 미분류 그룹으로 묶입니다.
        self.assertTrue(all(f["cluster_id"] is None for f in unassigned))
        worker = faces_api._cluster_state.get("thread")
        if worker is not None:
            worker.join(timeout=10)
        self.assertFalse(faces_api._cluster_state["running"])

        # DB: 무시한 얼굴은 그대로, 수동 지정 얼굴도 그대로
        conn = pix.connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM photo_faces WHERE sha256 = ? ORDER BY id", (p["sha256"],)).fetchall()
            self.assertEqual(len(rows), 5)   # ignored 1 + manual 1 + auto 3
            ignored = [r for r in rows if r["ignored"] == 1]
            self.assertEqual(len(ignored), 1)
            self.assertAlmostEqual(ignored[0]["bbox_x"], 0.30)
            manual = [r for r in rows if r["source"] == "manual"]
            self.assertEqual(len(manual), 1)
            self.assertEqual(manual[0]["person_id"], person)
            auto = [r for r in rows if r["source"] == "auto" and r["ignored"] == 0]
            self.assertEqual(len(auto), 3)
            self.assertEqual(sum(1 for r in auto if r["person_id"] == person), 1)
            # 배경 스레드가 묶은 이름 없는 얼굴에는 cluster_id 가 붙어 있습니다
            strays = [r for r in auto if r["person_id"] is None and r["cluster_id"] is None]
            self.assertEqual(strays, [])
            face_tags = [r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'face'", (p["sha256"],))]
            self.assertEqual(face_tags, ["선우"])
        finally:
            conn.close()

    def test_rescan_sensitive_photo_without_show_sensitive(self):
        p = self.add_photo(rel="2026/12/SENS.JPG", sensitive=True)
        self.make_admin(True)
        with mock.patch.object(pf, "detect_faces_remote", return_value={"faces": []}):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(resp.get_json()["count"], 0)

    def test_rescan_validation_and_errors(self):
        p = self.add_photo(rel="2026/12/IMG_ERR.JPG")
        video = self.add_photo(rel="2026/12/VID.MP4", media_type="video", on_disk=False)
        gone = self.add_photo(rel="2026/12/NOPE.JPG", on_disk=False)
        self.make_admin(True)
        self.assertEqual(self.call("post", "/api/faces/rescan", json={}).status_code, 400)
        self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": "abc"}).status_code, 400)
        self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": True}).status_code, 400)
        self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": 999999}).status_code, 404)
        self.assertEqual(self.call("post", "/api/faces/rescan", json={"photo_id": video["id"]}).status_code, 400)
        resp = self.call("post", "/api/faces/rescan", json={"photo_id": gone["id"]})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("원본이 있는 매체", resp.get_json()["error"])

        with mock.patch.object(pf, "detect_faces_remote",
                               side_effect=pf.FaceRemoteError("LLM 연결 실패", fatal=True)):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertEqual(data["code"], "engine_unreachable")
        self.assertIn("인물 다시 분석을 하지 못했습니다", data["error"])

        with mock.patch.object(pf, "detect_faces_remote",
                               side_effect=pf.FaceRemoteError("LLM Dashboard 에 연결하지 못했습니다: ReadTimeout", fatal=True)):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertEqual(data["code"], "engine_timeout")
        self.assertIn("인물 분석 응답이 지연되고 있습니다", data["error"])

        with mock.patch.object(pf, "detect_faces_remote",
                               side_effect=pf.FaceRemoteError("검출 요청 오류 400", fatal=False)):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["code"], "face_detect_failed")

    def test_rescan_locked_db_returns_db_busy_503(self):
        p = self.add_photo(rel="2026/12/IMG_LOCK.JPG")
        self.make_admin(True)
        conn, _ = faces_api._db_busy(faces_api.RESCAN_DB_BUSY_TIMEOUT_MS)
        try:
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0],
                             faces_api.RESCAN_DB_BUSY_TIMEOUT_MS)
            self.assertLessEqual(faces_api.RESCAN_DB_BUSY_TIMEOUT_MS, 10000)
        finally:
            conn.close()
        with mock.patch.object(pf, "rescan_photo", side_effect=sqlite3.OperationalError("database is locked")):
            resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertEqual(data["code"], "db_busy")
        self.assertIn("DB가 사용 중입니다", data["error"])


class EnhanceApiTest(_ApiBase):
    def setUp(self):
        super().setUp()
        self.cache_dir = Path(self.tmp.name) / "enhanced_cache"
        p = mock.patch.object(enhance_api, "CACHE_DIR", self.cache_dir)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(enhance_api, "MAX_CACHE_BYTES", 1024 ** 3)
        p.start()
        self.addCleanup(p.stop)
        self.ai_cfg = {"base_url": "http://llm.test:8770/v1", "token": "tok-123", "timeout": 5}
        p = mock.patch.object(photo_ai, "load_ai_config", return_value=self.ai_cfg)
        p.start()
        self.addCleanup(p.stop)
        self.enhanced_bytes = b"\xff\xd8\xff\xe0FAKEENHANCEDJPEG"

    def _ok_resp(self, mode="auto"):
        return _FakeResp(200, self.enhanced_bytes, headers={
            "Content-Type": "image/jpeg", "X-Enhance-Engine": "opencv", "X-Enhance-Mode": mode,
            "X-Enhance-Elapsed-Ms": "12.5", "X-Enhance-Width": "40", "X-Enhance-Height": "30",
        })

    def test_non_admin_cannot_post_enhance(self):
        p = self.add_photo()
        self.make_admin(False)
        resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data.get("code"), "admin_required")
        self.assertEqual(data.get("error"), ADMIN_ERROR)

    def test_admin_enhance_caches_and_never_modifies_original(self):
        p = self.add_photo(rel="2026/12/ENH.JPG")
        original_path = self.ssd_dir / p["rel"]
        original_bytes = original_path.read_bytes()
        self.make_admin(True)
        with mock.patch("requests.post", return_value=self._ok_resp()) as post, \
                mock.patch.object(enhance_api.llm_health, "record_success") as rec_ok, \
                mock.patch.object(enhance_api.llm_health, "record_disconnect") as rec_err:
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertFalse(data["cached"])
            self.assertEqual(data["mode"], "auto")
            self.assertAlmostEqual(data["strength"], 0.85)
            self.assertEqual(data["engine"], "opencv")
            self.assertEqual((data["width"], data["height"]), (40, 30))
            self.assertIn(f"/api/photos/{p['id']}/enhanced?", data["url"])
            self.assertEqual(post.call_count, 1)
            args, kwargs = post.call_args
            self.assertEqual(args[0], "http://llm.test:8770/v1/images/enhance")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok-123")
            self.assertEqual(kwargs["data"], {"mode": "auto", "strength": "0.85"})
            self.assertIn("file", kwargs["files"])
            self.assertEqual(kwargs["files"]["file"][2], "image/jpeg")
            rec_ok.assert_called_once()
            self.assertEqual(rec_ok.call_args.args[0], "enhance")
            self.assertIsNotNone(rec_ok.call_args.kwargs.get("latency_ms"))
            rec_err.assert_not_called()

            cache = enhance_api.cache_path_for(p["sha256"], 0, "auto", 0.85)
            self.assertTrue(cache.exists())
            self.assertTrue(enhance_api.meta_path_for(cache).exists())
            self.assertEqual(cache.read_bytes(), self.enhanced_bytes)

            # 원본 파일은 그대로입니다
            self.assertEqual(original_path.read_bytes(), original_bytes)

            # GET: 캐시된 보정본
            url = data["url"]
            resp = self.call("get", url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data, self.enhanced_bytes)
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

            # 두 번째 요청은 캐시 재사용 (LLM 다시 안 부름)
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
            self.assertEqual(resp.status_code, 200)
            data2 = resp.get_json()
            self.assertTrue(data2["cached"])
            self.assertEqual(post.call_count, 1)
            rec_ok.assert_called_once()

            # force=1 이면 다시 생성
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto", "force": True})
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.get_json()["cached"])
            self.assertEqual(post.call_count, 2)

            # 모드별로 캐시가 따로입니다
            post.return_value = self._ok_resp("lowlight")
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "lowlight", "strength": 0.4})
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
            self.assertEqual(resp.get_json()["mode"], "lowlight")
            self.assertEqual(post.call_args.kwargs["data"], {"mode": "lowlight", "strength": "0.40"})
            self.assertNotEqual(enhance_api.cache_path_for(p["sha256"], 0, "auto", 0.85),
                                enhance_api.cache_path_for(p["sha256"], 0, "lowlight", 0.4))

    def test_enhance_uses_current_rotation_in_cache_key(self):
        p = self.add_photo(rel="2026/12/ROT.JPG", rotation=90)
        self.make_admin(True)
        with mock.patch("requests.post", return_value=self._ok_resp()) as post, \
                mock.patch.object(enhance_api.llm_health, "record_success"):
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "portrait"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(post.call_count, 1)
        self.assertTrue(enhance_api.cache_path_for(p["sha256"], 90, "portrait", 0.85).exists())

    def test_enhance_validation_and_video_missing_source(self):
        img = self.add_photo(rel="2026/12/OK.JPG")
        video = self.add_photo(rel="2026/12/VID.MP4", media_type="video", on_disk=False)
        missing_src = self.add_photo(rel="2026/12/GONE.JPG", on_disk=False)
        self.make_admin(True)
        self.assertEqual(self.call("post", f"/api/photos/{img['id']}/enhance", json={"mode": "bogus"}).status_code, 400)
        self.assertEqual(self.call("post", f"/api/photos/{img['id']}/enhance", json={"strength": 1.5}).status_code, 400)
        self.assertEqual(self.call("post", f"/api/photos/{img['id']}/enhance", json={"strength": "x"}).status_code, 400)
        resp = self.call("post", f"/api/photos/{video['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("동영상", resp.get_json()["error"])
        resp = self.call("post", f"/api/photos/{missing_src['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("매체", resp.get_json()["error"])
        self.assertEqual(self.call("post", "/api/photos/999999/enhance", json={"mode": "auto"}).status_code, 404)
        # 캐시 없는 GET → 404 JSON
        resp = self.call("get", f"/api/photos/{img['id']}/enhanced?mode=auto&strength=0.65")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "not_found")
        self.assertEqual(self.call("get", f"/api/photos/{img['id']}/enhanced?mode=nope").status_code, 400)

    def test_enhance_llm_errors_are_clean_korean_json_and_recorded(self):
        p = self.add_photo(rel="2026/12/FAIL.JPG")
        self.make_admin(True)
        import requests

        with mock.patch("requests.post", side_effect=requests.ConnectionError("refused")), \
                mock.patch.object(photo_ai, "wake_llm_pc", return_value=False), \
                mock.patch.object(enhance_api.llm_health, "record_disconnect") as rec_err, \
                mock.patch.object(enhance_api.llm_health, "record_success") as rec_ok:
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertEqual(data["code"], "llm_unreachable")
        self.assertIn("LLM PC에 연결하지 못했습니다", data["error"])
        rec_err.assert_called_once()
        self.assertEqual(rec_err.call_args.args[0], "enhance")
        rec_ok.assert_not_called()

        # llm-dashboard 503 (Pillow 없음 등) → 503 enhance_unavailable
        upstream = _FakeResp(503, text='{"error":"Pillow 없음"}', json_data={"error": "Pillow 없음"})
        with mock.patch("requests.post", return_value=upstream), \
                mock.patch.object(enhance_api.llm_health, "record_disconnect") as rec_err:
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["code"], "enhance_unavailable")
        self.assertIn("Pillow 없음", resp.get_json()["error"])
        rec_err.assert_called_once()

        # llm-dashboard 400 → 502 enhance_failed
        bad = _FakeResp(400, text="bad request", json_data=ValueError("no json"))
        with mock.patch("requests.post", return_value=bad), \
                mock.patch.object(enhance_api.llm_health, "record_disconnect"):
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["code"], "enhance_failed")

        # 토큰 거부(401) → 502 llm_auth_failed
        unauth = _FakeResp(401, text="Unauthorized", json_data=ValueError("no json"))
        with mock.patch("requests.post", return_value=unauth), \
                mock.patch.object(enhance_api.llm_health, "record_disconnect"):
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["code"], "llm_auth_failed")

    def test_enhance_missing_llm_config_returns_503(self):
        p = self.add_photo(rel="2026/12/NOCFG.JPG")
        self.make_admin(True)
        with mock.patch.object(photo_ai, "load_ai_config", return_value={"base_url": "", "token": ""}):
            resp = self.call("post", f"/api/photos/{p['id']}/enhance", json={"mode": "auto"})
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertEqual(data["code"], "llm_not_configured")
        self.assertIn("설정", data["error"])

    def test_sensitive_enhanced_is_hidden_from_non_admin(self):
        p = self.add_photo(rel="2026/12/SENS_ENH.JPG", sensitive=True)
        cache = enhance_api.cache_path_for(p["sha256"], 0, "auto", 0.65)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(self.enhanced_bytes)
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/{p['id']}/enhanced?mode=auto&strength=0.65")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("sensitive", resp.get_data(as_text=True).lower())
        self.make_admin(True)
        resp = self.call("get", f"/api/photos/{p['id']}/enhanced?mode=auto&strength=0.65&show_sensitive=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, self.enhanced_bytes)

    def test_cache_prune_removes_oldest_and_keeps_newest(self):
        cache_dir = self.cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        old = cache_dir / "old.jpg"
        new = cache_dir / "new.jpg"
        old.write_bytes(b"a" * 2000)
        new.write_bytes(b"b" * 2000)
        enhance_api.meta_path_for(old).write_text('{"x":1}', encoding="utf-8")
        enhance_api.meta_path_for(new).write_text('{"x":2}', encoding="utf-8")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        with mock.patch.object(enhance_api, "MAX_CACHE_BYTES", 2500):
            removed = enhance_api._prune_cache(keep=new)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertFalse(enhance_api.meta_path_for(old).exists())
        self.assertTrue(new.exists())
        self.assertTrue(enhance_api.meta_path_for(new).exists())


class FaceRescanAndEnhanceTemplateTest(unittest.TestCase):
    def test_face_rescan_button_is_admin_only_and_updates_viewer_in_place(self):
        ai_fn = _fn("photoAiHtml")
        self.assertIn("photoViewerFacesRescan", ai_fn)
        self.assertIn("👥 인물 다시 분석", ai_fn)
        self.assertIn("rescanPhotoFaces(", ai_fn)
        self.assertIn("photoState.admin", ai_fn)
        self.assertIn("isVideo", ai_fn)
        local_i = ai_fn.index("const local =")
        faces_i = ai_fn.index("const faces =")
        self.assertLess(local_i, faces_i)   # '다시 분석' 옆에
        body = _fn("rescanPhotoFaces")
        for needle in ("/api/faces/rescan${sens}", "photo_id: id", "renderViewerFaceChips",
                       "renderPhotoFaceOverlay", "photoViewerFacesStatus", "redrawPhotoAi(id)",
                       "인물 다시 분석 중…", "new AbortController()", "signal: controller.signal",
                       "setInterval(paintProgress, 1000)", "60000", "clearInterval(elapsedTimer)",
                       "clearTimeout(timeoutTimer)", "finally {", "elapsedText()",
                       "btn.disabled = false; btn.textContent = '👥 인물 다시 분석'",
                       "인물 분석 응답이 지연되고 있습니다. LLM PC(얼굴 인식 엔진)가 켜져 있는지 또는 다른 DB 작업이 돌고 있는지 확인해 주세요."):
            self.assertIn(needle, body, needle)
        finally_at = body.index("finally {")
        self.assertIn("clearInterval(elapsedTimer)", body[finally_at:])
        self.assertIn("clearTimeout(timeoutTimer)", body[finally_at:])
        self.assertIn("btn.disabled = false", body[finally_at:])
        self.assertNotIn("reloadPhotos", body)
        self.assertNotIn("renderDayPhotos", body)
        self.assertIn("photoViewerFacesStatus", _fn("photoFacesBoxHtml"))

    def test_enhance_ui_is_admin_only_image_only_and_no_reload(self):
        html_fn = _fn("photoEnhanceHtml")
        for needle in ("photoState.admin", "media_type === 'video'", "photoViewerEnhanceBtn",
                       "togglePhotoEnhance", "photoEnhanceMode", "onPhotoEnhanceModeChange",
                       "photoEnhanceBadge", "✨ 보정 모드", "원본 보기", "✨ 자동 보정"):
            self.assertIn(needle, html_fn, needle)
        req = _fn("requestPhotoEnhance")
        for needle in ("/api/photos/${id}/enhance${sens}", "strength: 0.85", "force: !!force",
                       "applyViewerEnhanceImage(id, st.url)", "보정 요청 중…"):
            self.assertIn(needle, req, needle)
        self.assertNotIn("reloadPhotos", req)
        swap = _fn("applyViewerEnhanceImage")
        self.assertIn("new Image()", swap)
        self.assertIn("img.src = url", swap)
        self.assertIn("photoState.enhance = { id, mode: photoState.enhanceMode || 'auto'", _fn("openPhotoViewer"))
        self.assertIn("photoEnhanceHtml(d)", _fn("openPhotoViewer"))
        self.assertIn("photoState.enhance = null;", _fn("closePhotoViewer"))
        self.assertIn("enhanceIsShowing(z.id)", _fn("applyViewerZoom"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_enhance_box_hidden_for_non_admin(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var photoState = { admin: true, enhance: null, enhanceMode: 'auto' };")
        ctx.eval(_fn("enhanceStateFor"))
        ctx.eval(_fn("photoEnhanceHtml"))
        admin_html = ctx.eval("photoEnhanceHtml({id: 7, media_type: 'image'})")
        self.assertIn("✨ 자동 보정", admin_html)
        self.assertIn("photoEnhanceMode", admin_html)
        self.assertIn('<option value="auto" selected>자동</option>', admin_html)
        self.assertIn('id="photoEnhanceBadge" hidden', admin_html)

        ctx.eval("photoState.enhance = {id: 7, mode: 'lowlight', showing: true, url: 'u', status: '보정 완료', busy: false, error: false};")
        showing = ctx.eval("photoEnhanceHtml({id: 7, media_type: 'image'})")
        self.assertIn("원본 보기", showing)
        self.assertIn('id="photoEnhanceBadge">✨ 보정 모드 · 저조도', showing)
        self.assertIn('<option value="lowlight" selected>저조도</option>', showing)

        ctx.eval("photoState.admin = false;")
        self.assertEqual(ctx.eval("photoEnhanceHtml({id: 7, media_type: 'image'})"), "")
        ctx.eval("photoState.admin = true;")
        self.assertEqual(ctx.eval("photoEnhanceHtml({id: 7, media_type: 'video'})"), "")


if __name__ == "__main__":
    unittest.main()
