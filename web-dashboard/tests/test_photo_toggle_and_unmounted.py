#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""민감·숨김 상태별 단일 토글 & 매체 연결 해제(media_unmounted) Disconnected 회귀 테스트

- 사진 상세보기(뷰어): 민감·숨김 버튼이 상태에 따라 하나씩만 보입니다
  (sensitive=true → '민감 해제', false → '민감' / hidden=true → '숨김 해제', false → '숨김').
  is-on 클래스 · aria-pressed · data-tip 이 상태에 맞게 바뀌고, toggle 후 sync 도 즉시 반영됩니다.
- 날짜 페이지의 숨김 안내줄도 숨김 사진이 있으면 '전체 숨김 해제' 하나만, 없으면 '그날 전체 숨김' 하나만 보입니다.
- 매체 연결 해제(SSD 등 unmount · root_path 없음) 상태에서 DB 에는 missing=0 인 살아 있는 행만 있어도
  목록 요약은 disconnected=True · disconnect_reason='media_unmounted' · connected_live_count=0 으로 내려옵니다.
- 사진 상세(/api/photos/<id>)는 매체 연결을 새로 확인하고 연결된 매체의 실제 파일 존재(is_file)까지 봅니다
  (file_not_found). media_unmounted 인 사진에는 DB 삭제 버튼을 내지 않으며,
  POST /api/photos/missing/purge 로는 살아 있는 파일 행(missing=0)이 절대 지워지지 않습니다.
