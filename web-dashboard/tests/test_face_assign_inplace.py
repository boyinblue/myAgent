#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""✏️ 인물 라벨링 '이름 지정'(제자리 갱신) · 모달 개별 정정(제자리 제거) · 모바일 1열 카드 회귀 테스트

- 미분류 얼굴 그룹 카드에 이름을 붙일 때(assignFaceCluster) 목록 전체를 다시 불러오지
  (loadFaceStatus/loadFaceClusters/loadFacePeople/loadPhotoFacets/reloadPhotos) 않고
  ① 그 카드만 160ms 페이드로 제거 + faceState.clusters splice ② 상태 숫자·메타 즉시 갱신
  ③ 새 인물이면 #photoFacePeople 에 카드 1장을 순서 자리에 삽입 ④ 기존 인물이면 그 카드 장수만 갱신
  ⑤ 실패 시 버튼·입력칸 원복 + 오류 알림.
- 얼굴 확대 모달의 개별 정정(무시·제외·이동)도 그룹 전체를 받아 둔 경우에는 제자리 갱신,
  큰 그룹(500개 초과) 등은 기존처럼 새로 불러오기.
- 모바일(≤768px)에서는 미분류 얼굴 그룹 그리드가 한 줄에 1장(grid-template-columns: 1fr).
- 백엔드: assign/move 응답이 그 사람의 실제 합계(person_face_count/person_photo_count)를 함께 돌려줍니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_assign_inplace.py' -v
"""

import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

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


def _media_block(css, header):
    i = css.index(header)
    start = css.index("{", i)
    depth = 0
    for j in range(start, len(css)):
        if css[j] == "{":
            depth += 1
        elif css[j] == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1:j]
    raise AssertionError("media block not closed")


class FaceAssignInplaceTemplateTest(unittest.TestCase):
    """템플릿 배선: 이름 지정은 전체 리로드 대신 제자리 갱신 함수로 연결된다."""

    def test_assign_face_cluster_does_not_reload_whole_lists(self):
        body = _fn("assignFaceCluster")
        for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople",
                          "reloadPhotos", "loadPhotoFacets", "불러오는 중"):
            self.assertNotIn(forbidden, body, forbidden)
        self.assertIn("sendFaceChange(btn, '/api/faces/assign', 'POST', { cluster_id: cid, name }", body)
        self.assertIn("faceApplyClusterAssign(cid, data)", body)
        self.assertIn("card.querySelector('.photo-faces-assign button')", body)
        self.assertIn("if (input) input.disabled = true", body)
        self.assertIn("if (!ok && input) input.disabled = false", body)
        self.assertIn("alert('이름을 입력하세요.')", body)

    def test_inplace_assign_helpers_do_not_reload(self):
        for name in ("faceApplyClusterAssign", "faceSetPersonCount", "faceSetClusterCount"):
            src = _fn(name)
            for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople",
                              "reloadPhotos", "loadPhotoFacets", "innerHTML"):
                self.assertNotIn(forbidden, src, f"{name}: {forbidden}")
        body = _fn("faceApplyClusterAssign")
        self.assertIn("faceRemoveCardInPlace(card, () => faceSyncEmpty('photoFaceClusters'))", body)
        self.assertIn("faceUpdateClusterMeta()", body)
        self.assertIn("faceApplyStatDelta({ cluster_count: -1, unassigned_count: -moved, labeled_count: moved, people_count: created ? 1 : 0 })", body)
        self.assertIn("faceInsertPersonCard(person)", body)
        self.assertIn("faceSetPersonCount(pid,", body)
        self.assertIn("data.person_face_count", body)
        self.assertIn("data.person_photo_count", body)
        self.assertIn("data.person_id", body)
        self.assertIn("data.created", body)

    def test_person_count_helper_updates_card_texts(self):
        src = _fn("faceSetPersonCount")
        self.assertIn(".photo-faces-person-count", src)
        self.assertIn("`${photos.toLocaleString()}장`", src)
        self.assertIn("`전체 보기 (${photos.toLocaleString()}장)`", src)
        self.assertIn(".photo-faces-person[data-person=\"${id}\"]", src)

    def test_mobile_face_grid_single_column_at_768(self):
        style = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]
        # 데스크톱 다열(auto-fill)은 그대로 — 768px 블록 밖에 있습니다
        desktop_css = style[:style.index("@media (max-width: 768px) {")]
        self.assertIn(".photo-faces-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px; max-height: 460px; overflow-y: auto; }", desktop_css)
        # 모바일(≤768px) 블록: 한 줄에 1장
        mobile = _media_block(style, "@media (max-width: 768px) {")
        self.assertIn(".photo-faces-grid { grid-template-columns: 1fr; max-height: 60vh; gap: 10px; }", mobile)
        self.assertNotIn(".photo-faces-grid { grid-template-columns: 1fr 1fr", style)
        # 예전 2열을 쓰던 640px 블록은 이제 .photo-faces-grid 를 건드리지 않습니다
        m640 = _media_block(style, "@media (max-width: 640px) {\n      .face-group-grid")
        self.assertNotIn(".photo-faces-grid", m640)
        grid_mobile = mobile[mobile.index(".photo-faces-grid"):mobile.index(".photo-faces-card {")]
        self.assertNotIn("1fr 1fr", grid_mobile)
        # 모바일 터치 편의: 썸네일 확대 · 입력칸 16px(iOS 확대 방지) · 버튼 여유
        self.assertIn(".photo-faces-thumb { width: 56px; height: 56px; border-radius: 10px; }", mobile)
        self.assertIn(".photo-faces-assign input { font-size: 16px; padding: 8px 10px; }", mobile)
        self.assertIn(".photo-faces-assign button { font-size: 14px; padding: 8px 14px; }", mobile)
        self.assertIn(".photo-faces-nolabel { font-size: 13px; padding: 7px 12px; align-self: flex-start; }", mobile)

    def test_preview_action_removes_in_place_with_fallback(self):
        body = _fn("facePreviewAction")
        self.assertIn("const wasComplete = facePreview.total > 0 && facePreview.faces.length >= facePreview.total;", body)
        self.assertIn("faceApplyPreviewAction(pKind, pGid, face, remaining, kind, data || {})", body)
        self.assertIn("if (wasComplete)", body)
        self.assertIn("facePreview.total = remaining.length;", body)
        # 새로 불러오기는 큰 그룹(완전 목록을 못 받은 경우) 폴백에만 남아 있습니다
        self.assertIn("await Promise.all([loadFaceStatus(), loadFaceClusters(true), loadFacePeople(true)]);", body)
        self.assertLess(body.index("faceApplyPreviewAction(pKind"), body.index("await Promise.all([loadFaceStatus()"))
        for name in ("faceApplyPreviewAction", "faceRemoveFaceFromGroupModal"):
            src = _fn(name)
            for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople",
                              "reloadPhotos", "loadPhotoFacets"):
                self.assertNotIn(forbidden, src, f"{name}: {forbidden}")
        helper = _fn("faceApplyPreviewAction")
        self.assertIn("faceSetClusterCount(gid, faceCount, photoCount)", helper)
        self.assertIn("faceSetPersonCount(gid, faceCount, photoCount)", helper)
        self.assertIn("faceRemoveCardInPlace(card, () => faceSyncEmpty('photoFaceClusters'))", helper)
        self.assertIn("data.person_face_count", helper)
        self.assertIn("faceRemoveFaceFromGroupModal(pKind, gid, face)", helper)
        self.assertIn("facePreview.total = Number(data.total != null ? data.total : facePreview.faces.length) || 0;", TEMPLATE)
        # 그룹 전체 보기 모달(excludeFaceFromGroup)은 기존 동작 그대로 (test_face_group_full_view 가 지킵니다)
        excl = _fn("excludeFaceFromGroup")
        for needle in ("loadFaceStatus()", "loadFaceClusters(true)", "loadFacePeople(true)"):
            self.assertIn(needle, excl)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


FUNCS = [
    "renderFaceStatus", "faceClusterEmptyHtml", "facePeopleEmptyHtml",
    "faceClusterCardHtml", "facePersonCardHtml", "faceThumbsHtml", "faceCropUrl",
    "faceAsideItemHtml", "renderFaceAside",
    "faceRemoveCardInPlace", "faceSyncEmpty", "faceUpdateClusterMeta", "faceUpdatePeopleMeta",
    "faceUpdateAside", "faceAppendAsideItem", "faceApplyStatDelta",
    "faceClusterPhotoCount", "faceSortClusters", "faceSortPeople",
    "faceInsertClusterCard", "faceInsertPersonCard",
    "faceApplyClusterNoLabel", "faceApplyPersonNoLabel", "faceApplyPersonHidden",
    "faceSetPersonCount", "faceSetClusterCount", "facePersonInfo",
    "faceApplyClusterAssign",
    "faceApplyPreviewAction", "faceRemoveFaceFromGroupModal",
    "sendFaceChange", "assignFaceCluster", "facePreviewAction",
]

PRELUDE = r"""
var window = {};
var reloadCalls = [];
function loadFaceStatus() { reloadCalls.push('status'); }
function loadFaceClusters() { reloadCalls.push('clusters'); }
function loadFacePeople() { reloadCalls.push('people'); }
function reloadPhotos() { reloadCalls.push('photos'); }
function loadPhotoFacets() { reloadCalls.push('facets'); }
function reloadFaceGroupIfOpen() { reloadCalls.push('group'); }
function renderFacePreview() { window.previewRenders = (window.previewRenders || 0) + 1; }
function updateFacePreviewControls() {}
function facePreviewStatus(t, w) { window.previewStatuses = window.previewStatuses || []; window.previewStatuses.push(String(t || '')); }
function closeFacePreview() { window.previewCloses = (window.previewCloses || 0) + 1; facePreview.faces = []; facePreview.total = 0; }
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
var photoState = { initialized: true };

