#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""👥 myAgent 인물 라벨링(얼굴) 회귀 테스트 — Phase 1

- photo_index.migrate() 가 예전 DB 에 people·photo_faces 테이블과 인덱스를 만든다 (기존 데이터 보존).
- 벡터 도우미: float32 BLOB pack/unpack, L2 정규화, 코사인 유사도 (표준 라이브러리만).
- store_detected_faces: 자동 얼굴은 교체하고 수동(manual) 얼굴은 보존, 이름 붙은 사람의 **여러** 임베딩과
  비교해 자동 일치 (자라는 아이들 — 나이대별로 다른 임베딩 둘 다 일치).
- cluster_unassigned_faces: 점수 높은 순 Greedy centroid 로 가까운 얼굴끼리 묶고 먼 얼굴은 분리.
- assign_cluster_to_person / assign_faces_to_person: 사람 생성·연결, cluster_id 해제, photo_tags(source='face').
- rename / merge / delete: 이름 변경·합치기·삭제와 태그 동기화.
- /api/faces/*: 비관리자·role 'user' 는 403 admin_required, 관리자는 정상 동작.
- GET /api/faces/crop/<id>: 얼굴 bbox 둘레를 잘라 160×160 JPEG (Cache-Control: no-store).
- 템플릿: #photoFacesBox 가 관리자 전용 #tab-photo-manage 안에 배선됨.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import io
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
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import app as dashboard_app  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_faces as pf  # noqa: E402
import photos  # noqa: E402
import faces as faces_api  # noqa: E402

ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."
TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
DAY = "2026-12-18"
DIM = 8


def axis(i, n=DIM):
    """i 번째 축 단위벡터."""
    v = [0.0] * n
    v[i] = 1.0
    return v


def blend(i, j, w=0.05, n=DIM):
    """i 축에 j 축을 w 만큼 섞은 단위벡터 (i 축과 거의 같은 얼굴)."""
    v = axis(i, n)
    v[j] = w
    return pf.normalize_vec(v)


class PhotoFacesCoreTest(unittest.TestCase):
    """DB·벡터·클러스터링·이름 관리 (HTTP 없이)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    # ---- 도우미 ----

    def add_photo(self, face_specs=(), *, taken=f"{DAY}T12:00:00"):
        self._n += 1
        sha = hashlib.sha256(f"faces-core-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            face_ids = []
            for spec in face_specs:
                now = pix.now_iso()
                emb = spec.get("embedding")
                blob = pf.pack_embedding(pf.normalize_vec(emb)) if emb else None
                bbox = spec.get("bbox", (0.3, 0.3, 0.2, 0.2))
                cur = conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (sha, *bbox, float(spec.get("score", 0.9)), blob, spec.get("person_id"), spec.get("cluster_id"),
                     spec.get("source", "auto"), now, now))
                face_ids.append(cur.lastrowid)
            conn.commit()
            return {"id": pid, "sha256": sha, "face_ids": face_ids}
        finally:
            conn.close()

    def add_person(self, name, note=""):
        conn = pix.connect(self.db_path)
        try:
            now = pix.now_iso()
            pid = conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES (?, ?, ?, ?)",
                               (name, note, now, now)).lastrowid
            conn.commit()
            return int(pid)
        finally:
            conn.close()

    def rows(self, sql, params=()):
        conn = pix.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    # ---- 1. 스키마·마이그레이션 ----

    def test_connect_creates_people_and_photo_faces_tables(self):
        conn = pix.connect(Path(self.tmp.name) / "fresh.db")
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("people", tables)
            self.assertIn("photo_faces", tables)
            people_cols = {r[1] for r in conn.execute("PRAGMA table_info(people)")}
            self.assertEqual(people_cols, {"id", "name", "note", "created_at", "updated_at"})
            face_cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_faces)")}
            for col in ("id", "sha256", "bbox_x", "bbox_y", "bbox_w", "bbox_h", "score", "embedding",
                        "person_id", "cluster_id", "source", "created_at", "updated_at"):
                self.assertIn(col, face_cols)
            idx = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='photo_faces'")}
            for name in ("idx_photo_faces_sha", "idx_photo_faces_person", "idx_photo_faces_cluster"):
                self.assertIn(name, idx)
        finally:
            conn.close()

    def test_migrate_creates_people_and_photo_faces_on_older_db(self):
        path = Path(self.tmp.name) / "old.db"
        old_schema = re.sub(r"CREATE TABLE IF NOT EXISTS people\b.*?\);", "", pix.SCHEMA, flags=re.S)
        old_schema = re.sub(r"CREATE TABLE IF NOT EXISTS photo_faces\b.*?\);", "", old_schema, flags=re.S)
        old_schema = re.sub(r"CREATE INDEX IF NOT EXISTS idx_photo_faces_\w+ ON photo_faces\([^)]*\);", "",
                            old_schema)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(old_schema)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("people", tables)
            self.assertNotIn("photo_faces", tables)
            self.assertIn("photo_auto_log", tables)   # 다른 새 테이블은 이미 있는 예전 DB
            conn.execute("INSERT INTO photos (sha256, taken_at) VALUES ('legacy-sha', '2020-01-01T00:00:00')")
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES ('legacy-sha', '가족', 'user')")
            conn.commit()
            pix.migrate(conn)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("people", tables)
            self.assertIn("photo_faces", tables)
            idx = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='photo_faces'")}
            for name in ("idx_photo_faces_sha", "idx_photo_faces_person", "idx_photo_faces_cluster"):
                self.assertIn(name, idx)
            # 기존 데이터 보존
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photos WHERE sha256='legacy-sha'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256='legacy-sha'").fetchone()[0], 1)
        finally:
            conn.close()

    # ---- 2. 벡터 도우미 ----

    def test_vector_pack_unpack_round_trip_and_normalization(self):
        v = [0.25] * 512
        blob = pf.pack_embedding(v)
        self.assertEqual(len(blob), 2048)   # 512 * float32
        out = pf.unpack_embedding(blob)
        self.assertEqual(len(out), 512)
        for a, b in zip(v, out):
            self.assertAlmostEqual(a, b, places=6)
        self.assertEqual(pf.pack_embedding([]), b"")
        self.assertEqual(pf.unpack_embedding(b""), [])
        self.assertEqual(pf.unpack_embedding(b"abc"), [])   # 4바이트 배수 아님

        n = pf.normalize_vec([3.0, 4.0])
        self.assertAlmostEqual(n[0], 0.6, places=9)
        self.assertAlmostEqual(n[1], 0.8, places=9)
        self.assertEqual(pf.normalize_vec([0.0, 0.0]), [0.0, 0.0])
        self.assertEqual(pf.normalize_vec([]), [])

    def test_cosine_similarity_values(self):
        self.assertAlmostEqual(pf.cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0, places=9)
        self.assertAlmostEqual(pf.cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0, places=9)
        self.assertAlmostEqual(pf.cosine_similarity([1.0, 0.0], [-1.0, 0.0]), -1.0, places=9)
        self.assertAlmostEqual(pf.cosine_similarity([1.0, 1.0], [2.0, 2.0]), 1.0, places=9)
        self.assertEqual(pf.cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0]), 0.0)   # 길이 다름
        self.assertEqual(pf.cosine_similarity([0.0, 0.0], [1.0, 0.0]), 0.0)        # 영벡터
        self.assertEqual(pf.cosine_similarity([], []), 0.0)

    # ---- 3. 저장·자동 일치 (여러 임베딩) ----

    def test_store_detected_faces_multi_embedding_auto_match(self):
        person_id = self.add_person("선우")
        now = pix.now_iso()
        conn = pix.connect(self.db_path)
        seed_photos = []
        try:
            # 같은 사람(선우)의 나이대별로 아주 다른 얼굴 두 개 — 어린 시절(e0), 자란 뒤(e1)
            for i, emb in enumerate((axis(0), axis(1))):
                sha = f"seed-{i}"
                conn.execute(
                    "INSERT INTO photos (sha256, taken_at, first_indexed_at) VALUES (?, ?, ?)",
                    (sha, f"20{18 + i * 4}-05-05T10:00:00", now))
                conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, 0.3, 0.3, 0.2, 0.2, 0.9, ?, ?, NULL, 'manual', ?, ?)""",
                    (sha, pf.pack_embedding(pf.normalize_vec(emb)), person_id, now, now))
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '선우', 'face')", (sha,))
                seed_photos.append(sha)
            conn.commit()

            # 1) 어린 시절 얼굴과 닮은 새 얼굴 → 자동 일치 + 태그
            r1 = pf.store_detected_faces(conn, "photo-a", [
                {"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.92, "embedding": blend(0, 3)}])
            self.assertEqual(r1["stored"], 1)
            self.assertEqual(r1["matched"], 1)
            row = conn.execute("SELECT person_id, source FROM photo_faces WHERE sha256='photo-a'").fetchone()
            self.assertEqual(row[0], person_id)
            self.assertEqual(row[1], "auto")
            tags = [(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256='photo-a'").fetchall()]
            self.assertEqual(tags, [("선우", "face")])

            # 2) 자란 뒤 얼굴과 닮은 새 얼굴도 같은 사람으로 자동 일치 (여러 임베딩 덕분)
            r2 = pf.store_detected_faces(conn, "photo-b", [
                {"norm_bbox": [0.2, 0.2, 0.1, 0.1], "score": 0.88, "embedding": blend(1, 4)}])
            self.assertEqual(r2["matched"], 1)
            self.assertEqual(conn.execute("SELECT person_id FROM photo_faces WHERE sha256='photo-b'").fetchone()[0],
                             person_id)

            # 3) 전혀 다른 얼굴(e2)은 어느 쪽과도 닮지 않아 일치하지 않음
            r3 = pf.store_detected_faces(conn, "photo-c", [
                {"norm_bbox": [0.2, 0.2, 0.1, 0.1], "score": 0.8, "embedding": axis(2)}])
            self.assertEqual(r3["matched"], 0)
            self.assertIsNone(conn.execute("SELECT person_id FROM photo_faces WHERE sha256='photo-c'").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256='photo-c'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_store_detected_faces_replaces_auto_but_preserves_manual(self):
        person_id = self.add_person("세진")
        photo = self.add_photo([
            {"embedding": axis(0), "source": "auto", "score": 0.7},
            {"embedding": axis(1), "source": "manual", "person_id": person_id, "score": 0.8},
        ])
        sha = photo["sha256"]
        conn = pix.connect(self.db_path)
        try:
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '세진', 'face')", (sha,))
            conn.commit()
            # 이 사진을 다시 검출: 새 얼굴 하나(축 e2 — 아무와도 안 닮음)
            res = pf.store_detected_faces(conn, sha, [
                {"norm_bbox": [0.5, 0.5, 0.1, 0.1], "score": 0.66, "embedding": axis(2)}])
            self.assertEqual(res["stored"], 1)
            self.assertEqual(res["auto_removed"], 1)
            rows = conn.execute("SELECT source, person_id FROM photo_faces WHERE sha256=? ORDER BY source", (sha,)).fetchall()
            self.assertEqual(len(rows), 2)   # manual 1 + 새 auto 1 (예전 auto 는 사라짐)
            by_source = {r[0]: r[1] for r in rows}
            self.assertEqual(by_source["manual"], person_id)   # 수동 지정 보존
            self.assertIsNone(by_source["auto"])
            # manual 얼굴이 남아 있으니 '세진' face 태그도 그대로
            tag = conn.execute("SELECT tag, source FROM photo_tags WHERE sha256=? AND tag='세진'", (sha,)).fetchone()
            self.assertEqual((tag[0], tag[1]), ("세진", "face"))
            # 새 auto 얼굴은 모서리 좌표가 정규화되어 저장됨
            auto = conn.execute("SELECT bbox_x, bbox_y, bbox_w, bbox_h FROM photo_faces WHERE sha256=? AND source='auto'",
                                (sha,)).fetchone()
            self.assertAlmostEqual(auto[0], 0.5)
            self.assertAlmostEqual(auto[1], 0.5)
            self.assertAlmostEqual(auto[2], 0.1)
            self.assertAlmostEqual(auto[3], 0.1)
        finally:
            conn.close()

    # ---- 4. 클러스터링 ----

    def test_cluster_groups_close_faces_and_separates_distinct(self):
        # 점수가 제각각인 미분류 얼굴들: e0 쪽 3개, e1 쪽 2개, e2 쪽 1개
        specs = [
            {"embedding": axis(0), "score": 0.60},
            {"embedding": blend(0, 5, 0.03), "score": 0.90},
            {"embedding": blend(0, 6, 0.02), "score": 0.75},
            {"embedding": blend(1, 5, 0.02), "score": 0.95},
            {"embedding": blend(1, 6, 0.03), "score": 0.55},
            {"embedding": axis(2), "score": 0.80},
        ]
        photos_added = [self.add_photo([spec]) for spec in specs]
        face_ids = [p["face_ids"][0] for p in photos_added]

        conn = pix.connect(self.db_path)
        try:
            res = pf.cluster_unassigned_faces(conn, threshold=0.45)
            self.assertEqual(res["clustered"], 6)
            self.assertEqual(res["cluster_count"], 3)
            self.assertEqual(res["singleton_count"], 1)
            rows = {r[0]: r[1] for r in conn.execute("SELECT id, cluster_id FROM photo_faces").fetchall()}
            # 점수 높은 얼굴부터: 0.95(e1) 이 cluster 1 을 만들고, 0.90(e0) 이 cluster 2 …
            self.assertEqual(rows[face_ids[3]], rows[face_ids[4]])   # e1 둘은 같은 그룹
            self.assertEqual(rows[face_ids[0]], rows[face_ids[1]])
            self.assertEqual(rows[face_ids[0]], rows[face_ids[2]])   # e0 셋은 같은 그룹
            self.assertNotEqual(rows[face_ids[0]], rows[face_ids[3]])
            self.assertNotEqual(rows[face_ids[5]], rows[face_ids[0]])
            self.assertNotEqual(rows[face_ids[5]], rows[face_ids[3]])
            self.assertEqual(min(rows.values()), 1)                  # cluster_id 는 1부터
            # 다시 묶어도 같은 결과 (결정적)
            res2 = pf.cluster_unassigned_faces(conn, threshold=0.45)
            self.assertEqual(res2, res)
            rows2 = {r[0]: r[1] for r in conn.execute("SELECT id, cluster_id FROM photo_faces").fetchall()}
            self.assertEqual(rows2, rows)
        finally:
            conn.close()

    def test_cluster_ignores_assigned_faces_and_resets_old_cluster_ids(self):
        person_id = self.add_person("세진")
        assigned = self.add_photo([{"embedding": axis(0), "person_id": person_id, "source": "manual"}])
        loose = self.add_photo([{"embedding": blend(0, 4, 0.01), "cluster_id": 99}])
        conn = pix.connect(self.db_path)
        try:
            res = pf.cluster_unassigned_faces(conn, threshold=0.45)
            self.assertEqual(res["clustered"], 1)       # 이름 붙은 얼굴은 대상 아님
            self.assertEqual(res["cluster_count"], 1)
            self.assertEqual(res["singleton_count"], 1)
            assigned_row = conn.execute("SELECT person_id, cluster_id FROM photo_faces WHERE id=?",
                                        (assigned["face_ids"][0],)).fetchone()
            self.assertEqual((assigned_row[0], assigned_row[1]), (person_id, None))
            loose_row = conn.execute("SELECT cluster_id FROM photo_faces WHERE id=?", (loose["face_ids"][0],)).fetchone()
            self.assertEqual(loose_row[0], 1)           # 예전 99 는 비우고 1 로 새로
        finally:
            conn.close()

    # ---- 5. 이름 지정·이름 변경·합치기·삭제 ----

    def test_assign_cluster_creates_person_links_faces_and_tags(self):
        a = self.add_photo([{"embedding": axis(0), "score": 0.9}])
        b = self.add_photo([{"embedding": blend(0, 3, 0.02), "score": 0.8}])
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, threshold=0.45)
            cid = conn.execute("SELECT cluster_id FROM photo_faces WHERE id=?", (a["face_ids"][0],)).fetchone()[0]
            res = pf.assign_cluster_to_person(conn, cid, "  선우  ")
            self.assertTrue(res["created"])
            self.assertEqual(res["name"], "선우")
            self.assertEqual(res["updated"], 2)
            self.assertEqual(res["photo_count"], 2)
            people = conn.execute("SELECT id, name FROM people").fetchall()
            self.assertEqual([(r[0], r[1]) for r in people], [(res["person_id"], "선우")])
            faces = conn.execute(
                "SELECT person_id, cluster_id, source FROM photo_faces WHERE sha256 IN (?, ?)",
                (a["sha256"], b["sha256"])).fetchall()
            for row in faces:
                self.assertEqual(row[0], res["person_id"])
                self.assertIsNone(row[1])           # cluster_id 해제
                self.assertEqual(row[2], "manual")
            tags = conn.execute(
                "SELECT sha256, tag, source FROM photo_tags WHERE tag='선우' ORDER BY sha256").fetchall()
            self.assertEqual({(r[0], r[1], r[2]) for r in tags},
                             {(a["sha256"], "선우", "face"), (b["sha256"], "선우", "face")})

            # 같은 이름으로 다른 그룹을 지정하면 사람을 새로 만들지 않고 이어 붙임
            c = self.add_photo([{"embedding": axis(1), "score": 0.7}])
            pf.cluster_unassigned_faces(conn, threshold=0.45)
            cid2 = conn.execute("SELECT cluster_id FROM photo_faces WHERE id=?", (c["face_ids"][0],)).fetchone()[0]
            res2 = pf.assign_cluster_to_person(conn, cid2, "선우")
            self.assertFalse(res2["created"])
            self.assertEqual(res2["person_id"], res["person_id"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM people").fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT person_id FROM photo_faces WHERE id=?", (c["face_ids"][0],)).fetchone()[0], res["person_id"])

            # 없는 그룹 / 빈 이름
            with self.assertRaises(LookupError):
                pf.assign_cluster_to_person(conn, 9999, "아무")
            with self.assertRaises(ValueError):
                pf.assign_cluster_to_person(conn, cid2, "   ")
        finally:
            conn.close()

    def test_assign_faces_to_person_direct(self):
        a = self.add_photo([{"embedding": axis(0)}])
        b = self.add_photo([{"embedding": axis(1)}])
        conn = pix.connect(self.db_path)
        try:
            res = pf.assign_faces_to_person(conn, [a["face_ids"][0], b["face_ids"][0], 999999], "서준")
            self.assertEqual(res["updated"], 2)
            self.assertEqual(res["photo_count"], 2)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM photo_tags WHERE tag='서준' AND source='face'").fetchone()[0], 2)
            with self.assertRaises(ValueError):
                pf.assign_faces_to_person(conn, [], "서준")
            with self.assertRaises(LookupError):
                pf.assign_faces_to_person(conn, [999999], "서준")
        finally:
            conn.close()

    def test_rename_merge_delete_person_updates_faces_and_tags(self):
        a = self.add_photo([{"embedding": axis(0)}])
        b = self.add_photo([{"embedding": axis(1)}])
        c = self.add_photo([{"embedding": axis(2)}])
        conn = pix.connect(self.db_path)
        try:
            p1 = pf.assign_faces_to_person(conn, [a["face_ids"][0]], "선우")["person_id"]
            p2 = pf.assign_faces_to_person(conn, [b["face_ids"][0]], "선우2")["person_id"]
            # 사용자가 직접 붙인 같은 이름 태그는 건드리지 않음
            conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '선우', 'user')", (c["sha256"],))
            conn.commit()

            # rename
            ren = pf.rename_person(conn, p1, "박선우")
            self.assertEqual(ren["old_name"], "선우")
            self.assertEqual(ren["name"], "박선우")
            self.assertEqual(conn.execute("SELECT name FROM people WHERE id=?", (p1,)).fetchone()[0], "박선우")
            self.assertEqual([(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256=?", (a["sha256"],)).fetchall()],
                [("박선우", "face")])
            # 다른 사람과 같은 이름으로는 바꿀 수 없음
            with self.assertRaises(ValueError):
                pf.rename_person(conn, p1, "선우2")
            with self.assertRaises(LookupError):
                pf.rename_person(conn, 99999, "아무")

            # merge: p2(선우2) → p1(박선우)
            mrg = pf.merge_people(conn, p2, p1)
            self.assertEqual(mrg["merged"], 1)
            self.assertEqual(mrg["name"], "박선우")
            self.assertIsNone(conn.execute("SELECT id FROM people WHERE id=?", (p2,)).fetchone())
            self.assertEqual(conn.execute(
                "SELECT person_id FROM photo_faces WHERE id=?", (b["face_ids"][0],)).fetchone()[0], p1)
            self.assertEqual([(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256=?", (b["sha256"],)).fetchall()],
                [("박선우", "face")])
            with self.assertRaises(ValueError):
                pf.merge_people(conn, p1, p1)

            # delete: 얼굴은 남기고(person_id NULL) 사람·face 태그만 지움
            dele = pf.delete_person(conn, p1)
            self.assertEqual(dele["unlinked"], 2)
            self.assertIsNone(conn.execute("SELECT id FROM people WHERE id=?", (p1,)).fetchone())
            faces = conn.execute(
                "SELECT person_id, embedding IS NOT NULL FROM photo_faces WHERE sha256 IN (?, ?)",
                (a["sha256"], b["sha256"])).fetchall()
            for row in faces:
                self.assertIsNone(row[0])       # 연결만 풀림
                self.assertEqual(row[1], 1)     # 임베딩은 남아 다시 묶을 수 있음
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM photo_tags WHERE sha256=? AND source='face'", (a["sha256"],)).fetchone()[0], 0)
            # 다른 사진에 붙인 사용자 태그는 그대로
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM photo_tags WHERE sha256=? AND tag='선우' AND source='user'",
                (c["sha256"],)).fetchone()[0], 1)
            with self.assertRaises(LookupError):
                pf.delete_person(conn, p1)
        finally:
            conn.close()

    def test_remote_engine_status_fails_gracefully_without_base_url(self):
        st = pf.remote_engine_status("", timeout=0.1)
        self.assertFalse(st["reachable"])
        self.assertFalse(st["available"])
        self.assertIn("error", st)
        self.assertEqual(pf.remote_engine_status("")["reachable"], False)

    def test_scan_candidates_skip_sensitive_and_hidden_photos(self):
        normal = self.add_photo()
        sensitive = self.add_photo()
        hidden = self.add_photo()
        already = self.add_photo([{"embedding": axis(0)}])
        conn = pix.connect(self.db_path)
        try:
            pix.mark_sensitive(conn, [sensitive["sha256"]])
            pix.mark_hidden(conn, [hidden["sha256"]])
            conn.commit()
            cand = [r[1] for r in pf.scan_candidates(conn)]
            self.assertIn(normal["sha256"], cand)
            self.assertNotIn(sensitive["sha256"], cand)   # 민감 사진은 자동 스캔에서 제외
            self.assertNotIn(hidden["sha256"], cand)      # 숨김 사진도 제외
            self.assertNotIn(already["sha256"], cand)     # 이미 얼굴이 저장된 사진은 제외
        finally:
            conn.close()

    def test_remote_engine_status_handles_unreachable_host(self):
        # 연결되지 않는 주소(닫힌 로컬 포트) — 짧은 타임아웃 안에 실패를 dict 로 돌려줌
        st = pf.remote_engine_status("http://127.0.0.1:1/v1", timeout=0.3)
        self.assertFalse(st["reachable"])
        self.assertFalse(st["available"])
        self.assertIn("error", st)


class PhotoFacesApiTest(unittest.TestCase):
    """실제 Flask test client 로 관리자 전용 /api/faces/* 와 얼굴 크롭을 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.crop_dir = Path(self.tmp.name) / "face_crops"
        self.media_dir = Path(self.tmp.name) / "media"
        self.media_dir.mkdir()
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0
        self.client = dashboard_app.app.test_client()
        for p in (
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(faces_api, "CROP_CACHE_DIR", self.crop_dir),
            mock.patch.object(pf, "remote_engine_status", return_value={
                "reachable": True, "available": True, "loaded": True, "model": "buffalo_l",
                "providers": ["CUDAExecutionProvider", "CPUExecutionProvider"]}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    # ---- 도우미 ----

    def add_photo(self, face_specs=(), *, taken=f"{DAY}T09:00:00"):
        self._n += 1
        sha = hashlib.sha256(f"faces-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken, pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG"))
            face_ids = []
            for spec in face_specs:
                now = pix.now_iso()
                emb = spec.get("embedding")
                blob = pf.pack_embedding(pf.normalize_vec(emb)) if emb else None
                bbox = spec.get("bbox", (0.25, 0.25, 0.3, 0.3))
                cur = conn.execute(
                    """INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding,
                                                person_id, cluster_id, source, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'auto', ?, ?)""",
                    (sha, *bbox, float(spec.get("score", 0.9)), blob, now, now))
                face_ids.append(cur.lastrowid)
            conn.commit()
            return {"id": pid, "sha256": sha, "face_ids": face_ids}
        finally:
            conn.close()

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
        """일반 사용자(role='user')로 로그인한 세션."""
        with self.client.session_transaction() as sess:
            sess.pop("admin_authenticated", None)
            sess.pop("admin_last_active", None)
            sess["authenticated"] = True
            sess["username"] = "family"
            sess["role"] = "user"

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    # ---- 1. 권한: 비관리자·role 'user' 모두 403 admin_required ----

    def test_all_face_endpoints_reject_non_admin_and_role_user(self):
        photo = self.add_photo([{"embedding": axis(0)}])
        fid = photo["face_ids"][0]
        person_id = 1
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO people (name, note, created_at, updated_at) VALUES ('선우', '', ?, ?)",
                     (pix.now_iso(), pix.now_iso()))
        conn.commit()
        conn.close()

        cases = [
            ("get", "/api/faces/status", {"json": None}),
            ("get", "/api/faces/clusters", {}),
            ("get", "/api/faces/people", {}),
            ("get", f"/api/faces/crop/{fid}", {}),
            ("post", "/api/faces/cluster", {"json": {}}),
            ("post", "/api/faces/assign", {"json": {"cluster_id": 1, "name": "선우"}}),
            ("patch", f"/api/faces/people/{person_id}", {"json": {"name": "박선우"}}),
            ("delete", f"/api/faces/people/{person_id}", {}),
        ]
        for who in ("anonymous", "user"):
            if who == "user":
                self.make_user()
            else:
                self.make_admin(False)
            for method, path, kw in cases:
                with self.subTest(who=who, method=method, path=path):
                    kw2 = {k: v for k, v in kw.items() if v is not None}
                    resp = self.call(method, path, **kw2)
                    self.assertEqual(resp.status_code, 403, f"{who} {method} {path} → {resp.status_code}")
                    data = resp.get_json() or {}
                    self.assertEqual(data.get("code"), "admin_required")
                    self.assertEqual(data.get("error"), ADMIN_ERROR)
        # 비관리자 호출로 DB 가 바뀌지 않음
        conn = pix.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM photo_faces WHERE cluster_id IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT name FROM people WHERE id=1").fetchone()[0], "선우")
        finally:
            conn.close()

    def test_not_authenticated_anonymous_without_local_mode_gets_403_admin_required(self):
        self.make_admin(False)
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.client.get("/api/faces/status", environ_base={"REMOTE_ADDR": "10.0.0.9"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")

    # ---- 2. 관리자: 상태·클러스터·이름 지정·변경·합치기·삭제 ----

    def test_admin_face_labeling_flow_via_api(self):
        self.make_admin(True)
        a = self.add_photo([{"embedding": axis(0), "score": 0.9}])
        b = self.add_photo([{"embedding": blend(0, 4, 0.02), "score": 0.85}])
        c = self.add_photo([{"embedding": axis(1), "score": 0.8}])

        # 상태
        resp = self.call("get", "/api/faces/status")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        st = resp.get_json()
        self.assertEqual(st["face_count"], 3)
        self.assertEqual(st["labeled_count"], 0)
        self.assertEqual(st["unassigned_count"], 3)
        self.assertEqual(st["people_count"], 0)
        self.assertEqual(st["cluster_count"], 0)
        self.assertEqual(st["remote_engine"]["model"], "buffalo_l")
        self.assertTrue(st["remote_engine"]["reachable"])

        # 자동 묶기
        resp = self.call("post", "/api/faces/cluster", json={"threshold": 0.45})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        clustered = resp.get_json()
        self.assertEqual(clustered["clustered"], 3)
        self.assertEqual(clustered["cluster_count"], 2)

        # 미분류 그룹 목록: 사진 수 많은 순(2장 그룹이 먼저), sample face ids/크롭 주소
        resp = self.call("get", "/api/faces/clusters?limit=40&min_size=1")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        clusters = resp.get_json()["clusters"]
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["count"], 2)
        self.assertEqual(clusters[0]["face_count"], 2)
        self.assertEqual(len(clusters[0]["sample_face_ids"]), 2)
        self.assertEqual(clusters[0]["crop_urls"][0], f"/api/faces/crop/{clusters[0]['sample_face_ids'][0]}")
        self.assertEqual(clusters[0]["samples"][0]["url"], clusters[0]["crop_urls"][0])
        self.assertEqual(clusters[1]["count"], 1)
        # min_size=2 → 1개짜리 그룹 제외
        resp = self.call("get", "/api/faces/clusters?min_size=2")
        self.assertEqual([x["count"] for x in resp.get_json()["clusters"]], [2])

        # 그룹에 이름 지정 → 사람 생성 + 태그
        top = clusters[0]
        resp = self.call("post", "/api/faces/assign", json={"cluster_id": top["cluster_id"], "name": "선우"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        assigned = resp.get_json()
        self.assertEqual(assigned["name"], "선우")
        self.assertEqual(assigned["updated"], 2)
        self.assertTrue(assigned["created"])
        person_id = assigned["person_id"]

        # 등록된 사람 목록
        resp = self.call("get", "/api/faces/people")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        people = resp.get_json()["people"]
        self.assertEqual(len(people), 1)
        self.assertEqual(people[0]["id"], person_id)
        self.assertEqual(people[0]["name"], "선우")
        self.assertEqual(people[0]["count"], 2)
        self.assertIn(people[0]["sample_face_id"], top["sample_face_ids"])
        self.assertEqual(people[0]["crop_url"], f"/api/faces/crop/{people[0]['sample_face_id']}")

        # 상태 숫자 갱신
        st = self.call("get", "/api/faces/status").get_json()
        self.assertEqual(st["labeled_count"], 2)
        self.assertEqual(st["unassigned_count"], 1)
        self.assertEqual(st["people_count"], 1)
        self.assertEqual(st["cluster_count"], 1)

        # face_ids 로 직접 다른 얼굴에 이름 지정 (기존 사람 재사용)
        third_fid = c["face_ids"][0]
        resp = self.call("post", "/api/faces/assign", json={"face_ids": [third_fid], "name": "선우"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertFalse(resp.get_json()["created"])
        self.assertEqual(resp.get_json()["person_id"], person_id)

        # 이름 변경
        resp = self.call("patch", f"/api/faces/people/{person_id}", json={"name": "박선우"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["name"], "박선우")
        self.assertEqual(self.call("get", "/api/faces/people").get_json()["people"][0]["name"], "박선우")

        # 합치기: 새 사람 '서준'으로 만든 뒤 박선우로 합치기
        d = self.add_photo([{"embedding": axis(2), "score": 0.9}])
        resp = self.call("post", "/api/faces/assign", json={"face_ids": [d["face_ids"][0]], "name": "서준"})
        seojun_id = resp.get_json()["person_id"]
        resp = self.call("patch", f"/api/faces/people/{seojun_id}", json={"merge_into_id": person_id})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["merged"], 1)
        names = [p["name"] for p in self.call("get", "/api/faces/people").get_json()["people"]]
        self.assertEqual(names, ["박선우"])

        # 삭제 → 사람 없어지고 얼굴은 미분류로 풀림
        resp = self.call("delete", f"/api/faces/people/{person_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["unlinked"], 4)
        self.assertEqual(self.call("get", "/api/faces/people").get_json()["people"], [])
        st = self.call("get", "/api/faces/status").get_json()
        self.assertEqual(st["people_count"], 0)
        self.assertEqual(st["unassigned_count"], 4)
        self.assertEqual(st["face_count"], 4)

        # 오류 응답
        resp = self.call("post", "/api/faces/assign", json={"cluster_id": 999, "name": "아무"})
        self.assertEqual(resp.status_code, 404)
        resp = self.call("post", "/api/faces/assign", json={"face_ids": [third_fid], "name": "  "})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/faces/assign", json={})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("patch", "/api/faces/people/99999", json={"name": "아무"})
        self.assertEqual(resp.status_code, 404)
        resp = self.call("patch", f"/api/faces/people/{person_id}", json={})
        self.assertIn(resp.status_code, (400, 404))
        resp = self.call("delete", "/api/faces/people/99999")
        self.assertEqual(resp.status_code, 404)

    # ---- 3. 얼굴 크롭 ----

    def test_crop_endpoint_returns_160_jpeg_with_no_store(self):
        from PIL import Image
        self.make_admin(True)
        # 400×300 사진: (100..220, 60..200) 에 얼굴(빨간 사각형)이 있다고 bbox 지정
        img = Image.new("RGB", (400, 300), (30, 90, 180))
        for x in range(100, 220):
            for y in range(60, 200):
                img.putpixel((x, y), (220, 60, 40))
        src = self.media_dir / "IMG_1.jpg"
        img.save(src, "JPEG", quality=92)

        bbox = (100 / 400, 60 / 300, 120 / 400, 140 / 300)
        photo = self.add_photo([{"bbox": bbox, "embedding": axis(0)}])
        fid = photo["face_ids"][0]

        with mock.patch.object(photos, "_source_path", return_value=src):
            resp = self.call("get", f"/api/faces/crop/{fid}")
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=False)[:200])
            self.assertEqual(resp.mimetype, "image/jpeg")
            self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
            data = resp.get_data()
            self.assertTrue(data[:2] == b"\xff\xd8")   # JPEG SOI
            with Image.open(io.BytesIO(data)) as out:
                self.assertEqual(out.format, "JPEG")
                self.assertEqual(out.size, (160, 160))
                # 얼굴 영역(빨간 사각형) 색이 가운데에 들어 있음 (파란 배경이 아니라)
                r, g, b = out.convert("RGB").getpixel((80, 80))
                self.assertGreater(r, b)
            resp.close()
            # 두 번째 요청은 캐시 파일에서 (같은 결과)
            resp2 = self.call("get", f"/api/faces/crop/{fid}")
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(resp2.headers.get("Cache-Control"), "no-store")
            resp2.close()
            self.assertTrue(list(self.crop_dir.glob("*.jpg")))

            # 없는 얼굴 → 404
            resp = self.call("get", "/api/faces/crop/999999")
            self.assertEqual(resp.status_code, 404)

        # 원본이 있는 매체가 없으면 404 안내
        with mock.patch.object(photos, "_source_path", return_value=None):
            self.crop_dir.mkdir(exist_ok=True)
            for f in self.crop_dir.glob("*.jpg"):
                f.unlink()
            resp = self.call("get", f"/api/faces/crop/{fid}")
            self.assertEqual(resp.status_code, 404)
            self.assertIn("연결", resp.get_json().get("error", ""))

    def test_crop_applies_photo_rotation(self):
        from PIL import Image
        self.make_admin(True)
        # 세로 사진(200×400)을 대시보드에서 90도 회전해 보는 중 → 크롭은 회전한 방향 기준
        img = Image.new("RGB", (200, 400), (20, 30, 40))
        for x in range(0, 200):
            for y in range(0, 200):
                img.putpixel((x, y), (200, 30, 30))
        src = self.media_dir / "ROT.jpg"
        img.save(src, "JPEG", quality=92)
        photo = self.add_photo([{"bbox": (0.1, 0.1, 0.4, 0.4), "embedding": axis(0)}])
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO photo_flags (sha256, rotation) VALUES (?, 90)", (photo["sha256"],))
        conn.commit()
        conn.close()
        with mock.patch.object(photos, "_source_path", return_value=src):
            resp = self.call("get", f"/api/faces/crop/{photo['face_ids'][0]}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=False)[:200])
        self.assertTrue(list(self.crop_dir.glob("*_r90.jpg")))   # 회전값이 캐시 키에 반영

    # ---- 4. 민감·숨김 표시와 별개 ----

    def test_face_labeling_does_not_touch_sensitive_or_hidden_flags(self):
        self.make_admin(True)
        p = self.add_photo([{"embedding": axis(0), "score": 0.9}])
        conn = pix.connect(self.db_path)
        try:
            pix.mark_sensitive(conn, [p["sha256"]])
            pix.mark_hidden(conn, [p["sha256"]])
            conn.commit()
            pf.cluster_unassigned_faces(conn, 0.45)
            cid = conn.execute("SELECT cluster_id FROM photo_faces WHERE sha256=?", (p["sha256"],)).fetchone()[0]
        finally:
            conn.close()
        resp = self.call("post", "/api/faces/assign", json={"cluster_id": cid, "name": "세진"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        person_id = resp.get_json()["person_id"]
        conn = pix.connect(self.db_path)
        try:
            fl = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256=?", (p["sha256"],)).fetchone()
            self.assertEqual((fl[0], fl[1]), (1, 1))   # 민감·숨김 표시는 그대로
            # 인물 태그는 붙지만 사진 자체는 여전히 민감·숨김으로 숨겨짐
            tag = conn.execute("SELECT tag, source FROM photo_tags WHERE sha256=?", (p["sha256"],)).fetchone()
            self.assertEqual((tag[0], tag[1]), ("세진", "face"))
        finally:
            conn.close()
        # 이름 변경·삭제도 민감·숨김 표시를 건드리지 않음
        self.assertEqual(self.call("patch", f"/api/faces/people/{person_id}", json={"name": "박세진"}).status_code, 200)
        self.assertEqual(self.call("delete", f"/api/faces/people/{person_id}").status_code, 200)
        conn = pix.connect(self.db_path)
        try:
            fl = conn.execute("SELECT sensitive, hidden FROM photo_flags WHERE sha256=?", (p["sha256"],)).fetchone()
            self.assertEqual((fl[0], fl[1]), (1, 1))
        finally:
            conn.close()

    # ---- 5. 템플릿 배선 ----

    def test_template_wires_face_panel_inside_admin_photo_manage(self):
        html = TEMPLATE
        for needle in (
            'id="photoFacesBox"', '👥 인물 라벨링', 'id="photoFacesStatus"', 'id="photoFacesEngine"',
            'id="photoFacesClusterBtn"', '🔄 자동 묶기', 'id="photoFaceClusters"', 'id="photoFacePeople"',
            'id="photoFaceClustersMeta"', 'id="photoFacePeopleMeta"',
            'loadFacesPanel()', 'loadFaceStatus()', 'loadFaceClusters()', 'loadFacePeople()',
            'runFaceCluster()', 'assignFaceCluster(', 'renameFacePerson(', 'deleteFacePerson(',
            'openFacePersonPhotos(', 'faceCropUrl(', '이름 지정', '이름 변경', '삭제',
            'placeholder="이름 입력"', 'maxlength="40"', 'photo-faces-grid', 'photo-faces-engine',
            '/api/faces/status', '/api/faces/clusters', '/api/faces/people', '/api/faces/assign',
            '/api/faces/cluster', '/api/faces/crop/',
        ):
            self.assertIn(needle, html, f"템플릿에 {needle!r} 가 없습니다")
        # #photoFacesBox 는 관리자 전용 #tab-photo-manage 를 감싼 {% if is_admin_user %} ~ {% endif %} 안에 있어야 함
        manage = html.index('id="tab-photo-manage"')
        box = html.index('id="photoFacesBox"')
        self.assertEqual(html.count('id="photoFacesBox"'), 1)
        self.assertLess(manage, box)
        open_if = html.rfind('{% if is_admin_user %}', 0, manage)
        close_if = html.index('{% endif %}', open_if)
        self.assertLess(open_if, manage)
        self.assertLess(box, close_if, "#photoFacesBox 가 관리자 블록 밖에 있습니다")
        # 같은 관리자 블록 안: 민감 사진 검토(#photoSensitiveReviewBox) 와 나란히
        self.assertIn('id="photoSensitiveReviewBox"', html[open_if:close_if])
        self.assertIn('id="photoFacesBox"', html[open_if:close_if])

    # ---- 5. 저장소 상태 (CLI) ----

    def test_cli_status_and_face_stats(self):
        self.add_photo([{"embedding": axis(0)}])
        self.add_photo([{"embedding": blend(0, 2, 0.01)}])
        conn = pix.connect(self.db_path)
        try:
            pf.cluster_unassigned_faces(conn, 0.45)
            st = pf.face_stats(conn)
            self.assertEqual(st, {"face_count": 2, "labeled_count": 0, "unassigned_count": 2,
                                  "people_count": 0, "cluster_count": 1})
            res = pf.cmd_status(conn, as_json=True)
            self.assertEqual(res, st)
        finally:
            conn.close()

    def test_url_helpers_accept_base_with_or_without_v1(self):
        self.assertEqual(pf.faces_detect_url("http://192.168.0.52:8770/v1"),
                         "http://192.168.0.52:8770/v1/faces/detect")
        self.assertEqual(pf.faces_detect_url("http://192.168.0.52:8770/v1/"),
                         "http://192.168.0.52:8770/v1/faces/detect")
        self.assertEqual(pf.faces_detect_url("http://192.168.0.52:8770"),
                         "http://192.168.0.52:8770/v1/faces/detect")
        self.assertEqual(pf.faces_status_url("http://192.168.0.52:8770/v1"),
                         "http://192.168.0.52:8770/api/faces/status")
        self.assertEqual(pf.faces_status_url("http://192.168.0.52:8770/"),
                         "http://192.168.0.52:8770/api/faces/status")
        with self.assertRaises(pf.FaceRemoteError):
            pf.faces_detect_url("")


if __name__ == "__main__":
    unittest.main()
