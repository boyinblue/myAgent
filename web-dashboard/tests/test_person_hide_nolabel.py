#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 사람 숨기기 · 🚷 라벨링 안 함 회귀 테스트

- 숨기기: 목록·태그에서 빠지고 그 사람이 나온 사진(함께 찍은 사진 포함)과 새 사진도 숨김.
  해제하면 이 기능이 숨긴 사진만 되돌리고, 원래 숨긴 사진·사진 하나만 직접 푼 결정은 유지.
- 라벨링 안 함: 태그 없이 새 사진의 같은 얼굴도 계속 제외, 되돌리면 미분류 그룹이나 원래 이름으로.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p test_person_hide_nolabel.py -v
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
import faces  # noqa: E402
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

ANN, BOB, STRANGER = ([1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0])


def face(vec, x=0.1):
    return {"bbox": [x, 0.1, 0.2, 0.2], "score": 0.9, "embedding": vec}


class PersonHideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.conn = self._open()
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name) VALUES (1, 'SSD')")
        self.conn.commit()
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        fresh = lambda *a, **k: (self._open(), {"media": [], "db_path": self.db_path})   # noqa: E731
        for target, name in ((photos, "_db"), (faces, "_db"), (faces, "_db_busy")):
            p = mock.patch.object(target, name, side_effect=fresh)
            p.start()
            self.addCleanup(p.stop)
        photos._invalidate_caches()
        self.admin(True)
        self.n = 0
        self.ann = self.photo(face(ANN))
        self.both = self.photo(face(ANN), face(BOB, 0.6))
        self.bob = self.photo(face(BOB))
        pf.cluster_unassigned_faces(self.conn)
        self.ann_id = pf.assign_cluster_to_person(self.conn, self.cluster_of(self.ann), "Ann")["person_id"]
        self.bob_id = pf.assign_cluster_to_person(self.conn, self.cluster_of(self.bob), "Bob")["person_id"]

    def _open(self):
        conn = pix.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        pix.register_functions(conn)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn

    def admin(self, on):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def photo(self, *found):
        self.n += 1
        sha = hashlib.sha256(f"hide-{self.n}".encode()).hexdigest()
        pid = self.conn.execute("INSERT INTO photos (sha256, media_type, taken_at) VALUES (?, 'image', '2026-12-19T10:00:00')",
                                (sha,)).lastrowid
        self.conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                          (pid, f"P/{pid}.jpg", f"{pid}.jpg"))
        self.conn.commit()
        pf.store_detected_faces(self.conn, sha, list(found))
        return sha

    def cluster_of(self, sha):
        return self.conn.execute("SELECT cluster_id FROM photo_faces WHERE sha256 = ? AND person_id IS NULL", (sha,)).fetchone()[0]

    def hidden(self):
        return {r[0] for r in self.conn.execute("SELECT sha256 FROM photo_flags WHERE hidden = 1")}

    def tags(self, sha):
        return {r[0] for r in self.conn.execute("SELECT tag FROM photo_tags WHERE sha256 = ?", (sha,))}

    def patch(self, pid, **body):
        return self.call("patch", f"/api/faces/people/{pid}", json=body)

    def people(self):
        d = self.call("get", "/api/faces/people").get_json()
        return tuple([p["name"] for p in d[k]] for k in ("people", "hidden", "no_label"))

    def test_hide_person_and_photos_then_restore(self):
        self.assertEqual(self.patch(self.ann_id, hidden=True).status_code, 200)
        self.assertEqual(self.hidden(), {self.ann, self.both})
        self.assertEqual(self.tags(self.both), {"Bob"})
        self.assertEqual(self.people(), (["Bob"], ["Ann"], []))
        self.assertEqual(self.call("get", "/api/photos").get_json()["total"], 1)
        new = self.photo(face(ANN))                                   # 새로 스캔한 사진도 숨김
        self.assertIn(new, self.hidden())
        self.assertEqual(self.patch(self.ann_id, hidden=False).status_code, 200)
        self.assertEqual(self.hidden(), set())
        self.assertEqual(self.tags(self.both), {"Ann", "Bob"})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_person_hidden").fetchone()[0], 0)

    def test_manual_choices_are_kept(self):
        pix.mark_hidden(self.conn, [self.ann])                        # 원래 숨겨 둔 사진
        self.conn.commit()
        self.patch(self.ann_id, hidden=True)
        pix.unmark_hidden(self.conn, [self.both])                     # 하나만 직접 다시 보이게
        self.conn.commit()
        pf.store_detected_faces(self.conn, self.both, [])             # 다시 스캔해도 유지
        self.assertEqual(self.hidden(), {self.ann})
        self.patch(self.ann_id, hidden=False)
        self.assertEqual(self.hidden(), {self.ann})

    def test_two_hidden_people_in_one_photo(self):
        self.patch(self.ann_id, hidden=True)
        self.patch(self.bob_id, hidden=True)
        self.patch(self.ann_id, hidden=False)
        self.assertEqual(self.hidden(), {self.both, self.bob})
        self.patch(self.bob_id, hidden=False)
        self.assertEqual(self.hidden(), set())

    def test_hidden_person_cannot_be_deleted_or_merged_away(self):
        self.patch(self.ann_id, hidden=True)
        self.assertEqual(self.call("delete", f"/api/faces/people/{self.ann_id}").status_code, 400)
        self.assertEqual(self.patch(self.ann_id, merge_into_id=self.bob_id).status_code, 400)
        self.assertEqual(self.patch(self.ann_id, no_label=True).status_code, 400)
        self.assertEqual(self.hidden(), {self.ann, self.both})

    def test_wrongly_labelled_face_removed_shows_photo_again(self):
        self.patch(self.ann_id, hidden=True)
        fid = self.conn.execute("SELECT id FROM photo_faces WHERE sha256 = ? AND person_id = ?", (self.both, self.ann_id)).fetchone()[0]
        pf.unassign_face(self.conn, fid)
        self.assertEqual(self.hidden(), {self.ann})

    def test_content_change_keeps_hidden_record(self):
        self.patch(self.ann_id, hidden=True)
        pix._move_content_rows(self.conn, self.ann, "f" * 64)
        self.conn.commit()
        self.assertIn("f" * 64, self.hidden())
        self.patch(self.ann_id, hidden=False)
        self.assertEqual(self.hidden(), set())

    def test_cluster_no_label_is_remembered_and_reversible(self):
        first = self.photo(face(STRANGER))
        pf.cluster_unassigned_faces(self.conn)
        res = self.call("post", f"/api/faces/clusters/{self.cluster_of(first)}/no-label")
        self.assertEqual(res.status_code, 200, res.get_json())
        pid = res.get_json()["person_id"]
        second = self.photo(face(STRANGER))
        self.assertEqual(self.call("get", "/api/faces/clusters").get_json()["clusters"], [])
        self.assertEqual((self.tags(first), self.tags(second), self.hidden()), (set(), set(), set()))
        self.assertEqual(self.people(), (["Ann", "Bob"], [], [f"라벨링 안 함 #{pid}"]))
        self.assertEqual(pf.face_stats(self.conn)["people_count"], 2)
        self.assertEqual(self.patch(pid, no_label=False).status_code, 200)
        clusters = self.call("get", "/api/faces/clusters").get_json()["clusters"]
        self.assertEqual([c["photo_count"] for c in clusters], [2])
        self.assertEqual(self.people(), (["Ann", "Bob"], [], []))

    def test_registered_person_no_label_keeps_name_for_undo(self):
        self.patch(self.ann_id, no_label=True)
        self.assertEqual((self.tags(self.ann), self.tags(self.both), self.hidden()), (set(), {"Bob"}, set()))
        other = self.photo(face(STRANGER))
        pf.cluster_unassigned_faces(self.conn)
        res = self.call("post", "/api/faces/assign", json={"cluster_id": self.cluster_of(other), "name": "Ann"})
        self.assertEqual(res.status_code, 400)
        self.patch(self.ann_id, no_label=False)
        self.assertEqual(self.tags(self.ann), {"Ann"})

    def test_admin_only_and_validation(self):
        self.assertEqual(self.patch(self.ann_id, hidden="yes").status_code, 400)
        self.assertEqual(self.patch(9999, hidden=True).status_code, 404)
        self.assertEqual(self.call("post", "/api/faces/clusters/9999/no-label").status_code, 404)
        self.admin(False)
        self.assertEqual(self.patch(self.ann_id, hidden=True).status_code, 403)
        self.assertEqual(self.call("post", "/api/faces/clusters/1/no-label").status_code, 403)

    def test_old_db_gets_new_columns(self):
        old = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, note TEXT, created_at TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO people (name) VALUES ('Ann')")
        conn.commit()
        conn.close()
        conn = pix.connect(old)
        self.addCleanup(conn.close)
        self.assertEqual(tuple(conn.execute("SELECT hidden, no_label FROM people").fetchone()), (0, 0))


if __name__ == "__main__":
    unittest.main()
