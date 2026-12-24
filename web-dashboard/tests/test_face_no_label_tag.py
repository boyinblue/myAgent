#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🚫 '라벨링금지' 태그 연동 · 분류 상세 '이 사진 라벨링 안 함' 회귀 테스트

- 사진에 '라벨링금지' 태그가 붙으면(공백 정규화 후 정확히 '라벨링금지') 그 사진의 얼굴은
  얼굴 스캔(scan_candidates·pending_scan_candidates·scan_scope_count·store_detected_faces·rescan) ·
  미분류 클러스터(cluster_unassigned_faces) · 상태 통계(face_stats) ·
  미분류 그룹/분류 상세(/api/faces/clusters · /api/faces/group · /api/faces/photo) ·
  인물 추천 후보(자동 일치 참조 임베딩 _load_people_embeddings)에서 빠진다.
  얼굴 행(photo_faces)은 지우지 않고, 태그를 떼면 다시 대상으로 돌아온다.
- 태그를 붙이면 이름 없는 얼굴(cluster_id)을 미분류 그룹에서 즉시 빼고(sync_photo_label_tag),
  photo_history 에 face_excluded 기록을 남긴다.
- POST /api/faces/photo/<photo_id>/no-label (관리자 전용):
    그 사진에 '라벨링금지'(source='user') 태그를 붙이고 그 사진만 라벨링에서 뺀다
    (다른 사진의 얼굴·그룹은 그대로). 응답에 그룹 남은 수·상태 숫자를 담아 제자리 갱신한다.
  DELETE = 태그 제거. 비관리자 403.
- 대시보드 분류 상세(얼굴 그룹 전체 보기 · 얼굴 확대 모달)에 '🚫 이 사진 라벨링 안 함' 버튼/핸들러가
  있고, 성공 시 전체 리로드 없이 그 사진 카드만 페이드 제거 + 카운트 제자리 갱신, 실패 시 DOM 유지·버튼 원복.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_face_no_label_tag.py' -v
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
import photo_system_tags as pst  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TAG = "인물라벨링금지"
DIM = 8

try:
    import quickjs  # noqa: E402
except ImportError:  # pragma: no cover
    quickjs = None


def axis(i, n=DIM):
    v = [0.0] * n
    v[i] = 1.0
    return v


def blend(i, j, w=0.01, n=DIM):
    v = axis(i, n)
    v[j] = w
    return pf.normalize_vec(v)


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