function FakeEl(id, classes, dataset) {
  this.id = id || '';
  this.tagName = 'div';
  this._classes = (classes || []).slice();
  this.dataset = dataset || {};
  this.children = [];
  this.parentNode = null;
  this.textContent = '';
  this.title = '';
  this.hidden = false;
  this.disabled = false;
  this.value = '';
  this.style = {};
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
  if (!sel || sel.indexOf(' ') >= 0) return false;
  var rest = sel;
  var m = /^([a-zA-Z][a-zA-Z0-9_-]*)/.exec(rest);
  if (m) {
    if (this.tagName.toLowerCase() !== m[1].toLowerCase()) return false;
    rest = rest.slice(m[0].length);
  }
  while (rest.length) {
    if (rest.charAt(0) === '.') {
      m = /^\.([A-Za-z0-9_-]+)/.exec(rest);
      if (!m) return false;
      if (this._classes.indexOf(m[1]) < 0) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.charAt(0) === '[') {
      m = /^\[data-([A-Za-z0-9_-]+)="([^"]*)"\]/.exec(rest);
      if (!m) return false;
      if (String(this.dataset[m[1]]) !== m[2]) return false;
      rest = rest.slice(m[0].length);
    } else {
      return false;
    }
  }
  return true;
};
FakeEl.prototype._descendants = function () {
  var out = [];
  (function walk(node) {
    for (var i = 0; i < node.children.length; i++) {
      out.push(node.children[i]);
      walk(node.children[i]);
    }
  })(this);
  return out;
};
FakeEl.prototype.querySelectorAll = function (sel) {
  var parts = String(sel).trim().split(/\s+/);
  var roots = [this];
  var last = [];
  for (var p = 0; p < parts.length; p++) {
    var found = [];
    for (var r = 0; r < roots.length; r++) {
      var pool = roots[r]._descendants();
      for (var i = 0; i < pool.length; i++) {
        if (pool[i].matchesSel(parts[p]) && found.indexOf(pool[i]) < 0) found.push(pool[i]);
      }
    }
    if (!found.length) return [];
    roots = found;
    last = found;
  }
  return last;
};
FakeEl.prototype.querySelector = function (sel) {
  var all = this.querySelectorAll(sel);
  return all.length ? all[0] : null;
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
    var s = String(sel).trim();
    var sp = s.indexOf(' ');
    if (sp >= 0 && s.charAt(0) === '#') {
      var root = elements[s.slice(1, sp)];
      return root ? root.querySelector(s.slice(sp + 1)) : null;
    }
    if (s.charAt(0) === '#' && sp < 0) return elements[s.slice(1)] || null;
    var ids = Object.keys(elements);
    for (var i = 0; i < ids.length; i++) {
      var el = elements[ids[i]];
      if (el.matchesSel(s)) return el;
      var deep = el.querySelector(s);
      if (deep) return deep;
    }
    return null;
  },
  querySelectorAll: function (sel) {
    var out = [];
    var ids = Object.keys(elements);
    for (var i = 0; i < ids.length; i++) {
      var el = elements[ids[i]];
      if (el.matchesSel(sel)) out.push(el);
      var deep = el.querySelectorAll(sel);
      for (var j = 0; j < deep.length; j++) if (out.indexOf(deep[j]) < 0) out.push(deep[j]);
    }
    return out;
  }
};

