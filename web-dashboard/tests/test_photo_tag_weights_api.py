#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⭐ 태그 점수 순위 API (GET /api/photos/tag-weights) 회귀 테스트

- 관리자 전용: 로그인하지 않으면 401(login_required), 비관리자는 403 admin_required.
- 점수 공식은 사진 탭 '⭐ 선호순'(sort=weight)과 같은 기존 태그 weight 를 그대로 씁니다:
    weight = max(0, (clicks + 20 * global_ctr) / (views + 20)),
    clicks = Σ(click_count + 3 * liked - 5 * disliked), views = Σ view_count.
- _compute_tag_weights 는 기존 키(global_ctr, weights)를 유지하면서 stats 를 함께 돌려줍니다.
- 파라미터: limit(기본 50, 최대 200) · min_views(기본 20, 0~) · source(all|ai|user|face|system|date_auto)
  · q(부분 일치, 대소문자 무시) · sort(weight|views|count|name) · refresh=1(캐시 비우고 재계산).
- 응답: global_ctr, total_tags, tags_with_views, filtered_count, params,
  items: [{rank, tag, weight, count, views, click_count, liked, disliked, weighted_clicks, sources}].
- 설정 화면: ⭐ 태그 점수 순위 타일·카드는 관리자 HTML 에만 있고, 비관리자 HTML 에는 없습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_tag_weights_api.py' -v
"""

import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class PhotoTagWeightsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()

        # 태그별 사진·노출·클릭·좋아요·비추천
        self.p1 = self.add_photo("가족", "여행", views=100, click=10, liked=2)          # 가중 클릭 16
        self.p2 = self.add_photo("Food", views=40, click=5, disliked=1,
                                 extra=[("가족", "user")])                               # 가중 클릭 0
        self.p3 = self.add_photo("Coffee", extra=[("Food", "face")])
        self.p4 = self.add_photo(views=250, click=30,
                                 extra=[("여행", "system"), ("생일", "date_auto")])
        self.p5 = self.add_photo("가족")                                                  # 플래그 없음 → views 0
        self.p6 = self.add_photo("희귀", views=5)                                         # 최소 노출 20 에서 빠짐

        def fresh_db():
            return pix.connect(self.db_path), {"media": [], "db_path": self.db_path}

        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=fresh_db)
        p.start()
        self.addCleanup(p.stop)
        photos._invalidate_weight_cache()

    def tearDown(self):
        photos._invalidate_weight_cache()

    def add_photo(self, *tags, views=0, click=0, liked=0, disliked=0, extra=None):
        src_list = [(t, "ai") for t in tags] + list(extra or [])
        key = "|".join(f"{t}:{s}" for t, s in src_list) + f"|{views}|{click}|{liked}|{disliked}|{self.count_rows()}"
        sha = hashlib.sha256(key.encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, "2026-12-18T09:00:00", pix.now_iso())).lastrowid
            fname = f"IMG_{pid}.JPG"
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, f"2026/12/{fname}", fname))
            conn.executemany("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             [(sha, t, s) for t, s in src_list])
            if views or click or liked or disliked:
                conn.execute(
                    "INSERT INTO photo_flags (sha256, view_count, click_count, liked, disliked, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (sha, views, click, liked, disliked, pix.now_iso()))
            conn.commit()
            return pid
        finally:
            conn.close()

    def count_rows(self):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def get(self, query="", admin=True):
        self.make_admin(admin)
        resp = self.call("get", "/api/photos/tag-weights" + (("?" + query) if query else ""))
        return resp

    # ---- 권한 ----

    def test_requires_login_and_admin(self):
        logout(self.client)
        resp = self.call("get", "/api/photos/tag-weights")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

        login_viewer(self.client)
        self.make_admin(False)
        for query in ("", "?refresh=1", "?min_views=0&limit=5"):
            resp = self.call("get", "/api/photos/tag-weights" + query)
            self.assertEqual(resp.status_code, 403, query)
            self.assertEqual(resp.get_json()["code"], "admin_required")
            self.assertEqual(resp.get_json()["error"], ADMIN_ERROR)

    # ---- 응답 모양과 공식 ----

    def test_default_response_shape_and_formula_matches_weight(self):
        resp = self.get()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        for key in ("global_ctr", "total_tags", "tags_with_views", "filtered_count", "params", "items"):
            self.assertIn(key, data, key)
        # 태그: 가족, 여행, Food, Coffee, 생일, 희귀 = 6개
        self.assertEqual(data["total_tags"], 6)
        self.assertEqual(data["tags_with_views"], 5)      # Coffee 만 노출 0
        self.assertEqual(data["params"], {"limit": 50, "min_views": 20, "source": "all", "q": "", "sort": "weight"})
        # 최소 노출 20: 희귀(5)·Coffee(0) 가 빠지고 4개
        self.assertEqual(data["filtered_count"], 4)
        self.assertEqual([it["tag"] for it in data["items"]], ["여행", "생일", "가족", "Food"])
        self.assertEqual([it["rank"] for it in data["items"]], [1, 2, 3, 4])

        # global_ctr: Σ(click + 3*liked - 5*disliked) / Σ MAX(view, click)
        #   p1 16/100 · p2 0/40 · p4 30/250 · p6 0/5  → 46 / 395
        expected_ctr = 46 / 395
        self.assertAlmostEqual(data["global_ctr"], expected_ctr, places=12)
        expected = {
            "여행": (46 + 20 * expected_ctr) / (350 + 20),
            "생일": (30 + 20 * expected_ctr) / (250 + 20),
            "가족": (16 + 20 * expected_ctr) / (140 + 20),
            "Food": (0 + 20 * expected_ctr) / (40 + 20),
        }
        for it in data["items"]:
            self.assertAlmostEqual(it["weight"], expected[it["tag"]], places=12, msg=it["tag"])
            for key in ("rank", "tag", "weight", "count", "views", "click_count", "liked",
                        "disliked", "weighted_clicks", "sources"):
                self.assertIn(key, it, key)
        by_tag = {it["tag"]: it for it in data["items"]}
        self.assertEqual(by_tag["여행"]["count"], 2)
        self.assertEqual(by_tag["여행"]["views"], 350)
        self.assertEqual(by_tag["여행"]["click_count"], 40)
        self.assertEqual(by_tag["여행"]["weighted_clicks"], 46)
        self.assertEqual(by_tag["여행"]["sources"], ["ai", "system"])
        self.assertEqual(by_tag["생일"]["sources"], ["date_auto"])
        self.assertEqual(by_tag["Food"]["sources"], ["ai", "face"])
        self.assertEqual(by_tag["가족"]["count"], 3)
        self.assertEqual(by_tag["가족"]["liked"], 2)
        self.assertEqual(by_tag["가족"]["sources"], ["ai", "user"])
        self.assertEqual(by_tag["Food"]["disliked"], 1)
        self.assertEqual(by_tag["Food"]["weighted_clicks"], 0)
        self.assertEqual(by_tag["Food"]["click_count"], 5)

    def test_compute_tag_weights_keeps_legacy_keys_and_adds_stats(self):
        with mock.patch.object(photos, "_show_sensitive", return_value=False):
            conn = pix.connect(self.db_path)
            try:
                data = photos._compute_tag_weights(conn)
            finally:
                conn.close()
        self.assertIn("global_ctr", data)
        self.assertIn("weights", data)
        self.assertIn("stats", data)
        self.assertAlmostEqual(data["weights"]["여행"], (46 + 20 * data["global_ctr"]) / 370, places=12)
        stats = {s["tag"]: s for s in data["stats"]}
        self.assertEqual(set(stats), {"가족", "여행", "Food", "Coffee", "생일", "희귀"})
        self.assertEqual(stats["가족"], {"tag": "가족", "count": 3, "clicks": 16, "raw_click": 15,
                                       "views": 140, "liked": 2, "disliked": 1, "sources": ["ai", "user"]})
        self.assertEqual(stats["여행"]["clicks"], 46)
        self.assertEqual(stats["여행"]["raw_click"], 40)
        self.assertEqual(stats["여행"]["sources"], ["ai", "system"])

    # ---- 필터 ----

    def test_min_views_filter(self):
        data = self.get("min_views=0").get_json()
        self.assertEqual(data["params"]["min_views"], 0)
        self.assertEqual(data["filtered_count"], 6)
        # Coffee(노출 0)는 전체 평균 그대로라 가족보다 위, 희귀(5)는 Food 보다 위
        self.assertEqual([it["tag"] for it in data["items"]], ["여행", "생일", "Coffee", "가족", "희귀", "Food"])
        by_tag = {it["tag"]: it for it in data["items"]}
        self.assertEqual(by_tag["Coffee"]["views"], 0)
        self.assertEqual(by_tag["Coffee"]["sources"], ["ai"])
        data = self.get("min_views=100").get_json()
        self.assertEqual([it["tag"] for it in data["items"]], ["여행", "생일", "가족"])
        self.assertEqual(data["filtered_count"], 3)
        data = self.get("min_views=200").get_json()
        self.assertEqual([it["tag"] for it in data["items"]], ["여행", "생일"])
        # 음수·숫자 아님 → 안전하게 보정
        self.assertEqual(self.get("min_views=-5").get_json()["params"]["min_views"], 0)
        self.assertEqual(self.get("min_views=abc").get_json()["params"]["min_views"], 20)

    def test_source_filter(self):
        self.assertEqual([it["tag"] for it in self.get("source=user&min_views=0").get_json()["items"]], ["가족"])
        self.assertEqual([it["tag"] for it in self.get("source=date_auto&min_views=0").get_json()["items"]], ["생일"])
        self.assertEqual([it["tag"] for it in self.get("source=system&min_views=0").get_json()["items"]], ["여행"])
        self.assertEqual([it["tag"] for it in self.get("source=face&min_views=0").get_json()["items"]], ["Food"])
        ai_tags = [it["tag"] for it in self.get("source=ai&min_views=0").get_json()["items"]]
        self.assertEqual(ai_tags, ["여행", "Coffee", "가족", "희귀", "Food"])
        self.assertNotIn("생일", ai_tags)
        # 잘못된 값은 all 로
        bogus = self.get("source=bogus").get_json()
        self.assertEqual(bogus["params"]["source"], "all")
        self.assertEqual(bogus["filtered_count"], 4)

    def test_q_filter_is_case_insensitive_partial(self):
        data = self.get("q=cof&min_views=0").get_json()
        self.assertEqual([it["tag"] for it in data["items"]], ["Coffee"])
        self.assertEqual(data["params"]["q"], "cof")
        data = self.get("q=COF&min_views=0").get_json()
        self.assertEqual([it["tag"] for it in data["items"]], ["Coffee"])
        # 기본 최소 노출 20 에서는 노출 0 인 Coffee 가 빠져 결과 없음
        self.assertEqual(self.get("q=cof").get_json()["items"], [])
        data = self.get("q=%EA%B0%80").get_json()       # '가'
        self.assertEqual([it["tag"] for it in data["items"]], ["가족"])
        self.assertEqual(data["filtered_count"], 1)
        # 검색 결과가 없어도 200 + 빈 목록
        data = self.get("q=zzzz-no-such-tag").get_json()
        self.assertEqual(data["items"], [])
        self.assertEqual(data["filtered_count"], 0)
        self.assertEqual(data["total_tags"], 6)

    # ---- 정렬·개수 ----

    def test_sort_options(self):
        by_views = self.get("sort=views&min_views=0").get_json()["items"]
        self.assertEqual([it["tag"] for it in by_views], ["여행", "생일", "가족", "Food", "희귀", "Coffee"])
        self.assertEqual([it["rank"] for it in by_views], [1, 2, 3, 4, 5, 6])
        by_count = self.get("sort=count&min_views=0").get_json()["items"]
        self.assertEqual(by_count[0]["tag"], "가족")     # 3장
        self.assertEqual(by_count[0]["count"], 3)
        by_name = self.get("sort=name&min_views=0").get_json()["items"]
        self.assertEqual([it["tag"] for it in by_name], ["Coffee", "Food", "가족", "생일", "여행", "희귀"])
        # 잘못된 sort 는 weight 로
        bogus = self.get("sort=unknown&min_views=0").get_json()["items"]
        self.assertEqual([it["tag"] for it in bogus], ["여행", "생일", "Coffee", "가족", "희귀", "Food"])

    def test_limit_default_max_and_rank(self):
        data = self.get("limit=2&min_views=0").get_json()
        self.assertEqual(data["params"]["limit"], 2)
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual([it["rank"] for it in data["items"]], [1, 2])
        self.assertEqual(data["filtered_count"], 6)       # limit 전 조건 맞는 전체 수
        self.assertEqual(self.get("limit=9999").get_json()["params"]["limit"], 200)
        self.assertEqual(self.get("limit=0").get_json()["params"]["limit"], 1)
        self.assertEqual(self.get("limit=xyz").get_json()["params"]["limit"], 50)

    # ---- 캐시와 새로고침 ----

    def test_refresh_bypasses_cache_and_recomputes(self):
        with mock.patch.object(photos, "_data_stamp", return_value="same-stamp"):
            first = self.get().get_json()
            self.assertAlmostEqual(first["global_ctr"], 46 / 395, places=12)

            # 내용 서명(_data_stamp)에 들어가지 않는 값만 바꿉니다: p4 노출 250 → 1250
            conn = sqlite3.connect(self.db_path)
            try:
                sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (self.p4,)).fetchone()[0]
                conn.execute("UPDATE photo_flags SET view_count = 1250 WHERE sha256 = ?", (sha,))
                conn.commit()
            finally:
                conn.close()
            # 60초 캐시 안이라 그냥 부르면 예전 값 그대로
            cached = self.get().get_json()
            self.assertEqual(cached["items"][0]["views"], first["items"][0]["views"])
            self.assertAlmostEqual(cached["global_ctr"], first["global_ctr"], places=12)
            # refresh=1 이면 캐시를 비우고 새로 계산
            refreshed = self.get("refresh=1").get_json()
            # 새 global_ctr: 46 / (100+40+1250+5) = 46 / 1395, 여행 views 1350
            expected_ctr = 46 / 1395
            self.assertAlmostEqual(refreshed["global_ctr"], expected_ctr, places=12)
            # 노출만 늘고 클릭은 그대로라 여행 점수가 내려가 1위가 가족으로 바뀝니다
            self.assertEqual(refreshed["items"][0]["tag"], "가족")
            travel = next(it for it in refreshed["items"] if it["tag"] == "여행")
            self.assertEqual(travel["views"], 1350)
            self.assertAlmostEqual(travel["weight"], (46 + 20 * expected_ctr) / 1370, places=12)
            # refresh 뒤에는 캐시도 새 값으로 바뀌어 있습니다
            after = self.get().get_json()
        self.assertAlmostEqual(after["global_ctr"], expected_ctr, places=12)

    # ---- 설정 화면 타일·카드 (관리자 전용) ----

    def _render_body(self, is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            html = render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_settings_tile_and_card_exist_only_for_admin(self):
        admin_body = self._render_body(True)
        self.assertIn('data-settings-target="settingsCardPhotoTagWeights"', admin_body)
        self.assertIn("openSettingsDetail('settingsCardPhotoTagWeights')", admin_body)
        self.assertIn('id="settingsCardPhotoTagWeights"', admin_body)
        self.assertIn("태그 점수 순위", admin_body)
        for element_id in ("photoTagWeightMinViews", "photoTagWeightLimit", "photoTagWeightSource",
                           "photoTagWeightQuery", "photoTagWeightRefreshBtn", "photoTagWeightStatus",
                           "photoTagWeightGlobalCtr", "photoTagWeightTableWrap"):
            self.assertIn(f'id="{element_id}"', admin_body, element_id)
        for option in ('value="0"', 'value="20" selected', 'value="100"', 'value="all" selected',
                       'value="ai"', 'value="user"', 'value="face"', 'value="system"', 'value="date_auto"'):
            self.assertIn(option, admin_body, option)
        self.assertIn("점수 = (클릭 + 3×좋아요 − 5×비추천 + 20×전체평균) ÷ (노출 + 20)", admin_body)
        for col in ("순위", "태그", "점수", "장수", "노출", "클릭", "👍", "👎"):
            self.assertIn(col, TEMPLATE)

        non_body = self._render_body(False)
        for needle in ("settingsCardPhotoTagWeights", "태그 점수 순위", "photoTagWeight",
                       "/api/photos/tag-weights", "photoTagWeightMinViews"):
            self.assertNotIn(needle, non_body, needle)

    def test_card_is_lazy_loaded_and_uses_openphototag(self):
        # 카드가 열릴 때만 loadPhotoTagWeights 를 부르고, 탭 진입 switchTab 에서는 부르지 않습니다
        open_idx = TEMPLATE.index("function openSettingsDetail")
        open_fn = TEMPLATE[open_idx:TEMPLATE.index("function scrollToPhotoManageGroup", open_idx)]
        self.assertIn("if (cardId === 'settingsCardPhotoTagWeights') loadPhotoTagWeights();", open_fn)
        switch_idx = TEMPLATE.index("function switchTab(")
        switch_fn = TEMPLATE[switch_idx:TEMPLATE.index("function csrfToken", switch_idx)]
        self.assertNotIn("loadPhotoTagWeights", switch_fn)
        # 태그를 누르면 기존 openPhotoTag 로 이동, 모든 문자열은 escapeHtml
        js_idx = TEMPLATE.index("async function loadPhotoTagWeights")
        js = TEMPLATE[TEMPLATE.index("function renderPhotoTagWeights"):js_idx]
        self.assertIn("openPhotoTagWeightTag", js)
        self.assertIn("escapeHtml(", js)
        fn_idx = TEMPLATE.index("function openPhotoTagWeightTag")
        self.assertIn("openPhotoTag(", TEMPLATE[fn_idx:TEMPLATE.index("function renderPhotoTagWeights", fn_idx)])
        self.assertIn("fetch('/api/photos/tag-weights?'", TEMPLATE[js_idx:TEMPLATE.index("async function changeHiddenRuleAction", js_idx)])


if __name__ == "__main__":
    unittest.main()
