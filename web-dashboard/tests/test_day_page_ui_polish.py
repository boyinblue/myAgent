#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎨 날짜 페이지(하루 보기) UI 정리 테스트.

1) 버튼 컴팩트화·색상 통일
   - `#tab-day .day-btn`: 높이 30px · 12.5px 글자 · 연한 중립 아웃라인 필(흰 배경 + 연한 회색 테두리 + 진한 글자)
   - 전역 `button`(보라 그라데이션 12px 24px)을 날짜 페이지에서만 덮어씀
   - 보라 강조(`day-btn-primary`)는 저장 확정 버튼에만 (고치기·요약 생성·태그 붙이기·+ 글 링크 추가·전체·＋ 모두 중립)
   - 날짜 이동 버튼(← 달력·‹ 전날·다음날 ›)도 같은 day-btn 클래스
2) `🔗 그날의 링크` 통합 카드
   - `그날 쓴 글` + `이 날의 블로그 글`을 한 카드로 합치고 헤더 우측에 `+ 글 링크 추가`(관리자 전용)
   - 중복 URL·제목은 한 번만 (`splitDayLinkItems`), 구분 배지 `작성` / `링크`
   - 둘 다 없으면 빈 문구 딱 한 줄 (`이 날의 링크가 없습니다.`, `#dayPostEmpty`)
   - 기존 id/핸들러/비관리자 격리 보존
