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
- POST /api/faces/scan: 얼굴 스캔이 끝나면 이름 없는 얼굴을 자동으로 묶고 그룹 수를 last_message 에 남긴다.
- GET /api/faces/crop/<id>: 얼굴 bbox 둘레를 잘라 160×160 JPEG (Cache-Control: no-store).
- 템플릿: #photoFacesBox 가 설정 탭의 관리자 전용 🛠 사진 관리 카드 그룹(#settingsPhotoManageGroup) 안에 배선됨.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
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

import esprima  # noqa: E402

try:   # 있으면 실제 JS 를 실행해 안내 문구까지 확인합니다 (없으면 건너뜀)
    import quickjs  # noqa: E402
except Exception:   # pragma: no cover
    quickjs = None

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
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


def _js_eval_json(ctx, fn_name, obj):
    """quickjs 컨텍스트에서 JS 함수에 JSON 객체를 넘겨 결과를 돌려받습니다."""
    literal = json.dumps(json.dumps(obj, ensure_ascii=False))
    return ctx.eval(f"{fn_name}(JSON.parse({literal}))")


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
            self.assertEqual(people_cols, {"id", "name", "note", "hidden", "no_label", "created_at", "updated_at"})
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

    def test_people_matcher_numpy_same_as_python(self):
        """자동 일치 비교는 numpy 판과 순수 파이썬 판이 같은 사람·유사도를 돌려준다."""
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("numpy 없음")
        photo = self.add_photo([{"embedding": axis(0)}, {"embedding": blend(1, 2, 0.4)},
                                {"embedding": axis(3)}])
        face_ids = photo["face_ids"]
        conn = pix.connect(self.db_path)
        try:
            self.assertEqual(pf._people_matcher_numpy(conn)(axis(0)), (None, -1.0))   # 이름 붙은 얼굴 없음
            pf.assign_faces_to_person(conn, face_ids[:1], "가")
            pf.assign_faces_to_person(conn, face_ids[1:], "나")
            fast, slow = pf._people_matcher_numpy(conn), pf._people_matcher_python(conn)
            for vec in (axis(0), blend(0, 1, 0.3), blend(2, 1, 0.2), blend(3, 0, 0.6)):
                got, want = fast(vec), slow(vec)
                self.assertEqual(got[0], want[0])
                self.assertAlmostEqual(got[1], want[1], places=5)
            self.assertEqual(fast([1.0, 0.0]), (None, -1.0))   # 길이가 다르면 일치 없음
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

    def test_scan_candidates_include_hidden_and_skip_sensitive_photos(self):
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
            self.assertIn(hidden["sha256"], cand)          # 숨김 사진은 얼굴 스캔·라벨링에 포함
            self.assertNotIn(already["sha256"], cand)     # 이미 얼굴이 저장된 사진은 제외
            with mock.patch.object(pf, "_load_scan_state", return_value={}):
                pending = [r[1] for r in pf.pending_scan_candidates(conn)]
            self.assertIn(hidden["sha256"], pending)
            self.assertNotIn(sensitive["sha256"], pending)
        finally:
            conn.close()

    def test_remote_engine_status_handles_unreachable_host(self):
        # 연결되지 않는 주소(닫힌 로컬 포트) — 짧은 타임아웃 안에 실패를 dict 로 돌려줌
        st = pf.remote_engine_status("http://127.0.0.1:1/v1", timeout=0.3)
        self.assertFalse(st["reachable"])
        self.assertFalse(st["available"])
        self.assertIn("error", st)

    def test_scan_faces_calls_progress_callback_for_each_photo(self):
        from PIL import Image
        media_dir = Path(self.tmp.name) / "media"
        media_dir.mkdir()
        for i in range(3):
            photo = self.add_photo(taken=f"{DAY}T12:0{i}:00")
            rel = self.rows("SELECT rel_path FROM photo_files WHERE photo_id=?", (photo["id"],))[0]["rel_path"]
            dest = media_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (48, 48), (20 * i, 40, 60)).save(dest, "JPEG")
        events, logs = [], []

        def detect_fn(jpeg, base_url, timeout=60, token=None):
            return {"faces": [{"norm_bbox": [0.1, 0.1, 0.2, 0.2], "score": 0.9, "embedding": axis(0)}]}

        conn = pix.connect(self.db_path)
        try:
            with mock.patch.object(pix, "_connected_roots", return_value={"SSD": media_dir}), \
                 mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json"):
                res = pf.scan_faces(conn, {"media": [{"name": "SSD", "path": str(media_dir)}]},
                                    {"base_url": "http://127.0.0.1:8770/v1"}, limit=2, only_people=False,
                                    log=logs.append, detect_fn=detect_fn, progress=events.append)
        finally:
            conn.close()
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["faces"], 2)
        self.assertEqual(len(events), 2)
        self.assertEqual([e["done"] for e in events], [1, 2])
        self.assertEqual([e["total"] for e in events], [2, 2])
        self.assertEqual(events[-1]["faces"], 2)
        self.assertEqual(events[-1]["matched"], 0)
        self.assertEqual(events[-1]["failed"], 0)
        self.assertFalse(events[-1]["stopped"])

    def test_scan_faces_calls_progress_with_zero_total_when_no_candidates(self):
        events = []
        conn = pix.connect(self.db_path)
        try:
            with mock.patch.object(pf, "FACE_SCAN_STATE", Path(self.tmp.name) / "scanned.json"):
                res = pf.scan_faces(conn, {"media": []}, {"base_url": "http://127.0.0.1:8770/v1"},
                                    log=lambda *_: None, progress=events.append)
        finally:
            conn.close()
        self.assertEqual(res["scanned"], 0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["done"], 0)
        self.assertEqual(events[0]["total"], 0)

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
        login_viewer(self.client)
        faces_api._reset_scan_state()
        self.addCleanup(faces_api._reset_scan_state)
        for p in (
            mock.patch.object(photos, "_db", side_effect=self._fresh_db),
            mock.patch.object(faces_api, "CROP_CACHE_DIR", self.crop_dir),
            mock.patch.object(pf, "remote_engine_status", return_value={
                "reachable": True, "available": True, "loaded": True, "model": "buffalo_l",
                "providers": ["CUDAExecutionProvider", "CPUExecutionProvider"]}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def wait_scan_finished(self, timeout=3.0):
        deadline = time.time() + timeout
        st = None
        while time.time() < deadline:
            st = self.call("get", "/api/faces/status").get_json()
            if not (st.get("scan") or {}).get("running"):
                return st["scan"]
            time.sleep(0.02)
        self.fail(f"얼굴 스캔이 {timeout}초 안에 끝나지 않았습니다: {st and st.get('scan')}")

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    # ---- 도우미 ----

    def add_photo(self, face_specs=(), *, taken=f"{DAY}T09:00:00", width=None, height=None, orientation=None):
        self._n += 1
        sha = hashlib.sha256(f"faces-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, "
                "width, height, orientation) VALUES (?, 100, 'JPEG', 'image', ?, ?, ?, ?, ?)",
                (sha, taken, pix.now_iso(), width, height, orientation)).lastrowid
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
            ("get", "/api/faces/group?cluster_id=1", {}),
            ("get", "/api/faces/group?person_id=1", {}),
            ("get", f"/api/faces/crop/{fid}", {}),
            ("post", "/api/faces/scan", {"json": {}}),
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
        # 스캔 상태도 함께 내려온다
        self.assertIn("scan", st)
        self.assertFalse(st["scan"]["running"])
        for key in ("done", "total", "faces_found", "errors", "last_error", "started_at",
                    "finished_at", "last_message"):
            self.assertIn(key, st["scan"])

        # 자동 묶기
        resp = self.call("post", "/api/faces/cluster", json={"threshold": 0.45})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        clustered = resp.get_json()
        self.assertEqual(clustered["clustered"], 3)
        self.assertEqual(clustered["cluster_count"], 2)
        self.assertEqual(clustered["assigned"], 3)
        self.assertEqual(clustered["clusters"], 2)
        self.assertEqual(clustered["unassigned"], 3)
        self.assertEqual(clustered["total_faces"], 3)
        self.assertEqual(clustered["message"], "묶기 완료 · 2개 그룹 생성 (미분류 3개)")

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

    def test_cluster_shows_clear_message_when_no_faces_scanned(self):
        self.make_admin(True)
        resp = self.call("post", "/api/faces/cluster", json={})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(data["total_faces"], 0)
        self.assertEqual(data["assigned"], 0)
        self.assertEqual(data["clusters"], 0)
        self.assertEqual(data["unassigned"], 0)
        self.assertEqual(data["message"], "아직 스캔된 얼굴이 없어요. 먼저 '🔍 얼굴 스캔'을 눌러 주세요.")
        # 얼굴이 있지만 모두 이름이 붙은 경우에도 조용히 끝나지 않고 이유를 알려 준다
        photo = self.add_photo([{"embedding": axis(0)}])
        self.call("post", "/api/faces/assign", json={"face_ids": [photo["face_ids"][0]], "name": "선우"})
        data = self.call("post", "/api/faces/cluster", json={}).get_json()
        self.assertEqual(data["total_faces"], 1)
        self.assertEqual(data["assigned"], 0)
        self.assertEqual(data["unassigned"], 0)
        self.assertEqual(data["message"], "모든 얼굴(1개)에 이미 이름이 붙어 있어요.")

    # ---- 2-1. 배경 얼굴 스캔 ----

    def test_scan_endpoint_starts_background_job_updates_status_and_returns_409(self):
        self.make_admin(True)
        gate = threading.Event()
        called = {}

        def fake_scan(limit, only_people, redo, progress, log):
            called.update(limit=limit, only_people=only_people, redo=redo)
            log("[*] 2장에서 얼굴을 검출합니다")
            progress({"done": 1, "total": 2, "faces": 5, "matched": 1, "failed": 0, "no_source": 0, "stopped": False})
            gate.wait(3)
            progress({"done": 2, "total": 2, "faces": 8, "matched": 2, "failed": 0, "no_source": 0, "stopped": False})
            return {"scanned": 2, "faces": 8, "matched": 2, "failed": 0, "no_source": 0, "stopped": False}

        with mock.patch.object(faces_api, "_execute_scan", side_effect=fake_scan):
            resp = self.call("post", "/api/faces/scan", json={})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
            body = resp.get_json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["started"])
            self.assertTrue(body["scan"]["running"])
            self.assertEqual(body["scan"]["limit"], 50)
            self.assertTrue(body["scan"]["only_people"])
            # 첫 사진 진행 상황이 GET /api/faces/status.scan 에 나타난다
            deadline = time.time() + 2
            st = None
            while time.time() < deadline:
                st = self.call("get", "/api/faces/status").get_json()
                if st["scan"]["done"] >= 1:
                    break
                time.sleep(0.02)
            self.assertTrue(st["scan"]["running"])
            self.assertEqual(st["scan"]["done"], 1)
            self.assertEqual(st["scan"]["total"], 2)
            self.assertEqual(st["scan"]["faces_found"], 5)
            self.assertEqual(st["scan"]["matched"], 1)
            self.assertIn("스캔 중", st["scan"]["last_message"])
            self.assertTrue(st["scan"]["started_at"])

            # 진행 중에 다시 시작하면 409 scan_running
            resp2 = self.call("post", "/api/faces/scan", json={})
            self.assertEqual(resp2.status_code, 409)
            self.assertEqual(resp2.get_json()["code"], "scan_running")
            self.assertTrue(resp2.get_json()["scan"]["running"])

            gate.set()
            scan = self.wait_scan_finished()
        self.assertFalse(scan["running"])
        self.assertEqual(scan["done"], 2)
        self.assertEqual(scan["total"], 2)
        self.assertEqual(scan["faces_found"], 8)
        self.assertEqual(scan["matched"], 2)
        self.assertEqual(scan["errors"], 0)
        self.assertIsNone(scan["last_error"])
        self.assertTrue(scan["finished_at"])
        self.assertEqual(scan["last_message"], "완료 · 2장 중 얼굴 8개 발견 (자동 일치 2개)")
        self.assertEqual(called, {"limit": 50, "only_people": True, "redo": False})

    def test_scan_endpoint_accepts_limit_options_and_validates_input(self):
        self.make_admin(True)
        called = {}

        def fake_scan(limit, only_people, redo, progress, log):
            called.update(limit=limit, only_people=only_people, redo=redo)
            return {"scanned": 0, "faces": 0, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}

        with mock.patch.object(faces_api, "_execute_scan", side_effect=fake_scan):
            for bad in (-1, "abc", True):
                resp = self.call("post", "/api/faces/scan", json={"limit": bad})
                self.assertEqual(resp.status_code, 400, f"limit={bad!r} → {resp.status_code}")
            self.assertFalse(self.call("get", "/api/faces/status").get_json()["scan"]["running"])

            resp = self.call("post", "/api/faces/scan", json={"limit": 0, "only_people": False})
            self.assertEqual(resp.status_code, 202)
            self.assertEqual(resp.get_json()["scan"]["limit"], 0)
            self.assertFalse(resp.get_json()["scan"]["only_people"])
            scan = self.wait_scan_finished()
            self.assertEqual(called, {"limit": 0, "only_people": False, "redo": False})
            self.assertIn("새로 스캔할 사진이 없습니다", scan["last_message"])
            self.assertNotIn("인물 사진 우선", scan["last_message"])
            self.assertFalse(scan["running"])
            # 기본값(인물 사진 우선)으로 후보가 없으면 끄고 다시 시도하라고 안내한다
            resp = self.call("post", "/api/faces/scan", json={})
            self.assertEqual(resp.status_code, 202)
            scan = self.wait_scan_finished()
            self.assertIn("인물 사진 우선", scan["last_message"])

    def test_scan_endpoint_gives_graceful_errors_for_engine_problems(self):
        self.make_admin(True)
        cases = [
            ({"reachable": False, "available": False, "loaded": False, "error": "연결 실패"},
             "engine_unreachable", "PC"),
            ({"reachable": True, "available": False, "loaded": False, "error": "insightface 없음",
              "install_hint": "pip install insightface onnxruntime"}, "engine_unavailable", "pip install insightface"),
            ({"reachable": True, "available": True, "loaded": False, "error": "모델 로드 실패"},
             "engine_error", "모델 로드 실패"),
        ]
        for engine, code, needle in cases:
            with self.subTest(code=code), \
                 mock.patch.object(pf, "remote_engine_status", return_value=engine), \
                 mock.patch.object(faces_api, "_execute_scan") as exec_mock:
                resp = self.call("post", "/api/faces/scan", json={})
                self.assertEqual(resp.status_code, 503)
                data = resp.get_json()
                self.assertEqual(data["code"], code)
                self.assertIn(needle, data["error"])
                exec_mock.assert_not_called()
                self.assertFalse(self.call("get", "/api/faces/status").get_json()["scan"]["running"])
        # available=True, loaded=False, 오류 없음 → 첫 검출 때 지연 로드하므로 시작할 수 있다
        with mock.patch.object(pf, "remote_engine_status", return_value={
                "reachable": True, "available": True, "loaded": False, "model": "buffalo_l"}), \
             mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 1, "faces": 2, "matched": 0, "failed": 0, "no_source": 0, "stopped": False}):
            resp = self.call("post", "/api/faces/scan", json={})
            self.assertEqual(resp.status_code, 202)
            self.wait_scan_finished()

    def test_scan_worker_records_exception_and_fatal_stop(self):
        self.make_admin(True)
        with mock.patch.object(faces_api, "_execute_scan", side_effect=RuntimeError("boom")):
            resp = self.call("post", "/api/faces/scan", json={"limit": 5})
            self.assertEqual(resp.status_code, 202)
            scan = self.wait_scan_finished()
        self.assertFalse(scan["running"])
        self.assertTrue(scan["stopped"])
        self.assertIn("RuntimeError: boom", scan["last_error"])
        self.assertIn("스캔 오류", scan["last_message"])
        self.assertTrue(scan["finished_at"])

        def fatal_scan(limit, only_people, redo, progress, log):
            log("[!] 중단: 얼굴 검출 요청 오류 503: InsightFace 없음")
            return {"scanned": 1, "faces": 0, "matched": 0, "failed": 0, "no_source": 0, "stopped": True}

        with mock.patch.object(faces_api, "_execute_scan", side_effect=fatal_scan):
            self.assertEqual(self.call("post", "/api/faces/scan", json={}).status_code, 202)
            scan = self.wait_scan_finished()
        self.assertTrue(scan["stopped"])
        self.assertIn("InsightFace 없음", scan["last_error"])
        self.assertIn("중단됨", scan["last_message"])

    def test_scan_triggers_auto_cluster_when_faces_found_and_reports_groups(self):
        self.make_admin(True)
        # 닮은 얼굴 2개 + 다른 얼굴 1개 → 스캔이 끝나면 자동으로 2개 그룹이 되어야 합니다
        self.add_photo([{"embedding": axis(0), "score": 0.9}])
        self.add_photo([{"embedding": blend(0, 4, 0.02), "score": 0.85},
                        {"embedding": axis(1), "score": 0.8}])
        conn = pix.connect(self.db_path)
        try:
            before = conn.execute(
                "SELECT COUNT(*) FROM photo_faces WHERE cluster_id IS NOT NULL").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before, 0)

        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 2, "faces": 3, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False}), \
             mock.patch.object(pf, "cluster_unassigned_faces",
                               wraps=pf.cluster_unassigned_faces) as cluster_mock:
            resp = self.call("post", "/api/faces/scan", json={})
            self.assertEqual(resp.status_code, 202, resp.get_data(as_text=True))
            scan = self.wait_scan_finished()

        cluster_mock.assert_called_once()
        self.assertFalse(scan["running"])
        self.assertFalse(scan["stopped"])
        self.assertIsNone(scan["last_error"])
        self.assertEqual(scan["last_message"],
                         "완료 · 2장 중 얼굴 3개 발견 · 2개 그룹으로 묶음")
        conn = pix.connect(self.db_path)
        try:
            rows = conn.execute("SELECT id, cluster_id FROM photo_faces ORDER BY id").fetchall()
        finally:
            conn.close()
        self.assertEqual([r[1] is not None for r in rows], [True, True, True])
        self.assertEqual(rows[0][1], rows[1][1])          # 닮은 얼굴끼리 같은 그룹
        self.assertNotEqual(rows[0][1], rows[2][1])
        self.assertEqual(len({r[1] for r in rows}), 2)

    def test_scan_auto_cluster_skipped_when_stopped_or_no_unassigned_faces(self):
        self.make_admin(True)
        # 중단된 스캔(stopped)은 얼굴이 발견됐어도 자동 묶기를 부르지 않습니다
        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 1, "faces": 3, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": True}), \
             mock.patch.object(pf, "cluster_unassigned_faces") as cluster_mock:
            self.assertEqual(self.call("post", "/api/faces/scan", json={}).status_code, 202)
            scan = self.wait_scan_finished()
        cluster_mock.assert_not_called()
        self.assertTrue(scan["stopped"])
        self.assertIn("중단됨", scan["last_message"])
        # 스캔할 사진이 없고 미분류 얼굴도 없으면 자동 묶기를 부르지 않습니다
        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 0, "faces": 0, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False}), \
             mock.patch.object(pf, "cluster_unassigned_faces") as cluster_mock:
            self.assertEqual(self.call("post", "/api/faces/scan", json={}).status_code, 202)
            scan = self.wait_scan_finished()
        cluster_mock.assert_not_called()
        self.assertIn("새로 스캔할 사진이 없습니다", scan["last_message"])
        self.assertNotIn("그룹으로 묶음", scan["last_message"])

    def test_scan_with_no_candidates_still_clusters_leftover_unassigned_faces(self):
        self.make_admin(True)
        self.add_photo([{"embedding": axis(0), "score": 0.9}])
        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 0, "faces": 0, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False}):
            self.assertEqual(self.call("post", "/api/faces/scan", json={}).status_code, 202)
            scan = self.wait_scan_finished()
        self.assertIn("새로 스캔할 사진이 없습니다", scan["last_message"])
        self.assertIn("1개 그룹으로 묶음", scan["last_message"])
        conn = pix.connect(self.db_path)
        try:
            cid = conn.execute("SELECT cluster_id FROM photo_faces").fetchone()[0]
        finally:
            conn.close()
        self.assertIsNotNone(cid)

    def test_scan_auto_cluster_failure_does_not_fail_scan(self):
        self.make_admin(True)
        self.add_photo([{"embedding": axis(0), "score": 0.9}])
        with mock.patch.object(faces_api, "_execute_scan", return_value={
                "scanned": 1, "faces": 1, "matched": 0, "failed": 0, "no_source": 0,
                "stopped": False}), \
             mock.patch.object(pf, "cluster_unassigned_faces",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.call("post", "/api/faces/scan", json={}).status_code, 202)
            scan = self.wait_scan_finished()
        self.assertFalse(scan["running"])
        self.assertFalse(scan["stopped"])
        self.assertIsNone(scan["last_error"])
        self.assertEqual(scan["last_message"], "완료 · 1장 중 얼굴 1개 발견")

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

    # 얼굴 확대·원본 보기 모달용 그룹 얼굴 목록과 크롭 size 검증
    def test_group_endpoint_returns_face_bbox_photo_metadata(self):
        self.make_admin(True)
        p1 = self.add_photo([{"embedding": axis(0), "score": 0.95, "bbox": (0.1, 0.2, 0.3, 0.4)}],
                            taken="2026-12-18T09:00:00", width=400, height=300, orientation=1)
        p2 = self.add_photo([{"embedding": blend(0, 3, 0.02), "score": 0.8, "bbox": (0.2, 0.2, 0.2, 0.2)}],
                            taken="2026-12-17T18:30:00", width=600, height=800, orientation=1)
        # p2 는 대시보드에서 90도 회전해 보는 중 → 보이는 방향 크기는 800×600
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO photo_flags (sha256, rotation) VALUES (?, 90)", (p2["sha256"],))
        conn.commit()
        conn.close()
        self.assertEqual(self.call("post", "/api/faces/cluster", json={"threshold": 0.45}).status_code, 200)
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        self.assertEqual(len(clusters), 1)
        top = clusters[0]
        cid = top["cluster_id"]

        # 그룹 목록(samples)에도 같은 얼굴 정보가 함께 온다 (기존 키 유지)
        sample = top["samples"][0]
        self.assertEqual(sample["face_id"], top["sample_face_ids"][0])
        self.assertEqual(sample["url"], f"/api/faces/crop/{sample['face_id']}")
        self.assertEqual(sample["crop_url_large"], f"/api/faces/crop/{sample['face_id']}?size=480")
        for key in ("photo_id", "bbox", "bbox_x", "bbox_y", "bbox_w", "bbox_h", "det_score",
                    "score", "taken_at", "day", "filename", "rel_path", "media", "img_w", "img_h",
                    "rotation", "sensitive", "hidden"):
            self.assertIn(key, sample, f"samples 에 {key} 가 없습니다")
        self.assertEqual(sample["photo_id"], p1["id"])
        self.assertEqual(sample["filename"], f"IMG_{p1['id']}.JPG")
        self.assertEqual(sample["rel_path"], f"2026/12/IMG_{p1['id']}.JPG")
        self.assertEqual(sample["media"], "SSD")
        self.assertEqual((sample["img_w"], sample["img_h"]), (400, 300))

        resp = self.call("get", f"/api/faces/group?cluster_id={cid}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(data["kind"], "cluster")
        self.assertEqual(data["cluster_id"], cid)
        self.assertIsNone(data["person_id"])
        self.assertEqual(data["label"], f"미분류 그룹 #{cid}")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["photo_count"], 2)
        self.assertEqual(data["limit"], 200)
        self.assertEqual(data["offset"], 0)
        faces = data["faces"]
        self.assertEqual(len(faces), 2)
        # 검출 점수 높은 순 (p1 얼굴이 먼저)
        self.assertEqual(faces[0]["face_id"], p1["face_ids"][0])
        self.assertEqual(faces[1]["face_id"], p2["face_ids"][0])
        f0 = faces[0]
        self.assertEqual(f0["photo_id"], p1["id"])
        self.assertEqual(f0["sha256"], p1["sha256"])
        self.assertEqual(f0["bbox"], {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4})
        self.assertEqual((f0["bbox_x"], f0["bbox_y"], f0["bbox_w"], f0["bbox_h"]), (0.1, 0.2, 0.3, 0.4))
        self.assertAlmostEqual(f0["det_score"], 0.95)
        self.assertAlmostEqual(f0["score"], 0.95)
        self.assertEqual(f0["taken_at"], "2026-12-18T09:00:00")
        self.assertEqual(f0["day"], "2026-12-18")
        self.assertEqual(f0["filename"], f"IMG_{p1['id']}.JPG")
        self.assertEqual(f0["rel_path"], f"2026/12/IMG_{p1['id']}.JPG")
        self.assertEqual(f0["media"], "SSD")
        self.assertEqual((f0["img_w"], f0["img_h"]), (400, 300))
        self.assertEqual(f0["rotation"], 0)
        self.assertFalse(f0["sensitive"])
        self.assertFalse(f0["hidden"])
        self.assertIsNone(f0["person_id"])
        self.assertEqual(f0["cluster_id"], cid)
        self.assertEqual(f0["crop_url"], f"/api/faces/crop/{f0['face_id']}")
        self.assertEqual(f0["crop_url_large"], f"/api/faces/crop/{f0['face_id']}?size=480")
        f1 = faces[1]
        self.assertEqual(f1["photo_id"], p2["id"])
        self.assertEqual(f1["rotation"], 90)
        self.assertEqual((f1["img_w"], f1["img_h"]), (800, 600))   # 90° 회전한 보이는 방향

        # limit·offset 페이지
        page = self.call("get", f"/api/faces/group?cluster_id={cid}&limit=1&offset=1").get_json()
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["count"], 1)
        self.assertEqual(page["offset"], 1)
        self.assertEqual([f["face_id"] for f in page["faces"]], [p2["face_ids"][0]])
        clamped = self.call("get", f"/api/faces/group?cluster_id={cid}&limit=99999").get_json()
        self.assertEqual(clamped["limit"], 500)

        # 이름을 붙이면 같은 얼굴이 사람(person_id) 목록으로 보인다
        assigned = self.call("post", "/api/faces/assign", json={"cluster_id": cid, "name": "선우"}).get_json()
        pid = assigned["person_id"]
        people = self.call("get", "/api/faces/people").get_json()["people"]
        self.assertEqual(people[0]["samples"][0]["photo_id"] in (p1["id"], p2["id"]), True)
        self.assertIn("bbox_x", people[0]["samples"][0])
        resp = self.call("get", f"/api/faces/group?person_id={pid}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        pdata = resp.get_json()
        self.assertEqual(pdata["kind"], "person")
        self.assertEqual(pdata["person_id"], pid)
        self.assertEqual(pdata["person_name"], "선우")
        self.assertEqual(pdata["label"], "등록 인물 · 선우")
        self.assertEqual(pdata["total"], 2)
        self.assertEqual({f["person_id"] for f in pdata["faces"]}, {pid})
        self.assertEqual({f["person_name"] for f in pdata["faces"]}, {"선우"})
        self.assertEqual({f["cluster_id"] for f in pdata["faces"]}, {None})

        # 잘못된 요청
        for path, status in (("/api/faces/group", 400),
                             (f"/api/faces/group?cluster_id={cid}&person_id={pid}", 400),
                             ("/api/faces/group?cluster_id=abc", 400),
                             ("/api/faces/group?person_id=xyz", 400),
                             ("/api/faces/group?cluster_id=99999", 404),
                             ("/api/faces/group?person_id=99999", 404)):
            with self.subTest(path=path):
                resp = self.call("get", path)
                self.assertEqual(resp.status_code, status, resp.get_data(as_text=True))
                self.assertIn("error", resp.get_json())

    def test_crop_size_parameter_returns_larger_jpeg_and_clamps_bounds(self):
        from PIL import Image
        self.make_admin(True)
        img = Image.new("RGB", (400, 300), (30, 90, 180))
        for x in range(100, 220):
            for y in range(60, 200):
                img.putpixel((x, y), (220, 60, 40))
        src = self.media_dir / "IMG_SIZE.jpg"
        img.save(src, "JPEG", quality=92)
        bbox = (100 / 400, 60 / 300, 120 / 400, 140 / 300)
        photo = self.add_photo([{"bbox": bbox, "embedding": axis(0)}])
        fid = photo["face_ids"][0]
        with mock.patch.object(photos, "_source_path", return_value=src):
            for query, expect_size, suffix in (("?size=480", 480, "_s480.jpg"),
                                               ("?size=99999", faces_api.FACE_CROP_MAX_SIZE, "_s800.jpg"),
                                               ("?size=10", faces_api.FACE_CROP_MIN_SIZE, "_s64.jpg"),
                                               ("?size=abc", 160, None),
                                               ("", 160, None)):
                with self.subTest(query=query):
                    resp = self.call("get", f"/api/faces/crop/{fid}{query}")
                    self.assertEqual(resp.status_code, 200, resp.get_data(as_text=False)[:200])
                    self.assertEqual(resp.mimetype, "image/jpeg")
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    data = resp.get_data()
                    self.assertTrue(data[:2] == b"\xff\xd8")
                    with Image.open(io.BytesIO(data)) as out:
                        self.assertEqual(out.size, (expect_size, expect_size))
                    resp.close()
                    if suffix:
                        self.assertTrue(list(self.crop_dir.glob(f"*{suffix}")))
        # 크기 계산 도우미
        self.assertEqual(faces_api._parse_crop_size(None), 160)
        self.assertEqual(faces_api._parse_crop_size("480"), 480)
        self.assertEqual(faces_api._parse_crop_size("0"), faces_api.FACE_CROP_MIN_SIZE)
        self.assertEqual(faces_api._parse_crop_size("-5"), faces_api.FACE_CROP_MIN_SIZE)
        self.assertEqual(faces_api._parse_crop_size("5000"), faces_api.FACE_CROP_MAX_SIZE)
        self.assertEqual(faces_api._parse_crop_size("abc"), 160)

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
            'id="photoFacesScanBtn"', '🔍 얼굴 스캔 (50장)', 'id="photoFacesScanLimit"',
            '<option value="50" selected>50장</option>', '<option value="200">200장</option>',
            '<option value="0">전체</option>', 'id="photoFacesScanOnlyPeople"', '인물 사진 우선',
            'id="photoFacesScanLine"', 'id="photoFacesScanText"', 'id="photoFacesScanBar"',
            'id="photoFacesScanFill"', 'runFaceScan()', 'updateFaceScanBtnLabel()',
            'pollFaceScan', 'faceScanProgressText', 'faceClusterMessage',
            "'/api/faces/scan'", '검출 엔진 · 대기 (첫 스캔 때 자동 로드)',
            "아직 스캔된 얼굴이 없어요. 먼저 '🔍 얼굴 스캔'을 눌러 주세요.",
            # 얼굴 확대·원본 보기 모달
            'id="facePreviewModal"', 'id="facePreviewImg"', 'id="facePreviewPhotoImg"',
            'id="facePreviewPhotoWrap"', 'id="facePreviewBbox"', 'id="facePreviewPrev"',
            'id="facePreviewNext"', 'id="facePreviewInfo"', 'id="facePreviewTabCrop"',
            'id="facePreviewTabPhoto"', 'id="facePreviewOpenViewer"', 'id="facePreviewPhotoError"',
            'openFacePreview(', 'closeFacePreview()', 'stepFacePreview(', 'setFacePreviewMode(',
            'openFacePreviewInViewer()', 'facePreviewBboxPct', 'facePreviewPhotoUrl',
            'facePreviewInfoHtml', 'facePreviewScoreText', 'facePreviewGroupLabel',
            '/api/faces/group?', '원본 사진 (얼굴 표시)', '얼굴 확대', '사진 뷰어에서 열기',
            'size=480', 'show_sensitive=1', 'face-preview-bbox', 'face-preview-crop',
            'photo-faces-thumb', "'cluster'", "'person'",
        ):
            self.assertIn(needle, html, f"템플릿에 {needle!r} 가 없습니다")
        # 얼굴 스캔 버튼은 🔄 자동 묶기 와 같은 툴바(#photoFacesBox 안)에 있다
        box_start = html.index('id="photoFacesBox"')
        box_end = html.index('</details>', box_start)
        box_html = html[box_start:box_end]
        self.assertIn('id="photoFacesScanBtn"', box_html)
        self.assertIn('id="photoFacesClusterBtn"', box_html)
        self.assertIn('id="photoFacesScanLine"', box_html)
        self.assertLess(box_html.index('id="photoFacesScanLine"'), box_html.index('id="photoFaceClusters"'))
        # 메인 스크립트 전체 구문 검사 (esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣음)
        m = re.search(r"<script>\n(.*?)\n</script>", html, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)
        if quickjs is not None:
            ctx = quickjs.Context()
            ctx.eval("function __faceScanSyntaxCheck() {\n" + js + "\n}")
        # #photoFacesBox 는 설정 탭의 관리자 전용 🛠 사진 관리 카드 그룹(#settingsPhotoManageGroup)을 감싼 {% if is_admin_user %} ~ {% endif %} 안에 있어야 함
        group = html.index('id="settingsPhotoManageGroup"')
        box = html.index('id="photoFacesBox"')
        self.assertEqual(html.count('id="photoFacesBox"'), 1)
        self.assertLess(group, box)
        self.assertLess(html.index('id="tab-settings"'), group)
        self.assertIn('id="settingsCardPhotoFaces"', html)
        open_if = html.rfind('{% if is_admin_user %}', 0, group)
        close_if = html.index('{% endif %}', open_if)
        self.assertLess(open_if, group)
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


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class FaceScanJsTest(unittest.TestCase):
    """얼굴 스캔 진행률·묶기 안내 문구를 실제 JS 로 실행해 확인합니다."""

    @classmethod
    def setUpClass(cls):
        start = TEMPLATE.index("function faceScanProgressText(scan)")
        end = TEMPLATE.index("function renderFaceScanLine()")
        cls.js = TEMPLATE[start:end]
        assert "faceClusterMessage" in cls.js

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.js)

    def test_progress_text_while_running_and_finished(self):
        running = _js_eval_json(self.ctx, "faceScanProgressText",
                                {"running": True, "done": 12, "total": 50, "faces_found": 18})
        self.assertEqual(running, "스캔 중 · 12/50장 · 얼굴 18개 발견")
        preparing = _js_eval_json(self.ctx, "faceScanProgressText", {"running": True, "done": 0, "total": 0})
        self.assertEqual(preparing, "스캔 준비 중…")
        finished = _js_eval_json(self.ctx, "faceScanProgressText", {
            "running": False, "done": 50, "total": 50, "faces_found": 23,
            "finished_at": "2026-12-20T12:00:00", "last_message": "완료 · 50장 중 얼굴 23개 발견"})
        self.assertEqual(finished, "완료 · 50장 중 얼굴 23개 발견")
        fallback = _js_eval_json(self.ctx, "faceScanProgressText", {
            "running": False, "done": 50, "total": 50, "faces_found": 23, "finished_at": "2026-12-20T12:00:00"})
        self.assertEqual(fallback, "완료 · 50장 중 얼굴 23개 발견")
        error = _js_eval_json(self.ctx, "faceScanProgressText", {
            "running": False, "last_error": "InsightFace 없음", "finished_at": "2026-12-20T12:00:00"})
        self.assertEqual(error, "⚠ InsightFace 없음")

    def test_cluster_message_when_zero_faces_and_with_groups(self):
        zero = _js_eval_json(self.ctx, "faceClusterMessage", {"total_faces": 0})
        self.assertEqual(zero, "아직 스캔된 얼굴이 없어요. 먼저 '🔍 얼굴 스캔'을 눌러 주세요.")
        grouped = _js_eval_json(self.ctx, "faceClusterMessage",
                                {"total_faces": 10, "clusters": 3, "unassigned": 7})
        self.assertEqual(grouped, "묶기 완료 · 3개 그룹 생성 (미분류 7개)")
        backend = _js_eval_json(self.ctx, "faceClusterMessage",
                                {"total_faces": 0, "message": "서버 안내 문구"})
        self.assertEqual(backend, "서버 안내 문구")


