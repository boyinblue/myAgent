#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔒 주민등록번호 시스템 태그(주민번호) 회귀 테스트

- contains_korean_rrn(): 한국 주민등록번호 형식만 bool 로 판별합니다.
  * 앞 6자리 유효한 YYMMDD 날짜(성별코드 1·2=1900년대, 3·4=2000년대, 9·0=1800년대, 5·6·7·8 외국인)
    + 선택 구분자(- · 공백 · 없음) + 성별코드 + 6자리, 앞뒤 다른 숫자에 붙으면 제외.
  * 13자리 검증 체크섬이 맞으면 감지. 2020-10 이후 임의번호를 위해 '주민등록번호'·'주민번호'·'RRN'
    라벨이 근처에 있으면 체크섬이 안 맞아도 유효 날짜+형식일 때 감지.
  * 전화번호·날짜·바코드·14자리 숫자·잘못된 월/일은 감지하지 않습니다.
  * 번호 원문은 저장·출력하지 않고 bool 만 반환합니다 (아래 번호는 모두 가짜 테스트 번호).
- photo_ai.save_result(): 사진 속 글자·설명에서 감지되면 '주민번호'(source='system') 자동 부여,
  태그·히스토리·통계에 번호 원문을 남기지 않습니다. 사람이 켠 user 표시는 그대로 둡니다.