var faceState;
var facePreview;
var faceGroup;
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
      { id: 5, person_id: 5, name: 'Ann', count: 2, photo_count: 2, face_count: 2, sample_face_ids: [501], sample_face_id: 501 },
      { id: 6, person_id: 6, name: 'Bob', count: 1, photo_count: 1, face_count: 1, sample_face_ids: [601], sample_face_id: 601 }
    ],
    hiddenPeople: [], noLabelPeople: [], peopleLoaded: true,
    scan: null, scanWasRunning: false, scanTimer: null, scanPolling: false, clusterNotice: null, scanError: null
  };
}

function mkClusterCard(cid, photoCount, faceCount) {
  var card = new FakeEl('', ['photo-faces-card'], { cluster: String(cid) });
  var thumbs = new FakeEl('', ['photo-faces-thumbs'], {});
  var thumbBtn = new FakeEl('', ['photo-faces-thumb'], {});
  thumbBtn.tagName = 'button';
  thumbs.appendChild(thumbBtn);
  card.appendChild(thumbs);
  var countRow = new FakeEl('', ['photo-faces-count-row'], {});
  var cnt = new FakeEl('', ['photo-faces-count'], {});
  cnt.tagName = 'span';
  cnt.textContent = photoCount + '장' + (faceCount && faceCount !== photoCount ? ' · 얼굴 ' + faceCount + '개' : '');
  var full = new FakeEl('', ['photo-faces-full-btn'], {});
  full.tagName = 'button';
  full.textContent = '전체 보기 (' + photoCount + '장)';
  countRow.appendChild(cnt);
  countRow.appendChild(full);
  card.appendChild(countRow);
  var assign = new FakeEl('', ['photo-faces-assign'], {});
  var inp = new FakeEl('', [], {});
  inp.tagName = 'input';
  inp.value = '';
  var ab = new FakeEl('', [], {});
  ab.tagName = 'button';
  ab.disabled = false;
  ab.textContent = '이름 지정';
  assign.appendChild(inp);
  assign.appendChild(ab);
  card.appendChild(assign);
  var nl = new FakeEl('', ['photo-faces-nolabel'], {});
  nl.tagName = 'button';
  nl.textContent = '🚷 라벨링 안 함';
  card.appendChild(nl);
  return card;
}

