#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎞 움직이는 GIF 목록 미리보기 회귀 테스트

- 목록 API(/api/photos · /api/photos/days · /api/photos/daily-covers · /api/photos/folders · /api/photos/tags)가
  format·is_animated(표지는 cover_format·cover_animated)를 내려 줍니다.
- /api/photos/<id>/animation: 로그인 필요(401) · GIF 만(image/gif) · 민감(show_sensitive=1)·숨김(관리자) 규칙.
- 대시보드 템플릿: 사진 그리드·그날보기(하루씩 보기)·달력·폴더/태그 표지의 썸네일이
  움직이는 GIF 일 때 원본 GIF 주소를 data-gif-src 로 달고, 12MB 초과는 자동 재생하지 않으며(마우스 올림 시 재생),
  회전이 걸린 GIF 는 정지 썸네일을 유지합니다. GIF 배지·지연 로딩(loading="lazy")도 확인합니다.
- GIF 원본 정리 옵션 3가지(keep_all · keep_rep 기본값 · delete_all)가 API 응답·마법사 UI·요청 본문에 반영됩니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_gif_grid_preview.py' -v
"""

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
import photo_index as pix  # noqa: E402
import photo_burst  # noqa: E402
import photos  # noqa: E402
from PIL import Image  # noqa: E402

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
PHOTOS_PY = (WEB_DASHBOARD_DIR / "photos.py").read_text(encoding="utf-8")

RED, GREEN, BLUE = (220, 30, 30), (30, 200, 30), (30, 30, 220)


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _gif_frames(path, colors=(RED, GREEN), size=(64, 48)):
    frames = [Image.new("RGB", size, c) for c in colors]
    frames[0].save(path, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)


class _GifApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "ssd"
        (self.root / "Pictures").mkdir(parents=True)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.cfg = {"media": [{"name": "SSD", "path": str(self.root)}], "db_path": self.db_path,
                    "sensitive_until_year": 2015}
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        pix.register_functions(self.conn)
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        self.conn.commit()
        self._n = 0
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

    def add(self, taken_at, *, fmt="JPEG", is_animated=0, ext=None, color=None, size=(64, 48)):
        self._n += 1
        color = color or ((37 * self._n) % 250, (83 * self._n) % 250, (131 * self._n) % 250)
        ext = ext or (".gif" if fmt == "GIF" else ".jpg")
        rel = f"Pictures/IMG_{self._n:04d}{ext}"
        path = self.root / rel
        if fmt == "GIF" and is_animated:
            _gif_frames(path, colors=(color, GREEN))
        elif fmt == "GIF":
            Image.new("RGB", size, color).save(path, format="GIF")
        else:
            Image.new("RGB", size, color).save(path, format="JPEG", quality=95)
        pid = self.conn.execute(
            """INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, camera_model, width, height,
                   phash, dhash, brightness, sharpness, clipped_ratio, exif_json, is_animated)
               VALUES (?, ?, ?, 'image', ?, 'CAM', ?, ?, ?, ?, 120, 900, 0, NULL, ?)""",
            (pix.sha256_file(path), path.stat().st_size, fmt, taken_at, *size, "0" * 16, "0" * 16, is_animated)
        ).lastrowid
        self.conn.execute("""INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing)
                             VALUES (?, 1, ?, ?, ?, 0)""", (pid, rel, path.name, path.stat().st_size))
        self.conn.commit()
        return pid

    def tag(self, pid, tag):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
        self.conn.commit()

    def flag(self, pid, **cols):
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
        keys = list(cols)
        self.conn.execute(
            f"INSERT INTO photo_flags (sha256, {', '.join(keys)}) VALUES (?, {', '.join('?' * len(keys))})",
            [sha] + [cols[k] for k in keys])
        self.conn.commit()

    def post(self, path="/api/photos/bursts/gif", **body):
        return self.call("post", path, json=body)


class GifPreviewApiTest(_GifApiBase):
    # ---- 🎞 움직이는 GIF 목록 미리보기 API ----

    def test_photo_list_includes_format_and_is_animated(self):
        gif = self.add("2026-12-25T10:00:00", fmt="GIF", is_animated=1)
        still = self.add("2026-12-25T10:00:01", fmt="GIF", is_animated=0)
        jpg = self.add("2026-12-25T10:00:02")
        data = self.call("get", "/api/photos?per_page=60").get_json()
        items = {it["id"]: it for it in data["items"]}
        self.assertEqual((items[gif]["format"], items[gif]["is_animated"]), ("GIF", True))
        self.assertEqual((items[still]["format"], items[still]["is_animated"]), ("GIF", False))
        self.assertEqual((items[jpg]["format"], items[jpg]["is_animated"]), ("JPEG", False))

    def test_days_and_daily_covers_include_cover_gif_fields(self):
        gif = self.add("2026-12-20T09:00:00", fmt="GIF", is_animated=1)
        jpg = self.add("2026-12-21T09:00:00")
        days = self.call("get", "/api/photos/days?year=2026&month=2026-12").get_json()["days"]
        by_date = {d["date"]: d for d in days}
        self.assertEqual((by_date["2026-12-20"]["cover"], by_date["2026-12-20"]["format"],
                          by_date["2026-12-20"]["is_animated"]), (gif, "GIF", True))
        self.assertGreater(by_date["2026-12-20"]["size_bytes"], 0)
        self.assertEqual((by_date["2026-12-21"]["format"], by_date["2026-12-21"]["is_animated"]), ("JPEG", False))
        covers = self.call("get", "/api/photos/daily-covers?from=2026-12-20&to=2026-12-21").get_json()["days"]
        self.assertEqual((covers["2026-12-20"]["photo_id"], covers["2026-12-20"]["format"],
                          covers["2026-12-20"]["is_animated"]), (gif, "GIF", True))
        self.assertEqual((covers["2026-12-21"]["photo_id"], covers["2026-12-21"]["is_animated"]), (jpg, False))

    def test_folder_and_tag_covers_include_gif_fields(self):
        gif = self.add("2026-12-20T09:00:00", fmt="GIF", is_animated=1)
        self.tag(gif, "움직임")
        folders = self.call("get", "/api/photos/folders").get_json()["folders"]
        self.assertEqual(len(folders), 1)
        self.assertEqual((folders[0]["cover"], folders[0]["cover_format"], folders[0]["cover_animated"]),
                         (gif, "GIF", True))
        self.assertGreater(folders[0]["cover_size_bytes"], 0)
        tags = self.call("get", "/api/photos/tags").get_json()["tags"]
        self.assertEqual((tags[0]["cover"], tags[0]["cover_format"], tags[0]["cover_animated"]), (gif, "GIF", True))

    def test_animation_endpoint_returns_gif_and_guards(self):
        gif = self.add("2026-12-20T09:00:00", fmt="GIF", is_animated=1)
        jpg = self.add("2026-12-20T09:00:01")
        r = self.call("get", f"/api/photos/{gif}/animation")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "image/gif")
        self.assertTrue(r.data.startswith(b"GIF8"))
        self.assertEqual(self.call("get", f"/api/photos/{jpg}/animation").status_code, 404)
        # 로그인 전에는 401 (정상 가드)
        anon = dashboard_app.app.test_client()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            r = anon.get(f"/api/photos/{gif}/animation", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r.status_code, 401)

    def test_animation_endpoint_respects_sensitive_and_hidden(self):
        # 2026년 사진은 sensitive_until_year(2015) 밖이라 '민감' 지정은 관리자 전용 토글입니다
        sens = self.add("2026-12-20T09:00:00", fmt="GIF", is_animated=1)
        self.flag(sens, sensitive=1)
        hidden = self.add("2026-12-20T09:00:01", fmt="GIF", is_animated=1)
        self.flag(hidden, hidden=1)
        # 비관리자(일반 로그인): 민감·숨김 모두 404
        self.assertEqual(self.call("get", f"/api/photos/{sens}/animation").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{hidden}/animation").status_code, 404)
        self.admin()
        # 관리자: 민감은 show_sensitive=1 일 때만, 숨김은 관리자면 바로 (목록과 같은 규칙)
        self.assertEqual(self.call("get", f"/api/photos/{sens}/animation").status_code, 404)
        r = self.call("get", f"/api/photos/{sens}/animation?show_sensitive=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "image/gif")
        self.assertIn("no-store", r.headers.get("Cache-Control", ""))
        self.assertEqual(self.call("get", f"/api/photos/{hidden}/animation").status_code, 200)


class GifCleanupModeApiTest(_GifApiBase):
    """🎞 GIF 원본 정리 옵션 3가지 (keep_all / keep_rep / delete_all) + 예전 cleanup 하위 호환."""

    def burst(self):
        ids = [self.add(f"2026-12-19T10:00:0{i * 3}", color=(30 + 60 * i, 120, 200 - 50 * i)) for i in range(3)]
        for a, b in zip(ids, ids[1:]):
            self.conn.execute("INSERT OR IGNORE INTO photo_similar_pairs (a, b, distance) VALUES (?, ?, 2)",
                              (min(a, b), max(a, b)))
        self.conn.commit()
        return ids

    def paths(self, ids):
        return {i: self.root / self.conn.execute(
            "SELECT rel_path FROM photo_files WHERE photo_id = ? AND missing = 0", (i,)).fetchone()[0] for i in ids}

    def test_cleanup_mode_keep_all_keeps_every_original(self):
        self.admin()
        ids = self.burst()
        paths = self.paths(ids)
        resp = self.post(photo_ids=ids, keep_id=ids[1], cleanup_mode="keep_all")
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["cleanup_mode"], data["moved"], data["batch"], data["skipped"]), ("keep_all", 0, None, []))
        self.assertTrue(all(p.exists() for p in paths.values()))
        self.assertNotIn("정리함 이동", self.conn.execute(
            "SELECT note FROM photo_flags WHERE sha256 = (SELECT sha256 FROM photos WHERE id = ?)", (data["gif_id"],)
        ).fetchone()[0] or "")

    def test_cleanup_mode_keep_rep_keeps_only_representative(self):
        self.admin()
        ids = self.burst()
        paths = self.paths(ids)
        data = self.post(ids=ids, keep_id=ids[1], cleanup_mode="keep_rep").get_json()
        self.assertEqual((data["cleanup_mode"], data["moved"], data["skipped"]), ("keep_rep", 2, []))
        self.assertTrue(data["batch"])
        self.assertEqual([paths[i].exists() for i in ids], [False, True, False])
        self.assertTrue((self.root / data["path"]).is_file())
        note = self.conn.execute("SELECT note FROM photo_flags WHERE sha256 = (SELECT sha256 FROM photos WHERE id = ?)",
                                 (data["gif_id"],)).fetchone()[0]
        self.assertIn("정리함 이동(2장)", note)
        self.assertEqual(pix.restore_batch(self.conn, self.cfg, data["batch"])["restored"], 2)
        self.assertTrue(all(p.exists() for p in paths.values()))

    def test_cleanup_mode_delete_all_moves_every_original_and_links_gif(self):
        self.admin()
        ids = self.burst()
        paths = self.paths(ids)
        resp = self.post(photo_ids=ids, keep_id=ids[0], cleanup_mode="delete_all")
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual((data["cleanup_mode"], data["moved"], data["skipped"]), ("delete_all", 3, []))
        self.assertTrue(data["batch"])
        gif_path = self.root / data["path"]
        self.assertTrue(gif_path.is_file())
        # 원본 3장 모두 정리함으로 (대표 사진 포함)
        self.assertEqual([p.exists() for p in paths.values()], [False, False, False])
        trash = self.conn.execute("SELECT photo_id, kept_photo_id, kept_rel_path FROM photo_trash WHERE batch = ? "
                                  "ORDER BY photo_id", (data["batch"],)).fetchall()
        self.assertEqual([r["photo_id"] for r in trash], sorted(ids))
        self.assertEqual({r["kept_photo_id"] for r in trash}, {data["gif_id"]})   # 남는 것은 새 GIF
        self.assertEqual({r["kept_rel_path"] for r in trash}, {data["path"]})
        note = self.conn.execute("SELECT note FROM photo_flags WHERE sha256 = (SELECT sha256 FROM photos WHERE id = ?)",
                                 (data["gif_id"],)).fetchone()[0]
        self.assertIn("정리함 이동(3장)", note)
        # 되돌리면 원본 3장 복구
        self.assertEqual(pix.restore_batch(self.conn, self.cfg, data["batch"])["restored"], 3)
        self.assertTrue(all(p.exists() for p in paths.values()))

    def test_cleanup_mode_rejects_unknown_value(self):
        self.admin()
        ids = self.burst()
        for bad in ("bogus", 1, ["keep_rep"], "delete"):
            with self.subTest(bad=bad):
                r = self.post(ids=ids, keep_id=ids[0], cleanup_mode=bad)
                self.assertEqual((r.status_code, r.get_json().get("error_code")), (400, "bad_cleanup_mode"))
        self.assertEqual(list(self.root.rglob("*.gif")), [])
        self.assertTrue(all(p.exists() for p in self.paths(ids).values()))
        with self.assertRaises(photos.BurstGifError) as ctx:
            photos.create_burst_gif_for_ids(set(ids), ids[0], cleanup_mode="bogus")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "bad_cleanup_mode"))

    def test_legacy_cleanup_flag_is_backward_compatible(self):
        self.admin()
        ids = self.burst()
        no_flag = self.post(photo_ids=ids, keep_id=ids[1]).get_json()
        self.assertEqual((no_flag["cleanup_mode"], no_flag["moved"]), ("keep_all", 0))
        self.assertTrue(all(p.exists() for p in self.paths(ids).values()))
        # 같은 선택으로 다시 만들어도 기존 GIF 재사용 + cleanup_mode 적용
        legacy = self.post(photo_ids=ids, keep_id=ids[1], cleanup=True).get_json()
        self.assertEqual((legacy["cleanup_mode"], legacy["moved"], legacy["existing"]), ("keep_rep", 2, True))

    def test_delete_all_does_not_touch_originals_when_gif_creation_fails(self):
        self.admin()
        ids = self.burst()
        paths = self.paths(ids)
        with mock.patch.object(photo_burst, "make_gif", side_effect=photo_burst.BurstError("만들기 실패")):
            r = self.post(photo_ids=ids, keep_id=ids[0], cleanup_mode="delete_all")
        self.assertEqual(r.status_code, 409)
        self.assertTrue(all(p.exists() for p in paths.values()))   # GIF 저장·등록 전에 원본을 옮기지 않음
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_trash").fetchone()[0], 0)
        self.assertEqual(list(self.root.rglob("*.gif")), [])

    def test_phone_route_ignores_legacy_cleanup_and_accepts_cleanup_mode(self):
        # 아이폰 API 는 cleanup_mode 를 보낸 경우에만 원본을 옮기고, 예전 cleanup 불리언은 계속 무시합니다
        src = (WEB_DASHBOARD_DIR / "phone_upload.py").read_text(encoding="utf-8")
        self.assertIn('cleanup_mode = "keep_all" if body.get("cleanup_mode") in (None, "") else photos_api.resolve_cleanup_mode(body)',
                      src)
        self.assertIn("cleanup=False, cleanup_mode=cleanup_mode", src)
        self.assertIn('"error_code": "bad_cleanup_mode"', src)


class GifPreviewTemplateTest(unittest.TestCase):
    def test_animation_url_matches_show_sensitive_param(self):
        url = _fn("photoAnimationUrl")
        self.assertIn("/api/photos/${id}/animation", url)
        self.assertIn("photoSensitiveOn() ? '?show_sensitive=1' : ''", url)
        img_url = _fn("photoImgUrl")
        self.assertIn("photoSensitiveOn() ? '&show_sensitive=1' : ''", img_url)

    def test_helpers_detect_gif_and_set_auto_threshold(self):
        is_gif = _fn("photoIsAnimatedGif")
        self.assertIn("item.format === 'GIF'", is_gif)
        self.assertIn("Number(item.is_animated) > 0", is_gif)
        self.assertIn("!Number(item.rotation || 0)", is_gif)
        attrs = _fn("photoGifPreviewAttrs")
        self.assertIn("photoAnimationUrl(item.id)", attrs)
        self.assertIn("GIF_PREVIEW_AUTO_MAX_BYTES", attrs)
        self.assertIn("data-gif-src", attrs)
        self.assertIn("data-gif-auto", attrs)
        self.assertIn("const GIF_PREVIEW_AUTO_MAX_BYTES = 12 * 1024 * 1024;", TEMPLATE)
        self.assertIn("const GIF_PREVIEW_AUTO_BUDGET = 64 * 1024 * 1024;", TEMPLATE)
        badge = _fn("photoGifBadgeHtml")
        self.assertIn('class="photo-gif-badge"', badge)
        self.assertIn("GIF</span>", badge)

    def test_grid_day_calendar_and_covers_use_gif_preview(self):
        cell = _fn("photoCell")
        self.assertIn("photoGifPreviewAttrs(gifItem)", cell)
        self.assertIn("photoGifBadgeHtml(gifItem)", cell)
        self.assertIn("<img loading=\"lazy\" src=\"${lockedSensitive ? `/api/photos/${item.id}/blurred` : photoImgUrl(item.id, 's', item.rotation)}\"${lockedSensitive ? '' : photoGifPreviewAttrs(gifItem)}", cell)
        self.assertIn("gifBadge +", cell)
        self.assertIn("${badge}${extra}", cell)
        day = _fn("photoDayCell")
        self.assertIn("photoGifPreviewAttrs(gifCover)", day)
        self.assertIn("photo-day-gif", day)
        self.assertIn('loading="lazy"', day)
        cal = _fn("renderCalendarDayCell")
        self.assertIn("photoGifPreviewAttrs(coverGif)", cal)
        self.assertIn("cover.format", cal)
        self.assertIn("cover.is_animated", cal)
        folders = _fn("renderFolderList")
        self.assertIn("format: f.cover_format", folders)
        self.assertIn("photoGifPreviewAttrs({ id: f.cover, format: f.cover_format", folders)
        tags = _fn("renderTagList")
        self.assertIn("photoGifPreviewAttrs({ id: t.cover, format: t.cover_format", tags)

    def test_observer_auto_play_hover_and_budget(self):
        watch = _fn("watchPhotoGifPreview")
        self.assertIn("img.dataset.gifAuto !== '1'", watch)
        self.assertIn("IntersectionObserver", watch)
        self.assertIn("photoGifAutoActivate", watch)
        auto = _fn("photoGifAutoActivate")
        self.assertIn("GIF_PREVIEW_AUTO_BUDGET", auto)
        self.assertIn("photoGifPreview.autoBytes", auto)
        setup = _fn("setupPhotoGifPreviews")
        self.assertIn("MutationObserver", setup)
        self.assertIn("pointerover", setup)
        self.assertIn(".photo-cell, .photo-day-cell, .calendar-day, .photo-folder-card", setup)
        activate = _fn("photoGifActivate")
        self.assertIn("img.src = src;", activate)
        self.assertIn("img.src = thumbSrc", activate)   # 실패하면 정지 썸네일로 복귀
        self.assertIn("setupPhotoGifPreviews();", TEMPLATE)

    def test_rotation_removes_gif_preview_and_viewer_keeps_animation(self):
        rotate = _fn("rotatePhoto")
        self.assertIn('img.removeAttribute(\'data-gif-src\')', rotate)
        self.assertIn(".photo-gif-badge, .photo-day-gif", rotate)
        viewer = _fn("showViewerAnimation")
        self.assertIn("d.format !== 'GIF' || !d.is_animated || d.rotation", viewer)
        self.assertIn("photoAnimationUrl(d.id)", viewer)
        self.assertIn("photoGifBadge", TEMPLATE)
        self.assertIn(".photo-cell .photo-gif-badge { position: absolute;", TEMPLATE)
        self.assertIn(".photo-day-gif { position: absolute;", TEMPLATE)

    def test_gif_wizard_has_three_cleanup_modes_with_keep_rep_default(self):
        # 3단계: 체크박스 대신 라디오 3가지 (원본 유지 · 대표만 남기기(기본) · 모두 지우기)
        step3 = _fn("burstWizardStep3Html")
        self.assertNotIn('type="checkbox" id="bwCleanup"', step3)
        for mode in ("keep_all", "keep_rep", "delete_all"):
            self.assertIn(f'name="bwCleanupMode" value="{mode}"', step3)
            self.assertIn(f"bwSetCleanupMode('{mode}')", step3)
        self.assertIn("원본 유지", step3)
        self.assertIn("대표 사진만 남기기", step3)
        self.assertIn("모두 지우기 (GIF만 남김)", step3)
        self.assertIn('id="bwCleanupWarn"', step3)
        self.assertIn("대표 사진까지 모두 정리함으로 이동", step3)
        self.assertIn("복원 가능", step3)
        # 기본값은 대표 사진만 남기기 (keep_rep) — 상태와 두 열기 함수 모두
        self.assertIn("cleanupMode: 'keep_rep'", _fn("openBurstWizard"))
        self.assertIn("cleanupMode: 'keep_rep'", _fn("openBurstWizardForPhotos"))
        self.assertNotIn("cleanup: !!", _fn("openBurstWizard"))
        setter = _fn("bwSetCleanupMode")
        self.assertIn("burstWizard.cleanupMode", setter)
        self.assertIn("renderBurstWizard()", setter)

    def test_gif_wizard_step4_and_request_body_reflect_cleanup_mode(self):
        step4 = _fn("burstWizardStep4Html")
        self.assertIn("cleanupMode === 'delete_all'", step4)
        self.assertIn("대표 사진까지 모두 ${removedNames.length}장을 정리함으로 이동", step4)
        self.assertIn("대표 1장만 남기고 ${removedNames.length}장은 정리함으로 이동", step4)
        self.assertIn("원본 그대로 유지", step4)
        run = _fn("runBurstWizard")
        self.assertIn("cleanup_mode: mode, cleanup: mode !== 'keep_all'", run)
        self.assertIn("...cleanupOpt", run)
        # 백엔드 계약(주석·상수) 및 응답 필드
        self.assertIn('GIF_CLEANUP_MODES = ("keep_all", "keep_rep", "delete_all")', PHOTOS_PY)
        self.assertIn('"cleanup_mode": mode', PHOTOS_PY)
        self.assertIn('cleanup=body.get("cleanup") is True, cleanup_mode=cleanup_mode', PHOTOS_PY)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class GifPreviewBehaviorJsTest(unittest.TestCase):
    HARNESS = r"""
