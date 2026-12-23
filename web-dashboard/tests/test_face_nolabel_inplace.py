#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🚷 인물 라벨링 '라벨링 안 함' 제자리(in-place) 갱신 회귀 테스트

- 인물 라벨링 화면에서 🚷 라벨링 안 함(미분류 그룹 카드 · 등록된 사람 카드 · 되돌리기)을 누를 때
  목록 전체를 다시 불러오지(loadFaceStatus/loadFaceClusters/loadFacePeople/reloadPhotos) 않고
  그 카드 한 장만 DOM 에서 빼고 숫자·내부 캐시만 제자리에서 맞추는지 검증합니다.
- quickjs 로 대시보드 스크립트의 실제 함수를 실행해
  ① 전체 reload 미호출 ② DOM/카운트 제자리 업데이트 ③ 마지막 카드면 빈 상태 안내
  ④ 되돌리기(미분류 그룹 / 등록된 사람 복귀) ⑤ 실패 시 카드 유지·버튼 원복·오류 알림
  ⑥ 숨기기 공통 경로까지 확인합니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_nolabel_inplace.py' -v
"""

import json
import re
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

try:
    import quickjs  # noqa: E402
except ImportError:  # pragma: no cover
    quickjs = None


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


def _const(name):
    m = re.search(rf"  const {name} = .*?;\n", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"const {name} 를 찾지 못했습니다")
    return m.group(0).strip()


FUNCS = [
    "renderFaceStatus", "faceClusterEmptyHtml", "facePeopleEmptyHtml",
    "faceClusterCardHtml", "facePersonCardHtml", "faceThumbsHtml", "faceCropUrl",
    "faceAsideItemHtml", "renderFaceAside",
    "faceRemoveCardInPlace", "faceSyncEmpty", "faceUpdateClusterMeta", "faceUpdatePeopleMeta",
    "faceUpdateAside", "faceAppendAsideItem", "faceApplyStatDelta",
    "faceClusterPhotoCount", "faceSortClusters", "faceSortPeople",
    "faceInsertClusterCard", "faceInsertPersonCard",
    "faceApplyClusterNoLabel", "faceApplyPersonNoLabel", "faceApplyPersonHidden",
    "sendFaceChange", "facePersonInfo", "setFacePersonHidden", "setFacePersonNoLabel",
    "excludeFaceCluster",
]

PRELUDE = r"""
var window = {};
var reloadCalls = [];
function loadFaceStatus() { reloadCalls.push('status'); }
function loadFaceClusters() { reloadCalls.push('clusters'); }
function loadFacePeople() { reloadCalls.push('people'); }
function reloadPhotos() { reloadCalls.push('photos'); }
function loadPhotoFacets() { reloadCalls.push('facets'); }
var alerts = [];
function alert(m) { alerts.push(String(m)); }
function confirm(m) { return true; }
var adminCalls = [];
var adminReply = { resp: { ok: true, status: 200 }, data: {} };
function adminSend(url, opts, why) { adminCalls.push({ url: url, opts: opts, why: why }); return adminReply; }
var timers = [];
function setTimeout(fn, ms) { timers.push(ms); fn(); return timers.length; }
var escapeHtml = function (s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; });
};