class NoLabelTagCoreTest(unittest.TestCase):
    """DB 헬퍼: '라벨링금지' 태그가 붙은 사진이 스캔·묶기·통계·참조 임베딩에서 빠지는지."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def add_photo(self, face_specs=(), media_type="image"):
        self._n += 1
        sha = hashlib.sha256(f"no-label-tag-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', ?, '2026-12-22T09:00:00', ?)",
                (sha, media_type, pix.now_iso())).lastrowid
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

    def add_tag(self, sha, tag=TAG, source="user"):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT OR REPLACE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                         (sha, tag, source))
            conn.commit()
        finally:
            conn.close()

    def remove_tag(self, sha, tag=TAG):
        conn = pix.connect(self.db_path)
        try:
            conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND tag = ?", (sha, tag))
            conn.commit()
        finally:
            conn.close()

    def face_row(self, fid):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(
                "SELECT person_id, cluster_id, COALESCE(ignored, 0), COALESCE(cluster_excluded, 0) "
                "FROM photo_faces WHERE id = ?", (fid,)).fetchone()
            return tuple(r) if r else None
        finally:
            conn.close()

    def test_tag_normalization_helpers(self):
        self.assertEqual(pf.NO_LABEL_TAG, TAG)
        self.assertEqual(TAG, "인물라벨링금지")
        for raw in ("인물라벨링금지", " 인물라벨링금지 ", "#인물라벨링금지", " #인물라벨링금지 "):
            self.assertEqual(pst.normalize_tag(raw), TAG, raw)
            self.assertTrue(pf.is_no_label_tag(raw), raw)
        # 예전 이름 '라벨링금지' 와 다른 별칭도 같은 태그로 계속 호환합니다
        for raw in ("라벨링금지", " #라벨링금지 ", "인물 라벨링 금지", "얼굴라벨링금지"):
            self.assertEqual(pst.normalize_tag(raw), TAG, raw)
            self.assertTrue(pf.is_no_label_tag(raw), raw)
        # 저장 모양(소문자 정리)은 예전 규칙 그대로입니다
        self.assertEqual(pf.normalize_tag(" #라벨링금지 "), "라벨링금지")
        for raw in ("라벨링안함", "라벨링금지2", "인물라벨링", "", None):
            self.assertFalse(pf.is_no_label_tag(raw), raw)

    def test_legacy_label_tag_row_still_blocks_faces(self):
        p = self.add_photo([{"embedding": axis(0)}])
        self.add_tag(p["sha256"], tag="라벨링금지")   # 백필 전 예전 이름 행
        conn = pix.connect(self.db_path)
        try:
            self.assertTrue(pf.photo_has_no_label_tag(conn, p["sha256"]))
            self.assertNotIn(p["id"], [r[0] for r in pf.scan_candidates(conn)])
            self.assertEqual(pf.face_stats(conn)["unassigned_count"], 0)
            self.assertTrue(pf.store_detected_faces(conn, p["sha256"], {"faces": []}).get("blocked"))
            res = pf.block_photo_labeling(conn, p["sha256"])
            self.assertEqual(res["tag"], TAG)
            tags = [r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ?", (p["sha256"],))]
            self.assertEqual(tags, [TAG])   # 예전 이름 행은 정식 이름으로 흡수됩니다
            pf.unblock_photo_labeling(conn, p["sha256"])
            self.assertFalse(pf.photo_has_no_label_tag(conn, p["sha256"]))
        finally:
            conn.close()

    def test_scan_candidates_and_scope_skip_tagged_photo(self):
        p1 = self.add_photo()
        p2 = self.add_photo()
        self.add_tag(p1["sha256"])
        conn = pix.connect(self.db_path)
        try:
            s1 = pf.scan_candidates(conn)
            self.assertEqual([r["id"] for r in s1], [p2["id"]])
            self.assertEqual([r["id"] for r in pf.pending_scan_candidates(conn)], [p2["id"]])
            self.assertEqual(pf.scan_scope_count(conn), 1)
            # 태그를 떼면 다시 스캔 후보·대상 수에 들어옵니다
            self.remove_tag(p1["sha256"])
            self.assertEqual(sorted(r["id"] for r in pf.scan_candidates(conn)), sorted([p1["id"], p2["id"]]))
            self.assertEqual(pf.scan_scope_count(conn), 2)
        finally:
            conn.close()

    def test_store_detected_faces_skips_tagged_photo(self):
        p = self.add_photo()
        self.add_tag(p["sha256"])
        conn = pix.connect(self.db_path)
        try:
            res = pf.store_detected_faces(conn, p["sha256"], [{"bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9,
                                                                "embedding": axis(0)}])
            self.assertTrue(res.get("blocked"))
            self.assertEqual(res["stored"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_faces WHERE sha256 = ?",
                                          (p["sha256"],)).fetchone()[0], 0)
            # 태그를 떼면 정상 저장됩니다
            self.remove_tag(p["sha256"])
            res = pf.store_detected_faces(conn, p["sha256"], [{"bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9,
                                                                "embedding": axis(0)}])
            self.assertEqual((res["stored"], res.get("blocked")), (1, None))
        finally:
            conn.close()

    def test_cluster_and_stats_skip_tagged_photo_and_restore_when_removed(self):
        ps = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(3)]
        self.add_tag(ps[0]["sha256"])
        conn = pix.connect(self.db_path)
        try:
            res = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual((res["clustered"], res["cluster_count"]), (2, 1))
            # 태그가 붙은 사진의 얼굴은 묶이지 않고 cluster_id 도 비어 있습니다 (얼굴 행은 그대로)
            self.assertEqual(self.face_row(ps[0]["face_ids"][0]), (None, None, 0, 0))
            self.assertIsNotNone(self.face_row(ps[1]["face_ids"][0])[1])
            st = pf.face_stats(conn)
            self.assertEqual((st["face_count"], st["unassigned_count"], st["cluster_count"]), (2, 2, 1))
            # 다시 묶어도 태그가 붙은 사진은 빠집니다
            res = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual(res["clustered"], 2)
            # 태그를 떼면 통계에 다시 들어오고 다음 묶기에서 다시 묶입니다
            self.remove_tag(ps[0]["sha256"])
            st = pf.face_stats(conn)
            self.assertEqual((st["face_count"], st["unassigned_count"]), (3, 3))
            res = pf.cluster_unassigned_faces(conn, 0.45)
            self.assertEqual(res["clustered"], 3)
            self.assertIsNotNone(self.face_row(ps[0]["face_ids"][0])[1])
        finally:
            conn.close()

    def test_face_stats_exclude_labeled_faces_of_tagged_photo(self):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('Ann', '', ?, ?)",
                               (now, now)).lastrowid
            conn.commit()
        finally:
            conn.close()
        p1 = self.add_photo([{"embedding": axis(0), "person_id": pid, "source": "manual"}])
        p2 = self.add_photo([{"embedding": axis(1), "person_id": pid, "source": "manual"}])
        conn = pix.connect(self.db_path)
        try:
            st = pf.face_stats(conn)
            self.assertEqual((st["face_count"], st["labeled_count"], st["unassigned_count"]), (2, 2, 0))
            self.add_tag(p1["sha256"])
            st = pf.face_stats(conn)
            self.assertEqual((st["face_count"], st["labeled_count"], st["unassigned_count"]), (1, 1, 0))
            # 얼굴 행·사람 연결은 지우지 않습니다
            self.assertEqual(self.face_row(p1["face_ids"][0])[0], pid)
            # 자동 일치 참조 임베딩(인물 추천 후보)에서도 빠집니다
            refs = pf._load_people_embeddings(conn)
            self.assertEqual(len(refs.get(pid, [])), 1)
            self.assertEqual(pf._person_totals(conn, pid), (1, 1))
        finally:
            conn.close()

    def test_sync_and_block_helpers_clear_cluster_and_record_history(self):
        ps = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(2)]
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
            cid = self.face_row(ps[0]["face_ids"][0])[1]
            self.assertIsNotNone(cid)
            res = pf.block_photo_labeling(conn, ps[0]["sha256"])
            self.assertEqual((res["blocked"], res["cleared"], res["tag"]), (True, 1, TAG))
            self.assertEqual(self.face_row(ps[0]["face_ids"][0])[:2], (None, None))
            self.assertEqual(self.face_row(ps[1]["face_ids"][0])[:2], (None, cid))   # 다른 사진은 그대로
            hist = conn.execute(
                "SELECT event_type, detail FROM photo_history WHERE photo_id = ? ORDER BY id DESC",
                (ps[0]["id"],)).fetchone()
            self.assertEqual(hist[0], "face_excluded")
            self.assertIn(TAG, hist[1])
            res = pf.unblock_photo_labeling(conn, ps[0]["sha256"])
            self.assertEqual((res["blocked"], res["tag_removed"]), (False, True))
            self.assertEqual(pf.face_stats(conn)["unassigned_count"], 2)
            # sync_photo_label_tag 는 태그가 있을 때만 cluster_id 를 비웁니다
            conn.execute("INSERT OR REPLACE INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'user')",
                         (ps[1]["sha256"], TAG))
            conn.commit()
            self.assertEqual(pf.sync_photo_label_tag(conn, ps[1]["sha256"]),
                             {"blocked": True, "cleared": 1})
            conn.commit()   # sync_photo_label_tag 는 부르는 쪽 트랜잭션 안에서 돌도록 커밋하지 않습니다
            self.assertEqual(self.face_row(ps[1]["face_ids"][0])[:2], (None, None))
            conn.execute("DELETE FROM photo_tags WHERE sha256 = ? AND tag = ?", (ps[1]["sha256"], TAG))
            conn.commit()
            self.assertEqual(pf.sync_photo_label_tag(conn, ps[1]["sha256"]), {"blocked": False, "cleared": 0})
        finally:
            conn.close()


class NoLabelTagApiTest(unittest.TestCase):
    """관리자 API: '이 사진 라벨링 안 함' · 태그 연동(설명·태그 저장, 일괄 태그) · 권한."""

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
        photos._invalidate_caches()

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
        sha = hashlib.sha256(f"no-label-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2026-12-22T10:00:00', ?)", (sha, pix.now_iso())).lastrowid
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

    def add_person(self, name):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES (?, '', ?, ?)",
                               (name, now, now)).lastrowid
            conn.commit()
            return int(pid)
        finally:
            conn.close()

    def tags_of(self, sha):
        conn = sqlite3.connect(self.db_path)
        try:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        finally:
            conn.close()

    def face_row(self, fid):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(
                "SELECT person_id, cluster_id, COALESCE(ignored, 0), COALESCE(cluster_excluded, 0) "
                "FROM photo_faces WHERE id = ?", (fid,)).fetchone()
            return tuple(r) if r else None
        finally:
            conn.close()

    def cluster_photos(self, n=3):
        ps = [self.add_photo([{"embedding": blend(0, 1, 0.01 * i)}]) for i in range(n)]
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
        finally:
            conn.close()
        return ps

    def test_photo_no_label_endpoint_requires_admin(self):
        p = self.add_photo([{"embedding": axis(0), "cluster_id": 1}])
        for who in ("anonymous", "user"):
            if who == "user":
                self.make_user()
            else:
                self.make_admin(False)
            resp = self.call("post", f"/api/faces/photo/{p['id']}/no-label", json={})
            self.assertEqual(resp.status_code, 403)
            data = resp.get_json() or {}
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)
            self.assertEqual(self.tags_of(p["sha256"]), {})
            self.assertEqual(self.call("delete", f"/api/faces/photo/{p['id']}/no-label").status_code, 403)
        self.make_admin(True)
        self.assertEqual(self.call("post", "/api/faces/photo/99999/no-label", json={}).status_code, 404)

    def test_photo_no_label_adds_tag_and_excludes_only_that_photo(self):
        ps = self.cluster_photos(3)
        self.make_admin(True)
        cid = self.call("get", "/api/faces/clusters").get_json()["clusters"][0]["cluster_id"]
        target = ps[1]
        resp = self.call("post", f"/api/faces/photo/{target['id']}/no-label",
                         json={"kind": "cluster", "group_id": cid})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:400])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["blocked"])
        self.assertEqual(data["tag"], TAG)
        self.assertEqual(data["cleared"], 1)
        self.assertEqual((data["cluster_id"], data["cluster_face_count"], data["cluster_photo_count"],
                          data["cluster_removed"]), (cid, 2, 2, False))
        self.assertEqual(data["stats"]["face_count"], 2)
        self.assertEqual((data["stats"]["labeled_count"], data["stats"]["unassigned_count"],
                          data["stats"]["cluster_count"]), (0, 2, 1))
        # 태그는 source='user' 로 붙고, 그 사진의 얼굴만 미분류에서 빠집니다 (얼굴 행은 그대로)
        self.assertEqual(self.tags_of(target["sha256"]), {TAG: "user"})
        self.assertEqual(self.face_row(target["face_ids"][0])[:2], (None, None))
        self.assertEqual([self.face_row(p["face_ids"][0])[:2] for p in (ps[0], ps[2])],
                         [(None, cid), (None, cid)])
        # 목록·상세에서 빠집니다
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        c = next(x for x in clusters if x["cluster_id"] == cid)
        self.assertEqual((c["face_count"], c["photo_count"]), (2, 2))
        self.assertNotIn(target["face_ids"][0], c["sample_face_ids"])
        group = self.call("get", f"/api/faces/group?cluster_id={cid}&limit=100").get_json()
        self.assertEqual((group["total"], group["photo_count"]), (2, 2))
        self.assertNotIn(target["face_ids"][0], [f["face_id"] for f in group["faces"]])
        photo_faces = self.call("get", f"/api/faces/photo/{target['id']}").get_json()
        self.assertEqual(photo_faces["count"], 0)
        # 기록
        conn = sqlite3.connect(self.db_path)
        try:
            hist = conn.execute(
                "SELECT event_type, detail FROM photo_history WHERE photo_id = ? ORDER BY id DESC",
                (target["id"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(hist[0], "face_excluded")
        self.assertIn(TAG, hist[1])
        # DELETE = 태그 제거 → 다시 대상으로
        resp = self.call("delete", f"/api/faces/photo/{target['id']}/no-label")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["stats"]["face_count"], 3)
        self.assertEqual(self.tags_of(target["sha256"]), {})
        self.assertEqual(self.call("post", "/api/faces/cluster", json={"threshold": 0.45}).status_code, 200)
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        self.assertEqual(clusters[0]["face_count"], 3)

    def test_photo_no_label_last_cluster_face_and_person_group(self):
        p = self.add_photo([{"embedding": axis(0)}])
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
        finally:
            conn.close()
        self.make_admin(True)
        cid = self.call("get", "/api/faces/clusters").get_json()["clusters"][0]["cluster_id"]
        data = self.call("post", f"/api/faces/photo/{p['id']}/no-label",
                         json={"kind": "cluster", "group_id": cid}).get_json()
        self.assertEqual((data["cluster_face_count"], data["cluster_photo_count"], data["cluster_removed"]),
                         (0, 0, True))
        self.assertEqual(self.call("get", "/api/faces/clusters").get_json()["clusters"], [])
        self.assertEqual(self.call("get", "/api/faces/status").get_json()["cluster_count"], 0)

        # 등록 인물 그룹: 그 사진만 빠지고 다른 사진·사람 연결은 그대로
        pid = self.add_person("Ann")
        a = self.add_photo([{"embedding": axis(0), "person_id": pid, "source": "manual"}])
        b = self.add_photo([{"embedding": axis(1), "person_id": pid, "source": "manual"}])
        conn = pix.connect(self.db_path)
        try:
            for x in (a, b):
                pf._refresh_face_tags(conn, x["sha256"])
            conn.commit()
        finally:
            conn.close()
        data = self.call("post", f"/api/faces/photo/{a['id']}/no-label",
                         json={"kind": "person", "group_id": pid}).get_json()
        self.assertEqual((data["person_id"], data["person_face_count"], data["person_photo_count"]),
                         (pid, 1, 1))
        self.assertEqual(self.face_row(a["face_ids"][0])[0], pid)   # 사람 연결·얼굴 행은 유지
        people = self.call("get", "/api/faces/people").get_json()["people"]
        ann = next(x for x in people if x["id"] == pid)
        self.assertEqual((ann["face_count"], ann["photo_count"]), (1, 1))
        group = self.call("get", f"/api/faces/group?person_id={pid}&limit=100").get_json()
        self.assertEqual((group["total"], group["photo_count"]), (1, 1))
        self.assertEqual([f["face_id"] for f in group["faces"]], b["face_ids"])

    def test_notes_and_bulk_tags_sync_no_label_tag(self):
        ps = self.cluster_photos(3)
        self.make_admin(True)
        cid = self.call("get", "/api/faces/clusters").get_json()["clusters"][0]["cluster_id"]
        target = ps[0]
        # 설명·태그 저장: 공백·# 이 붙어도 기존 태그 규칙대로 '라벨링금지' 로 정규화되어 저장됩니다
        resp = self.call("put", f"/api/photos/{target['id']}/notes",
                         json={"note": "", "tags": [" #라벨링금지 "], "links": []})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(self.tags_of(target["sha256"]), {TAG: "user"})
        self.assertEqual(self.face_row(target["face_ids"][0])[:2], (None, None))
        group = self.call("get", f"/api/faces/group?cluster_id={cid}&limit=100").get_json()
        self.assertEqual(group["total"], 2)
        self.assertEqual(self.call("get", "/api/faces/status").get_json()["unassigned_count"], 2)
        # 태그를 빼면 다시 대상으로
        resp = self.call("put", f"/api/photos/{target['id']}/notes",
                         json={"note": "", "tags": [], "links": []})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.call("get", "/api/faces/status").get_json()["unassigned_count"], 3)

        # 일괄 태그: 붙이면 미분류 그룹에서 빠지고, 떼면 다시 들어옵니다
        resp = self.call("post", "/api/photos/bulk/tags",
                         json={"ids": [target["id"]], "add": [TAG], "remove": []})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(self.tags_of(target["sha256"]), {TAG: "user"})
        self.assertEqual(self.face_row(target["face_ids"][0])[:2], (None, None))
        self.assertEqual(self.call("get", "/api/faces/status").get_json()["unassigned_count"], 2)
        resp = self.call("post", "/api/photos/bulk/tags",
                         json={"ids": [target["id"]], "add": [], "remove": [TAG]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(target["sha256"]), {})
        self.assertEqual(self.call("get", "/api/faces/status").get_json()["unassigned_count"], 3)

    def test_rescan_and_move_refuse_no_label_tag_photo(self):
        pid = self.add_person("Ann")
        p = self.add_photo([{"embedding": axis(0), "person_id": pid, "source": "manual"}])
        other = self.add_photo([{"embedding": axis(1), "cluster_id": 5}])
        self.make_admin(True)
        self.assertEqual(self.call("post", f"/api/faces/photo/{p['id']}/no-label", json={}).status_code, 200)
        resp = self.call("post", "/api/faces/rescan", json={"photo_id": p["id"]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(TAG, resp.get_json()["error"])
        resp = self.call("post", f"/api/faces/{other['face_ids'][0]}/move", json={"person_id": pid})
        self.assertEqual(resp.status_code, 200)
        # 라벨링금지 사진의 얼굴은 다른 사람으로 옮길 수 없습니다
        resp = self.call("post", f"/api/faces/{p['face_ids'][0]}/move", json={"person_id": pid})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(TAG, resp.get_json()["error"])


class NoLabelTagTemplateTest(unittest.TestCase):
    """대시보드 분류 상세: '🚫 이 사진 라벨링 안 함' 버튼·핸들러·제자리 갱신 배선 확인."""

    def test_preview_modal_has_photo_nolabel_button_admin_only(self):
        self.assertIn('id="facePreviewPhotoNoLabelBtn"', TEMPLATE)
        self.assertIn("🚫 이 사진 라벨링 안 함", TEMPLATE)
        self.assertIn("onclick=\"facePreviewPhotoNoLabel()\"", TEMPLATE)
        # 모달 본문에서 관리자에게만 내려갑니다
        modal = TEMPLATE[TEMPLATE.index('id="facePreviewModal"'):TEMPLATE.index('id="faceGroupModal"')]
        self.assertIn("facePreviewPhotoNoLabelBtn", modal)
        self.assertIn("{% if is_admin_user %}", modal)
        controls = _fn("updateFacePreviewControls")
        self.assertIn("facePreviewPhotoNoLabelBtn", controls)
        self.assertIn("photoNoBtn.disabled = disabled || !face || !face.photo_id", controls)

    def test_group_item_has_photo_nolabel_button(self):
        item = _fn("faceGroupItemHtml")
        self.assertIn('data-photo="${pid}"', item)
        self.assertIn("blockFaceGroupPhoto(this, ${pid})", item)
        self.assertIn("🚫 이 사진 라벨링 안 함", item)
        self.assertIn("face-group-nolabel", item)
        self.assertIn(".face-group-item.face-card-leaving", TEMPLATE)
        self.assertIn(".face-group-nolabel", TEMPLATE)
        self.assertIn(".face-preview-photo-nolabel", TEMPLATE)

    def test_handlers_call_photo_no_label_api(self):
        group = _fn("blockFaceGroupPhoto")
        self.assertIn("`/api/faces/photo/${pid}/no-label`", group)
        self.assertIn("body: JSON.stringify({ kind, group_id: gid })", group)
        self.assertIn("faceApplyPhotoNoLabel(pid, kind, gid, data || {})", group)
        self.assertIn("if (btn) btn.disabled = true", group)
        self.assertIn("if (btn) btn.disabled = false", group)
        self.assertIn("alert('❌ ' + e.message)", group)
        preview = _fn("facePreviewPhotoNoLabel")
        self.assertIn("`/api/faces/photo/${pid}/no-label`", preview)
        self.assertIn("body: JSON.stringify({ kind, group_id: gid })", preview)
        self.assertIn("faceApplyPhotoNoLabel(pid, kind, gid, data || {})", preview)
        self.assertIn("facePreview.busy = true", preview)
        self.assertIn("facePreview.busy = false", preview)
        self.assertIn("facePreviewStatus(e.message || '실패했습니다.', true)", preview)
        self.assertIn("alert('❌ ' + (e && e.message ? e.message : e))", preview)

    def test_inplace_helper_does_not_reload_whole_lists(self):
        src = _fn("faceApplyPhotoNoLabel")
        for forbidden in ("loadFaceStatus", "loadFaceClusters", "loadFacePeople",
                          "reloadPhotos", "loadPhotoFacets"):
            self.assertNotIn(forbidden, src, forbidden)
        self.assertIn("renderFaceStatus()", src)
        self.assertIn("faceRemoveCardInPlace(card, () => faceSyncEmpty('photoFaceClusters'))", src)
        self.assertIn("faceSetClusterCount(groupId, faces, Number(info.cluster_photo_count) || 0)", src)
        self.assertIn("faceSetPersonCount(groupId, Number(info.person_face_count) || 0", src)
        self.assertIn("faceRemoveCardInPlace(items[i])", src)
        self.assertIn("faceGroupUpdateMeta()", src)
        self.assertIn("closeFacePreview()", src)
        self.assertIn("renderFacePreview()", src)
        meta = _fn("faceGroupUpdateMeta")
        for forbidden in ("innerHTML", "loadFace"):
            self.assertNotIn(forbidden, meta, forbidden)
        render = _fn("renderFaceGroupModal")
        self.assertIn("faceGroupUpdateMeta()", render)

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
    "faceClusterPhotoCount", "faceSetPersonCount", "faceSetClusterCount", "facePersonInfo",
    "faceApplyPhotoNoLabel", "faceGroupUpdateMeta", "renderFaceGroupModal", "faceGroupItemHtml",
    "facePreviewTakenText", "blockFaceGroupPhoto", "facePreviewPhotoNoLabel",
    "updateFacePreviewControls", "facePreviewStatus",
]

PRELUDE = r"""
var window = {};
var reloadCalls = [];
function loadFaceStatus() { reloadCalls.push('status'); }
function loadFaceClusters() { reloadCalls.push('clusters'); }
function loadFacePeople() { reloadCalls.push('people'); }
function reloadPhotos() { reloadCalls.push('photos'); }
function loadPhotoFacets() { reloadCalls.push('facets'); }
function renderFacePreview() { window.previewRenders = (window.previewRenders || 0) + 1; }
function closeFacePreview() { window.previewCloses = (window.previewCloses || 0) + 1; facePreview.faces = []; facePreview.total = 0; }
var alerts = [];
function alert(m) { alerts.push(String(m)); }
var confirmReply = true;
function confirm(m) { window.confirmMsgs = window.confirmMsgs || []; window.confirmMsgs.push(String(m)); return confirmReply; }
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
  this._innerHTML = '';
  this.htmlWrites = 0;
  this.inserted = [];
  var self = this;
  this.classList = {
    add: function (c) { if (self._classes.indexOf(c) < 0) self._classes.push(c); },
    remove: function (c) { var i = self._classes.indexOf(c); if (i >= 0) self._classes.splice(i, 1); },
    contains: function (c) { return self._classes.indexOf(c) >= 0; },
    toggle: function (c, on) { if (on === undefined) on = !this.contains(c); if (on) this.add(c); else this.remove(c); return on; }
  };
}
FakeEl.prototype.appendChild = function (ch) { ch.parentNode = this; this.children.push(ch); return ch; };
FakeEl.prototype.removeChild = function (ch) {
  var i = this.children.indexOf(ch);
  if (i >= 0) this.children.splice(i, 1);
  ch.parentNode = null;
  return ch;
};
FakeEl.prototype.remove = function () { if (this.parentNode) this.parentNode.removeChild(this); };
FakeEl.prototype.matchesSel = function (sel) {
  var s = String(sel || '').trim();
  if (!s) return false;
  var m = /^\.([A-Za-z0-9_-]+)/.exec(s);
  if (m) {
    if (this._classes.indexOf(m[1]) < 0) return false;
    s = s.slice(m[0].length);
  }
  while (s.length) {
    var dm = /^\[data-([A-Za-z0-9_-]+)="([^"]*)"\]/.exec(s);
    if (!dm) return false;
    if (String(this.dataset[dm[1]]) !== dm[2]) return false;
    s = s.slice(dm[0].length);
  }
  return true;
};
FakeEl.prototype.querySelectorAll = function (sel) {
  var out = [];
  for (var i = 0; i < this.children.length; i++) {
    var ch = this.children[i];
    if (ch.matchesSel(sel)) out.push(ch);
    var deep = ch.querySelectorAll(sel);
    for (var j = 0; j < deep.length; j++) out.push(deep[j]);
  }
  return out;
};
FakeEl.prototype.querySelector = function (sel) {
  var all = this.querySelectorAll(sel);
  return all.length ? all[0] : null;
};
FakeEl.prototype.insertAdjacentHTML = function (pos, html) {
  var logEl = (pos === 'beforebegin' && this.parentNode) ? this.parentNode : this;
  logEl.inserted.push({ pos: pos, html: html });
  var ch = null;
  if (html.indexOf('face-group-item') >= 0) {
    var mf = /data-face="(\d+)"/.exec(html);
    var mp = /data-photo="(\d+)"/.exec(html);
    if (mf) ch = new FakeEl('', ['face-group-item'], { face: mf[1], photo: mp ? mp[1] : '' });
  } else if (html.indexOf('photo-faces-empty') >= 0) {
    ch = new FakeEl('', ['photo-faces-empty'], {});
  } else if (html.indexOf('photo-faces-card') >= 0) {
    var mc = /data-cluster="(\d+)"/.exec(html);
    if (mc) ch = new FakeEl('', ['photo-faces-card'], { cluster: mc[1] });
  } else if (html.indexOf('photo-faces-person') >= 0) {
    var mpp = /data-person="(\d+)"/.exec(html);
    if (mpp) ch = new FakeEl('', ['photo-faces-person'], { person: mpp[1] });
  }
  if (ch) { if (pos === 'beforeend') this.appendChild(ch); else if (pos === 'beforebegin' && this.parentNode) this.parentNode.appendChild(ch); }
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
    if (s.charAt(0) === '#') return elements[s.slice(1)] || null;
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
    var s = String(sel).trim();
    var sp = s.indexOf(' ');
    if (sp >= 0 && s.charAt(0) === '#') {
      var root = elements[s.slice(1, sp)];
      return root ? root.querySelectorAll(s.slice(sp + 1)) : [];
    }
    var out = [];
    var ids = Object.keys(elements);
    for (var i = 0; i < ids.length; i++) {
      var el = elements[ids[i]];
      if (el.matchesSel(s)) out.push(el);
      var deep = el.querySelectorAll(s);
      for (var j = 0; j < deep.length; j++) if (out.indexOf(deep[j]) < 0) out.push(deep[j]);
    }
    return out;
  }
};

