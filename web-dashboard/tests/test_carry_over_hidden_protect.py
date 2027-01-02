#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🙈 숨김 승계 보호 — 자동 중복 정리(carry_over) · 내용 이관(_move_content_rows) · carry_flags

사람이 대시보드에서 직접 숨김을 해제한 사진(hidden=0, 가장 최근 hidden_changed = 관리자 '숨김 해제')을
버려지는 사본의 hidden=1 이 덮어쓰지 않아야 합니다.

- 수동 해제된 keep + hidden=1 인 drop → keep.hidden 은 0 그대로
- 수동 숨김이 아닌 keep(행 없음·자동) + hidden=1 인 drop → 기존처럼 keep.hidden = 1 승계
- drop 이 수동 해제(hidden=0, 관리자 '숨김 해제')이고 keep 이 자동 숨김(hidden=1) → keep 도 hidden=0
- 단, keep 에 관리자의 '숨김 지정' 이력이 있으면 keep 의 수동 결정을 우선 (hidden=1 유지)
- 세 경로(photo_heic_pairs/photo_auto_dedupe carry_over · photo_index._move_content_rows · carry_flags) 모두 같음

실행: cd web-dashboard/tests && python3 -m unittest test_carry_over_hidden_protect -v
"""

import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_auto_dedupe as auto  # noqa: E402
import photo_heic_pairs as hp  # noqa: E402
import photo_index as pix  # noqa: E402


class HiddenCarryProtectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self._n = 0
        self._t = time.time() - 1000

    # ---- 도우미 ----

    def add_photo(self, tag="p"):
        """photos 행 하나 — sha256·id 돌려줍니다."""
        self._n += 1
        sha = hashlib.sha256(f"{tag}-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', '2013-10-13T15:03:06', ?)", (sha, pix.now_iso())).lastrowid
        self.conn.commit()
        return {"id": pid, "sha256": sha}

    def set_hidden(self, sha, hidden):
        self.conn.execute(
            "INSERT INTO photo_flags (sha256, hidden, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(sha256) DO UPDATE SET hidden = excluded.hidden", (sha, hidden, pix.now_iso()))
        self.conn.commit()

    def hide_event(self, photo, *, actor, detail):
        self._t += 1
        pix.record_photo_history(self.conn, photo["id"], "hidden_changed", actor=actor, detail=detail,
                                 created_at=self._t, sha256=photo["sha256"])
        self.conn.commit()

    def manual_unhide(self, photo):
        """관리자가 대시보드에서 숨김 해제한 상태 (hidden=0 + 관리자 '숨김 해제' 이력)."""
        self.set_hidden(photo["sha256"], 0)
        self.hide_event(photo, actor="관리자", detail="숨김 해제")

    def manual_hide(self, photo):
        """관리자가 대시보드에서 직접 숨김 지정 (hidden=1 + 관리자 '숨김 지정' 이력)."""
        self.set_hidden(photo["sha256"], 1)
        self.hide_event(photo, actor="관리자", detail="숨김 지정")

    def auto_hide(self, photo):
        """옛 사진 자동 숨김 (hidden=1 + actor='자동' 이력)."""
        self.set_hidden(photo["sha256"], 1)
        self.hide_event(photo, actor="자동", detail="숨김 지정 (2015년까지 찍은 사진)")

    def hidden_of(self, sha):
        row = self.conn.execute("SELECT hidden FROM photo_flags WHERE sha256 = ?", (sha,)).fetchone()
        return None if row is None else row[0]

    def latest_hidden_detail(self, sha):
        row = self.conn.execute(
            "SELECT actor, detail FROM photo_history WHERE sha256 = ? AND event_type = 'hidden_changed' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", (sha,)).fetchone()
        return None if row is None else (row[0], row[1])

    # ---- 캐리어(3곳) ----

    def run_case(self, name, setup_fn, check_fn):
        """경로마다 새 keep/drop 을 만들어 setup_fn(keep, drop) 뒤 실행하고 check_fn(keep, drop) 를 확인."""
        for path_name, path in self._paths():
            with self.subTest(path=path_name, case=name):
                keep, drop = self.add_photo("keep"), self.add_photo("drop")
                setup_fn(keep, drop)
                path(keep, drop)
                check_fn(keep, drop, path_name)

    def _paths(self):
        return [
            ("heic_pairs.carry_over",
             lambda keep, drop: hp.carry_over(self.conn, keep, drop, actor="테스트")),
            ("auto_dedupe.carry_over",
             lambda keep, drop: auto.carry_over(self.conn, keep["id"], keep["sha256"],
                                                drop["id"], drop["sha256"], actor="테스트")),
            ("_move_content_rows",
             lambda keep, drop: (pix._move_content_rows(self.conn, drop["sha256"], keep["sha256"],
                                                         copy_only=True), self.conn.commit())),
            ("carry_flags",
             lambda keep, drop: (pix.carry_flags(self.conn, drop["id"], keep["id"]), self.conn.commit())),
        ]

    # ---- 시나리오 ----

    def test_manual_unhidden_keep_is_not_rehidden_by_hidden_drop(self):
        """수동 해제된 keep(hidden=0, 최근 = 관리자 '숨김 해제') + hidden=1 드롭 → keep.hidden == 0 유지."""
        def setup(keep, drop):
            self.manual_unhide(keep)
            self.set_hidden(drop["sha256"], 1)
            self.hide_event(drop, actor="자동", detail="숨김 지정 (2015년까지 찍은 사진)")

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 0)
            # 수동 해제 결정이 그대로 남아 최신 hidden_changed 는 관리자 '숨김 해제'
            self.assertEqual(self.latest_hidden_detail(keep["sha256"]), ("관리자", "숨김 해제"))

        self.run_case("수동 해제 keep 보호", setup, check)

    def test_manual_unhidden_keep_with_day_detail_is_protected(self):
        """그날 전체 숨김 해제('숨김 해제 (그날 전체: …)') 도 같은 수동 해제로 봅니다."""
        def setup(keep, drop):
            self.set_hidden(keep["sha256"], 0)
            self.hide_event(keep, actor="관리자", detail="숨김 해제 (그날 전체: 2013-10-13)")
            self.set_hidden(drop["sha256"], 1)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 0)

        self.run_case("그날 전체 해제 보호", setup, check)

    def test_non_manual_keep_inherits_hidden(self):
        """수동 해제가 아닌 keep(행 없음) + hidden=1 드롭 → 기존처럼 hidden=1 승계."""
        def setup(keep, drop):
            self.set_hidden(drop["sha256"], 1)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 1)

        self.run_case("행 없는 keep 승계", setup, check)

    def test_keep_with_auto_history_inherits_hidden(self):
        """keep 에 자동 숨김 이력만 있고 지금 hidden=0 이면(수동 해제 아님) → hidden=1 승계."""
        def setup(keep, drop):
            self.auto_hide(keep)
            self.set_hidden(keep["sha256"], 0)      # 자동 이력은 '숨김 지정' 인데 현재 값만 0 (수동 해제 아님)
            self.set_hidden(drop["sha256"], 1)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 1)

        self.run_case("자동 이력 keep 승계", setup, check)

    def test_manual_unhide_on_drop_unhides_auto_hidden_keep(self):
        """드롭이 수동 해제(hidden=0, 관리자 '숨김 해제') + keep 이 자동 숨김(hidden=1) → keep 도 hidden=0."""
        def setup(keep, drop):
            self.auto_hide(keep)
            self.manual_unhide(drop)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 0)
            # 해제 결정을 넘겨받았다는 이력이 남아 이후에도 같은 보호를 받습니다
            self.assertEqual(self.latest_hidden_detail(keep["sha256"]),
                             ("관리자", "숨김 해제 (수동 해제한 중복 사본에서 넘겨받음)"))
            self.assertEqual(pix.manual_hidden_intent(self.conn, keep["sha256"]), "unhide")

        self.run_case("드롭 수동 해제 존중", setup, check)

    def test_manual_unhide_on_drop_does_not_override_keep_manual_hide(self):
        """드롭이 수동 해제여도 keep 에 관리자의 '숨김 지정' 이력이 있으면 keep 의 수동 결정 우선 (hidden=1)."""
        def setup(keep, drop):
            self.manual_hide(keep)
            self.manual_unhide(drop)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 1)
            self.assertEqual(self.latest_hidden_detail(keep["sha256"]), ("관리자", "숨김 지정"))

        self.run_case("keep 수동 숨김 우선", setup, check)

    def test_manual_unhidden_keep_that_was_silently_rehidden_is_restored(self):
        """수동 해제 뒤 사본에서 조용히 다시 hidden=1 이 된 keep(최신 이력은 여전히 관리자 '숨김 해제') → 0 복원."""
        def setup(keep, drop):
            self.manual_unhide(keep)
            self.set_hidden(keep["sha256"], 1)      # 이력 없이 값만 1 로 바뀐 상태 (이전 carry_over 버그 상태)
            self.set_hidden(drop["sha256"], 1)

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 0)

        self.run_case("조용히 재숨김된 keep 복원", setup, check)

    def test_auto_unhide_does_not_override_auto_hidden_keep(self):
        """드롭의 최신 hidden_changed 가 자동 해제(사람 해제 아님)면 keep 의 자동 숨김을 풀지 않습니다."""
        def setup(keep, drop):
            self.auto_hide(keep)
            self.set_hidden(drop["sha256"], 0)
            self.hide_event(drop, actor="자동", detail="사람 숨김이 풀려 숨김 해제")

        def check(keep, drop, path_name):
            self.assertEqual(self.hidden_of(keep["sha256"]), 1)

        self.run_case("자동 해제는 전파 안 함", setup, check)


if __name__ == "__main__":
    unittest.main()