function FakeEl(id, classes, dataset) {
  this.id = id || '';
  this._classes = (classes || []).slice();
  this.dataset = dataset || {};
  this.children = [];
  this.parentNode = null;
  this.textContent = '';
  this.title = '';
  this.hidden = false;
  this.disabled = false;
  this.scrollTop = 0;
  this.className = '';
  this._innerHTML = '';
  this.htmlWrites = 0;
  this.inserted = [];
  var self = this;
  this.classList = {
    add: function (c) { if (self._classes.indexOf(c) < 0) self._classes.push(c); },
    remove: function (c) { var i = self._classes.indexOf(c); if (i >= 0) self._classes.splice(i, 1); },
    contains: function (c) { return self._classes.indexOf(c) >= 0; },
    toggle: function (c, on) {
      if (on === undefined) on = !this.contains(c);
      if (on) this.add(c); else this.remove(c);
      return on;
    }
  };
}
FakeEl.prototype.appendChild = function (ch) { ch.parentNode = this; this.children.push(ch); return ch; };
FakeEl.prototype.removeChild = function (ch) {
  var i = this.children.indexOf(ch);
  if (i >= 0) this.children.splice(i, 1);
  ch.parentNode = null;
  return ch;
};
FakeEl.prototype.insertBeforeEl = function (ch, ref) {
  var i = this.children.indexOf(ref);
  ch.parentNode = this;
  if (i < 0) this.children.push(ch); else this.children.splice(i, 0, ch);
  return ch;
};
FakeEl.prototype.remove = function () { if (this.parentNode) this.parentNode.removeChild(this); };
FakeEl.prototype.matchesSel = function (sel) {
  var m = /^\.([A-Za-z0-9_-]+)(?:\[data-([A-Za-z0-9_-]+)="([^"]*)"\])?$/.exec(sel);
  if (!m) return false;
  if (this._classes.indexOf(m[1]) < 0) return false;
  if (m[2] && String(this.dataset[m[2]]) !== m[3]) return false;
  return true;
};
FakeEl.prototype.querySelector = function (sel) {
  for (var i = 0; i < this.children.length; i++) {
    var ch = this.children[i];
    if (ch.matchesSel(sel)) return ch;
    var deep = ch.querySelector(sel);
    if (deep) return deep;
  }
  return null;
};
FakeEl.prototype.querySelectorAll = function (sel) {
  var out = [];
  for (var i = 0; i < this.children.length; i++) {
    if (this.children[i].matchesSel(sel)) out.push(this.children[i]);
  }
  return out;
};
FakeEl.prototype.insertAdjacentHTML = function (pos, html) {
  var logEl = (pos === 'beforebegin' && this.parentNode) ? this.parentNode : this;
  logEl.inserted.push({ pos: pos, html: html });
  var ch = null;
  var mc = /data-cluster="(\d+)"/.exec(html);
  var mp = /data-person="(\d+)"/.exec(html);
  if (html.indexOf('photo-faces-card') >= 0 && mc) ch = new FakeEl('', ['photo-faces-card'], { cluster: mc[1] });
  else if (html.indexOf('photo-faces-person') >= 0 && mp) ch = new FakeEl('', ['photo-faces-person'], { person: mp[1] });
  else if (html.indexOf('photo-faces-empty') >= 0) ch = new FakeEl('', ['photo-faces-empty'], {});
  if (pos === 'beforeend' && ch) this.appendChild(ch);
  else if (pos === 'beforebegin' && ch && this.parentNode) this.parentNode.insertBeforeEl(ch, this);
};
Object.defineProperty(FakeEl.prototype, 'innerHTML', {
  get: function () { return this._innerHTML; },
  set: function (v) { this._innerHTML = String(v); this.htmlWrites += 1; this.children = []; }
});

var elements = {};
function mkEl(id, classes, dataset) {
  var el = new FakeEl(id, classes, dataset);
  elements[id] = el;
  return el;
}
var document = {
  getElementById: function (id) { return elements[id] || null; },
  querySelector: function (sel) {
    var sp = sel.indexOf(' ');
    if (sp < 0) {
      if (sel.charAt(0) === '#') return elements[sel.slice(1)] || null;
      return null;
    }
    var rootSel = sel.slice(0, sp);
    var rest = sel.slice(sp + 1);
    var root = rootSel.charAt(0) === '#' ? (elements[rootSel.slice(1)] || null) : null;
    return root ? root.querySelector(rest) : null;
  },
  querySelectorAll: function (sel) { return []; }
};

