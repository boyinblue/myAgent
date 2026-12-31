#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎬 동영상 탭(일반 플레이어 + 쇼츠) 서버·템플릿 회귀 테스트

- GET /api/photos?type=video 목록 요약에 has_subtitle(불리언) · video_codec 이 실리고
  subtitle(음성 인식 원문)은 목록 응답에 절대 싣지 않습니다.
- sort=duration_desc / duration_asc — 길이를 모르는(NULL) 동영상은 맨 뒤, 같은 길이는 id 로 순서 고정,
  페이지를 이어 받아도 중복·누락이 없습니다.
- orientation=portrait(height > width) · landscape(width > height).
- q(파일명·AI 설명·자막 포함) · year · tag · random(seed) 조합.
- /api/photos/facets?type=video 는 동영상만으로 연도·태그를 좁힙니다.
- 권한: 비관리자 allowed_tags · 민감/숨김 제외(403 admin_required) · 관리자 show_sensitive=1/show_hidden=1.
- GET /api/photos/<id>/video Range 요청 → 206 Partial Content.
- dashboard.html: 동영상 탭 버튼(data-tab="videos")·#tab-videos·videos.js/videos.css 로드·switchTab 분기.
- static/videos.js 구문(esprima) · 쇼츠/플레이어 핵심 조각.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_videos_tab.py' -v
"""

import hashlib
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
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402
from _login_helper import login_viewer  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
VIDEOS_JS = (WEB_DASHBOARD_DIR / "static" / "videos.js").read_text(encoding="utf-8")
VIDEOS_CSS = (WEB_DASHBOARD_DIR / "static" / "videos.css").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
RAW_SUBTITLE = "안녕하세요 오늘은 평촌 중앙공원에 왔습니다"


class VideosTabApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.ssd_dir.mkdir()
        self.users_db = Path(self.tmp.name) / "users.db"
        (self.ssd_dir / "2026" / "12").mkdir(parents=True)
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.media = [{"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True}]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)

        env = {
            "DASHBOARD_LOCAL_MODE": "1",
            "USERS_DB_PATH": str(self.users_db),
            "DASHBOARD_ADMIN_PASSWORD": "",
            "DASHBOARD_ADMIN_USERNAME": "admin",
        }
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        dashboard_app.app.config["TESTING"] = True
        dashboard_app.reset_auth_login_rate_limit()
        self.addCleanup(dashboard_app.reset_auth_login_rate_limit)
        with dashboard_app._admin_login_lock:
            dashboard_app._admin_login_failures.clear()
            dashboard_app._admin_login_locked_until.clear()

        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        self._n = 0

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    # ------------------------------------------------------------ helpers
    def as_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time() + 10 ** 6
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)
                sess["role"] = "user"

    def login_user(self, username, password):
        resp = self.call("post", "/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
            return getattr(self.client, method)(path, **kw)

    def add_video(self, *, width=1920, height=1080, duration=None, subtitle=None,
                  taken_at="2026-12-01T09:00:00", fmt="MP4", size_bytes=1000, tags=(),
                  sensitive=False, hidden=False, codec="h264", file_bytes=None,
                  file_name=None, ai_caption=None, media_type="video"):
        self._n += 1
        sha = hashlib.sha256(f"videos-tab-{self._n}-{file_name or ''}".encode()).hexdigest()
        name = file_name or (f"clip{self._n}.mp4" if media_type == "video" else f"shot{self._n}.jpg")
        rel = f"2026/12/{name}"
        data = file_bytes if file_bytes is not None else (b"0123456789" if media_type == "video" else b"img")
        try:
            (self.ssd_dir / rel).write_bytes(data)
        except OSError:
            pass
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "width, height, duration, video_codec, subtitle, mime_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sha, size_bytes, fmt, media_type, taken_at, pix.now_iso(), width, height, duration,
                 codec if media_type == "video" else None, subtitle,
                 "video/mp4" if media_type == "video" else "image/jpeg")).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, size_bytes, missing) "
                "VALUES (?, 1, ?, ?, ?, 0)", (pid, rel, name, size_bytes))
            for t in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, t))
            if ai_caption:
                conn.execute(
                    "INSERT INTO photo_ai (sha256, caption, model, analyzed_at) VALUES (?, ?, 'test', ?)",
                    (sha, ai_caption, pix.now_iso()))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def get_json(self, query=""):
        resp = self.call("get", f"/api/photos{('?' + query) if query else ''}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def ids(self, query=""):
        return [it["id"] for it in self.get_json(query)["items"]]

    # ------------------------------------------------------------ 목록·요약
    def test_type_video_filter_and_has_subtitle_without_raw_text(self):
        v_sub = self.add_video(subtitle=RAW_SUBTITLE, duration=30)
        v_blank = self.add_video(subtitle="   \n ", duration=20)
        v_none = self.add_video(duration=10)
        img = self.add_video(media_type="image", fmt="JPEG", width=1000, height=None, duration=None)

        resp = self.call("get", "/api/photos?type=video&per_page=50")
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        self.assertNotIn(RAW_SUBTITLE, text, "자막 원문이 목록 응답에 실리면 안 됩니다")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        items = data["items"]
        self.assertEqual({it["id"] for it in items}, {v_sub, v_blank, v_none})
        self.assertNotIn(img, {it["id"] for it in items})
        by_id = {it["id"]: it for it in items}
        self.assertIs(by_id[v_sub]["has_subtitle"], True)
        self.assertIs(by_id[v_blank]["has_subtitle"], False)
        self.assertIs(by_id[v_none]["has_subtitle"], False)
        for it in items:
            self.assertNotIn("subtitle", it, "목록 요약에 subtitle 원문 키가 없어야 합니다")
            self.assertEqual(it["media_type"], "video")
            self.assertIn("video_codec", it)

    # ------------------------------------------------------------ 길이순
    def test_duration_sort_nulls_last_deterministic_and_pagination(self):
        v30 = self.add_video(duration=30)
        v120a = self.add_video(duration=120)
        v120b = self.add_video(duration=120)
        v_none = self.add_video(duration=None)
        v5 = self.add_video(duration=5)
        desc = [v120b, v120a, v30, v5, v_none]      # 같은 120초는 id 큰 순
        asc = [v5, v30, v120a, v120b, v_none]       # 같은 120초는 id 작은 순, NULL 은 뒤
        self.assertEqual(self.ids("type=video&sort=duration_desc&per_page=50"), desc)
        self.assertEqual(self.ids("type=video&sort=duration_asc&per_page=50"), asc)
        # 페이지를 이어 받아도 중복·누락이 없습니다 (동률 결정성)
        for sort, expected in (("duration_desc", desc), ("duration_asc", asc)):
            got = []
            for page in (1, 2, 3):
                data = self.get_json(f"type=video&sort={sort}&per_page=2&page={page}")
                got += [it["id"] for it in data["items"]]
                if page < 3:
                    self.assertTrue(data["has_more"])
                else:
                    self.assertFalse(data["has_more"])
            self.assertEqual(got, expected, sort)
            self.assertEqual(len(got), len(set(got)))
        # NULL 끼리도 id 로 순서가 고정됩니다
        v_none2 = self.add_video(duration=None)
        self.assertEqual(self.ids("type=video&sort=duration_desc&per_page=50")[-2:], [v_none2, v_none])
        self.assertEqual(self.ids("type=video&sort=duration_asc&per_page=50")[-2:], [v_none, v_none2])

    # ------------------------------------------------------------ 방향
    def test_orientation_portrait_and_landscape(self):
        portrait = self.add_video(width=1080, height=1920, duration=15)
        portrait2 = self.add_video(width=720, height=1280, duration=40)
        landscape = self.add_video(width=1920, height=1080, duration=20)
        square = self.add_video(width=1000, height=1000, duration=5)
        no_dims = self.add_video(width=None, height=None, duration=3)
        self.assertEqual(set(self.ids("type=video&orientation=portrait&per_page=50")), {portrait, portrait2})
        self.assertEqual(self.ids("type=video&orientation=landscape&per_page=50"), [landscape])
        # 다른 정렬과 함께
        self.assertEqual(self.ids("type=video&orientation=portrait&sort=duration_desc"), [portrait2, portrait])
        self.assertEqual(self.ids("type=video&orientation=portrait&sort=duration_asc"), [portrait, portrait2])
        # 방향 값이 이상하면 무시 (전체)
        self.assertEqual(set(self.ids("type=video&orientation=diagonal&per_page=50")),
                         {portrait, portrait2, landscape, square, no_dims})

    # ------------------------------------------------------------ 검색·연도·태그·랜덤
    def test_q_year_tag_and_random_seed_combinations(self):
        beach = self.add_video(file_name="beach_walk.mp4", taken_at="2026-07-01T10:00:00", duration=60, tags=("가족",))
        caption_hit = self.add_video(taken_at="2026-08-01T10:00:00", duration=20, ai_caption="공원에서 뛰어노는 아이들")
        sub_hit = self.add_video(taken_at="2025-12-31T10:00:00", duration=10, subtitle="새해 카운트다운")
        tag_hit = self.add_video(taken_at="2026-12-01T10:00:00", duration=120, tags=("여행",))
        plain = self.add_video(taken_at="2024-01-01T10:00:00", duration=5)
        # q — 파일명 / AI 설명 / 자막
        self.assertEqual(self.ids("type=video&q=beach"), [beach])
        self.assertEqual(self.ids("type=video&q=공원"), [caption_hit])
        self.assertEqual(self.ids("type=video&q=카운트다운"), [sub_hit])
        # 연도
        self.assertEqual(set(self.ids("type=video&year=2026&per_page=50")), {beach, caption_hit, tag_hit})
        # 태그
        self.assertEqual(self.ids("type=video&tag=가족"), [beach])
        self.assertEqual(self.ids("type=video&tag=여행"), [tag_hit])
        # 조합
        self.assertEqual(self.ids("type=video&year=2026&tag=가족&orientation=landscape&sort=duration_desc"), [beach])
        # 랜덤: 같은 seed 는 늘 같은 순서, 페이지 이어 받기 무중복·전체 포함
        full = self.ids("type=video&sort=random&seed=42&per_page=50")
        self.assertEqual(full, self.ids("type=video&sort=random&seed=42&per_page=50"))
        self.assertEqual(set(full), {beach, caption_hit, sub_hit, tag_hit, plain})
        paged = []
        for page in (1, 2, 3):
            paged += self.ids(f"type=video&sort=random&seed=42&per_page=2&page={page}")
        self.assertEqual(paged, full)
        self.assertEqual(len(paged), len(set(paged)))

    def test_facets_type_video_narrows_years_and_tags(self):
        v2026 = self.add_video(taken_at="2026-12-01T10:00:00", duration=10, tags=("가족",))
        v2024 = self.add_video(taken_at="2024-05-01T10:00:00", duration=20, tags=("여행",))
        self.add_video(media_type="image", fmt="JPEG", taken_at="2023-01-01T10:00:00", width=100, height=100, tags=("사진태그",))
        resp = self.call("get", "/api/photos/facets?type=video")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data["available"])
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["videos"], 2)
        self.assertEqual({y["value"] for y in data["years"]}, {"2026", "2024"})
        self.assertEqual({t["value"] for t in data["tags"]}, {"가족", "여행"})
        # 전체 facets 는 그대로 (이미지 포함)
        allf = self.call("get", "/api/photos/facets").get_json()
        self.assertEqual(allf["total"], 3)
        self.assertIn("사진태그", {t["value"] for t in allf["tags"]})
        self.assertEqual(v2026 != v2024, True)

    # ------------------------------------------------------------ 권한
    def test_non_admin_allowed_tags_and_sensitive_hidden(self):
        users.create_user("viewer", "viewer-pw-12345", display_name="뷰어", role="user",
                          allowed_tags=["가족"], db_path=self.users_db)
        allowed = self.add_video(tags=("가족",), duration=10)
        other = self.add_video(tags=("다른사람",), duration=20)
        allowed_sens = self.add_video(tags=("가족",), duration=30, sensitive=True)
        allowed_hidden = self.add_video(tags=("가족",), duration=40, hidden=True)
        self.login_user("viewer", "viewer-pw-12345")

        data = self.get_json("type=video&per_page=50")
        self.assertEqual([it["id"] for it in data["items"]], [allowed])
        self.assertNotIn(other, [it["id"] for it in data["items"]])
        # show_sensitive/show_hidden 를 붙여도 비관리자에게는 무시됩니다
        data = self.get_json("type=video&per_page=50&show_sensitive=1&show_hidden=1")
        self.assertEqual([it["id"] for it in data["items"]], [allowed])
        # 민감·숨김 전용 요청은 403 admin_required
        for q in ("type=video&sensitive_only=1", "type=video&hidden_only=1",
                  "type=video&has=sensitive", "type=video&has=hidden"):
            resp = self.call("get", f"/api/photos?{q}")
            self.assertEqual(resp.status_code, 403, q)
            self.assertEqual(resp.get_json().get("error"), ADMIN_ERROR)
        # 비관리자는 민감 동영상 원본을 열 수 없습니다 (404)
        for pid in (allowed_sens, allowed_hidden):
            self.assertEqual(self.call("get", f"/api/photos/{pid}/video").status_code, 404)

        # 관리자: 기본 목록은 민감·숨김을 뺍니다
        self.as_admin(True)
        self.assertEqual({it["id"] for it in self.get_json("type=video&per_page=50")["items"]}, {allowed, other})
        # show_sensitive=1 → 민감 동영상 포함 (숨김은 아직 제외)
        sens_ids = {it["id"] for it in self.get_json("type=video&per_page=50&show_sensitive=1")["items"]}
        self.assertEqual(sens_ids, {allowed, other, allowed_sens})
        # show_hidden=1 → 숨김 동영상 포함 (민감은 아직 제외)
        hid_ids = {it["id"] for it in self.get_json("type=video&per_page=50&show_hidden=1")["items"]}
        self.assertEqual(hid_ids, {allowed, other, allowed_hidden})
        both = {it["id"] for it in self.get_json("type=video&per_page=50&show_sensitive=1&show_hidden=1")["items"]}
        self.assertEqual(both, {allowed, other, allowed_sens, allowed_hidden})
        # 민감 동영상 원본은 show_sensitive=1 일 때만 열립니다
        self.assertEqual(self.call("get", f"/api/photos/{allowed_sens}/video").status_code, 404)
        self.assertEqual(self.call("get", f"/api/photos/{allowed_sens}/video?show_sensitive=1").status_code, 200)

    # ------------------------------------------------------------ Range 206
    def test_video_endpoint_range_returns_206(self):
        vid = self.add_video(duration=10, file_bytes=b"0123456789")
        resp = self.call("get", f"/api/photos/{vid}/video", headers={"Range": "bytes=2-5"})
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.data, b"2345")
        self.assertEqual(resp.mimetype, "video/mp4")
        self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
        full = self.call("get", f"/api/photos/{vid}/video")
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.data, b"0123456789")
        # 자막이 있으면 WebVTT 로 받을 수 있습니다
        vs = self.add_video(duration=10, subtitle=RAW_SUBTITLE)
        sub = self.call("get", f"/api/photos/{vs}/subtitle.vtt")
        self.assertEqual(sub.status_code, 200)
        self.assertIn("WEBVTT", sub.get_data(as_text=True))


class VideosTabTemplateTest(unittest.TestCase):
    def _nav(self):
        start = TEMPLATE.index('<nav class="primary-tabs"')
        end = TEMPLATE.index("</nav>", start)
        return TEMPLATE[start:end]

    def test_videos_tab_button_sits_right_of_photos(self):
        nav = self._nav()
        self.assertIn('<button class="primary-tab" data-tab="videos" onclick="switchTab(\'videos\')">동영상</button>', nav)
        self.assertLess(nav.index('data-tab="photos"'), nav.index('data-tab="videos"'))
        self.assertLess(nav.index('data-tab="videos"'), nav.index('data-tab="history"'))
        # 해시(#videos)는 data-tab 목록에서 자동으로 알려집니다 (showTabFromUrl)
        self.assertIn("const known = [...document.querySelectorAll('.primary-tab')].map((b) => b.dataset.tab);", TEMPLATE)

    def test_videos_section_and_static_assets(self):
        self.assertIn('<section class="tab-panel" id="tab-videos">', TEMPLATE)
        self.assertIn('id="videoMain"', TEMPLATE)
        self.assertIn('id="videoQueue"', TEMPLATE)
        self.assertIn('id="videoShortsTrack"', TEMPLATE)
        self.assertIn('id="videoModeShortsBtn"', TEMPLATE)
        self.assertIn("filename='videos.js'", TEMPLATE)
        self.assertIn("filename='videos.css'", TEMPLATE)
        # switchTab: 동영상 탭 진입 초기화 + 이탈 시 정지·해제
        switch = TEMPLATE[TEMPLATE.index("function switchTab(tabName, push = true) {"):]
        self.assertIn("window.videosTab.open();", switch[:switch.index("function csrfToken") if "function csrfToken" in switch else 20000])
        self.assertIn("if (tabName !== 'videos' && document.getElementById('tab-videos')?.classList.contains('active') && window.videosTab) window.videosTab.close();", TEMPLATE)
        self.assertIn("if (['photos', 'settings', 'videos'].includes(tabName)) syncPhotoAdminIfStale();", TEMPLATE)

    def test_primary_tabs_use_flexible_layout_for_admin_tabs(self):
        rule = TEMPLATE[TEMPLATE.index(".primary-tabs {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tabs {"))]
        self.assertIn("display: flex;", rule)
        self.assertNotIn("repeat(5, minmax(0, 1fr))", rule)
        tab = TEMPLATE[TEMPLATE.index(".primary-tab {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tab {"))]
        self.assertIn("flex: 1 1 0;", tab)
        settings = TEMPLATE[TEMPLATE.index(".primary-tab-settings {"):TEMPLATE.index("}", TEMPLATE.index(".primary-tab-settings {"))]
        self.assertIn("flex: 0 0 auto;", settings)
        # 모바일은 기존 가로 스크롤 유지
        mobile = TEMPLATE[TEMPLATE.index("@media (max-width: 768px)"):TEMPLATE.index("@media (max-width: 360px)")]
        self.assertIn("overflow-x: auto;", mobile)
        self.assertIn("flex: 0 0 auto;", mobile)

    def test_videos_js_parses_and_has_core_behaviors(self):
        import esprima
        esprima.parseScript(VIDEOS_JS)
        for needle in (
            "orientation", "portrait", "show_sensitive", "show_hidden",
            "videoResume", "videoAutoPlay", "videoRepeat", "/video/compat", "subtitle.vtt",
            "NotAllowedError", "다음 동영상 ▶", "ArrowDown", "ArrowUp", "touchstart", "visibilitychange",
            "window.videosTab",
        ):
            self.assertTrue(needle in VIDEOS_JS, needle)
        # 방향 선택지(전체 | 가로 | 세로)는 동영상 탭의 필터 드롭다운에 있습니다
        orient_sel = TEMPLATE[TEMPLATE.index('<select id="videoOrientation"'):TEMPLATE.index('</select>', TEMPLATE.index('<select id="videoOrientation"'))]
        self.assertIn('value="landscape"', orient_sel)
        self.assertIn('value="portrait"', orient_sel)
        # 정렬 선택지(긴 순/짧은 순)는 동영상 탭의 정렬 드롭다운에 있습니다
        sort_sel = TEMPLATE[TEMPLATE.index('<select id="videoSort"'):TEMPLATE.index('</select>', TEMPLATE.index('<select id="videoSort"'))]
        for opt in ('value="taken_desc"', 'value="taken_asc"', 'value="random"',
                    'value="duration_desc"', 'value="duration_asc"'):
            self.assertIn(opt, sort_sel)
        # 이어보기 구간: 5초 이상 ~ 끝 10초 전
        self.assertIn("saved >= 5", VIDEOS_JS)
        self.assertIn("v.duration - 10", VIDEOS_JS)
        # 쇼츠: 현재 1개만 src — 이웃은 포스터만 미리 준비
        self.assertIn("prepareShortsNeighbors", VIDEOS_JS)
        self.assertIn("unmountOtherShorts", VIDEOS_JS)

    def test_videos_css_has_portrait_and_shorts_rules(self):
        self.assertIn("aspect-ratio: 9 / 16", VIDEOS_CSS)
        self.assertIn("max-height: 78vh", VIDEOS_CSS)
        self.assertIn("object-fit: contain", VIDEOS_CSS)
        self.assertIn("touch-action: none", VIDEOS_CSS)
        self.assertIn("overscroll-behavior: contain", VIDEOS_CSS)
        self.assertIn("grid-template-columns: minmax(0, 1fr) 360px", VIDEOS_CSS)


if __name__ == "__main__":
    unittest.main()
