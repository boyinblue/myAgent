#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 사진 숨김 · 📅 촬영일 변경을 목록 전체 새로고침 없이 제자리로 반영하는 회귀 테스트

세진 님 제보: "웹에서 사진 숨김하면 화면을 새로 고친다. 사진 날짜만 변경해도 화면을 새로 고친다."
- 숨김: toggleHidden(단건·카드·뷰어) · markSelectedHidden(멀티 선택·우클릭) · hideWholeDay / unhideWholeDay
  → reloadPhotos / renderDayPhotos(true) / location.reload 로 목록 전체를 다시 부르지 않습니다.
  → 기본 보기(숨김 제외)에서 숨기면 그 카드만 DOM·photoState 에서 치우고 개수만 줄입니다.
  → 숨김 보기(사진 탭 show_hidden=1 · 그날 보기 숨김 보기)나 숨김만 보기(has=hidden)면 배지·버튼만 토글합니다.
  → 뷰어 안에서 숨겨 카드가 빠지면 다음(없으면 이전) 사진으로 이어서 이동합니다.
- 촬영일: applyPhotoTakenAt → applyPhotoTakenAtInView
  → photoState.items · photoState.groups · viewerNav 의 taken_at/day 와 카드 캡션·정렬 키(data-day·data-taken-at)만 갱신합니다.
  → 하루 보기·기간·연도·월·날짜 없음 필터에서 더 이상 맞지 않을 때만 그 카드를 제자리에서 빼고 개수를 줄입니다.
  → 하루씩·앨범·지도·폴더·태그·달력·facets 는 staleViews/facetsStale 표시만 해 두고 다음에 열 때 다시 불러옵니다.
  → 날짜 후보 일괄 반영(applyPhotoDateCandidates)도 reloadPhotos 없이 applied 사진만 제자리 반영합니다.
