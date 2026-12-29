#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔌 Disconnected 표시·DB 삭제 & 사진 뷰어 얼굴 호버 박스·인물 태그 이동 회귀 테스트

- 사진 목록(/api/photos)·상세(/api/photos/<id>)의 파일 상태:
  has_live_file · missing_file_count · missing_file_ids · missing_files · disconnected.
- 기본 목록은 살아 있는 파일이 있는 사진만 보여 주고(기존과 같음),
  관리자 전용 has=missing 은 사라진 파일 행이 있는 사진(부분·단독 원본)을,
  has=disconnected 는 살아 있는 원본이 없는 단독 원본만 보여 줍니다 (비관리자 403 admin_required).
- 카드/뷰어의 DB 정리는 기존 POST /api/photos/missing/purge 를 file_ids 로 재사용합니다.
- GET /api/faces/photo/<photo_id>: 사진 뷰어용 얼굴 목록 (관리자 전용, ignored 제외,
  EXIF/보기 회전을 반영한 표시 방향 width·height 와 정규화 bbox).
- 인물 이름 태그(source='face', 대소문자 보존)와 등록 인물 이름으로 /api/photos?tag=... 가 찾아집니다.
- dashboard.html: Disconnected 배지·DB 삭제 버튼·얼굴 오버레이·인물 레이블 칩·필터 칩 배선과 JS 구문.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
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

import esprima  # noqa: E402

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-18"


class PhotoDisconnectedAndViewerFacesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.hdd_dir = Path(self.tmp.name) / "hdd"
        self.ssd_dir.mkdir()
        self.hdd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (2, 'HDD', 'u2', 'ext4', 'HDD')")
        conn.commit()
        conn.close()
        # /api/photos/missing/purge 의 서버 안전 가드(매체 연결 · 디스크 부재 확인)를 위해 매체 경로를 설정합니다
        self.media = [
            {"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True},
            {"name": "HDD", "path": str(self.hdd_dir), "allow_root_filesystem": True},
        ]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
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

    def make_user(self):
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, files, *, faces=(), width=None, height=None, orientation=None, rotation=0,
                  sensitive=False, media_type="image", duration=None):
        """files: [(media_id, rel_path, missing)]. faces: [(bbox_x, bbox_y, bbox_w, bbox_h, score, person_id, cluster_id, ignored)]."""
        self._n += 1
        sha = hashlib.sha256(f"disconnected-viewer-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "width, height, orientation, duration) VALUES (?, 1234, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sha, "MP4" if media_type == "video" else "JPEG", media_type, f"{DAY}T09:00:00", pix.now_iso(),
                 width, height, orientation, duration)).lastrowid
            file_ids = []
            for media_id, rel, missing in files:
                fid = conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, media_id, rel, rel.rsplit("/", 1)[-1], missing,
                     "2026-12-19T10:00:00" if missing else "2026-12-20T09:00:00")).lastrowid
                file_ids.append(fid)
            if rotation or sensitive:
                conn.execute(
                    "INSERT INTO photo_flags (sha256, rotation, sensitive, updated_at) VALUES (?, ?, ?, ?)",
                    (sha, rotation, 1 if sensitive else 0, pix.now_iso()))
            face_ids = []
            for (bx, by, bw, bh, score, person_id, cluster_id, ignored) in faces:
                now = pix.now_iso()
                cur = conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, person_id, "
                    "cluster_id, source, ignored, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?, ?)",
                    (sha, bx, by, bw, bh, score, person_id, cluster_id, ignored, now, now))
                face_ids.append(cur.lastrowid)
            conn.commit()
            # 살아 있는 파일(missing=0)은 매체 경로에 실제로 존재하는 것으로 맞춥니다 (매체 설정 후 상세의 exists/connected 판정)
            roots = {1: self.ssd_dir, 2: self.hdd_dir}
            for media_id, rel, missing in files:
                if missing:
                    continue
                root = roots.get(media_id)
                if root is None:
                    continue
                fp = root / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": int(pid), "sha256": sha, "file_ids": file_ids, "face_ids": face_ids}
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

    def scalar(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()

    # ---- 1. 목록·상세의 파일 상태와 관리자 전용 누락/단독 원본 필터 ----

    def test_list_and_detail_report_missing_disconnected_flags(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 0), (2, "backup/IMG_1.JPG", 1)])   # 일부 사본 사라짐
        b = self.add_photo([(1, "2024/b/IMG_2.JPG", 1)])                               # 단독 원본 (살아 있는 파일 없음)
        c = self.add_photo([(1, "2024/c/IMG_3.JPG", 0)])                               # 정상
        self.make_admin(True)

        data = self.call("get", "/api/photos?per_page=60").get_json()
        ids = {it["id"] for it in data["items"]}
        self.assertEqual(ids, {a["id"], c["id"]})   # 기본 목록은 기존처럼 살아 있는 파일이 있는 사진만
        by_id = {it["id"]: it for it in data["items"]}
        for key in ("file_count", "has_live_file", "missing_file_count", "missing_file_ids",
                    "missing_files", "disconnected"):
            self.assertIn(key, by_id[a["id"]], key)
        self.assertTrue(by_id[a["id"]]["has_live_file"])
        self.assertFalse(by_id[a["id"]]["disconnected"])
        self.assertEqual(by_id[a["id"]]["missing_file_count"], 1)
        self.assertEqual(by_id[a["id"]]["missing_file_ids"], [a["file_ids"][1]])
        self.assertEqual(by_id[a["id"]]["missing_files"][0]["media"], "HDD")
        self.assertEqual(by_id[a["id"]]["missing_files"][0]["rel_path"], "backup/IMG_1.JPG")
        self.assertEqual(by_id[c["id"]]["missing_file_count"], 0)
        self.assertEqual(by_id[c["id"]]["missing_file_ids"], [])
        self.assertFalse(by_id[c["id"]]["disconnected"])

        # has=missing: 사라진 파일 행이 있는 사진 (부분 A + 단독 원본 B)
        data = self.call("get", "/api/photos?has=missing&per_page=60").get_json()
        by_id = {it["id"]: it for it in data["items"]}
        self.assertEqual(set(by_id), {a["id"], b["id"]})
        self.assertFalse(by_id[a["id"]]["disconnected"])
        self.assertTrue(by_id[a["id"]]["has_live_file"])
        self.assertTrue(by_id[b["id"]]["disconnected"])
        self.assertFalse(by_id[b["id"]]["has_live_file"])
        self.assertEqual(by_id[b["id"]]["file_count"], 0)
        self.assertEqual(by_id[b["id"]]["missing_file_count"], 1)
        self.assertEqual(by_id[b["id"]]["missing_file_ids"], [b["file_ids"][0]])
        self.assertEqual(by_id[b["id"]]["file_name"], "IMG_2.JPG")
        self.assertIsNone(by_id[b["id"]]["path"])

        # has=disconnected: 살아 있는 원본이 하나도 없는 단독 원본만
        data = self.call("get", "/api/photos?has=disconnected&per_page=60").get_json()
        self.assertEqual({it["id"] for it in data["items"]}, {b["id"]})

        # 하루씩 보기에서도 같은 필터가 동작합니다 (has=missing → 하루, has=disconnected → 하루)
        days = self.call("get", "/api/photos/days?has=missing").get_json()
        self.assertEqual(days["days"][0]["date"], DAY)
        self.assertEqual(days["days"][0]["count"], 2)
        days_d = self.call("get", "/api/photos/days?has=disconnected").get_json()
        self.assertEqual(days_d["days"][0]["count"], 1)

        # 상세: disconnected / missing_file_ids / has_live_file
        db = self.call("get", f"/api/photos/{b['id']}").get_json()
        self.assertTrue(db["disconnected"])
        self.assertFalse(db["has_live_file"])
        self.assertEqual(db["missing_file_count"], 1)
        self.assertEqual(db["missing_file_ids"], [b["file_ids"][0]])
        self.assertEqual([f["missing"] for f in db["files"]], [1])
        da = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertFalse(da["disconnected"])
        self.assertTrue(da["has_live_file"])
        self.assertEqual(da["missing_file_ids"], [a["file_ids"][1]])

        # 단독 원본의 사진 정보까지 DB 에서 정리되면 목록·상세에서 사라지고 A 의 사라진 행만 남지 않습니다
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [b["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"]), (1, 1))
        data = self.call("get", "/api/photos?has=missing&per_page=60").get_json()
        self.assertEqual({it["id"] for it in data["items"]}, {a["id"]})
        self.assertEqual(self.call("get", f"/api/photos/{b['id']}").status_code, 404)
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [a["file_ids"][1]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"]), (1, 0))
        da = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertEqual(da["missing_file_count"], 0)
        self.assertFalse(da["disconnected"])

    def test_disconnected_video_gets_same_list_detail_and_db_purge_fields(self):
        """동영상도 사진과 같은 disconnected 배지·상세 안내·DB 삭제 정보를 받습니다."""
        v = self.add_photo([(1, "2024/v/clip.MP4", 1)], media_type="video", duration=12)
        self.make_admin(True)
        data = self.call("get", "/api/photos?has=missing&per_page=60").get_json()
        by_id = {it["id"]: it for it in data["items"]}
        self.assertIn(v["id"], by_id)
        item = by_id[v["id"]]
        self.assertEqual(item["media_type"], "video")
        self.assertEqual(item["duration"], 12)
        self.assertTrue(item["disconnected"])
        self.assertFalse(item["has_live_file"])
        self.assertEqual(item["missing_file_count"], 1)
        self.assertEqual(item["missing_file_ids"], [v["file_ids"][0]])
        self.assertEqual(item["missing_files"][0]["media"], "SSD")
        self.assertEqual(item["file_count"], 0)
        # 상세(뷰어)도 사진과 같은 disconnected 정보를 내려줍니다
        d = self.call("get", f"/api/photos/{v['id']}").get_json()
        self.assertEqual(d["media_type"], "video")
        self.assertTrue(d["disconnected"])
        self.assertFalse(d["has_live_file"])
        self.assertEqual(d["missing_file_ids"], [v["file_ids"][0]])
        self.assertEqual([f["missing"] for f in d["files"]], [1])
        # 원본 영상 스트림은 원본이 없으면 404 (뷰어는 캐시된 미리보기와 안내줄만 보여 줍니다)
        self.assertEqual(self.call("get", f"/api/photos/{v['id']}/video").status_code, 404)
        # 카드·뷰어의 DB에서 삭제가 쓰는 기존 정리 API 가 동영상도 그대로 정리합니다
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [v["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"]), (1, 1))
        self.assertEqual(self.call("get", f"/api/photos/{v['id']}").status_code, 404)
        self.assertEqual(self.call("get", "/api/photos?has=missing&per_page=60").get_json()["items"], [])

    def test_missing_filter_and_disconnected_detail_require_admin(self):
        b = self.add_photo([(1, "2024/b/IMG_2.JPG", 1)])
        self.make_user()
        for path in ("/api/photos?has=missing", "/api/photos?has=disconnected",
                     "/api/photos/days?has=missing", "/api/photos/geo?has=missing"):
            resp = self.call("get", path)
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual((resp.get_json() or {}).get("code"), "admin_required", path)
        # 비관리자 기본 목록에는 단독 원본이 나오지 않습니다
        ids = {it["id"] for it in self.call("get", "/api/photos").get_json()["items"]}
        self.assertNotIn(b["id"], ids)
        # 비로그인 + 로컬 모드 꺼짐도 같은 403
        self.make_admin(False)
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.client.get("/api/photos?has=missing", environ_base={"REMOTE_ADDR": "203.0.113.9"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

    # ---- 2. 사진 뷰어 얼굴 목록 API: 권한 · ignored 제외 · EXIF/회전 표시 크기 ----

    def test_faces_photo_endpoint_oriented_size_and_payload(self):
        person_id = self.add_person("홍길동")
        photo = self.add_photo(
            [(1, "2024/p/IMG_9.JPG", 0)],
            width=4000, height=3000, orientation=6, rotation=90,
            faces=[
                (0.10, 0.20, 0.30, 0.40, 0.95, person_id, None, 0),   # 이름 있는 얼굴
                (0.50, 0.55, 0.20, 0.25, 0.85, None, 7, 0),          # 미분류 그룹
                (0.70, 0.10, 0.15, 0.15, 0.99, None, None, 1),       # ignored=1 → 제외
            ])
        self.make_admin(True)
        resp = self.call("get", f"/api/faces/photo/{photo['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["photo_id"], photo["id"])
        # EXIF Orientation 6 (90° 회전 계열): 4000x3000 → 3000x4000, 보기 회전 90°: → 4000x3000
        self.assertEqual((data["width"], data["height"]), (4000, 3000))
        self.assertEqual((data["img_w"], data["img_h"]), (4000, 3000))
        self.assertEqual((data["raw_width"], data["raw_height"]), (4000, 3000))
        self.assertEqual(data["orientation"], 6)
        self.assertEqual(data["rotation"], 90)
        self.assertEqual(data["count"], 2)   # ignored 제외
        faces = data["faces"]
        self.assertEqual([f["face_id"] for f in faces], [photo["face_ids"][0], photo["face_ids"][1]])
        labeled = faces[0]
        self.assertEqual(labeled["person_id"], person_id)
        self.assertEqual(labeled["person_name"], "홍길동")
        self.assertIsNone(labeled["cluster_id"])
        self.assertTrue(labeled["labeled"])
        self.assertEqual(labeled["bbox"], {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4})
        self.assertEqual((labeled["bbox_x"], labeled["bbox_y"], labeled["bbox_w"], labeled["bbox_h"]),
                         (0.1, 0.2, 0.3, 0.4))
        self.assertEqual(labeled["photo_id"], photo["id"])
        self.assertEqual((labeled["img_w"], labeled["img_h"]), (4000, 3000))
        self.assertEqual(labeled["orientation"], 6)
        self.assertEqual(labeled["rotation"], 90)
        self.assertFalse(labeled["ignored"])
        self.assertEqual(labeled["crop_url"], f"/api/faces/crop/{photo['face_ids'][0]}")
        unlabeled = faces[1]
        self.assertIsNone(unlabeled["person_id"])
        self.assertIsNone(unlabeled["person_name"])
        self.assertEqual(unlabeled["cluster_id"], 7)
        self.assertFalse(unlabeled["labeled"])
        self.assertEqual(unlabeled["bbox"], {"x": 0.5, "y": 0.55, "w": 0.2, "h": 0.25})

        # 다른 회전 조합: EXIF Orientation 8 (90° 계열) · 보기 회전 0° → 3000x4000
        photo2 = self.add_photo([(1, "2024/p/IMG_10.JPG", 0)], width=4000, height=3000, orientation=8, rotation=0)
        d2 = self.call("get", f"/api/faces/photo/{photo2['id']}").get_json()
        self.assertEqual((d2["width"], d2["height"]), (3000, 4000))
        self.assertEqual(d2["faces"], [])
        # 보기 회전만 270°: 4000x3000 → 3000x4000
        photo3 = self.add_photo([(1, "2024/p/IMG_11.JPG", 0)], width=4000, height=3000, orientation=1, rotation=270)
        d3 = self.call("get", f"/api/faces/photo/{photo3['id']}").get_json()
        self.assertEqual((d3["width"], d3["height"]), (3000, 4000))
        self.assertEqual(d3["rotation"], 270)

    def test_faces_photo_endpoint_permissions_and_sensitive_visibility(self):
        photo = self.add_photo([(1, "2024/p/IMG_12.JPG", 0)],
                               faces=[(0.1, 0.1, 0.2, 0.2, 0.9, None, 1, 0)])
        path = f"/api/faces/photo/{photo['id']}"
        # 비관리자 · 일반 사용자 403
        for setup in (self.make_user, lambda: self.make_admin(False)):
            setup()
            resp = self.call("get", path)
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        # 로컬 모드 꺼진 비로그인도 403
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.client.get(path, environ_base={"REMOTE_ADDR": "203.0.113.9"})
        self.assertEqual(resp.status_code, 403)
        # 관리자 — 없는 사진 404
        self.make_admin(True)
        self.assertEqual(self.call("get", "/api/faces/photo/999999").status_code, 404)
        # 민감 사진은 show_sensitive=1 없이 404, 있으면 200
        sensitive = self.add_photo([(1, "2024/p/IMG_13.JPG", 0)], sensitive=True,
                                   faces=[(0.2, 0.2, 0.2, 0.2, 0.9, None, 2, 0)])
        self.assertEqual(self.call("get", f"/api/faces/photo/{sensitive['id']}").status_code, 404)
        ok = self.call("get", f"/api/faces/photo/{sensitive['id']}?show_sensitive=1")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["count"], 1)

    # ---- 2-b. 숨김 사진은 얼굴 스캔·라벨링에 포함(민감 사진만 제외) ----

    def test_face_scan_candidates_include_hidden_but_not_sensitive(self):
        normal = self.add_photo([(1, "2024/h/IMG_1.JPG", 0)])
        hidden = self.add_photo([(1, "2024/h/IMG_2.JPG", 0)])
        sensitive = self.add_photo([(1, "2024/h/IMG_3.JPG", 0)])
        conn = pix.connect(self.db_path)
        try:
            pix.mark_hidden(conn, [hidden["sha256"]])
            pix.mark_sensitive(conn, [sensitive["sha256"]])
            conn.commit()
            cand = [r[1] for r in pf.scan_candidates(conn)]
            self.assertIn(normal["sha256"], cand)
            self.assertIn(hidden["sha256"], cand)          # 숨김 사진도 얼굴 스캔 대상
            self.assertNotIn(sensitive["sha256"], cand)    # 민감 사진만 계속 제외
            with mock.patch.object(pf, "_load_scan_state", return_value={}):
                pending = [r[1] for r in pf.pending_scan_candidates(conn)]
            self.assertIn(hidden["sha256"], pending)
            self.assertNotIn(sensitive["sha256"], pending)
        finally:
            conn.close()

    # ---- 3. 인물 이름 태그(source='face') · 등록 인물 이름으로 사진 필터 ----

    def test_person_tag_filter_matches_face_tags_and_person_names(self):
        # faces API 로 이름을 지정하면 photo_tags(source='face') 에 이름이 그대로(대소문자 보존) 들어갑니다
        p1 = self.add_photo([(1, "2024/p/IMG_20.JPG", 0)],
                            faces=[(0.1, 0.1, 0.2, 0.2, 0.9, None, None, 0)])
        p2 = self.add_photo([(1, "2024/p/IMG_21.JPG", 0)],
                            faces=[(0.1, 0.1, 0.2, 0.2, 0.9, None, None, 0)])
        p3 = self.add_photo([(1, "2024/p/IMG_22.JPG", 0)],
                            faces=[(0.1, 0.1, 0.2, 0.2, 0.9, None, None, 0)])
        self.make_admin(True)
        r1 = self.call("post", "/api/faces/assign",
                       json={"face_ids": [p1["face_ids"][0]], "name": "Person A"})
        self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True)[:300])
        self.assertEqual(self.scalar("SELECT source FROM photo_tags WHERE sha256 = ? AND tag = ?",
                                     (p1["sha256"], "Person A")), "face")
        # tag_photos=false 로 지정한 얼굴은 photo_tags 에 없어도 등록 인물 이름으로 찾을 수 있어야 합니다
        r2 = self.call("post", "/api/faces/assign",
                       json={"face_ids": [p2["face_ids"][0]], "name": "홍길동", "tag_photos": False})
        self.assertEqual(r2.status_code, 200, r2.get_data(as_text=True)[:300])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?", (p2["sha256"],)), 0)
        r3 = self.call("post", "/api/faces/assign",
                       json={"face_ids": [p3["face_ids"][0]], "name": "Person B"})
        self.assertEqual(r3.status_code, 200)

        # 사진 뷰어에서 인물 이름을 누르면 /api/photos?tag=<이름> 으로 이동 — 대소문자와 관계없이 찾습니다
        for query in ("tag=Person%20A", "tag=person%20a", "tag=PERSON%20A"):
            data = self.call("get", f"/api/photos?{query}").get_json()
            self.assertEqual({it["id"] for it in data["items"]}, {p1["id"]}, query)
        data = self.call("get", "/api/photos?tag=홍길동").get_json()
        self.assertEqual({it["id"] for it in data["items"]}, {p2["id"]})
        data = self.call("get", "/api/photos?tag=Person%20B").get_json()
        self.assertEqual({it["id"] for it in data["items"]}, {p3["id"]})
        self.assertEqual(self.call("get", "/api/photos?tag=없는사람").get_json()["items"], [])


    def test_photo_detail_tag_items_and_viewer_tag_removal_flows(self):
        person_id = self.add_person("홍길동")
        photo = self.add_photo([(1, "2024/t/IMG_30.JPG", 0)],
                               faces=[(0.1, 0.1, 0.2, 0.2, 0.9, person_id, None, 0)])
        conn = pix.connect(self.db_path)
        try:
            for tag, source in (("여행", "user"), ("바다", "ai"), ("홍길동", "face")):
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             (photo["sha256"], tag, source))
            conn.commit()
        finally:
            conn.close()
        self.make_admin(True)
        d = self.call("get", f"/api/photos/{photo['id']}").get_json()
        items = {it["tag"]: it["source"] for it in d["tag_items"]}
        self.assertEqual(items, {"여행": "user", "바다": "ai", "홍길동": "face"})
        self.assertEqual(d["user_tags"], ["여행"])
        self.assertIn("바다", d["ai"]["tags"])
        self.assertIn("홍길동", d["ai"]["tags"])
        self.assertNotIn("여행", d["ai"]["tags"])

        # 일반 태그 ×: POST /api/photos/bulk/tags {ids:[id], add:[], remove:[tag]}
        resp = self.call("post", "/api/photos/bulk/tags", json={"ids": [photo["id"]], "add": [], "remove": ["바다"]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        d = self.call("get", f"/api/photos/{photo['id']}").get_json()
        items = {it["tag"]: it["source"] for it in d["tag_items"]}
        self.assertEqual(items, {"여행": "user", "홍길동": "face"})

        # 인물 라벨 태그 ×: 얼굴을 미분류로 되돌리면(source='face' 태그도 함께 빠짐) — POST /api/faces/<id>/unassign
        resp = self.call("post", f"/api/faces/{photo['face_ids'][0]}/unassign", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        d = self.call("get", f"/api/photos/{photo['id']}").get_json()
        items = {it["tag"]: it["source"] for it in d["tag_items"]}
        self.assertEqual(items, {"여행": "user"})
        # 얼굴 연결은 풀고 다른 사진·등록 인물은 건드리지 않습니다
        self.assertEqual(self.scalar("SELECT person_id FROM photo_faces WHERE id = ?", (photo["face_ids"][0],)), None)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM people WHERE id = ?", (person_id,)), 1)


class PhotoDisconnectedViewerTemplateTest(unittest.TestCase):
    """dashboard.html 배선·JS 구문·도우미 함수 확인."""

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_new_head_and_helper_ids_are_unique_and_viewer_overlay_wired(self):
        for new_id in ("photoFaceOverlay", "photoTagChip"):
            self.assertEqual(TEMPLATE.count(f'id="{new_id}"'), 1, new_id)
        viewer = TEMPLATE.index('id="photoViewer"')
        overlay = TEMPLATE.index('id="photoFaceOverlay"')
        face_modal = TEMPLATE.index('id="facePreviewModal"')
        self.assertLess(viewer, overlay)
        self.assertLess(overlay, face_modal, "얼굴 오버레이가 사진 뷰어 안에 있습니다")
        viewer_block = TEMPLATE[viewer:face_modal]
        self.assertIn('id="photoViewerImg"', viewer_block)
        self.assertIn('id="photoViewerInfo"', viewer_block)

    def test_disconnected_ui_badge_and_db_purge_wiring(self):
        for needle in ('photo-disconnected-badge', '🔌 Disconnected', 'photo-cell.disconnected',
                       'photo-dbpurge-btn', '🗑 DB', 'purgePhotoMissing(this)',
                       '<option value="missing">🔌 로컬에 없는 파일 (Disconnected)</option>',
                       'function showDisconnectedPhotos()', 'showDisconnectedPhotos()',
                       "if (sel.value === 'missing' && !photoState.admin)",
                       'function resetMissingHasFilter()', 'resetMissingHasFilter();',
                       'function photoMissingNoticeHtml(d)', 'photo-missing-notice',
                       '.photo-cell.has-missing .photo-video-badge',
                       "if (missingN > 0) cls.push('has-missing');",
                       "const hasLive = d.has_live_file != null ? !!d.has_live_file : (d.files || []).some((f) => !f.missing);",
                       "if (!hasLive) return;",
                       'DB에서 삭제', 'photoViewerMissingNotice',
                       "data-file-ids=\"${ids}\"", "data-photo-id=\"${Number(d.id)}\"",
                       "fetch('/api/photos/missing/purge'", "body: JSON.stringify({ file_ids: ids })",
                       'async function purgePhotoMissing(btn)', 'if (!confirm(msg)) return;',
                       'data-file-ids="${missingIds.join(\',\')}"',
                       'advanceAfterViewerPurge(photoId);',
                       'removePhotosFromView(gone);',
                       "has_live_file", "missing_file_ids", "missing_file_count",
                       "const disconnected = !!item.disconnected || (missingN > 0 && !hasLive);"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # disconnected 배지·DB 삭제 버튼·뷰어 안내 함수는 media_type 으로 거르지 않습니다 (동영상도 동일)
        notice = self._fn("photoMissingNoticeHtml")
        self.assertNotIn("media_type", notice)
        cell = self._fn("photoCell")
        badge_part = cell[cell.index("const disconnectedBadge = disconnected"):cell.index("const badge =")]
        self.assertNotIn("media_type", badge_part)
        purge_part = cell[cell.index("const dbPurgeBtn = photoState.admin"):cell.index("return `")]
        self.assertNotIn("media_type", purge_part)
        video_fn = self._fn("showViewerVideo")
        self.assertLess(video_fn.index("if (!hasLive) return;"), video_fn.index("v.onloadedmetadata"))

    def test_face_overlay_hover_box_and_person_chip_wiring(self):
        for needle in ('photo-face-overlay', 'photo-face-box', 'photo-face-tag',
                       '.photo-face-box:hover', '.photo-face-box:focus-visible',
                       'photo-face-overlay[hidden]', 'photo-face-box.below',
                       'photoViewerFaces', 'photo-viewer-face-chip',
                       'function photoFaceLabelText(face)', 'function photoFaceIsLabeled(face)',
                       'function renderViewerFaceChips(faces)', 'function renderPhotoFaceOverlay(faces)',
                       'function positionPhotoFaceOverlay()', 'function applyPhotoFaceOverlayTransform()',
                       'async function loadViewerFaces(id, token)',
                       "fetch(`/api/faces/photo/${id}${sens}`", 'clearPhotoFaceOverlay();',
                       'positionPhotoFaceOverlay();', 'applyPhotoFaceOverlayTransform();',
                       'facePreviewBboxPct(face)', 'object-fit: contain',
                       'function openViewerPersonPhotos(name)',
                       "openTagInPhotos(clean, true)", "openTagInPhotos(name, true)",
                       "photoState.personTag = isPerson ? tag : null;",
                       'function renderTagChip()', 'function clearPhotoTag()',
                       'onPhotoTagSelectChange()', 'id="photoTagChip"', 'photo-tag-chip',
                       '👤', '미분류'):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # 얼굴 레이블이 없으면(미분류) 클릭 이동을 붙이지 않고, 레이블이 있으면 인물 사진으로 이동합니다
        body = self._fn("renderPhotoFaceOverlay")
        self.assertIn("const labeled = photoFaceIsLabeled(face);", body)
        self.assertIn("const clickAttr = labeled ?", body)
        self.assertIn("openViewerPersonPhotos(this.dataset.name)", body)
        self.assertIn("data-face-id=\"${fid}\"", body)

    def test_viewer_tag_remove_and_face_unassign_wiring(self):
        for needle in ("function viewerTagSource(tag, items)", "function viewerTagChipHtml(tag, source)",
                       "photo-tag-item", "photo-tag-remove", ".photo-tag.face",
                       "src === 'face' ? ' face' : ''", "👤 ",
                       "removeViewerTag(decodeURIComponent(this.dataset.tag), this.dataset.source)",
                       "if (!photoState.admin) return label;",
                       "async function removeViewerTag(tag, source)",
                       "body: JSON.stringify({ ids: [id], add: [], remove: [clean] })",
                       "source === 'face'", "/api/photos/bulk/tags",
                       "photo-viewer-face-unassign", "photo-face-unassign", "↩ 빼기",
                       "async function unassignViewerFace(faceId)",
                       "/api/faces/${fid}/unassign", "/api/faces/${Number(f.face_id)}/unassign",
                       "photoState.viewerTagSources = {}", "d.tag_items", "tag_items",
                       "viewerTagChipHtml(t, 'user')",
                       "viewerTagChipHtml(t, viewerTagSource(t, d.tag_items))",
                       "if (photoState.viewerId === id) await openPhotoViewer(id);",
                       "refreshAfterFaceScan();"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")

    def test_main_script_passes_esprima_and_no_duplicate_static_ids(self):
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)
        # 템플릿 리터럴 안의 동적 id(${...})를 뺀 정적 id 는 중복이 없어야 합니다
        static_html = re.sub(r"<script>.*?</script>", "", TEMPLATE, flags=re.S)
        ids = [i for i in re.findall(r'\bid="([^"]+)"', static_html) if "${" not in i]
        dups = {i for i in ids if ids.count(i) > 1}
        self.assertEqual(dups, set(), f"중복 id: {dups}")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_photo_cell_renders_disconnected_badge_and_db_button_for_video_and_photo(self):
        ctx = quickjs.Context()
        ctx.eval("var photoState = { admin: true, selected: new Set() };")
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s); };")
        ctx.eval("var formatTakenAt = function (s) { return s || ''; };")
        ctx.eval("var formatDuration = function (s) { return Math.floor((s || 0) / 60) + ':' + String((s || 0) % 60).padStart(2, '0'); };")
        ctx.eval("var photoImgUrl = function () { return ''; };")
        ctx.eval("var photoIsAnimatedGif = function () { return false; };")
        ctx.eval("var photoGifPreviewAttrs = function () { return ''; };")
        ctx.eval("var photoGifBadgeHtml = function () { return ''; };")
        ctx.eval(self._fn("photoCell"))
        video = ctx.eval("photoCell({id: 5, media_type: 'video', duration: 12, disconnected: true, "
                         "has_live_file: false, missing_file_count: 1, missing_file_ids: [99], file_count: 0, "
                         "taken_at: '2026-12-18T09:00:00', rotation: 0, label: null})")
        self.assertIn("photo-cell disconnected has-missing", video)
        self.assertIn("🔌 Disconnected", video)
        self.assertIn("photo-video-badge", video)
        self.assertIn("▶ 0:12", video)
        self.assertIn("photo-dbpurge-btn", video)
        self.assertIn('data-file-ids="99"', video)
        self.assertIn('data-photo-id="5"', video)
        self.assertIn('data-disconnected="1"', video)
        self.assertIn("purgePhotoMissing(this)", video)
        photo = ctx.eval("photoCell({id: 6, media_type: 'image', disconnected: true, has_live_file: false, "
                          "missing_file_count: 1, missing_file_ids: [77], file_count: 0, "
                          "taken_at: '2026-12-18T09:00:00', rotation: 0, label: null})")
        self.assertIn("photo-cell disconnected has-missing", photo)
        self.assertIn("🔌 Disconnected", photo)
        self.assertIn('data-file-ids="77"', photo)
        self.assertNotIn("photo-video-badge", photo)
        ctx.eval("photoState = { admin: false, selected: new Set() };")
        user_video = ctx.eval("photoCell({id: 5, media_type: 'video', duration: 12, disconnected: true, "
                               "has_live_file: false, missing_file_count: 1, missing_file_ids: [99], file_count: 0, "
                               "taken_at: '2026-12-18T09:00:00', rotation: 0, label: null})")
        self.assertIn("🔌 Disconnected", user_video)
        self.assertNotIn("photo-dbpurge-btn", user_video)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_helpers_for_face_label_and_missing_notice(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s).replace(/[&<>\"']/g, "
                 "function (c) { return ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'})[c]; }); };")
        ctx.eval(self._fn("photoFaceLabelText") + "\n" + self._fn("photoFaceIsLabeled"))
        self.assertEqual(ctx.eval("photoFaceLabelText({person_name: '홍길동'})"), "홍길동")
        self.assertEqual(ctx.eval("photoFaceLabelText({person_name: '  '})"), "미분류")
        self.assertEqual(ctx.eval("photoFaceLabelText({})"), "미분류")
        self.assertTrue(ctx.eval("photoFaceIsLabeled({person_name: 'Person A'})"))
        self.assertFalse(ctx.eval("photoFaceIsLabeled({person_name: '   '})"))
        self.assertFalse(ctx.eval("photoFaceIsLabeled({})"))

        ctx.eval("var photoState = { admin: true };")
        ctx.eval(self._fn("photoMissingNoticeHtml"))
        html = ctx.eval("photoMissingNoticeHtml({id: 12, has_live_file: false, files: ["
                        "{id: 5, missing: 1, media: 'SSD', rel_path: '2024/a/IMG_1.JPG'}, "
                        "{id: 6, missing: 1, media: 'HDD', rel_path: 'backup/IMG_1.JPG'}]})")
        self.assertIn("🔌 Disconnected", html)
        self.assertIn('data-file-ids="5,6"', html)
        self.assertIn('data-photo-id="12"', html)
        self.assertIn('data-disconnected="1"', html)
        self.assertIn("DB에서 삭제", html)
        partial = ctx.eval("photoMissingNoticeHtml({id: 12, has_live_file: true, files: ["
                           "{id: 5, missing: 1, media: 'SSD', rel_path: '2024/a/IMG_1.JPG'}, "
                           "{id: 7, missing: 0, media: 'SSD', rel_path: '2024/b/IMG_1.JPG'}]})")
        self.assertIn("사라진 파일 1개", partial)
        self.assertIn('data-disconnected="0"', partial)
        no_missing = ctx.eval("photoMissingNoticeHtml({id: 12, has_live_file: true, files: ["
                              "{id: 7, missing: 0, media: 'SSD', rel_path: 'x.JPG'}]})")
        self.assertEqual(no_missing, "")
        ctx.eval("photoState = { admin: false };")
        no_btn = ctx.eval("photoMissingNoticeHtml({id: 12, has_live_file: false, files: ["
                          "{id: 5, missing: 1, media: 'SSD', rel_path: 'x.JPG'}]})")
        self.assertIn("🔌 Disconnected", no_btn)
        self.assertNotIn("DB에서 삭제", no_btn)
        # 동영상(media_type='video')도 같은 안내줄과 DB 삭제 버튼이 나옵니다
        ctx.eval("photoState = { admin: true };")
        video_notice = ctx.eval("photoMissingNoticeHtml({id: 13, media_type: 'video', has_live_file: false, "
                                "files: [{id: 8, missing: 1, media: 'SSD', rel_path: '2024/v/clip.MP4'}]})")
        self.assertIn("🔌 Disconnected", video_notice)
        self.assertIn("DB에서 삭제", video_notice)
        self.assertIn('data-file-ids="8"', video_notice)
        self.assertIn('data-photo-id="13"', video_notice)

        # 뷰어 태그 칩 × / 인물 태그 출처 구분
        ctx.eval("photoState = { admin: true, viewerTagSources: {} };")
        ctx.eval(self._fn("viewerTagSource") + "\n" + self._fn("viewerTagChipHtml"))
        self.assertEqual(ctx.eval("viewerTagSource('홍길동', [{tag: '홍길동', source: 'face'}])"), "face")
        self.assertEqual(ctx.eval("viewerTagSource('바다', [{tag: '바다', source: 'ai'}])"), "ai")
        self.assertEqual(ctx.eval("viewerTagSource('몰라', [{tag: '바다', source: 'ai'}])"), "ai")
        ctx.eval("photoState.viewerTagSources = { '홍길동': 'face' };")
        self.assertEqual(ctx.eval("viewerTagSource('홍길동', null)"), "face")
        user_chip = ctx.eval("viewerTagChipHtml('여행', 'user')")
        self.assertIn("photo-tag user", user_chip)
        self.assertIn("photo-tag-remove", user_chip)
        self.assertIn('data-source="user"', user_chip)
        self.assertIn("removeViewerTag", user_chip)
        face_chip = ctx.eval("viewerTagChipHtml('홍길동', 'face')")
        self.assertIn("photo-tag face", face_chip)
        self.assertIn("👤 홍길동", face_chip)
        self.assertIn('data-source="face"', face_chip)
        ctx.eval("photoState = { admin: false, viewerTagSources: {} };")
        plain = ctx.eval("viewerTagChipHtml('여행', 'user')")
        self.assertNotIn("photo-tag-remove", plain)
        self.assertNotIn("×", plain)


if __name__ == "__main__":
    unittest.main()