- photo_system_tags.backfill_rrn(): 기존 photo_ai.text_in_image · caption 스캔 백필(멱등, dry-run 안전).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_rrn_system_tag.py' -v
"""

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_system_tags as pst  # noqa: E402

RRN = "주민번호"

# 가짜 테스트 번호 (실제 인물과 무관한 합성 숫자 · 체크섬 통과형)
FAKE_1990_M = "900101-1234568"
FAKE_2000_F = "000315-3000008"
FAKE_FOREIGN_5 = "850720-5000003"
FAKE_FOREIGN_7 = "850720-7000009"
FAKE_1800 = "500228-9000005"   # 1850-02-28 (성별코드 9 → 1800년대)
FAKE_LEAP_2000 = "000229-3000001"
# 체크섬이 안 맞는 합성 번호 (라벨이 있을 때만 감지되어야 함)
FAKE_BAD_SUM = "900101-1234567"


class RrnDetectionTest(unittest.TestCase):
    """순수 판별 규칙 — bool 만 반환, 오탐 방지."""

    def test_detects_domestic_with_dash_space_and_no_separator(self):
        for text in (FAKE_1990_M, FAKE_1990_M.replace("-", " "), FAKE_1990_M.replace("-", ""),
                     "앞 " + FAKE_1990_M + " 뒤", "성명 홍길동\n" + FAKE_1990_M + "\n주소 서울"):
            self.assertIs(pst.contains_korean_rrn(text), True)

    def test_detects_foreigner_and_century_gender_codes(self):
        for text in (FAKE_2000_F, FAKE_FOREIGN_5, FAKE_FOREIGN_7, FAKE_1800, FAKE_LEAP_2000):
            self.assertIs(pst.contains_korean_rrn(text), True)

    def test_rejects_invalid_calendar_date(self):
        # 2001-02-29 (윤년 아님), 2월 30일, 13월
        for text in ("010229-3000009", "900230-1000001", "991332-1000006"):
            self.assertIs(pst.contains_korean_rrn(text), False)

    def test_invalid_date_not_detected_even_with_label(self):
        for text in ("주민번호 991332-1000006", "주민등록번호: 900230-1000001", "RRN 991332-1000006"):
            self.assertIs(pst.contains_korean_rrn(text), False)

    def test_checksum_detects_without_label(self):
        self.assertIs(pst.contains_korean_rrn("문서 일련번호 " + FAKE_1990_M), True)

    def test_checksum_fail_only_with_nearby_label(self):
        # 라벨이 없으면 체크섬이 안 맞는 번호는 감지하지 않습니다
        self.assertIs(pst.contains_korean_rrn("일련번호 " + FAKE_BAD_SUM), False)
        for text in ("주민번호 " + FAKE_BAD_SUM, "주민등록번호: " + FAKE_BAD_SUM,
                     "주민 등록 번호 " + FAKE_BAD_SUM, "RRN: " + FAKE_BAD_SUM,
                     "RRN " + FAKE_BAD_SUM):
            self.assertIs(pst.contains_korean_rrn(text), True)

    def test_rejects_phone_dates_and_barcodes(self):
        cases = [
            "010-1234-5678", "01012345678", "02-123-4567", "031-123-4567",
            "2023-06-15", "20230615", "2023.06.15", "2023년 6월 15일",
            "1234567890123", "1234567890123456",
            "계좌 110-123-456789",
        ]
        for text in cases:
            self.assertIs(pst.contains_korean_rrn(text), False)

    def test_rejects_numbers_glued_to_other_digits(self):
        # 14자리 이상 숫자 안의 13자리 조각은 보지 않습니다
        for text in ("1" + FAKE_1990_M, FAKE_1990_M + "9", FAKE_1990_M.replace("-", "") + "0",
                     "9" + FAKE_1990_M.replace("-", "")):
            self.assertIs(pst.contains_korean_rrn(text), False)

    def test_non_text_and_empty_are_false(self):
        for value in (None, "", "   ", 0, 123, [], {}):
            self.assertIs(pst.contains_korean_rrn(value), False)

    def test_returns_only_bool(self):
        res = pst.contains_korean_rrn("주민등록번호 " + FAKE_1990_M)
        self.assertIsInstance(res, bool)
        self.assertEqual(str(res) in ("True", "False"), True)


class RrnTagDbTest(unittest.TestCase):
    """저장 연동: 자동 부여 · 원문 미저장 · 백필."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self._n = 0

    def add_photo(self, *, caption=None, text=None, raw=None, tags=()):
        self._n += 1
        sha = hashlib.sha256(f"rrn-tag-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
            (sha, "2026-12-18T09:00:00", pix.now_iso())).lastrowid
        rel = f"2026-12-18/IMG_{pid}.JPG"
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (pid, rel, rel.rsplit("/", 1)[-1]))
        for tag, source in tags:
            self.conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                              (sha, tag, source))
        if caption is not None or text is not None or raw is not None:
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, caption, text_in_image, raw, analyzed_at) "
                "VALUES (?, 'vision', ?, ?, ?, ?)", (sha, caption, text, raw, pix.now_iso()))
        self.conn.commit()
        return {"id": int(pid), "sha256": sha}

    def tags(self, sha):
        return {(r[0], r[1]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}

    def save(self, photo, *, caption="문서 사진", text="", tags=()):
        photo_ai.save_result(self.conn, photo["sha256"], "vision", {
            "caption": caption, "text": text, "raw": "{}", "tags": list(tags), "sensitive": False,
        }, photo_id=photo["id"])

    def assert_no_raw_number_leaked(self, *texts):
        """태그·히스토리에는 번호 원문 조각이 남지 않는다 (photo_ai.text_in_image 는 기존 컬럼 그대로)."""
        tags = [r[0] for r in self.conn.execute("SELECT tag FROM photo_tags")]
        hist = [r[0] or "" for r in self.conn.execute("SELECT detail FROM photo_history")]
        blob = "\n".join(tags + hist)
        for t in texts:
            self.assertNotIn(t, blob)
            self.assertNotIn(t.replace("-", ""), blob)

    def test_save_result_auto_tags_rrn_and_does_not_store_number_in_tag_or_history(self):
        p = self.add_photo()
        self.save(p, text="대한민국 주민등록증\n" + FAKE_1990_M + "\n홍길동")
        self.assertIn((RRN, "system"), self.tags(p["sha256"]))
        self.assert_no_raw_number_leaked(FAKE_1990_M)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM photo_tags WHERE tag = ?", (RRN,)).fetchone()[0], 1)

    def test_save_result_detects_from_caption_with_label(self):
        p = self.add_photo()
        self.save(p, caption="주민등록번호 " + FAKE_BAD_SUM + " 이 적힌 신분증 사진")
        self.assertIn((RRN, "system"), self.tags(p["sha256"]))

    def test_save_result_does_not_tag_phone_or_date(self):
        p = self.add_photo()
        self.save(p, caption="전화번호 010-1234-5678", text="2023-06-15 14:32 합계 12,000원")
        self.assertNotIn((RRN, "system"), self.tags(p["sha256"]))
        self.assertFalse([t for t in self.tags(p["sha256"]) if t[0] == RRN])

    def test_save_result_keeps_user_tag_and_promotes_ai_tag(self):
        user_p = self.add_photo(tags=[(RRN, "user")])
        self.save(user_p, text=FAKE_1990_M)
        self.assertIn((RRN, "user"), self.tags(user_p["sha256"]))
        ai_p = self.add_photo(tags=[(RRN, "ai")])
        self.save(ai_p, text=FAKE_1990_M)
        self.assertEqual(self.tags(ai_p["sha256"]), {(RRN, "system")})

    def test_backfill_rrn_dry_run_apply_idempotent_and_no_leak(self):
        hit_text = self.add_photo(text="신분증 " + FAKE_1990_M)
        hit_caption = self.add_photo(caption="주민등록번호 " + FAKE_BAD_SUM + " 메모")
        phone = self.add_photo(text="연락처 010-1234-5678")
        plain = self.add_photo(text="영수증 2023-06-15", caption="카페 영수증")
        user_tagged = self.add_photo(text=FAKE_2000_F, tags=[(RRN, "user")])

        manifest = Path(self.tmp.name) / "rrn_manifest.json"
        dry = pst.backfill_rrn(self.conn, dry_run=True, manifest_path=manifest)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["matched"], 3)
        self.assertEqual((dry["newly_tagged"], dry["already_tagged"]), (2, 1))
        self.assertEqual(dry["by_field"], {"text_in_image": 2, "caption": 1})
        self.assertEqual(dry["photo_ids"],
                         sorted([hit_text["id"], hit_caption["id"], user_tagged["id"]]))
        self.assertNotIn(FAKE_1990_M, json.dumps(dry, ensure_ascii=False))
        # dry-run 은 DB 를 바꾸지 않습니다
        self.assertEqual(self.tags(hit_text["sha256"]), set())
        self.assertEqual(self.tags(hit_caption["sha256"]), set())

        stats = pst.backfill_rrn(self.conn, dry_run=False, manifest_path=manifest)
        self.conn.commit()
        self.assertEqual((stats["matched"], stats["newly_tagged"], stats["already_tagged"]), (3, 2, 1))
        self.assertIn((RRN, "system"), self.tags(hit_text["sha256"]))
        self.assertIn((RRN, "system"), self.tags(hit_caption["sha256"]))
        self.assertFalse([t for t in self.tags(phone["sha256"]) if t[0] == RRN])
        self.assertFalse([t for t in self.tags(plain["sha256"]) if t[0] == RRN])
        # 사람이 켠 user 표시는 그대로 둡니다
        self.assertEqual(self.tags(user_tagged["sha256"]), {(RRN, "user")})
        # manifest 에도 원문·본문이 없습니다
        saved = manifest.read_text(encoding="utf-8")
        for raw in (FAKE_1990_M, FAKE_BAD_SUM, FAKE_2000_F, "신분증", "연락처"):
            self.assertNotIn(raw, saved)
        self.assert_no_raw_number_leaked(FAKE_1990_M, FAKE_BAD_SUM, FAKE_2000_F)

        # 멱등: 다시 돌려도 새로 붙는 것이 없습니다
        again = pst.backfill_rrn(self.conn, dry_run=False)
        self.conn.commit()
        self.assertEqual((again["matched"], again["newly_tagged"], again["already_tagged"]), (3, 0, 3))
        self.assertEqual(self.conn.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_tag_rrn_if_found_is_bool_status_only(self):
        p = self.add_photo()
        res = pst.tag_rrn_if_found(self.conn, p["sha256"], "전화 010-1234-5678")
        self.assertEqual(res, {"tagged": False, "added": False})
        res = pst.tag_rrn_if_found(self.conn, p["sha256"], FAKE_1990_M, commit=True)
        self.assertEqual(res, {"tagged": True, "added": True})
        res = pst.tag_rrn_if_found(self.conn, p["sha256"], FAKE_1990_M)
        self.assertEqual(res, {"tagged": True, "added": False})
        self.assertEqual(self.tags(p["sha256"]), {(RRN, "system")})


if __name__ == "__main__":
    unittest.main()
