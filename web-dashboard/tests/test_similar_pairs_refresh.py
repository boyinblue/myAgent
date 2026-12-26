#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🛠️ 폰 업로드 뒤 비슷한 사진 쌍(photo_similar_pairs) 갱신 · after_scan 비교 예산 600초

- compute_similar_pairs 가 photo_index_state 지문(similar_pairs_signature)을 남기고,
  그 뒤 phash 보유 사진이 늘거나 줄면 similar_pairs_stale 이 True.
- 아이폰 업로드(pix.index_file)처럼 파일이 먼저 바로 인덱싱되면 scan_medium 은 '변경 없음(changed=False)'이지만,
  scan 마무리(refresh_similar_pairs_if_needed)가 지문을 보고 쌍을 다시 계산합니다 (pix.main(['scan'])).
- 바뀐 게 없으면 다시 계산하지 않고, 계산이 실패해도 스캔은 계속 (다음 스캔에서 다시).
- /api/phone/sync-done: saved=0 이어도 쌍 계산이 뒤처졌으면 백그라운드 스캔을 시작합니다.
- photo_auto_dedupe.after_scan 기본 예산은 600초, config photo_index.auto_dedupe_budget 으로 바꿀 수 있음.

실행: cd web-dashboard/tests && python3 -m unittest test_similar_pairs_refresh -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import phone_upload  # noqa: E402
import photo_ai  # noqa: E402
import photo_auto_dedupe as auto  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_stt  # noqa: E402

TOKEN = "phone-upload-secret-token-0123456789"


def pattern_image(size=(640, 480), color=(200, 60, 40)):
    img = Image.radial_gradient("L").resize((640, 480)).convert("RGB")
    ImageDraw.Draw(img).rectangle((60, 60, 260, 200), fill=color)
    return img.resize(size, Image.LANCZOS) if tuple(size) != (640, 480) else img


class SimilarPairsRefreshTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.db_path = self.root / "photo_index.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "photo_index": {
                "db": str(self.db_path),
                "media": [{"name": "TestMedia", "path": str(self.media), "allow_root_filesystem": True}],
            },
        }), encoding="utf-8")
        for p in (
            mock.patch.object(pix, "CONFIG_PATH", self.config),
            mock.patch.object(pix, "SCAN_LOCK", self.root / "photo_scan.lock"),
            mock.patch.object(pix, "SCAN_LOG", self.root / "photo_scan.log"),
            mock.patch.object(pix, "THUMB_DIR", self.root / "photo_thumbs"),
            mock.patch.dict(os.environ, {"PHONE_UPLOAD_TOKEN": TOKEN}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.cfg = pix.load_config()
        self.m = self.cfg["media"][0]
        self.client = dashboard_app.app.test_client()

    # ---- 도우미 ----
    def write_photo(self, name, size=(640, 480), color=(200, 60, 40)):
        path = self.media / name
        pattern_image(size, color).save(path, "JPEG", quality=92, comment=name.encode())
        return path

    def phone_index(self, path):
        """아이폰 업로드(_index_saved → pix.index_file)처럼 스캔을 거치지 않고 파일 하나를 바로 인덱싱."""
        ok, reason, info = pix.check_medium(self.m)
        self.assertTrue(ok, reason)
        media_id = pix.upsert_medium(self.conn, self.m, info, self.media.resolve())
        self.conn.commit()
        return pix.index_file(self.conn, self.cfg, self.m, self.media.resolve(), media_id, path)

    def scan_cli(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["photo_index.py", "scan"]), \
                mock.patch.object(photo_ai, "todo", return_value=[]), \
                mock.patch.object(photo_stt, "todo", return_value=[]), \
                contextlib.redirect_stdout(out):
            rc = pix.main()
        return rc, out.getvalue()

    def pairs(self):
        return [tuple(r) for r in self.conn.execute("SELECT a, b FROM photo_similar_pairs ORDER BY a, b")]

    def sync_done(self, saved):
        return self.client.post("/api/phone/sync-done", json={"saved": saved},
                                headers={"Authorization": f"Bearer {TOKEN}"})

    # ---- 1. 폰 업로드 뒤 쌍 갱신 ----
    def test_phone_indexed_photo_makes_pairs_stale_and_scan_refreshes(self):
        self.write_photo("IMG_0001.JPG")
        rc, out = self.scan_cli()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.pairs(), [])                       # 아직 한 장뿐 — 쌍 없음
        self.assertFalse(pix.similar_pairs_stale(self.conn))     # 계산 직후는 최신

        # 폰이 줄인 사본을 올림 → 스캔 전에 바로 인덱싱된 상태 (scan_medium 은 이 파일을 '변경 없음'으로 봄)
        small = self.write_photo("IMG_0002.JPG", size=(320, 240))
        new_id = self.phone_index(small)
        self.assertTrue(new_id)
        self.assertTrue(pix.similar_pairs_stale(self.conn))      # 지문이 달라짐 → 뒤처짐
        self.assertEqual(pix.scan_medium(self.conn, self.m, self.cfg), False)   # new_photos 0 · changed False

        rc, out = self.scan_cli()
        self.assertEqual(rc, 0, out)
        self.assertIn("비슷한 사진 쌍", out)
        self.assertEqual(len(self.pairs()), 1)                   # 새 폰 사진과 기존 사진의 쌍이 생김
        ids = {i for pair in self.pairs() for i in pair}
        self.assertIn(new_id, ids)
        self.assertFalse(pix.similar_pairs_stale(self.conn))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 2)   # 중복 행 없음

    def test_refresh_skips_when_nothing_changed_and_isolates_errors(self):
        self.phone_index(self.write_photo("IMG_0001.JPG"))
        self.phone_index(self.write_photo("IMG_0002.JPG", size=(320, 240)))
        pix.compute_similar_pairs(self.conn)
        self.assertFalse(pix.similar_pairs_stale(self.conn))

        with mock.patch.object(pix, "compute_similar_pairs", wraps=pix.compute_similar_pairs) as spy:
            self.assertIsNone(pix.refresh_similar_pairs_if_needed(self.conn, changed=False))
            spy.assert_not_called()                              # 바뀐 게 없으면 다시 계산하지 않음
            pix.refresh_similar_pairs_if_needed(self.conn, changed=True)
            spy.assert_called_once()                             # 스캔이 변경을 봤으면 (예전처럼) 계산

        with mock.patch.object(pix, "compute_similar_pairs", side_effect=RuntimeError("x")):
            self.assertIsNone(pix.refresh_similar_pairs_if_needed(self.conn, changed=True))   # 실패해도 예외 없음
        self.assertEqual(len(self.pairs()), 1)                   # 실패한 계산이 기존 쌍을 지우지 않음

    # ---- 2. sync-done ----
    def test_sync_done_starts_scan_when_pairs_are_stale(self):
        start = mock.Mock(return_value="systemd")
        with mock.patch.dict(phone_upload._scan_hook, {"start": start, "running": lambda: False}):
            # 사진이 없는 빈 DB — 할 일 없음
            self.assertEqual(self.sync_done(0).get_json(), {"scan": "not_needed"})
            start.assert_not_called()

            # 폰 업로드로 사진이 인덱싱됐는데 쌍 계산 전 — saved=0 이어도 스캔 시작
            self.phone_index(self.write_photo("IMG_0001.JPG"))
            self.assertEqual(self.sync_done(0).get_json(), {"scan": "systemd"})
            start.assert_called_once()

            # 쌍을 다시 계산했으면 최신 — saved=0 이면 스캔 안 함
            pix.compute_similar_pairs(self.conn)
            self.assertEqual(self.sync_done(0).get_json(), {"scan": "not_needed"})
            self.assertEqual(start.call_count, 1)

            # 새로 저장한 파일이 있으면 언제나 스캔 시작
            self.assertEqual(self.sync_done(3).get_json(), {"scan": "systemd"})
            self.assertEqual(start.call_count, 2)

    def test_sync_done_running_scan_is_reported(self):
        self.phone_index(self.write_photo("IMG_0001.JPG"))
        start = mock.Mock(return_value="systemd")
        with mock.patch.dict(phone_upload._scan_hook, {"start": start, "running": lambda: True}):
            self.assertEqual(self.sync_done(0).get_json(), {"scan": "already_running"})
            start.assert_not_called()

    # ---- 3. after_scan 예산 600초 ----
    def test_after_scan_budget_defaults_to_600_and_reads_config(self):
        self.assertEqual(auto.AUTO_DEDUPE_BUDGET, 600.0)
        seen = []

        def fake_plan(conn, cfg, **kw):
            seen.append(kw.get("budget"))
            return {"auto": [], "conflict": [], "pending": 0, "skipped": 0, "compared": 0, "secs": 0.0}

        with mock.patch.object(auto, "build_plan", side_effect=fake_plan):
            self.assertIsNone(auto.after_scan(self.conn, {"auto_dedupe": False}))   # 꺼져 있으면 아무것도 안 함
            auto.after_scan(self.conn, {"auto_dedupe": True})                        # 기본 600초
            auto.after_scan(self.conn, {"auto_dedupe": True, "auto_dedupe_budget": 900})   # 설정값 반영
            auto.after_scan(self.conn, {"auto_dedupe": True}, budget=30)             # 명시 인자 우선
        self.assertEqual(seen, [600.0, 900.0, 30.0])


if __name__ == "__main__":
    unittest.main()
