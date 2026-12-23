#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 양력 기념일 자동 태그 회귀 테스트

- date_tag_rules: 기본 공용 양력 기념일 11개(신정·삼일절·어린이날·어버이날·현충일·광복절·개천절·한글날·
  크리스마스이브·크리스마스·연말)를 한 번만 시드합니다 (중복 시드 방지).
- apply_date_tags(): photos.taken_at 의 MM-DD 가 켜진 규칙과 맞으면 photo_tags(source='date_auto') 로 붙입니다.
  이미 같은 태그가 source='user' 등으로 있으면 그대로 두고, 다시 실행해도 중복으로 붙이지 않습니다(멱등).
  촬영일이 없는 사진은 건너뜁니다.
- 규칙 추가·삭제·토글 · 잘못된 날짜(02-30, 13-01) 400 · 비관리자 403 / 비로그인 401.
- 새 사진 인덱싱(index_file) · 촬영일 수정 시 자동 태그 부여/정리.
- dashboard.html: 설정 → 🛠 사진 관리 안의 📅 기념일 자동 태그 카드 · JS 배선 · esprima 구문 확인.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_date_tags.py' -v
"""

import hashlib
import os
import re
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import assert_login_required, login_viewer, logout  # noqa: E402
import photo_date_tags as pdt  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."

DEFAULT_11 = {
    "01-01": "신정", "03-01": "삼일절", "05-05": "어린이날", "05-08": "어버이날", "06-06": "현충일",
    "08-15": "광복절", "10-03": "개천절", "10-09": "한글날", "12-24": "크리스마스이브",
    "12-25": "크리스마스", "12-31": "연말",
}


class DateTagsCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self._n = 0

    def add_photo(self, taken_at, *, tags=(), flags=False):
        self._n += 1
        sha = hashlib.sha256(f"date-tag-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (pid, f"2024/05/IMG_{self._n}.JPG", f"IMG_{self._n}.JPG"))
        for tag, source in tags:
            self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
        if flags:
            self.conn.execute("INSERT INTO photo_flags (sha256, sensitive, hidden, liked, note, updated_at) "
                              "VALUES (?, 1, 1, 1, '메모', ?)", (sha, pix.now_iso()))
        self.conn.commit()
        return {"id": pid, "sha256": sha}

    def tags(self, sha):
        return {(r["tag"], r["source"]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}

    def history_count(self, photo_id, event_type=None):
        if event_type:
            return self.conn.execute("SELECT COUNT(*) FROM photo_history WHERE photo_id = ? AND event_type = ?",
                                     (photo_id, event_type)).fetchone()[0]
        return self.conn.execute("SELECT COUNT(*) FROM photo_history WHERE photo_id = ?", (photo_id,)).fetchone()[0]

    # ---- 1. 기본 11개 시드 ----

    def test_default_eleven_rules_seeded_once(self):
        data = pdt.list_date_tag_rules(self.conn)
        self.assertEqual(data["rule_count"], 11)
        self.assertEqual({r["date"]: r["tag"] for r in data["rules"]}, DEFAULT_11)
        self.assertTrue(all(r["enabled"] == 1 for r in data["rules"]))
        self.assertEqual(pdt.ensure_date_tag_rules(self.conn), 0)   # 다시 불러도 중복 시드 없음
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM date_tag_rules").fetchone()[0], 11)

    def test_personal_dates_are_not_hardcoded(self):
        rules = {r["date"]: r["tag"] for r in pdt.list_date_tag_rules(self.conn)["rules"]}
        # 가족 생일 같은 개인 날짜(04-09 · 12-14 · 09-07 · 07-07)는 기본값에 없어야 합니다
        for personal in ("04-09", "12-14", "09-07", "07-07"):
            self.assertNotIn(personal, rules)

    def test_connect_seeds_and_deleted_all_does_not_reseed(self):
        conn = self.conn
        conn.execute("DELETE FROM date_tag_rules")
        conn.commit()
        self.assertEqual(pdt.ensure_date_tag_rules(conn), 0)   # 한 번이라도 쓴 표는 다시 시드하지 않음
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM date_tag_rules").fetchone()[0], 0)

    # ---- 2. taken_at 파싱 · 매칭 ----

    def test_date_md_parser(self):
        self.assertEqual(pdt.date_md_from_taken_at("2024-05-05T12:30:00"), (5, 5))
        self.assertEqual(pdt.date_md_from_taken_at("2024-12-24T23:59:59+09:00"), (12, 24))
        self.assertEqual(pdt.date_md_from_taken_at("2024-01-01"), (1, 1))
        self.assertEqual(pdt.date_md_from_taken_at("2024-02-29T00:00:00"), (2, 29))
        for bad in (None, "", "   ", "not-a-date", "2024-13-01", "2024-02-30", "2024-05"):
            self.assertIsNone(pdt.date_md_from_taken_at(bad), bad)

    def test_apply_matches_month_day_and_skips_missing_dates(self):
        new_year = self.add_photo("2022-01-01T08:00:00")
        children = self.add_photo("2023-05-05T10:00:00")
        children_day_only = self.add_photo("2021-05-05")
        eve = self.add_photo("2020-12-24T23:00:00+09:00")
        xmas = self.add_photo("2019-12-25T09:00:00")
        year_end = self.add_photo("2018-12-31T23:59:59")
        no_date = self.add_photo(None)
        other_day = self.add_photo("2020-05-06T10:00:00")

        res = pdt.apply_date_tags(self.conn)
        self.assertEqual(res["rules_checked"], 11)
        self.assertEqual(res["tagged"], 6)
        self.assertEqual(res["photos_tagged"], 6)
        self.assertEqual(res["matched_photos"], 6)
        self.assertEqual(res["already_tagged"], 0)
        self.assertEqual(res["conflicts"], 0)
        self.assertEqual(res["by_tag"], {"신정": 1, "어린이날": 2, "크리스마스이브": 1, "크리스마스": 1, "연말": 1})

        self.assertEqual(self.tags(new_year["sha256"]), {("신정", "date_auto")})
        self.assertEqual(self.tags(children["sha256"]), {("어린이날", "date_auto")})
        self.assertEqual(self.tags(children_day_only["sha256"]), {("어린이날", "date_auto")})
        self.assertEqual(self.tags(eve["sha256"]), {("크리스마스이브", "date_auto")})
        self.assertEqual(self.tags(xmas["sha256"]), {("크리스마스", "date_auto")})
        self.assertEqual(self.tags(year_end["sha256"]), {("연말", "date_auto")})
        self.assertEqual(self.tags(no_date["sha256"]), set())
        self.assertEqual(self.tags(other_day["sha256"]), set())
        self.assertEqual(self.history_count(children["id"], "auto_tagged"), 1)
        self.assertEqual(self.history_count(no_date["id"]), 0)

        # 규칙별 집계
        by_rule = {r["date"]: r for r in res["by_rule"]}
        self.assertEqual((by_rule["05-05"]["tagged"], by_rule["05-05"]["matched_photos"]), (2, 2))
        self.assertEqual(by_rule["07-07"], None) if "07-07" in by_rule else None
        self.assertEqual(by_rule["01-01"]["tagged"], 1)

    # ---- 3. user 태그 충돌 · 멱등성 ----

    def test_user_and_ai_tag_conflict_kept_and_rerun_idempotent(self):
        user_tagged = self.add_photo("2024-05-05T10:00:00", tags=[("어린이날", "user")])
        ai_tagged = self.add_photo("2024-12-25T10:00:00", tags=[("크리스마스", "ai")])
        fresh = self.add_photo("2024-05-05T11:00:00")

        res = pdt.apply_date_tags(self.conn)
        self.assertEqual(res["tagged"], 1)          # fresh 한 장만 새로 붙음
        self.assertEqual(res["conflicts"], 2)       # user · ai 기존 태그는 유지
        self.assertEqual(self.tags(user_tagged["sha256"]), {("어린이날", "user")})
        self.assertEqual(self.tags(ai_tagged["sha256"]), {("크리스마스", "ai")})
        self.assertEqual(self.tags(fresh["sha256"]), {("어린이날", "date_auto")})
        rows = self.conn.execute("SELECT COUNT(*) FROM photo_tags WHERE sha256 = ?",
                                 (user_tagged["sha256"],)).fetchone()[0]
        self.assertEqual(rows, 1)                    # 같은 태그가 중복으로 들어가지 않음

        again = pdt.apply_date_tags(self.conn)
        self.assertEqual(again["tagged"], 0)
        self.assertEqual(again["photos_tagged"], 0)
        self.assertEqual(again["already_tagged"], 1)     # date_auto 로 이미 붙은 1장
        self.assertEqual(again["conflicts"], 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_tags").fetchone()[0], 3)

    def test_dry_run_does_not_change_db(self):
        p = self.add_photo("2024-05-05T10:00:00")
        dry = pdt.apply_date_tags(self.conn, dry_run=True)
        self.assertEqual((dry["tagged"], dry["photos_tagged"]), (1, 1))
        self.assertEqual(self.tags(p["sha256"]), set())
        self.assertEqual(self.history_count(p["id"]), 0)
        real = pdt.apply_date_tags(self.conn)
        self.assertEqual(real["tagged"], 1)
        self.assertEqual(self.tags(p["sha256"]), {("어린이날", "date_auto")})

    # ---- 규칙 추가 · 토글 · 삭제 ----

    def test_add_rule_validation_duplicate_and_apply(self):
        with self.assertRaises(ValueError):
            pdt.add_date_tag_rule(self.conn, 2, 30, "이상한날")
        with self.assertRaises(ValueError):
            pdt.add_date_tag_rule(self.conn, 13, 1, "이상한날")
        with self.assertRaises(ValueError):
            pdt.add_date_tag_rule(self.conn, 5, 5, "어린이날")   # 중복 규칙
        with self.assertRaises(ValueError):
            pdt.add_date_tag_rule(self.conn, 7, 7, "   ")
        with self.assertRaises(ValueError):
            pdt.add_date_tag_rule(self.conn, "x", 7, "생일")

        rule = pdt.add_date_tag_rule(self.conn, "7", "7", "#생일")
        self.assertEqual((rule["date"], rule["tag"], rule["enabled"]), ("07-07", "생일", 1))
        self.assertEqual(pdt.list_date_tag_rules(self.conn)["rule_count"], 12)

        p = self.add_photo("2024-07-07T10:00:00")
        res = pdt.apply_date_tags(self.conn, rule_ids=[rule["id"]])
        self.assertEqual((res["rules_checked"], res["tagged"]), (1, 1))
        self.assertEqual(self.tags(p["sha256"]), {("생일", "date_auto")})

    def test_disable_and_delete_remove_only_date_auto_tags(self):
        rule = pdt.add_date_tag_rule(self.conn, 7, 7, "생일")
        auto = self.add_photo("2024-07-07T10:00:00")
        user = self.add_photo("2024-07-07T11:00:00", tags=[("생일", "user")], flags=True)
        pdt.apply_date_tags(self.conn)

        off = pdt.set_date_tag_rule_enabled(self.conn, rule["id"], False)
        self.assertEqual(off["removed_tags"], 1)
        self.assertEqual(self.tags(auto["sha256"]), set())
        self.assertEqual(self.tags(user["sha256"]), {("생일", "user")})   # 직접 붙인 태그는 유지

        on = pdt.set_date_tag_rule_enabled(self.conn, rule["id"], True)
        self.assertEqual(on["apply"]["tagged"], 1)
        self.assertEqual(self.tags(auto["sha256"]), {("생일", "date_auto")})

        deleted = pdt.delete_date_tag_rule(self.conn, rule["id"])
        self.assertEqual((deleted["date"], deleted["tag"], deleted["removed_tags"]), ("07-07", "생일", 1))
        self.assertEqual(self.tags(auto["sha256"]), set())
        self.assertEqual(self.tags(user["sha256"]), {("생일", "user")})
        self.assertIsNone(pdt.delete_date_tag_rule(self.conn, 99999))
        # 다른 플래그(민감·숨김·좋아요·메모)는 그대로
        row = self.conn.execute("SELECT sensitive, hidden, liked, note FROM photo_flags WHERE sha256 = ?",
                                (user["sha256"],)).fetchone()
        self.assertEqual((row["sensitive"], row["hidden"], row["liked"], row["note"]), (1, 1, 1, "메모"))

    def test_list_counts_per_rule(self):
        pdt.add_date_tag_rule(self.conn, 7, 7, "생일")
        self.add_photo("2024-07-07T10:00:00")
        self.add_photo("2023-07-07T10:00:00")
        self.add_photo("2024-05-05T10:00:00")
        pdt.apply_date_tags(self.conn)
        data = pdt.list_date_tag_rules(self.conn)
        by_date = {r["date"]: r for r in data["rules"]}
        self.assertEqual((by_date["07-07"]["matched_photos"], by_date["07-07"]["tagged_photos"]), (2, 2))
        self.assertEqual((by_date["05-05"]["matched_photos"], by_date["05-05"]["tagged_photos"]), (1, 1))
        self.assertEqual((by_date["12-25"]["matched_photos"], by_date["12-25"]["tagged_photos"]), (0, 0))
        self.assertEqual(data["auto_tagged_photos"], 3)
        self.assertEqual(data["auto_tagged_tags"], 3)

    # ---- 4. 촬영일 변경 · 기존 태그·표시 보존 ----

    def test_sync_photo_date_tags_on_date_change(self):
        p = self.add_photo("2024-05-05T10:00:00", tags=[("바다", "user")])
        res = pdt.sync_photo_date_tags(self.conn, p["id"])
        self.assertEqual(res["added"], ["어린이날"])
        self.assertEqual(self.tags(p["sha256"]), {("바다", "user"), ("어린이날", "date_auto")})

        self.conn.execute("UPDATE photos SET taken_at = ? WHERE id = ?", ("2024-05-06T10:00:00", p["id"]))
        res2 = pdt.sync_photo_date_tags(self.conn, p["id"])
        self.assertEqual((res2["added"], res2["removed"]), ([], ["어린이날"]))
        self.assertEqual(self.tags(p["sha256"]), {("바다", "user")})

        self.conn.execute("UPDATE photos SET taken_at = ? WHERE id = ?", ("2024-12-25T10:00:00", p["id"]))
        res3 = pdt.sync_photo_date_tags(self.conn, p["id"])
        self.assertEqual(res3["added"], ["크리스마스"])
        self.assertEqual(self.tags(p["sha256"]), {("바다", "user"), ("크리스마스", "date_auto")})

        self.conn.execute("UPDATE photos SET taken_at = NULL WHERE id = ?", (p["id"],))
        res4 = pdt.sync_photo_date_tags(self.conn, p["id"])
        self.assertEqual(res4["removed"], ["크리스마스"])
        self.assertEqual(self.tags(p["sha256"]), {("바다", "user")})

    def test_other_tags_and_flags_untouched(self):
        p = self.add_photo("2024-05-05T10:00:00", tags=[("라벨링금지", "user"), ("가족", "ai")], flags=True)
        before_history = self.history_count(p["id"])
        pdt.apply_date_tags(self.conn)
        tags = self.tags(p["sha256"])
        self.assertIn(("라벨링금지", "user"), tags)
        self.assertIn(("가족", "ai"), tags)
        self.assertIn(("어린이날", "date_auto"), tags)
        row = self.conn.execute("SELECT sensitive, hidden, liked, note FROM photo_flags WHERE sha256 = ?",
                                (p["sha256"],)).fetchone()
        self.assertEqual((row["sensitive"], row["hidden"], row["liked"], row["note"]), (1, 1, 1, "메모"))
        self.assertEqual(self.history_count(p["id"]), before_history + 1)

    def test_index_file_new_photo_gets_auto_tag(self):
        from PIL import Image
        media_root = self.root / "media"
        media_root.mkdir()
        img_path = media_root / "240505_children.jpg"     # 파일 이름 YYMMDD → taken_at 2024-05-05
        Image.new("RGB", (16, 16), (40, 120, 200)).save(img_path, "JPEG")
        media = {"name": "SSD", "path": str(media_root)}
        stats = defaultdict(int)
        pid = pix.index_file(self.conn, {"fill_exif_dates": False}, media, media_root, 1, img_path,
                             prev=None, stats=stats)
        self.assertIsNotNone(pid)
        sha = self.conn.execute("SELECT sha256, taken_at FROM photos WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(sha["taken_at"], "2024-05-05")
        self.assertEqual(self.tags(sha["sha256"]), {("어린이날", "date_auto")})
        self.assertEqual(stats.get("date_tagged"), 1)

    def test_index_file_does_not_duplicate_existing_user_tag(self):
        from PIL import Image
        media_root = self.root / "media2"
        media_root.mkdir()
        img_path = media_root / "241225_xmas.jpg"
        Image.new("RGB", (16, 16), (200, 40, 60)).save(img_path, "JPEG")
        # 먼저 같은 파일을 인덱싱해 sha 를 얻고, 그 사진에 사람 태그를 미리 붙인 뒤 다시 인덱싱
        media = {"name": "SSD", "path": str(media_root)}
        pid = pix.index_file(self.conn, {"fill_exif_dates": False}, media, media_root, 1, img_path,
                             prev=None, stats=defaultdict(int))
        sha = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()["sha256"]
        self.assertEqual(self.tags(sha), {("크리스마스", "date_auto")})
        self.conn.execute("DELETE FROM photo_tags WHERE sha256 = ?", (sha,))
        self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, '크리스마스', 'user')", (sha,))
        self.conn.commit()
        # 같은 내용의 다른 파일 이름을 새 경로로 인덱싱해도 기존 user 태그는 유지
        copy_path = media_root / "copy_241225.jpg"
        img_path.rename(copy_path)
        pid2 = pix.index_file(self.conn, {"fill_exif_dates": False}, media, media_root, 1, copy_path,
                              prev=None, stats=defaultdict(int))
        self.assertEqual(pid2, pid)
        self.assertEqual(self.tags(sha), {("크리스마스", "user")})


class DateTagsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.client = dashboard_app.app.test_client()
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        self._n = 0

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def add_photo(self, taken_at, *, tags=(), flags=False):
        self._n += 1
        sha = hashlib.sha256(f"date-tag-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)", (sha, taken_at, pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                         "VALUES (?, 1, ?, ?, 0)", (pid, f"2024/05/IMG_{self._n}.JPG", f"IMG_{self._n}.JPG"))
            for tag, source in tags:
                conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
            if flags:
                conn.execute("INSERT INTO photo_flags (sha256, sensitive, hidden, updated_at) VALUES (?, 1, 1, ?)",
                             (sha, pix.now_iso()))
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def query(self, sql, params=()):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def tags(self, sha):
        return {(r["tag"], r["source"]) for r in self.query(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}

    # ---- 권한 ----

    def test_requires_login_401(self):
        p = self.add_photo("2024-05-05T10:00:00")
        checks = [
            ("get", "/api/photos/date-tags", {}),
            ("post", "/api/photos/date-tags", {"json": {"month": 7, "day": 7, "tag": "생일"}}),
            ("patch", "/api/photos/date-tags/1", {"json": {"enabled": False}}),
            ("delete", "/api/photos/date-tags/1", {}),
            ("post", "/api/photos/date-tags/apply", {"json": {}}),
        ]
        for method, path, kw in checks:
            resp = self.call(method, path, **kw)
            assert_login_required(self, resp)
        self.assertEqual(self.tags(p["sha256"]), set())

    def test_non_admin_gets_403_admin_required(self):
        p = self.add_photo("2024-05-05T10:00:00", flags=True)
        login_viewer(self.client)
        self.make_admin(False)
        checks = [
            ("get", "/api/photos/date-tags", {}),
            ("post", "/api/photos/date-tags", {"json": {"month": 7, "day": 7, "tag": "생일"}}),
            ("patch", "/api/photos/date-tags/1", {"json": {"enabled": False}}),
            ("delete", "/api/photos/date-tags/1", {}),
            ("post", "/api/photos/date-tags/apply", {"json": {}}),
        ]
        for method, path, kw in checks:
            resp = self.call(method, path, **kw)
            self.assertEqual(resp.status_code, 403, f"{method} {path}: {resp.status_code}")
            self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"}, path)
        # 비관리자 호출은 아무것도 바꾸지 않습니다
        self.assertEqual(self.tags(p["sha256"]), set())
        self.assertEqual(len(self.query("SELECT * FROM date_tag_rules")), 11)
        logout(self.client)

    # ---- 관리자 ----

    def test_admin_get_default_rules(self):
        self.add_photo("2024-05-05T10:00:00")
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("get", "/api/photos/date-tags")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["rule_count"], 11)
        self.assertEqual({r["date"]: r["tag"] for r in data["rules"]}, DEFAULT_11)
        self.assertEqual(data["auto_tagged_photos"], 0)
        self.assertEqual(data["auto_tagged_tags"], 0)

    def test_admin_add_invalid_duplicate_and_apply(self):
        p = self.add_photo("2024-07-07T10:00:00")
        login_viewer(self.client)
        self.make_admin(True)
        for body in ({"month": 2, "day": 30, "tag": "이상한날"},
                     {"month": 13, "day": 1, "tag": "이상한날"},
                     {"month": 5, "day": 5, "tag": "어린이날"},      # 중복
                     {"month": 7, "day": 7, "tag": "  "},
                     {"month": 7, "day": 7}):
            resp = self.call("post", "/api/photos/date-tags", json=body)
            self.assertEqual(resp.status_code, 400, f"{body}: {resp.status_code} {resp.get_data(as_text=True)[:200]}")
            self.assertIn("error", resp.get_json())
        self.assertEqual(len(self.query("SELECT * FROM date_tag_rules")), 11)

        resp = self.call("post", "/api/photos/date-tags", json={"month": 7, "day": 7, "tag": "생일"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["rule"]["date"], data["rule"]["tag"]), ("07-07", "생일"))
        self.assertEqual(data["rule_count"], 12)
        rule_id = data["rule"]["id"]

        # 추가만으로는 기존 사진에 붙지 않음 → apply 로 일괄 적용
        self.assertEqual(self.tags(p["sha256"]), set())
        resp = self.call("post", "/api/photos/date-tags/apply", json={"dry_run": True})
        self.assertEqual(resp.status_code, 200)
        dry = resp.get_json()
        self.assertEqual((dry["tagged"], dry["photos_tagged"]), (1, 1))
        self.assertEqual(self.tags(p["sha256"]), set())

        resp = self.call("post", "/api/photos/date-tags/apply", json={})
        self.assertEqual(resp.status_code, 200)
        res = resp.get_json()
        self.assertEqual((res["tagged"], res["photos_tagged"], res["already_tagged"]), (1, 1, 0))
        self.assertEqual(res["by_tag"], {"생일": 1})
        self.assertEqual(self.tags(p["sha256"]), {("생일", "date_auto")})

        # 다시 적용해도 멱등
        again = self.call("post", "/api/photos/date-tags/apply", json={}).get_json()
        self.assertEqual((again["tagged"], again["already_tagged"]), (0, 1))

        # 끄기(PATCH) → 자동 태그 제거, 다시 켜기 → 재부착, 삭제(DELETE) → 규칙과 자동 태그 제거
        resp = self.call("patch", f"/api/photos/date-tags/{rule_id}", json={"enabled": False})
        self.assertEqual(resp.status_code, 200)
        off = resp.get_json()
        self.assertEqual((off["enabled"], off["removed_tags"]), (0, 1))
        self.assertEqual(self.tags(p["sha256"]), set())

        resp = self.call("patch", f"/api/photos/date-tags/{rule_id}", json={"enabled": True})
        self.assertEqual(resp.status_code, 200)
        on = resp.get_json()
        self.assertEqual(on["apply"]["tagged"], 1)
        self.assertEqual(self.tags(p["sha256"]), {("생일", "date_auto")})

        resp = self.call("patch", f"/api/photos/date-tags/{rule_id}", json={"enabled": "yes"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("patch", "/api/photos/date-tags/99999", json={"enabled": False})
        self.assertEqual(resp.status_code, 404)

        resp = self.call("delete", f"/api/photos/date-tags/{rule_id}")
        self.assertEqual(resp.status_code, 200)
        deleted = resp.get_json()
        self.assertEqual((deleted["date"], deleted["tag"], deleted["removed_tags"]), ("07-07", "생일", 1))
        self.assertEqual(deleted["rule_count"], 11)
        self.assertEqual(self.tags(p["sha256"]), set())
        self.assertEqual(self.call("delete", "/api/photos/date-tags/99999").status_code, 404)

    def test_admin_apply_keeps_user_tag_and_flags(self):
        p = self.add_photo("2024-05-05T10:00:00", tags=[("어린이날", "user"), ("라벨링금지", "user")], flags=True)
        q = self.add_photo("2024-12-24T10:00:00")
        login_viewer(self.client)
        self.make_admin(True)
        res = self.call("post", "/api/photos/date-tags/apply", json={}).get_json()
        self.assertEqual((res["tagged"], res["conflicts"]), (1, 1))
        self.assertEqual(self.tags(p["sha256"]), {("어린이날", "user"), ("라벨링금지", "user")})
        self.assertEqual(self.tags(q["sha256"]), {("크리스마스이브", "date_auto")})
        row = self.query("SELECT sensitive, hidden FROM photo_flags WHERE sha256 = ?", (p["sha256"],))[0]
        self.assertEqual((row["sensitive"], row["hidden"]), (1, 1))

    def test_admin_taken_at_change_updates_date_tags(self):
        p = self.add_photo(None)
        login_viewer(self.client)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/taken-at", json={"taken_at": "2024-05-05"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        self.assertEqual(self.tags(p["sha256"]), {("어린이날", "date_auto")})
        resp = self.call("post", f"/api/photos/{p['id']}/taken-at", json={"taken_at": "2024-05-06"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags(p["sha256"]), set())


class DateTagsTemplateTest(unittest.TestCase):
    def _render_body(self, is_admin):
        with dashboard_app.app.test_request_context("/dashboard"):
            from flask import render_template, session
            session["authenticated"] = True
            session["username"] = "boss" if is_admin else "viewer"
            session["display_name"] = "관리자" if is_admin else "일반 사용자"
            session["role"] = "admin" if is_admin else "user"
            session["admin_authenticated"] = bool(is_admin)
            html = render_template(
                "dashboard.html", server_git={},
                current_user={"username": session["username"], "display_name": session["display_name"],
                              "role": session["role"]},
                is_admin_user=is_admin)
        script_at = html.index("<script>\n")
        style_end = html[:script_at].index("</style>")
        return html[style_end:script_at]

    def test_card_inside_photo_manage_group_and_admin_block(self):
        self.assertIn("📅 기념일 자동 태그", TEMPLATE)
        box_idx = TEMPLATE.index('id="photoDateTagsBox"')
        group_idx = TEMPLATE.index('id="settingsPhotoManageGroup"')
        group_end = TEMPLATE.index("</section>", group_idx)
        self.assertLess(group_idx, box_idx)
        self.assertLess(box_idx, group_end, "기념일 카드가 🛠 사진 관리 그룹 안에 없습니다")
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, box_idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(box_idx, close_if, "기념일 카드가 관리자 전용 블록 밖에 있습니다")
        card_idx = TEMPLATE.index('id="settingsCardPhotoDateTags"')
        card_end = TEMPLATE.index("</article>", card_idx)
        card_html = TEMPLATE[card_idx:card_end]
        for needle in ('id="photoDateTagMonth"', 'id="photoDateTagDay"', 'id="photoDateTagName"',
                       "addDateTagRule()", "applyDateTagRules()", "loadDateTagRules()",
                       'id="photoDateTagsStatus"', 'id="photoDateTagRulesList"', "기존 사진에 적용"):
            self.assertIn(needle, card_html, needle)

    def test_non_admin_html_has_no_date_tags_ui(self):
        admin_body = self._render_body(True)
        self.assertIn('id="photoDateTagsBox"', admin_body)
        self.assertIn("📅 기념일 자동 태그", admin_body)
        non_admin_body = self._render_body(False)
        for needle in ('id="photoDateTagsBox"', "기념일 자동 태그", "photoDateTagRulesList",
                       "photo-date-tags"):
            self.assertNotIn(needle, non_admin_body, needle)

    def test_js_functions_and_endpoints_are_wired(self):
        for name in ("ensureDateTagSelects", "renderDateTagRules", "loadDateTagRules", "addDateTagRule",
                     "applyDateTagRules", "toggleDateTagRule", "deleteDateTagRule"):
            self.assertIn(f"function {name}(", TEMPLATE, name)
        for needle in ("fetch('/api/photos/date-tags', { cache: 'no-store' })",
                       "fetch('/api/photos/date-tags'", "fetch('/api/photos/date-tags/apply'",
                       "`/api/photos/date-tags/${Number(ruleId)}`", "loadDateTagRules();"):
            self.assertIn(needle, TEMPLATE, needle)

    def test_css_uses_theme_tokens(self):
        css_start = TEMPLATE.index("/* 📅 양력 기념일 자동 태그")
        css = TEMPLATE[css_start:TEMPLATE.index("/* 🗑 사라진 파일", css_start)]
        self.assertIn("var(--accent", css)
        self.assertIn("var(--text", css)
        self.assertIn("var(--surface)", css)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