var faceState;
function buildFaceState() {
  faceState = {
    busy: false,
    status: { face_count: 12, labeled_count: 4, unassigned_count: 8, people_count: 2, cluster_count: 2,
      remote_engine: { reachable: false, local_fallback_available: false }, scan: null },
    clusters: [
      { cluster_id: 7, count: 3, photo_count: 3, face_count: 4, sample_face_ids: [101, 102] },
      { cluster_id: 8, count: 2, photo_count: 2, face_count: 2, sample_face_ids: [201] }
    ],
    clustersLoaded: true,
    people: [
      { id: 5, person_id: 5, name: 'Ann', count: 2, photo_count: 2, face_count: 2, sample_face_ids: [501] },
      { id: 6, person_id: 6, name: 'Bob', count: 1, photo_count: 1, face_count: 1, sample_face_ids: [601] }
    ],
    hiddenPeople: [], noLabelPeople: [], peopleLoaded: true,
    scan: null, scanWasRunning: false, scanTimer: null, scanPolling: false, clusterNotice: null, scanError: null
  };
}

function setupWorld() {
  buildFaceState();
  elements = {};
  reloadCalls = []; alerts = []; adminCalls = []; timers = [];
  adminReply = { resp: { ok: true, status: 200 }, data: {} };
  mkEl('photoFacesStatus'); mkEl('photoFacesCount');
  var eng = mkEl('photoFacesEngine'); eng.hidden = true;
  var clusters = mkEl('photoFaceClusters');
  clusters.appendChild(new FakeEl('', ['photo-faces-card'], { cluster: '7' }));
  clusters.appendChild(new FakeEl('', ['photo-faces-card'], { cluster: '8' }));
  clusters.scrollTop = 37;
  mkEl('photoFaceClustersMeta').textContent = '2개 그룹';
  var people = mkEl('photoFacePeople');
  people.appendChild(new FakeEl('', ['photo-faces-person'], { person: '5' }));
  people.appendChild(new FakeEl('', ['photo-faces-person'], { person: '6' }));
  mkEl('photoFacePeopleMeta').textContent = '2명';
  mkEl('photoFaceHiddenBox').hidden = true;
  mkEl('photoFaceHiddenCount'); mkEl('photoFaceHidden');
  mkEl('photoFaceNoLabelBox').hidden = true;
  mkEl('photoFaceNoLabelCount'); mkEl('photoFaceNoLabel');
}
"""


class FaceNoLabelInplaceTemplateTest(unittest.TestCase):
    """템플릿 배선: 라벨링 안 함은 전체 리로드 대신 제자리 갱신 함수로 연결된다."""

    def test_send_face_change_does_not_reload_whole_lists(self):
        body = _fn("sendFaceChange")
        for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople",
                          "reloadPhotos", "loadPhotoFacets", "불러오는 중"):
            self.assertNotIn(forbidden, body, forbidden)
        self.assertIn("btn.disabled = true", body)
        self.assertIn("if (btn) btn.disabled = false", body)
        self.assertIn("alert('❌ ' + e.message)", body)
        self.assertIn("if (onDone) onDone(data || {})", body)
        self.assertIn("async function sendFaceChange(btn, url, method, body, why, onDone)", body)

    def test_nolabel_handlers_pass_inplace_callbacks(self):
        cluster = _fn("excludeFaceCluster")
        self.assertIn("/api/faces/clusters/${cid}/no-label", cluster)
        self.assertIn("faceApplyClusterNoLabel(cid, data)", cluster)
        person = _fn("setFacePersonNoLabel")
        self.assertIn("{ no_label: noLabel }", person)
        self.assertIn("faceApplyPersonNoLabel(pid, noLabel, data)", person)
        hidden = _fn("setFacePersonHidden")
        self.assertIn("{ hidden }", hidden)
        self.assertIn("faceApplyPersonHidden(pid, hidden, data)", hidden)
        for fn in ("excludeFaceCluster", "setFacePersonNoLabel", "setFacePersonHidden"):
            self.assertNotIn("loadFace", _fn(fn), fn)

    def test_cluster_and_person_cards_still_have_nolabel_buttons(self):
        cluster = _fn("faceClusterCardHtml")
        self.assertIn("excludeFaceCluster(this, ${cid})", cluster)
        self.assertIn("🚷 라벨링 안 함", cluster)
        person = _fn("facePersonCardHtml")
        self.assertIn("setFacePersonNoLabel(this, ${pid}, true)", person)
        self.assertIn("🚷 라벨링 안 함", person)
        aside = _fn("faceAsideItemHtml")
        self.assertIn("${action}(this, ${pid}, false)", aside)

    def test_inplace_helpers_do_not_reload_and_css_has_leaving_transition(self):
        for name in ("faceApplyClusterNoLabel", "faceApplyPersonNoLabel", "faceApplyPersonHidden",
                     "faceRemoveCardInPlace", "faceAppendAsideItem", "faceInsertClusterCard",
                     "faceInsertPersonCard", "faceApplyStatDelta"):
            src = _fn(name)
            for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople", "reloadPhotos"):
                self.assertNotIn(forbidden, src, f"{name}: {forbidden}")
        # 목록 innerHTML 은 '남은 카드가 0장'일 때(faceSyncEmpty)만 건드립니다
        for name in ("faceApplyClusterNoLabel", "faceApplyPersonNoLabel", "faceApplyPersonHidden"):
            self.assertNotIn("innerHTML", _fn(name), name)
        self.assertIn("faceSyncEmpty('photoFaceClusters')", _fn("faceApplyClusterNoLabel"))
        self.assertIn("faceSyncEmpty('photoFacePeople')", _fn("faceApplyPersonNoLabel"))
        self.assertIn("opacity: 0; transform: scale(.96); pointer-events: none;", TEMPLATE)
        self.assertIn(".photo-faces-card.face-card-leaving, .photo-faces-person.face-card-leaving", TEMPLATE)
        self.assertIn("transition: opacity .16s ease, transform .16s ease;", TEMPLATE)
        self.assertIn(".photo-faces-person button.mini:disabled", TEMPLATE)
        self.assertIn("const FACE_CARD_LEAVE_MS = 160;", TEMPLATE)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class FaceNoLabelInplaceQuickjsTest(unittest.TestCase):
    """quickjs: 실제 대시보드 함수로 제자리 갱신·실패 원복을 실행해 확인."""

    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(_const("FACE_CARD_LEAVE_MS"))
        ctx.eval(_const("FACE_ASIDE_CFG"))
        ctx.eval(PRELUDE)
        for name in FUNCS:
            ctx.eval(_fn(name))
        return ctx

    @staticmethod
    def _run(ctx, js):
        ctx.eval(js)
        while ctx.execute_pending_job():
            pass
        return json.loads(ctx.eval("JSON.stringify(window_snapshot())"))

    SNAPSHOT = r"""
