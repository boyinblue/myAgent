#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""태그 조회 최적화·얼굴 개별 정정 회귀 테스트.

- photo_tags(tag, sha256) 커버링 인덱스와 태그 필터(`p.sha256 IN (...)`) 쿼리.
- /api/photos/tags 캐시(가시성·DB 서명 키)와 쓰기 API 의 즉시 무효화.
- 얼굴 개별 정정: POST /api/faces/<id>/unassign · /move · /ignore (관리자 전용 403 포함).
- ignored=1 얼굴은 클러스터·인물 수·그룹 목록·통계·자동 묶기·재스캔에서 제외되고,
  같은 자리는 다시 스캔해도 되살아나지 않습니다.

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
"""

import hashlib
import os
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

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_faces as pf  # noqa: E402
import photos  # noqa: E402
import faces as faces_api  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _vec(i, n=8):
    v = [0.0] * n
    v[i] = 1.0
    return pf.pack_embedding(pf.normalize_vec(v))


class BaseApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        self._n = 0

    def _fresh_db(self):
        # 운영 photos._db() 와 같게 매 요청 새 연결만 열고 SCHEMA 를 다시 실행하지 않습니다 (WAL 서명 안정)
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
                sess.pop("role", None)
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def make_user(self):
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, tags=(), *, hidden=False, sensitive=False, faces=()):
        self._n += 1
        sha = hashlib.sha256(f"tags-face-actions-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, f"2026-12-18T09:{self._n:02d}:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            for tag, source in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
            if hidden:
                pix.mark_hidden(conn, [sha])
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            face_ids = []
            now = pix.now_iso()
            for spec in faces:
                bbox = spec.get("bbox", (0.2, 0.2, 0.3, 0.3))
                cur = conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, "
                    "person_id, cluster_id, source, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sha, *bbox, float(spec.get("score", 0.9)), spec.get("blob"), spec.get("person_id"),
                     spec.get("cluster_id"), spec.get("source", "auto"), now, now))
                face_ids.append(cur.lastrowid)
            conn.commit()
            return {"id": pid, "sha256": sha, "face_ids": face_ids}
        finally:
            conn.close()

    def add_person(self, name):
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

    def face_row(self, fid):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT person_id, cluster_id, source, COALESCE(ignored, 0) FROM photo_faces WHERE id = ?",
                (fid,)).fetchone()
            return tuple(row) if row else None
        finally:
            conn.close()

    def face_tags(self, sha):
        conn = sqlite3.connect(self.db_path)
        try:
            return {(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        finally:
            conn.close()


class TagIndexAndCacheTest(BaseApiTest):
    def test_photo_tags_composite_covering_index_exists_and_used(self):
        conn = pix.connect(self.db_path)
        try:
            indexes = {r["name"] for r in conn.execute("PRAGMA index_list(photo_tags)")}
            self.assertIn("idx_photo_tags_tag_sha", indexes)
            cols = [r["name"] for r in conn.execute("PRAGMA index_info(idx_photo_tags_tag_sha)")]
            self.assertEqual(cols, ["tag", "sha256"])
            plan = " ".join(str(r["detail"]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT sha256 FROM photo_tags WHERE tag = ?", ("tag_alpha",)))
            self.assertIn("idx_photo_tags_tag_sha", plan)
        finally:
            conn.close()

    def test_tag_filter_endpoint_uses_in_subquery_and_respects_visibility(self):
        p1 = self.add_photo([("tag_alpha", "ai"), ("tag_beta", "ai")])
        p2 = self.add_photo([("tag_alpha", "user")])
        hidden = self.add_photo([("tag_alpha", "ai")], hidden=True)
        sensitive = self.add_photo([("tag_alpha", "ai")], sensitive=True)
        self.make_admin(False)
        data = self.call("get", "/api/photos?tag=tag_alpha").get_json()
        self.assertEqual(data["total"], 2)
        self.assertEqual({it["id"] for it in data["items"]}, {p1["id"], p2["id"]})
        self.make_admin(True)
        ids = {it["id"] for it in self.call("get", "/api/photos?tag=tag_alpha&show_hidden=1").get_json()["items"]}
        self.assertEqual(ids, {p1["id"], p2["id"], hidden["id"]})
        ids = {it["id"] for it in self.call(
            "get", "/api/photos?tag=tag_alpha&show_hidden=1&show_sensitive=1").get_json()["items"]}
        self.assertEqual(ids, {p1["id"], p2["id"], hidden["id"], sensitive["id"]})

    def test_api_photo_tags_cache_hit_visibility_key_and_invalidation(self):
        p1 = self.add_photo([("tag_alpha", "ai")])
        p2 = self.add_photo([("tag_beta", "ai")])
        hidden = self.add_photo([("tag_alpha", "ai")], hidden=True)
        self.make_admin(False)
        first = self.call("get", "/api/photos/tags").get_json()["tags"]
        self.assertEqual({t["tag"]: t["count"] for t in first}, {"tag_alpha": 1, "tag_beta": 1})
        # 캐시에 들어간 값이 두 번째 요청에서 그대로 돌아오는지(= 실제 쿼리를 다시 안 타는지) 확인
        with photos._tags_lock:
            key = next(iter(photos._tags_cache))
            ttl, _tags = photos._tags_cache[key]
            photos._tags_cache[key] = (ttl, [{"tag": "from_cache", "count": 999, "user": False, "cover": None}])
        cached = self.call("get", "/api/photos/tags").get_json()["tags"]
        self.assertEqual([t["tag"] for t in cached], ["from_cache"])
        # 다른 가시성(관리자 숨김 포함)은 별도 캐시 키라 실제 결과가 나옵니다
        self.make_admin(True)
        hidden_view = self.call("get", "/api/photos/tags?show_hidden=1").get_json()["tags"]
        self.assertEqual({t["tag"]: t["count"] for t in hidden_view}, {"tag_alpha": 2, "tag_beta": 1})
        # 쓰기 API 가 _invalidate_caches() 를 불러 캐시를 바로 비웁니다
        resp = self.call("post", "/api/photos/hidden", json={"ids": [p1["id"]], "hidden": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(photos._tags_cache, {})
        after = self.call("get", "/api/photos/tags").get_json()["tags"]
        self.assertEqual({t["tag"]: t["count"] for t in after}, {"tag_beta": 1})
        self.assertNotIn("from_cache", [t["tag"] for t in after])
        self.assertNotIn("tag_alpha", [t["tag"] for t in after])   # p1 숨김 → 보이는 tag_alpha 없음
        # 직접 무효화도 즉시 비웁니다
        with photos._tags_lock:
            photos._tags_cache["x"] = (time.time() + 30, [])
        photos._invalidate_caches()
        self.assertEqual(photos._tags_cache, {})


class FaceActionsApiTest(BaseApiTest):
    def test_face_action_endpoints_reject_non_admin_and_role_user(self):
        photo = self.add_photo(faces=[{"cluster_id": 1}])
        fid = photo["face_ids"][0]
        pid = self.add_person("person_alpha")
        cases = [
            ("post", f"/api/faces/{fid}/unassign", {"json": {}}),
            ("post", f"/api/faces/{fid}/move", {"json": {"person_id": pid}}),
            ("post", f"/api/faces/{fid}/ignore", {"json": {}}),
        ]
        for who in ("anonymous", "user"):
            if who == "user":
                self.make_user()
            else:
                self.make_admin(False)
            for method, path, kw in cases:
                with self.subTest(who=who, path=path):
                    resp = self.call(method, path, **kw)
                    self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
                    data = resp.get_json() or {}
                    self.assertEqual(data.get("code"), "admin_required")
                    self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertEqual(self.face_row(fid), (None, 1, "auto", 0))

    def test_ignore_face_excluded_from_lists_stats_cluster_and_rescan(self):
        pid = self.add_person("person_alpha")
        cluster_photo = self.add_photo(faces=[{"cluster_id": 1, "blob": _vec(1)},
                                               {"cluster_id": 1, "blob": _vec(1)}])
        person_photo = self.add_photo(faces=[{"person_id": pid}])
        solo = self.add_photo(faces=[{"cluster_id": 2, "blob": _vec(0)}])
        fresh = self.add_photo()
        conn = pix.connect(self.db_path)
        try:
            pf._refresh_face_tags(conn, person_photo["sha256"])
            conn.commit()
        finally:
            conn.close()
        self.assertIn(("person_alpha", "face"), self.face_tags(person_photo["sha256"]))
        self.make_admin(True)

        # 1) 클러스터에서 무시 → 목록·그룹·통계에서 빠짐
        ignored_cid = cluster_photo["face_ids"][0]
        resp = self.call("post", f"/api/faces/{ignored_cid}/ignore", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(self.face_row(ignored_cid), (None, None, "auto", 1))
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        c1 = next(c for c in clusters if c["cluster_id"] == 1)
        self.assertEqual(c1["face_count"], 1)
        self.assertNotIn(ignored_cid, c1["sample_face_ids"])
        group = self.call("get", "/api/faces/group?cluster_id=1").get_json()
        self.assertEqual([f["face_id"] for f in group["faces"]], [cluster_photo["face_ids"][1]])

        # 2) 사람 얼굴 무시 → 인물 수·face 태그에서 빠짐
        ignored_person_face = person_photo["face_ids"][0]
        resp = self.call("post", f"/api/faces/{ignored_person_face}/ignore", json={})
        self.assertEqual(resp.status_code, 200)
        people = self.call("get", "/api/faces/people").get_json()["people"]
        alpha = next(p for p in people if p["name"] == "person_alpha")
        self.assertEqual(alpha["face_count"], 0)
        self.assertEqual(alpha["photo_count"], 0)
        self.assertNotIn(("person_alpha", "face"), self.face_tags(person_photo["sha256"]))
        person_group = self.call("get", f"/api/faces/group?person_id={pid}").get_json()
        self.assertEqual((person_group["total"], person_group["faces"]), (0, []))

        # 3) 통계에서 빠지고, 자동 묶기에서도 제외
        st = self.call("get", "/api/faces/status").get_json()
        self.assertEqual(st["face_count"], 2)       # 남은 얼굴: cluster_photo 둘째 + solo
        self.assertEqual(st["unassigned_count"], 2)
        ignored_solo = solo["face_ids"][0]
        self.assertEqual(self.call("post", f"/api/faces/{ignored_solo}/ignore", json={}).status_code, 200)
        conn = pix.connect(self.db_path)
        try:
            row = conn.execute("SELECT cluster_id, ignored FROM photo_faces WHERE id = ?", (ignored_solo,)).fetchone()
            self.assertEqual((row["cluster_id"], row["ignored"]), (None, 1))
            res = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual(res["clustered"], 1)   # 남은 미분류 얼굴 1개만 묶고 무시된 얼굴은 빼고
            row = conn.execute("SELECT cluster_id, ignored FROM photo_faces WHERE id = ?", (ignored_solo,)).fetchone()
            self.assertEqual((row["cluster_id"], row["ignored"]), (None, 1))
            st2 = pf.face_stats(conn)
            self.assertEqual(st2["face_count"], 1)
            self.assertEqual(st2["unassigned_count"], 1)
            # 4) pending_scan_candidates — 무시된 얼굴만 있는 사진은 다시 스캔 후보가 아닙니다
            cand = [r[1] for r in pf.pending_scan_candidates(conn)]
            self.assertNotIn(solo["sha256"], cand)
            self.assertIn(fresh["sha256"], cand)
            # 5) 같은 자리를 다시 검출해도 무시한 얼굴은 되살아나지 않습니다
            before = conn.execute("SELECT COUNT(*) FROM photo_faces WHERE sha256 = ?", (solo["sha256"],)).fetchone()[0]
            res = pf.store_detected_faces(conn, solo["sha256"], [
                {"norm_bbox": [0.2, 0.2, 0.3, 0.3], "score": 0.9}])
            self.assertEqual(res["stored"], 0)
            rows = conn.execute("SELECT ignored FROM photo_faces WHERE sha256 = ?", (solo["sha256"],)).fetchall()
            self.assertEqual([r[0] for r in rows], [1])
            self.assertEqual(len(rows), before)
            # 다른 자리의 얼굴은 새로 저장됩니다
            res2 = pf.store_detected_faces(conn, solo["sha256"], [
                {"norm_bbox": [0.62, 0.62, 0.2, 0.2], "score": 0.9}])
            self.assertEqual(res2["stored"], 1)
            rows = conn.execute("SELECT ignored FROM photo_faces WHERE sha256 = ? ORDER BY id",
                                (solo["sha256"],)).fetchall()
            self.assertEqual(sorted(int(r[0]) for r in rows), [0, 1])
        finally:
            conn.close()

    def test_unassign_and_move_face_endpoints_update_person_and_tags(self):
        person_a = self.add_person("person_alpha")
        person_b = self.add_person("person_beta")
        photo_a = self.add_photo(faces=[{"person_id": person_a}])
        photo_b = self.add_photo(faces=[{"person_id": person_a}])
        conn = pix.connect(self.db_path)
        try:
            pf._refresh_face_tags(conn, photo_a["sha256"])
            pf._refresh_face_tags(conn, photo_b["sha256"])
            conn.commit()
        finally:
            conn.close()
        fid_a = photo_a["face_ids"][0]
        fid_b = photo_b["face_ids"][0]
        self.make_admin(True)

        # 이 그룹(사람)에서 빼기 → 미분류로
        resp = self.call("post", f"/api/faces/{fid_a}/unassign", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertIsNone(data["person_id"])
        self.assertIsNone(data["cluster_id"])
        self.assertEqual(self.face_row(fid_a), (None, None, "auto", 0))
        self.assertNotIn(("person_alpha", "face"), self.face_tags(photo_a["sha256"]))

        # 다른 사람으로 이동 → person_b 로, source='manual', face 태그도 person_beta 로
        resp = self.call("post", f"/api/faces/{fid_b}/move", json={"person_id": person_b})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertEqual(data["person_id"], person_b)
        self.assertEqual(data["person_name"], "person_beta")
        self.assertEqual(self.face_row(fid_b), (person_b, None, "manual", 0))
        self.assertEqual(self.face_tags(photo_b["sha256"]), {("person_beta", "face")})
        people = {p["name"]: p for p in self.call("get", "/api/faces/people").get_json()["people"]}
        self.assertEqual(people["person_alpha"]["face_count"], 0)
        self.assertEqual(people["person_beta"]["face_count"], 1)

        # 잘못된 요청
        self.assertEqual(self.call("post", f"/api/faces/{fid_b}/move", json={}).status_code, 400)
        self.assertEqual(self.call("post", f"/api/faces/{fid_b}/move",
                                   json={"person_id": 99999}).status_code, 404)
        self.assertEqual(self.call("post", "/api/faces/99999/unassign", json={}).status_code, 404)
        self.assertEqual(self.call("post", "/api/faces/99999/ignore", json={}).status_code, 404)


class FaceModalTemplateTest(unittest.TestCase):
    def test_face_preview_correction_controls_and_wiring(self):
        html = TEMPLATE
        modal = html[html.index('id="facePreviewModal"'):html.index('id="photoShare"')]
        for needle in ('id="facePreviewUnassignBtn"', '↩ 이 그룹에서 빼기',
                       'id="facePreviewMovePerson"', 'id="facePreviewMoveBtn"',
                       'id="facePreviewIgnoreBtn"', '🚫 얼굴 아님 (무시)',
                       'id="facePreviewStatus"'):
            self.assertIn(needle, modal, f"모달에 {needle!r} 가 없습니다")
        for needle in ("function facePreviewUnassign()", "function facePreviewMove()",
                       "function facePreviewIgnore()", "async function facePreviewAction(",
                       "facePreviewAction('unassign'", "facePreviewAction('move'",
                       "facePreviewAction('ignore'", "`/api/faces/${fid}/${kind}`",
                       "renderFacePreviewPeopleSelect()", "loadFacePreviewPeople()",
                       "loadFaceClusters()", "loadFacePeople()"):
            self.assertIn(needle, html, f"템플릿에 {needle!r} 가 없습니다")


if __name__ == "__main__":
    unittest.main()