@unittest.skipUnless(quickjs is not None, "quickjs 가 없어 JS 실행 검증을 건너뜁니다")
class FacePreviewJsTest(unittest.TestCase):
    """얼굴 확대 모달의 박스 위치·신뢰도·촬영일·그룹 이름 도우미를 실제 JS 로 실행해 확인합니다."""

    @classmethod
    def setUpClass(cls):
        start = TEMPLATE.index("function facePreviewBboxPct(face)")
        end = TEMPLATE.index("function facePreviewInfoHtml(face, index, total)")
        cls.js = TEMPLATE[start:end]
        assert "facePreviewGroupLabel" in cls.js

    def setUp(self):
        self.ctx = quickjs.Context()
        self.ctx.eval(self.js)

    def _eval_obj(self, fn_name, obj):
        literal = json.dumps(json.dumps(obj, ensure_ascii=False))
        return json.loads(self.ctx.eval(f"JSON.stringify({fn_name}(JSON.parse({literal})))"))

    def test_bbox_pct_and_clamping(self):
        pct = self._eval_obj("facePreviewBboxPct",
                             {"bbox_x": 0.25, "bbox_y": 0.1, "bbox_w": 0.5, "bbox_h": 0.4})
        self.assertEqual(pct, {"left": "25.000%", "top": "10.000%", "width": "50.000%", "height": "40.000%"})
        # 사진 밖으로 넘치지 않게 0..1 로 자른다
        edge = self._eval_obj("facePreviewBboxPct",
                              {"bbox_x": 0.8, "bbox_y": 0.9, "bbox_w": 0.5, "bbox_h": 0.5})
        self.assertEqual(edge, {"left": "80.000%", "top": "90.000%", "width": "20.000%", "height": "10.000%"})
        neg = self._eval_obj("facePreviewBboxPct",
                             {"bbox_x": -0.2, "bbox_y": -0.1, "bbox_w": 0.3, "bbox_h": 0.2})
        self.assertEqual(neg, {"left": "0.000%", "top": "0.000%", "width": "30.000%", "height": "20.000%"})
        # 중첩 bbox({x,y,w,h}) 도 읽는다
        nested = self._eval_obj("facePreviewBboxPct",
                                {"bbox": {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}})
        self.assertEqual(nested, {"left": "10.000%", "top": "20.000%", "width": "30.000%", "height": "40.000%"})

    def test_score_taken_and_group_label(self):
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewScoreText", {"det_score": 0.9}), "90.0% (0.900)")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewScoreText", {"score": 0.85}), "85.0% (0.850)")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewScoreText", {"score": 0}), "")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewTakenText",
                                       {"taken_at": "2026-12-18T09:05:00"}), "2026-12-18 09:05")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewTakenText", {"day": "2026-12-18"}), "2026-12-18")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewTakenText", {}), "")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewGroupLabel", {"cluster_id": 3}), "미분류 그룹 #3")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewGroupLabel", {"person_name": "선우"}),
                         "등록 인물 · 선우")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewGroupLabel", {"person_id": 2}), "등록 인물 #2")
        self.assertEqual(_js_eval_json(self.ctx, "facePreviewGroupLabel", {}), "이름 없음")


if __name__ == "__main__":
    unittest.main()
