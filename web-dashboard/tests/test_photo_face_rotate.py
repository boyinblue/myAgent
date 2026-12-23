#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""🔄 사진 회전 시 얼굴 인식 박스(photo_faces.bbox) 좌표 회전 회귀 테스트

- photo_faces.bbox 는 검출 당시 사진이 보이던 방향(EXIF 회전 + 그때의 보기 회전) 기준 정규화 좌표다.
  POST /api/photos/<id>/rotate 가 photo_flags.rotation 을 바꿀 때 같은 sha256 의 photo_faces bbox 도
  같이 돌려야 뷰어의 얼굴 박스·얼굴 크롭·다시 스캔의 IoU 비교가 어긋나지 않는다.
- rotate_bbox_cw: 시계 방향 90°(-90° = 270°)·180° 변환과 4번 90° 회전 시 원복.
- 회전 API: 90·-90·180 누적, 무시(ignored)·수동(manual) 얼굴도 함께, 다른 사진(shas)은 그대로, 비관리자 403.
- 얼굴 크롭: 회전된 사진에서 바뀐 bbox 로 자르면 얼굴(초록 표식) 가운데가 잘린다.
- store_detected_faces: 검출에 쓴 회전(rotation 인자)과 저장 시점의 photo_flags.rotation 이 다르면
  (검출 도중 사진을 돌린 경우) bbox 를 그 차이만큼 돌려 저장한다.
- 템플릿: rotatePhoto 가 뷰어의 얼굴 박스를 새 bbox 로 다시 불러온다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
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
for path in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_faces as pf  # noqa: E402
import photos  # noqa: E402
import faces as faces_api  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class RotateBboxMathTest(unittest.TestCase):
    """rotate_bbox_cw 정규화 bbox 변환 (시계 방향)."""

    def test_clockwise_90(self):
        # 왼쪽·위(x 0.1, y 0.2, w 0.3, h 0.4) → 시계 90° 뒤 오른쪽·위 (1-y-h, x, h, w)
        self.assertEqual(pf.rotate_bbox_cw(0.1, 0.2, 0.3, 0.4, 90), (0.4, 0.1, 0.4, 0.3))

    def test_counter_clockwise_90_is_270_clockwise(self):
        # degrees=-90 (270° 시계) → (y, 1-x-w, h, w)
        self.assertEqual(pf.rotate_bbox_cw(0.1, 0.2, 0.3, 0.4, -90), (0.2, 0.6, 0.4, 0.3))
        self.assertEqual(pf.rotate_bbox_cw(0.1, 0.2, 0.3, 0.4, 270), (0.2, 0.6, 0.4, 0.3))

    def test_180(self):
        self.assertEqual(pf.rotate_bbox_cw(0.1, 0.2, 0.3, 0.4, 180), (0.6, 0.4, 0.3, 0.4))

    def test_zero_and_360_are_identity(self):
        box = (0.1, 0.2, 0.3, 0.4)
        self.assertEqual(pf.rotate_bbox_cw(*box, 0), box)
        self.assertEqual(pf.rotate_bbox_cw(*box, 360), box)

    def test_four_quarter_turns_restore(self):
        box = (0.123, 0.234, 0.345, 0.456)
        cur = box
        for _ in range(4):
            cur = pf.rotate_bbox_cw(*cur, 90)
        for a, b in zip(cur, box):
            self.assertAlmostEqual(a, b, places=5)
        # -90 뒤 +90 도 원래 자리
        cur = pf.rotate_bbox_cw(*pf.rotate_bbox_cw(*box, -90), 90)
        for a, b in zip(cur, box):
            self.assertAlmostEqual(a, b, places=5)

    def test_box_center_follows_clockwise_point_rotation(self):
        x, y, w, h = 0.1, 0.2, 0.3, 0.4
        cx, cy = x + w / 2, y + h / 2
        # 시계 90°: 점 (px, py) → (1 - py, px)
        nx, ny, nw, nh = pf.rotate_bbox_cw(x, y, w, h, 90)
        self.assertAlmostEqual(nx + nw / 2, 1 - cy, places=6)
        self.assertAlmostEqual(ny + nh / 2, cx, places=6)

    def test_edges_are_clamped_inside_unit_square(self):
        nx, ny, nw, nh = pf.rotate_bbox_cw(0.7, 0.8, 0.3, 0.2, 90)
        self.assertEqual((nx, ny, nw, nh), (0.0, 0.7, 0.2, 0.3))
        for v in (nx, ny, nw, nh):
            self.assertGreaterEqual(v, 0.0)
            self.assertLessEqual(v, 1.0)

    def test_invalid_angle_raises(self):
        with self.assertRaises(ValueError):
            pf.rotate_bbox_cw(0.1, 0.2, 0.3, 0.4, 45)


