#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👤 얼굴 확대 모달: 500위 밖 얼굴을 클릭해도 정확히 그 얼굴이 열리고, 엉뚱한 1번 얼굴로 덮어쓰지 않는지 확인.

예전에는 openFacePreview 가 /api/faces/group?...&limit=500 만 받아 와서, 500위 밖 얼굴(500개 초과 그룹)을
클릭하면 `if (idx < 0) idx = 0;` 으로 0번 얼굴(예: face 122736)이 열렸고, 그 상태로 '빼기·이동·무시·라벨링 안 함'
액션을 누르면 엉뚱한 얼굴에 적용됐습니다.

지금은
- 그룹 전체 보기 모달이 열려 있으면 거기서 이미 불러온 faceGroup.faces 에서 클릭한 face_id 를 먼저 찾고,
- 아니면 GET /api/faces/group?...&limit=500&face_id=<id> 로 서버가 그 얼굴이 든 페이지를 돌려주며,
- 어느 쪽에서도 못 찾으면 0번 얼굴로 대신 열지 않고 액션을 모두 막은 채 안내만 보여 줍니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_preview_beyond_500.py' -v
"""

import json
import re
import sqlite3
import unittest

import test_face_assign_inplace as inplace
import test_face_group_full_view as full_view

WEB_DASHBOARD_DIR = full_view.WEB_DASHBOARD_DIR
TEMPLATE = full_view.TEMPLATE
pix = full_view.pix


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class FacePreviewLocateApiTest(unittest.TestCase):
    """GET /api/faces/group?face_id=<id> — 500개를 넘는 그룹에서도 그 얼굴이 든 페이지를 돌려줍니다."""

    setUp = full_view.FaceGroupApiTest.setUp
    _fresh_db = full_view.FaceGroupApiTest._fresh_db
    make_admin = full_view.FaceGroupApiTest.make_admin
    call = full_view.FaceGroupApiTest.call
    add_photo = full_view.FaceGroupApiTest.add_photo

    def _make_person(self, name):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute(
                "INSERT INTO people (name, note, created_at, updated_at) VALUES (?, '', ?, ?)",
                (name, now, now)).lastrowid
            conn.commit()
            return int(pid)
        finally:
            conn.close()

    def _expected_order(self, where_sql, args):
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                f"SELECT id FROM photo_faces WHERE {where_sql} ORDER BY COALESCE(score, 0) DESC, id ASC",
                args).fetchall()
            return [int(r[0]) for r in rows]
        finally:
            conn.close()

    def _person_with_faces(self, n=510, name="person_many"):
        pid = self._make_person(name)
        specs = [{"person_id": pid, "source": "manual", "score": round(0.5 + ((i * 37) % 100) / 100.0, 2)}
                 for i in range(n)]
        self.add_photo(specs)
        expected = self._expected_order("person_id = ?", (pid,))
        self.assertEqual(len(expected), n)
        return pid, expected

    def test_person_beyond_500_is_located_exactly(self):
        pid, expected = self._person_with_faces(510)
        self.make_admin(True)

        # 예전처럼 face_id 없이 limit=500 만 받으면 505번째 얼굴은 목록에 없습니다 (버그 재현)
        first = self.call("get", f"/api/faces/group?person_id={pid}&limit=500").get_json()
        self.assertEqual(first["offset"], 0)
        self.assertEqual([f["face_id"] for f in first["faces"]], expected[:500])
        target = expected[505]
        self.assertNotIn(target, [f["face_id"] for f in first["faces"]])

        # face_id 를 함께 보내면 그 얼굴이 들어 있는 페이지(offset 500)를 돌려줍니다
        data = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id={target}").get_json()
        self.assertEqual(data["total"], 510)
        self.assertEqual(data["limit"], 500)
        self.assertEqual(data["offset"], 500)
        self.assertEqual(data["face_id"], target)
        self.assertEqual(data["face_position"], 505)
        self.assertEqual([f["face_id"] for f in data["faces"]], expected[500:510])
        self.assertEqual(data["count"], 10)
        self.assertEqual(data["faces"][5]["face_id"], target)

        # 500 안쪽 얼굴은 offset 0 페이지 그대로
        near = expected[123]
        data2 = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id={near}").get_json()
        self.assertEqual((data2["offset"], data2["face_position"]), (0, 123))
        self.assertEqual([f["face_id"] for f in data2["faces"]], expected[:500])

        # limit 이 다르면 그 limit 경계로 페이지를 맞춥니다 (limit=200 → offset 400)
        data3 = self.call("get", f"/api/faces/group?person_id={pid}&limit=200&face_id={target}").get_json()
        self.assertEqual((data3["offset"], data3["face_position"]), (400, 505))
        self.assertEqual([f["face_id"] for f in data3["faces"]], expected[400:510])
        self.assertEqual(data3["faces"].index(next(f for f in data3["faces"] if f["face_id"] == target)), 105)

    def test_cluster_beyond_500_is_located_exactly(self):
        specs = [{"cluster_id": 77, "score": round(0.4 + ((i * 53) % 100) / 100.0, 2)} for i in range(520)]
        self.add_photo(specs)
        expected = self._expected_order("cluster_id = ? AND person_id IS NULL", (77,))
        self.assertEqual(len(expected), 520)
        self.make_admin(True)

        target = expected[515]
        data = self.call("get", f"/api/faces/group?cluster_id=77&limit=500&face_id={target}").get_json()
        self.assertEqual(data["kind"], "cluster")
        self.assertEqual((data["offset"], data["face_position"], data["face_id"]), (500, 515, target))
        self.assertEqual([f["face_id"] for f in data["faces"]], expected[500:520])
        self.assertIn(target, [f["face_id"] for f in data["faces"]])

    def test_face_not_in_group_returns_404_not_first_face(self):
        pid, expected = self._person_with_faces(5, name="person_small")
        self.add_photo([{"cluster_id": 88, "score": 0.9}])
        cluster_face = self._expected_order("cluster_id = ? AND person_id IS NULL", (88,))[0]
        self.make_admin(True)

        # 다른 그룹의 얼굴
        resp = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id={cluster_face}")
        self.assertEqual(resp.status_code, 404)
        data = resp.get_json()
        self.assertEqual(data.get("code"), "face_not_in_group")
        self.assertIn("error", data)
        self.assertNotIn("faces", data)

        # 없는 얼굴
        resp = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id=999999")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json().get("code"), "face_not_in_group")

        # 사람 얼굴을 클러스터 그룹에서 찾을 때도 404
        resp = self.call("get", f"/api/faces/group?cluster_id=88&limit=500&face_id={expected[0]}")
        self.assertEqual(resp.status_code, 404)

    def test_invalid_face_id_is_rejected_and_empty_is_ignored(self):
        pid, expected = self._person_with_faces(3, name="person_bad")
        self.make_admin(True)
        for bad in ("abc", "0", "-5"):
            resp = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id={bad}")
            self.assertEqual(resp.status_code, 400, bad)
        # 빈 문자열은 지정하지 않은 것과 같습니다
        resp = self.call("get", f"/api/faces/group?person_id={pid}&limit=500&face_id=")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["offset"], 0)
        self.assertIsNone(data["face_position"])
        self.assertEqual([f["face_id"] for f in data["faces"]], expected)


class FacePreviewBeyond500TemplateTest(unittest.TestCase):
    """템플릿 정적 검사: 0번 얼굴 덮어쓰기 제거 · 안전장치 · 액션 대상."""

    def test_open_face_preview_no_longer_falls_back_to_first_face(self):
        body = _fn("openFacePreview")
        self.assertNotIn("if (idx < 0) idx = 0;", body)
        self.assertIn("facePreviewFromOpenGroup(fid, kind, gid)", body)
        self.assertIn("face_id=${fid}", body)
        self.assertIn("facePreviewUnavailable('이 그룹에서 해당 얼굴을 찾을 수 없습니다.')", body)
        self.assertIn("facePreview.index = idx;", body)
        # idx 가 0 이상일 때만 인덱스를 옮깁니다 (찾지 못하면 facePreviewUnavailable 로 빠짐)
        self.assertLess(body.index("if (idx < 0)"), body.index("facePreview.index = idx;"))
        # 서버 응답을 쓰는 줄은 기존 제자리 갱신 테스트가 지키는 문구 그대로
        self.assertIn("facePreview.total = Number(data.total != null ? data.total : facePreview.faces.length) || 0;", body)

    def test_group_modal_list_is_used_first_for_beyond_500_faces(self):
        helper = _fn("facePreviewFromOpenGroup")
        self.assertIn("document.getElementById('faceGroupModal')", helper)
        self.assertIn("faceGroup.kind !== kind || Number(faceGroup.id) !== Number(gid)", helper)
        self.assertIn("faces.findIndex((f) => Number(f.face_id) === fid)", helper)
        self.assertIn("if (idx < 0) return false;", helper)
        self.assertIn("facePreview.faces = faces.slice();", helper)
        self.assertIn("facePreview.index = idx;", helper)
        self.assertIn("renderFacePreview();", helper)

    def test_unavailable_helper_blocks_every_action(self):
        helper = _fn("facePreviewUnavailable")
        self.assertIn("facePreview.faces = [];", helper)
        self.assertIn("facePreview.total = 0;", helper)
        self.assertIn("facePreview.index = 0;", helper)
        for needle in ("prev.disabled = true", "next.disabled = true",
                       "tabPhoto.disabled = true", "openBtn.disabled = true",
                       "updateFacePreviewControls()"):
            self.assertIn(needle, helper, needle)
        controls = _fn("updateFacePreviewControls")
        self.assertIn("const disabled = !!facePreview.loading || !!facePreview.busy || !face;", controls)
        # 액션 핸들러들은 현재 표시된 face(facePreview.faces[facePreview.index])가 없으면 아무것도 하지 않습니다
        for name in ("facePreviewAction", "facePreviewIgnore", "facePreviewPhotoNoLabel", "openFacePreviewInViewer"):
            src = _fn(name)
            self.assertIn("facePreview.faces[facePreview.index]", src, name)
        self.assertIn("if (!face || facePreview.busy) return;", _fn("facePreviewAction"))
        self.assertIn("if (!n || facePreview.loading) return;", _fn("stepFacePreview"))

    def test_script_still_parses(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


EXTRA_FUNCS = [
    "faceCropUrl", "faceCropLargeUrl", "facePreviewPhotoUrl", "facePreviewBboxPct",
    "facePreviewScoreText", "facePreviewTakenText", "facePreviewGroupLabel", "facePreviewInfoHtml",
    "facePreviewFromOpenGroup", "facePreviewUnavailable", "openFacePreview", "closeFacePreview",
    "renderFacePreview", "stepFacePreview", "setFacePreviewMode", "showFacePreviewFace",
    "facePreviewStatus", "renderFacePreviewPeopleSelect", "updateFacePreviewControls",
    "loadFacePreviewPeople", "facePreviewAction", "facePreviewUnassign", "facePreviewMove",
    "facePreviewIgnore", "openFacePreviewInViewer",
]

JS_HARNESS = r"""
var fetchUrls = [];
var groupReplies = [];
var viewerIds = [];
function openPhotoViewer(id) { viewerIds.push(Number(id)); }
function fetch(url) {
  fetchUrls.push(String(url));
  if (String(url).indexOf('/api/faces/people') === 0) {
    return Promise.resolve({ ok: true, status: 200, data: { people: [{ id: 6, name: 'Bob' }] } });
  }
  if (groupReplies.length) return Promise.resolve(groupReplies.shift());
  return Promise.resolve({ ok: true, status: 200, data: { faces: [], total: 0 } });
}
function readApiJson(resp) { return Promise.resolve(resp.data); }
FakeEl.prototype.getAttribute = function (k) { var v = this['__attr_' + k]; return v === undefined ? null : v; };
FakeEl.prototype.setAttribute = function (k, v) { this['__attr_' + k] = String(v); };
FakeEl.prototype.removeAttribute = function (k) { delete this['__attr_' + k]; };