var GIF_PREVIEW_AUTO_MAX_BYTES = 12 * 1024 * 1024;
var GIF_PREVIEW_AUTO_BUDGET = 64 * 1024 * 1024;
var photoGifPreview = { observer: null, autoBytes: 0, mo: null };
var photoSensitiveOn = function () { return false; };
function makeImg(src, dataset) {
  var img = {
    dataset: dataset || {},
    attrs: { src: src },
    classes: [],
    classList: { add: function (c) { img.classes.push(c); }, remove: function () {} },
    getAttribute: function (n) { return n === 'src' ? img.attrs.src : null; },
    onerror: null,
    onload: null
  };
  Object.defineProperty(img, 'src', {
    get: function () { return img.attrs.src; },
    set: function (v) { img.attrs.src = v; }
  });
  return img;
}
"""

    def setUp(self):
        self.ctx = quickjs.Context()
        code = "\n".join([
            self.HARNESS,
            _fn("photoAnimationUrl"),
            _fn("photoIsAnimatedGif"),
            _fn("photoGifPreviewAttrs"),
            _fn("photoGifBadgeHtml"),
            _fn("photoGifActivate"),
            _fn("photoGifAutoActivate"),
        ])
        self.ctx.eval(code)

    def test_is_animated_requires_gif_animation_and_no_rotation(self):
        self.assertTrue(self.ctx.eval("photoIsAnimatedGif({format: 'GIF', is_animated: 1, rotation: 0})"))
        self.assertTrue(self.ctx.eval("photoIsAnimatedGif({format: 'GIF', is_animated: true})"))
        self.assertFalse(self.ctx.eval("photoIsAnimatedGif({format: 'GIF', is_animated: 0})"))
        self.assertFalse(self.ctx.eval("photoIsAnimatedGif({format: 'JPEG', is_animated: 1})"))
        self.assertFalse(self.ctx.eval("photoIsAnimatedGif({format: 'GIF', is_animated: 1, rotation: 90})"))
        self.assertFalse(self.ctx.eval("photoIsAnimatedGif(null)"))

    def test_attrs_badge_for_normal_and_large_gif(self):
        normal = self.ctx.eval("photoGifPreviewAttrs({id: 81217, format: 'GIF', is_animated: 1, rotation: 0, size_bytes: 4382131})")
        self.assertIn('data-gif-src="/api/photos/81217/animation"', normal)
        self.assertIn('data-gif-auto="1"', normal)
        self.assertIn('data-gif-bytes="4382131"', normal)
        big = self.ctx.eval("photoGifPreviewAttrs({id: 21946, format: 'GIF', is_animated: 1, rotation: 0, size_bytes: 23335615})")
        self.assertIn('data-gif-auto="0"', big)
        self.assertEqual(self.ctx.eval("photoGifPreviewAttrs({id: 1, format: 'JPEG', is_animated: 0})"), "")
        self.assertEqual(self.ctx.eval("photoGifPreviewAttrs({id: 1, format: 'GIF', is_animated: 1, rotation: 90})"), "")
        badge = self.ctx.eval("photoGifBadgeHtml({format: 'GIF', is_animated: 1, size_bytes: 4382131})")
        self.assertIn('class="photo-gif-badge"', badge)
        self.assertIn(">GIF</span>", badge)
        self.assertEqual(self.ctx.eval("photoGifBadgeHtml({format: 'JPEG', is_animated: 0})"), "")

    def test_activate_swaps_to_animation_and_falls_back_on_error(self):
        src = self.ctx.eval("""
          var img = makeImg('/api/photos/81217/image?size=s', {gifSrc: '/api/photos/81217/animation'});
          photoGifActivate(img);
          img.src;
        """)
        self.assertEqual(src, "/api/photos/81217/animation")
        self.assertEqual(self.ctx.eval("img.dataset.gifState"), "loading")
        self.assertEqual(self.ctx.eval("img.classes.join(',')"), "gif-anim")
        self.ctx.eval("img.onload();")
        self.assertEqual(self.ctx.eval("img.dataset.gifState"), "on")
        # 실패하면 원래 정지 썸네일로 되돌립니다
        self.ctx.eval("img.onerror();")
        self.assertEqual(self.ctx.eval("img.src"), "/api/photos/81217/image?size=s")
        self.assertEqual(self.ctx.eval("img.dataset.gifState"), "failed")

    def test_auto_activate_respects_budget(self):
        over = self.ctx.eval("""
          photoGifPreview.autoBytes = 64 * 1024 * 1024 - 1024;
          var img = makeImg('/thumb', {gifSrc: '/anim', gifBytes: '4382131'});
          photoGifAutoActivate(img);
          img.src;
        """)
        self.assertEqual(over, "/thumb")   # 예산 초과 — 자동으로 받지 않음
        ok = self.ctx.eval("""
          photoGifPreview.autoBytes = 0;
          var img2 = makeImg('/thumb', {gifSrc: '/anim', gifBytes: '4382131'});
          photoGifAutoActivate(img2);
          img2.src;
        """)
        self.assertEqual(ok, "/anim")
        self.assertEqual(self.ctx.eval("photoGifPreview.autoBytes"), 4382131)


if __name__ == "__main__":
    unittest.main()