3) 섹션 배치 순서: 사진 → 기록/요약 → 오늘의 로그(관리자) → 그날의 링크
4) 모바일 날짜 선택기: 투명한 `<input type="date" id="dayPicker">`를 날짜 라벨 위에 직접 겹쳐(pointer-events: auto)
   손가락 탭 한 번으로 네이티브 날짜 선택기가 열리게 함 · `dayPickerTap` 은 데스크톱(pointer: fine)에서만 showPicker()

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_day_page_ui_polish.py' -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WEB_DASHBOARD_DIR.parent
for _p in (str(WEB_DASHBOARD_DIR), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

try:
    import esprima  # noqa: E402
except Exception:  # pragma: no cover
    esprima = None

import app as dashboard_app  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _rule(css, selector):
    i = css.index(selector)
    start = css.index("{", i)
    end = css.index("}", start)
    return css[start + 1:end]


def _render(is_admin):
    from flask import render_template, session
    with dashboard_app.app.test_request_context("/dashboard"):
        session["authenticated"] = True
        session["username"] = "boss" if is_admin else "viewer"
        session["display_name"] = "관리자" if is_admin else "일반 사용자"
        session["role"] = "admin" if is_admin else "user"
        session["admin_authenticated"] = bool(is_admin)
        return render_template(
            "dashboard.html", server_git={},
            current_user={"username": session["username"], "display_name": session["display_name"],
                          "role": session["role"]},
            is_admin_user=is_admin,
        )


def _body_markup(html):
    script_at = html.index("<script>\n")
    style_end = html[:script_at].index("</style>")
    return html[style_end:script_at]


def _tab_day_markup(body):
    s = body.index('id="tab-day"')
    e = body.index("</section>", s)
    return body[s:e]


class DayPageCssTest(unittest.TestCase):
    def test_compact_shared_button_rule_is_neutral_outline_pill(self):
        rule = _rule(STYLE, "#tab-day .day-btn {")
        self.assertIn("height: 30px;", rule)
        self.assertIn("font-size: 12.5px;", rule)
        self.assertIn("border-radius: 999px;", rule)
        self.assertIn("background: #fff;", rule)
        self.assertIn("color: #334155;", rule)
        self.assertRegex(rule, r"border: 1px solid #[0-9a-f]{6};")
        # 전역 button 은 새 미니멀 블루 토큰을 쓰고, 날짜 페이지 컴팩트 필이 그 배경을 덮어씁니다
        self.assertIn("background: var(--accent-solid);", _rule(STYLE, "button {"))
        self.assertIn("background: var(--accent-solid);", _rule(STYLE, "\n    button {"))
        self.assertNotIn("gradient", rule)
        hover = _rule(STYLE, "#tab-day .day-btn:hover {")
        self.assertIn("background: #f1f5f9;", hover)
        primary = _rule(STYLE, "#tab-day .day-btn.day-btn-primary {")
        self.assertIn("background: var(--accent-solid);", primary)
        self.assertIn("color: #fff;", primary)
        icon = _rule(STYLE, "#tab-day .day-btn.day-btn-icon {")
        self.assertIn("width: 30px;", icon)
        self.assertIn("padding: 0;", icon)

    def test_mobile_header_button_stays_compact(self):
        i = STYLE.index("@media (max-width: 768px) {")
        block = STYLE[i:STYLE.index("#tab-day .day-header .day-btn", i)]
        self.assertIn(".day-header button { padding: 5px 8px; font-size: 12px; }", block)
        self.assertIn("#tab-day .day-header .day-btn { height: 30px; padding: 0 7px; font-size: 11.5px; }", STYLE[i:])

    def test_merged_card_badges_and_empty_line_rules(self):
        self.assertIn(".day-kind-badge {", STYLE)
        self.assertIn(".day-kind-written { background: #dcfce7; color: #166534; }", STYLE)
        self.assertIn(".day-kind-link { background: #e0e7ff; color: #3730a3; }", STYLE)
        self.assertIn(".day-post-empty { margin: 2px 0 0; }", STYLE)
        self.assertIn(".day-note-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }", STYLE)


class DayPageMarkupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_body = _body_markup(_render(True))
        cls.non_admin_body = _body_markup(_render(False))
        cls.admin_tab = _tab_day_markup(cls.admin_body)
        cls.non_admin_tab = _tab_day_markup(cls.non_admin_body)

    def test_all_general_day_buttons_use_shared_compact_class(self):
        for needle in (
            '<button type="button" class="day-btn" onclick="backToCalendar()">← 달력</button>',
            '<button type="button" class="day-btn" onclick="moveDay(-1)">‹ 전날</button>',
            '<button type="button" class="day-btn" onclick="moveDay(1)">다음날 ›</button>',
        ):
            self.assertIn(needle, self.admin_tab)
        for elem_id in ("dayPhotoSelectAllBtn", "dayPhotoMore", "lifeLogsAddBtn", "dayLinkAddToggle",
                        "dayLinkSearchBtn", "dayPostMore"):
            m = re.search(rf'<button[^>]*id="{elem_id}"[^>]*>', self.admin_tab)
            self.assertIsNotNone(m, f"#{elem_id} 버튼이 없습니다")
            self.assertIn("day-btn", m.group(0), f"#{elem_id} 에 day-btn 클래스가 없습니다")

    def test_merged_posts_card_markup_and_admin_isolation(self):
        # 통합 카드: 🔗 그날의 링크 하나 안에 쓴 글·연결 글·추가 버튼·빈 문구가 모두 있습니다
        start = self.admin_tab.index('id="dayBlogLinksSection"')
        card = self.admin_tab[start:]
        for needle in ("🔗 그날의 링크", 'id="dayPostCount"', 'id="dayLinkCount"', 'id="dayPosts"',
                       'id="dayPostMore"', 'id="dayBlogLinks"', 'id="dayPostEmpty"',
                       "이 날의 링크가 없습니다.", 'id="dayLinkAddToggle"', "+ 글 링크 추가",
                       'id="dayLinkSearchPanel"', 'id="dayLinkQuery"', 'id="dayLinkSearchResults"',
                       'onclick="searchDayLinkPosts()"'):
            self.assertIn(needle, card, f"통합 카드에 {needle!r} 가 없습니다")
        # 단일 카드(예전처럼 별도 카드 2개가 아님)
        self.assertEqual(self.admin_tab.count('id="dayBlogLinksSection"'), 1)
        self.assertNotIn("📰 그날 쓴 글", self.admin_tab)
        self.assertNotIn("이 날의 블로그 글 <span", self.admin_tab)
        # 비관리자: 같은 통합 카드·빈 문구는 보이지만 추가 버튼·검색 패널은 내려가지 않습니다
        self.assertIn('id="dayBlogLinksSection"', self.non_admin_tab)
        self.assertIn("🔗 그날의 링크", self.non_admin_tab)
        self.assertIn("이 날의 링크가 없습니다.", self.non_admin_tab)
        for hidden in ('id="dayLinkAddToggle"', "+ 글 링크 추가", 'id="dayLinkSearchPanel"', 'id="dayLinkQuery"',
                       'id="dayMails"', 'id="dayMailMore"'):
            self.assertNotIn(hidden, self.non_admin_tab, f"비관리자 HTML 에 {hidden!r} 가 샜습니다")

    def test_section_order_photos_first_then_record_logs_posts(self):
        def pos(needle):
            return self.admin_tab.index(needle)
        self.assertLess(pos('class="day-header"'), pos('id="dayPhotoSection"'))
        self.assertLess(pos('id="dayPhotoSection"'), pos('class="day-notes-grid"'))
        self.assertLess(pos('class="day-notes-grid"'), pos('id="lifeLogsSection"'))
        self.assertLess(pos('id="lifeLogsSection"'), pos('id="dayBlogLinksSection"'))
        # 기록 → 요약 순서는 유지
        self.assertLess(pos('id="dayNote"'), pos('id="daySummary"'))
        # 비관리자: 사진 → 기록/요약 → 그날의 링크 (오늘의 로그 카드 없음)
        self.assertNotIn('id="lifeLogsSection"', self.non_admin_tab)
        self.assertLess(self.non_admin_tab.index('id="dayPhotoSection"'), self.non_admin_tab.index('class="day-notes-grid"'))
        self.assertLess(self.non_admin_tab.index('class="day-notes-grid"'), self.non_admin_tab.index('id="dayBlogLinksSection"'))

    def test_js_generated_day_buttons_are_compact_and_save_is_primary(self):
        note_render = _fn("renderDayNote")
        self.assertIn('class="day-btn" onclick="editDayNote()"', note_render)
        note_edit = _fn("editDayNote")
        self.assertIn('class="day-btn day-btn-primary" onclick="saveDayNote()"', note_edit)
        self.assertIn('<button type="button" class="day-btn" onclick="renderDayNote()">취소</button>', note_edit)
        summary = _fn("renderDaySummary")
        self.assertIn('class="day-btn" onclick="generateDaySummary()"', summary)
        tags_render = _fn("renderDayTags")
        self.assertIn('class="day-btn" onclick="editDayTags()"', tags_render)
        tags_edit = _fn("editDayTags")
        self.assertIn('class="day-btn day-btn-primary" onclick="saveDayTags()"', tags_edit)
        self.assertIn('class="day-btn" onclick="renderDayTags()"', tags_edit)
        search_item = _fn("dayLinkSearchItemHtml")
        self.assertIn('class="day-link-search-add day-btn"', search_item)
        linked_row = _fn("setDayLinkSearchRowLinked")
        self.assertIn('class="day-link-search-add day-btn"', linked_row)

    def test_js_syntax_esprima(self):
        if esprima is None:
            self.skipTest("esprima 없음")
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


class DayPageMobileDatePickerTest(unittest.TestCase):
    def test_date_input_is_directly_tappable_overlay_on_the_label(self):
        rule = _rule(STYLE, '.day-picker input[type="date"] {')
        self.assertIn("position: absolute;", rule)
        self.assertIn("inset: 0;", rule)
        self.assertIn("width: 100%;", rule)
        self.assertIn("height: 100%;", rule)
        self.assertIn("opacity: 0;", rule)
        self.assertIn("font-size: 16px;", rule)   # iOS 자동 확대 방지
        self.assertIn("pointer-events: auto;", rule)
        self.assertIn("z-index: 2;", rule)
        self.assertNotIn("pointer-events: none", rule)
        self.assertNotIn(".day-picker.fallback", STYLE)
        self.assertIn(".day-picker { position: relative;", STYLE)

    def test_markup_wires_change_and_tap_handlers(self):
        body = _body_markup(_render(True))
        tab = _tab_day_markup(body)
        m = re.search(r'<input[^>]*id="dayPicker"[^>]*>', tab)
        self.assertIsNotNone(m)
        tag = m.group(0)
        self.assertIn('type="date"', tag)
        self.assertIn('onchange="openDayPage(this.value)"', tag)
        self.assertIn('onclick="dayPickerTap(this)"', tag)
        self.assertNotIn("tabindex=\"-1\"", tag)
        self.assertNotIn("fallback", tag)
        self.assertIn('id="dayTitle"', tab)
        self.assertIn('id="dayTitleBtn"', tab)

    def test_open_day_page_syncs_picker_value_to_current_date(self):
        fn = _fn("openDayPage")
        self.assertIn("document.getElementById('dayPicker').value = date;", fn)
        self.assertIn("document.getElementById('dayTitle').textContent =", fn)

    def test_day_picker_tap_only_calls_showpicker_on_fine_pointer(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        ctx = quickjs.Context()
        ctx.eval("""
            var __calls = 0;
            var __fine = true;
            var window = { matchMedia: function (q) { return { matches: __fine && q === '(pointer: fine)' }; } };
            function makeInput() { return { showPicker: function () { __calls += 1; } }; }
        """ + _fn("dayPickerTap"))
        # 모바일(거친 포인터): 직접 탭이 입력칸에 닿아 네이티브 선택기가 열리므로 JS 는 개입하지 않음
        ctx.eval("__fine = false; __calls = 0; dayPickerTap(makeInput());")
        self.assertEqual(ctx.eval("__calls"), 0)
        # 데스크톱(정밀 포인터): 클릭만으로 달력 팝업을 열도록 showPicker 호출
        ctx.eval("__fine = true; __calls = 0; dayPickerTap(makeInput());")
        self.assertEqual(ctx.eval("__calls"), 1)
        # showPicker 가 없는 기기는 조용히 넘어감
        ctx.eval("__calls = 0; dayPickerTap({}); dayPickerTap(null);")
        self.assertEqual(ctx.eval("__calls"), 0)


class DayCombinedCardScriptTest(unittest.TestCase):
    HARNESS = r"""
var __els = {};
function __el(id) { if (!__els[id]) __els[id] = { innerHTML: '', textContent: '', hidden: false, style: { display: '' } }; return __els[id]; }
var document = { getElementById: function (id) { return __el(id); } };
function escapeHtml(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function renderPostThumbnail() { return ''; }
var photoState = { admin: false };
var dayState = { posts: [], postShown: 0, links: [], postsLoaded: true, linksLoaded: true, postsError: false, linksError: false };
"""

    def setUp(self):
        if quickjs is None:
            self.skipTest("quickjs 없음")
        self.ctx = quickjs.Context()
        self.ctx.eval("\n".join([
            self.HARNESS,
            _fn("dayNormUrl"), _fn("dayNormTitle"), _fn("splitDayLinkItems"),
            _fn("dayPostHtml"), _fn("dayLinkSafeUrl"), _fn("dayLinkHtml"),
            _fn("updateDayPostMore"), _fn("updateDayEmptyState"), _fn("renderDayCombined"),
            "var DAY_POSTS_PAGE = 5;", _fn("dayMailHtml"), _fn("renderDayMails"), _fn("showAllDayMails"), _fn("clearDayMails"),
        ]))

    def test_split_day_link_items_dedupes_by_url_or_title(self):
        js = """
        splitDayLinkItems(
          [{ id: 1, title: '부산 여행 후기', url: 'https://blog.naver.com/a/1' },
           { id: 2, title: '주말 일상', url: 'https://blog.naver.com/a/2' }],
          [{ post_id: 1, title: '다른 제목', url: 'http://www.blog.naver.com/a/1/?foo=1#x' },
           { post_id: 2, title: '  주말   일상 ', url: 'https://other.example/xx' },
           { post_id: 3, title: '새 연결 글', url: 'https://blog.naver.com/a/3' },
           { post_id: 3, title: '새 연결 글', url: 'https://blog.naver.com/a/3' }]
        ).map(function (it) { return it.post_id; })
        """
        js = "JSON.stringify(" + js + ")"
        self.assertEqual(self.ctx.eval(js), "[3]")   # 중복('새 연결 글')도 한 번만

    def test_badges_mark_written_and_linked_items(self):
        post_html = self.ctx.eval("dayPostHtml({ title: '쓴 글', url: 'https://x/1', platform: 'NaverBlog', media_name: 'blog' })")
        self.assertIn('class="day-kind-badge day-kind-written">작성</span>', post_html)
        link_html = self.ctx.eval("dayLinkHtml({ post_id: 7, title: '연결 글', url: 'https://x/2', published_at: '2026-12-01T10:00:00+09:00', source: 'manual', match_count: 0 })")
        self.assertIn('class="day-kind-badge day-kind-link">링크</span>', link_html)
        self.assertIn('작성: 2026-12-01', link_html)
        self.assertIn('수동 연결', link_html)
        self.assertIn('class="day-linked-post"', link_html)

    def test_combined_count_and_single_empty_line(self):
        # 둘 다 비면 빈 문구 한 줄 표시
        self.ctx.eval("dayState.posts = []; dayState.links = []; dayState.postsLoaded = true; dayState.linksLoaded = true; renderDayCombined();")
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), False)
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').style.display"), "")
        self.assertEqual(self.ctx.eval("__el('dayPostCount').textContent"), "")
        # 아직 한쪽만 불러왔으면 빈 문구를 띄우지 않음
        self.ctx.eval("dayState.linksLoaded = false; updateDayEmptyState();")
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), True)
        # 쓴 글 1 + 중복 아닌 연결 글 1 = 합계 2개, 중복 연결 글은 안 보임
        self.ctx.eval("""
          dayState.posts = [{ title: '쓴 글', url: 'https://x/1', platform: 'NaverBlog', media_name: 'blog' }];
          dayState.links = [{ post_id: 1, title: '쓴 글', url: 'https://x/1', source: 'manual' },
                            { post_id: 2, title: '연결 글', url: 'https://x/2', source: 'manual' }];
          dayState.postShown = 5; dayState.postsLoaded = true; dayState.linksLoaded = true;
          renderDayCombined();
        """)
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), True)
        self.assertEqual(self.ctx.eval("__el('dayPostCount').textContent"), "2개")
        self.assertEqual(self.ctx.eval("__el('dayPosts').innerHTML").count('day-post'), 1)
        self.assertEqual(self.ctx.eval("__el('dayBlogLinks').innerHTML").count('day-linked-post'), 1)
        self.assertIn("연결 글", self.ctx.eval("__el('dayBlogLinks').innerHTML"))
        # 불러오기 오류가 있으면 빈 문구를 띄우지 않음
        self.ctx.eval("dayState.posts = []; dayState.links = []; dayState.postsError = true; updateDayEmptyState();")
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), True)

    def test_mails_are_listed_counted_and_cleared(self):
        self.ctx.eval("""
          dayState.mailToken = 0;
          dayState.mails = [];
          for (var i = 0; i < 7; i++) dayState.mails.push({ id: 'm' + i, subject: '<b>점심</b>', date: '2009-07-07 15:49',
            folder: i ? '받은메일함' : '보낸메일함', from_name: '김보라', to_text: '이순신', attachments: 1 });
          renderDayCombined();
        """)
        html = self.ctx.eval("__el('dayMails').innerHTML")
        self.assertEqual(html.count('data-mail-id='), 5)
        self.assertIn("&lt;b&gt;점심", html)
        self.assertIn("15:49 · → 이순신 · 📎 1", html)
        self.assertIn("15:49 · 김보라", html)
        self.assertEqual(self.ctx.eval("__el('dayPostCount').textContent"), "7개")
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), True)
        self.assertIn("2개 더", self.ctx.eval("__el('dayMailMore').textContent"))
        self.ctx.eval("showAllDayMails();")
        self.assertEqual(self.ctx.eval("__el('dayMails').innerHTML").count('data-mail-id='), 7)
        # 관리자에서 내려오면 메일이 화면과 상태에서 모두 사라집니다
        self.ctx.eval("clearDayMails();")
        self.assertEqual(self.ctx.eval("__el('dayMails').innerHTML"), "")
        self.assertEqual(self.ctx.eval("dayState.mails.length"), 0)
        self.assertEqual(self.ctx.eval("__el('dayPostEmpty').hidden"), False)


if __name__ == "__main__":
    unittest.main()
