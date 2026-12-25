#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🧹 아이폰 '정리' 탭 API 회귀 테스트 — /api/phone/cleanup/groups · /api/phone/bursts/gif

- 기기 토큰(Bearer PHONE_UPLOAD_TOKEN) 인증: 토큰 없이/틀리면 401, 로그인 세션만으로는 통과하지 않음.
  브라우저 출처 신호(CSRF)가 있는 교차 사이트 요청도 /api/phone/* 라서 막히지 않고 토큰으로 판정.
- GET /api/phone/cleanup/groups
    · 같은 SHA-256 의 asset_id 묶음(duplicates), pHash 유사 묶음(similar)을 그 기기 것만 돌려줌
    · 민감·숨김 사진은 어느 묶음에도 넣지 않음
- POST /api/phone/bursts/gif
    · asset_id → phone_uploads → photo id 로 이어 연속 사진 GIF 생성 (대시보드와 같은 함수)
    · 예전 cleanup 불리언은 무시하고, cleanup_mode(keep_all | keep_rep | delete_all)를 보낸 경우에만 서버 원본을 옮김
    · not_uploaded(409) · not_burst(400) · busy/크기 검증

실행: python3 -m unittest discover -s web-dashboard/tests -p test_phone_cleanup.py -v
"""

import hashlib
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
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import office  # noqa: E402
import phone_upload  # noqa: E402
import photo_burst  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import storage_overflow as so  # noqa: E402
import upload_pause  # noqa: E402
from PIL import Image  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"
DEVICE = "device-abc-123"
OTHER_DEVICE = "device-zzz-999"
RED, GREEN, BLUE = (220, 30, 30), (30, 200, 30), (30, 30, 220)


class PhoneCleanupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "ssd"
        (self.root / "Pictures").mkdir(parents=True)
        self.db_path = Path(tmp.name) / "photo_index.db"
        self.media = self.root
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path,
                    "sensitive_until_year": 2015}
        config = Path(tmp.name) / "config.json"
        config.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path),
                            "media": [{"name": "SSD", "path": str(self.root), "allow_root_filesystem": True}]},
            "phone_upload": {"dir": "Pictures", "medium": "SSD"},
        }), encoding="utf-8")

        # photos·photo_files·photo_similar_pairs 스키마 (phone_uploads 는 phone_upload._db 가 만듦)
        conn = pix.connect(self.db_path)
        conn.executescript(pix.SCHEMA)
        conn.executescript(phone_upload.SCHEMA)
        pix.migrate(conn)
        conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        conn.commit()
        conn.close()
        phone_upload._schema_done.clear()
        self.addCleanup(phone_upload._schema_done.clear)

        for p in (
            mock.patch.object(pix, "CONFIG_PATH", config),
            mock.patch.object(pix, "check_medium", return_value=(True, None, {})),
            mock.patch.object(pix, "AUTO_LOG_PATH", Path(tmp.name) / "auto.log"),
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(photos, "_media_root", return_value=self.root),
            mock.patch.object(upload_pause, "STORE_FILE", Path(tmp.name) / "upload_pause.json"),
            mock.patch.object(so, "STORE_FILE", Path(tmp.name) / "overflow.json"),
            mock.patch.object(office, "_is_locked", return_value=False),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN, "DASHBOARD_LOCAL_MODE": "1"}),
        ):
            p.start()
            self.addCleanup(p.stop)

        self.client = dashboard_app.app.test_client()
        self._n = 0
        self._asset_n = 0

    # ---- 도우미 ----

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        pix.register_functions(conn)
        return conn, self.cfg

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        phone_upload._schema_done.discard(str(self.db_path))
        return conn

    def auth(self, token=TOKEN):
        return {"Authorization": f"Bearer {token}"} if token else {}

    def add_photo(self, taken_at, color=RED, *, phash="0" * 16, dhash="0" * 16, camera="CAM", brightness=120,
                  sharpness=900, clipped=0.0, size=(320, 240)):
        self._n += 1
        rel = f"Pictures/IMG_{self._n:04d}.jpg"
        Image.new("RGB", size, color).save(self.root / rel, quality=95, comment=str(self._n).encode())
        path = self.root / rel
        conn = self.db()
        try:
            pid = conn.execute(
                """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                       phash, dhash, brightness, sharpness, clipped_ratio, exif_json)
                   VALUES (?, ?, 'JPEG', 'image', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (pix.sha256_file(path), path.stat().st_size, taken_at, camera, *size, phash, dhash, brightness,
                 sharpness, clipped)).lastrowid
            conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
                            VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, path.name, path.stat().st_size))
            conn.commit()
            return pid
        finally:
            conn.close()

    def sha_of(self, pid):
        conn = self.db()
        try:
            return conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        finally:
            conn.close()

    def pair(self, a, b, distance=2):
        conn = self.db()
        try:
            conn.execute("INSERT INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, ?)",
                         (min(a, b), max(a, b), distance))
            conn.commit()
        finally:
            conn.close()

    def upload(self, asset_id, sha, *, device_id=DEVICE, rel_path="Pictures/x.jpg", file_name="IMG.JPG",
               size_bytes=100, created_at="2026-12-19T10:00:00"):
        conn = self.db()
        try:
            conn.execute(
                """INSERT OR REPLACE INTO phone_uploads (device_id, asset_id, sha256, rel_path, file_name,
                       size_bytes, created_at, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (device_id, asset_id, sha, rel_path, file_name, size_bytes, created_at, pix.now_iso()))
            conn.commit()
        finally:
            conn.close()

    def groups(self, **params):
        query = "&".join(f"{k}={v}" for k, v in {"device_id": DEVICE, **params}.items())
        return self.client.get(f"/api/phone/cleanup/groups?{query}", headers=self.auth())

    def gif(self, body=None, headers=None, **overrides):
        payload = {"device_id": DEVICE, "asset_ids": [], "keep_asset_id": "", **overrides}
        if body is not None:
            payload = body
        return self.client.post("/api/phone/bursts/gif", json=payload, headers=headers or self.auth())

    def burst_photos(self):
        """연속 촬영 3장 (빨강 00초 · 초록 03초 · 파랑 06초) + phone_uploads 연결."""
        red = self.add_photo("2026-12-19T10:00:00", RED)
        green = self.add_photo("2026-12-19T10:00:03", GREEN)
        blue = self.add_photo("2026-12-19T10:00:06", BLUE)
        self.pair(red, green)
        self.pair(green, blue)
        assets = {}
        for i, pid in enumerate((red, green, blue)):
            asset = f"asset-{pid}-{i}"
            self.upload(asset, self.sha_of(pid), rel_path=f"Pictures/IMG_{pid:04d}.jpg")
            assets[pid] = asset
        return red, green, blue, assets

    # ---- 1. 인증 ----

    def test_groups_requires_device_token(self):
        self.assertEqual(self.client.get(f"/api/phone/cleanup/groups?device_id={DEVICE}").status_code, 401)
        self.assertEqual(self.client.get(f"/api/phone/cleanup/groups?device_id={DEVICE}",
                                         headers=self.auth("wrong-token")).status_code, 401)

    def test_gif_requires_device_token(self):
        self.assertEqual(self.client.post("/api/phone/bursts/gif", json={}).status_code, 401)
        self.assertEqual(self.client.post("/api/phone/bursts/gif", json={},
                                          headers=self.auth("wrong-token")).status_code, 401)

    def test_login_session_alone_is_not_enough(self):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss"
            sess["role"] = "admin"
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()
        self.assertEqual(self.client.get(f"/api/phone/cleanup/groups?device_id={DEVICE}").status_code, 401)

    def test_device_token_stays_csrf_exempt_for_app(self):
        evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
        resp = self.client.get(f"/api/phone/cleanup/groups?device_id={DEVICE}", headers={**self.auth(), **evil})
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post("/api/phone/bursts/gif", json={}, headers={**self.auth(), **evil})
        self.assertEqual(resp.status_code, 400)   # csrf_failed 가 아니라 입력 검증 결과

    def test_groups_requires_device_id(self):
        resp = self.client.get("/api/phone/cleanup/groups", headers=self.auth())
        self.assertEqual(resp.status_code, 400)
        resp2 = self.client.get("/api/phone/cleanup/groups", headers={**self.auth(), "X-Device-Id": DEVICE})
        self.assertEqual(resp2.status_code, 200)

    # ---- 2. 중복·유사 묶음 ----

    def test_empty_device_returns_empty_groups(self):
        data = self.groups().get_json()
        self.assertEqual((data["duplicates"], data["similar"], data["total"]), ([], [], 0))

    def test_duplicate_assets_grouped_by_sha(self):
        pid = self.add_photo("2026-12-19T10:00:00", RED)
        sha = self.sha_of(pid)
        self.upload("asset-1", sha, rel_path="Pictures/IMG_0001.jpg", file_name="IMG_0001.JPG", size_bytes=1234)
        self.upload("asset-2", sha, rel_path=None, file_name="IMG_0001.JPG", size_bytes=1234)
        # 다른 기기의 같은 내용은 이 기기 묶음에 들어가지 않음
        self.upload("asset-other", sha, device_id=OTHER_DEVICE, rel_path=None)
        data = self.groups().get_json()
        self.assertEqual(len(data["duplicates"]), 1)
        dup = data["duplicates"][0]
        self.assertEqual(set(dup["asset_ids"]), {"asset-1", "asset-2"})
        self.assertEqual(dup["count"], 2)
        self.assertEqual(dup["sha256"], sha)
        # 저장된 파일이 있는 asset 을 기본 대표로 추천
        self.assertEqual(dup["recommended_asset_id"], "asset-1")
        self.assertEqual(dup["photo_id"], pid)
        self.assertEqual(dup["file_name"], "IMG_0001.JPG")
        self.assertEqual(data["similar"], [])

    def test_similar_assets_grouped_by_phash_and_best_picked(self):
        a = self.add_photo("2026-12-19T10:00:00", RED, sharpness=100, size=(200, 150))
        b = self.add_photo("2026-12-19T10:05:00", GREEN, sharpness=900, size=(400, 300))
        c = self.add_photo("2026-12-18T09:00:00", BLUE, sharpness=100)
        self.pair(a, b, 3)
        self.upload("asset-a", self.sha_of(a), rel_path="Pictures/IMG_0001.jpg")
        self.upload("asset-b", self.sha_of(b), rel_path="Pictures/IMG_0002.jpg")
        self.upload("asset-c", self.sha_of(c), rel_path="Pictures/IMG_0003.jpg")
        data = self.groups().get_json()
        self.assertEqual(len(data["similar"]), 1)
        group = data["similar"][0]
        self.assertEqual(set(group["asset_ids"]), {"asset-a", "asset-b"})
        self.assertEqual(group["count"], 2)
        self.assertEqual(group["best_photo_id"], b)
        self.assertEqual(group["best_asset_id"], "asset-b")
        self.assertEqual({p["id"] for p in group["photos"]}, {a, b})
        self.assertEqual(data["duplicates"], [])

    def test_sensitive_and_hidden_photos_are_excluded_from_similar(self):
        a = self.add_photo("2026-12-19T10:00:00", RED)
        b = self.add_photo("2026-12-19T10:00:03", GREEN)
        self.pair(a, b, 1)
        self.upload("asset-a", self.sha_of(a), rel_path="Pictures/IMG_0001.jpg")
        self.upload("asset-b", self.sha_of(b), rel_path="Pictures/IMG_0002.jpg")
        conn = self.db()
        try:
            pix.mark_sensitive(conn, [self.sha_of(b)])
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.groups().get_json()["similar"], [])
        conn = self.db()
        try:
            pix.unmark_sensitive(conn, [self.sha_of(b)])
            pix.mark_hidden(conn, [self.sha_of(b)])
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.groups().get_json()["similar"], [])

    def test_other_device_assets_not_returned(self):
        a = self.add_photo("2026-12-19T10:00:00", RED)
        b = self.add_photo("2026-12-19T10:00:03", GREEN)
        self.pair(a, b, 1)
        self.upload("asset-a", self.sha_of(a), rel_path="Pictures/IMG_0001.jpg")
        self.upload("asset-b", self.sha_of(b), device_id=OTHER_DEVICE, rel_path="Pictures/IMG_0002.jpg")
        data = self.groups().get_json()
        self.assertEqual((data["duplicates"], data["similar"], data["total"]), ([], [], 0))

    # ---- 3. 연속 사진 GIF ----

    def test_make_gif_from_uploaded_assets_and_keep_server_files(self):
        red, green, blue, assets = self.burst_photos()
        paths = {pid: self.root / f"Pictures/IMG_{pid:04d}.jpg" for pid in (red, green, blue)}
        asset_ids = [assets[red], assets[green], assets[blue]]
        resp = self.gif(device_id=DEVICE, asset_ids=asset_ids, keep_asset_id=assets[green],
                        max_distance=6, max_gap=30, size=800, delay_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertTrue(data["success"])
        self.assertEqual((data["frames"], data["moved"], data["existing"]), (3, 0, False))
        gif_path = self.root / data["path"]
        self.assertTrue(gif_path.is_file())
        with Image.open(gif_path) as gif:
            self.assertEqual(gif.n_frames, 3)
        # 서버 원본은 그대로 (아이폰에서 지우는 건 앱 몫)
        self.assertTrue(all(p.exists() for p in paths.values()))
        # 두 번째 요청은 같은 GIF 재사용
        again = self.gif(device_id=DEVICE, asset_ids=asset_ids, keep_asset_id=assets[green], delay_ms=150).get_json()
        self.assertTrue(again["existing"])
        self.assertEqual(again["gif_id"], data["gif_id"])

    def test_gif_ignores_cleanup_flag(self):
        red, green, blue, assets = self.burst_photos()
        paths = {pid: self.root / f"Pictures/IMG_{pid:04d}.jpg" for pid in (red, green, blue)}
        resp = self.gif(asset_ids=[assets[p] for p in (red, green, blue)], keep_asset_id=assets[red],
                        cleanup=True, delay_ms=150)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json()["moved"], 0)
        self.assertTrue(all(p.exists() for p in paths.values()))

    def test_gif_accepts_cleanup_mode(self):
        """cleanup_mode 를 보낸 경우에만 서버 원본을 정리함으로 옮깁니다 (wrong 값은 400)."""
        red, green, blue, assets = self.burst_photos()
        paths = {pid: self.root / f"Pictures/IMG_{pid:04d}.jpg" for pid in (red, green, blue)}
        asset_ids = [assets[p] for p in (red, green, blue)]
        bad = self.gif(asset_ids=asset_ids, keep_asset_id=assets[red], cleanup_mode="bogus")
        self.assertEqual((bad.status_code, bad.get_json().get("error_code")), (400, "bad_cleanup_mode"))
        self.assertTrue(all(p.exists() for p in paths.values()))
        keep_all = self.gif(asset_ids=asset_ids, keep_asset_id=assets[red], cleanup_mode="keep_all")
        self.assertEqual((keep_all.status_code, keep_all.get_json()["moved"]), (200, 0))
        resp = self.gif(asset_ids=asset_ids, keep_asset_id=assets[red], cleanup_mode="delete_all", delay_ms=150)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["cleanup_mode"], data["moved"]), ("delete_all", 3))
        self.assertEqual([p.exists() for p in paths.values()], [False, False, False])
        self.assertTrue((self.root / data["path"]).is_file())

    def test_gif_rejects_asset_not_uploaded(self):
        red, green, blue, assets = self.burst_photos()
        resp = self.gif(asset_ids=[assets[red], assets[green], "asset-unknown"], keep_asset_id=assets[red])
        self.assertEqual(resp.status_code, 409)
        data = resp.get_json()
        self.assertEqual(data["error_code"], "not_uploaded")
        self.assertEqual(data["asset_ids"], ["asset-unknown"])

    def test_gif_rejects_asset_without_photo_row(self):
        red, green, blue, assets = self.burst_photos()
        self.upload("asset-nophoto", "f" * 64, rel_path=None)
        resp = self.gif(asset_ids=[assets[red], assets[green], "asset-nophoto"], keep_asset_id=assets[red])
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["error_code"], "not_uploaded")

    def test_gif_rejects_non_burst_group(self):
        red, green, blue, assets = self.burst_photos()
        other = self.add_photo("2026-12-20T10:00:00", BLUE)
        self.upload("asset-other", self.sha_of(other), rel_path=f"Pictures/IMG_{other:04d}.jpg")
        resp = self.gif(asset_ids=[assets[red], assets[green], "asset-other"], keep_asset_id=assets[red])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["error_code"], "not_burst")
        self.assertEqual(list(self.root.rglob("*.gif")), [])

    def test_gif_validates_input(self):
        red, green, blue, assets = self.burst_photos()
        self.assertEqual(self.gif(asset_ids=[assets[red]], keep_asset_id=assets[red]).status_code, 400)
        self.assertEqual(self.gif(asset_ids=[assets[red], assets[green]], keep_asset_id="asset-x").status_code, 400)
        self.assertEqual(self.gif(asset_ids="x", keep_asset_id=assets[red]).status_code, 400)
        self.assertEqual(self.gif(body=[]).status_code, 400)
        self.assertEqual(self.gif(asset_ids=[assets[red], assets[green]], keep_asset_id=assets[red],
                                  size=99999).status_code, 400)
        self.assertEqual(self.gif(asset_ids=[assets[red], assets[green]], keep_asset_id=assets[red],
                                  delay_ms=50).status_code, 400)
        self.assertEqual(self.gif(asset_ids=[assets[red], assets[green]], keep_asset_id=assets[red],
                                  frame_ms=2001).status_code, 400)
        self.assertEqual(self.gif(asset_ids=[assets[red], assets[green]], keep_asset_id=assets[red],
                                  max_distance="x").status_code, 400)
        # device_id 없음
        self.assertEqual(self.gif(device_id="", asset_ids=[assets[red], assets[green]],
                                  keep_asset_id=assets[red]).status_code, 400)

    def test_gif_rejects_when_another_gif_is_in_progress(self):
        red, green, blue, assets = self.burst_photos()
        self.assertTrue(photos._burst_lock.acquire(blocking=False))
        try:
            resp = self.gif(asset_ids=[assets[red], assets[green], assets[blue]], keep_asset_id=assets[red])
        finally:
            photos._burst_lock.release()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["error_code"], "busy")

    def test_gif_supports_frame_ms_keep_id_and_output_dir(self):
        """아이폰 API 도 frame_ms · keep_id(서버 사진 id) · output_dir 를 지원하고 cleanup 은 계속 무시합니다."""
        red, green, blue, assets = self.burst_photos()
        paths = {pid: self.root / f"Pictures/IMG_{pid:04d}.jpg" for pid in (red, green, blue)}
        asset_ids = [assets[red], assets[green], assets[blue]]
        resp = self.gif(asset_ids=asset_ids, keep_id=green, frame_ms=120, output_dir="Pictures/GIF",
                        cleanup=True)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["frame_ms"], data["output_dir"], data["moved"], data["keep_id"]),
                         (120, "Pictures/GIF", 0, green))
        self.assertTrue(data["path"].startswith("Pictures/GIF/"))
        with Image.open(self.root / data["path"]) as gif:
            self.assertEqual((gif.n_frames, gif.info["duration"]), (3, 120))
        self.assertTrue(all(p.exists() for p in paths.values()))   # cleanup 은 강제 비활성
        self.assertIn("120ms", data["note"])
        self.assertIn("대표: IMG_", data["note"])
        # keep_id 가 이 묶음에 없으면 400
        other = self.add_photo("2026-12-20T10:00:00", BLUE)
        self.assertEqual(self.gif(asset_ids=asset_ids, keep_id=other).status_code, 400)
        # 저장 폴더 탈출은 400 bad_output_dir
        esc = self.gif(asset_ids=asset_ids, keep_asset_id=assets[red], frame_ms=130, output_dir="../outside")
        self.assertEqual((esc.status_code, esc.get_json().get("error_code")), (400, "bad_output_dir"))


if __name__ == "__main__":
    unittest.main()