function setupPreviewWorld() {
  setupWorld();
  fetchUrls = []; groupReplies = []; viewerIds = [];
  reloadCalls = []; alerts = []; adminCalls = [];
  adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, success: true } };
  var pm = mkEl('facePreviewModal'); pm.style.display = 'none';
  mkEl('facePreviewImg');
  var wrap = mkEl('facePreviewPhotoWrap'); wrap.hidden = true;
  mkEl('facePreviewPhotoImg');
  var perr = mkEl('facePreviewPhotoError'); perr.hidden = true;
  mkEl('facePreviewBbox');
  mkEl('facePreviewInfo');
  mkEl('facePreviewPrev'); mkEl('facePreviewNext');
  mkEl('facePreviewTabCrop'); mkEl('facePreviewTabPhoto');
  mkEl('facePreviewOpenViewer');
  mkEl('facePreviewUnassignBtn'); mkEl('facePreviewIgnoreBtn'); mkEl('facePreviewPhotoNoLabelBtn');
  var sel = mkEl('facePreviewMovePerson'); sel.options = []; sel.value = '';
  mkEl('facePreviewMoveBtn'); mkEl('facePreviewStatus');
  var gm = mkEl('faceGroupModal'); gm.style.display = 'none';
  mkEl('faceGroupTitle'); mkEl('faceGroupGrid'); mkEl('faceGroupMoreBtn');
  mkEl('faceGroupMeta'); mkEl('faceGroupStatus');
  facePreview = { kind: null, groupId: null, faces: [], total: 0, index: 0, mode: 'crop',
    token: 0, loading: false, pendingFaceId: null, people: [], busy: false, selectFaceId: null };
  faceGroup = { kind: null, id: null, label: '', faces: [], total: 0, photoCount: 0, loading: false, token: 0 };
}

