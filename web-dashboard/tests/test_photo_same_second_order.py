#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⏱ 같은 1초 안에 연속 촬영된 사진의 순서(파일명 자연 숫자순) 회귀 테스트

taken_at 이 초 단위까지만 저장돼 같은 초의 사진들이 업로드 순서(id)대로 뒤집혀 보이던 문제:
- tools/photo_index.natural_key: IMG_4664 < IMG_4665_1 < IMG_4666_1 < IMG_4669 < IMG_4672, IMG_99 < IMG_100
- GET /api/photos?sort=taken_asc: 같은 taken_at 이면 파일 이름 자연 숫자 오름차순
  taken_desc: 같은 taken_at 이면 파일 이름 내림차순 (taken_asc 의 정확한 역순)
- GIF 프레임 순서: create_burst_gif_for_ids(selection=True) 및 photo_burst.burst_groups 가
  같은 taken_at 동률일 때 id 대신 파일 이름 자연 숫자 오름차순

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_same_second_order.py' -v
"""

import json
import os
import re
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
from _login_helper import login_viewer  # noqa: E402
import photo_burst  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
from PIL import Image  # noqa: E402

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _js_fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"dashboard.html 에서 {name} 함수를 찾지 못했습니다")
    return m.group(0)

SAME_SECOND = "2025-06-15T14:45:38"
COLORS = [(230, 20, 20), (20, 200, 20), (20, 20, 230), (230, 200, 20), (200, 20, 200), (20, 200, 200)]


class NaturalKeyTest(unittest.TestCase):
    def test_numeric_runs_sort_by_value(self):
        names = ["IMG_4672.HEIC", "IMG_4669.HEIC", "IMG_4666_1.HEIC", "IMG_4665_1.HEIC", "IMG_4664.HEIC"]
        self.assertEqual(sorted(names, key=pix.natural_key),
                         ["IMG_4664.HEIC", "IMG_4665_1.HEIC", "IMG_4666_1.HEIC", "IMG_4669.HEIC", "IMG_4672.HEIC"])
        self.assertEqual(sorted(["IMG_100.JPG", "IMG_99.JPG", "IMG_9.JPG"], key=pix.natural_key),
                         ["IMG_9.JPG", "IMG_99.JPG", "IMG_100.JPG"])
        self.assertEqual(sorted(["IMG_4672.HEIC", "IMG_4664.HEIC"], key=pix.natural_key, reverse=True),
                         ["IMG_4672.HEIC", "IMG_4664.HEIC"])
        # 대소문자 무시 · 날짜가 붙은 이름
        self.assertEqual(pix.natural_key("img_4664.heic"), pix.natural_key("IMG_4664.HEIC"))
        self.assertLess(pix.natural_key("20250615_IMG_4664.HEIC"), pix.natural_key("20250615_IMG_4665.HEIC"))
        self.assertEqual(pix.natural_key(None), "")


class SameSecondOrderApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "ssd"
        (self.root / "Pictures" / "DCIM").mkdir(parents=True)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path,
                    "sensitive_until_year": 2015}
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        pix.register_functions(self.conn)
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        self.conn.commit()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        for p in (mock.patch.object(photos, "_db", side_effect=self._fresh_db),
                  mock.patch.object(photos, "_media_root", return_value=self.root),
                  mock.patch.object(pix, "check_medium", return_value=(True, None, {})),
                  mock.patch.object(pix, "AUTO_LOG_PATH", Path(self.tmp.name) / "auto.log")):
            p.start()
            self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, self.cfg

    def admin(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = time.time()

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add(self, name, taken_at, color, *, camera="Apple iPhone 15", dhash=None, exif=None, phash="0" * 16):
        rel = f"Pictures/DCIM/{name}"
        path = self.root / rel
        Image.new("RGB", (64, 48), color).save(path, format="JPEG", quality=95)
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                   phash, dhash, brightness, sharpness, clipped_ratio, exif_json, is_animated)
               VALUES (?, ?, 'JPEG', 'image', ?, ?, 64, 48, ?, ?, 120, 900, 0, ?, 0)""",
            (pix.sha256_file(path), path.stat().st_size, taken_at, camera, phash,
             dhash or "0" * 16, exif)
        ).lastrowid
        self.conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
                             VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, name, path.stat().st_size))
        self.conn.commit()
        return pid

    def names_in_order(self, query):
        data = self.call("get", f"/api/photos?{query}&per_page=60").get_json()
        return [it["file_name"] for it in data["items"]]

    def test_taken_asc_same_second_orders_by_natural_filename(self):
        # 예전에는 아래처럼 업로드 순서(id)가 뒤섞이면 그 순서대로 보였습니다
        for name, color in (("IMG_4666_1.HEIC", COLORS[0]), ("IMG_4672.HEIC", COLORS[1]),
                            ("IMG_4665_1.HEIC", COLORS[2]), ("IMG_4669.HEIC", COLORS[3]),
                            ("IMG_4664.HEIC", COLORS[4])):
            self.add(name, SAME_SECOND, color)
        expected = ["IMG_4664.HEIC", "IMG_4665_1.HEIC", "IMG_4666_1.HEIC", "IMG_4669.HEIC", "IMG_4672.HEIC"]
        self.assertEqual(self.names_in_order("sort=taken_asc&from=2025-06-15&to=2025-06-15"), expected)
        self.assertEqual(self.names_in_order("sort=taken_desc&from=2025-06-15&to=2025-06-15"), expected[::-1])

    def test_taken_asc_natural_number_not_text_order(self):
        # 글자순이면 IMG_100 이 IMG_99 보다 앞에 옵니다 — 숫자 값 순으로 99 다음 100
        for name, color in (("IMG_100.HEIC", COLORS[0]), ("IMG_99.HEIC", COLORS[1]), ("IMG_9.HEIC", COLORS[2])):
            self.add(name, SAME_SECOND, color)
        self.assertEqual(self.names_in_order("sort=taken_asc&from=2025-06-15&to=2025-06-15"),
                         ["IMG_9.HEIC", "IMG_99.HEIC", "IMG_100.HEIC"])
        self.assertEqual(self.names_in_order("sort=taken_desc&from=2025-06-15&to=2025-06-15"),
                         ["IMG_100.HEIC", "IMG_99.HEIC", "IMG_9.HEIC"])

    def test_taken_asc_different_seconds_still_by_taken_at(self):
        self.add("IMG_5000.HEIC", "2025-06-15T14:45:39", COLORS[1])
        self.add("IMG_4664.HEIC", "2025-06-15T14:45:38", COLORS[0])
        self.add("IMG_4665_1.HEIC", "2025-06-15T14:45:38", COLORS[2])
        self.assertEqual(self.names_in_order("sort=taken_asc&from=2025-06-15&to=2025-06-15"),
                         ["IMG_4664.HEIC", "IMG_4665_1.HEIC", "IMG_5000.HEIC"])

    def test_gif_selection_same_second_uses_natural_filename_order(self):
        self.admin()
        # 업로드 순서(id)·요청 순서와 파일 이름 순서를 다르게
        late_id = self.add("IMG_4666_1.HEIC", SAME_SECOND, COLORS[0])
        early_id = self.add("IMG_4664.HEIC", SAME_SECOND, COLORS[1])
        mid_id = self.add("IMG_4665_1.HEIC", SAME_SECOND, COLORS[2])
        other_day = self.add("IMG_4663.HEIC", "2025-06-15T14:45:37", COLORS[3])
        ids = [late_id, early_id, other_day, mid_id]
        body = {"photo_ids": ids, "keep_id": early_id, "cleanup_mode": "keep_all", "frame_ms": 150}
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.post("/api/photos/bursts/gif", json=body, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertIn("원본(4장): IMG_4663.HEIC, IMG_4664.HEIC, IMG_4665_1.HEIC, IMG_4666_1.HEIC", data["note"])
        gif_path = self.root / data["path"]
        with Image.open(gif_path) as gif:
            self.assertEqual(gif.n_frames, 4)
            for i, color in enumerate((COLORS[3], COLORS[1], COLORS[2], COLORS[0])):
                gif.seek(i)
                got = gif.convert("RGB").getpixel((20, 20))
                self.assertTrue(all(abs(x - y) < 16 for x, y in zip(got, color)), (i, got, color))

    def test_burst_groups_same_second_orders_by_natural_filename(self):
        # 같은 초 · 같은 크기지만 dHash 가 달라 '사본'으로 빠지지 않는 연속 촬영 4장 (업로드 순서는 뒤섞음)
        palettes = ["00" * 8, "ff" * 8, "0f" * 8, "f0" * 8]
        names = ["IMG_4666_1.HEIC", "IMG_4663.HEIC", "IMG_4665_1.HEIC", "IMG_4664.HEIC"]
        added = {}
        for i, (name, dhash) in enumerate(zip(names, palettes)):
            added[name] = self.add(name, SAME_SECOND, COLORS[i], dhash=dhash)
        ids = list(added.values())
        for a in ids:
            for b in ids:
                if a < b:
                    self.conn.execute("INSERT OR IGNORE INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, 2)",
                                      (a, b))
        self.conn.commit()
        groups = photo_burst.burst_groups(self.conn)
        ordered_names = sorted(names, key=pix.natural_key)
        self.assertEqual([[added[n] for n in ordered_names]], [g["ids"] for g in groups])


class WizardSelectionSortTemplateTest(unittest.TestCase):
    """dashboard.html 우클릭 '사진 GIF 만들기' 마법사의 같은 초 정렬 배선."""

    def test_selection_wizard_uses_natural_filename_as_tiebreaker(self):
        body = _js_fn("openBurstWizardForPhotos")
        self.assertIn("compareNaturalPhotoName(a, b) || Number(a.id) - Number(b.id)", body)
        self.assertNotIn("return Number(a.id) - Number(b.id);", body)   # 같은 초를 id 순으로 떨구던 예전 코드
        # 공용 헬퍼가 템플릿에 정의되어 있습니다
        for name in ("naturalPhotoFileName", "naturalPhotoSortKey", "compareNaturalPhotoName"):
            _js_fn(name)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class WizardSelectionSameSecondOrderJsTest(unittest.TestCase):
    """openBurstWizardForPhotos() 를 quickjs 로 실행해 같은 초 사진 순서를 확인합니다."""

    HARNESS = r"""
var photoState = { items: {} };
var burstWizard = {};
var BURST_WIZARD_MIN_MS = 100, BURST_WIZARD_MAX_MS = 1500, BURST_WIZARD_MAX_FRAMES = 60;
var lastAlert = '';
function alert(m) { lastAlert = m; }
var document = { getElementById: function () { return null; } };
function setBurstWizardTitle() {}
function renderBurstWizard() {}
function loadBurstWizardFolders() {}
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval("\n".join([
            self.HARNESS,
            _js_fn("naturalPhotoFileName"),
            _js_fn("naturalPhotoSortKey"),
            _js_fn("compareNaturalPhotoName"),
            _js_fn("openBurstWizardForPhotos"),
        ]))

    def open_wizard(self, photos, keep_id=None, video_count=0):
        self.ctx.eval("var __photos = %s;" % json.dumps(photos))
        self.ctx.eval("photoState.items = {}; __photos.forEach(function (p) { photoState.items[p.id] = p; });")
        ids = [p["id"] for p in photos]
        self.ctx.eval("openBurstWizardForPhotos(%s, %s, %d);"
                      % (json.dumps(ids), json.dumps(keep_id), video_count))
        self.assertEqual(self.ctx.eval("lastAlert"), "")
        return json.loads(self.ctx.eval(
            "JSON.stringify({ids: burstWizard.photos.map(function (p) { return p.id; }),"
            " keep: burstWizard.keep, open: burstWizard.open, selection: burstWizard.selection,"
            " included: burstWizard.included.size})"))

    def test_img_4663_to_4676_1_same_second_orders_by_natural_filename(self):
        # 2025-06-15 14:45:37~42 사진 14장 — 업로드 순서(id)가 같은 초 안에서 파일 이름 역순이었던 실제 사례
        rows = [
            (4701, "2025-06-15T14:45:37", "IMG_4663.HEIC"),
            (4702, "2025-06-15T14:45:38", "IMG_4666_1.HEIC"),
            (4703, "2025-06-15T14:45:38", "IMG_4665_1.HEIC"),
            (4704, "2025-06-15T14:45:38", "IMG_4664.HEIC"),
            (4705, "2025-06-15T14:45:39", "IMG_4668_1.HEIC"),
            (4706, "2025-06-15T14:45:39", "IMG_4667.HEIC"),
            (4707, "2025-06-15T14:45:40", "IMG_4672.HEIC"),
            (4708, "2025-06-15T14:45:40", "IMG_4671.HEIC"),
            (4709, "2025-06-15T14:45:40", "IMG_4670.HEIC"),
            (4710, "2025-06-15T14:45:40", "IMG_4669.HEIC"),
            (4711, "2025-06-15T14:45:41", "IMG_4675.HEIC"),
            (4712, "2025-06-15T14:45:41", "IMG_4674.HEIC"),
            (4713, "2025-06-15T14:45:41", "IMG_4673.HEIC"),
            (4714, "2025-06-15T14:45:42", "IMG_4676_1.HEIC"),
        ]
        photos = [{"id": pid, "taken_at": t, "file_name": name} for pid, t, name in rows]
        names_by_id = {pid: name for pid, _t, name in rows}
        # 선택(ids) 순서도 뒤섞어 전달 — 마법사가 다시 정렬해야 합니다
        photos_shuffled = [photos[i] for i in (13, 6, 1, 10, 3, 12, 0, 8, 5, 11, 2, 9, 4, 7)]
        res = self.open_wizard(photos_shuffled, keep_id=4703)
        self.assertEqual([names_by_id[i] for i in res["ids"]],
                         ["IMG_4663.HEIC", "IMG_4664.HEIC", "IMG_4665_1.HEIC", "IMG_4666_1.HEIC",
                          "IMG_4667.HEIC", "IMG_4668_1.HEIC", "IMG_4669.HEIC", "IMG_4670.HEIC",
                          "IMG_4671.HEIC", "IMG_4672.HEIC", "IMG_4673.HEIC", "IMG_4674.HEIC",
                          "IMG_4675.HEIC", "IMG_4676_1.HEIC"])
        self.assertEqual(res["ids"], [4701, 4704, 4703, 4702, 4706, 4705, 4710, 4709, 4708, 4707, 4713, 4712, 4711, 4714])
        self.assertEqual(res["keep"], 4703)   # 대표는 그대로 유지
        self.assertTrue(res["open"] and res["selection"])
        self.assertEqual(res["included"], 14)

    def test_numeric_value_order_path_fallback_and_missing_time_last(self):
        same = "2025-06-15T14:45:38"
        photos = [
            {"id": 14, "taken_at": "", "file_name": "IMG_1.HEIC"},                  # 시각 없음 → 맨 뒤
            {"id": 10, "taken_at": same, "path": "SSD:Pictures/DCIM/IMG_100.HEIC"},  # file_name 없으면 path basename
            {"id": 11, "taken_at": same, "file_name": "IMG_99.HEIC"},
            {"id": 12, "taken_at": same, "file_name": "IMG_9.HEIC"},
            {"id": 13, "taken_at": same, "file_name": "IMG_10.HEIC"},
        ]
        res = self.open_wizard(photos, keep_id=12)
        # 글자순이면 IMG_100 이 IMG_9·IMG_99 앞에 옵니다 — 숫자 값 순: 9 → 10 → 99 → 100
        self.assertEqual(res["ids"], [12, 13, 11, 10, 14])

    def test_same_name_and_missing_time_fall_back_to_id(self):
        same = "2025-06-15T14:45:38"
        photos = [
            {"id": 21, "taken_at": same},
            {"id": 20, "taken_at": same},
            {"id": 32, "taken_at": ""},
            {"id": 31, "taken_at": ""},
        ]
        res = self.open_wizard(photos, keep_id=20)
        self.assertEqual(res["ids"], [20, 21, 31, 32])   # 이름·시각이 같으면 마지막 폴백은 id 순

    def test_js_natural_order_matches_server_natural_key(self):
        names = ["IMG_4672.HEIC", "IMG_4669.HEIC", "IMG_4666_1.HEIC", "IMG_4665_1.HEIC", "IMG_4664.HEIC",
                 "IMG_100.HEIC", "IMG_99.HEIC", "IMG_9.HEIC", "DSC_0007.JPG", "photo-10.jpg"]
        self.ctx.eval("var __names = %s;" % json.dumps([{"file_name": n} for n in names]))
        js_order = json.loads(self.ctx.eval(
            "JSON.stringify(__names.slice().sort(compareNaturalPhotoName).map(function (p) { return p.file_name; }))"))
        self.assertEqual(js_order, sorted(names, key=pix.natural_key))


if __name__ == "__main__":
    unittest.main()