function mkPersonCard(pid, name, count) {
  var card = new FakeEl('', ['photo-faces-person'], { person: String(pid), name: name });
  var cnt = new FakeEl('', ['photo-faces-person-count'], {});
  cnt.tagName = 'span';
  cnt.textContent = String(count) + '장';
  card.appendChild(cnt);
  var full = new FakeEl('', ['mini'], {});
  full.tagName = 'button';
  full.dataset.person = String(pid);
  full.textContent = '전체 보기 (' + count + '장)';
  card.appendChild(full);
  var ren = new FakeEl('', ['mini'], {});
  ren.tagName = 'button';
  ren.dataset.person = String(pid);
  ren.textContent = '이름 변경';
  card.appendChild(ren);
  var del = new FakeEl('', ['mini', 'danger'], {});
  del.tagName = 'button';
  del.dataset.person = String(pid);
  del.textContent = '삭제';
  card.appendChild(del);
  return card;
}

function setupWorld() {
  buildFaceState();
  elements = {};
  reloadCalls = []; alerts = []; adminCalls = []; timers = [];
  window.previewRenders = 0; window.previewStatuses = []; window.previewCloses = 0;
  adminReply = { resp: { ok: true, status: 200 }, data: {} };
  mkEl('photoFacesStatus'); mkEl('photoFacesCount');
  var eng = mkEl('photoFacesEngine'); eng.hidden = true;
  var clusters = mkEl('photoFaceClusters');
  clusters.appendChild(mkClusterCard(7, 3, 4));
  clusters.appendChild(mkClusterCard(8, 2, 2));
  clusters.scrollTop = 37;
  mkEl('photoFaceClustersMeta').textContent = '2개 그룹';
  var people = mkEl('photoFacePeople');
  people.appendChild(mkPersonCard(5, 'Ann', 2));
  people.appendChild(mkPersonCard(6, 'Bob', 1));
  mkEl('photoFacePeopleMeta').textContent = '2명';
  mkEl('photoFaceHiddenBox').hidden = true;
  mkEl('photoFaceHiddenCount'); mkEl('photoFaceHidden');
  mkEl('photoFaceNoLabelBox').hidden = true;
  mkEl('photoFaceNoLabelCount'); mkEl('photoFaceNoLabel');
  facePreview = { kind: 'cluster', groupId: 7, faces: [], total: 0, index: 0, mode: 'crop',
    token: 1, loading: false, pendingFaceId: null, people: [], busy: false, selectFaceId: null };
  faceGroup = { kind: null, id: null, label: '', faces: [], total: 0, photoCount: 0, loading: false, token: 1 };
}

