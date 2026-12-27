#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📄 스크린샷·문서 감지 정리 (GET /api/photos/cleanup/docs) 회귀 테스트

- AI 분류(photo_tags source='ai' · tag '스크린샷'/'문서')와 파일 이름·폴더 이름(screenshot · 스크린샷 ·
  화면캡처 · 문서 · 계약서 · 영수증 …)으로 감지한 사진을 모아 줍니다.
- 사진마다 감지 근거(docs_evidence: 'AI: 스크린샷' · 'AI: 문서' · '파일명: Screenshot' · '폴더: 계약서')를
  한 줄 배지로 돌려줘 오탐을 걸러낼 수 있게 합니다.
- filter(all|screenshot|document) · sort(taken_desc|taken_asc|size_desc) · 페이지네이션 · 건수(counts).
- 숨김·민감 사진은 기존 가시성 규칙(show_hidden=1 · show_sensitive=1)을 그대로 따릅니다.
- 메모·제목·좋아요·사용자 태그·수동 인물 이름이 붙은 사진은 docs_safety·docs_protected 로 표시합니다.
- 정리(이동)는 기존 /api/photos/bulk/delete(정리함 .photo_trash · reason='manual')를 재사용합니다.
- 관리자 전용(비관리자 403 admin_required)이고, 템플릿에 📄 스크린샷·문서 정리 탭·뷰가 관리자 블록 안에 있습니다.