var faceState, facePreview, faceGroup;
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
  var cnt = new FakeEl('', ['photo-faces-count'], {});
  cnt.tagName = 'span';
  cnt.textContent = photoCount + '장' + (faceCount && faceCount !== photoCount ? ' · 얼굴 ' + faceCount + '개' : '');
  var full = new FakeEl('', ['photo-faces-full-btn'], {});
  full.tagName = 'button';
  full.textContent = '전체 보기 (' + photoCount + '장)';
  card.appendChild(cnt);
  card.appendChild(full);
  return card;
}

function mkItem(faceId, photoId) {
  return new FakeEl('', ['face-group-item'], { face: String(faceId), photo: String(photoId) });
}

function setupWorld() {
  buildFaceState();
  elements = {};
  reloadCalls = []; alerts = []; adminCalls = []; timers = [];
  window.previewRenders = 0; window.previewCloses = 0; window.confirmMsgs = [];
  confirmReply = true;
  adminReply = { resp: { ok: true, status: 200 }, data: {} };
  mkEl('photoFacesStatus'); mkEl('photoFacesCount');
  mkEl('photoFacesEngine').hidden = true;
  var clusters = mkEl('photoFaceClusters');
  clusters.appendChild(mkClusterCard(7, 3, 4));
  clusters.appendChild(mkClusterCard(8, 2, 2));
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
  var pm = mkEl('facePreviewModal'); pm.style.display = 'none';
  mkEl('facePreviewUnassignBtn'); mkEl('facePreviewIgnoreBtn'); mkEl('facePreviewPhotoNoLabelBtn');
  mkEl('facePreviewMovePerson'); mkEl('facePreviewMoveBtn'); mkEl('facePreviewStatus');
  var gm = mkEl('faceGroupModal'); gm.style.display = 'none';
  mkEl('faceGroupTitle'); mkEl('faceGroupMeta'); mkEl('faceGroupStatus'); mkEl('faceGroupMoreBtn');
  mkEl('faceGroupGrid');
  facePreview = { kind: null, groupId: null, faces: [], total: 0, index: 0, mode: 'crop',
    token: 1, loading: false, pendingFaceId: null, people: [], busy: false, selectFaceId: null };
  faceGroup = { kind: null, id: null, label: '', faces: [], total: 0, photoCount: 0, loading: false, token: 1 };
}