function snapshot() {
  var es = elements;
  var clusterCards = es.photoFaceClusters.querySelectorAll('.photo-faces-card');
  var peopleCards = es.photoFacePeople.querySelectorAll('.photo-faces-person');
  return {
    reloadCalls: reloadCalls,
    alerts: alerts,
    adminCalls: adminCalls.map(function (c) { return c.url; }),
    adminBodies: adminCalls.map(function (c) { return c.opts && c.opts.body ? c.opts.body : ''; }),
    timers: timers,
    clusters: faceState.clusters.map(function (c) {
      return { cluster_id: c.cluster_id, count: c.count, photo_count: c.photo_count, face_count: c.face_count };
    }),
    people: faceState.people.map(function (p) {
      return { id: p.id, name: p.name, count: p.count, photo_count: p.photo_count, face_count: p.face_count,
        sample_face_id: p.sample_face_id, sample_face_ids: p.sample_face_ids };
    }),
    status: { face_count: faceState.status.face_count, labeled_count: faceState.status.labeled_count,
      unassigned_count: faceState.status.unassigned_count, people_count: faceState.status.people_count,
      cluster_count: faceState.status.cluster_count },
    statusText: es.photoFacesStatus.textContent,
    countText: es.photoFacesCount.textContent,
    clusterMeta: es.photoFaceClustersMeta.textContent,
    clusterChildren: clusterCards.map(function (c) { return c.dataset.cluster; }),
    clusterHtmlWrites: es.photoFaceClusters.htmlWrites,
    clusterInner: es.photoFaceClusters.innerHTML,
    clusterScroll: es.photoFaceClusters.scrollTop,
    clusterCardTexts: clusterCards.map(function (c) {
      var cnt = c.querySelector('.photo-faces-count');
      var full = c.querySelector('.photo-faces-full-btn');
      return { count: cnt ? cnt.textContent : '', full: full ? full.textContent : '' };
    }),
    peopleMeta: es.photoFacePeopleMeta.textContent,
    peopleChildren: peopleCards.map(function (c) { return c.dataset.person; }),
    peopleHtmlWrites: es.photoFacePeople.htmlWrites,
    peopleInserted: es.photoFacePeople.inserted,
    personCards: peopleCards.map(function (c) {
      var cnt = c.querySelector('.photo-faces-person-count');
      var full = c.querySelector('.mini');
      return { person: c.dataset.person, count: cnt ? cnt.textContent : '', full: full ? full.textContent : '' };
    }),
    previewRenders: window.previewRenders,
    previewStatuses: window.previewStatuses,
    previewCloses: window.previewCloses,
    previewFaces: facePreview.faces.map(function (f) { return Number(f.face_id); }),
    previewTotal: facePreview.total,
    previewIndex: facePreview.index,
    faceGroup: { kind: faceGroup.kind, id: faceGroup.id, faces: faceGroup.faces.map(function (f) { return Number(f.face_id); }),
      total: faceGroup.total, photoCount: faceGroup.photoCount },
  };
}
"""


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class FaceAssignInplaceQuickjsTest(unittest.TestCase):
    """quickjs: 실제 대시보드 함수로 이름 지정 · 모달 정정의 제자리 갱신과 실패 원복을 실행해 확인."""

    def _ctx(self):
        ctx = quickjs.Context()
        ctx.eval(_const("FACE_CARD_LEAVE_MS"))
        ctx.eval(_const("FACE_ASIDE_CFG"))
        ctx.eval(_const("FACE_GROUP_PAGE_SIZE"))
        ctx.eval(PRELUDE)
        for name in FUNCS:
            ctx.eval(_fn(name))
        return ctx

    @staticmethod
    def _run(ctx, js):
        ctx.eval(js)
        while ctx.execute_pending_job():
            pass
        return json.loads(ctx.eval("JSON.stringify(snapshot())"))

    def test_assign_new_person_removes_cluster_card_and_inserts_person_in_place(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
elements.photoFaceClusters.children[0].querySelector('input').value = '지민';
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 42, name: '지민', created: true,
    updated: 4, photo_count: 3, person_face_count: 4, person_photo_count: 3 } };
assignFaceCluster(7);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/assign"])
        self.assertIn('"cluster_id":7', out["adminBodies"][0])
        self.assertIn('"name":"지민"', out["adminBodies"][0])
        # 그룹 카드 한 장만 사라지고 목록 innerHTML·스크롤은 그대로
        self.assertEqual(out["clusters"], [{"cluster_id":8, "count":2, "photo_count":2, "face_count":2}])
        self.assertEqual(out["clusterChildren"], ["8"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["clusterScroll"], 37)
        self.assertEqual(out["clusterMeta"], "1개 그룹")
        self.assertEqual(out["timers"], [160])
        # 상태 막대·미분류 숫자 제자리 갱신 (새 인물이라 people_count +1)
        self.assertEqual(out["status"], {"face_count":12, "labeled_count":8, "unassigned_count":4,
                                         "people_count":3, "cluster_count":1})
        self.assertIn("분류함 8개", out["statusText"])
        self.assertIn("미분류 그룹 1개", out["statusText"])
        self.assertIn("등록 인물 3명", out["statusText"])
        self.assertEqual(out["countText"], "· 미분류 4개")
        # 새 사람 카드가 사진 수(3장 → 2장 → 1장) 순서 자리에 들어감
        self.assertEqual([p["id"] for p in out["people"]], [42, 5, 6])
        self.assertEqual(out["people"][0]["name"], "지민")
        self.assertEqual(out["people"][0]["photo_count"], 3)
        self.assertEqual(out["people"][0]["face_count"], 4)
        self.assertEqual(out["people"][0]["sample_face_id"], 101)
        self.assertEqual(out["peopleChildren"], ["42", "5", "6"])
        self.assertEqual(out["peopleMeta"], "3명")
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["peopleInserted"][0]["pos"], "beforebegin")
        html = out["peopleInserted"][0]["html"]
        self.assertIn('data-person="42"', html)
        self.assertIn("지민", html)
        self.assertIn("전체 보기 (3장)", html)

    def test_assign_existing_person_updates_card_count_only(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
faceState.clusters[0].face_count = 2;  // 8번 그룹(2장·얼굴 2개)에 'Ann' 이름 지정
elements.photoFaceClusters.children[1].querySelector('input').value = 'Ann';
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 5, name: 'Ann', created: false,
    updated: 2, photo_count: 2, person_face_count: 4, person_photo_count: 4 } };
assignFaceCluster(8);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["clusters"], [{"cluster_id":7, "count":3, "photo_count":3, "face_count":2}])
        self.assertEqual(out["clusterChildren"], ["7"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["clusterMeta"], "1개 그룹")
        # 사람 목록에는 새 카드가 붙지 않고, 기존 Ann 카드의 장수·캐시만 갱신
        self.assertEqual([p["id"] for p in out["people"]], [5, 6])
        self.assertEqual(out["people"][0]["photo_count"], 4)
        self.assertEqual(out["people"][0]["face_count"], 4)
        self.assertEqual(out["people"][0]["count"], 4)
        self.assertEqual(out["peopleChildren"], ["5", "6"])
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["peopleInserted"], [])
        self.assertEqual(out["peopleMeta"], "2명")
        ann = next(c for c in out["personCards"] if c["person"] == "5")
        bob = next(c for c in out["personCards"] if c["person"] == "6")
        self.assertEqual(ann["count"], "4장")
        self.assertEqual(ann["full"], "전체 보기 (4장)")
        self.assertEqual(bob["count"], "1장")
        # 등록 인물 수는 그대로, 미분류·분류함만 이동
        self.assertEqual(out["status"], {"face_count":12, "labeled_count":6, "unassigned_count":6,
                                         "people_count":2, "cluster_count":1})

    def test_assign_existing_person_without_card_skips_gracefully(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
elements.photoFaceClusters.children[0].querySelector('input').value = 'Ghost';
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 77, name: 'Ghost', created: false,
    updated: 4, photo_count: 3, person_face_count: 5, person_photo_count: 5 } };
assignFaceCluster(7);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["clusters"], [{"cluster_id":8, "count":2, "photo_count":2, "face_count":2}])
        self.assertEqual(out["clusterChildren"], ["8"])
        self.assertEqual([p["id"] for p in out["people"]], [5, 6])
        self.assertEqual(out["peopleHtmlWrites"], 0)
        self.assertEqual(out["status"]["people_count"], 2)
        self.assertEqual(out["status"]["cluster_count"], 1)
        self.assertEqual(out["status"]["labeled_count"], 8)
        self.assertEqual(out["status"]["unassigned_count"], 4)

    def test_assign_existing_person_without_totals_uses_response_deltas(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
elements.photoFaceClusters.children[1].querySelector('input').value = 'Ann';
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 5, name: 'Ann', created: false,
    updated: 2, photo_count: 2 } };
assignFaceCluster(8);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["people"][0]["face_count"], 4)
        self.assertEqual(out["people"][0]["photo_count"], 4)
        ann = next(c for c in out["personCards"] if c["person"] == "5")
        self.assertEqual(ann["count"], "4장")

    def test_assign_last_cluster_shows_empty_state(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
faceState.clusters = [faceState.clusters[0]];
faceState.status.cluster_count = 1;
elements.photoFaceClusters.children = [elements.photoFaceClusters.children[0]];
elements.photoFaceClustersMeta.textContent = '1개 그룹';
elements.photoFaceClusters.children[0].querySelector('input').value = '지민';
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, person_id: 42, name: '지민', created: true,
    updated: 4, photo_count: 3, person_face_count: 4, person_photo_count: 3 } };
assignFaceCluster(7);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["clusters"], [])
        self.assertEqual(out["clusterChildren"], [])
        self.assertEqual(out["clusterHtmlWrites"], 1)
        self.assertIn("photo-faces-empty", out["clusterInner"])
        self.assertIn("이름 없는 얼굴 그룹이 없습니다", out["clusterInner"])
        self.assertEqual(out["clusterMeta"], "")
        self.assertEqual(out["status"]["cluster_count"], 0)

    def test_assign_failure_restores_button_and_input_and_keeps_card(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
var card = elements.photoFaceClusters.children[0];
card.querySelector('input').value = '지민';
window.failCard = card;
window.failInput = card.querySelector('input');
window.failBtn = card.querySelector('.photo-faces-assign button');
adminReply = { resp: { ok: false, status: 500 }, data: { error: '서버 오류' } };
assignFaceCluster(7);
""")
        snap = json.loads(ctx.eval("JSON.stringify({ inputDisabled: window.failInput.disabled, btnDisabled: window.failBtn.disabled })"))
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], ["❌ 서버 오류"])
        self.assertFalse(snap["inputDisabled"])
        self.assertFalse(snap["btnDisabled"])
        self.assertEqual(out["clusters"], [{"cluster_id":7, "count":3, "photo_count":3, "face_count":4},
                                           {"cluster_id":8, "count":2, "photo_count":2, "face_count":2}])
        self.assertEqual(out["clusterChildren"], ["7", "8"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["status"]["cluster_count"], 2)
        self.assertEqual(out["status"]["unassigned_count"], 8)
        self.assertEqual([p["id"] for p in out["people"]], [5, 6])
        self.assertEqual(out["peopleHtmlWrites"], 0)

    def test_assign_empty_name_alerts_without_api_call(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
elements.photoFaceClusters.children[0].querySelector('input').value = '   ';
assignFaceCluster(7);
""")
        self.assertEqual(out["adminCalls"], [])
        self.assertEqual(out["alerts"], ["이름을 입력하세요."])
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["clusterChildren"], ["7", "8"])

    # ---- 👤 얼굴 확대 모달 개별 정정 (제자리 제거) ----

    def _preview_faces(self, faces, total=None):
        return ("setupWorld();\n"
                "facePreview.kind = 'cluster'; facePreview.groupId = 7;\n"
                "facePreview.faces = " + json.dumps(faces) + ";\n"
                "facePreview.total = " + str(total if total is not None else len(faces)) + ";\n"
                "facePreview.index = 0;\n")

    def test_preview_ignore_in_cluster_updates_in_place(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 11}, {"face_id": 103, "photo_id": 11}]
        out = self._run(ctx, self._preview_faces(faces) + """
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, ignored: 1, previous_cluster_id: 7 } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/101/ignore"])
        self.assertEqual(out["previewRenders"], 1)
        self.assertIn("얼굴 아님으로 무시했어요.", out["previewStatuses"])
        self.assertEqual(out["previewFaces"], [102, 103])
        self.assertEqual(out["previewTotal"], 2)
        # 그룹 7: 남은 얼굴 2(같은 사진 11) → 사진 1장 · 얼굴 2개
        self.assertEqual(out["clusters"][0], {"cluster_id": 7, "count": 1, "photo_count": 1, "face_count": 2})
        c7 = next(c for c in out["clusterCardTexts"] if c["count"])
        self.assertIn("1장 · 얼굴 2개", out["clusterCardTexts"][0]["count"])
        self.assertEqual(out["clusterCardTexts"][0]["full"], "전체 보기 (1장)")
        self.assertEqual(out["clusterChildren"], ["7", "8"])
        self.assertEqual(out["clusterHtmlWrites"], 0)
        self.assertEqual(out["status"], {"face_count": 11, "labeled_count": 4, "unassigned_count": 7,
                                         "people_count": 2, "cluster_count": 2})
        self.assertIn("얼굴 11개", out["statusText"])

    def test_preview_exclude_from_cluster_keeps_status_and_updates_card(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 11}, {"face_id": 103, "photo_id": 11}]
        out = self._run(ctx, self._preview_faces(faces) + """
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, ignored: 0, cluster_excluded: 1, previous_cluster_id: 7 } };
facePreviewAction('exclude', {}, '이 그룹에서 제외했어요. 이제 미분류입니다.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["clusters"][0], {"cluster_id": 7, "count": 1, "photo_count": 1, "face_count": 2})
        self.assertEqual(out["clusterCardTexts"][0]["count"], "1장 · 얼굴 2개")
        # 그룹에서 빠져도 미분류 얼굴 수·분류함 수는 그대로
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 4, "unassigned_count": 8,
                                         "people_count": 2, "cluster_count": 2})

    def test_preview_ignore_last_face_removes_cluster_card(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}]
        out = self._run(ctx, self._preview_faces(faces) + """
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, ignored: 1, previous_cluster_id: 7 } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["previewFaces"], [])
        self.assertEqual(out["previewCloses"], 1)
        self.assertEqual(out["clusters"], [{"cluster_id": 8, "count": 2, "photo_count": 2, "face_count": 2}])
        self.assertEqual(out["clusterChildren"], ["8"])
        self.assertEqual(out["clusterMeta"], "1개 그룹")
        self.assertEqual(out["status"], {"face_count": 11, "labeled_count": 4, "unassigned_count": 7,
                                         "people_count": 2, "cluster_count": 1})

    def test_preview_exclude_from_person_moves_numbers_in_place(self):
        ctx = self._ctx()
        faces = [{"face_id": 501, "photo_id": 21, "person_id": 5},
                 {"face_id": 502, "photo_id": 21, "person_id": 5},
                 {"face_id": 503, "photo_id": 21, "person_id": 5}]
        out = self._run(ctx, """
setupWorld();
facePreview.kind = 'person'; facePreview.groupId = 5;
facePreview.faces = """ + json.dumps(faces) + """;
facePreview.total = 3; facePreview.index = 0;
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 501, ignored: 0, cluster_excluded: 1, previous_person_id: 5 } };
facePreviewAction('exclude', {}, '이 그룹에서 제외했어요. 이제 미분류입니다.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["previewFaces"], [502, 503])
        self.assertEqual(out["previewTotal"], 2)
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 3, "unassigned_count": 9,
                                         "people_count": 2, "cluster_count": 2})
        ann = out["people"][0]
        self.assertEqual((ann["face_count"], ann["photo_count"], ann["count"]), (2, 1, 1))
        card = next(c for c in out["personCards"] if c["person"] == "5")
        self.assertEqual(card["count"], "1장")
        self.assertEqual(card["full"], "전체 보기 (1장)")

    def test_preview_move_from_person_to_other_person_updates_both_cards(self):
        ctx = self._ctx()
        faces = [{"face_id": 501, "photo_id": 21, "person_id": 5},
                 {"face_id": 502, "photo_id": 22, "person_id": 5}]
        out = self._run(ctx, """
setupWorld();
facePreview.kind = 'person'; facePreview.groupId = 5;
facePreview.faces = """ + json.dumps(faces) + """;
facePreview.total = 2; facePreview.index = 0;
facePreview.people = faceState.people;
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 501, person_id: 6, person_name: 'Bob',
    previous_person_id: 5, person_face_count: 2, person_photo_count: 2 } };