- photo_index.migrate() 는 예전 photo_faces 테이블에 ignored·source·updated_at 컬럼을 보탭니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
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
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoToggleTemplateTest(unittest.TestCase):
    """민감·숨김 상태별 단일 토글 — 템플릿 배선과 실제 JS 렌더링."""

    def test_viewer_has_one_toggle_button_per_state(self):
        body = _fn("openPhotoViewer")
        admin_vote = body[body.index("const adminVoteBtns"):body.index("const adminBtns")]
        # 민감 버튼 하나, 숨김 버튼 하나 — 각각 상태에 따라 아이콘·이름표가 바뀝니다
        self.assertEqual(admin_vote.count("photo-sensitive-toggle"), 1)
        self.assertEqual(admin_vote.count("photo-hidden-toggle"), 1)
        self.assertIn("<button type=\"button\" class=\"photo-sensitive-toggle${d.sensitive ? ' is-on' : ''}\"", admin_vote)
        self.assertIn("<button type=\"button\" class=\"photo-hidden-toggle${d.hidden ? ' is-on' : ''}\"", admin_vote)
        for needle in ("${d.sensitive ? '민감 해제' : '민감'}", "${d.hidden ? '숨김 해제' : '숨김'}",
                       "aria-pressed=\"${d.sensitive ? 'true' : 'false'}\"",
                       "aria-pressed=\"${d.hidden ? 'true' : 'false'}\"",
                       "onclick=\"toggleSensitive(${d.id})\"", "onclick=\"toggleHidden(${d.id})\""):
            self.assertIn(needle, admin_vote, needle)
        self.assertIn("photoState.admin", admin_vote)
        # 켜짐 상태 스타일
        self.assertIn(".photo-sensitive-toggle.is-on", TEMPLATE)
        self.assertIn(".photo-hidden-toggle.is-on", TEMPLATE)

    def test_bulk_bar_and_multi_menu_keep_both_actions(self):
        # 일괄 선택 바는 섞인 선택을 다룰 수 있으므로 지정·해제 버튼을 모두 그대로 둡니다
        bulk = TEMPLATE[TEMPLATE.index('id="photoSelBar"'):TEMPLATE.index('id="photoViewer"')]
        for needle in ("markSelectedPhotos(true)", "markSelectedPhotos(false)",
                       "markSelectedHidden(true)", "markSelectedHidden(false)"):
            self.assertIn(needle, bulk, needle)
        # 한 장 오른쪽 클릭 메뉴는 상태에 맞는 것 하나만 (조건은 기존 !one || …)
        self.assertIn("if (!one || !sensitive) items.push({ icon: '🔒', text: '민감', run: () => markSelectedPhotos(true) });", TEMPLATE)
        self.assertIn("if (!one || sensitive) items.push({ icon: '🔓', text: '민감 해제', run: () => markSelectedPhotos(false) });", TEMPLATE)
        self.assertIn("if (!one || !hiddenPhoto) items.push({ icon: '🙈', text: '숨김', run: () => markSelectedHidden(true) });", TEMPLATE)
        self.assertIn("if (!one || hiddenPhoto) items.push({ icon: '👁', text: '숨김 해제', run: () => markSelectedHidden(false) });", TEMPLATE)

    def test_sync_functions_update_class_and_label(self):
        for needle in ("v.classList.toggle('is-on', !!on);",
                       "v.setAttribute('aria-label', on ? '민감 해제' : '민감');",
                       "v.setAttribute('aria-pressed', String(!!on));",
                       "v.setAttribute('data-tip', on ? '민감 해제' : '민감');",
                       "v.setAttribute('aria-label', on ? '숨김 해제' : '숨김');",
                       "v.setAttribute('data-tip', on ? '숨김 해제' : '숨김');",
                       "btn.title = on ? '민감 해제' : '민감';",
                       "btn.title = on ? '숨김 해제' : '숨김';"):
            self.assertIn(needle, TEMPLATE, needle)

    def test_day_hidden_bar_single_toggle(self):
        body = _fn("renderDayHiddenControls")
        self.assertIn("if (admin && hidden > 0)", body)
        self.assertIn("else if (visible > 0)", body)
        self.assertIn("🙈 그날 전체 숨김", body)
        self.assertIn("👁 전체 숨김 해제", body)
        self.assertIn("숨김 보기", body)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_viewer_toggle_html_only_shows_matching_state(self):
        ctx = quickjs.Context()
        body = _fn("openPhotoViewer")
        snippet = body[body.index("const adminVoteBtns = photoState.admin"):body.index("const adminBtns = iconBtn")]
        snippet = snippet.replace("const adminVoteBtns = ", "return ", 1)
        ctx.eval("var photoState = { admin: true };")
        ctx.eval("var renderVote = function (d) { " + snippet + " };")

        def render_toggle(admin, sensitive, hidden):
            ctx.eval(f"photoState.admin = {str(admin).lower()};")
            literal = f"{{id: 7, sensitive: {str(sensitive).lower()}, hidden: {str(hidden).lower()}}}"
            return ctx.eval(f"renderVote({literal})")

        html = render_toggle(True, True, False)
        self.assertEqual(html.count("<button"), 2)
        sens = html[:html.index("</button>") + 9]
        hid = html[html.index("</button>") + 9:]
        self.assertIn("photo-sensitive-toggle is-on", sens)
        self.assertIn('aria-label="민감 해제"', sens)
        self.assertIn('aria-pressed="true"', sens)
        self.assertIn("🔓", sens)
        self.assertNotIn("🔒", sens)
        self.assertIn("photo-hidden-toggle", hid)
        self.assertNotIn("is-on", hid)
        self.assertIn('aria-label="숨김"', hid)
        self.assertIn("🙈", hid)
        self.assertNotIn("숨김 해제", hid)

        html = render_toggle(True, False, True)
        sens = html[:html.index("</button>") + 9]
        hid = html[html.index("</button>") + 9:]
        self.assertNotIn("is-on", sens)
        self.assertIn('aria-label="민감"', sens)
        self.assertIn("🔒", sens)
        self.assertNotIn("민감 해제", sens)
        self.assertIn("photo-hidden-toggle is-on", hid)
        self.assertIn('aria-label="숨김 해제"', hid)
        self.assertIn("👁", hid)

        html = render_toggle(True, True, True)
        self.assertEqual(html.count("is-on"), 2)
        self.assertIn("🔓", html)
        self.assertIn("👁", html)
        self.assertEqual(render_toggle(False, True, True), "")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_sync_viewer_toggle_updates_dom(self):
        ctx = quickjs.Context()
        ctx.eval(_fn("syncViewerSensitive") + "\n" + _fn("syncViewerHidden"))
        ctx.eval("""
          var els = {};
          var makeEl = function () {
            var el = { textContent: '', attrs: {}, classes: {}, style: {} };
            el.classList = { toggle: function (c, on) { el.classes[c] = !!on; } };
            el.setAttribute = function (k, v) { el.attrs[k] = String(v); };
            return el;
          };
          els.sens = makeEl(); els.hid = makeEl();
          var document = {
            querySelector: function (sel) {
              if (sel.indexOf('photo-sensitive-toggle') >= 0) return els.sens;
              if (sel.indexOf('photo-hidden-toggle') >= 0) return els.hid;
              return null;
            },
            getElementById: function () { return null; },
            querySelectorAll: function () { return []; },
          };
        """)
        ctx.eval("syncViewerSensitive(true); syncViewerHidden(false);")
        self.assertEqual(ctx.eval("els.sens.textContent"), "🔓")
        self.assertTrue(ctx.eval("els.sens.classes['is-on']"))
        self.assertEqual(ctx.eval("els.sens.attrs['aria-label']"), "민감 해제")
        self.assertEqual(ctx.eval("els.sens.attrs['aria-pressed']"), "true")
        self.assertEqual(ctx.eval("els.hid.textContent"), "🙈")
        self.assertFalse(ctx.eval("els.hid.classes['is-on']"))
        self.assertEqual(ctx.eval("els.hid.attrs['data-tip']"), "숨김")
        ctx.eval("syncViewerSensitive(false); syncViewerHidden(true);")
        self.assertEqual(ctx.eval("els.sens.textContent"), "🔒")
        self.assertFalse(ctx.eval("els.sens.classes['is-on']"))
        self.assertEqual(ctx.eval("els.sens.attrs['aria-label']"), "민감")
        self.assertEqual(ctx.eval("els.hid.textContent"), "👁")
        self.assertTrue(ctx.eval("els.hid.classes['is-on']"))
        self.assertEqual(ctx.eval("els.hid.attrs['aria-label']"), "숨김 해제")
        self.assertEqual(ctx.eval("els.hid.attrs['aria-pressed']"), "true")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_day_hidden_bar_shows_single_toggle(self):
        ctx = quickjs.Context()
        ctx.eval(_fn("renderDayHiddenControls"))
        ctx.eval("""
          var bar = { innerHTML: '', style: {} };
          var document = { getElementById: function (id) { return id === 'dayHiddenBar' ? bar : null; } };
          var photoState = { admin: true };
          var dayState = { date: '2026-12-18', showHidden: false };
        """)
        ctx.eval("dayState.dayHidden = { visible_count: 3, hidden_count: 2 }; renderDayHiddenControls();")
        with_hidden = ctx.eval("bar.innerHTML")
        self.assertIn("👁 전체 숨김 해제", with_hidden)
        self.assertNotIn("🙈 그날 전체 숨김", with_hidden)
        self.assertIn("숨김 보기", with_hidden)
        ctx.eval("dayState.dayHidden = { visible_count: 3, hidden_count: 0 }; renderDayHiddenControls();")
        no_hidden = ctx.eval("bar.innerHTML")
        self.assertIn("🙈 그날 전체 숨김", no_hidden)
        self.assertNotIn("전체 숨김 해제", no_hidden)