function snapshot() {
  var es = elements;
  var cc = es.photoFaceClusters.querySelectorAll('.photo-faces-card');
  var grid = es.faceGroupGrid;
  return {
    reloadCalls: reloadCalls,
    alerts: alerts,
    adminCalls: adminCalls.map(function (c) { return c.url; }),
    adminBodies: adminCalls.map(function (c) { return c.opts && c.opts.body ? c.opts.body : ''; }),
    adminMethods: adminCalls.map(function (c) { return c.opts ? c.opts.method : ''; }),
    timers: timers,
    confirmMsgs: window.confirmMsgs,
    clusters: faceState.clusters.map(function (c) { return { cluster_id: c.cluster_id, count: c.count, photo_count: c.photo_count, face_count: c.face_count }; }),
    people: faceState.people.map(function (p) { return { id: p.id, face_count: p.face_count, photo_count: p.photo_count, count: p.count }; }),
    status: { face_count: faceState.status.face_count, labeled_count: faceState.status.labeled_count,
      unassigned_count: faceState.status.unassigned_count, people_count: faceState.status.people_count,
      cluster_count: faceState.status.cluster_count },
    statusText: es.photoFacesStatus.textContent,
    clusterChildren: cc.map(function (c) { return c.dataset.cluster; }),
    clusterMeta: es.photoFaceClustersMeta.textContent,
    clusterCardTexts: cc.map(function (c) {
      var cnt = c.querySelector('.photo-faces-count');
      var full = c.querySelector('.photo-faces-full-btn');
      return { count: cnt ? cnt.textContent : '', full: full ? full.textContent : '' };
    }),
    previewFaces: facePreview.faces.map(function (f) { return Number(f.face_id); }),
    previewTotal: facePreview.total,
    previewIndex: facePreview.index,
    previewBusy: facePreview.busy,
    previewRenders: window.previewRenders,
    previewCloses: window.previewCloses,
    previewStatus: es.facePreviewStatus.textContent,
    photoNoBtnDisabled: es.facePreviewPhotoNoLabelBtn.disabled,
    faceGroup: { kind: faceGroup.kind, id: faceGroup.id, faces: faceGroup.faces.map(function (f) { return Number(f.face_id); }),
      total: faceGroup.total, photoCount: faceGroup.photoCount },
    groupMeta: es.faceGroupMeta.textContent,
    groupStatus: es.faceGroupStatus.textContent,
    gridChildren: grid.children.map(function (c) { return c.dataset.face; }),
    gridInner: grid.innerHTML,
    gridHtmlWrites: grid.htmlWrites,
  };
}
"""


@unittest.skipUnless(quickjs is not None, "quickjs 없음")
class NoLabelTagQuickjsTest(unittest.TestCase):
    """quickjs: 실제 대시보드 함수로 제자리 제거·숫자 갱신·실패 원복 확인."""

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
        return json.loads(ctx.eval("JSON.stringify(snapshot())"))

    GROUP_OPEN = """