facePreviewAction('move', { person_id: 6 }, "'Bob' 님으로 옮겼어요.");
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["previewFaces"], [502])
        # from Ann(5): 1장, to Bob(6): 2장
        self.assertEqual((out["people"][0]["face_count"], out["people"][0]["photo_count"]), (1, 1))
        self.assertEqual((out["people"][1]["face_count"], out["people"][1]["photo_count"]), (2, 2))
        ann = next(c for c in out["personCards"] if c["person"] == "5")
        bob = next(c for c in out["personCards"] if c["person"] == "6")
        self.assertEqual(ann["count"], "1장")
        self.assertEqual(bob["count"], "2장")
        self.assertEqual(bob["full"], "전체 보기 (2장)")
        # 사람 사이 이동은 분류함 숫자 그대로
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 4, "unassigned_count": 8,
                                         "people_count": 2, "cluster_count": 2})

    def test_preview_move_from_cluster_to_person_updates_status_and_person(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 12}]
        out = self._run(ctx, self._preview_faces(faces) + """
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, person_id: 6, person_name: 'Bob',
    previous_cluster_id: 7, person_face_count: 2, person_photo_count: 2 } };
facePreviewAction('move', { person_id: 6 }, "'Bob' 님으로 옮겼어요.");
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["status"], {"face_count": 12, "labeled_count": 5, "unassigned_count": 7,
                                         "people_count": 2, "cluster_count": 2})
        self.assertEqual(out["clusters"][0], {"cluster_id": 7, "count": 1, "photo_count": 1, "face_count": 1})
        bob = out["people"][1]
        self.assertEqual((bob["face_count"], bob["photo_count"]), (2, 2))
        card = next(c for c in out["personCards"] if c["person"] == "6")
        self.assertEqual(card["count"], "2장")

    def test_preview_group_modal_updates_in_place_too(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 12}]
        out = self._run(ctx, self._preview_faces(faces) + """
var gm = mkEl('faceGroupModal'); gm.style.display = 'flex';
mkEl('faceGroupTitle'); mkEl('faceGroupMeta');
var grid = mkEl('faceGroupGrid');
var gi1 = new FakeEl('', ['face-group-item'], { face: '101' }); grid.appendChild(gi1);
var gi2 = new FakeEl('', ['face-group-item'], { face: '102' }); grid.appendChild(gi2);
var more = mkEl('faceGroupMoreBtn');
faceGroup = { kind: 'cluster', id: 7, label: '미분류 그룹 #7', faces: facePreview.faces.slice(), total: 2, photoCount: 2, loading: false, token: 1 };
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, ignored: 1, previous_cluster_id: 7 } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["faceGroup"]["faces"], [102])
        self.assertEqual(out["faceGroup"]["total"], 1)
        self.assertEqual(out["faceGroup"]["photoCount"], 1)

    def test_preview_action_falls_back_to_reload_for_incomplete_group(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 12}]
        out = self._run(ctx, self._preview_faces(faces, total=900) + """
adminReply = { resp: { ok: true, status: 200 },
  data: { ok: true, success: true, face_id: 101, ignored: 1, previous_cluster_id: 7 } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out["reloadCalls"], ["status", "clusters", "people", "group", "facets", "photos"])
        # 폴백에서는 카드 숫자를 건드리지 않습니다 (새로 불러오기가 맞춥니다)
        self.assertEqual(out["clusters"][0]["face_count"], 4)
        self.assertEqual(out["previewFaces"], [102])

    def test_preview_action_failure_keeps_face_and_reports_error(self):
        ctx = self._ctx()
        faces = [{"face_id": 101, "photo_id": 11}, {"face_id": 102, "photo_id": 12}]
        out = self._run(ctx, self._preview_faces(faces) + """
adminReply = { resp: { ok: false, status: 500 }, data: { error: '서버 오류' } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], ["❌ 서버 오류"])
        self.assertEqual(out["previewFaces"], [101, 102])
        self.assertEqual(out["status"]["face_count"], 12)
        self.assertEqual(out["clusters"][0]["face_count"], 4)


