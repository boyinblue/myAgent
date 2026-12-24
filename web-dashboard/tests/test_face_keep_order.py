#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👥 얼굴 정정 뒤에도 미분류 그룹·등록 인물의 카드 순서가 유지되는지 확인하는 회귀 테스트

- '✕ 제외' 등으로 장수가 줄거나 그룹이 비어도 남은 카드는 보던 순서 그대로여야 합니다.
- 장수가 줄어 상위 limit 밖으로 밀린 그룹도 keep=<id,…> 로 계속 받아 옵니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_keep_order.py' -v
"""

import json
import unittest

import test_face_assign_inplace as inplace
import test_face_group_full_view as full_view

FUNCS = inplace.FUNCS + [
    "faceCardIds", "faceKeepOrder", "facePatchCards", "loadFaceClusters", "loadFacePeople",
    "renderFaceClusters", "renderFacePeople", "renderFacePeopleAsides",
]

SETUP = r"""
Object.defineProperty(FakeEl.prototype, 'outerHTML', { set: function (v) {
  replaced.push(this.dataset.cluster || this.dataset.person);
  this.insertAdjacentHTML('beforebegin', v);
  var parent = this.parentNode, at = parent.children.indexOf(this);
  parent.children[at - 1].appendChild(mkInput(''));
  this.remove();
} });
function mkInput(v) { var i = new FakeEl(); i.tagName = 'input'; i.value = v; i.focus = function () { document.activeElement = i; }; return i; }
var replaced = [], urls = [], pending = [];
function fetch(url) { urls.push(url); return new Promise(function (ok) { pending.push(ok); }); }
function readApiJson(r) { return Promise.resolve(r.data); }
function reply(i, data) { pending[i]({ ok: true, data: data }); }
function cl(id, n) { return { cluster_id: id, count: n, photo_count: n, face_count: n, sample_face_ids: [id * 10] }; }
function pe(id, n) { return { id: id, name: 'P' + id, count: n, photo_count: n, face_count: n, sample_face_ids: [] }; }
['photoFaceClusters', 'photoFaceClustersMeta', 'photoFacePeople', 'photoFacePeopleMeta'].forEach(function (i) { mkEl(i); });
buildFaceState();
function show(list) {
  faceState.clusters = list;
  list.forEach(function (c) {
    var card = new FakeEl('', ['photo-faces-card'], { cluster: String(c.cluster_id) });
    card.appendChild(mkInput(''));
    elements.photoFaceClusters.appendChild(card);
  });
}
function order() { return elements.photoFaceClusters.children.map(function (c) { return Number(c.dataset.cluster); }); }
"""


@unittest.skipUnless(inplace.quickjs is not None, "quickjs 없음")
class FaceKeepOrderJsTest(unittest.TestCase):
    def setUp(self):
        self.ctx = inplace.quickjs.Context()
        self.ctx.eval(inplace._const("FACE_CARD_LEAVE_MS"))
        self.ctx.eval(inplace._const("FACE_ASIDE_CFG"))
        self.ctx.eval(inplace.PRELUDE)
        self.ctx.eval("var FACE_CLUSTER_LIMIT = 4;")
        for name in FUNCS:
            self.ctx.eval(inplace._fn(name))
        self.ctx.eval(SETUP)

    def run_js(self, js):
        self.ctx.eval(js)
        while self.ctx.execute_pending_job():
            pass

    def get(self, expr):
        return json.loads(self.ctx.eval(f"JSON.stringify({expr})"))

    def test_order_survives_shrunk_and_removed_groups(self):
        self.run_js("""show([cl(1, 9), cl(2, 8), cl(3, 7), cl(4, 6)]);
          elements.photoFaceClusters.children[0].querySelector('input').value = '이름';
          loadFaceClusters(true);
          reply(0, { clusters: [cl(3, 7), cl(4, 6), cl(5, 5), cl(6, 4), cl(1, 2)] });""")
        self.assertIn("keep=1,2,3,4", self.get("urls[0]"))
        self.assertEqual(self.get("order()"), [1, 3, 4, 5])      # 2 는 비어서 빠지고 1 은 제자리
        self.assertEqual(self.get("faceState.clusters.map(c => c.cluster_id)"), [1, 3, 4, 5])
        self.assertEqual(self.get("replaced"), ["1"])            # 바뀐 카드만 다시 그림
        self.assertEqual(self.get("elements.photoFaceClusters.children[0].querySelector('input').value"), "이름")
        self.assertEqual(self.get("elements.photoFaceClusters.htmlWrites"), 0)

    def test_late_old_response_is_ignored(self):
        self.run_js("show([cl(1, 9), cl(2, 8)]); loadFaceClusters(true); loadFaceClusters(true);")
        self.run_js("reply(1, { clusters: [cl(2, 8)] });")
        self.run_js("reply(0, { clusters: [cl(2, 8), cl(1, 1)] });")
        self.assertEqual(self.get("order()"), [2])

    def test_last_group_removed_shows_empty_state(self):
        self.run_js("show([cl(1, 1)]); loadFaceClusters(true); reply(0, { clusters: [] });")
        self.assertIn("photo-faces-empty", self.get("elements.photoFaceClusters.innerHTML"))

    def test_plain_reload_uses_server_order(self):
        self.run_js("show([cl(1, 9), cl(2, 8)]); loadFaceClusters(); reply(0, { clusters: [cl(2, 8), cl(1, 1)] });")
        self.assertNotIn("keep=", self.get("urls[0]"))
        self.assertEqual(self.get("faceState.clusters.map(c => c.cluster_id)"), [2, 1])

    def test_people_keep_order(self):
        self.run_js("""faceState.people = [pe(5, 9), pe(6, 8)];
          faceState.people.forEach(p => elements.photoFacePeople.appendChild(
            new FakeEl('', ['photo-faces-person'], { person: String(p.id) })));
          loadFacePeople(true); reply(0, { people: [pe(6, 8), pe(5, 1)] });""")
        self.assertEqual(self.get("elements.photoFacePeople.children.map(c => c.dataset.person)"), ["5", "6"])
        self.assertEqual(self.get("replaced"), ["5"])


class FaceClusterKeepApiTest(unittest.TestCase):
    setUp = full_view.FaceGroupApiTest.setUp
    _fresh_db = full_view.FaceGroupApiTest._fresh_db
    make_admin = full_view.FaceGroupApiTest.make_admin
    call = full_view.FaceGroupApiTest.call
    add_photo = full_view.FaceGroupApiTest.add_photo

    def test_keep_returns_groups_beyond_limit(self):
        for cid, n in ((1, 3), (2, 2), (3, 1)):
            for _ in range(n):
                self.add_photo([{"cluster_id": cid}])
        self.make_admin(True)

        def ids(query):
            resp = self.call("get", f"/api/faces/clusters?{query}")
            self.assertEqual(resp.status_code, 200)
            return [c["cluster_id"] for c in resp.get_json()["clusters"]]

        self.assertEqual(ids("limit=1"), [1])
        self.assertEqual(ids("limit=1&keep=3,1,3,999"), [1, 3])  # 중복·사라진 그룹은 빼고
        self.assertEqual(ids("limit=1&keep=abc,,²,-1"), [1])


if __name__ == "__main__":
    unittest.main()