setupWorld();
var gm = elements.faceGroupModal; gm.style.display = 'flex';
var grid = elements.faceGroupGrid;
grid.appendChild(mkItem(101, 11));
grid.appendChild(mkItem(102, 12));
grid.appendChild(mkItem(103, 12));
faceGroup = { kind: 'cluster', id: 7, label: '미분류 그룹 #7',
  faces: [{ face_id: 101, photo_id: 11 }, { face_id: 102, photo_id: 12 }, { face_id: 103, photo_id: 12 }],
  total: 3, photoCount: 2, loading: false, token: 1 };
window.btn = new FakeEl();
"""

    def test_group_modal_block_photo_removes_that_photo_in_place(self):
        ctx = self._ctx()
        out = self._run(ctx, self.GROUP_OPEN + """
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, blocked: true, tag: '라벨링금지',
  stats: { face_count: 10, labeled_count: 4, unassigned_count: 6, people_count: 2, cluster_count: 2 },
  cluster_id: 7, cluster_face_count: 1, cluster_photo_count: 1, cluster_removed: false } };
blockFaceGroupPhoto(window.btn, 12);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/photo/12/no-label"])
        self.assertEqual(out["adminMethods"], ["POST"])
        self.assertIn('"kind":"cluster"', out["adminBodies"][0])
        self.assertIn('"group_id":7', out["adminBodies"][0])
        self.assertEqual(out["timers"], [160, 160])   # 사진 12 의 얼굴 카드 2장만 페이드 제거
        # 그 사진(12)의 얼굴 2개만 빠지고 다른 사진(11)의 얼굴은 남습니다
        self.assertEqual(out["faceGroup"]["faces"], [101])
        self.assertEqual((out["faceGroup"]["total"], out["faceGroup"]["photoCount"]), (1, 1))
        self.assertEqual(out["gridChildren"], ["101"])
        self.assertEqual(out["groupMeta"], "얼굴 1 / 1개 · 사진 1장")
        self.assertEqual(out["groupStatus"], "이 사진을 라벨링에서 뺐어요.")
        # 왼쪽 그룹 카드·상태 숫자 제자리 갱신
        self.assertEqual([c["cluster_id"] for c in out["clusters"]], [7, 8])
        self.assertEqual(out["clusters"][0]["face_count"], 1)
        self.assertEqual(out["clusterCardTexts"][0], {"count": "1장", "full": "전체 보기 (1장)"})
        self.assertEqual(out["status"], {"face_count": 10, "labeled_count": 4, "unassigned_count": 6,
                                         "people_count": 2, "cluster_count": 2})
        self.assertIn("미분류 그룹 2개", out["statusText"])
        self.assertIn("분류함 4개", out["statusText"])

    def test_group_modal_block_last_photo_removes_cluster_card_and_shows_empty(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
faceState.clusters = [faceState.clusters[1]];
elements.photoFaceClusters.children = [elements.photoFaceClusters.children[1]];
elements.photoFaceClusters.inserted = [];
elements.photoFaceClusters.innerHTML = '';
elements.photoFaceClusters.appendChild(mkClusterCard(8, 2, 2));
faceState.status.cluster_count = 1;
var gm = elements.faceGroupModal; gm.style.display = 'flex';
elements.faceGroupGrid.appendChild(mkItem(201, 21));
faceGroup = { kind: 'cluster', id: 8, label: '미분류 그룹 #8',
  faces: [{ face_id: 201, photo_id: 21 }], total: 1, photoCount: 1, loading: false, token: 1 };
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, blocked: true,
  stats: { face_count: 10, labeled_count: 4, unassigned_count: 6, people_count: 2, cluster_count: 0 },
  cluster_id: 8, cluster_face_count: 0, cluster_photo_count: 0, cluster_removed: true } };