class AssignPersonTotalsBackendTest(unittest.TestCase):
    """assign/move 응답의 person_face_count · person_photo_count 가 실제 합계인지 확인."""

    def setUp(self):
        from unittest import mock  # noqa: F401
        import photo_index as pix
        self.pix = pix
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def add_photo(self, faces=()):
        self._n += 1
        sha = hashlib.sha256(f"assign-totals-{self._n}".encode()).hexdigest()
        conn = self.pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, "2026-12-20T12:00:00", self.pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                         (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            ids = []
            now = self.pix.now_iso()
            for spec in faces:
                cur = conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, "
                    "person_id, cluster_id, source, created_at, updated_at) VALUES (?, 0.2, 0.2, 0.3, 0.3, 0.9, NULL, "
                    "?, ?, ?, ?, ?)",
                    (sha, spec.get("person_id"), spec.get("cluster_id"), spec.get("source", "auto"), now, now))
                ids.append(cur.lastrowid)
            conn.commit()
            return {"photo_id": pid, "sha256": sha, "face_ids": ids}
        finally:
            conn.close()

    def test_assign_and_move_report_exact_person_totals(self):
        import photo_faces as pf
        p1 = self.add_photo([{"cluster_id": 10}])
        p2 = self.add_photo([{"cluster_id": 10}, {"cluster_id": 11}])  # 사진 2, 얼굴 2 (그룹 10)
        p3 = self.add_photo([{"cluster_id": 12}])
        conn = self.pix.connect(self.db_path)
        try:
            res = pf.assign_cluster_to_person(conn, 10, "지민")
            self.assertTrue(res["created"])
            self.assertEqual((res["updated"], res["photo_count"]), (2, 2))
            self.assertEqual((res["person_face_count"], res["person_photo_count"]), (2, 2))
            pid = res["person_id"]
            # 같은 사람에게 다른 그룹을 합치면 사람 합계가 누적됨 (새 사람은 안 생김)
            res2 = pf.assign_cluster_to_person(conn, 11, "지민")
            self.assertFalse(res2["created"])
            self.assertEqual((res2["updated"], res2["photo_count"]), (1, 1))
            self.assertEqual((res2["person_face_count"], res2["person_photo_count"]), (3, 2))
            # 얼굴 하나를 다른 사람으로 옮기면 옮겨 간 사람의 합계도 함께 옴
            p4 = self.add_photo([{"cluster_id": 13}])
            bob = pf.assign_cluster_to_person(conn, 13, "Bob")
            moved = pf.move_face_to_person(conn, p3["face_ids"][0], bob["person_id"])
            self.assertEqual(moved["person_id"], bob["person_id"])
            self.assertEqual((moved["person_face_count"], moved["person_photo_count"]), (2, 2))
            self.assertEqual(pf.face_stats(conn)["people_count"], 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