class FaceRotateApiTest(unittest.TestCase):
    """POST /api/photos/<id>/rotate 가 photo_faces bbox 를 함께 돌립니다."""

    BOX = (0.1, 0.2, 0.3, 0.4)
    IGNORED_BOX = (0.05, 0.06, 0.1, 0.12)
    MANUAL_BOX = (0.5, 0.5, 0.2, 0.25)
    OTHER_BOX = (0.3, 0.3, 0.2, 0.2)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.crop_dir = Path(self.tmp.name) / "face_crops"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        now = pix.now_iso()
        self.sha = hashlib.sha256(b"face-rotate-photo").hexdigest()
        self.other_sha = hashlib.sha256(b"face-rotate-other").hexdigest()
        self.photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, orientation, "
            "taken_at, first_indexed_at) VALUES (?, 1000, 'JPEG', 'image', 400, 200, 1, ?, ?)",
            (self.sha, "2026-12-21T09:00:00", now)).lastrowid
        conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (self.photo_id, "2026/12/IMG_ROT.JPG", "IMG_ROT.JPG"))
        self.other_photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, orientation, "
            "taken_at, first_indexed_at) VALUES (?, 1000, 'JPEG', 'image', 400, 200, 1, ?, ?)",
            (self.other_sha, "2026-12-21T09:01:00", now)).lastrowid
        conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (self.other_photo_id, "2026/12/IMG_OTHER.JPG", "IMG_OTHER.JPG"))

        def add_face(sha, box, *, ignored=0, source="auto"):
            cur = conn.execute(
                """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                            person_id, cluster_id, source, ignored, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 0.9, NULL, NULL, NULL, ?, ?, ?, ?)""",
                (sha, *box, source, ignored, now, now))
            return cur.lastrowid

        self.face_id = add_face(self.sha, self.BOX)
        self.ignored_face_id = add_face(self.sha, self.IGNORED_BOX, ignored=1)
        self.manual_face_id = add_face(self.sha, self.MANUAL_BOX, source="manual")
        self.other_face_id = add_face(self.other_sha, self.OTHER_BOX)
        conn.commit()
        conn.close()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        for p in (
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(faces_api, "CROP_CACHE_DIR", self.crop_dir),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess["role"] = "admin"
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def rotate(self, degrees, photo_id=None):
        return self.call("post", f"/api/photos/{photo_id or self.photo_id}/rotate", json={"degrees": degrees})

    def boxes(self, face_ids):
        conn = sqlite3.connect(self.db_path)
        try:
            out = []
            for fid in face_ids:
                row = conn.execute(
                    "SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE id = ?", (fid,)).fetchone()
                out.append(tuple(float(v) for v in row))
            return out
        finally:
            conn.close()

    def assertBoxAlmostEqual(self, got, want, places=5):
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=places)

    def test_non_admin_cannot_rotate_and_boxes_stay(self):
        self.make_admin(False)
        resp = self.rotate(90)
        self.assertEqual(resp.status_code, 403)
        self.assertBoxAlmostEqual(self.boxes([self.face_id])[0], self.BOX)

    def test_rotate_90_moves_all_face_boxes_clockwise(self):
        self.make_admin(True)
        resp = self.rotate(90)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["rotation"], 90)
        got = self.boxes([self.face_id, self.ignored_face_id, self.manual_face_id])
        self.assertBoxAlmostEqual(got[0], pf.rotate_bbox_cw(*self.BOX, 90))
        self.assertBoxAlmostEqual(got[1], pf.rotate_bbox_cw(*self.IGNORED_BOX, 90))   # 무시한 얼굴도 자리 유지
        self.assertBoxAlmostEqual(got[2], pf.rotate_bbox_cw(*self.MANUAL_BOX, 90))    # manual 얼굴도 함께
        # 다른 사진(sha256)의 얼굴은 그대로
        self.assertBoxAlmostEqual(self.boxes([self.other_face_id])[0], self.OTHER_BOX)

    def test_rotate_minus_90_then_plus_90_restores(self):
        self.make_admin(True)
        self.assertEqual(self.rotate(-90).get_json()["rotation"], 270)
        self.assertBoxAlmostEqual(self.boxes([self.face_id])[0], pf.rotate_bbox_cw(*self.BOX, -90))
        self.assertEqual(self.rotate(90).get_json()["rotation"], 0)
        self.assertBoxAlmostEqual(self.boxes([self.face_id])[0], self.BOX)

    def test_rotate_180(self):
        self.make_admin(True)
        self.assertEqual(self.rotate(180).get_json()["rotation"], 180)
        self.assertBoxAlmostEqual(self.boxes([self.face_id])[0], pf.rotate_bbox_cw(*self.BOX, 180))

    def test_four_quarter_turns_restore_boxes_and_rotation(self):
        self.make_admin(True)
        for i in range(4):
            resp = self.rotate(90)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["rotation"], ((i + 1) * 90) % 360)
        self.assertBoxAlmostEqual(self.boxes([self.face_id])[0], self.BOX)
        self.assertBoxAlmostEqual(self.boxes([self.ignored_face_id])[0], self.IGNORED_BOX)
        self.assertBoxAlmostEqual(self.boxes([self.manual_face_id])[0], self.MANUAL_BOX)

    def test_faces_photo_api_returns_rotated_bbox(self):
        self.make_admin(True)
        self.assertEqual(self.rotate(90).status_code, 200)
        resp = self.call("get", f"/api/faces/photo/{self.photo_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["rotation"], 90)
        # ignored 얼굴은 빠지고, 남은 얼굴들의 bbox 가 돌아간 좌표로 온다
        by_id = {int(f["face_id"]): f for f in data["faces"]}
        self.assertNotIn(self.ignored_face_id, by_id)
        bx = by_id[self.face_id]
        self.assertBoxAlmostEqual((bx["bbox_x"], bx["bbox_y"], bx["bbox_w"], bx["bbox_h"]),
                                  pf.rotate_bbox_cw(*self.BOX, 90))

    def test_rotation_history_mentions_rotated_face_boxes(self):
        self.make_admin(True)
        self.assertEqual(self.rotate(90).status_code, 200)
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT detail FROM photo_history WHERE photo_id = ? AND event_type = 'rotated'",
                (self.photo_id,)).fetchall()
        finally:
            conn.close()
        self.assertTrue(rows)
        self.assertIn("얼굴 박스 3개 함께 회전", rows[-1][0])