class MediaUnmountedApiTest(unittest.TestCase):
    """매체 연결 해제(media_unmounted) · 상세 파일 존재 확인 · DB 정리 안전성."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.ssd_dir = Path(self.tmp.name) / "ssd"
        self.hdd_dir = Path(self.tmp.name) / "hdd"
        self.ssd_dir.mkdir()
        self.hdd_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u1', 'ext4', 'SSD')")
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (2, 'HDD', 'u2', 'ext4', 'HDD')")
        conn.commit()
        conn.close()
        self.media = [
            {"name": "SSD", "path": str(self.ssd_dir), "allow_root_filesystem": True},
            {"name": "HDD", "path": str(self.hdd_dir), "allow_root_filesystem": True},
        ]
        photos.forget_mounts()
        self.addCleanup(photos.forget_mounts)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self._n = 0

    def _fresh_db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": self.media, "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, files, on_disk=()):
        """files: [(media_id, rel_path, missing)] · on_disk: 실제 파일을 만들 (media_id, rel_path) 목록."""
        self._n += 1
        sha = hashlib.sha256(f"unmounted-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 1234, 'JPEG', 'image', '2026-12-18T09:00:00', ?)",
                (sha, pix.now_iso())).lastrowid
            file_ids = []
            for media_id, rel, missing in files:
                fid = conn.execute(
                    "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, media_id, rel, rel.rsplit("/", 1)[-1], missing,
                     "2026-12-19T10:00:00" if missing else "2026-12-20T09:00:00")).lastrowid
                file_ids.append(fid)
            conn.commit()
            root = {1: self.ssd_dir, 2: self.hdd_dir}
            for media_id, rel in on_disk:
                p = root[media_id] / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8\xff\xd9")
            return {"id": pid, "sha256": sha, "file_ids": file_ids}
        finally:
            conn.close()

    def unmount_ssd(self):
        self.media[0]["path"] = str(Path(self.tmp.name) / "ssd_unmounted")
        photos.forget_mounts()

    def test_media_unmounted_list_detail_filter_and_purge_safety(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 0)], on_disk=[(1, "2024/a/IMG_1.JPG")])
        self.make_admin(True)

        # 연결돼 있을 때는 정상
        item = self.call("get", "/api/photos?per_page=60").get_json()["items"][0]
        self.assertFalse(item["disconnected"])
        self.assertIsNone(item["disconnect_reason"])
        self.assertTrue(item["has_live_file"])
        self.assertEqual(item["connected_live_count"], 1)
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertFalse(d["disconnected"])
        self.assertTrue(d["has_live_file"])
        self.assertTrue(d["files"][0]["media_connected"])
        self.assertTrue(d["files"][0]["exists"])

        # SSD 연결 해제 — DB 에는 missing=0 인 살아 있는 행만 있어도 목록·상세가 disconnected 로 내려옵니다
        self.unmount_ssd()
        data = self.call("get", "/api/photos?per_page=60").get_json()
        item = data["items"][0]
        self.assertEqual(item["id"], a["id"])
        self.assertTrue(item["disconnected"])
        self.assertEqual(item["disconnect_reason"], "media_unmounted")
        self.assertEqual(item["connected_live_count"], 0)
        self.assertFalse(item["has_live_file"])
        self.assertEqual(item["file_count"], 1)       # DB 의 살아 있는 행 수는 그대로
        self.assertEqual(item["unmounted_media"], ["SSD"])
        self.assertEqual(item["missing_file_count"], 0)

        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertTrue(d["disconnected"])
        self.assertEqual(d["disconnect_reason"], "media_unmounted")
        self.assertFalse(d["has_live_file"])
        self.assertEqual(d["connected_live_count"], 0)
        self.assertEqual(d["unmounted_media"], ["SSD"])
        self.assertFalse(d["files"][0]["media_connected"])
        self.assertFalse(d["files"][0]["exists"])

        # 🔌 로컬에 없는 파일(Disconnected) 필터(has=missing · has=disconnected)에도 잡힙니다
        for has in ("missing", "disconnected"):
            ids = {it["id"] for it in self.call("get", f"/api/photos?has={has}&per_page=60").get_json()["items"]}
            self.assertIn(a["id"], ids, has)
        # 하루씩 보기의 disconnected 필터도 잡습니다
        days = self.call("get", "/api/photos/days?has=disconnected").get_json()
        self.assertEqual(days["days"][0]["count"], 1)

        # DB 정리 요청에 살아 있는 파일 id 가 와도 지워지지 않습니다 (missing=1 행만 삭제)
        res = self.call("post", "/api/photos/missing/purge", json={"file_ids": [a["file_ids"][0]]}).get_json()
        self.assertEqual((res["deleted_files"], res["deleted_photos"]), (0, 0))
        # 검증된 absent purge 도 매체 연결 해제 상태에서는 409 media_unmounted 로 명시적으로 거부하고 지우지 않습니다
        resp = self.call("post", "/api/photos/absent/purge", json={"file_ids": [a["file_ids"][0]]})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual((resp.get_json() or {}).get("code"), "media_unmounted")
        self.assertEqual(self.call("get", f"/api/photos/{a['id']}").status_code, 200)
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_files WHERE photo_id = ?", (a["id"],)).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT missing FROM photo_files WHERE photo_id = ?", (a["id"],)).fetchone()[0], 0)
        finally:
            conn.close()

        # 매체를 다시 연결하면 원래대로 돌아옵니다
        self.media[0]["path"] = str(self.ssd_dir)
        photos.forget_mounts()
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertFalse(d["disconnected"])
        self.assertIsNone(d["disconnect_reason"])
        self.assertTrue(d["has_live_file"])

    def test_connected_copy_on_another_media_keeps_photo_live(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 0), (2, "backup/IMG_1.JPG", 0)],
                           on_disk=[(1, "2024/a/IMG_1.JPG"), (2, "backup/IMG_1.JPG")])
        self.make_admin(True)
        self.unmount_ssd()
        item = self.call("get", "/api/photos?per_page=60").get_json()["items"][0]
        self.assertFalse(item["disconnected"])
        self.assertTrue(item["has_live_file"])
        self.assertEqual(item["connected_live_count"], 1)
        self.assertEqual(item["unmounted_media"], ["SSD"])
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertFalse(d["disconnected"])
        self.assertTrue(d["has_live_file"])
        flags = {f["media"]: (f["media_connected"], f["exists"]) for f in d["files"]}
        self.assertEqual(flags["SSD"], (False, False))
        self.assertEqual(flags["HDD"], (True, True))
        # 둘 다 끊기면 disconnected
        self.media[1]["path"] = str(Path(self.tmp.name) / "hdd_unmounted")
        photos.forget_mounts()
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertTrue(d["disconnected"])
        self.assertEqual(d["disconnect_reason"], "media_unmounted")
        self.assertEqual(d["unmounted_media"], ["HDD", "SSD"])

    def test_detail_checks_actual_file_existence_on_connected_media(self):
        # 매체는 연결돼 있지만 DB 에서 missing=0 인 파일이 디스크에 실제로 없는 경우
        a = self.add_photo([(1, "2024/a/GONE.JPG", 0)])   # on_disk 없음 → 파일 없음
        self.make_admin(True)
        # 목록은 매체 단위로만 확인하므로(사진마다 os.path.exists 안 함) DB 기준으로 살아 있어 보입니다
        item = self.call("get", "/api/photos?per_page=60").get_json()["items"][0]
        self.assertFalse(item["disconnected"])
        self.assertTrue(item["has_live_file"])
        # 상세는 실제 is_file 까지 확인해 파일 없음을 알려 줍니다
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertTrue(d["disconnected"])
        self.assertEqual(d["disconnect_reason"], "file_not_found")
        self.assertFalse(d["has_live_file"])
        self.assertEqual(d["connected_live_count"], 0)
        self.assertTrue(d["files"][0]["media_connected"])
        self.assertFalse(d["files"][0]["exists"])

    def test_media_unmounted_with_missing_row_reports_media_unmounted(self):
        a = self.add_photo([(1, "2024/a/IMG_1.JPG", 0), (2, "backup/IMG_1.JPG", 1)],
                           on_disk=[(1, "2024/a/IMG_1.JPG")])
        self.make_admin(True)
        self.unmount_ssd()
        item = self.call("get", "/api/photos?per_page=60").get_json()["items"][0]
        self.assertTrue(item["disconnected"])
        self.assertEqual(item["disconnect_reason"], "media_unmounted")
        self.assertEqual(item["missing_file_count"], 1)
        self.assertEqual(item["missing_file_ids"], [a["file_ids"][1]])
        d = self.call("get", f"/api/photos/{a['id']}").get_json()
        self.assertEqual(d["disconnect_reason"], "media_unmounted")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_notice_and_card_for_media_unmounted(self):
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s).replace(/[&<>\"']/g, "
                 "function (c) { return ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'})[c]; }); };")
        ctx.eval("var photoState = { admin: true, selected: new Set() };")
        ctx.eval(_fn("photoMissingNoticeHtml"))
        notice = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'media_unmounted', "
                          "has_live_file: false, unmounted_media: ['SSD'], files: ["
                          "{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/IMG_1.JPG', media_connected: false, exists: false}]})")
        self.assertIn("🔌 Disconnected", notice)
        self.assertIn("SSD 매체가 연결되어 있지 않습니다 (다시 연결해 주세요)", notice)
        self.assertIn("🔄 다시 확인", notice)
        self.assertNotIn("DB에서 삭제", notice)
        # 매체가 끊긴 김에 missing=1 행이 같이 있어도 DB 삭제 버튼은 내지 않습니다 (데이터 사고 방지)
        mixed = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'media_unmounted', "
                         "has_live_file: false, unmounted_media: ['SSD'], files: ["
                         "{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/IMG_1.JPG', media_connected: false}, "
                         "{id: 10, missing: 1, media: 'HDD', rel_path: 'backup/IMG_1.JPG'}]})")
        self.assertIn("매체가 연결되어 있지 않습니다", mixed)
        self.assertNotIn("DB에서 삭제", mixed)
        # 파일이 실제로 없는 경우(file_not_found): 매체는 연결돼 있고 파일만 없는 상태라
        # 관리자에게는 서버 재검증(verify-absent) DB 삭제 버튼을 내고, 비관리자에게는 내지 않습니다
        not_found = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'file_not_found', "
                             "has_live_file: false, files: [{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/GONE.JPG', "
                             "media_connected: true, exists: false}]})")
        self.assertIn("원본 파일을 찾을 수 없습니다", not_found)
        self.assertIn("DB에서 삭제", not_found)
        self.assertIn('data-file-ids="9"', not_found)
        self.assertIn('data-verify-absent="1"', not_found)
        ctx.eval("photoState.admin = false;")
        not_found_user = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'file_not_found', "
                                  "has_live_file: false, files: [{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/GONE.JPG', "
                                  "media_connected: true, exists: false}]})")
        self.assertIn("원본 파일을 찾을 수 없습니다", not_found_user)
        self.assertNotIn("DB에서 삭제", not_found_user)
        # 매체가 연결 해제된 행(media_connected=false)은 file_not_found 여도 버튼을 내지 않습니다
        ctx.eval("photoState.admin = true;")
        not_connected = ctx.eval("photoMissingNoticeHtml({id: 12, disconnected: true, disconnect_reason: 'file_not_found', "
                                 "has_live_file: false, files: [{id: 9, missing: 0, media: 'SSD', rel_path: '2024/a/GONE.JPG', "
                                 "media_connected: false, exists: false}]})")
        self.assertIn("원본 파일을 찾을 수 없습니다", not_connected)
        self.assertNotIn("DB에서 삭제", not_connected)

        # 카드: 매체 연결 끊김 안내는 배지 + 안내 제목, DB 삭제 버튼 없음
        ctx.eval("var photoState = { admin: true, selected: new Set() };")
        ctx.eval("var formatTakenAt = function (s) { return s || ''; };")
        ctx.eval("var formatDuration = function () { return '0:00'; };")
        ctx.eval("var photoImgUrl = function () { return ''; };")
        ctx.eval("var photoIsAnimatedGif = function () { return false; };")
        ctx.eval("var photoGifPreviewAttrs = function () { return ''; };")
        ctx.eval("var photoGifBadgeHtml = function () { return ''; };")
        ctx.eval(_fn("photoCell"))
        card = ctx.eval("photoCell({id: 9, disconnected: true, disconnect_reason: 'media_unmounted', has_live_file: false, "
                        "missing_file_count: 0, missing_file_ids: [], file_count: 1, taken_at: '2026-12-18T09:00:00', "
                        "rotation: 0, label: null})")
        self.assertIn("photo-cell disconnected", card)
        self.assertIn("🔌 Disconnected", card)
        self.assertIn("매체가 연결되어 있지 않습니다 (다시 연결해 주세요)", card)
        self.assertNotIn("photo-dbpurge-btn", card)
        card2 = ctx.eval("photoCell({id: 10, disconnected: true, disconnect_reason: 'media_unmounted', has_live_file: false, "
                         "missing_file_count: 1, missing_file_ids: [55], file_count: 1, taken_at: '2026-12-18T09:00:00', "
                         "rotation: 0, label: null})")
        self.assertNotIn("photo-dbpurge-btn", card2)


class MigratePhotoFacesColumnsTest(unittest.TestCase):
    """예전 photo_faces 테이블에 ignored·source·updated_at 이 없어도 migrate() 가 보탭니다."""

    def test_migrate_adds_missing_photo_faces_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "photo_index.db"
            conn = pix.connect(db_path)
            conn.execute("DROP TABLE photo_faces")
            conn.execute(
                "CREATE TABLE photo_faces (id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, "
                "bbox_x REAL NOT NULL, bbox_y REAL NOT NULL, bbox_w REAL NOT NULL, bbox_h REAL NOT NULL, "
                "score REAL DEFAULT 0, embedding BLOB, person_id INTEGER, cluster_id INTEGER, "
                "created_at TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, created_at) "
                "VALUES ('abc', 0.1, 0.1, 0.2, 0.2, 0.9, '2026-12-01T00:00:00')")
            conn.commit()
            conn.close()
            conn = pix.connect(db_path)   # SCHEMA + migrate()
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")}
                for col in ("ignored", "source", "updated_at"):
                    self.assertIn(col, cols, col)
                row = conn.execute("SELECT ignored, source, updated_at, created_at FROM photo_faces").fetchone()
                self.assertEqual(row["ignored"], 0)
                self.assertEqual(row["source"], "auto")
                self.assertEqual(row["updated_at"], "2026-12-01T00:00:00")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
