#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 폴더 키워드 비공개 자동 태그·숨김 규칙 회귀 테스트

- hidden_folder_rules 테이블과 apply_hidden_folder_rules(): photo_files.rel_path 의 **폴더 부분**(파일 이름 제외)에
  키워드가 대소문자 구분 없이 들어 있으면 그 키워드(또는 지정한 태그)를 photo_tags(source='user')에 넣고
  photo_flags.hidden = 1 로 표시합니다. 민감 표시(sensitive)와는 별개이고 기존 플래그는 보존됩니다.
- 규칙은 로컬 DB 에만 저장되며(테스트는 오직 합성 단어만 사용: 테스트폴더A · 샘플그룹 · 비공개행사),
  CLI(hide-rules list/add/apply/remove), 관리자 전용 API, scan 자동 적용 훅, dashboard.html 배선을 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
from _login_helper import login_viewer  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _jpeg(path: Path, color=(120, 80, 200)):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path, "JPEG")


class HiddenFolderRulesCoreTest(unittest.TestCase):
    """DB 헬퍼·CLI 단위 테스트 (합성 이름만 사용)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self._n = 0

    def add_photo(self, rel_path, *, missing=0, tags=None):
        self._n += 1
        sha = hashlib.sha256(f"hidden-folder-rule-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
            (sha, "2026-12-18T09:00:00", pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
            (pid, rel_path, rel_path.rsplit("/", 1)[-1], missing))
        for tag, source in (tags or []):
            self.conn.execute("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)", (sha, tag, source))
        self.conn.commit()
        return {"id": pid, "sha256": sha}

    def hidden_tags(self, sha):
        row = self.conn.execute("SELECT hidden, sensitive FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        tags = {(r["tag"], r["source"]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        return (None if row is None else (int(row["hidden"] or 0), int(row["sensitive"] or 0))), tags

    def flag_row(self, sha):
        row = self.conn.execute(
            "SELECT hidden, sensitive, low_priority FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        return None if row is None else (int(row["hidden"] or 0), int(row["sensitive"] or 0),
                                        int(row["low_priority"] or 0))

    def apply_logs(self):
        return self.conn.execute("SELECT * FROM photo_auto_log WHERE action = 'auto_hide_folder_rule'").fetchall()

    # ---- 1. 폴더 부분만 일치 (파일 이름은 제외) ----

    def test_matches_folder_portion_only_not_filename(self):
        in_folder = self.add_photo("2024/테스트폴더A/IMG_0001.JPG")
        nested = self.add_photo("2025/테스트폴더A/하위/IMG_0002.JPG")
        filename_only = self.add_photo("2025/다른폴더/테스트폴더A_IMG_0003.JPG")
        root_file = self.add_photo("테스트폴더A.JPG")
        pix.add_hidden_folder_rule(self.conn, "테스트폴더A")
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(res["rules_checked"], 1)
        self.assertEqual(res["matched_photos"], 2)
        self.assertEqual(res["tagged"], 2)
        self.assertEqual(res["hidden"], 2)
        self.assertEqual(res["already_done"], 0)
        self.assertEqual(self.hidden_tags(in_folder["sha256"]), ((1, 0), {("테스트폴더A", "user")}))
        self.assertEqual(self.hidden_tags(nested["sha256"]), ((1, 0), {("테스트폴더A", "user")}))
        # 파일 이름에만 키워드가 있거나 최상위 파일이면 일치하지 않습니다
        self.assertEqual(self.hidden_tags(filename_only["sha256"]), (None, set()))
        self.assertEqual(self.hidden_tags(root_file["sha256"]), (None, set()))
        logs = self.apply_logs()
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(l["detail"] == "폴더 규칙: 테스트폴더A" for l in logs))

    def test_case_insensitive_folder_match(self):
        p_upper = self.add_photo("SampleGroup/IMG_1.JPG")
        p_lower = self.add_photo("2024/samplegroup/IMG_2.JPG")
        p_other = self.add_photo("Other/IMG_3.JPG")
        pix.add_hidden_folder_rule(self.conn, "SAMPLEGROUP")
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(res["matched_photos"], 2)
        self.assertEqual(self.hidden_tags(p_upper["sha256"])[0], (1, 0))
        self.assertEqual(self.hidden_tags(p_lower["sha256"])[0], (1, 0))
        self.assertEqual(self.hidden_tags(p_other["sha256"])[0], None)

    def test_backslash_and_missing_files(self):
        p_win = self.add_photo(r"2024\샘플그룹\IMG_1.JPG")
        p_missing = self.add_photo("2024/샘플그룹/IMG_2.JPG", missing=1)
        pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(res["matched_photos"], 1)
        self.assertEqual(self.hidden_tags(p_win["sha256"])[0], (1, 0))
        self.assertEqual(self.hidden_tags(p_missing["sha256"])[0], None)

    # ---- 2. 태그·플래그 보존, source='user', 민감과 별개 ----

    def test_custom_tag_and_existing_flags_preserved(self):
        p = self.add_photo("2024/비공개행사/IMG_1.JPG", tags=[("비공개행사", "ai")])
        # 기존 플래그(민감·회전·좋아요·메모·조회수)는 숨김 지정이 건드리지 않습니다
        pix.mark_sensitive(self.conn, [p["sha256"]])
        self.conn.execute("UPDATE photo_flags SET rotation = 90, liked = 1, note = '메모', view_count = 7, click_count = 3 "
                          "WHERE sha256 = ?", (p["sha256"],))
        self.conn.commit()
        pix.add_hidden_folder_rule(self.conn, "비공개행사", tag="테스트태그")
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((res["tagged"], res["hidden"]), (1, 1))
        row = self.conn.execute("SELECT sensitive, hidden, rotation, liked, note, view_count, click_count "
                                "FROM photo_flags WHERE sha256 = ?", (p["sha256"],)).fetchone()
        self.assertEqual(tuple(row), (1, 1, 90, 1, "메모", 7, 3))
        # 기존 AI 태그가 있는 행은 사용자 태그(source='user')로 올라갑니다
        tags = {(r["tag"], r["source"]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (p["sha256"],))}
        self.assertIn(("테스트태그", "user"), tags)

    def test_source_user_upgrade_and_sensitive_remains_zero(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG", tags=[("샘플그룹", "ai")])
        pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((res["tagged"], res["hidden"]), (1, 1))
        flags, tags = self.hidden_tags(p["sha256"])
        self.assertEqual(flags, (1, 0))   # 숨김만 — 민감은 0
        self.assertEqual(tags, {("샘플그룹", "user")})

    # ---- 3. idempotent · dry-run ----

    def test_idempotent_second_apply_counts_already_done_without_new_logs(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        first = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((first["tagged"], first["hidden"], first["already_done"]), (1, 1, 0))
        self.assertEqual(len(self.apply_logs()), 1)
        second = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((second["matched_photos"], second["tagged"], second["hidden"]), (1, 0, 0))
        self.assertEqual(second["already_done"], 1)
        self.assertEqual(len(self.apply_logs()), 1)   # 이미 처리한 사진은 다시 기록하지 않음
        self.assertEqual(self.hidden_tags(p["sha256"]), ((1, 0), {("샘플그룹", "user")}))

    def test_dry_run_does_not_change_db_or_log(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        res = pix.apply_hidden_folder_rules(self.conn, dry_run=True)
        self.assertEqual((res["matched_photos"], res["tagged"], res["hidden"], res["already_done"]), (1, 1, 1, 0))
        self.assertTrue(res["samples"] and res["samples"][0]["would_tag"] and res["samples"][0]["would_hide"])
        self.assertEqual(self.hidden_tags(p["sha256"]), (None, set()))
        self.assertEqual(len(self.apply_logs()), 0)

    def test_keyword_filter_and_duplicate_keyword_update(self):
        a = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        b = self.add_photo("2024/테스트폴더A/IMG_2.JPG")
        status, rid, saved = pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        self.assertEqual(status, "added")
        # 같은 키워드(대소문자 무시)는 새 행을 만들지 않고 기존 행을 씁니다
        status2, rid2, _ = pix.add_hidden_folder_rule(self.conn, "샘플그룹", tag="바뀐태그", update_existing_tag=True)
        self.assertEqual((status2, rid2), ("updated", rid))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM hidden_folder_rules").fetchone()[0], 1)
        pix.add_hidden_folder_rule(self.conn, "테스트폴더A")
        res = pix.apply_hidden_folder_rules(self.conn, keyword="샘플그룹")
        self.assertEqual(res["rules_checked"], 1)
        self.assertEqual(self.hidden_tags(a["sha256"])[0], (1, 0))
        self.assertEqual(self.hidden_tags(b["sha256"])[0], None)
        self.assertIn(("바뀐태그", "user"), self.hidden_tags(a["sha256"])[1])

    def test_list_and_delete_rule_keeps_applied_tags_and_hidden(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        status, rid, _ = pix.add_hidden_folder_rule(self.conn, "샘플그룹")
        rules = pix.list_hidden_folder_rules(self.conn)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["matched_photos"], 1)
        self.assertEqual(rules[0]["effective_tag"], "샘플그룹")
        pix.apply_hidden_folder_rules(self.conn)
        self.conn.execute("DELETE FROM hidden_folder_rules WHERE id = ?", (rid,))
        self.conn.commit()
        self.assertEqual(pix.list_hidden_folder_rules(self.conn), [])
        # 규칙을 지워도 이미 붙은 태그·숨김은 그대로 남습니다
        self.assertEqual(self.hidden_tags(p["sha256"]), ((1, 0), {("샘플그룹", "user")}))
        # 이후 새 사진은 규칙이 없으니 자동 적용되지 않습니다
        q = self.add_photo("2025/샘플그룹/IMG_2.JPG")
        pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(self.hidden_tags(q["sha256"]), (None, set()))

    def test_actions_hide_low_priority_tag_only_apply_and_idempotent(self):
        low = self.add_photo("2026/12/folder_alpha/IMG_1.JPG")
        hidden = self.add_photo("2026/12/demo_trip/IMG_2.JPG")
        tagged = self.add_photo("2026/12/sample_event/IMG_3.JPG")
        pix.add_hidden_folder_rule(self.conn, "folder_alpha", action="low_priority")
        pix.add_hidden_folder_rule(self.conn, "demo_trip", action="hide")
        pix.add_hidden_folder_rule(self.conn, "sample_event", action="tag_only")
        rules = {r["keyword"]: r["action"] for r in pix.list_hidden_folder_rules(self.conn)}
        self.assertEqual(rules, {"folder_alpha": "low_priority", "demo_trip": "hide",
                                 "sample_event": "tag_only"})
        res = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((res["rules_checked"], res["matched_photos"], res["tagged"], res["hidden"],
                          res["deprioritized"], res["already_done"]), (3, 3, 3, 1, 1, 0))
        self.assertEqual(self.flag_row(low["sha256"]), (0, 0, 1))     # 숨김 아님, 우선순위만 낮춤
        self.assertEqual(self.flag_row(hidden["sha256"]), (1, 0, 0))  # 숨김
        self.assertIsNone(self.flag_row(tagged["sha256"]))          # 태그만 — 사진 상태는 그대로
        for p, kw in ((low, "folder_alpha"), (hidden, "demo_trip"), (tagged, "sample_event")):
            tags = {(r["tag"], r["source"]) for r in self.conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (p["sha256"],))}
            self.assertEqual(tags, {(kw, "user")})
        log_actions = {r["action"] for r in self.conn.execute("SELECT action FROM photo_auto_log")}
        self.assertEqual(log_actions, {"auto_low_priority_folder_rule", "auto_hide_folder_rule", "auto_tag_folder_rule"})
        second = pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual((second["tagged"], second["hidden"], second["deprioritized"], second["already_done"]),
                         (0, 0, 0, 3))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_auto_log").fetchone()[0], 3)

    def test_low_priority_dry_run_reports_deprioritized_without_flag(self):
        p = self.add_photo("2026/12/folder_alpha/IMG_1.JPG")
        pix.add_hidden_folder_rule(self.conn, "folder_alpha", action="low_priority")
        res = pix.apply_hidden_folder_rules(self.conn, dry_run=True)
        self.assertEqual((res["matched_photos"], res["tagged"], res["hidden"], res["deprioritized"],
                          res["already_done"]), (1, 1, 0, 1, 0))
        self.assertTrue(res["samples"][0]["would_deprioritize"])
        self.assertFalse(res["samples"][0]["would_hide"])
        self.assertEqual(self.flag_row(p["sha256"]), None)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM photo_auto_log").fetchone()[0], 0)

    def test_update_rule_action_and_revert_previous_action(self):
        p = self.add_photo("2026/12/demo_trip/IMG_1.JPG")
        _, rid, _ = pix.add_hidden_folder_rule(self.conn, "demo_trip", action="hide")
        pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(self.flag_row(p["sha256"]), (1, 0, 0))
        updated = pix.update_hidden_folder_rule(self.conn, rid, action="low_priority")
        self.assertEqual(updated["action"], "low_priority")
        rev = pix.revert_hidden_rule_action(self.conn, rid, "demo_trip", "hide", "low_priority")
        self.assertEqual(rev["unhidden"], 1)
        res = pix.apply_hidden_folder_rules(self.conn, keyword="demo_trip")
        self.assertEqual((res["hidden"], res["deprioritized"], res["tagged"]), (0, 1, 0))
        self.assertEqual(self.flag_row(p["sha256"]), (0, 0, 1))
        updated = pix.update_hidden_folder_rule(self.conn, rid, action="tag_only")
        self.assertEqual(updated["action"], "tag_only")
        rev = pix.revert_hidden_rule_action(self.conn, rid, "demo_trip", "low_priority", "tag_only")
        self.assertEqual(rev["restored_priority"], 1)
        self.assertEqual(self.flag_row(p["sha256"]), (0, 0, 0))
        self.assertIsNone(pix.update_hidden_folder_rule(self.conn, 99999, action="hide"))
        for bad in ("bogus", "", 1):
            with self.assertRaises(ValueError):
                pix.normalize_hidden_action(bad)

    def test_revert_hidden_respects_other_hide_rule_matching_same_photo(self):
        p = self.add_photo("2026/12/demo_trip/sample_event/IMG_1.JPG")
        _, rid, _ = pix.add_hidden_folder_rule(self.conn, "demo_trip", action="hide")
        pix.add_hidden_folder_rule(self.conn, "sample_event", action="hide")
        pix.apply_hidden_folder_rules(self.conn)
        self.assertEqual(self.flag_row(p["sha256"])[0], 1)
        rev = pix.revert_hidden_rule_action(self.conn, rid, "demo_trip", "hide", "low_priority")
        self.assertEqual(rev["unhidden"], 0)
        self.assertEqual(self.flag_row(p["sha256"])[0], 1)

    def test_migration_adds_action_and_low_priority_columns_to_old_schema(self):
        path = self.root / "old_rules.db"
        old_schema = re.sub(r"^.*low_priority INTEGER DEFAULT 0.*\n", "", pix.SCHEMA, flags=re.M)
        old_schema = re.sub(r"^.*action TEXT NOT NULL DEFAULT 'hide'.*\n", "", old_schema, flags=re.M)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(old_schema)
            conn.execute("INSERT INTO hidden_folder_rules (keyword, tag, enabled, created_at) "
                         "VALUES ('folder_alpha', NULL, 1, ?)", (pix.now_iso(),))
            conn.commit()
            self.assertNotIn("action", {r[1] for r in conn.execute("PRAGMA table_info(hidden_folder_rules)")})
            self.assertNotIn("low_priority", {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")})
            pix.migrate(conn)
            self.assertIn("action", {r[1] for r in conn.execute("PRAGMA table_info(hidden_folder_rules)")})
            self.assertIn("low_priority", {r[1] for r in conn.execute("PRAGMA table_info(photo_flags)")})
            row = conn.execute("SELECT keyword, action FROM hidden_folder_rules WHERE keyword = 'folder_alpha'").fetchone()
            self.assertEqual(tuple(row), ("folder_alpha", "hide"))
        finally:
            conn.close()

    def test_keyword_normalization_rejects_bad_input(self):
        self.assertEqual(pix.parse_hidden_keywords(" 키워드1, 키워드2 , 키워드1 "), ["키워드1", "키워드2"])
        self.assertEqual(pix.parse_hidden_keywords(["샘플그룹, 테스트폴더A", "비공개행사"]),
                         ["샘플그룹", "테스트폴더A", "비공개행사"])
        for bad in ("", "   ", ",,", None, 123):
            with self.assertRaises(ValueError):
                pix.parse_hidden_keywords(bad)
        for bad in ("키워드\n줄바꿈", "키워드\t탭", "키워드\x00"):
            with self.assertRaises(ValueError):
                pix.parse_hidden_keywords(bad)
        with self.assertRaises(ValueError):
            pix.normalize_hidden_keyword("가" * 201)
        with self.assertRaises(ValueError):
            pix.normalize_hidden_tag("태그\x01")

    # ---- 4. CLI hide-rules ----

    def cli(self, *argv):
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path), "media": []},
        }), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(pix, "CONFIG_PATH", cfg_path), \
                mock.patch.object(sys, "argv", ["photo_index.py", "hide-rules", *argv]), \
                contextlib.redirect_stdout(out):
            rc = pix.main()
        return rc, out.getvalue()

    def test_cli_add_list_apply_dry_run_remove(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        rc, out = self.cli("add", "샘플그룹, 테스트폴더A", "--tag", "테스트라벨")
        self.assertEqual(rc, 0, out)
        self.assertIn("규칙 추가", out)
        rc, out = self.cli("list")
        self.assertEqual(rc, 0)
        self.assertIn("샘플그룹", out)
        self.assertIn("일치 1장", out)
        rc, out = self.cli("apply", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("미리보기", out)
        self.assertEqual(self.hidden_tags(p["sha256"]), (None, set()))
        rc, out = self.cli("apply")
        self.assertEqual(rc, 0)
        self.assertIn("적용 완료", out)
        self.assertEqual(self.hidden_tags(p["sha256"]), ((1, 0), {("테스트라벨", "user")}))
        rc, out = self.cli("remove", "샘플그룹")
        self.assertEqual(rc, 0)
        self.assertIn("규칙 삭제", out)
        self.assertEqual(self.hidden_tags(p["sha256"]), ((1, 0), {("테스트라벨", "user")}))
        rc, out = self.cli("list")
        self.assertEqual(rc, 0)
        self.assertIn("'테스트폴더A'", out)
        self.assertNotIn("'샘플그룹'", out)
        rc, out = self.cli("remove", "없는키워드")
        self.assertEqual(rc, 1)
        rc, out = self.cli("add", "")
        self.assertEqual(rc, 1)


class HiddenFolderRulesApiTest(unittest.TestCase):
    """실제 Flask test client 로 관리자 전용 API 와 scan 훅을 확인합니다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        p = mock.patch.object(pix, "AUTO_LOG_PATH", self.root / "photo_auto.log")
        p.start()
        self.addCleanup(p.stop)
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, rel_path, *, missing=0):
        self._n += 1
        sha = hashlib.sha256(f"hidden-folder-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, "2026-12-18T09:00:00", pix.now_iso())).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel_path, rel_path.rsplit("/", 1)[-1], missing))
            conn.commit()
            return {"id": pid, "sha256": sha}
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def get_row(self, sha):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT hidden, sensitive FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            tags = {(r[0], r[1]) for r in conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
            return (tuple(row) if row else None), tags
        finally:
            conn.close()

    def flag_row(self, sha):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT hidden, sensitive, low_priority FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
            return None if row is None else tuple(int(v or 0) for v in row)
        finally:
            conn.close()

    def test_all_endpoints_require_admin(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        # DB 에 규칙이 하나 있어도 비관리자는 목록조차 볼 수 없습니다
        conn = pix.connect(self.db_path)
        pix.add_hidden_folder_rule(conn, "샘플그룹")
        conn.close()
        self.make_admin(False)
        checks = [
            ("get", "/api/photos/hidden-rules", {}),
            ("post", "/api/photos/hidden-rules", {"json": {"keyword": "테스트폴더A"}}),
            ("patch", "/api/photos/hidden-rules/1", {"json": {"action": "low_priority"}}),
            ("delete", "/api/photos/hidden-rules/1", {}),
            ("post", "/api/photos/hidden-rules/apply", {"json": {"dry_run": True}}),
        ]
        for method, path, kw in checks:
            resp = self.call(method, path, **kw)
            self.assertEqual(resp.status_code, 403, f"{method} {path}: {resp.status_code} {resp.get_data(as_text=True)[:200]}")
            data = resp.get_json() or {}
            self.assertEqual(data.get("code"), "admin_required")
            self.assertEqual(data.get("error"), ADMIN_ERROR)
        # 비로그인(로컬 모드도 꺼짐)도 같은 403
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.client.get("/api/photos/hidden-rules", environ_base={"REMOTE_ADDR": "203.0.113.9"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.assertEqual(self.get_row(p["sha256"]), (None, set()))

    def test_post_comma_keywords_apply_now_and_list(self):
        a = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        b = self.add_photo("2024/테스트폴더A/IMG_2.JPG")
        c = self.add_photo("2024/다른폴더/IMG_3.JPG")
        self.make_admin(True)
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "샘플그룹, 테스트폴더A", "apply_now": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["added"], ["샘플그룹", "테스트폴더A"])
        self.assertEqual(data["apply"]["matched_photos"], 2)
        self.assertEqual(data["apply"]["tagged"], 2)
        self.assertEqual(data["apply"]["hidden"], 2)
        self.assertEqual({r["keyword"]: r["matched_photos"] for r in data["rules"]},
                         {"샘플그룹": 1, "테스트폴더A": 1})
        self.assertEqual(self.get_row(a["sha256"])[0], (1, 0))
        self.assertEqual(self.get_row(b["sha256"])[0], (1, 0))
        self.assertEqual(self.get_row(c["sha256"])[0], None)
        # 목록은 읽기 전용 (관리자)
        resp = self.call("get", "/api/photos/hidden-rules")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["rules"]), 2)

    def test_post_keywords_array_tag_and_apply_false(self):
        a = self.add_photo("2024/비공개행사/IMG_1.JPG")
        self.make_admin(True)
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keywords": ["비공개행사"], "tag": "테스트태그"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["added"], ["비공개행사"])
        self.assertNotIn("apply", data)   # apply_now 가 없으면 아직 적용하지 않습니다
        self.assertEqual(self.get_row(a["sha256"]), (None, set()))
        self.assertEqual(data["rules"][0]["effective_tag"], "테스트태그")
        # 다시 apply_now 로 같은 키워드를 보내면 규칙은 수정되고 바로 적용됩니다
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "비공개행사", "tag": "테스트태그", "apply_now": True})
        data = resp.get_json()
        self.assertEqual(data["updated"], ["비공개행사"])
        self.assertEqual(data["apply"]["hidden"], 1)
        self.assertEqual(self.get_row(a["sha256"]), ((1, 0), {("테스트태그", "user")}))

    def test_post_validates_keywords(self):
        self.make_admin(True)
        for body in ({}, {"keyword": ""}, {"keyword": "   "}, {"keyword": ",,"}, {"keyword": "샘플\n그룹"},
                     {"keywords": "not-a-list"}, {"keywords": [123]}, {"keyword": "가" * 201},
                     {"keyword": "샘플그룹", "tag": "태그\x01"}):
            resp = self.call("post", "/api/photos/hidden-rules", json=body)
            self.assertEqual(resp.status_code, 400, f"{body!r} → {resp.status_code} {resp.get_data(as_text=True)[:200]}")
        resp = self.call("post", "/api/photos/hidden-rules", json=["샘플그룹"])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.call("get", "/api/photos/hidden-rules").get_json()["rules"], [])

    def test_apply_dry_run_and_real(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        self.make_admin(True)
        self.call("post", "/api/photos/hidden-rules", json={"keyword": "샘플그룹"})
        resp = self.call("post", "/api/photos/hidden-rules/apply", json={"dry_run": True})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["dry_run"])
        self.assertEqual((data["matched_photos"], data["tagged"], data["hidden"]), (1, 1, 1))
        self.assertEqual(self.get_row(p["sha256"]), (None, set()))
        resp = self.call("post", "/api/photos/hidden-rules/apply", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["dry_run"])
        self.assertEqual((data["tagged"], data["hidden"]), (1, 1))
        self.assertEqual(self.get_row(p["sha256"]), ((1, 0), {("샘플그룹", "user")}))
        # 두 번째 요청은 idempotent
        data = self.call("post", "/api/photos/hidden-rules/apply", json={}).get_json()
        self.assertEqual((data["tagged"], data["hidden"], data["already_done"]), (0, 0, 1))

    def test_delete_rule_endpoint_keeps_applied_flags(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        self.make_admin(True)
        data = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "샘플그룹", "apply_now": True}).get_json()
        rule_id = data["rules"][0]["id"]
        resp = self.call("delete", f"/api/photos/hidden-rules/{rule_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        out = resp.get_json()
        self.assertEqual(out["deleted"], rule_id)
        self.assertEqual(out["keyword"], "샘플그룹")
        self.assertEqual(out["rules"], [])
        self.assertEqual(self.get_row(p["sha256"]), ((1, 0), {("샘플그룹", "user")}))
        resp = self.call("delete", f"/api/photos/hidden-rules/{rule_id}")
        self.assertEqual(resp.status_code, 404)

    def test_hidden_photo_excluded_after_rule_apply(self):
        p = self.add_photo("2024/샘플그룹/IMG_1.JPG")
        visible = self.add_photo("2024/다른폴더/IMG_2.JPG")
        self.make_admin(True)
        self.call("post", "/api/photos/hidden-rules", json={"keyword": "샘플그룹", "apply_now": True})
        self.make_admin(False)
        resp = self.call("get", "/api/photos")
        ids = [it["id"] for it in resp.get_json()["items"]]
        self.assertEqual(ids, [visible["id"]])
        self.assertNotIn(p["id"], ids)

    def test_post_action_low_priority_and_tag_only(self):
        low = self.add_photo("2024/folder_alpha/IMG_1.JPG")
        tagged = self.add_photo("2024/sample_event/IMG_2.JPG")
        self.make_admin(True)
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keywords": ["folder_alpha"], "action": "low_priority", "apply_now": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["rules"][0]["action"], "low_priority")
        self.assertEqual((data["apply"]["tagged"], data["apply"]["hidden"], data["apply"]["deprioritized"]),
                         (1, 0, 1))
        self.assertEqual(self.flag_row(low["sha256"]), (0, 0, 1))
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "sample_event", "action": "tag_only", "apply_now": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["rules"][1]["action"], "tag_only")
        self.assertEqual((data["apply"]["hidden"], data["apply"]["deprioritized"]), (0, 0))
        self.assertIsNone(self.flag_row(tagged["sha256"]))
        self.assertEqual(self.get_row(tagged["sha256"])[1], {("sample_event", "user")})
        for bad in ("bogus", "", 1):
            resp = self.call("post", "/api/photos/hidden-rules", json={"keyword": "folder_alpha", "action": bad})
            self.assertEqual(resp.status_code, 400, f"{bad!r} → {resp.status_code}")

    def test_patch_action_change_reverts_previous_effect_and_applies(self):
        p = self.add_photo("2024/demo_trip/IMG_1.JPG")
        self.make_admin(True)
        data = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "demo_trip", "apply_now": True}).get_json()
        rid = data["rules"][0]["id"]
        self.assertEqual(self.flag_row(p["sha256"]), (1, 0, 0))
        # hide → low_priority: 예전 자동 숨김을 풀고 우선순위 낮춤으로 바꿉니다
        resp = self.call("patch", f"/api/photos/hidden-rules/{rid}", json={"action": "low_priority"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        out = resp.get_json()
        self.assertEqual(out["action"], "low_priority")
        self.assertEqual(out["reverted"]["unhidden"], 1)
        self.assertEqual((out["apply"]["hidden"], out["apply"]["deprioritized"], out["apply"]["tagged"]),
                         (0, 1, 0))
        self.assertEqual(self.flag_row(p["sha256"]), (0, 0, 1))
        # 숨김이 풀려서 기본 사진 목록에 다시 보입니다
        ids = [it["id"] for it in self.call("get", "/api/photos").get_json()["items"]]
        self.assertIn(p["id"], ids)
        # low_priority → tag_only: 우선순위 낮춤만 되돌립니다
        out = self.call("patch", f"/api/photos/hidden-rules/{rid}", json={"action": "tag_only"}).get_json()
        self.assertEqual(out["reverted"]["restored_priority"], 1)
        self.assertEqual(self.flag_row(p["sha256"]), (0, 0, 0))
        self.assertEqual(out["rules"][0]["action"], "tag_only")
        # tag_only → hide: 다시 숨깁니다
        out = self.call("patch", f"/api/photos/hidden-rules/{rid}", json={"action": "hide"}).get_json()
        self.assertEqual(out["apply"]["hidden"], 1)
        self.assertEqual(self.flag_row(p["sha256"]), (1, 0, 0))
        for bad in ({}, {"action": "bogus"}, {"action": 1}, {"enabled": "yes"}):
            resp = self.call("patch", f"/api/photos/hidden-rules/{rid}", json=bad)
            self.assertEqual(resp.status_code, 400, f"{bad!r} → {resp.status_code}")
        resp = self.call("patch", "/api/photos/hidden-rules/99999", json={"action": "hide"})
        self.assertEqual(resp.status_code, 404)

    def test_low_priority_lowers_weight_random_and_days_cover_without_hiding(self):
        low = self.add_photo("2024/folder_alpha/IMG_1.JPG")
        normal = self.add_photo("2024/other/IMG_2.JPG")
        self.make_admin(True)
        resp = self.call("post", "/api/photos/hidden-rules",
                         json={"keyword": "folder_alpha", "action": "low_priority", "apply_now": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(self.flag_row(low["sha256"]), (0, 0, 1))
        # 숨겨지지 않고 기본 목록에 보입니다
        items = self.call("get", "/api/photos").get_json()["items"]
        self.assertEqual({it["id"] for it in items}, {low["id"], normal["id"]})
        # ⭐ 선호순: 일반 사진이 우선순위 낮춤 사진보다 앞, 점수도 더 높습니다
        data = self.call("get", "/api/photos?sort=weight").get_json()
        self.assertEqual([it["id"] for it in data["items"]], [normal["id"], low["id"]])
        self.assertFalse(data["items"][0]["low_priority"])
        self.assertTrue(data["items"][1]["low_priority"])
        self.assertGreater(data["items"][0]["weight"], data["items"][1]["weight"])
        # 🔀 섞어서: 씨앗이 달라도 한 장만 고르면 우선순위 낮춤 사진보다 일반 사진이 먼저 나옵니다
        for seed in (1, 7, 42, 999):
            data = self.call("get", f"/api/photos?sort=random&per_page=1&seed={seed}").get_json()
            self.assertEqual(data["items"][0]["id"], normal["id"], f"seed={seed}")
        # 📅 하루씩 보기 대표 사진: 우선순위 낮춤 사진이 인물 태그·선명도가 높아도 일반 사진을 고릅니다
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE photos SET sharpness = 900 WHERE id = ?", (low["id"],))
            conn.execute("UPDATE photos SET sharpness = 10 WHERE id = ?", (normal["id"],))
            conn.execute("INSERT OR REPLACE INTO photo_tags (sha256, tag, source) VALUES (?, '인물', 'ai')",
                         (low["sha256"],))
            conn.commit()
        finally:
            conn.close()
        days = self.call("get", "/api/photos/days?from=2026-12-18&to=2026-12-18").get_json()
        self.assertEqual(days["days"][0]["cover"], normal["id"])

    # ---- scan 자동 적용 훅 ----

    def test_scan_applies_enabled_rules_and_never_fails_scan(self):
        media = self.root / "media"
        _jpeg(media / "테스트폴더A" / "IMG_0001.JPG")
        _jpeg(media / "다른폴더" / "IMG_0002.JPG", color=(10, 200, 30))
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps({
            "photo_index": {"db": str(self.db_path),
                            "media": [{"name": "TestMedia", "path": str(media), "allow_root_filesystem": True}]},
        }), encoding="utf-8")
        conn = pix.connect(self.db_path)
        self.addCleanup(conn.close)
        pix.add_hidden_folder_rule(conn, "테스트폴더A")
        with mock.patch.object(pix, "CONFIG_PATH", cfg_path):
            cfg = pix.load_config()
        m = cfg["media"][0]
        with contextlib.redirect_stdout(io.StringIO()):
            pix.scan_medium(conn, m, cfg)
        rows = conn.execute("""SELECT p.sha256, f.rel_path, fl.hidden, fl.sensitive
                               FROM photos p JOIN photo_files f ON f.photo_id = p.id
                               LEFT JOIN photo_flags fl ON fl.sha256 = p.sha256""").fetchall()
        by_rel = {r["rel_path"]: r for r in rows}
        self.assertEqual(int(by_rel["테스트폴더A/IMG_0001.JPG"]["hidden"] or 0), 1)
        self.assertEqual(int(by_rel["테스트폴더A/IMG_0001.JPG"]["sensitive"] or 0), 0)
        self.assertIsNone(by_rel["다른폴더/IMG_0002.JPG"]["hidden"])
        tag = conn.execute("SELECT tag, source FROM photo_tags WHERE sha256 = ?",
                           (by_rel["테스트폴더A/IMG_0001.JPG"]["sha256"],)).fetchone()
        self.assertEqual((tag["tag"], tag["source"]), ("테스트폴더A", "user"))
        log_count = conn.execute("SELECT COUNT(*) FROM photo_auto_log WHERE action = 'auto_hide_folder_rule'").fetchone()[0]
        self.assertEqual(log_count, 1)

        # 규칙 적용 중 오류가 나도 스캔은 실패하지 않아야 합니다
        _jpeg(media / "테스트폴더A" / "IMG_0004.JPG", color=(200, 20, 20))
        with mock.patch.object(pix, "apply_hidden_folder_rules", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            pix.scan_medium(conn, m, cfg)
        self.assertIn("폴더 키워드 자동 숨김 규칙을 건너뜁니다", out.getvalue())
        self.assertTrue(conn.execute("SELECT 1 FROM photo_files WHERE rel_path = '테스트폴더A/IMG_0004.JPG'").fetchone())


class HiddenFolderRulesTemplateTest(unittest.TestCase):
    """dashboard.html 배선 및 JS 구문 확인 (설정 탭 관리자 전용 🛠 사진 관리 카드 안)."""

    def test_card_is_inside_admin_settings_photo_manage_group(self):
        # 설정 탭 🛠 사진 관리 카드 그룹(#settingsPhotoManageGroup, 관리자 전용) 안으로 옮겨졌습니다
        html = TEMPLATE
        group = html.index('id="settingsPhotoManageGroup"')
        box = html.index('id="photoHiddenRulesBox"')
        self.assertEqual(html.count('id="photoHiddenRulesBox"'), 1)
        self.assertLess(group, box)
        self.assertLess(html.index('id="tab-settings"'), group)
        self.assertIn('id="settingsCardPhotoHiddenRules"', html)
        open_if = html.rfind('{% if is_admin_user %}', 0, group)
        close_if = html.index('{% endif %}', open_if)
        self.assertLess(open_if, group)
        self.assertLess(box, close_if, "폴더 키워드 카드가 관리자 블록 밖에 있습니다")
        start = html.index('id="photoHiddenRulesBox"')
        box_html = html[start:html.index('<!-- 🛡️ 민감 사진 검토', start)]
        for needle in ('id="photoHiddenRulesInput"', 'placeholder="키워드1, 키워드2 (쉼표로 여러 개)"',
                       '추가하고 바로 적용', 'addHiddenRules(true)', 'applyHiddenRules(true)',
                       'applyHiddenRules(false)', '미리보기', '전체 다시 적용',
                       'id="photoHiddenRulesList"', 'id="photoHiddenRulesStatus"',
                       '로컬 DB 에만 저장되며 GitHub 에는 올라가지 않습니다',
                       '앞으로 새 사진을 스캔할 때도 자동으로 적용됩니다'):
            self.assertIn(needle, box_html, f"카드에 {needle!r} 가 없습니다")

    def test_js_functions_and_endpoints_wiring(self):
        for needle in ("function renderHiddenRules()", "async function loadHiddenRules()",
                       "async function addHiddenRules(", "async function applyHiddenRules(",
                       "async function deleteHiddenRule(", "fetch('/api/photos/hidden-rules'",
                       "fetch('/api/photos/hidden-rules/apply'", "fetch(`/api/photos/hidden-rules/${Number(ruleId)}`",
                       "미리보기: ${data.matched_photos}장 일치",
                       "적용 완료: 태그 ${data.tagged}개 추가 · 숨김 ${data.hidden}장 처리",
                       "escapeHtml(r.keyword)", "escapeHtml(r.effective_tag || r.keyword)",
                       "auto_hide_folder_rule"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # 규칙 키워드는 사용자 입력이므로 반드시 escapeHtml 로 그립니다
        start = TEMPLATE.index("function renderHiddenRules()")
        body = TEMPLATE[start:TEMPLATE.index("async function loadHiddenRules()", start)]
        self.assertIn("${escapeHtml(r.keyword)}", body)
        self.assertNotIn("${r.keyword}", body)

    def test_action_selector_and_inline_action_change_wiring(self):
        html = TEMPLATE
        start = html.index('id="photoHiddenRulesBox"')
        box_html = html[start:html.index('<!-- 🛡️ 민감 사진 검토', start)]
        for needle in ('🏷 폴더 키워드 · 태그 노출 규칙', 'id="photoHiddenRulesAction"',
                       '<option value="low_priority" selected>⬇ 우선순위 낮춤 (태그 + 뒤로 밀기)</option>',
                       '<option value="hide">🙈 숨김 (태그 + 숨김 처리)</option>',
                       '<option value="tag_only">🏷 태그만 등록</option>'):
            self.assertIn(needle, box_html, f"규칙 카드에 {needle!r} 가 없습니다")
        for needle in ("HIDDEN_RULE_ACTIONS", "hiddenRuleActionLabel", "hiddenRuleActionOptionsHtml",
                       "function changeHiddenRuleAction(", "method: 'PATCH'",
                       "photo-hidden-rule-action", "changeHiddenRuleAction(${Number(r.id)}, this.value, this)",
                       "body = { keyword, action, apply_now: !!applyNow }",
                       "hiddenRuleActionLabel(data.action)",
                       "auto_low_priority_folder_rule", "auto_tag_folder_rule"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")
        # 규칙 동작은 정해진 값만 드롭다운에 그립니다
        start_js = TEMPLATE.index("const HIDDEN_RULE_ACTIONS = [")
        const_body = TEMPLATE[start_js:TEMPLATE.index("function hiddenRuleActionLabel(", start_js)]
        for action in ("hide", "low_priority", "tag_only"):
            self.assertIn(action, const_body)

    def test_main_script_passes_esprima(self):
        import esprima
        import re
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        # esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣습니다
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