function mkFace(id) {
  return { face_id: id, photo_id: 1000 + id, person_id: 31, person_name: '서준', cluster_id: null,
    bbox_x: 0.2, bbox_y: 0.3, bbox_w: 0.2, bbox_h: 0.2, det_score: 0.93, taken_at: '2026-12-20T09:00:00',
    filename: 'IMG_' + id + '.JPG', rel_path: '2026/12/IMG_' + id + '.JPG', media: 'SSD',
    img_w: 4000, img_h: 3000, sensitive: false, hidden: false, crop_url: '/api/faces/crop/' + id };
}
function mkFaces(from, to) { var out = []; for (var i = from; i <= to; i++) out.push(mkFace(i)); return out; }

function previewSnap() {
  var es = elements;
  return {
    fetchUrls: fetchUrls,
    adminCalls: adminCalls.map(function (c) { return c.url; }),
    viewerIds: viewerIds,
    alerts: alerts,
    reloadCalls: reloadCalls,
    index: facePreview.index,
    total: facePreview.total,
    loading: facePreview.loading,
    faces: facePreview.faces.map(function (f) { return Number(f.face_id); }),
    shownFace: facePreview.faces[facePreview.index] ? Number(facePreview.faces[facePreview.index].face_id) : null,
    imgSrc: es.facePreviewImg.src || '',
    infoHtml: es.facePreviewInfo.innerHTML || '',
    prevDisabled: es.facePreviewPrev.disabled,
    nextDisabled: es.facePreviewNext.disabled,
    tabPhotoDisabled: es.facePreviewTabPhoto.disabled,
    openBtnDisabled: es.facePreviewOpenViewer.disabled,
    unassignDisabled: es.facePreviewUnassignBtn.disabled,
    ignoreDisabled: es.facePreviewIgnoreBtn.disabled,
    photoNoLabelDisabled: es.facePreviewPhotoNoLabelBtn.disabled,
    moveSelDisabled: es.facePreviewMovePerson.disabled,
    moveBtnDisabled: es.facePreviewMoveBtn.disabled,
    modalDisplay: es.facePreviewModal.style.display,
    groupFaces: faceGroup.faces.map(function (f) { return Number(f.face_id); })
  };
}
"""


@unittest.skipUnless(inplace.quickjs is not None, "quickjs 없음")
class FacePreviewBeyond500JsTest(unittest.TestCase):
    """quickjs: 실제 대시보드 함수로 500위 밖 얼굴 클릭 · 액션 대상 · 못 찾았을 때 안전장치를 실행 확인."""

    def setUp(self):
        self.ctx = inplace.quickjs.Context()
        self.ctx.eval(inplace.PRELUDE)
        for name in inplace.FUNCS:
            self.ctx.eval(inplace._fn(name))
        for name in EXTRA_FUNCS:
            self.ctx.eval(_fn(name))
        self.ctx.eval(JS_HARNESS)

    def _run(self, js):
        self.ctx.eval(js)
        for _ in range(40):
            if not self.ctx.execute_pending_job():
                break
        return json.loads(self.ctx.eval("JSON.stringify(previewSnap())"))

    def test_click_beyond_500_in_open_group_modal_opens_that_face_and_actions_target_it(self):
        out = self._run("""