blockFaceGroupPhoto(new FakeEl(), 21);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["clusters"], [])
        self.assertEqual(out["clusterChildren"], [])
        self.assertEqual(out["clusterMeta"], "")
        self.assertEqual(out["faceGroup"]["faces"], [])
        self.assertEqual(out["faceGroup"]["total"], 0)
        self.assertEqual(out["gridChildren"], [])
        self.assertIn("photo-faces-empty", out["gridInner"])
        self.assertEqual(out["status"]["cluster_count"], 0)
        self.assertEqual(out["status"]["unassigned_count"], 6)

    def test_preview_modal_block_photo_removes_photo_faces_and_closes_when_empty(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
var pm = elements.facePreviewModal; pm.style.display = 'flex';
facePreview.kind = 'cluster'; facePreview.groupId = 7;
facePreview.faces = [{ face_id: 101, photo_id: 11 }, { face_id: 102, photo_id: 12 }, { face_id: 103, photo_id: 12 }];
facePreview.total = 3; facePreview.index = 1;
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, blocked: true, tag: '라벨링금지',
  stats: { face_count: 10, labeled_count: 4, unassigned_count: 6, people_count: 2, cluster_count: 2 },
  cluster_id: 7, cluster_face_count: 1, cluster_photo_count: 1, cluster_removed: false } };
