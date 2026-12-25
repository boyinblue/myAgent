#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 달력 날짜별 대표 사진 썸네일(/api/photos/daily-covers) · 달력에서 랜덤 키워드 숨김 회귀 테스트

- GET /api/photos/daily-covers?from&to: 날짜(YYYY-MM-DD)마다 {photo_id, thumb_url, rotation} 한 장.
  · 로그인 필요 · from/to 형식·62일 상한 검증
  · 사진 목록과 같은 가시성(_visibility_clause): 민감(보기 OFF 제외) · 숨김(보기 OFF 제외) · allowed_tags ·
    missing = 0 필터를 통과한 사진만 고름
  · 대표 순서는 하루씩 보기와 같음: 좋아요 → 비추천·우선순위 낮춤 뒤로 → 인물 → 이미지(동영상보다) →
    선명한 것 → 먼저 찍은 것
  · 사진이 없는 날은 응답에 없음
- 템플릿: 달력 칸(<button class="calendar-day">)에 loading="lazy" 대표 썸네일 <img class="calendar-day-cover"> 를
  넣고, 달력 보기(switchView('calendar'))에서는 랜덤 키워드 영역(#contentsKeywordSection)을 숨깁니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_calendar_daily_covers.py' -v
"""

import hashlib
import os
import sys
import tempfile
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
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class CalendarDailyCoversApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def admin(self):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True
            sess["admin_last_active"] = 10 ** 12

    def call(self, path, client=None):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return (client or self.client).get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"})

    def add(self, taken_at, *, media_type="image", fmt="JPEG", sharpness=500, missing=0,
            liked=False, disliked=False, low_priority=False, sensitive=False, hidden=False,
            rotation=0, tags=()):
        self._n += 1
        conn = pix.connect(self.db_path)
        try:
            sha = hashlib.sha256(f"cover-{self._n}".encode()).hexdigest()
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, width, height, sharpness) "
                "VALUES (?, 100, ?, ?, ?, 100, 100, ?)", (sha, fmt, media_type, taken_at, sharpness)).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, f"Pictures/IMG_{pid}.jpg", f"IMG_{pid}.jpg", missing))
            if liked or disliked or low_priority or rotation:
                conn.execute(
                    """INSERT INTO photo_flags (sha256, liked, disliked, low_priority, rotation) VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(sha256) DO UPDATE SET liked = excluded.liked, disliked = excluded.disliked,
                         low_priority = excluded.low_priority, rotation = excluded.rotation""",
                    (sha, int(liked), int(disliked), int(low_priority), rotation))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            for tag in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')", (sha, tag))
            conn.commit()
            return pid
        finally:
            conn.close()

    def covers(self, start, end, client=None):
        resp = self.call(f"/api/photos/daily-covers?from={start}&to={end}", client=client)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return resp.get_json()["days"]

    # ---- 기본 동작·대표 선정 기준 ----

    def test_mapping_includes_only_days_in_range_with_thumb_url(self):
        liked = self.add("2026-12-01T09:00:00", liked=True, rotation=90)
        self.add("2026-12-01T10:00:00")
        vid = self.add("2026-12-02T09:00:00", media_type="video", fmt="MP4", sharpness=900)
        img = self.add("2026-12-02T10:00:00", sharpness=100)
        only_vid = self.add("2026-12-03T09:00:00", media_type="video", fmt="MP4")
        self.add("2026-11-30T09:00:00")   # 기간 밖
        data = self.covers("2026-12-01", "2026-12-31")
        self.assertEqual(set(data), {"2026-12-01", "2026-12-02", "2026-12-03"})
        self.assertEqual(data["2026-12-01"]["photo_id"], liked)
        self.assertEqual(data["2026-12-01"]["rotation"], 90)
        self.assertEqual(data["2026-12-01"]["thumb_url"], f"/api/photos/{liked}/image?size=s")
        # 이미지가 동영상보다 먼저 (선명도가 낮아도)
        self.assertEqual(data["2026-12-02"]["photo_id"], img)
        self.assertEqual(data["2026-12-02"]["thumb_url"], f"/api/photos/{img}/image?size=s")
        # 동영상뿐인 날은 동영상 대표 장면을 씁니다
        self.assertEqual(data["2026-12-03"]["photo_id"], only_vid)
        self.assertNotIn(vid, [v["photo_id"] for v in data.values()])

    def test_liked_then_sharpness_and_first_shot(self):
        a = self.add("2026-12-05T09:00:00", sharpness=100)
        b = self.add("2026-12-05T10:00:00", sharpness=800)
        self.assertEqual(self.covers("2026-12-05", "2026-12-05")["2026-12-05"]["photo_id"], b)
        liked = self.add("2026-12-05T11:00:00", sharpness=10, liked=True)
        self.assertEqual(self.covers("2026-12-05", "2026-12-05")["2026-12-05"]["photo_id"], liked)
        # 비추천·우선순위 낮춤은 뒤로 (좋아요가 없을 때)
        self.add("2026-12-06T09:00:00", sharpness=900, disliked=True)
        normal = self.add("2026-12-06T10:00:00", sharpness=50)
        self.assertEqual(self.covers("2026-12-06", "2026-12-06")["2026-12-06"]["photo_id"], normal)

    def test_missing_files_excluded(self):
        self.add("2026-12-07T09:00:00", liked=True, missing=1)
        ok = self.add("2026-12-07T10:00:00")
        self.assertEqual(self.covers("2026-12-07", "2026-12-07")["2026-12-07"]["photo_id"], ok)
        self.add("2026-12-08T09:00:00", missing=1)
        self.assertNotIn("2026-12-08", self.covers("2026-12-07", "2026-12-08"))

    # ---- 권한·민감·숨김·허용 태그 필터 ----

    def test_sensitive_excluded_unless_admin_shows_them(self):
        sens = self.add("2026-12-10T09:00:00", sensitive=True, liked=True)
        normal = self.add("2026-12-10T10:00:00")
        # 비관리자: 민감 사진 제외
        self.assertEqual(self.covers("2026-12-10", "2026-12-10")["2026-12-10"]["photo_id"], normal)
        # 관리자도 민감 보기를 켜지 않으면 제외
        self.admin()
        self.assertEqual(self.covers("2026-12-10", "2026-12-10")["2026-12-10"]["photo_id"], normal)
        # 관리자 + show_sensitive=1 → 민감 사진이 대표, 썸네일 주소에 show_sensitive=1 포함
        data = self.covers("2026-12-10", "2026-12-10&show_sensitive=1")
        cover = data["2026-12-10"]
        self.assertEqual(cover["photo_id"], sens)
        self.assertEqual(cover["thumb_url"], f"/api/photos/{sens}/image?size=s&show_sensitive=1")

    def test_hidden_excluded_unless_admin_shows_them(self):
        hid = self.add("2026-12-11T09:00:00", hidden=True, liked=True)
        normal = self.add("2026-12-11T10:00:00")
        self.assertEqual(self.covers("2026-12-11", "2026-12-11")["2026-12-11"]["photo_id"], normal)
        # 비관리자는 show_hidden=1 이어도 무시
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = False
        self.assertEqual(self.covers("2026-12-11", "2026-12-11&show_hidden=1")["2026-12-11"]["photo_id"], normal)
        self.admin()
        self.assertEqual(self.covers("2026-12-11", "2026-12-11")["2026-12-11"]["photo_id"], normal)
        cover = self.covers("2026-12-11", "2026-12-11&show_hidden=1")["2026-12-11"]
        self.assertEqual(cover["photo_id"], hid)

    def test_allowed_tags_restrict_covers_and_admin_ignores_them(self):
        family = self.add("2026-12-12T09:00:00", liked=True, tags=("가족",))
        allowed = self.add("2026-12-12T10:00:00", tags=("선우",))
        self.add("2026-12-13T09:00:00", tags=("가족",))   # 허용 태그 없는 날
        with mock.patch.dict(photos._auth, {"allowed_tags": lambda: ["선우"]}):
            data = self.covers("2026-12-12", "2026-12-13")
        self.assertEqual(set(data), {"2026-12-12"})
        self.assertEqual(data["2026-12-12"]["photo_id"], allowed)
        self.assertNotEqual(data["2026-12-12"]["photo_id"], family)
        # 관리자는 allowed_tags 와 무관하게 전체
        self.admin()
        with mock.patch.dict(photos._auth, {"allowed_tags": lambda: ["선우"]}):
            data = self.covers("2026-12-12", "2026-12-13")
        self.assertEqual(data["2026-12-12"]["photo_id"], family)   # 좋아요 우선
        self.assertIn("2026-12-13", data)

    # ---- 로그인·입력 검증 ----

    def test_requires_login_and_validates_range(self):
        anon = dashboard_app.app.test_client()
        r = self.call("/api/photos/daily-covers?from=2026-12-01&to=2026-12-31", client=anon)
        self.assertIn(r.status_code, (401, 403))
        self.assertEqual(self.call("/api/photos/daily-covers?from=bad&to=2026-12-31").status_code, 400)
        self.assertEqual(self.call("/api/photos/daily-covers?from=2026-12-31&to=2026-12-01").status_code, 400)
        self.assertEqual(self.call("/api/photos/daily-covers?from=2026-01-01&to=2026-12-31").status_code, 400)
        self.assertEqual(self.call("/api/photos/daily-covers").status_code, 400)


class CalendarTemplateTest(unittest.TestCase):
    def test_calendar_view_hides_random_keyword_section(self):
        self.assertIn('id="contentsKeywordSection"', TEMPLATE)
        switch = TEMPLATE[TEMPLATE.index("function switchView(mode) {"):]
        switch = switch[:switch.index("function toggleHiddenPosts()")]
        self.assertIn("contentsKeywordSection", switch)
        self.assertIn("isCalendar ? 'none' : ''", switch)
        # 랜덤 키워드 영역은 콘텐츠 탭의 달력 패널 바깥에 있고, 다른 탭의 랜덤 글·사진은 그대로 둡니다
        self.assertIn('id="randomList"', TEMPLATE)
        self.assertIn('id="randomMedia"', TEMPLATE)

    def test_calendar_day_cell_shows_lazy_cover_thumbnail(self):
        render = TEMPLATE[TEMPLATE.index("function renderCalendarDayCell(label, dateKey, info) {"):]
        render = render[:render.index("// ---------------- 날짜 페이지 ----------------")]
        self.assertIn("calendarExtras.covers", render)
        self.assertIn('class="calendar-day-cover"', render)
        self.assertIn('loading="lazy"', render)
        self.assertIn("object-fit", TEMPLATE[TEMPLATE.index(".calendar-day-cover {"):TEMPLATE.index(".calendar-day-cover {") + 400])
        # 사진이 없는 날은 기존 숫자만 그대로
        self.assertIn("calendar-day-number", render)
        self.assertIn("cover && cover.thumb_url", render)

    def test_calendar_extras_fetches_daily_covers_in_one_request(self):
        fn = TEMPLATE[TEMPLATE.index("async function loadCalendarExtras(from, to) {"):]
        fn = fn[:fn.index("function renderMonthCalendar(")]
        self.assertIn("/api/photos/daily-covers?", fn)
        self.assertIn("covers: covers.days || {}", fn)
        self.assertIn("show_sensitive", fn)


if __name__ == "__main__":
    unittest.main()