setupPreviewWorld();
elements.faceGroupModal.style.display = 'flex';
faceGroup = { kind: 'person', id: 31, label: '등록 인물 · 서준',
  faces: mkFaces(700, 760), total: 31029, photoCount: 8000, loading: false, token: 1 };
openFacePreview(758, 'person', 31);
""")
        self.assertEqual(out["modalDisplay"], "flex")
        # 그룹 전체 보기 모달에 이미 불러온 목록에서 정확히 758번 얼굴을 엽니다 (0번으로 덮어쓰지 않음)
        self.assertEqual(out["shownFace"], 758)
        self.assertEqual(out["index"], 58)
        self.assertEqual(out["faces"][0], 700)
        self.assertEqual(out["faces"][-1], 760)
        self.assertEqual(out["total"], 31029)
        self.assertEqual(out["loading"], False)
        self.assertIn("/api/faces/crop/758?size=480", out["imgSrc"])
        self.assertIn("#1758", out["infoHtml"])
        self.assertIn("서준", out["infoHtml"])
        # 그룹 API 를 다시 받아오지 않고(모달 목록을 그대로 씀) 사람 목록만 불러옵니다
        self.assertFalse(any("/api/faces/group" in u for u in out["fetchUrls"]), out["fetchUrls"])
        self.assertTrue(any("/api/faces/people" in u for u in out["fetchUrls"]))

        # 이제 이 얼굴에 대해 '빼기' 를 누르면 정확히 758번 얼굴이 대상입니다
        out2 = self._run("""
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, success: true } };
facePreviewAction('exclude', {}, '이 그룹에서 제외했어요.');
""")
        self.assertEqual(out2["adminCalls"], ["/api/faces/758/exclude"])
        self.assertNotIn(758, out2["faces"])
        # 758 이 빠진 뒤 같은 자리(index 58)에는 다음 차례인 759 가 옵니다
        self.assertEqual(out2["shownFace"], 759)

    def test_click_beyond_500_without_group_modal_requests_face_page_from_server(self):
        out = self._run("""