facePreviewPhotoNoLabel();
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["adminCalls"], ["/api/faces/photo/12/no-label"])
        self.assertIn('"group_id":7', out["adminBodies"][0])
        self.assertEqual(out["previewFaces"], [101])
        self.assertEqual(out["previewTotal"], 1)
        self.assertEqual(out["previewIndex"], 0)
        self.assertFalse(out["previewBusy"])
        self.assertEqual(out["previewRenders"], 1)
        self.assertEqual(out["previewCloses"], 0)
        self.assertEqual(out["previewStatus"], "이 사진을 라벨링에서 뺐어요.")
        self.assertEqual(out["clusters"][0]["face_count"], 1)
        self.assertEqual(out["status"]["unassigned_count"], 6)

        # 마지막 사진이면 모달을 닫습니다
        ctx2 = self._ctx()
        out2 = self._run(ctx2, """
setupWorld();
elements.facePreviewModal.style.display = 'flex';
facePreview.kind = 'person'; facePreview.groupId = 5;
facePreview.faces = [{ face_id: 501, photo_id: 51, person_id: 5 }];
facePreview.total = 1; facePreview.index = 0;
adminReply = { resp: { ok: true, status: 200 }, data: { ok: true, blocked: true,
  stats: { face_count: 11, labeled_count: 3, unassigned_count: 8, people_count: 2, cluster_count: 2 },
  person_id: 5, person_face_count: 0, person_photo_count: 0 } };
facePreviewPhotoNoLabel();
""")
        self.assertEqual(out2["reloadCalls"], [])
        self.assertEqual(out2["previewFaces"], [])
        self.assertEqual(out2["previewCloses"], 1)
        self.assertEqual(out2["people"][0]["face_count"], 0)
        self.assertEqual(out2["status"]["labeled_count"], 3)

    def test_failure_restores_button_and_keeps_dom(self):
        ctx = self._ctx()
        out = self._run(ctx, self.GROUP_OPEN + """
adminReply = { resp: { ok: false, status: 500 }, data: { error: '서버 오류' } };
blockFaceGroupPhoto(window.btn, 12);
""")
        self.assertEqual(out["reloadCalls"], [])
        self.assertEqual(out["alerts"], ["❌ 서버 오류"])
        self.assertEqual(out["timers"], [])
        self.assertEqual(out["faceGroup"]["faces"], [101, 102, 103])
        self.assertEqual(out["gridChildren"], ["101", "102", "103"])
        self.assertEqual(out["faceGroup"]["total"], 3)
        btnDisabled = json.loads(ctx.eval("JSON.stringify(window.btn.disabled)"))
        self.assertFalse(btnDisabled)
        self.assertEqual(out["status"]["face_count"], 12)
        self.assertEqual(out["clusters"][0]["face_count"], 4)

        ctx2 = self._ctx()
        out2 = self._run(ctx2, """
setupWorld();
elements.facePreviewModal.style.display = 'flex';
facePreview.kind = 'cluster'; facePreview.groupId = 7;
facePreview.faces = [{ face_id: 101, photo_id: 11 }, { face_id: 102, photo_id: 12 }];
facePreview.total = 2; facePreview.index = 1;
adminReply = { resp: { ok: false, status: 403 }, data: { error: '관리자 로그인이 필요합니다.' } };
facePreviewPhotoNoLabel();
""")
        self.assertEqual(out2["alerts"], ["❌ 관리자 로그인이 필요합니다."])
        self.assertEqual(out2["previewFaces"], [101, 102])
        self.assertEqual(out2["previewIndex"], 1)
        self.assertFalse(out2["previewBusy"])
        self.assertEqual(out2["previewStatus"], "관리자 로그인이 필요합니다.")
        self.assertEqual(out2["previewRenders"], 0)
        self.assertEqual(out2["previewCloses"], 0)
        self.assertEqual(out2["status"]["face_count"], 12)
        self.assertEqual(out2["clusters"][0]["face_count"], 4)

    def test_cancel_confirm_makes_no_api_call(self):
        ctx = self._ctx()
        out = self._run(ctx, self.GROUP_OPEN + """
confirmReply = false;
blockFaceGroupPhoto(window.btn, 12);
""")
        self.assertEqual(out["adminCalls"], [])
        self.assertEqual(out["alerts"], [])
        self.assertEqual(out["faceGroup"]["faces"], [101, 102, 103])
        self.assertEqual(len(out["confirmMsgs"]), 1)
        self.assertIn("라벨링금지", out["confirmMsgs"][0])
        self.assertIn("이 사진 라벨링 안 함", _fn("faceGroupItemHtml"))

    def test_preview_controls_disable_photo_nolabel_without_photo(self):
        ctx = self._ctx()
        out = self._run(ctx, """
setupWorld();
facePreview.faces = [{ face_id: 101, photo_id: 11 }]; facePreview.index = 0;
updateFacePreviewControls();
window.disabledWithPhoto = elements.facePreviewPhotoNoLabelBtn.disabled;
facePreview.faces = [{ face_id: 102 }];
updateFacePreviewControls();
window.disabledNoPhoto = elements.facePreviewPhotoNoLabelBtn.disabled;
facePreview.faces = [{ face_id: 101, photo_id: 11 }];
facePreview.busy = true;
updateFacePreviewControls();
window.disabledBusy = elements.facePreviewPhotoNoLabelBtn.disabled;
""")
        snap = json.loads(ctx.eval("JSON.stringify({a: window.disabledWithPhoto, b: window.disabledNoPhoto, c: window.disabledBusy})"))
        self.assertEqual(snap, {"a": False, "b": True, "c": True})
        self.assertEqual(out["alerts"], [])


if __name__ == "__main__":
    unittest.main()
