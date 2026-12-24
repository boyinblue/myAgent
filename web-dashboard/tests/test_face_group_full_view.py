#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👥 인물 라벨링 그룹 사진 전체 보기 · 그룹에서 제외 회귀 테스트

- 카드 미리보기는 4개만 보여 주더라도, `/api/faces/group` 은 limit/offset 페이지네이션으로 그룹의 모든 얼굴을
  돌려줍니다(>4). 대시보드는 '전체 보기 (N장)' → #faceGroupModal 에서 60개씩 이어서 불러오고 '더 보기' 로 모두 봅니다.
- 얼굴 카드(미리보기·전체 보기)의 '✕ 제외' → POST /api/faces/<face_id>/exclude (관리자 전용):
  person_id=NULL, cluster_id=NULL, ignored=0, cluster_excluded=1 로 그룹에서 빼고 face 태그·그룹 카운트를 즉시 맞춥니다.
- cluster_excluded=1 인 얼굴은 자동 묶기(cluster_unassigned_faces)와 다시 스캔(store_detected_faces)에서
  다시 같은 그룹으로 묶이지 않습니다. 통계(미분류)에는 남고, 얼굴 아님(ignored)과는 구분됩니다.
- 예전 DB 마이그레이션(cluster_excluded 컬럼 추가), 비관리자 403·비관리자 HTML 격리 확인.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_group_full_view.py' -v
"""

import hashlib
import json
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

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import faces as faces_api  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
DAY = "2026-12-18"
DIM = 8


def axis(i, n=DIM):
    v = [0.0] * n
    v[i] = 1.0
    return v


def blend(i, j, w=0.02, n=DIM):
    v = axis(i, n)
    v[j] = w
    return pf.normalize_vec(v)


class FaceGroupCoreTest(unittest.TestCase):
    """DB 헬퍼: 그룹 제외(cluster_excluded) 가 자동 묶기·재스캔에서 유지되는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def add_photo(self, face_specs=()):
        self._n += 1
        sha = hashlib.sha256(f"face-group-full-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, f"{DAY}T09:{self._n:02d}:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            face_ids = []
            for spec in face_specs:
                now = pix.now_iso()
                emb = spec.get("embedding")
                blob = pf.pack_embedding(pf.normalize_vec(emb)) if emb else None
                bbox = spec.get("bbox", (0.2, 0.2, 0.3, 0.3))
                cur = conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (sha, *bbox, float(spec.get("score", 0.9)), blob, spec.get("person_id"),
                     spec.get("cluster_id"), spec.get("source", "auto"), now, now))
                face_ids.append(int(cur.lastrowid))
            conn.commit()
            return {"id": int(pid), "sha256": sha, "face_ids": face_ids}
        finally:
            conn.close()

    def row(self, fid):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(
                "SELECT person_id, cluster_id, COALESCE(ignored, 0), COALESCE(cluster_excluded, 0) "
                "FROM photo_faces WHERE id = ?", (fid,)).fetchone()
            return tuple(r) if r else None
        finally:
            conn.close()

    def test_schema_has_cluster_excluded_and_migrates_old_table(self):
        conn = pix.connect(self.db_path)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")}
            self.assertIn("cluster_excluded", cols)
            self.assertIn("cluster_excluded", photos.SCHEMA_REQUIRED_COLUMNS["photo_faces"])
            # 예전 DB 처럼 컬럼이 없어도 migrate() 가 기본값 0 으로 다시 보탭니다 (기존 행 보존)
            p = self.add_photo([{"embedding": axis(0), "cluster_id": 3}])
            conn.execute("ALTER TABLE photo_faces DROP COLUMN cluster_excluded")
            conn.commit()
            self.assertNotIn("cluster_excluded",
                             {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")})
            pix.migrate(conn)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")}
            self.assertIn("cluster_excluded", cols)
            r = conn.execute("SELECT cluster_id, cluster_excluded FROM photo_faces WHERE id = ?",
                             (p["face_ids"][0],)).fetchone()
            self.assertEqual((r[0], r[1]), (3, 0))
        finally:
            conn.close()

    def test_exclude_from_cluster_is_not_reclustered_and_stays_unassigned(self):
        photos_ = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(6)]
        conn = pix.connect(self.db_path)
        try:
            res = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual(res["cluster_count"], 1)
            self.assertEqual(res["clustered"], 6)
            fid = photos_[0]["face_ids"][0]
            out = pf.exclude_face_from_group(conn, fid)
            self.assertEqual(out["cluster_id"], None)
            self.assertEqual(out["person_id"], None)
            self.assertEqual(out["cluster_excluded"], 1)
            self.assertEqual(self.row(fid), (None, None, 0, 1))
            self.assertEqual(pf.face_stats(conn)["unassigned_count"], 6)   # 얼굴 자체는 미분류로 남음 (무시 아님)
            self.assertEqual(pf.face_stats(conn)["face_count"], 6)

            # 자동 묶기를 다시 돌려도 제외한 얼굴은 다시 묶이지 않습니다
            res2 = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual(res2["clustered"], 5)
            self.assertEqual(res2["cluster_count"], 1)
            self.assertEqual(self.row(fid), (None, None, 0, 1))
            others = [p["face_ids"][0] for p in photos_[1:]]
            cids = {conn.execute("SELECT cluster_id FROM photo_faces WHERE id = ?", (f,)).fetchone()[0] for f in others}
            self.assertEqual(len(cids), 1)
            self.assertNotIn(None, cids)
            self.assertIsNone(conn.execute("SELECT cluster_id FROM photo_faces WHERE id = ?", (fid,)).fetchone()[0])
        finally:
            conn.close()

    def test_exclude_from_person_removes_face_tag_and_blocks_auto_match_on_rescan(self):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('person_alpha', '', ?, ?)",
                               (now, now)).lastrowid
            conn.commit()
        finally:
            conn.close()
        p = self.add_photo([{"embedding": axis(2), "person_id": pid, "source": "manual"}])
        blank = self.add_photo()
        fid = p["face_ids"][0]
        conn = pix.connect(self.db_path)
        try:
            pf._refresh_face_tags(conn, p["sha256"])
            conn.commit()
            self.assertIn(("person_alpha", "face"), {(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (p["sha256"],))})

            pf.exclude_face_from_group(conn, fid)
            self.assertEqual(self.row(fid), (None, None, 0, 1))
            self.assertEqual([r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'face'", (p["sha256"],))], [])

            # 다시 스캔(같은 자리 검출)해도 제외한 얼굴은 되살아나지 않고 중복으로 생기지 않습니다
            res = pf.store_detected_faces(conn, p["sha256"], [
                {"norm_bbox": [0.2, 0.2, 0.3, 0.3], "score": 0.9, "embedding": axis(2)}])
            self.assertEqual(res["stored"], 0)
            self.assertEqual(self.row(fid), (None, None, 0, 1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_faces WHERE sha256 = ?",
                                          (p["sha256"],)).fetchone()[0], 1)
            # 다른 자리의 새 얼굴은 정상 저장됩니다
            res2 = pf.store_detected_faces(conn, blank["sha256"], [
                {"norm_bbox": [0.5, 0.5, 0.2, 0.2], "score": 0.9, "embedding": axis(2)}])
            self.assertEqual(res2["stored"], 1)
        finally:
            conn.close()

    def test_exclude_rejects_unknown_face(self):
        conn = pix.connect(self.db_path)
        try:
            with self.assertRaises(LookupError):
                pf.exclude_face_from_group(conn, 99999)
        finally:
            conn.close()


class FaceGroupApiTest(unittest.TestCase):
    """관리자 API: 4개 초과 전체 조회(페이지네이션), 제외 권한·동작·카운트·재묶기."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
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

    def add_photo(self, face_specs=()):
        self._n += 1
        sha = hashlib.sha256(f"face-group-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, f"{DAY}T09:{self._n:02d}:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            fids = []
            for spec in face_specs:
                now = pix.now_iso()
                emb = spec.get("embedding")
                blob = pf.pack_embedding(pf.normalize_vec(emb)) if emb else None
                cur = conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (sha, *spec.get("bbox", (0.2, 0.2, 0.3, 0.3)), float(spec.get("score", 0.9)), blob,
                     spec.get("person_id"), spec.get("cluster_id"), spec.get("source", "auto"), now, now))
                fids.append(int(cur.lastrowid))
            conn.commit()
            return {"id": int(pid), "sha256": sha, "face_ids": fids}
        finally:
            conn.close()

    def face_row(self, fid):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(
                "SELECT person_id, cluster_id, COALESCE(ignored, 0), COALESCE(cluster_excluded, 0), source "
                "FROM photo_faces WHERE id = ?", (fid,)).fetchone()
            return tuple(r) if r else None
        finally:
            conn.close()

    def test_exclude_endpoint_requires_admin(self):
        p = self.add_photo([{"cluster_id": 1, "embedding": axis(0)}])
        fid = p["face_ids"][0]
        for who in ("anonymous", "user"):
            if who == "user":
                self.make_user()
            else:
                self.make_admin(False)
            resp = self.call("post", f"/api/faces/{fid}/exclude", json={})
            self.assertEqual(resp.status_code, 403)
            data = resp.get_json() or {}
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)
        self.assertEqual(self.face_row(fid)[0:2], (None, 1))

    def test_group_full_list_paginates_beyond_four_faces(self):
        # 사진 7장에 걸친 한 그룹 (미리보기 카드는 4개만 보여줌) + 등록 인물 5장
        photos_ = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(7)]
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
        finally:
            conn.close()
        self.make_admin(True)
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        self.assertEqual(len(clusters), 1)
        c = clusters[0]
        self.assertEqual(c["face_count"], 7)
        self.assertEqual(len(c["sample_face_ids"]), 4)   # 카드 미리보기는 4개 그대로

        # 전체 보기: 4개씩 페이지로 나눠 끝까지 받으면 7개 모두, 중복 없음
        seen = []
        for offset in (0, 4):
            data = self.call("get", f"/api/faces/group?cluster_id={c['cluster_id']}&limit=4&offset={offset}").get_json()
            self.assertEqual(data["total"], 7)
            self.assertEqual(data["photo_count"], 7)
            self.assertEqual(len(data["faces"]), 4 if offset == 0 else 3)
            seen += [f["face_id"] for f in data["faces"]]
        self.assertEqual(sorted(seen), sorted(f["face_ids"][0] for f in photos_))

        # 등록 인물 그룹도 전체 목록(>4)을 페이지로 받을 수 있습니다
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('person_beta', '', ?, ?)",
                               (now, now)).lastrowid
            conn.commit()
        finally:
            conn.close()
        people_photos = [self.add_photo([{"embedding": blend(2, 3), "person_id": pid, "source": "manual"}]) for _ in range(5)]
        people = self.call("get", "/api/faces/people").get_json()["people"]
        pbeta = next(p for p in people if p["name"] == "person_beta")
        self.assertEqual(pbeta["face_count"], 5)
        g1 = self.call("get", f"/api/faces/group?person_id={pid}&limit=3&offset=0").get_json()
        g2 = self.call("get", f"/api/faces/group?person_id={pid}&limit=3&offset=3").get_json()
        self.assertEqual((g1["total"], g1["count"], g2["count"]), (5, 3, 2))
        self.assertEqual(sorted([f["face_id"] for f in g1["faces"] + g2["faces"]]),
                         sorted(f["face_ids"][0] for f in people_photos))

    def test_exclude_cluster_face_api_updates_counts_and_blocks_recluster(self):
        photos_ = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(6)]
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
        finally:
            conn.close()
        self.make_admin(True)
        cid = self.call("get", "/api/faces/clusters").get_json()["clusters"][0]["cluster_id"]
        fid = photos_[0]["face_ids"][0]
        resp = self.call("post", f"/api/faces/{fid}/exclude", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["person_id"], data["cluster_id"], data["ignored"], data["cluster_excluded"]),
                         (None, None, 0, 1))
        self.assertEqual(self.face_row(fid)[0:4], (None, None, 0, 1))

        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        c = next(x for x in clusters if x["cluster_id"] == cid)
        self.assertEqual(c["face_count"], 5)
        self.assertNotIn(fid, c["sample_face_ids"])
        group = self.call("get", f"/api/faces/group?cluster_id={cid}&limit=100").get_json()
        self.assertEqual(group["total"], 5)
        self.assertNotIn(fid, [f["face_id"] for f in group["faces"]])

        # 자동 묶기 재실행 → 제외한 얼굴은 같은 그룹으로 다시 묶이지 않습니다
        resp = self.call("post", "/api/faces/cluster", json={"threshold": 0.45})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["clustered"], 5)
        self.assertEqual(self.face_row(fid)[0:4], (None, None, 0, 1))
        st = self.call("get", "/api/faces/status").get_json()
        self.assertEqual(st["face_count"], 6)
        self.assertEqual(st["unassigned_count"], 6)
        self.assertEqual(st["cluster_count"], 1)

        # 잘못된 요청
        self.assertEqual(self.call("post", "/api/faces/99999/exclude", json={}).status_code, 404)

    def test_exclude_person_face_api_updates_people_and_tag(self):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('person_gamma', '', ?, ?)",
                               (now, now)).lastrowid
            conn.commit()
        finally:
            conn.close()
        photos_ = [self.add_photo([{"embedding": blend(4, 5), "person_id": pid, "source": "manual"}]) for _ in range(3)]
        conn = pix.connect(self.db_path)
        try:
            for p in photos_:
                pf._refresh_face_tags(conn, p["sha256"])
            conn.commit()
        finally:
            conn.close()
        self.make_admin(True)
        fid = photos_[0]["face_ids"][0]
        resp = self.call("post", f"/api/faces/{fid}/exclude", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["previous_person_id"], pid)
        people = self.call("get", "/api/faces/people").get_json()["people"]
        gamma = next(p for p in people if p["name"] == "person_gamma")
        self.assertEqual((gamma["face_count"], gamma["photo_count"]), (2, 2))
        conn = sqlite3.connect(self.db_path)
        try:
            tags = [r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ? AND source = 'face'", (photos_[0]["sha256"],))]
        finally:
            conn.close()
        self.assertEqual(tags, [])
        group = self.call("get", f"/api/faces/group?person_id={pid}").get_json()
        self.assertEqual(group["total"], 2)
        self.assertNotIn(fid, [f["face_id"] for f in group["faces"]])


class FaceGroupTemplateTest(unittest.TestCase):
    """대시보드 UI: 전체 보기 버튼·모달·✕ 제외 버튼·페이지 불러오기 연결, 비관리자 격리."""

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_full_view_modal_markup_and_exclude_buttons(self):
        for needle in ('id="faceGroupModal"', 'id="faceGroupTitle"', 'id="faceGroupGrid"',
                       'id="faceGroupMoreBtn"', 'id="faceGroupMeta"', 'id="faceGroupStatus"',
                       'class="face-group-modal"', 'class="face-group-grid"', 'class="face-group-body"',
                       '더 보기', '닫기'):
            self.assertIn(needle, TEMPLATE, needle)
        modal = TEMPLATE[TEMPLATE.index('id="faceGroupModal"'):TEMPLATE.index('id="photoShare"')]
        self.assertIn('openFaceGroupFull', TEMPLATE)
        self.assertIn('closeFaceGroupFull()', modal)
        self.assertIn('loadMoreFaceGroup()', modal)

    def test_cluster_and_person_cards_have_full_view_and_exclude(self):
        cluster = self._fn("faceClusterCardHtml")
        self.assertIn("openFaceGroupFull('cluster', ${cid})", cluster)
        self.assertIn("전체 보기 (${count.toLocaleString()}장)", cluster)
        self.assertIn("faceThumbsHtml(c.sample_face_ids, 4, 'cluster', cid, true)", cluster)
        thumbs = self._fn("faceThumbsHtml")
        self.assertIn("photo-faces-thumb-exclude", thumbs)
        self.assertIn("excludeFaceFromGroup(${fid}, '${kind}', ${Number(groupId)})", thumbs)
        self.assertIn("✕ 제외", thumbs)
        person = self._fn("facePersonCardHtml")
        self.assertIn("openFaceGroupFull('person', ${pid})", person)
        self.assertIn("excludeFaceFromGroup(${sampleId}, 'person', ${pid})", person)
        self.assertIn("✕ 제외", person)

    def test_group_modal_js_paginates_and_excludes(self):
        self.assertIn("const FACE_GROUP_PAGE_SIZE = 60;", TEMPLATE)
        q = self._fn("faceGroupQuery")
        self.assertIn("limit=${FACE_GROUP_PAGE_SIZE}", q)
        self.assertIn("offset=${Math.max(0, Number(offset) || 0)}", q)
        self.assertIn("faceGroup.kind === 'person' ? 'person_id' : 'cluster_id'", q)
        load = self._fn("loadFaceGroupPage")
        self.assertIn("fetch(`/api/faces/group?${faceGroupQuery(offset)}`", load)
        self.assertIn("faceGroup.faces.push(f)", load)
        self.assertIn("renderFaceGroupModal()", load)
        more = self._fn("loadMoreFaceGroup")
        self.assertIn("loadFaceGroupPage(faceGroup.faces.length)", more)
        excl = self._fn("excludeFaceFromGroup")
        self.assertIn("`/api/faces/${fid}/exclude`", excl)
        self.assertIn("faceGroup.faces = faceGroup.faces.filter((f) => Number(f.face_id) !== fid)", excl)
        self.assertIn("renderFaceGroupModal()", excl)
        self.assertIn("loadFaceClusters(true)", excl)
        self.assertIn("loadFacePeople(true)", excl)
        self.assertIn("loadFaceStatus()", excl)
        # 뷰어 확대 모달의 '이 그룹에서 빼기' 도 같은 제외(exclude) 규칙을 씁니다
        self.assertIn("facePreviewAction('exclude'", self._fn("facePreviewUnassign"))
        self.assertIn("'facePreviewModal', 'faceGroupModal', 'photoShare'", TEMPLATE)
        self.assertIn("if (shown('faceGroupModal') && !shown('facePreviewModal'))", TEMPLATE)

    def test_group_modal_is_admin_only_in_rendered_html(self):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "viewer"
            session["display_name"] = "일반 사용자"
            session["role"] = "user"
            session["admin_authenticated"] = False
            html = render_template("dashboard.html", server_git={},
                                   current_user={"username": "viewer", "display_name": "일반 사용자", "role": "user"},
                                   is_admin_user=False)
        # 본문(스타일 뒤 ~ 스크립트 앞)에 모달 DOM 이 없어야 합니다 (CSS·스크립트는 공용)
        script_at = html.index("<script>\n")
        body = html[html[:script_at].index("</style>"):script_at]
        self.assertNotIn('id="faceGroupModal"', body)
        self.assertNotIn("face-group-grid", body)
        # 관리자 화면에는 그대로 있습니다
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template as rt, session as sess2
            sess2["authenticated"] = True
            sess2["username"] = "boss"
            sess2["display_name"] = "관리자"
            sess2["role"] = "admin"
            sess2["admin_authenticated"] = True
            admin_html = rt("dashboard.html", server_git={},
                            current_user={"username": "boss", "display_name": "관리자", "role": "admin"},
                            is_admin_user=True)
        self.assertIn('id="faceGroupModal"', admin_html)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