setupPreviewWorld();
groupReplies = [{ ok: true, status: 200, data: { ok: true, total: 31029, photo_count: 8000,
  offset: 500, limit: 500, face_id: 758, face_position: 758, faces: mkFaces(500, 759) } }];
openFacePreview(758, 'person', 31);
""")
        groupUrls = [u for u in out["fetchUrls"] if "/api/faces/group" in u]
        self.assertEqual(len(groupUrls), 1)
        self.assertIn("/api/faces/group?person_id=31&limit=500&face_id=758", groupUrls[0])
        # 서버가 돌려준 페이지 안에서 클릭한 얼굴의 위치(758-500=258)를 정확히 엽니다
        self.assertEqual(out["shownFace"], 758)
        self.assertEqual(out["index"], 258)
        self.assertEqual(out["total"], 31029)
        self.assertIn("/api/faces/crop/758?size=480", out["imgSrc"])
        self.assertEqual(out["prevDisabled"], False)
        self.assertEqual(out["nextDisabled"], False)

        # ←/→ 는 불러온 페이지 안에서 이웃 얼굴로 움직이고, 액션은 현재 얼굴(758)에 적용됩니다
        out_step = self._run("stepFacePreview(1);")
        self.assertEqual(out_step["shownFace"], 759)
        self.assertIn("/api/faces/crop/759?size=480", out_step["imgSrc"])
        out_act = self._run("""
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, success: true } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out_act["adminCalls"], ["/api/faces/759/ignore"])
        self.assertNotIn(759, out_act["faces"])
        # 마지막 얼굴이 빠지면 기존 규칙대로 목록 처음으로 돌아옵니다 (그 얼굴 목록은 500..759 페이지)
        self.assertEqual(out_act["shownFace"], 500)

    def test_open_preview_in_viewer_opens_clicked_face_photo(self):
        out = self._run("""
setupPreviewWorld();
elements.faceGroupModal.style.display = 'flex';
faceGroup = { kind: 'person', id: 31, label: '등록 인물 · 서준',
  faces: mkFaces(700, 760), total: 31029, photoCount: 8000, loading: false, token: 1 };
openFacePreview(758, 'person', 31);
openFacePreviewInViewer();
""")
        self.assertEqual(out["viewerIds"], [1758])   # 1000 + 758 사진
        self.assertEqual(out["modalDisplay"], "none")

    def test_not_found_does_not_fall_back_to_first_face_and_blocks_actions(self):
        # 예전 서버처럼 500개만 돌려줘서 클릭한 758 이 목록에 없는 경우
        out = self._run("""
setupPreviewWorld();
groupReplies = [{ ok: true, status: 200, data: { ok: true, total: 31029, photo_count: 8000,
  offset: 0, limit: 500, faces: mkFaces(1, 500) } }];
openFacePreview(758, 'person', 31);
""")
        # 0번 얼굴(1)로 대신 열지 않고 목록을 비웁니다
        self.assertEqual(out["faces"], [])
        self.assertEqual(out["shownFace"], None)
        self.assertEqual(out["total"], 0)
        self.assertEqual(out["loading"], False)
        self.assertIn("이 그룹에서 해당 얼굴을 찾을 수 없습니다", out["infoHtml"])
        # 모든 액션 버튼·이동·이전/다음·뷰어 열기가 막힙니다
        self.assertTrue(out["unassignDisabled"])
        self.assertTrue(out["ignoreDisabled"])
        self.assertTrue(out["photoNoLabelDisabled"])
        self.assertTrue(out["moveSelDisabled"])
        self.assertTrue(out["moveBtnDisabled"])
        self.assertTrue(out["prevDisabled"])
        self.assertTrue(out["nextDisabled"])
        self.assertTrue(out["tabPhotoDisabled"])
        self.assertTrue(out["openBtnDisabled"])

        # 버그를 피해 직접 액션 함수를 불러도 아무 요청도 나가지 않습니다
        out2 = self._run("""
elements.facePreviewMovePerson.value = '6';
facePreviewMove();
facePreviewIgnore();
facePreviewAction('exclude', {}, 'x');
openFacePreviewInViewer();
stepFacePreview(1);
""")
        self.assertEqual(out2["adminCalls"], [])
        self.assertEqual(out2["viewerIds"], [])
        self.assertEqual(out2["faces"], [])

    def test_fetch_error_shows_message_and_blocks_actions(self):
        out = self._run("""
setupPreviewWorld();
groupReplies = [{ ok: false, status: 404, data: { error: '이 그룹에서 해당 얼굴을 찾을 수 없습니다', code: 'face_not_in_group' } }];
openFacePreview(758, 'person', 31);
""")
        self.assertEqual(out["faces"], [])
        self.assertEqual(out["shownFace"], None)
        self.assertIn("불러오지 못했습니다", out["infoHtml"])
        self.assertIn("이 그룹에서 해당 얼굴을 찾을 수 없습니다", out["infoHtml"])
        self.assertTrue(out["unassignDisabled"])
        self.assertTrue(out["ignoreDisabled"])
        self.assertTrue(out["moveSelDisabled"])
        self.assertTrue(out["prevDisabled"])
        self.assertTrue(out["openBtnDisabled"])

    def test_group_modal_list_is_copy_so_preview_action_does_not_mutate_it_directly(self):
        out = self._run("""
setupPreviewWorld();
elements.faceGroupModal.style.display = 'flex';
faceGroup = { kind: 'cluster', id: 9, label: '미분류 그룹 #9',
  faces: mkFaces(10, 14), total: 5, photoCount: 5, loading: false, token: 1 };
openFacePreview(13, 'cluster', 9);
""")
        self.assertEqual(out["shownFace"], 13)
        self.assertEqual(out["index"], 3)
        self.assertEqual(out["groupFaces"], [10, 11, 12, 13, 14])
        # 전체 목록을 가진 작은 그룹은 제자리 갱신(그룹 카드 숫자 + 그룹 전체 보기 목록에서도 제거)
        out2 = self._run("""
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, success: true, face_id: 13, ignored: 1, previous_cluster_id: 9 } };
facePreviewAction('ignore', {}, '얼굴 아님으로 무시했어요.');
""")
        self.assertEqual(out2["adminCalls"], ["/api/faces/13/ignore"])
        self.assertEqual(out2["faces"], [10, 11, 12, 14])
        self.assertEqual(out2["groupFaces"], [10, 11, 12, 14])
        self.assertEqual(out2["total"], 4)


if __name__ == "__main__":
    unittest.main()
