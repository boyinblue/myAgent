#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""🎞 동영상 뷰어 회전(무손실·실시간 CSS 변환) 회귀 테스트

- POST /api/photos/<id>/rotate 는 media_type='video' 사진에도 그대로 동작합니다 (photo_flags.rotation 저장).
- dashboard.html 뷰어의 <video> 는 photo.rotation(0/90/180/270)을 CSS transform: rotate(...) 로 입히고,
  90°/270° 에서는 가로·세로가 바뀐 bounding box 가 틀 안에 들어오도록 scale 을 다시 계산합니다.
- 회전 버튼을 누르면 동영상을 다시 불러오지 않고 지금 보이는 <video> 의 변환과 photoState.rot 만 즉시 갱신합니다.
- 포스터는 회전 0 썸네일을 써서 CSS 회전과 이중으로 돌아가지 않게 합니다.
- 메인 스크립트가 esprima 구문 검사를 통과합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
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
for path in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class VideoRotateApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        sha = hashlib.sha256(b"video-rotation-test").hexdigest()
        self.photo_id = conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, duration, width, height, "
            "taken_at, first_indexed_at) VALUES (?, 1000, 'MP4', 'video', 12, 1920, 1080, ?, ?)",
            (sha, "2026-12-20T09:00:00", pix.now_iso())).lastrowid
        conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (self.photo_id, "2026/12/CLIP_0001.MP4", "CLIP_0001.MP4"))
        conn.commit()
        conn.close()
        self.sha = sha
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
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
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def rotation(self):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT rotation FROM photo_flags WHERE sha256 = ?", (self.sha,)).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def test_rotate_works_on_video_photo(self):
        self.make_admin(False)
        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": 90})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(resp.get_json()["rotation"], 90)
        self.assertEqual(self.rotation(), 90)

        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": 90})
        self.assertEqual(resp.get_json()["rotation"], 180)
        self.assertEqual(self.rotation(), 180)

        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": -90})
        self.assertEqual(resp.get_json()["rotation"], 90)
        self.assertEqual(self.rotation(), 90)

    def test_rotate_still_validates_degrees(self):
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{self.photo_id}/rotate", json={"degrees": 45})
        self.assertEqual(resp.status_code, 400)


class VideoRotationTemplateTest(unittest.TestCase):
    def test_viewer_video_css_has_transform_origin(self):
        self.assertIn(
            ".photo-viewer-image video { max-width: 100%; max-height: 100%; background: #000; transform-origin: center center; }",
            TEMPLATE)

    def test_apply_viewer_video_rotation_does_css_rotate_and_90_270_scaling(self):
        body = _fn("applyViewerVideoRotation")
        self.assertIn("const deg = ((Number(rotation) || 0) % 360 + 360) % 360;", body)
        self.assertIn("v.dataset.rotation = String(deg);", body)
        self.assertIn("const W = box ? box.clientWidth : 0, H = box ? box.clientHeight : 0;", body)
        self.assertIn("const w = v.videoWidth || v.offsetWidth || 16, h = v.videoHeight || v.offsetHeight || 9;", body)
        # 회전 전 크기(base)와 90/270 뒤 바뀐 bounding box(swapped)에 맞춘 배율
        self.assertIn("Math.min(W / w, H / h, 1)", body)
        self.assertIn("Math.min(H / w, W / h, 1)", body)
        self.assertIn("(deg === 90 || deg === 270)", body)
        self.assertIn("swapped / base", body)
        self.assertIn("rotate(${deg}deg) scale(${scale})", body)
        self.assertIn("v.style.transformOrigin = 'center center';", body)
        self.assertIn("v.style.maxWidth = 'none';", body)
        self.assertIn("v.style.maxHeight = 'none';", body)
        self.assertIn("v.style.width = `${w * base}px`;", body)
        self.assertIn("v.style.height = `${h * base}px`;", body)

    def test_show_viewer_video_applies_rotation_and_unrotated_poster(self):
        body = _fn("showViewerVideo")
        self.assertIn("applyViewerVideoRotation(viewerVideoRotation(d));", body)
        self.assertIn("v.onloadedmetadata", body)
        # 포스터는 회전 0 썸네일 (CSS 회전과 이중 회전 방지)
        self.assertIn("v.poster = photoImgUrl(d.id, 'l', 0);", body)
        self.assertNotIn("photoImgUrl(d.id, 'l', d.rotation", body)

    def test_stop_viewer_video_resets_transform_and_sizes(self):
        body = _fn("stopViewerVideo")
        for needle in ("v.style.transform = '';", "v.style.width = '';", "v.style.height = '';",
                       "v.style.maxWidth = '';", "v.style.maxHeight = '';",
                       "delete v.dataset.rotation;", "v.onloadedmetadata = null;"):
            self.assertIn(needle, body)

    def test_rotate_photo_updates_live_video_without_reload(self):
        body = _fn("rotatePhoto")
        self.assertIn("photoState.rot[id] = data.rotation;", body)
        self.assertIn("viewed.media_type === 'video'", body)
        self.assertIn("applyViewerVideoRotation(data.rotation);", body)
        self.assertIn("v.poster = photoImgUrl(id, 'l', 0);", body)
        # 동영상 회전은 <video> 를 다시 띄우거나 원본을 다시 받지 않습니다
        self.assertNotIn("showViewerVideo(", body)
        self.assertNotIn("v.src =", body)
        self.assertNotIn("v.load()", body)

    def test_viewer_reapplies_video_rotation_on_resize_and_fullscreen(self):
        body = _fn("setupViewerZoom")
        self.assertIn("reapplyVideoRotation", body)
        self.assertIn("const reapplyVideoRotation = reapplyViewerVideoRotation;", body)
        self.assertIn("fullscreenchange", body)
        reapply = _fn("reapplyViewerVideoRotation")
        self.assertIn("applyViewerVideoRotation(viewerVideoRotation(photoState.viewerDetail || {}));", reapply)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        # esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣습니다
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
