#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""✂️ 비파괴 크롭 · 🔲 비파괴 강조 박스 회귀 테스트

- photo_flags.crop_json / highlights_json 컬럼 자동 마이그레이션 (예전 DB 에도 ALTER TABLE)
- 정규화 좌표(0~1) 검증·클램핑, 최소 크기, 최대 20개, 색상 #rrggbb, 라벨 길이 제한
- POST /api/photos/<id>/crop  — 저장 / {reset:true} / {"crop":null} / JSON null 해제, 권한 401·403, 잘못된 좌표 400
- POST /api/photos/<id>/highlights — 전체 교체 저장 / 빈 배열 해제, 권한 401·403, 잘못된 입력 400
- GET /api/photos/<id> 응답에 crop · highlights · edit_sig 포함
- photo_history 에 cropped / highlighted 기록 (actor: 로그인 사용자)
- 썸네일 캐시 키: crop=NULL·highlights=NULL 이면 기존 파일 이름 그대로, 편집이 있으면 _c<hash> 붙음
- /api/photos/<id>/image: 기본 = 크롭·강조 반영, raw=1 = 크롭 전 전체(회전만), crop_only=1 = 크롭만
- /api/photos/<id>/download: 기본·orig=1 = 원본 파일 그대로, rendered=1 = 편집 반영 JPEG
- 원본 파일과 sha256 은 어떤 요청 뒤에도 바뀌지 않음
- dashboard.html: 편집 레이어·도구 막대·편집 모드 키/드래그 차단 마크업

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_crop_highlights.py' -v
"""

import hashlib
import io
import json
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
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
from PIL import Image  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _make_split_png(path: Path, w=400, h=200):
    """왼쪽 절반은 빨강, 오른쪽 절반은 파랑인 PNG."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (w, h), (20, 20, 220))
    red = Image.new("RGB", (w // 2, h), (220, 20, 20))
    img.paste(red, (0, 0))
    img.save(path, "PNG")
    return path


class CropHighlightSchemaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"

    def test_new_db_has_crop_and_highlights_columns(self):
        conn = pix.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertIn("crop_json", cols)
            self.assertIn("highlights_json", cols)
        finally:
            conn.close()

    def test_old_db_without_columns_is_migrated(self):
        conn = pix.connect(self.db_path)
        conn.execute("ALTER TABLE photo_flags DROP COLUMN crop_json")
        conn.execute("ALTER TABLE photo_flags DROP COLUMN highlights_json")
        conn.commit()
        conn.close()
        conn = pix.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")}
            self.assertIn("crop_json", cols)
            self.assertIn("highlights_json", cols)
        finally:
            conn.close()

    def test_history_labels_added(self):
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["cropped"][0], "크롭")
        self.assertEqual(pix.PHOTO_HISTORY_LABELS["highlighted"][0], "강조 박스")


class CropHighlightSignatureTest(unittest.TestCase):
    SHA = "a" * 64

    def test_thumb_path_keeps_legacy_name_without_edits(self):
        self.assertEqual(pix.thumb_path(self.SHA, "s").name, f"{self.SHA}.jpg")
        self.assertEqual(pix.thumb_path(self.SHA, "s", 90).name, f"{self.SHA}_r90.jpg")
        self.assertEqual(pix.thumb_path(self.SHA, "s", 0, "").name, f"{self.SHA}.jpg")

    def test_edit_signature_empty_when_no_edits(self):
        self.assertEqual(pix.edit_signature(None, None), "")
        self.assertEqual(pix.edit_signature("", "[]"), "")
        self.assertEqual(pix.edit_signature(json.dumps({"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.5}), "[]").__len__(), 10)

    def test_edit_signature_changes_with_edits(self):
        c1 = pix.edit_signature({"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.5}, None)
        c2 = pix.edit_signature({"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.5}, None)
        hl = pix.edit_signature(None, [{"id": "a", "x": 0.2, "y": 0.3, "w": 0.25, "h": 0.15,
                                        "color": "#ef4444", "label": "메모"}])
        self.assertNotEqual(c1, c2)
        self.assertNotEqual(c1, hl)
        self.assertTrue(c1 and c2 and hl)
        path = pix.thumb_path(self.SHA, "s", 90, c1)
        self.assertEqual(path.name, f"{self.SHA}_r90_c{c1}.jpg")

    def test_parse_crop_clamps_and_min_size(self):
        self.assertIsNone(pix.parse_crop("not json"))
        self.assertIsNone(pix.parse_crop({"x": 0, "y": 0, "w": 0, "h": 0.5}))
        c = pix.parse_crop({"x": 0.9, "y": -0.2, "w": 0.5, "h": 0.01})
        self.assertEqual(c["x"], 0.5)
        self.assertEqual(c["y"], 0.0)
        self.assertEqual(c["w"], 0.5)
        self.assertEqual(c["h"], pix.EDIT_MIN_CROP)

    def test_parse_highlights_skips_bad_items_and_caps(self):
        raw = [
            {"id": "a", "x": 0.2, "y": 0.3, "w": 0.25, "h": 0.15, "color": "#EF4444", "label": "선택 메모"},
            {"x": 0.1, "y": 0.1, "w": -1, "h": 0.1},           # 잘못된 크기 → 건너뜀
            "nope",                                            # 객체 아님 → 건너뜀
            {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "color": "red"},
        ]
        out = pix.parse_highlights(raw)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["color"], "#ef4444")
        self.assertEqual(out[0]["label"], "선택 메모")
        self.assertEqual(out[1]["color"], pix.EDIT_COLORS[0])   # 잘못된 색상은 기본 빨강
        many = [{"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1}] * 25
        self.assertEqual(len(pix.parse_highlights(many)), pix.EDIT_MAX_HIGHLIGHTS)


class ThumbnailRenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = mock.patch.object(pix, "THUMB_DIR", self.root / "thumbs")
        p.start()
        self.addCleanup(p.stop)
        self.src = _make_split_png(self.root / "IMG.SPLIT.png")

    def test_make_thumbnail_crop_uses_cropped_region_only(self):
        dest = pix.thumb_path("split", "s", 0, pix.edit_signature({"x": 0, "y": 0, "w": 0.5, "h": 1}, None))
        pix.make_thumbnail(self.src, dest, "s", 0, {"x": 0, "y": 0, "w": 0.5, "h": 1}, None)
        with Image.open(dest) as img:
            self.assertEqual(img.size, (200, 200))
            px = img.convert("RGB").getpixel((100, 100))
            self.assertGreater(px[0], 180)
            self.assertLess(px[2], 80)

    def test_make_thumbnail_draws_highlight_border(self):
        dest = pix.thumb_path("split", "s", 0, pix.edit_signature(None, [{"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5,
                                                                          "color": "#22c55e", "label": ""}]))
        box = [{"id": "h1", "x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5, "color": "#22c55e", "label": ""}]
        pix.make_thumbnail(self.src, dest, "s", 0, None, box)
        with Image.open(dest) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            border = rgb.getpixel((int(w * 0.25), int(h * 0.5)))
            self.assertGreater(border[1], 150)   # 초록 테두리
            self.assertLess(border[0], 100)
            center = rgb.getpixel((int(w * 0.6), int(h * 0.5)))
            self.assertGreater(center[2], 180)   # 안쪽은 원래의 파랑

    def test_make_thumbnail_without_edits_unchanged_size(self):
        dest = pix.thumb_path("split", "s")
        pix.make_thumbnail(self.src, dest, "s", 0)
        with Image.open(dest) as img:
            self.assertEqual(img.size, (320, 160))


class CropHighlightApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.users_db = self.root / "users.db"
        self.db_path = self.root / "photo_index.db"
        self.media_root = self.root / "media"
        self.src = _make_split_png(self.media_root / "2026" / "12" / "IMG_CROP.png")
        self.orig_bytes = self.src.read_bytes()
        self.orig_sha = hashlib.sha256(self.orig_bytes).hexdigest()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, width, height) "
            "VALUES (?, ?, 'PNG', 'image', '2026-12-18T09:00:00', ?, 400, 200)",
            (self.orig_sha, len(self.orig_bytes), pix.now_iso())).lastrowid
        conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                     "VALUES (?, 1, '2026/12/IMG_CROP.png', 'IMG_CROP.png', 0)", (self.photo_id,))
        conn.commit()
        conn.close()

        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(pix, "THUMB_DIR", self.root / "thumbs")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(photos, "_source_path", side_effect=lambda conn, cfg, pid: self.src if pid == self.photo_id else None)
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        self.admin = users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        self.viewer = users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def get_closed(self, path):
        """GET 응답을 돌려주고 테스트가 끝나면 열린 파일 핸들을 닫습니다 (send_file ResourceWarning 방지)."""
        resp = self.call("get", path)
        self.addCleanup(resp.close)
        return resp

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = bool(on)
            if on:
                sess["admin_last_active"] = time.time()

    def flags(self):
        conn = pix.connect(self.db_path)
        try:
            row = conn.execute("SELECT crop_json, highlights_json, rotation FROM photo_flags WHERE sha256 = ?",
                               (self.orig_sha,)).fetchone()
            return dict(row) if row else {"crop_json": None, "highlights_json": None, "rotation": 0}
        finally:
            conn.close()

    # ---- 권한 ----

    def test_unauthenticated_is_401(self):
        for path, body in ((f"/api/photos/{self.photo_id}/crop", {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5}),
                           (f"/api/photos/{self.photo_id}/highlights", {"boxes": []})):
            resp = self.call("post", path, json=body)
            self.assertEqual(resp.status_code, 401, resp.get_data(as_text=True)[:200])
            self.assertEqual((resp.get_json() or {}).get("code"), "login_required")

    def test_non_admin_is_403(self):
        login_viewer(self.client)
        with self.client.session_transaction() as sess:
            sess["role"] = "user"
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        resp = self.call("post", f"/api/photos/{self.photo_id}/highlights", json={"boxes": []})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

    # ---- 크롭 ----

    def test_crop_save_detail_history_and_reset_variants(self):
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop",
                         json={"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.5})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["crop"], {"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.5})
        self.assertTrue(data["edit_sig"])
        self.assertEqual(json.loads(self.flags()["crop_json"]), data["crop"])

        detail = self.call("get", f"/api/photos/{self.photo_id}").get_json()
        self.assertEqual(detail["crop"], data["crop"])
        self.assertEqual(detail["highlights"], [])
        self.assertEqual(detail["edit_sig"], data["edit_sig"])
        self.assertNotIn("crop_json", detail)

        hist = self.call("get", f"/api/photos/{self.photo_id}/history").get_json()
        ev = [e for e in hist["events"] if e["event_type"] == "cropped"][0]
        self.assertEqual(ev["label"], "크롭")
        self.assertEqual(ev["actor"], "boss")
        self.assertIn("0.10", ev["detail"])

        # {reset:true}
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop", json={"reset": True})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.get_json()["crop"])
        self.assertEqual(resp.get_json()["edit_sig"], "")
        self.assertIsNone(self.flags()["crop_json"])

        # {"crop": null}
        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0.2, "y": 0.2, "w": 0.4, "h": 0.4})
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop", json={"crop": None})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.flags()["crop_json"])

        # JSON null 본문
        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0.2, "y": 0.2, "w": 0.4, "h": 0.4})
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop", data="null", content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertIsNone(self.flags()["crop_json"])
        self.assertIsNone(resp.get_json()["crop"])

    def test_crop_boundary_clamping_and_min_size(self):
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{self.photo_id}/crop",
                         json={"x": 0.95, "y": -0.3, "w": 0.5, "h": 0.01})
        self.assertEqual(resp.status_code, 200)
        c = resp.get_json()["crop"]
        self.assertEqual(c["x"], 0.5)
        self.assertEqual(c["y"], 0.0)
        self.assertEqual(c["w"], 0.5)
        self.assertEqual(c["h"], pix.EDIT_MIN_CROP)
        self.assertLessEqual(c["x"] + c["w"], 1.0)
        self.assertLessEqual(c["y"] + c["h"], 1.0)

    def test_crop_invalid_coords_are_400(self):
        self.make_admin(True)
        bad = [
            {}, {"x": 0.1, "y": 0.1, "w": 0.5}, {"x": "a", "y": 0.1, "w": 0.5, "h": 0.5},
            {"x": 0.1, "y": 0.1, "w": 0, "h": 0.5}, {"x": 0.1, "y": 0.1, "w": 0.5, "h": -0.2},
            {"x": True, "y": 0.1, "w": 0.5, "h": 0.5}, {"x": None, "y": 0.1, "w": 0.5, "h": 0.5},
        ]
        for body in bad:
            resp = self.call("post", f"/api/photos/{self.photo_id}/crop", json=body)
            self.assertEqual(resp.status_code, 400, f"{body} → {resp.status_code} {resp.get_data(as_text=True)[:120]}")
            self.assertIn("error", resp.get_json())
        # NaN / Infinity
        for raw in ('{"x": NaN, "y": 0.1, "w": 0.5, "h": 0.5}', '{"x": 0.1, "y": Infinity, "w": 0.5, "h": 0.5}'):
            resp = self.call("post", f"/api/photos/{self.photo_id}/crop", data=raw, content_type="application/json")
            self.assertEqual(resp.status_code, 400, raw)
        self.assertIsNone(self.flags()["crop_json"])

    # ---- 강조 박스 ----

    def test_highlights_save_replace_clear_and_history(self):
        self.make_admin(True)
        boxes = [
            {"id": "a", "x": 0.2, "y": 0.3, "w": 0.25, "h": 0.15, "color": "#EF4444", "label": "선택 메모"},
            {"x": 0.5, "y": 0.5, "w": 0.2, "h": 0.2, "color": "#22c55e", "label": "  둘째  "},
        ]
        resp = self.call("post", f"/api/photos/{self.photo_id}/highlights", json={"boxes": boxes})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(len(data["highlights"]), 2)
        self.assertEqual(data["highlights"][0]["color"], "#ef4444")
        self.assertEqual(data["highlights"][1]["label"], "둘째")
        self.assertTrue(data["highlights"][1]["id"])
        self.assertTrue(data["edit_sig"])
        stored = json.loads(self.flags()["highlights_json"])
        self.assertEqual(len(stored), 2)

        detail = self.call("get", f"/api/photos/{self.photo_id}").get_json()
        self.assertEqual(detail["highlights"], data["highlights"])

        hist = self.call("get", f"/api/photos/{self.photo_id}/history").get_json()
        ev = [e for e in hist["events"] if e["event_type"] == "highlighted"][0]
        self.assertEqual(ev["label"], "강조 박스")
        self.assertEqual(ev["actor"], "boss")
        self.assertIn("2개", ev["detail"])

        # 전체 교체
        resp = self.call("post", f"/api/photos/{self.photo_id}/highlights",
                         json={"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "color": "#3b82f6"}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.call("get", f"/api/photos/{self.photo_id}").get_json()["highlights"]), 1)

        # 빈 배열 = 모두 해제
        resp = self.call("post", f"/api/photos/{self.photo_id}/highlights", json={"boxes": []})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["highlights"], [])
        self.assertEqual(resp.get_json()["edit_sig"], "")
        self.assertIsNone(self.flags()["highlights_json"])
        hist = self.call("get", f"/api/photos/{self.photo_id}/history").get_json()
        self.assertIn("모두 해제", hist["events"][0]["detail"])

    def test_highlights_validation(self):
        self.make_admin(True)
        bad_bodies = [
            {}, {"boxes": "nope"}, {"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2}]},
            {"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "color": "red"}]},
            {"boxes": [{"x": 0.1, "y": 0.1, "w": -0.2, "h": 0.2}]},
            {"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "label": 123}]},
            {"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}] * 21},
        ]
        for body in bad_bodies:
            resp = self.call("post", f"/api/photos/{self.photo_id}/highlights", json=body)
            self.assertEqual(resp.status_code, 400, f"{str(body)[:60]} → {resp.status_code}")
            self.assertIn("error", resp.get_json())
        # label 은 80자로 제한
        resp = self.call("post", f"/api/photos/{self.photo_id}/highlights",
                         json={"boxes": [{"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "label": "가" * 200}]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["highlights"][0]["label"]), pix.EDIT_LABEL_MAX)

    # ---- 이미지 · 캐시 · 다운로드 ----

    def test_image_cache_key_raw_and_rendered(self):
        self.make_admin(True)
        thumbs = pix.THUMB_DIR / "s"

        # 편집 전: 기존 캐시 파일 이름 그대로
        resp = self.get_closed(f"/api/photos/{self.photo_id}/image?size=s")
        self.assertEqual(resp.status_code, 200)
        legacy = thumbs / f"{self.orig_sha}.jpg"
        self.assertTrue(legacy.exists())
        self.assertEqual(list(thumbs.glob("*.jpg")), [legacy])
        self.assertEqual(resp.headers["Cache-Control"], "private, max-age=86400")
        with Image.open(io.BytesIO(resp.data)) as img:
            self.assertEqual(img.size, (320, 160))

        # 크롭 저장 → 바로 새 캐시 키(_c)로 반영, 기존 캐시는 그대로 보존
        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0, "y": 0, "w": 0.5, "h": 1})
        resp = self.get_closed(f"/api/photos/{self.photo_id}/image?size=s")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Cache-Control"], "private, max-age=0, must-revalidate")
        self.assertTrue(legacy.exists())
        edited_files = [p for p in thumbs.glob("*.jpg") if "_c" in p.name]
        self.assertEqual(len(edited_files), 1)
        self.assertIn("_c", edited_files[0].name)
        with Image.open(io.BytesIO(resp.data)) as img:
            self.assertEqual(img.size, (200, 200))
            px = img.convert("RGB").getpixel((100, 100))
            self.assertGreater(px[0], 180)

        # raw=1: 크롭 전 전체(회전만) — 기존 캐시(편집 전 320x160)를 그대로 씁니다
        resp = self.get_closed(f"/api/photos/{self.photo_id}/image?size=s&raw=1")
        self.assertEqual(resp.status_code, 200)
        with Image.open(io.BytesIO(resp.data)) as img:
            self.assertEqual(img.size, (320, 160))
        self.assertEqual(list(thumbs.glob("*.jpg")).count(legacy), 1)

        # 강조 박스 추가 → 기본 이미지에 반영
        self.call("post", f"/api/photos/{self.photo_id}/highlights", json={"boxes": [
            {"id": "h1", "x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5, "color": "#22c55e", "label": ""}]})
        resp = self.get_closed(f"/api/photos/{self.photo_id}/image?size=s")
        self.assertEqual(resp.status_code, 200)
        with Image.open(io.BytesIO(resp.data)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            border = rgb.getpixel((int(w * 0.25), int(h * 0.5)))
            self.assertGreater(border[1], 150)

        # crop_only=1: 크롭만 적용(강조 없음) — 테두리가 초록이 아니어야 함
        resp = self.get_closed(f"/api/photos/{self.photo_id}/image?size=s&crop_only=1")
        self.assertEqual(resp.status_code, 200)
        with Image.open(io.BytesIO(resp.data)) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            border = rgb.getpixel((int(w * 0.25), int(h * 0.5)))
            self.assertLess(border[1], 120)

        # 상세 응답의 edit_sig 와 이미지 캐시 이름이 같은 서명을 씁니다
        detail = self.call("get", f"/api/photos/{self.photo_id}").get_json()
        self.assertTrue(any(p.name.endswith(f"_c{detail['edit_sig']}.jpg") for p in thumbs.glob("*.jpg")))

    def test_download_original_default_and_rendered(self):
        self.make_admin(True)
        # 편집 전 기본 다운로드 = 원본 바이트
        resp = self.get_closed(f"/api/photos/{self.photo_id}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, self.orig_bytes)
        self.assertIn("IMG_CROP.png", resp.headers["Content-Disposition"])

        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0, "y": 0, "w": 0.5, "h": 1})
        # 편집 뒤에도 기본·orig=1 은 원본 파일 그대로 (기존 동작 보존)
        for url in (f"/api/photos/{self.photo_id}/download", f"/api/photos/{self.photo_id}/download?orig=1"):
            resp = self.get_closed(url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data, self.orig_bytes)
            self.assertEqual(resp.mimetype, "image/png")

        # rendered=1 = 크롭 반영 JPEG
        resp = self.get_closed(f"/api/photos/{self.photo_id}/download?rendered=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/jpeg")
        self.assertIn("IMG_CROP_edited.jpg", resp.headers["Content-Disposition"])
        self.assertNotEqual(resp.data, self.orig_bytes)
        with Image.open(io.BytesIO(resp.data)) as img:
            self.assertEqual(img.size, (200, 200))

        # 원본 파일·sha256 무변경
        self.assertEqual(self.src.read_bytes(), self.orig_bytes)
        self.assertEqual(hashlib.sha256(self.src.read_bytes()).hexdigest(), self.orig_sha)

    def test_list_item_and_day_cover_include_edit_sig(self):
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8})
        detail = self.call("get", f"/api/photos/{self.photo_id}").get_json()
        sig = detail["edit_sig"]
        listing = self.call("get", "/api/photos?year=2026&per_page=10").get_json()
        item = [it for it in listing["items"] if it["id"] == self.photo_id][0]
        self.assertEqual(item["edit_sig"], sig)
        covers = self.call("get", "/api/photos/daily-covers?from=2026-12-01&to=2026-12-31").get_json()
        cover = covers["days"]["2026-12-18"]
        self.assertEqual(cover["edit_sig"], sig)
        self.assertIn(f"&c={sig}", cover["thumb_url"])
        day_list = self.call("get", "/api/photos/days?year=2026&per_page=70").get_json()
        day = [d for d in day_list["days"] if d["date"] == "2026-12-18"][0]
        self.assertEqual(day["cover"], self.photo_id)
        self.assertEqual(day["edit_sig"], sig)

    def test_rotate_turns_crop_and_highlights_together(self):
        self.make_admin(True)
        self.call("post", f"/api/photos/{self.photo_id}/crop", json={"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4})
        self.call("post", f"/api/photos/{self.photo_id}/highlights",
                  json={"boxes": [{"id": "h", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4, "color": "#3b82f6"}]})
        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["rotation"], 90)
        self.assertAlmostEqual(data["crop"]["x"], 0.4, places=6)
        self.assertAlmostEqual(data["crop"]["y"], 0.1, places=6)
        self.assertAlmostEqual(data["crop"]["w"], 0.4, places=6)
        self.assertAlmostEqual(data["crop"]["h"], 0.3, places=6)
        self.assertAlmostEqual(data["highlights"][0]["x"], 0.4, places=6)
        self.assertAlmostEqual(data["highlights"][0]["y"], 0.1, places=6)
        detail = self.call("get", f"/api/photos/{self.photo_id}").get_json()
        self.assertEqual(detail["crop"], data["crop"])
        self.assertEqual(detail["highlights"][0]["x"], 0.4)
        self.assertTrue(detail["edit_sig"])
        # 반대 방향으로 돌리면 원래 좌표로 돌아옵니다
        back = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": -90}).get_json()
        self.assertEqual(back["crop"], {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4})
        self.assertEqual(back["highlights"][0]["x"], 0.1)

    def test_rotate_norm_rect_helper(self):
        r = {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}
        p90 = photos._rotate_norm_rect(r, 90)
        self.assertEqual(p90, {"x": 0.4, "y": 0.1, "w": 0.4, "h": 0.3})
        p180 = photos._rotate_norm_rect(r, 180)
        self.assertEqual(p180, {"x": 0.6, "y": 0.4, "w": 0.3, "h": 0.4})
        p270 = photos._rotate_norm_rect(r, 270)
        self.assertEqual(p270, {"x": 0.2, "y": 0.6, "w": 0.4, "h": 0.3})
        self.assertEqual(photos._rotate_norm_rect(photos._rotate_norm_rect(r, 90), 270), r)

    # ---- 대시보드 마크업 ----

    def test_dashboard_template_has_editor_ui_and_guards(self):
        for needle in (
            'id="photoEditLayer"', 'id="photoEditBar"', 'class="photo-edit-layer"', 'class="photo-edit-bar"',
            'id="photoViewerEditStatus"', 'photo-edit-status', 'photo-edit-badge',
            'startCropEdit', 'startHighlightEdit', 'applyCropEdit', 'resetCropEdit',
            'saveHighlightEdit', 'clearHighlightBoxes', 'removeHighlightBox', 'selectHighlightBox',
            'toggleViewerOriginal', '원본 보기', '편집본 보기', 'downloadViewerRendered', 'photoViewerDownloadEdited',
            'raw=1', 'crop_only=1', 'if (photoState.viewerEdit) { cancelViewerEdit(); return; }', 'viewer-editing', 'photoHasEdits',
            'onpointerdown', 'pointercancel', 'setPointerCapture',
            '편집 중에는 회전할 수 없습니다',
        ):
            self.assertIn(needle, TEMPLATE, needle)
        # 편집 모드에서는 화살표·Delete 를 막고 Esc 로 편집만 취소
        keydown = TEMPLATE[TEMPLATE.index("function onPhotoKeydown"):]
        keydown = keydown[:keydown.index("document.addEventListener('keydown', onPhotoKeydown)")]
        self.assertIn("if (photoState.viewerEdit)", keydown)
        self.assertIn("cancelViewerEdit()", keydown)
        self.assertIn("'Delete', 'Backspace', 'Enter'", keydown)
        # 확대(줌)와 이동은 편집 중에 꺼짐
        self.assertIn("!photoState.viewerEdit", TEMPLATE)
        # 편집 버튼은 관리자 전용 + 동영상 제외
        self.assertIn("photoState.admin && d.media_type !== 'video'", TEMPLATE)
        # GIF 애니메이션은 편집이 있으면 정지 썸네일 유지
        self.assertIn("&& !item.edit_sig", TEMPLATE)


if __name__ == "__main__":
    unittest.main()