function window_snapshot() {
  var es = elements;
  return {
    reloadCalls: reloadCalls,
    alerts: alerts,
    adminCalls: adminCalls.map(function (c) { return c.url; }),
    adminBodies: adminCalls.map(function (c) { return c.opts && c.opts.body ? c.opts.body : ''; }),
    timers: timers,
    clusters: faceState.clusters.map(function (c) { return c.cluster_id; }),
    people: faceState.people.map(function (p) { return p.id; }),
    hiddenPeople: faceState.hiddenPeople.map(function (p) { return p.id; }),
    noLabelPeople: faceState.noLabelPeople.map(function (p) { return { id: p.id, name: p.name, count: p.count, face_count: p.face_count, sample_face_ids: p.sample_face_ids }; }),
    status: { face_count: faceState.status.face_count, labeled_count: faceState.status.labeled_count,
      unassigned_count: faceState.status.unassigned_count, people_count: faceState.status.people_count,
      cluster_count: faceState.status.cluster_count },
    statusText: es.photoFacesStatus.textContent,
    countText: es.photoFacesCount.textContent,
    clusterMeta: es.photoFaceClustersMeta.textContent,
    clusterChildren: es.photoFaceClusters.children.map(function (c) { return c.dataset.cluster; }),
    clusterHtmlWrites: es.photoFaceClusters.htmlWrites,
    clusterInner: es.photoFaceClusters.innerHTML,
    clusterScroll: es.photoFaceClusters.scrollTop,
    clusterInserted: es.photoFaceClusters.inserted,
    peopleMeta: es.photoFacePeopleMeta.textContent,
    peopleChildren: es.photoFacePeople.children.map(function (c) { return c.dataset.person; }),
    peopleHtmlWrites: es.photoFacePeople.htmlWrites,
    peopleInner: es.photoFacePeople.innerHTML,
    peopleInserted: es.photoFacePeople.inserted,
    hiddenBoxHidden: es.photoFaceHiddenBox.hidden,
    hiddenCount: es.photoFaceHiddenCount.textContent,
    hiddenChildren: es.photoFaceHidden.children.length,
    hiddenInserted: es.photoFaceHidden.inserted,
    noLabelBoxHidden: es.photoFaceNoLabelBox.hidden,
    noLabelCount: es.photoFaceNoLabelCount.textContent,
    noLabelChildren: es.photoFaceNoLabel.children.length,
    noLabelInserted: es.photoFaceNoLabel.inserted,
  };
}
"""

    def test_cluster_nolabel_updates_in_place_without_any_reload(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 42, no_label: true, updated: 4, photo_count: 3 } };
var btn7 = new FakeEl();
excludeFaceCluster(btn7, 7);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/clusters/7/no-label"])
        # 캐시 배열: 그룹 하나만 빠지고 '라벨링 안 하는 사람' 이 생김
        self.assertEqual(out["clusters"], [8])
        self.assertEqual(len(out["noLabelPeople"]), 1)
        nl = out["noLabelPeople"][0]
        self.assertEqual((nl["id"], nl["name"], nl["count"], nl["face_count"]), (42, "라벨링 안 함 #42", 3, 4))
        self.assertEqual(nl["sample_face_ids"], [101, 102])
        # DOM: 그 카드만 사라지고 목록 innerHTML 은 다시 쓰지 않음 · 스크롤 유지
        self.assertEqual(out["clusterChildren"], ["8"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["clusterScroll"], 37)
        self.assertEqual(out["clusterMeta"], "1개 그룹")
        # 숫자(상태 막대 · 미분류) 제자리 갱신: 그룹 −1 · 미분류 얼굴 −4 · 분류함 +4
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 8, "unassigned_count": 4,
                                         "people_count": 2, "cluster_count": 1})
        self.assertIn("분류함 8개", out["statusText"])
        self.assertIn("미분류 그룹 1개", out["statusText"])
        self.assertIn("등록 인물 2명", out["statusText"])
        self.assertEqual(out["countText"], "· 미분류 4개")
        # '라벨링 안 하는 사람' 접이식 목록에 한 줄 추가
        self.assertFalse(out["noLabelBoxHidden"])
        self.assertEqual(out["noLabelCount"], "1명")
        self.assertEqual(out["noLabelChildren"], 1)
        self.assertEqual(out["noLabelInserted"][0]["pos"], "beforeend")
        self.assertIn("라벨링 안 함 #42", out["noLabelInserted"][0]["html"])
        self.assertIn("setFacePersonNoLabel(this, 42, false)", out["noLabelInserted"][0]["html"])

    def test_cluster_nolabel_last_card_shows_empty_state(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
faceState.clusters = [faceState.clusters[0]];
faceState.status.cluster_count = 1;
elements.photoFaceClusters.children = [elements.photoFaceClusters.children[0]];
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 42, no_label: true, updated: 4, photo_count: 3 } };
excludeFaceCluster(new FakeEl(), 7);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["clusters"], [])
        self.assertEqual(out["clusterChildren"], [])
        self.assertEqual(out["clusterHtmlWrites"], 1)
        self.assertIn("photo-faces-empty", out["clusterInner"])
        self.assertIn("이름 없는 얼굴 그룹이 없습니다", out["clusterInner"])
        self.assertEqual(out["clusterMeta"], "")

    def test_person_nolabel_moves_card_to_aside_in_place(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 5, no_label: true, cluster_id: null, photo_count: 2 } };
setFacePersonNoLabel(new FakeEl(), 5, true);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/people/5"])
        self.assertIn('"no_label":true', out["adminBodies"][0])
        self.assertEqual(out["people"], [6])
        self.assertEqual([p["id"] for p in out["noLabelPeople"]], [5])
        self.assertEqual(out["peopleChildren"], ["6"])
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["peopleMeta"], "1명")
        self.assertFalse(out["noLabelBoxHidden"])
        self.assertEqual(out["noLabelCount"], "1명")
        self.assertEqual(out["noLabelChildren"], 1)
        self.assertIn("Ann", out["noLabelInserted"][0]["html"])
        # 등록 인물 −1 (사진·라벨 숫자는 그대로)
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 4, "unassigned_count": 8,
                                         "people_count": 1, "cluster_count": 2})
        self.assertIn("등록 인물 1명", out["statusText"])

    def test_person_nolabel_failure_restores_button_and_keeps_card(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
adminReply = { resp: { ok: false, status: 500 }, data: { error: '서버 오류' } };
window.btnFail = new FakeEl();
window.onDoneCalled = false;
sendFaceChange(window.btnFail, '/api/faces/people/5', 'PATCH', { no_label: true }, 'why',
  function (data) { window.onDoneCalled = true; faceApplyPersonNoLabel(5, true, data); });
""")
        snap = json.loads(ctx.eval("JSON.stringify({ disabled: window.btnFail.disabled, onDone: window.onDoneCalled })"))
        self.assertEqual(out["reloadCalls"], [])
        self.assertFalse(snap["onDone"])
        self.assertFalse(snap["disabled"])              # 실패 → 버튼 원복
        self.assertEqual(out["alerts"], ["❌ 서버 오류"])
        # 카드·캐시·숫자는 그대로
        self.assertEqual(out["people"], [5, 6])
        self.assertEqual(out["peopleChildren"], ["5", "6"])
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["status"]["people_count"], 2)

    def test_cluster_nolabel_failure_keeps_cluster_and_restores_button(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
adminReply = { resp: { ok: false, status: 404 }, data: { error: '해당 얼굴 그룹이 없습니다' } };
window.btnC = new FakeEl();
window.onDoneCalled = false;
sendFaceChange(window.btnC, '/api/faces/clusters/7/no-label', 'POST', {}, 'why',
  function (data) { window.onDoneCalled = true; faceApplyClusterNoLabel(7, data); });
""")
        snap = json.loads(ctx.eval("JSON.stringify({ disabled: window.btnC.disabled, onDone: window.onDoneCalled })"))
        self.assertEqual(out["reloadCalls"], [])
        self.assertFalse(snap["onDone"])
        self.assertFalse(snap["disabled"])
        self.assertEqual(out["alerts"], ["❌ 해당 얼굴 그룹이 없습니다"])
        self.assertEqual(out["clusters"], [7, 8])
        self.assertEqual(out["clusterChildren"], ["7", "8"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["status"]["cluster_count"], 2)
        self.assertEqual(out["status"]["unassigned_count"], 8)

    def test_revert_placeholder_nolabel_creates_cluster_card_in_place(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
faceState.clusters = [faceState.clusters[1]];
elements.photoFaceClusters.children = [elements.photoFaceClusters.children[1]];
elements.photoFaceClustersMeta.textContent = '1개 그룹';
faceState.noLabelPeople = [{ id: 42, person_id: 42, name: '라벨링 안 함 #42', count: 3, photo_count: 3,
  face_count: 4, sample_face_ids: [101, 102] }];
faceState.status.cluster_count = 1;
faceState.status.unassigned_count = 4;
faceState.status.labeled_count = 8;
elements.photoFaceNoLabelBox.hidden = false;
elements.photoFaceNoLabelCount.textContent = '1명';
elements.photoFaceNoLabel.insertAdjacentHTML('beforeend', '<div class="photo-faces-person" data-person="42"></div>');
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 42, no_label: false, cluster_id: 9, photo_count: 3 } };
setFacePersonNoLabel(new FakeEl(), 42, false);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["noLabelPeople"], [])
        self.assertTrue(out["noLabelBoxHidden"])
        self.assertEqual(out["noLabelCount"], "0명")
        self.assertEqual(out["noLabelChildren"], 0)
        # 새 미분류 그룹이 사진 수 순서(3장 → 2장)에 맞게 앞에 들어감
        self.assertEqual(out["clusters"], [9, 8])
        self.assertEqual(out["clusterChildren"], ["9", "8"])
        self.assertEqual(out["clusterMeta"], "2개 그룹")
        self.assertEqual(out["clusterInserted"][0]["pos"], "beforebegin")
        self.assertIn('data-cluster="9"', out["clusterInserted"][0]["html"])
        # 미분류 그룹 +1 · 미분류 얼굴 +4 · 분류함 −4
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 4, "unassigned_count": 8,
                                         "people_count": 2, "cluster_count": 2})

    def test_revert_real_person_nolabel_restores_person_card_in_place(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
faceState.people = [faceState.people[1]];
faceState.noLabelPeople = [{ id: 5, person_id: 5, name: 'Ann', count: 2, photo_count: 2,
  face_count: 2, sample_face_ids: [501] }];
faceState.status.people_count = 1;
elements.photoFacePeople.children = [elements.photoFacePeople.children[1]];
elements.photoFacePeopleMeta.textContent = '1명';
elements.photoFaceNoLabelBox.hidden = false;
elements.photoFaceNoLabelCount.textContent = '1명';
elements.photoFaceNoLabel.insertAdjacentHTML('beforeend', '<div class="photo-faces-person" data-person="5"></div>');
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 5, no_label: false, cluster_id: null, photo_count: 2 } };
setFacePersonNoLabel(new FakeEl(), 5, false);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["noLabelPeople"], [])
        self.assertTrue(out["noLabelBoxHidden"])
        self.assertEqual(out["people"], [5, 6])
        self.assertEqual(out["peopleChildren"], ["5", "6"])
        self.assertEqual(out["peopleMeta"], "2명")
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["peopleInserted"][0]["pos"], "beforebegin")
        self.assertIn("Ann", out["peopleInserted"][0]["html"])
        self.assertEqual(out["status"]["people_count"], 2)

    def test_hidden_person_toggle_in_place_shares_handler(self):
        ctx = self._ctx()
        ctx.eval(self.SNAPSHOT)
        out = self._run(ctx, """
setupWorld();
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 6, name: 'Bob', hidden: true, photo_count: 1 } };
setFacePersonHidden(new FakeEl(), 6, true);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["people"], [5])
        self.assertEqual(out["hiddenPeople"], [6])
        self.assertEqual(out["peopleChildren"], ["5"])
        # append 후 hiddenBox hidden 해제 · count 1명
        self.assertFalse(out["hiddenBoxHidden"])
        self.assertEqual(out["hiddenCount"], "1명")
        self.assertEqual(out["hiddenChildren"], 1)
        self.assertEqual(out["status"]["people_count"], 1)


if __name__ == "__main__":
    unittest.main()