- cd0001e 의 3초 토스트(showPhotoToast)·오류 alert 규칙은 그대로입니다 (새 경로에서 성공 알림을 alert 로 바꾸지 않음).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_photo_hide_date_inplace.py -v
"""

import json
import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _branch(body, marker, end_marker="\n    }\n"):
    start = body.index(marker)
    end = body.index(end_marker, start)
    return body[start:end]


def _no_full_reload(testcase, body, name):
    for needle in ("reloadPhotos", "loadPhotos(", "renderDayPhotos", "location.reload", "refreshAfterBulk"):
        testcase.assertNotIn(needle, body, f"{name} 이 여전히 전체 새로고침({needle})을 부릅니다")


class HideDateInplaceTemplateTest(unittest.TestCase):
    """dashboard.html 배선 — 전체 새로고침 제거와 제자리 갱신 헬퍼."""

    def test_apply_photo_taken_at_uses_inplace_updater(self):
        apply = _fn("applyPhotoTakenAt")
        self.assertIn("dd.outerHTML = takenAtDdHtml(id);", apply)
        self.assertIn("applyPhotoTakenAtInView(id, data)", apply)
        _no_full_reload(self, apply, "applyPhotoTakenAt")
        # 유지: 뷰어 날짜 줄과 하루 보기 버튼, 기록 갱신
        self.assertIn("photoViewerDayBtnHtml(data.day)", apply)
        self.assertIn("refreshViewerHistory(id)", apply)

    def test_apply_photo_taken_at_in_view_is_inplace(self):
        body = _fn("applyPhotoTakenAtInView")
        _no_full_reload(self, body, "applyPhotoTakenAtInView")
        for needle in ("updatePhotoTakenAtState(id, takenAt, day);", "refreshPhotoDateCards(id);",
                       "markPhotoCachesStale();", "photoMatchesCurrentDateView(id)", "removePhotoDateCardFromView(id)",
                       "renderViewerStrip()", "loadViewerNeighbors(id, photoState.viewerToken)"):
            self.assertIn(needle, body, needle)

    def test_date_view_filter_and_stale_cache_helpers(self):
        match = _fn("photoMatchesCurrentDateView")
        for needle in ("tab-day", "dayState.date", "photoFrom", "photoTo", "photoYear", "photoMonth",
                       "no_date", "photoState.mode !== 'all'"):
            self.assertIn(needle, match, needle)
        stale = _fn("markPhotoCachesStale")
        for needle in ("staleViews", "'days'", "'albums'", "'map'", "'folders'", "'tags'", "calendar", "facetsStale"):
            self.assertIn(needle, stale, needle)
        self.assertIn("photoState.tags = null;", stale)
        # 오래됨 표시는 그 화면을 실제로 다시 불러올 때 해제됩니다
        reload_body = _fn("reloadPhotos")
        self.assertIn("photoState.staleViews[photoState.mode] = false;", reload_body)
        fetch_facets = _fn("fetchPhotoFacets")
        self.assertIn("photoState.facetsStale = false;", fetch_facets)
        switch_tab = _fn("switchTab")
        self.assertIn("photoState.staleViews[photoState.mode]) reloadPhotos()", switch_tab)
        self.assertIn("photoState.staleViews.calendar", switch_tab)
        self.assertIn("photoState.facetsStale) loadPhotoFacets()", switch_tab)
        state_line = re.search(r"const photoState = \{.*?\};", TEMPLATE).group(0)
        self.assertIn("staleViews: {}", state_line)
        self.assertIn("facetsStale: false", state_line)

    def test_date_cards_update_caption_and_sort_keys(self):
        cell = _fn("photoCell")
        self.assertIn('data-day="${escapeHtml(dayKey)}"', cell)
        self.assertIn('data-taken-at="${escapeHtml(item.taken_at || \'\')}"', cell)
        refresh = _fn("refreshPhotoDateCards")
        for needle in ("cell.dataset.day = dayKey;", "cell.dataset.takenAt = it.taken_at || '';",
                       "photoCapHtml(it)", "photoShortCapHtml(it)", "photoDayKey(it)"):
            self.assertIn(needle, refresh, needle)
        _no_full_reload(self, refresh, "refreshPhotoDateCards")
        state = _fn("updatePhotoTakenAtState")
        for needle in ("photoState.items[id]", "photoState.viewerDetail", "photoState.groups",
                       "g.photo", "g.heic", "g.jpgs", "photoState.viewerNav", "prevItems", "nextItems", "burstWizard"):
            self.assertIn(needle, state, needle)

    def test_toggle_hidden_never_reloads_and_advances_viewer(self):
        body = _fn("toggleHidden")
        _no_full_reload(self, body, "toggleHidden")
        gone = _branch(body, "if (gone) {")
        self.assertIn("closePhotoOverlays();", gone)
        self.assertIn("forgetRemovedPhotoSelection(id);", gone)
        self.assertIn("advanceViewerAfterHidden(nav);", gone)
        self.assertIn("viewerNavTargets()", gone)
        self.assertIn("applyPhotoHiddenState(id, on);", gone)
        self.assertIn("pruneEmptyPhotoGroups();", gone)
        self.assertIn("bumpPhotoTotal(-1)", gone)
        self.assertIn("bumpDayPhotoCount(-1)", gone)
        # 뷰어를 그냥 닫아 버리지 않고 다음 사진으로 이어 줍니다
        self.assertNotIn("closePhotoViewer();", gone)
        # 숨김 보기(사진 탭 show_hidden · 그날 보기 숨김 보기)면 배지·버튼만 토글합니다
        self.assertIn("photoHiddenOn()", body)
        self.assertIn("dayState.showHidden && photoState.admin", body)
        self.assertIn("syncHiddenCell(c, on)", body)
        self.assertIn("syncViewerHidden(on)", body)
        self.assertIn("/api/photos/hidden", body)
        self.assertNotIn("unlockSensitive", body)
        self.assertNotIn("sensitive_locked", body)

    def test_mark_selected_hidden_never_reloads(self):
        body = _fn("markSelectedHidden")
        _no_full_reload(self, body, "markSelectedHidden")
        self.assertIn("closePhotoOverlays();", body)
        self.assertIn("applyHiddenToPhotosInPlace(ids, on)", body)
        self.assertIn("advanceViewerAfterHidden(nav)", body)
        self.assertNotIn("unlockSensitive", body)
        helper = _fn("applyHiddenToPhotosInPlace")
        for needle in ("applyPhotoHiddenState(id, on);", "syncHiddenCell(c, on)", "forgetRemovedPhotoSelection(id);",
                       "pruneEmptyPhotoGroups();", "bumpPhotoTotal(-removedCells)", "bumpDayPhotoCount(-removedCells)",
                       "loadDayHiddenStatus();", "markPhotoCachesStale();"):
            self.assertIn(needle, helper, needle)
        _no_full_reload(self, helper, "applyHiddenToPhotosInPlace")
        adv = _fn("advanceViewerAfterHidden")
        self.assertIn("openPhotoViewer(nextId)", adv)
        self.assertIn("closePhotoViewer()", adv)

    def test_whole_day_hide_unhide_inplace(self):
        for name in ("hideWholeDay", "unhideWholeDay"):
            body = _fn(name)
            _no_full_reload(self, body, name)
            self.assertNotIn("unlockSensitive", body)
            self.assertNotIn("sensitive_locked", body)
        hide = _fn("hideWholeDay")
        self.assertIn("confirm(", hide)
        self.assertIn("postDayHidden(true)", hide)
        self.assertIn("applyHiddenToPhotosInPlace(ids, true)", hide)
        self.assertIn("dayPhotoEmptyHtml(date, hiddenN)", hide)
        unhide = _fn("unhideWholeDay")
        self.assertIn("confirm(", unhide)
        self.assertIn("postDayHidden(false)", unhide)
        self.assertIn("mergeDayPhotosInPlace()", unhide)
        self.assertIn("applyHiddenToPhotosInPlace(ids, false)", unhide)
        merge = _fn("mergeDayPhotosInPlace")
        _no_full_reload(self, merge, "mergeDayPhotosInPlace")
        self.assertIn("insertAdjacentHTML('beforeend'", merge)
        self.assertNotIn("grid.innerHTML = ''", merge)

    def test_bulk_date_candidates_apply_inplace(self):
        body = _fn("applyPhotoDateCandidates")
        _no_full_reload(self, body, "applyPhotoDateCandidates")
        for needle in ("data.applied", "updatePhotoTakenAtState(pid, t, d)", "refreshPhotoDateCards(pid)",
                       "photoMatchesCurrentDateView(pid)", "removePhotoDateCardFromView(pid)", "markPhotoCachesStale()",
                       "loadPhotoDateCandidates(true)"):
            self.assertIn(needle, body, needle)

    def test_success_toast_three_second_rule_untouched(self):
        # cd0001e: 정리 완료는 3초 토스트, 경고·오류는 alert — 이 경로가 그대로 남아 있어야 합니다
        show = _fn("showCleanupResult")
        self.assertIn("showPhotoToast(msg, CLEANUP_TOAST_MS)", show)
        self.assertIn("alert(msg)", show)
        self.assertIn("const CLEANUP_TOAST_MS = 3000;", TEMPLATE)
        toast = _fn("showPhotoToast")
        self.assertIn("el.textContent = msg;", toast)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class HideDateInplaceBehaviorTest(unittest.TestCase):
    """quickjs 로 제자리 갱신 로직을 실제 실행해 확인합니다."""

    # ---- 날짜 필터 판정 ----

    def _date_ctx(self, day_active=False, day_date="", els=None):
        ctx = quickjs.Context()
        els = els or {}
        ctx.eval(
            "var PHOTO_DAY_ACTIVE = %s;" % ("true" if day_active else "false")
        )
        ctx.eval("""
          var __els = %s;
          var __dayTab = { classList: { contains: function (c) { return c === 'active' && PHOTO_DAY_ACTIVE; } } };
          var document = { getElementById: function (id) {
            if (id === 'tab-day') return __dayTab;
            return __els[id] || null;
          } };
          var photoState = { mode: 'all', items: {} };
          var dayState = { date: %s };
        """ % (self._js_obj(els), self._js_str(day_date)))
        ctx.eval(_fn("photoDayKey"))
        ctx.eval(_fn("photoMatchesCurrentDateView"))
        return ctx

    @staticmethod
    def _js_str(s):
        return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'") + "'"

    @staticmethod
    def _js_obj(d):
        return "{" + ", ".join(f"{k}: {{ value: {HideDateInplaceBehaviorTest._js_str(v)} }}" for k, v in d.items()) + "}"

    def test_day_tab_filter_matches_only_same_day(self):
        ctx = self._date_ctx(day_active=True, day_date="2026-12-20")
        ctx.eval("photoState.items[7] = { id: 7, taken_at: '2026-12-20T09:00:00', day: '2026-12-20' };")
        self.assertTrue(ctx.eval("photoMatchesCurrentDateView(7)"))
        # 다른 날로 바뀌면 현재 하루 보기에서 빠짐
        ctx.eval("photoState.items[7] = { id: 7, taken_at: '2026-12-21T09:00:00', day: '2026-12-21' };")
        self.assertFalse(ctx.eval("photoMatchesCurrentDateView(7)"))
        # 촬영일을 지워도(day 없음) 그날이 아니면 빠짐
        ctx.eval("photoState.items[7] = { id: 7, taken_at: null };")
        self.assertFalse(ctx.eval("photoMatchesCurrentDateView(7)"))

    def test_photo_tab_range_year_month_no_date_filters(self):
        ctx = self._date_ctx(els={"photoFrom": "2026-12-01", "photoTo": "2026-12-31"})
        ctx.eval("photoState.items[1] = { id: 1, taken_at: '2026-12-21T09:30:00', day: '2026-12-21' };")
        ctx.eval("photoState.items[2] = { id: 2, taken_at: '2027-01-05T09:30:00', day: '2027-01-05' };")
        ctx.eval("photoState.items[3] = { id: 3, taken_at: null };")
        self.assertTrue(ctx.eval("photoMatchesCurrentDateView(1)"))
        self.assertFalse(ctx.eval("photoMatchesCurrentDateView(2)"))
        self.assertFalse(ctx.eval("photoMatchesCurrentDateView(3)"))   # 날짜 없는 사진은 기간 필터 밖

        ctx2 = self._date_ctx(els={"photoYear": "2026", "photoMonth": "12"})
        ctx2.eval("photoState.items[1] = { id: 1, taken_at: '2026-12-21T09:30:00' };")
        ctx2.eval("photoState.items[2] = { id: 2, taken_at: '2025-12-21T09:30:00' };")
        ctx2.eval("photoState.items[3] = { id: 3, taken_at: '2026-11-21T09:30:00' };")
        ctx2.eval("photoState.items[4] = { id: 4, taken_at: null };")
        self.assertTrue(ctx2.eval("photoMatchesCurrentDateView(1)"))
        self.assertFalse(ctx2.eval("photoMatchesCurrentDateView(2)"))
        self.assertFalse(ctx2.eval("photoMatchesCurrentDateView(3)"))
        self.assertFalse(ctx2.eval("photoMatchesCurrentDateView(4)"))

        ctx3 = self._date_ctx(els={"photoHas": "no_date"})
        ctx3.eval("photoState.items[1] = { id: 1, taken_at: null };")
        ctx3.eval("photoState.items[2] = { id: 2, taken_at: '2026-12-21T09:30:00' };")
        self.assertTrue(ctx3.eval("photoMatchesCurrentDateView(1)"))
        self.assertFalse(ctx3.eval("photoMatchesCurrentDateView(2)"))   # 날짜를 넣으면 '날짜 없는 사진' 필터에서 빠짐

        ctx4 = self._date_ctx(els={"photoYear": "none"})
        ctx4.eval("photoState.items[1] = { id: 1, taken_at: null };")
        ctx4.eval("photoState.items[2] = { id: 2, taken_at: '2026-12-21T09:30:00' };")
        self.assertTrue(ctx4.eval("photoMatchesCurrentDateView(1)"))
        self.assertFalse(ctx4.eval("photoMatchesCurrentDateView(2)"))

    def test_other_modes_ignore_date_filter(self):
        ctx = self._date_ctx(els={"photoFrom": "2026-12-01", "photoTo": "2026-12-01"})
        ctx.eval("photoState.mode = 'duplicates';")
        ctx.eval("photoState.items[1] = { id: 1, taken_at: '2026-12-21T09:30:00' };")
        self.assertTrue(ctx.eval("photoMatchesCurrentDateView(1)"))   # 정리 보기는 날짜 필터를 쓰지 않음

    # ---- 상태 갱신 ----

    def test_update_taken_at_state_updates_items_groups_viewer_nav(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var photoState = {
            items: { 7: { id: 7, taken_at: '2026-12-20T09:00:00', day: '2026-12-20' } },
            viewerDetail: { id: 7, taken_at: '2026-12-20T09:00:00', day: '2026-12-20' },
            viewerId: 7,
            viewerNav: { id: 7, current: { id: 7, taken_at: '2026-12-20T09:00:00' },
                         prevItems: [{ id: 7, taken_at: '2026-12-20T09:00:00' }, { id: 5 }],
                         nextItems: [{ id: 9, taken_at: '2026-12-22T09:00:00' }] },
            groups: [
              { photo: { id: 7, taken_at: '2026-12-20T09:00:00' } },
              { photos: [{ id: 7, taken_at: '2026-12-20T09:00:00' }, { id: 8 }],
                allPhotos: [{ id: 7, taken_at: '2026-12-20T09:00:00' }] },
              { heic: { id: 7, taken_at: '2026-12-20T09:00:00' }, jpgs: [{ photo: { id: 7, taken_at: '2026-12-20T09:00:00' } }] }
            ]
          };
        """)
        ctx.eval(_fn("updatePhotoTakenAtState"))
        ctx.eval("updatePhotoTakenAtState(7, '2026-12-21T09:30:00', '2026-12-21');")
        checks = [
            "photoState.items[7].taken_at === '2026-12-21T09:30:00'",
            "photoState.items[7].day === '2026-12-21'",
            "photoState.viewerDetail.taken_at === '2026-12-21T09:30:00'",
            "photoState.groups[0].photo.taken_at === '2026-12-21T09:30:00'",
            "photoState.groups[1].photos[0].taken_at === '2026-12-21T09:30:00'",
            "photoState.groups[1].allPhotos[0].taken_at === '2026-12-21T09:30:00'",
            "photoState.groups[2].heic.taken_at === '2026-12-21T09:30:00'",
            "photoState.groups[2].jpgs[0].photo.taken_at === '2026-12-21T09:30:00'",
            "photoState.viewerNav.current.taken_at === '2026-12-21T09:30:00'",
            "photoState.viewerNav.prevItems[0].taken_at === '2026-12-21T09:30:00'",
            "photoState.viewerNav.nextItems[0].taken_at === '2026-12-22T09:00:00'",   # 다른 사진은 그대로
            "photoState.groups[1].photos[1].id === 8",
        ]
        for expr in checks:
            self.assertTrue(ctx.eval(expr), expr)
        # 촬영일을 지우면 null 이 됩니다
        ctx.eval("updatePhotoTakenAtState(7, null, null);")
        self.assertTrue(ctx.eval("photoState.items[7].taken_at === null"))
        self.assertTrue(ctx.eval("photoState.groups[0].photo.taken_at === null"))

    def test_refresh_photo_date_cards_rewrites_caption_and_dataset(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function escapeHtml(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
          var photoState = { items: { 7: { id: 7, taken_at: '2026-12-21T09:30:00', day: '2026-12-21', file_name: 'IMG_7.JPG', label: null } } };
          var __cap = { innerHTML: '' };
          var __short = { innerHTML: '', removed: false, remove: function () { this.removed = true; } };
          var __cell = { dataset: { day: '2026-12-20', takenAt: '2026-12-20T09:00:00' },
            querySelector: function (sel) { if (sel === '.photo-cap') return __cap; if (sel === '.photo-cap-short') return __short; return null; } };
          var document = { querySelectorAll: function (sel) { return sel === '.photo-cell[data-id="7"]' ? [__cell] : []; } };
        """)
        ctx.eval(_fn("formatTakenAt"))
        ctx.eval(_fn("photoDisplayTitle"))
        ctx.eval(_fn("photoLabelPrefix"))
        ctx.eval(_fn("photoCapHtml"))
        ctx.eval(_fn("photoShortCapHtml"))
        ctx.eval(_fn("photoDayKey"))
        ctx.eval(_fn("refreshPhotoDateCards"))
        ctx.eval("refreshPhotoDateCards(7);")
        self.assertEqual(ctx.eval("__cell.dataset.day"), "2026-12-21")
        self.assertEqual(ctx.eval("__cell.dataset.takenAt"), "2026-12-21T09:30:00")
        self.assertIn("2026-12-21 09:30:00", ctx.eval("__cap.innerHTML"))
        self.assertIn("09:30", ctx.eval("__short.innerHTML"))
        self.assertFalse(ctx.eval("__short.removed"))
        # 촬영일을 지우면 시각 캡션이 사라지고 파일명이 날짜 자리에 들어갑니다
        ctx.eval("photoState.items[7].taken_at = null; delete photoState.items[7].day; refreshPhotoDateCards(7);")
        self.assertEqual(ctx.eval("__cell.dataset.day"), "")
        self.assertTrue(ctx.eval("__short.removed"))
        self.assertIn("IMG_7.JPG", ctx.eval("__cap.innerHTML"))

    def test_apply_photo_taken_at_in_view_updates_and_never_reloads(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var photoState = {
            items: { 7: { id: 7, taken_at: '2026-12-20T09:00:00', day: '2026-12-20' } },
            viewerDetail: { id: 7, taken_at: '2026-12-20T09:00:00', day: '2026-12-20' },
            groups: [], viewerNav: null, viewerId: 7, viewerToken: 5, mode: 'all',
            staleViews: {}, facetsStale: false, tags: { x: 1 }
          };
          var dayState = {};
          var __els = {};
          var document = { getElementById: function (id) { return __els[id] || null; },
                           querySelectorAll: function () { return []; } };
          var __strips = 0; function renderViewerStrip() { __strips += 1; }
          var __neighborCalls = []; function loadViewerNeighbors(id, token) { __neighborCalls.push([id, token]); }
          var __removed = []; function removePhotoDateCardFromView(id) { __removed.push(id); return 1; }
        """)
        ctx.eval(_fn("photoDayKey"))
        ctx.eval(_fn("updatePhotoTakenAtState"))
        ctx.eval(_fn("refreshPhotoDateCards"))
        ctx.eval(_fn("markPhotoCachesStale"))
        ctx.eval(_fn("photoMatchesCurrentDateView"))
        ctx.eval(_fn("applyPhotoTakenAtInView"))
        ctx.eval("applyPhotoTakenAtInView(7, { taken_at: '2026-12-21T09:30:00', day: '2026-12-21' });")
        self.assertEqual(ctx.eval("photoState.items[7].taken_at"), "2026-12-21T09:30:00")
        self.assertEqual(ctx.eval("photoState.viewerDetail.day"), "2026-12-21")
        self.assertEqual(ctx.eval("__strips"), 1)
        self.assertEqual(ctx.eval("__neighborCalls.length"), 1)
        self.assertEqual(ctx.eval("__neighborCalls[0][0]"), 7)
        self.assertEqual(ctx.eval("__removed.length"), 0)   # 날짜 필터 없이는 카드를 빼지 않음
        # 오래된 캐시 표시는 해 두고, 필터 선택지(facets)도 오래됨으로 표시
        self.assertTrue(ctx.eval("photoState.staleViews.days === true"))
        self.assertTrue(ctx.eval("photoState.staleViews.albums === true"))
        self.assertTrue(ctx.eval("photoState.staleViews.calendar === true"))
        self.assertTrue(ctx.eval("photoState.facetsStale === true"))
        self.assertTrue(ctx.eval("photoState.tags === null"))
        # 하루 보기 날짜 필터에서 다른 날로 바뀌면 그 카드만 뺍니다
        ctx.eval("""
          __els['tab-day'] = { classList: { contains: function (c) { return c === 'active'; } } };
          dayState.date = '2026-12-20';
          __removed.length = 0;
        """)
        ctx.eval("applyPhotoTakenAtInView(7, { taken_at: '2026-12-22T08:00:00', day: '2026-12-22' });")
        self.assertEqual(ctx.eval("__removed.length"), 1)
        self.assertEqual(ctx.eval("__removed[0]"), 7)

    def test_apply_photo_taken_at_calls_inplace_updater(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var escapeHtml = function (s) { return String(s == null ? '' : s); };
          var photoState = { viewerTakenAt: '2026-12-20T13:05:00' };
          var lastOuter = null;
          var elPhotoTakenAtRow = { set outerHTML(v) { lastOuter = v; } };
          var elPhotoViewerDay = { innerHTML: '' };
          var document = { getElementById: function (id) {
            if (id === 'photoTakenAtRow') return elPhotoTakenAtRow;
            if (id === 'photoViewerDay') return elPhotoViewerDay;
            return null; } };
          var __inView = [];
          function applyPhotoTakenAtInView(id, data) { __inView.push([id, data.day]); }
          var __bulk = 0; function refreshAfterBulk() { __bulk += 1; }
        """)
        ctx.eval(_fn("formatTakenAt"))
        ctx.eval(_fn("photoViewerDayBtnHtml"))
        ctx.eval(_fn("takenAtDdHtml"))
        ctx.eval(_fn("takenAtRowHtml"))
        ctx.eval(_fn("applyPhotoTakenAt"))
        ctx.eval("applyPhotoTakenAt(7, { taken_at: '2026-12-21T09:30:00', day: '2026-12-21' });")
        self.assertEqual(ctx.eval("__inView.length"), 1)
        self.assertEqual(ctx.eval("__inView[0][0]"), 7)
        self.assertEqual(ctx.eval("__bulk"), 0)   # refreshAfterBulk(전체 새로고침)은 더 이상 부르지 않음
        self.assertIn("openDayPage('2026-12-21')", ctx.eval("elPhotoViewerDay.innerHTML"))

    # ---- 숨김 제자리 반영 ----

    def _hidden_ctx(self, *, show_hidden=False, on_day=False, day_show_hidden=False, has_value="", mode="all"):
        ctx = quickjs.Context()
        ctx.eval("""
          function __mkClassList(init) {
            var s = new Set(init || []);
            return { add: function (c) { s.add(c); }, remove: function (c) { s.delete(c); },
              contains: function (c) { return s.has(c); },
              toggle: function (c, force) { if (force === undefined) { if (s.has(c)) { s.delete(c); return false; } s.add(c); return true; } if (force) s.add(c); else s.delete(c); return !!force; } };
          }
          function __mkCell(id) {
            var badge = null;
            var btn = { title: '', textContent: '', attrs: {}, classList: __mkClassList(),
              setAttribute: function (k, v) { this.attrs[k] = String(v); } };
            var cell = {
              id: id, removed: false, classList: __mkClassList(),
              querySelector: function (sel) {
                if (sel === '.photo-hidden-badge') return badge;
                if (sel === '.photo-hidden-btn') return btn;
                return null;
              },
              insertAdjacentHTML: function (where, html) { badge = { html: html, removed: false, remove: function () { this.removed = true; } }; cell.__badge = badge; },
              remove: function () { cell.removed = true; },
              __btn: btn
            };
            cell.classList.add('photo-cell');
            return cell;
          }
          var __cells = [%s];
          var __els = {
            photoHas: { value: %s },
            photoViewer: { style: { display: 'none' } },
            'tab-day': { classList: { contains: function (c) { return c === 'active' && %s; } } }
          };
          var document = {
            getElementById: function (id) { return __els[id] || null; },
            querySelectorAll: function (sel) {
              var m = sel.match(/^\\.photo-cell\\[data-id="(\\d+)"\\]$/);
              if (m) return __cells.filter(function (c) { return c.id === Number(m[1]); });
              return [];
            }
          };
          var photoState = { admin: true, mode: %s, showHidden: %s, items: {}, groups: [], selected: new Set(),
            viewerDetail: null, viewerId: null, staleViews: {}, facetsStale: false, tags: null };
          var dayState = { showHidden: %s };
          function photoHiddenOn() { return !!(photoState.admin && photoState.showHidden); }
          function syncViewerHidden() {}
          function refreshViewerHistory() {}
          var __totalDelta = 0; function bumpPhotoTotal(d) { __totalDelta += d; }
          var __dayDelta = 0; function bumpDayPhotoCount(d) { __dayDelta += d; }
          var __dayStatus = 0; function loadDayHiddenStatus() { __dayStatus += 1; }
          var __stale = 0; function markPhotoCachesStale() { __stale += 1; }
        """ % (
            ", ".join("__mkCell(%d)" % i for i in range(1, 6)),
            self._js_str(has_value), "true" if on_day else "false", self._js_str(mode),
            "true" if show_hidden else "false", "true" if day_show_hidden else "false",
        ))
        ctx.eval("""
          function forgetRemovedPhotoSelection(id) { photoState.selected.delete(Number(id)); }
        """)
        ctx.eval(_fn("applyPhotoHiddenState"))
        ctx.eval(_fn("syncHiddenBtn"))
        ctx.eval(_fn("syncHiddenCell"))
        ctx.eval(_fn("pruneEmptyPhotoGroups"))
        ctx.eval(_fn("applyHiddenToPhotosInPlace"))
        return ctx

    def test_hide_single_in_default_view_removes_card_inplace(self):
        ctx = self._hidden_ctx(show_hidden=False, mode="all")
        ctx.eval("photoState.items[2] = { id: 2, hidden: false }; photoState.selected.add(2);")
        res = json.loads(ctx.eval("JSON.stringify(applyHiddenToPhotosInPlace([2], true))"))
        self.assertEqual(res, {"removed": 1, "kept": 0, "removedIds": [2], "keptIds": []})
        self.assertTrue(ctx.eval("__cells[1].removed"))
        self.assertFalse(ctx.eval("__cells[0].removed"))
        self.assertTrue(ctx.eval("photoState.items[2].hidden === true"))
        self.assertFalse(ctx.eval("photoState.selected.has(2)"))
        self.assertEqual(ctx.eval("__totalDelta"), -1)
        self.assertEqual(ctx.eval("__stale"), 1)

    def test_hide_in_show_hidden_view_only_toggles_badge(self):
        ctx = self._hidden_ctx(show_hidden=True, mode="all")
        ctx.eval("photoState.items[2] = { id: 2, hidden: false };")
        res = json.loads(ctx.eval("JSON.stringify(applyHiddenToPhotosInPlace([2], true))"))
        self.assertEqual(res, {"removed": 0, "kept": 1, "removedIds": [], "keptIds": [2]})
        self.assertFalse(ctx.eval("__cells[1].removed"))
        self.assertTrue(ctx.eval("__cells[1].classList.contains('hidden-photo')"))
        self.assertIsNotNone(ctx.eval("__cells[1].__badge"))
        self.assertTrue(ctx.eval("photoState.items[2].hidden === true"))
        self.assertEqual(ctx.eval("__totalDelta"), 0)
        # 버튼 모양도 숨김 해제(👁)로
        self.assertEqual(ctx.eval("__cells[1].__btn.textContent"), "👁")
        self.assertEqual(ctx.eval("__cells[1].__btn.attrs['aria-pressed']"), "true")

    def test_unhide_in_show_hidden_view_just_clears_badge(self):
        ctx = self._hidden_ctx(show_hidden=True, mode="all")
        ctx.eval("photoState.items[2] = { id: 2, hidden: true };")
        ctx.eval("applyHiddenToPhotosInPlace([2], false);")
        self.assertFalse(ctx.eval("__cells[1].classList.contains('hidden-photo')"))
        self.assertTrue(ctx.eval("photoState.items[2].hidden === false"))
        self.assertEqual(ctx.eval("__cells[1].__btn.textContent"), "🙈")
        self.assertEqual(ctx.eval("__totalDelta"), 0)

    def test_hidden_only_filter_unhide_removes_card(self):
        ctx = self._hidden_ctx(has_value="hidden", show_hidden=True, mode="all")
        ctx.eval("photoState.items[2] = { id: 2, hidden: true };")
        res = json.loads(ctx.eval("JSON.stringify(applyHiddenToPhotosInPlace([2], false))"))
        self.assertEqual(res["removed"], 1)
        self.assertTrue(ctx.eval("__cells[1].removed"))
        self.assertEqual(ctx.eval("__totalDelta"), -1)
        # 숨김만 보기에서 또 숨김(이미 숨김)으로 두면 카드는 남고 배지만 토글
        ctx2 = self._hidden_ctx(has_value="hidden", show_hidden=True, mode="all")
        ctx2.eval("photoState.items[2] = { id: 2, hidden: true };")
        res2 = json.loads(ctx2.eval("JSON.stringify(applyHiddenToPhotosInPlace([2], true))"))
        self.assertEqual(res2["removed"], 0)
        self.assertEqual(res2["kept"], 1)
        self.assertFalse(ctx2.eval("__cells[1].removed"))

    def test_hide_on_day_page_reduces_day_count_and_does_not_touch_total(self):
        ctx = self._hidden_ctx(on_day=True, day_show_hidden=False)
        ctx.eval("photoState.mode = 'all'; photoState.items[2] = { id: 2, hidden: false };")
        ctx.eval("applyHiddenToPhotosInPlace([2], true);")
        self.assertTrue(ctx.eval("__cells[1].removed"))
        self.assertEqual(ctx.eval("__dayDelta"), -1)
        self.assertEqual(ctx.eval("__totalDelta"), 0)
        self.assertEqual(ctx.eval("__dayStatus"), 1)

    def test_day_view_with_show_hidden_keeps_card(self):
        ctx = self._hidden_ctx(on_day=True, day_show_hidden=True)
        ctx.eval("photoState.items[2] = { id: 2, hidden: false };")
        ctx.eval("applyHiddenToPhotosInPlace([2], true);")
        self.assertFalse(ctx.eval("__cells[1].removed"))
        self.assertTrue(ctx.eval("__cells[1].classList.contains('hidden-photo')"))
        self.assertEqual(ctx.eval("__dayDelta"), 0)

    def test_bulk_mixed_ids_keeps_unrelated_cards(self):
        ctx = self._hidden_ctx(show_hidden=False, mode="all")
        ctx.eval("photoState.items[1] = { id: 1, hidden: false }; photoState.items[3] = { id: 3, hidden: false };")
        res = json.loads(ctx.eval("JSON.stringify(applyHiddenToPhotosInPlace([1, 3], true))"))
        self.assertEqual(res["removed"], 2)
        self.assertTrue(ctx.eval("__cells[0].removed"))
        self.assertTrue(ctx.eval("__cells[2].removed"))
        self.assertFalse(ctx.eval("__cells[1].removed"))
        self.assertFalse(ctx.eval("__cells[3].removed"))
        self.assertEqual(ctx.eval("__totalDelta"), -2)

    def test_mark_caches_stale_sets_all_flags(self):
        ctx = quickjs.Context()
        ctx.eval("var photoState = { staleViews: {}, facetsStale: false, tags: { keep: 1 } };")
        ctx.eval(_fn("markPhotoCachesStale"))
        ctx.eval("markPhotoCachesStale();")
        for view in ("days", "albums", "map", "folders", "tags", "calendar"):
            self.assertTrue(ctx.eval(f"photoState.staleViews.{view} === true"), view)
        self.assertTrue(ctx.eval("photoState.facetsStale === true"))
        self.assertTrue(ctx.eval("photoState.tags === null"))


if __name__ == "__main__":
    unittest.main()