class FaceCropAfterRotateTest(unittest.TestCase):
    """회전된 사진에서 바뀐 bbox 로 자른 얼굴 크롭이 얼굴 한가운데를 잡습니다."""

    def test_crop_after_90_rotation_follows_rotated_bbox(self):
        from PIL import Image
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / "face.jpg"
        img = Image.new("RGB", (200, 100), (0, 0, 255))          # 파란 바탕
        for px in range(20, 40):                                  # 초록 얼굴 표식: x 0.1~0.2, y 0.2~0.4
            for py in range(20, 40):
                img.putpixel((px, py), (0, 255, 0))
        img.save(src, "JPEG", quality=98)
        old_box = (0.1, 0.2, 0.1, 0.2)
        new_box = pf.rotate_bbox_cw(*old_box, 90)
        self.assertEqual(new_box, (0.6, 0.1, 0.2, 0.1))

        def center_pixel(data):
            crop = Image.open(io.BytesIO(data)).convert("RGB")
            return crop.getpixel((crop.width // 2, crop.height // 2))

        good = center_pixel(faces_api.render_face_crop(str(src), *new_box, rotation=90, size=160))
        self.assertGreater(good[1], 150)          # 초록 얼굴
        self.assertLess(good[2], 110)
        stale = center_pixel(faces_api.render_face_crop(str(src), *old_box, rotation=90, size=160))
        self.assertLess(stale[1], 110)            # 돌리지 않은 옛 bbox 는 파란 바탕


class StoreDetectedFacesRotationTest(unittest.TestCase):
    """검출 도중 사진을 돌린 경우 store_detected_faces 가 bbox 를 현재 보기 방향으로 돌려 저장합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.sha = hashlib.sha256(b"face-store-rotation").hexdigest()
        self.box = (0.1, 0.2, 0.3, 0.4)

    def set_rotation(self, rotation):
        conn = pix.connect(self.db_path)
        conn.execute(
            "INSERT INTO photo_flags (sha256, rotation, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(sha256) DO UPDATE SET rotation = excluded.rotation",
            (self.sha, rotation, pix.now_iso()))
        conn.commit()
        conn.close()

    def store_and_read(self, rotation_arg):
        conn = pix.connect(self.db_path)
        try:
            res = pf.store_detected_faces(conn, self.sha, [
                {"norm_bbox": list(self.box), "score": 0.9}], rotation=rotation_arg)
            self.assertEqual(res["stored"], 1)
            row = conn.execute(
                "SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE sha256 = ?", (self.sha,)).fetchone()
            return tuple(float(v) for v in row)
        finally:
            conn.close()

    def test_store_rotates_bbox_when_photo_rotated_during_detection(self):
        self.set_rotation(90)
        got = self.store_and_read(rotation_arg=0)     # 검출은 0° 에서, 저장 시점 회전은 90°
        want = pf.rotate_bbox_cw(*self.box, 90)
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=5)

    def test_store_keeps_bbox_when_rotation_matches(self):
        self.set_rotation(90)
        got = self.store_and_read(rotation_arg=90)    # 검출도 90° 회전본에서 → 그대로 저장
        for a, b in zip(got, self.box):
            self.assertAlmostEqual(a, b, places=5)

    def test_store_without_photo_flags_row_keeps_bbox(self):
        got = self.store_and_read(rotation_arg=0)     # 회전 기록 없는 사진
        for a, b in zip(got, self.box):
            self.assertAlmostEqual(a, b, places=5)


class RotateViewerFaceOverlayTemplateTest(unittest.TestCase):
    def test_rotate_photo_reloads_viewer_faces(self):
        m = re.search(r"async function rotatePhoto\(id, degrees\) \{.*?\n  \}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, "rotatePhoto 함수를 찾지 못했습니다")
        body = m.group(0)
        self.assertIn("loadViewerFaces(id, photoState.viewerToken);", body)
        self.assertIn("viewed.media_type !== 'video'", body)


if __name__ == "__main__":
    unittest.main()