실행: cd web-dashboard/tests && python3 -m unittest test_cleanup_docs -v
"""

import os
import time
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

import test_photo_burst_gif as base  # noqa: E402
import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photos  # noqa: E402


def between(start, end):
    i = TEMPLATE.index(start)
    j = TEMPLATE.index(end, i)
    return TEMPLATE[i:j]


class DocsCleanupApiTest(base.BurstTestCase):
    def setUp(self):
        super().setUp()
        photos._invalidate_caches()
        self.admin()

    # ---- 도우미 ----
    def get(self, query=""):
        return self.call("get", "/api/photos/cleanup/docs" + query)

    def sha(self, pid):
        return self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]

    def tag_ai(self, pid, tag):
        self.conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                          (self.sha(pid), tag))
        self.conn.commit()
        photos._invalidate_caches()

    def rename(self, pid, rel):
        self.conn.execute("UPDATE photo_files SET rel_path = ?, file_name = ? WHERE photo_id = ?",
                          (rel, rel.rsplit("/", 1)[-1], pid))
        self.conn.commit()
        photos._invalidate_caches()

    def flag(self, pid, **cols):
        sha = self.sha(pid)
        existing = self.conn.execute("SELECT 1 FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        if not existing:
            self.conn.execute("INSERT INTO photo_flags (sha256) VALUES (?)", (sha,))
        for k, v in cols.items():
            self.conn.execute(f"UPDATE photo_flags SET {k} = ? WHERE sha256 = ?", (v, sha))
        self.conn.commit()
        photos._invalidate_caches()

    def item(self, data, pid):
        return next((it for it in data["items"] if it["id"] == pid), None)

    # ---- 인증 ----
    def test_admin_only(self):
        a = self.add("2026-12-01T10:00:00")
        self.tag_ai(a, "스크린샷")
        viewer = login_viewer(dashboard_app.app.test_client())
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            r = viewer.get("/api/photos/cleanup/docs", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.get_json()["code"], "admin_required")
        self.assertEqual(self.get().status_code, 200)

    def test_invalid_filter_and_sort_rejected(self):
        self.assertEqual(self.get("?filter=video").status_code, 400)
        self.assertEqual(self.get("?sort=random").status_code, 400)

    # ---- 감지 근거 ----
    def test_ai_and_filename_detection_with_evidence(self):
        ai_ss = self.add("2026-12-01T10:00:00")
        self.tag_ai(ai_ss, "스크린샷")
        ai_doc = self.add("2026-12-02T10:00:00")
        self.tag_ai(ai_doc, "문서")
        fn_ss = self.add("2026-12-03T10:00:00")
        self.rename(fn_ss, "Pictures/2026/Screenshot_20261203.png")
        fn_doc = self.add("2026-12-04T10:00:00")
        self.rename(fn_doc, "Pictures/2026/연봉계약서/20261204.jpg")
        folder_ss = self.add("2026-12-05T10:00:00")
        self.rename(folder_ss, "Pictures/스크린샷/20261205.png")
        plain = self.add("2026-12-06T10:00:00")

        data = self.get("?per_page=50").get_json()
        self.assertEqual(data["counts"], {"all": 5, "screenshot": 3, "document": 2, "both": 0})
        self.assertEqual(data["total"], 5)
        self.assertIsNone(self.item(data, plain))

        ev = lambda pid: [e["label"] for e in self.item(data, pid)["docs_evidence"]]
        self.assertEqual(ev(ai_ss), ["AI: 스크린샷"])
        self.assertEqual(ev(ai_doc), ["AI: 문서"])
        self.assertEqual(ev(fn_ss), ["파일명: Screenshot"])
        self.assertEqual(ev(fn_doc), ["폴더: 계약서"])
        self.assertEqual(ev(folder_ss), ["폴더: 스크린샷"])
        self.assertEqual(self.item(data, fn_doc)["docs_types"], ["document"])
        self.assertEqual(self.item(data, fn_ss)["docs_types"], ["screenshot"])

    def test_photo_matching_both_categories_has_two_evidence_badges(self):
        both = self.add("2026-12-01T10:00:00")
        self.tag_ai(both, "문서")
        self.rename(both, "Pictures/2026/Screenshot_문서.png")
        data = self.get().get_json()
        self.assertEqual((data["counts"]["screenshot"], data["counts"]["document"], data["counts"]["both"]), (1, 1, 1))
        self.assertEqual(data["counts"]["all"], 1)
        it = self.item(data, both)
        self.assertEqual(it["docs_types"], ["document", "screenshot"])
        self.assertEqual({e["category"] for e in it["docs_evidence"]}, {"document", "screenshot"})
        self.assertIn("AI: 문서", [e["label"] for e in it["docs_evidence"]])

    # ---- 필터·정렬·페이지 ----
    def test_filter_sort_and_pagination(self):
        a = self.add("2026-12-01T10:00:00", size=(100, 100), fmt="PNG", ext=".png")
        b = self.add("2026-12-03T10:00:00", size=(300, 300), fmt="PNG", ext=".png")
        c = self.add("2026-12-02T10:00:00", size=(200, 200), fmt="PNG", ext=".png")
        self.tag_ai(a, "스크린샷")
        self.tag_ai(b, "문서")
        self.tag_ai(c, "스크린샷")
        for pid, size in ((a, 1000), (b, 3000), (c, 2000)):   # 용량 정렬 검증용
            self.conn.execute("UPDATE photos SET size_bytes = ? WHERE id = ?", (size, pid))
        self.conn.commit()
        photos._invalidate_caches()
        desc = self.get("?sort=taken_desc").get_json()
        self.assertEqual([it["id"] for it in desc["items"]], [b, c, a])
        asc = self.get("?sort=taken_asc").get_json()
        self.assertEqual([it["id"] for it in asc["items"]], [a, c, b])
        big = self.get("?sort=size_desc").get_json()
        self.assertEqual([it["id"] for it in big["items"]], [b, c, a])
        ss = self.get("?filter=screenshot").get_json()
        self.assertEqual((ss["total"], [it["id"] for it in ss["items"]]), (2, [c, a]))
        doc = self.get("?filter=document").get_json()
        self.assertEqual((doc["total"], [it["id"] for it in doc["items"]]), (1, [b]))
        p1 = self.get("?per_page=2&page=1&sort=taken_desc").get_json()
        p2 = self.get("?per_page=2&page=2&sort=taken_desc").get_json()
        self.assertEqual((p1["total"], p1["has_more"], len(p1["items"])), (3, True, 2))
        self.assertEqual((p2["has_more"], [it["id"] for it in p2["items"]]), (False, [a]))
        self.assertEqual(p1["bytes"]["all"], 1000 + 3000 + 2000)

    # ---- 가시성 ----
    def test_hidden_and_sensitive_follow_existing_visibility(self):
        hid = self.add("2026-12-01T10:00:00")
        self.tag_ai(hid, "스크린샷")
        sens = self.add("2026-12-02T10:00:00")
        self.tag_ai(sens, "문서")
        self.flag(hid, hidden=1)
        self.flag(sens, sensitive=1)
        default = self.get().get_json()
        self.assertEqual(default["total"], 0)   # 숨김·민감은 기본 목록에 나오지 않습니다
        shown = self.get("?show_hidden=1&show_sensitive=1").get_json()
        self.assertEqual(shown["total"], 2)
        self.assertEqual(sorted(it["id"] for it in shown["items"]), sorted([hid, sens]))
        only_hidden = self.get("?show_hidden=1").get_json()
        self.assertEqual([it["id"] for it in only_hidden["items"]], [hid])

    # ---- 안전장치 ----
    def test_safety_flags_for_note_like_tag_and_named_face(self):
        noted = self.add("2026-12-01T10:00:00")
        self.tag_ai(noted, "스크린샷")
        self.flag(noted, note="꼭 남길 스크린샷")
        liked = self.add("2026-12-02T10:00:00")
        self.tag_ai(liked, "스크린샷")
        self.flag(liked, liked=1)
        tagged = self.add("2026-12-03T10:00:00")
        self.tag_ai(tagged, "문서")
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '중요', 'user')", (self.sha(tagged),))
        named = self.add("2026-12-04T10:00:00")
        self.tag_ai(named, "스크린샷")
        now = base.pix.now_iso()
        person_id = self.conn.execute("INSERT INTO people (name, created_at, updated_at) VALUES ('선우', ?, ?)",
                                      (now, now)).lastrowid
        self.conn.execute("""INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, person_id, ignored, created_at, updated_at)
                             VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.99, ?, 0, ?, ?)""",
                          (self.sha(named), person_id, now, now))
        plain = self.add("2026-12-05T10:00:00")
        self.tag_ai(plain, "문서")
        self.conn.commit()
        photos._invalidate_caches()
        data = self.get("?per_page=50").get_json()
        self.assertEqual(self.item(data, noted)["docs_safety"], ["메모"])
        self.assertEqual(self.item(data, liked)["docs_safety"], ["좋아요"])
        self.assertEqual(self.item(data, tagged)["docs_safety"], ["태그 1"])
        self.assertEqual(self.item(data, named)["docs_safety"], ["인물 이름 1"])
        self.assertTrue(self.item(data, noted)["docs_protected"])
        self.assertFalse(self.item(data, plain)["docs_protected"])
        self.assertEqual(self.item(data, plain)["docs_safety"], [])

    # ---- 정리 경로 재사용 (휴지통 · reason='manual') ----
    def test_cleanup_reuses_bulk_delete_manual_trash_and_is_reversible(self):
        a = self.add("2026-12-01T10:00:00")
        b = self.add("2026-12-02T10:00:00")
        self.tag_ai(a, "스크린샷")
        self.tag_ai(b, "문서")
        res = self.call("post", "/api/photos/bulk/delete", json={"ids": [a]}).get_json()
        self.assertEqual((res["moved"], res["deleted_photo_ids"]), (1, [a]))
        rows = self.conn.execute("SELECT id, reason, restored_at, purged_at FROM photo_trash WHERE photo_id = ?",
                                 (a,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["reason"], rows[0]["restored_at"], rows[0]["purged_at"]), ("manual", None, None))
        self.assertFalse(self.path_of(a).exists())
        after = self.get().get_json()
        self.assertEqual([it["id"] for it in after["items"]], [b])
        self.assertEqual(after["counts"]["screenshot"], 0)
        # 되돌리기: 정리함에서 원래 자리로 복원되고 다시 감지 목록에 보입니다
        restored = self.call("post", "/api/photos/trash/restore", json={"ids": [rows[0]["id"]]}).get_json()
        self.assertEqual(restored["restored"], 1)
        self.assertTrue(self.path_of(a).exists())
        self.assertEqual(self.get("?filter=screenshot").get_json()["total"], 1)


class DocsCleanupUiTest(unittest.TestCase):
    def test_mode_button_inside_admin_cleanup_card(self):
        card = between('id="settingsCardPhotoCleanup"', 'id="settingsCardPhotoMissing"')
        self.assertIn('data-mode="docs"', card)
        self.assertIn("setPhotoMode('docs')", card)
        self.assertIn("📄 스크린샷·문서 정리", card)
        self.assertIn("👯 같은 사진 정리", card)       # 기존 모드 버튼 유지
        self.assertIn("🪞 비슷한 사진 정리", card)
        self.assertIn('id="photoManageTrashBtn"', card)
        self.assertIn("openSensitiveManageMode()", card)

    def test_docs_mode_is_admin_manage_mode_and_cleared_on_admin_loss(self):
        self.assertIn("const PHOTO_MANAGE_MODES = ['duplicates', 'similar', 'heic', 'trash', 'sensitive', 'docs'];",
                      TEMPLATE)
        lost = between("function onPhotoAdminLost()", "async function photoAdminLogin()")
        self.assertIn("photoState.mode === 'docs'", lost)

    def test_docs_view_fetches_cleanup_api_and_renders_evidence_and_guards(self):
        load = between("} else if (photoState.mode === 'docs') {", "} else if (photoState.mode === 'trash') {")
        self.assertIn("/api/photos/cleanup/docs?", load)
        self.assertIn("docsView.filter", load)
        self.assertIn("docsView.sort", load)
        self.assertIn("docsHeadHtml(data)", load)
        head = between("function docsHeadHtml(d)", "function docsCellHtml(item)")
        for needle in ("setDocsFilter('${filter}')", "tab('all', '전체')", "tab('screenshot', '📸 스크린샷')",
                       "tab('document', '📄 문서')",
                       'id="docsSort"', 'id="docsTrashBtn"', "docsTrashSelected()", "AI: 스크린샷",
                       "전체 선택", "자동 삭제는 하지 않습니다"):
            self.assertIn(needle, head)
        cell = between("function docsCellHtml(item)", "function docsSelectedCells()")
        self.assertIn("photoCell(item, null, extra)", cell)
        self.assertIn("docs_evidence", cell)
        self.assertIn("docs_safety", cell)
        self.assertIn("photo-doc-warn", cell)
        trash = between("async function docsTrashSelected()", "// ---- 🎞 연속 사진 GIF")
        self.assertIn("/api/photos/bulk/delete", trash)
        self.assertIn("docsFormatBytes(bytes)", trash)
        self.assertIn("장 (", trash)       # 확인 창에 장수·용량 표시
        self.assertNotIn("permanent", trash)   # 영구 삭제 경로가 아닙니다
        self.assertIn("docsTrashSelected", TEMPLATE)
        # 보호 표시가 붙은 사진은 '전체 선택'에서 빠집니다
        sel = between("function selectAllVisiblePhotos()", "function refreshAfterBulk()")
        self.assertIn("photo-doc-warn", sel)
        self.assertIn("photoState.mode === 'docs'", sel)

    def test_docs_css_and_selection_bar_hook(self):
        css = between("/* 📄 스크린샷·문서 감지 정리", ".photo-toast {")
        self.assertIn(".photo-doc-ev", css)
        self.assertIn(".photo-doc-badge", css)
        self.assertIn(".photo-doc-warn", css)
        bar = between("function updatePhotoSelBar()", "// 날짜 페이지 '그날의 사진'")
        self.assertIn("updateDocsTrashBar", bar)


if __name__ == "__main__":
    unittest.main()
