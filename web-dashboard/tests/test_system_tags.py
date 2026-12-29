#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ 정형 시스템 태그(파일손상·AI생성·인물라벨링금지·주민번호·날짜미상·바코드·QR·쿠폰·카톡사진·키즈노트) 회귀 테스트

- 레지스트리(상수·별칭): 'ai생성' / 'AI 생성' → 'AI생성', '라벨링금지' / '인물 라벨링 금지' / '얼굴라벨링금지'
  → '인물라벨링금지', '파일 손상' → '파일손상', '날짜미정확' / '날짜추정' / '추정 날짜' → '날짜미상'.
  일반 태그는 예전처럼 소문자 정리 규칙 그대로.
  AI 가 붙인 '손상' 태그는 정형 태그가 아니며 '파일손상' 과 절대 합치지 않습니다.
- 파일손상: photos.error 가 생기면 source='system' 태그 자동 부여, error 가 없어지면 자동 행만 제거.
  manual(user) 태그·다른 태그는 건드리지 않습니다. photos.error 조건 필터(has=error)·facets.error_count 와
  수동 '파일손상' 태그가 함께 연동됩니다.
- 백필(별칭 병합·파일손상 부여)은 멱등·충돌 안전하고 '손상' 태그 건수를 바꾸지 않습니다.
- 인물라벨링금지: 예전 이름 '라벨링금지' 행도 얼굴 스캔·통계·차단에서 정식 이름과 똑같이 동작합니다.
- API: 상세 응답의 system_tags(8종 상태), 원클릭 토글 POST /api/photos/<id>/system-tag (관리자 전용,
  비관리자 403). 설명·태그 저장(PUT notes)·일괄 태그(bulk/tags)도 별칭을 정식 이름으로 정규화합니다.
- 카톡사진·키즈노트: 파일 이름(basename) 매칭(KakaoTalk_… · kakaotalk_… · 13자리 유닉스 ms 이름 · 키즈노트 CDN 주소),
  일반 날짜 이름 등 비매칭, index_file 새 파일 스캔 시 자동 부착, 백필 멱등 · user 태그 보존 · 한글 별칭 정규화.
- 템플릿: 사진 상세 뷰어의 시스템 태그 칩(관리자 토글 · 일반 사용자 읽기 전용)과 라이트/다크 테마 토큰.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_system_tags.py' -v
"""

import hashlib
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
import photo_faces as pf  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_system_tags as pst  # noqa: E402
import photos  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ERR_IMG = "UnidentifiedImageError: cannot identify image file '/mnt/ssd/Pictures/IMG_1.JPG'"
DAMAGED = "파일손상"
AI = "AI생성"
NOLABEL = "인물라벨링금지"
RRN = "주민번호"
DATE_UNCERTAIN = "날짜미상"
BARCODE = "바코드"
QR = "QR"
COUPON = "쿠폰"
KAKAOTALK = "카톡사진"
KIDSNOTE = "키즈노트"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class SystemTagRegistryTest(unittest.TestCase):
    """순수 규칙: 정식 이름·별칭·정규화·'손상' 미병합."""

    def test_canonical_names(self):
        self.assertEqual(pst.CANONICAL_SYSTEM_TAGS, {
            "damaged": "파일손상", "ai_generated": "AI생성", "no_face_label": "인물라벨링금지",
            "rrn": "주민번호", "date_uncertain": "날짜미상",
            "barcode": "바코드", "qr": "QR", "coupon": "쿠폰",
            "kakaotalk": "카톡사진", "kidsnote": "키즈노트"})
        self.assertEqual(pst.SYSTEM_TAGS, ("파일손상", "AI생성", "인물라벨링금지", "주민번호", "날짜미상",
                                           "바코드", "QR", "쿠폰", "카톡사진", "키즈노트"))

    def test_aliases_normalize_to_canonical(self):
        cases = {
            "ai생성": AI, "AI 생성": AI, "ai 생성": AI, " #ai생성 ": AI, "AI생성": AI,
            "라벨링금지": NOLABEL, " #라벨링금지 ": NOLABEL, "인물 라벨링 금지": NOLABEL,
            "얼굴라벨링금지": NOLABEL, "인물라벨링금지": NOLABEL,
            "파일 손상": DAMAGED, "파일손상": DAMAGED,
            "주민번호": RRN, "주민등록번호": RRN, " #주민 등록번호 ": RRN,
            "날짜미정확": DATE_UNCERTAIN, "날짜 미정확": DATE_UNCERTAIN, "날짜추정": DATE_UNCERTAIN,
            "추정 날짜": DATE_UNCERTAIN, "추정날짜": DATE_UNCERTAIN, "날짜 미상": DATE_UNCERTAIN,
            " #날짜미정확 ": DATE_UNCERTAIN, "날짜 부정확": DATE_UNCERTAIN,
            "날짜미상": DATE_UNCERTAIN,
            "바코드": BARCODE, " #바코드 ": BARCODE, "bar code": BARCODE,
            "QR": QR, "qr": QR, "qr코드": QR, "qr 코드": QR, "큐알": QR, "큐알코드": QR,
            "쿠폰": COUPON, " #쿠폰 ": COUPON,
            "카톡사진": KAKAOTALK, " #카톡사진 ": KAKAOTALK,
            "카톡 사진": KAKAOTALK, "카카오톡사진": KAKAOTALK, "카카오톡 사진": KAKAOTALK,
            "키즈노트": KIDSNOTE, " #키즈노트 ": KIDSNOTE, "키즈 노트": KIDSNOTE,
        }
        for raw, expected in cases.items():
            self.assertEqual(pst.normalize_tag(raw), expected, raw)
            self.assertTrue(pst.is_system_tag(raw), raw)

    def test_date_and_time_ai_tags_are_not_date_uncertain(self):
        # AI 가 무수히 붙인 '날짜'·'시간' 같은 일반 태그는 날짜미상 이 아닙니다
        for raw in ("날짜", "시간", "날짜 확인", "시간표"):
            self.assertFalse(pst.is_system_tag(raw), raw)
            self.assertEqual(pst.normalize_tag(raw), raw)

    def test_normal_tags_keep_old_lowercase_rule(self):
        self.assertEqual(pst.normalize_tag(" #여행  부산 "), "여행 부산")
        self.assertEqual(pst.normalize_tag("Cafe"), "cafe")
        self.assertFalse(pst.is_system_tag("여행"))
        self.assertFalse(pst.is_system_tag(""))
        self.assertIsNone(pst.system_tag_key("여행"))

    def test_ai_sang_damage_tag_is_not_merged(self):
        self.assertFalse(pst.is_system_tag("손상"))
        self.assertEqual(pst.normalize_tag("손상"), "손상")
        self.assertEqual(pst.system_tag_key("손상"), None)
        self.assertNotIn("손상", pst.tag_variants(DAMAGED))
        # '파일 손상' 별칭은 파일손상으로 모이지만 '손상' 은 그대로 남습니다
        self.assertEqual(pst.tag_variants(DAMAGED).count("손상"), 0)

    def test_no_label_variants_include_legacy_alias(self):
        variants = pst.tag_variants(NOLABEL)
        for v in ("인물라벨링금지", "라벨링금지", "인물 라벨링 금지", "얼굴라벨링금지"):
            self.assertIn(v, variants)
        self.assertIn("'인물라벨링금지'", pst.no_label_tag_in_sql())
        self.assertIn("'라벨링금지'", pst.no_label_tag_in_sql())

    def test_filename_system_tag_matches_kakaotalk_and_kidsnote(self):
        for name in ("KakaoTalk_20160425_104122847.jpg", "kakaotalk_1404707634212.jpg",
                     "KakaoTalk_Video_20160425_2256_34_384.mp4", "kakaotalk-1404707634.png",
                     "1434865622435.jpeg", "1434328352030-1.jpg", "1434328352030.JPG",
                     "1434328352030.webp", "1434328352030.gif", "1434328352030.bmp",
                     "1434328352030.mp4", "1434328352030.mov", "1434328352030.3gp",
                     "Pictures/2015/1434865622435.jpeg", "C:\\Photos\\kakaotalk_1404707634.jpg"):
            with self.subTest(name=name):
                self.assertEqual(pst.filename_system_tag(name), KAKAOTALK)
        for name in (
            "https___kids-i.kakaocdn.net_dn_oWQlv_btsSLrw0ecS_6oij2nI1ZBhGQ9x9S7pzO1_img.jpg",
            "https___up-kids-kage.kakao.com_dn_bfZt5i_dJMcadIkwt6_eWEJ9ItLxk0T796xDtV8s1_img.jpg",
            "Pictures/kids-i.kakaocdn.net_abc_img.jpg",
        ):
            with self.subTest(name=name):
                self.assertEqual(pst.filename_system_tag(name), KIDSNOTE)

    def test_filename_system_tag_does_not_match_ordinary_names(self):
        for name in ("20150925_100138.jpg", "2019-08-01-15-07-42.jpg", "Snow_2021-01-01.jpg",
                     "IMG_1434865622435.jpg", "1434865622435_copy.jpg", "1434865622435.heic",
                     "1434865622435", "143486562243.jpg", "14348656224350.jpg", "1434865622435.png.bak",
                     "my_kakaotalk_1404707634212.jpg", "KakaoTalk.jpg", "kidsnote_fake.jpg",
                     "", None):
            with self.subTest(name=name):
                self.assertIsNone(pst.filename_system_tag(name))


class SystemTagDbTest(unittest.TestCase):
    """DB 핵심: 파일손상 동기화 · 백필 · 예전 '라벨링금지' 행 호환."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def fresh(self):
        conn = pix.connect(self.db_path)
        return conn

    def add_photo(self, *, error=None, tags=(), media_type="image", taken_at="2026-12-18T09:00:00",
                  cluster_id=None):
        self._n += 1
        sha = hashlib.sha256(f"system-tag-{self._n}".encode()).hexdigest()
        conn = self.fresh()
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, error) "
                "VALUES (?, 100, 'JPEG', ?, ?, ?, ?)",
                (sha, media_type, taken_at, pix.now_iso(), error)).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1]))
            for tag, source in tags:
                conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             (sha, tag, source))
            if cluster_id is not None:
                now = pix.now_iso()
                conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, cluster_id, source, "
                    "created_at, updated_at) VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.9, ?, 'auto', ?, ?)",
                    (sha, cluster_id, now, now))
            conn.commit()
            return {"id": int(pid), "sha256": sha}
        finally:
            conn.close()

    def tags_of(self, sha):
        conn = self.fresh()
        try:
            return {(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        finally:
            conn.close()

    def test_sync_damaged_tag_follows_photos_error(self):
        p = self.add_photo(error=ERR_IMG)
        conn = self.fresh()
        try:
            res = pst.sync_damaged_tag(conn, p["id"])
            conn.commit()
            self.assertEqual((res["on"], res["added"], res["removed"]), (True, 1, 0))
            self.assertIn((DAMAGED, "system"), self.tags_of(p["sha256"]))
            # 다시 불러도 중복 없음 (멱등)
            res = pst.sync_damaged_tag(conn, p["id"])
            conn.commit()
            self.assertEqual(res["added"], 0)
            # 오류가 사라지면 자동 태그만 뗍니다
            conn.execute("UPDATE photos SET error = NULL WHERE id = ?", (p["id"],))
            res = pst.sync_damaged_tag(conn, p["id"])
            conn.commit()
            self.assertEqual((res["on"], res["removed"]), (False, 1))
            self.assertNotIn((DAMAGED, "system"), self.tags_of(p["sha256"]))
            self.assertIsNone(pst.sync_damaged_tag(conn, 999999))
        finally:
            conn.close()

    def test_sync_damaged_tag_keeps_manual_tag_and_other_tags(self):
        p = self.add_photo(tags=[("고양이", "ai")])
        conn = self.fresh()
        try:
            pst.set_system_tag(conn, p["sha256"], DAMAGED, True)   # 수동 표시(source='user')
            conn.commit()
            pst.sync_damaged_tag(conn, p["id"])   # error 없음
            conn.commit()
            tags = self.tags_of(p["sha256"])
            self.assertIn((DAMAGED, "user"), tags)
            self.assertIn(("고양이", "ai"), tags)
            # 자동(system) 행은 오류가 없어지면 지워지지만 수동(user) 행은 남습니다
            p2 = self.add_photo(error=ERR_IMG, tags=[(DAMAGED, "user")])
            conn.execute("UPDATE photos SET error = NULL WHERE id = ?", (p2["id"],))
            pst.sync_damaged_tag(conn, p2["id"])
            conn.commit()
            self.assertEqual(self.tags_of(p2["sha256"]), {(DAMAGED, "user")})
        finally:
            conn.close()

    def test_photo_index_analysis_hook_syncs_damaged_tag(self):
        p = self.add_photo()
        conn = self.fresh()
        try:
            pix._apply_photo_analysis(conn, p["id"], {"error": ERR_IMG, "format": "JPEG"})
            conn.commit()
            self.assertIn((DAMAGED, "system"), self.tags_of(p["sha256"]))
            # 다시 분석해 성공하면 error 가 지워지고 자동 태그도 빠집니다
            pix._apply_photo_analysis(conn, p["id"], {"width": 100, "format": "JPEG"})
            conn.commit()
            self.assertNotIn((DAMAGED, "system"), self.tags_of(p["sha256"]))
        finally:
            conn.close()

    def test_backfill_merges_aliases_marks_damaged_and_keeps_sang(self):
        err1 = self.add_photo(error=ERR_IMG)
        err2 = self.add_photo(error="OSError: truncated")
        ok = self.add_photo(tags=[("손상", "ai"), ("고양이", "ai")])
        sang2 = self.add_photo(tags=[("손상", "ai")])
        # legacy ai생성 user 6건 (그중 2건은 AI생성 ai 와 충돌)
        legacy_ai = []
        for i in range(6):
            tags = [("ai생성", "user")]
            if i < 2:
                tags.append((AI, "ai"))
            legacy_ai.append(self.add_photo(tags=tags))
        # legacy 라벨링금지 user 6건 (그중 1건은 정식 이름과 충돌)
        legacy_nl = []
        for i in range(6):
            tags = [("라벨링금지", "user")]
            if i == 0:
                tags.append((NOLABEL, "user"))
            legacy_nl.append(self.add_photo(tags=tags))

        conn = self.fresh()
        try:
            # dry-run 은 아무것도 바꾸지 않습니다
            dry = pst.backfill(conn, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["damaged_added"], 2)
            self.assertGreaterEqual(sum(dry["migrated"].values()), 12)
            self.assertEqual(self.tags_of(legacy_ai[5]["sha256"]), {("ai생성", "user")})
            self.assertNotIn((DAMAGED, "system"), self.tags_of(err1["sha256"]))

            stats = pst.backfill(conn, dry_run=False)
            conn.commit()
            self.assertEqual(stats["damaged_added"], 2)
            self.assertEqual(stats["migrated"].get("ai생성→AI생성"), 6)
            self.assertEqual(stats["migrated"].get("라벨링금지→인물라벨링금지"), 6)
            self.assertEqual(stats["merged_conflicts"], 3)
            self.assertTrue(stats["untouched_similar_tag"]["unchanged"])
            # 충돌 안전 병합: 정식 이름 행이 이미 있던 사진은 source 'user' 로 합쳐집니다
            self.assertEqual(self.tags_of(legacy_ai[0]["sha256"]), {(AI, "user")})
            self.assertEqual(self.tags_of(legacy_ai[5]["sha256"]), {(AI, "user")})
            self.assertEqual(self.tags_of(legacy_nl[0]["sha256"]), {(NOLABEL, "user")})
            self.assertEqual(self.tags_of(legacy_nl[5]["sha256"]), {(NOLABEL, "user")})
            # 예전 이름 행은 남지 않습니다
            self.assertFalse([t for t in self.tags_of(legacy_ai[1]["sha256"]) if t[0] == "ai생성"])
            self.assertFalse([t for t in self.tags_of(legacy_nl[1]["sha256"]) if t[0] == "라벨링금지"])
            # error 사진 2건에 파일손상(system)
            self.assertIn((DAMAGED, "system"), self.tags_of(err1["sha256"]))
            self.assertIn((DAMAGED, "system"), self.tags_of(err2["sha256"]))
            self.assertNotIn((DAMAGED, "system"), self.tags_of(ok["sha256"]))
            # '손상' AI 태그 17건 같은 기존 행은 건드리지 않습니다
            self.assertIn(("손상", "ai"), self.tags_of(ok["sha256"]))
            self.assertIn(("손상", "ai"), self.tags_of(sang2["sha256"]))
            sang = conn.execute("SELECT COUNT(*) FROM photo_tags WHERE tag = '손상' AND source = 'ai'").fetchone()[0]
            self.assertEqual(sang, 2)
            # 멱등: 두 번째 실행은 바꾸는 것이 없습니다
            again = pst.backfill(conn, dry_run=False)
            conn.commit()
            self.assertEqual(again["damaged_added"], 0)
            self.assertEqual(sum(again["migrated"].values()), 0)
            self.assertEqual(again["merged_conflicts"], 0)
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_backfill_date_uncertain_tags_estimate_notes_idempotent(self):
        noted = self.add_photo(media_type="video")
        noted2 = self.add_photo(media_type="video")
        user_kept = self.add_photo(tags=[(DATE_UNCERTAIN, "user")])
        alias_row = self.add_photo(tags=[("날짜미정확", "ai")])
        plain = self.add_photo()
        conn = self.fresh()
        try:
            for p, note in (
                (noted, "[추정 날짜] 폴더명 2304 = 2023년 4월로 추정해 2023-04-01로 설정 (정확한 촬영일 미상)"),
                (noted2, "메모\n[추정 날짜] 동영상 수정 시각 추정 (2019-08-15 04:31 KST → 2019-08-15)"),
                (user_kept, "[추정 날짜] 기존 사용자 태그"),
                (alias_row, "[추정 날짜] 별칭으로 붙어 있던 태그"),
            ):
                conn.execute("INSERT INTO photo_flags (sha256, note) VALUES (?, ?)", (p["sha256"], note))
            conn.commit()
            # dry-run 은 아무것도 바꾸지 않습니다
            dry = pst.backfill_date_uncertain(conn, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual((dry["matched"], dry["newly_tagged"], dry["already_tagged"], dry["kept_user"]),
                             (4, 2, 2, 1))
            self.assertEqual(self.tags_of(noted["sha256"]), set())
            stats = pst.backfill_date_uncertain(conn, dry_run=False)
            conn.commit()
            self.assertEqual((stats["matched"], stats["newly_tagged"], stats["already_tagged"], stats["kept_user"]),
                             (4, 2, 2, 1))
            self.assertEqual(self.tags_of(noted["sha256"]), {(DATE_UNCERTAIN, "system")})
            self.assertEqual(self.tags_of(noted2["sha256"]), {(DATE_UNCERTAIN, "system")})
            # 사람이 직접 붙인 '날짜미상' 은 user 그대로 둡니다
            self.assertEqual(self.tags_of(user_kept["sha256"]), {(DATE_UNCERTAIN, "user")})
            # 별칭 '날짜미정확' 행은 정식 이름 하나로 흡수됩니다
            self.assertEqual(self.tags_of(alias_row["sha256"]), {(DATE_UNCERTAIN, "system")})
            # '[추정 날짜]' 기록이 없는 사진은 건드리지 않습니다
            self.assertEqual(self.tags_of(plain["sha256"]), set())
            # 멱등
            again = pst.backfill_date_uncertain(conn, dry_run=False)
            conn.commit()
            self.assertEqual((again["newly_tagged"], again["already_tagged"]), (0, 4))
            # tag_date_uncertain: 별칭을 흡수하고, user 는 유지, 멱등
            p3 = self.add_photo(tags=[("날짜미정확", "user"), ("고양이", "ai")])
            res = pst.tag_date_uncertain(conn, p3["sha256"])
            conn.commit()
            self.assertFalse(res["added"])   # 별칭 행이 이미 있어 정식 이름으로 흡수만 합니다
            self.assertTrue(res["tagged"])
            self.assertEqual(self.tags_of(p3["sha256"]), {(DATE_UNCERTAIN, "user"), ("고양이", "ai")})
            self.assertFalse(pst.tag_date_uncertain(conn, p3["sha256"])["added"])
            p4 = self.add_photo()
            self.assertTrue(pst.tag_date_uncertain(conn, p4["sha256"])["added"])
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_legacy_no_label_alias_still_blocks_face_labeling(self):
        p = self.add_photo(tags=[("라벨링금지", "user")], cluster_id=7)
        conn = self.fresh()
        try:
            self.assertTrue(pf.photo_has_no_label_tag(conn, p["sha256"]))
            self.assertNotIn(p["id"], [r[0] for r in pf.scan_candidates(conn)])
            self.assertEqual(pf.face_stats(conn)["unassigned_count"], 0)
            self.assertTrue(pf.store_detected_faces(conn, p["sha256"], {"faces": []}).get("blocked"))
            # 정식 이름으로 바꾸면 예전 이름 행은 흡수됩니다
            res = pf.block_photo_labeling(conn, p["sha256"])
            self.assertEqual(res["tag"], NOLABEL)
            self.assertEqual({r[0] for r in conn.execute(
                "SELECT tag FROM photo_tags WHERE sha256 = ?", (p["sha256"],))}, {NOLABEL})
        finally:
            conn.close()


class SystemTagApiTest(unittest.TestCase):
    """API: 상세 system_tags · 원클릭 토글 · 정규화 · 필터 · 권한."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.users_db = Path(self.tmp.name) / "users.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        p_env = mock.patch.dict(os.environ, {"USERS_DB_PATH": str(self.users_db)})
        p_env.start()
        self.addCleanup(p_env.stop)
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)
        photos._invalidate_caches()

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def add_photo(self, *, error=None, tags=(), media_type="image", taken_at="2026-12-18T09:00:00",
                  cluster_id=None):
        self._n += 1
        sha = hashlib.sha256(f"system-tag-api-{self._n}".encode()).hexdigest()
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at, error) "
                "VALUES (?, 100, 'JPEG', ?, ?, ?, ?)",
                (sha, media_type, taken_at, pix.now_iso(), error)).lastrowid
            rel = f"{taken_at[:10]}/IMG_{pid}.JPG"
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, rel.rsplit("/", 1)[-1]))
            for tag, source in tags:
                conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             (sha, tag, source))
            if cluster_id is not None:
                now = pix.now_iso()
                conn.execute(
                    "INSERT INTO photo_faces (sha256, bbox_x, bbox_y, bbox_w, bbox_h, score, cluster_id, source, "
                    "created_at, updated_at) VALUES (?, 0.1, 0.1, 0.2, 0.2, 0.9, ?, 'auto', ?, ?)",
                    (sha, cluster_id, now, now))
            conn.commit()
            return {"id": int(pid), "sha256": sha}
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
                sess["role"] = "user"

    def call(self, method, path, **kw):
        return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def tags_of(self, sha):
        conn = pix.connect(self.db_path)
        try:
            return {(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        finally:
            conn.close()

    def ids_in_list(self, **params):
        from urllib.parse import urlencode
        q = ("?" + urlencode(params)) if params else ""
        resp = self.call("get", f"/api/photos{q}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        return {it["id"] for it in resp.get_json()["items"]}

    def test_detail_includes_four_system_tags_and_understands_legacy_alias(self):
        p = self.add_photo(error=ERR_IMG, tags=[(DAMAGED, "system"), (AI, "ai"), ("라벨링금지", "user")])
        self.make_admin(True)
        resp = self.call("get", f"/api/photos/{p['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        by_key = {it["key"]: it for it in data["system_tags"]}
        self.assertEqual([it["tag"] for it in data["system_tags"]],
                         [DAMAGED, AI, NOLABEL, RRN, DATE_UNCERTAIN, BARCODE, QR, COUPON, KAKAOTALK, KIDSNOTE])
        self.assertEqual((by_key["rrn"]["on"], by_key["rrn"]["source"]), (False, None))
        self.assertEqual((by_key["date_uncertain"]["on"], by_key["date_uncertain"]["source"]), (False, None))
        for key in ("barcode", "qr", "coupon", "kakaotalk", "kidsnote"):
            self.assertEqual((by_key[key]["on"], by_key[key]["source"]), (False, None))
        self.assertEqual((by_key["damaged"]["on"], by_key["damaged"]["source"]), (True, "system"))
        self.assertEqual((by_key["ai_generated"]["on"], by_key["ai_generated"]["source"]), (True, "ai"))
        # 예전 이름 '라벨링금지' 도 '인물라벨링금지' 가 켜진 것으로 봅니다
        self.assertEqual((by_key["no_face_label"]["on"], by_key["no_face_label"]["source"]), (True, "user"))

    def test_system_tag_toggle_requires_admin_and_valid_values(self):
        p = self.add_photo()
        # 비관리자: 403
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag", json={"tag": AI, "enabled": True})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        self.make_admin(True)
        # 정형 태그가 아니면 400 ('손상' 은 정형 태그가 아닙니다)
        for bad in ("손상", "여행", "", None):
            resp = self.call("post", f"/api/photos/{p['id']}/system-tag", json={"tag": bad, "enabled": True})
            self.assertEqual(resp.status_code, 400, bad)
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag", json={"tag": AI})
        self.assertEqual(resp.status_code, 400)

    def test_admin_toggle_ai_and_damaged_updates_db_and_filter(self):
        p = self.add_photo()
        self.make_admin(True)
        # 별칭 'ai 생성' 으로 켜도 정식 이름 'AI생성' 하나로 저장됩니다
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag", json={"tag": "ai 생성", "enabled": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["tag"], data["on"]), (AI, True))
        self.assertIn(AI, data["user_tags"])
        self.assertEqual(self.tags_of(p["sha256"]), {(AI, "user")})
        self.assertEqual({it["key"]: it["on"] for it in data["system_tags"]}["ai_generated"], True)
        # 끄기
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag", json={"tag": "ai생성", "enabled": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(p["sha256"]), set())

        # 파일손상 수동 표시: error 가 없는 사진도 has=error 필터·facets.error_count 에 들어갑니다
        ok = self.add_photo()
        err = self.add_photo(error=ERR_IMG)
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {err["id"]})
        resp = self.call("post", f"/api/photos/{ok['id']}/system-tag", json={"tag": "파일 손상", "enabled": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(self.tags_of(ok["sha256"]), {(DAMAGED, "user")})
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {ok["id"], err["id"]})
        facets = self.call("get", "/api/photos/facets").get_json()
        self.assertEqual(facets["error_count"], 2)
        # 끄면 수동 태그 삭제 → 다시 error 사진만
        resp = self.call("post", f"/api/photos/{ok['id']}/system-tag", json={"tag": DAMAGED, "enabled": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(ok["sha256"]), set())
        self.assertEqual(self.ids_in_list(has="error", per_page=100), {err["id"]})
        # AI 가 붙인 '손상' 태그는 필터에 섞이지 않습니다
        sang = self.add_photo(tags=[("손상", "ai")])
        self.assertNotIn(sang["id"], self.ids_in_list(has="error", per_page=100))

    def test_admin_toggle_no_face_label_blocks_and_unblocks_faces(self):
        p = self.add_photo(cluster_id=3)
        self.make_admin(True)
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag",
                         json={"tag": "라벨링금지", "enabled": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["tag"], data["on"]), (NOLABEL, True))
        self.assertTrue(data.get("blocked"))
        self.assertEqual(data.get("cleared"), 1)
        self.assertEqual(self.tags_of(p["sha256"]), {(NOLABEL, "user")})
        conn = pix.connect(self.db_path)
        try:
            row = conn.execute("SELECT cluster_id FROM photo_faces WHERE sha256 = ?", (p["sha256"],)).fetchone()
            self.assertIsNone(row[0])
        finally:
            conn.close()
        # 끄기: 태그 제거
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag",
                         json={"tag": NOLABEL, "enabled": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(p["sha256"]), set())
        self.assertFalse(resp.get_json()["system_tags"][2]["on"])

    def test_admin_toggle_date_uncertain_normalizes_alias(self):
        p = self.add_photo()
        self.make_admin(True)
        # 별칭 '날짜 미정확' 으로 켜도 정식 이름 '날짜미상' 하나로 저장됩니다
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag",
                         json={"tag": "날짜 미정확", "enabled": True})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual((data["tag"], data["on"]), (DATE_UNCERTAIN, True))
        self.assertEqual(self.tags_of(p["sha256"]), {(DATE_UNCERTAIN, "user")})
        self.assertEqual({it["key"]: it["on"] for it in data["system_tags"]}["date_uncertain"], True)
        # 끄기 (다른 별칭으로 불러도 정식 행이 지워집니다)
        resp = self.call("post", f"/api/photos/{p['id']}/system-tag",
                         json={"tag": "날짜추정", "enabled": False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(p["sha256"]), set())

    def test_notes_and_bulk_tags_normalize_aliases(self):
        p = self.add_photo(cluster_id=5)
        self.make_admin(True)
        resp = self.call("put", f"/api/photos/{p['id']}/notes",
                         json={"note": "", "tags": ["ai생성", "AI 생성", " #라벨링금지 ", "여행"], "links": []})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        # 별칭 중복은 정식 이름 하나로 합쳐집니다
        self.assertEqual(data["user_tags"], [AI, NOLABEL, "여행"])
        self.assertEqual(self.tags_of(p["sha256"]),
                         {(AI, "user"), (NOLABEL, "user"), ("여행", "user")})
        # 인물라벨링금지 태그가 붙어 이름 없는 얼굴이 미분류 그룹에서 빠집니다
        conn = pix.connect(self.db_path)
        try:
            self.assertIsNone(conn.execute("SELECT cluster_id FROM photo_faces WHERE sha256 = ?",
                                           (p["sha256"],)).fetchone()[0])
        finally:
            conn.close()
        # 일괄 태그: 별칭으로 붙여도 정식 이름, 별칭으로 떼도 정식 행이 지워집니다
        p2 = self.add_photo()
        resp = self.call("post", "/api/photos/bulk/tags",
                         json={"ids": [p2["id"]], "add": ["ai생성", "파일 손상"], "remove": []})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        self.assertEqual(self.tags_of(p2["sha256"]), {(AI, "user"), (DAMAGED, "user")})
        resp = self.call("post", "/api/photos/bulk/tags",
                         json={"ids": [p2["id"]], "add": [], "remove": ["ai 생성", "파일손상"]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.tags_of(p2["sha256"]), set())

    def test_tag_filter_accepts_canonical_and_legacy_alias_both_ways(self):
        p_new = self.add_photo(tags=[(NOLABEL, "user")], taken_at="2026-12-18T09:00:00")
        p_old = self.add_photo(tags=[("라벨링금지", "user")], taken_at="2026-12-18T10:00:00")
        p_ai = self.add_photo(tags=[(AI, "ai")], taken_at="2026-12-18T11:00:00")
        self.assertEqual(self.ids_in_list(tag="라벨링금지", per_page=100), {p_new["id"], p_old["id"]})
        self.assertEqual(self.ids_in_list(tag=NOLABEL, per_page=100), {p_new["id"], p_old["id"]})
        self.assertEqual(self.ids_in_list(tag="ai생성", per_page=100), {p_ai["id"]})
        self.assertEqual(self.ids_in_list(tag=AI, per_page=100), {p_ai["id"]})
        # 날짜미상: 정식 이름·별칭 어느 쪽으로 찾아도 같은 사진
        p_date = self.add_photo(tags=[(DATE_UNCERTAIN, "system")], taken_at="2026-12-18T12:00:00")
        self.assertEqual(self.ids_in_list(tag="날짜미정확", per_page=100), {p_date["id"]})
        self.assertEqual(self.ids_in_list(tag=DATE_UNCERTAIN, per_page=100), {p_date["id"]})


class FilenameSystemTagTest(unittest.TestCase):
    """파일 이름 기반 카톡사진·키즈노트: 자동 부착 · user 보존 · 백필 멱등 · index_file 연결."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._n = 0

    def fresh(self):
        return pix.connect(self.db_path)

    def add_photo(self, rel_path, *, missing=0, tags=()):
        self._n += 1
        sha = hashlib.sha256(f"filename-tag-{self._n}".encode()).hexdigest()
        conn = self.fresh()
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', '2016-04-25T10:41:22', ?)", (sha, pix.now_iso())).lastrowid
            name = rel_path.rsplit("/", 1)[-1]
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, rel_path, name, missing))
            for tag, source in tags:
                conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                             (sha, tag, source))
            conn.commit()
            return {"id": int(pid), "sha256": sha}
        finally:
            conn.close()

    def tags_of(self, sha):
        conn = self.fresh()
        try:
            return {(r[0], r[1]) for r in conn.execute(
                "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}
        finally:
            conn.close()

    def test_tag_filename_system_tag_attaches_idempotently_and_keeps_user(self):
        p = self.add_photo("2016/KakaoTalk_20160425_104122847.jpg")
        k = self.add_photo("2026/https___kids-i.kakaocdn.net_dn_oWQlv_btsSLrw0ecS_6oij2nI1ZBhGQ9x9S7pzO1_img.jpg")
        plain = self.add_photo("2015/20150925_100138.jpg")
        user_kept = self.add_photo("2016/kakaotalk_1404707634212.jpg", tags=[(KAKAOTALK, "user")])
        ai_up = self.add_photo("2026/1434865622435.jpeg", tags=[(KAKAOTALK, "ai")])
        conn = self.fresh()
        try:
            res = pst.tag_filename_system_tag(conn, p["sha256"], "KakaoTalk_20160425_104122847.jpg")
            conn.commit()
            self.assertEqual((res["tagged"], res["tag"], res["added"]), (True, KAKAOTALK, True))
            self.assertEqual(self.tags_of(p["sha256"]), {(KAKAOTALK, "system")})
            again = pst.tag_filename_system_tag(conn, p["sha256"], "KakaoTalk_20160425_104122847.jpg")
            self.assertEqual((again["tagged"], again["added"]), (True, False))
            self.assertEqual(pst.tag_filename_system_tag(conn, k["sha256"],
                                                        "https___kids-i.kakaocdn.net_dn_x_img.jpg")["tag"], KIDSNOTE)
            conn.commit()
            self.assertEqual(self.tags_of(k["sha256"]), {(KIDSNOTE, "system")})
            none = pst.tag_filename_system_tag(conn, plain["sha256"], "20150925_100138.jpg")
            self.assertEqual((none["tagged"], none["tag"]), (False, None))
            self.assertEqual(self.tags_of(plain["sha256"]), set())
            # 사람이 붙인 user 태그는 그대로 둡니다
            kept = pst.tag_filename_system_tag(conn, user_kept["sha256"], "kakaotalk_1404707634212.jpg")
            conn.commit()
            self.assertEqual((kept["kept_user"], kept["added"]), (True, False))
            self.assertEqual(self.tags_of(user_kept["sha256"]), {(KAKAOTALK, "user")})
            # ai 로만 있으면 system 으로 올립니다
            up = pst.tag_filename_system_tag(conn, ai_up["sha256"], "1434865622435.jpeg")
            conn.commit()
            self.assertEqual((up["upgraded"], up["added"]), (True, False))
            self.assertEqual(self.tags_of(ai_up["sha256"]), {(KAKAOTALK, "system")})
        finally:
            conn.close()

    def test_backfill_filename_system_tags_dry_run_idempotent_and_skips_missing(self):
        k1 = self.add_photo("2016/KakaoTalk_20160425_104122847.jpg")
        k2 = self.add_photo("2015/1434865622435.jpeg")
        kn = self.add_photo("2026/https___kids-i.kakaocdn.net_dn_oWQlv_btsSLrw0ecS_6oij2nI1ZBhGQ9x9S7pzO1_img.jpg")
        kn2 = self.add_photo("2026/https___up-kids-kage.kakao.com_dn_bfZt5i_dJMcadIkwt6_eWEJ9ItLxk0T796xDtV8s1_img.jpg")
        user_kept = self.add_photo("2016/kakaotalk_1404707634212.jpg", tags=[(KAKAOTALK, "user")])
        ai_up = self.add_photo("2026/https___up-kids-kage.kakao.com_dn_x_img.jpg", tags=[(KIDSNOTE, "ai")])
        plain = self.add_photo("2015/20150925_100138.jpg")
        missing = self.add_photo("2016/1434865622436.jpeg", missing=1)
        conn = self.fresh()
        try:
            dry = pst.backfill_filename_system_tags(conn, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["matched_photos"], 6)
            self.assertEqual((dry["by_tag"][KAKAOTALK]["matched"], dry["by_tag"][KIDSNOTE]["matched"]),
                             (3, 3))
            self.assertEqual((dry["newly_tagged"], dry["kept_user"], dry["upgraded"]), (4, 1, 1))
            self.assertEqual(self.tags_of(k1["sha256"]), set())
            self.assertEqual(self.tags_of(ai_up["sha256"]), {(KIDSNOTE, "ai")})

            stats = pst.backfill_filename_system_tags(conn, dry_run=False)
            conn.commit()
            self.assertEqual((stats["newly_tagged"], stats["already_tagged"], stats["upgraded"],
                              stats["kept_user"]), (4, 2, 1, 1))
            self.assertEqual(self.tags_of(k1["sha256"]), {(KAKAOTALK, "system")})
            self.assertEqual(self.tags_of(k2["sha256"]), {(KAKAOTALK, "system")})
            self.assertEqual(self.tags_of(kn["sha256"]), {(KIDSNOTE, "system")})
            self.assertEqual(self.tags_of(kn2["sha256"]), {(KIDSNOTE, "system")})
            self.assertEqual(self.tags_of(user_kept["sha256"]), {(KAKAOTALK, "user")})
            self.assertEqual(self.tags_of(ai_up["sha256"]), {(KIDSNOTE, "system")})
            self.assertEqual(self.tags_of(plain["sha256"]), set())
            self.assertEqual(self.tags_of(missing["sha256"]), set())
            self.assertEqual(sorted(stats["by_tag"][KAKAOTALK]["photo_ids"]),
                             sorted([k1["id"], k2["id"], user_kept["id"]]))
            self.assertEqual(sorted(stats["by_tag"][KIDSNOTE]["photo_ids"]),
                             sorted([kn["id"], kn2["id"], ai_up["id"]]))

            again = pst.backfill_filename_system_tags(conn, dry_run=False)
            conn.commit()
            self.assertEqual((again["newly_tagged"], again["upgraded"], again["kept_user"]), (0, 0, 1))
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_index_file_attaches_filename_system_tags_to_new_photos(self):
        from PIL import Image
        media_dir = self.root / "media"
        media_dir.mkdir()
        kakao = media_dir / "KakaoTalk_20160425_104122847.jpg"
        Image.new("RGB", (40, 30), (10, 20, 30)).save(kakao, "JPEG")
        kids = media_dir / "https___kids-i.kakaocdn.net_dn_oWQlv_btsSLrw0ecS_6oij2nI1ZBhGQ9x9S7pzO1_img.jpg"
        Image.new("RGB", (40, 30), (30, 20, 10)).save(kids, "JPEG")
        plain = media_dir / "20150925_100138.jpg"
        Image.new("RGB", (40, 30), (20, 30, 10)).save(plain, "JPEG")
        conn = pix.connect(self.db_path)
        try:
            p_kakao = pix.index_file(conn, {"fill_exif_dates": True}, {"name": "SSD"}, media_dir, 1, kakao)
            p_kids = pix.index_file(conn, {"fill_exif_dates": True}, {"name": "SSD"}, media_dir, 1, kids)
            p_plain = pix.index_file(conn, {"fill_exif_dates": True}, {"name": "SSD"}, media_dir, 1, plain)
            for pid, expected in ((p_kakao, {(KAKAOTALK, "system")}),
                                  (p_kids, {(KIDSNOTE, "system")}), (p_plain, set())):
                self.assertTrue(pid)
                sha = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()[0]
                self.assertEqual(self.tags_of(sha), expected)
        finally:
            conn.close()


class SystemTagTemplateTest(unittest.TestCase):
    """템플릿: 뷰어 시스템 태그 칩 · 테마 토큰 · 관리자 전용 토글 · 일반 사용자 읽기 전용."""

    def test_viewer_renders_system_tag_chips_next_to_error_notice(self):
        sys_fn = _fn("photoSystemTagsHtml")
        for needle in ("system_tags", "photoState.admin", "toggleViewerSystemTag(this)",
                       "system-tag-chip", "aria-pressed", "photoSystemTagsBox", "시스템 태그"):
            self.assertIn(needle, sys_fn, needle)
        # 일반 사용자는 켜진 태그만 읽기 전용 span 으로 봅니다
        self.assertIn("<span class=\"system-tag-chip is-on\"", sys_fn)
        toggle_fn = _fn("toggleViewerSystemTag")
        for needle in ("/api/photos/${id}/system-tag", "ensurePhotoAdmin", "adminSend",
                       "JSON.stringify({ tag, enabled: on })", "applyViewerSystemTags"):
            self.assertIn(needle, toggle_fn, needle)
        apply_fn = _fn("applyViewerSystemTags")
        for needle in ("system_tags", "photoState.viewerNotes", "photoNotesHtml", "photoAiHtml",
                       "loadViewerFaces", "인물라벨링금지"):
            self.assertIn(needle, apply_fn, needle)
        open_fn = _fn("openPhotoViewer")
        self.assertIn("photoErrorNoticeHtml(d) + photoSystemTagsHtml(d)", open_fn)
        # 열 정식 이름과 테마 토큰(라이트·다크 공용 변수)을 씁니다
        for name in (DAMAGED, AI, NOLABEL, RRN, DATE_UNCERTAIN, BARCODE, QR, COUPON, KAKAOTALK, KIDSNOTE):
            self.assertIn(name, TEMPLATE)
        for key in ("damaged", "ai_generated", "no_face_label", "rrn", "date_uncertain",
                    "barcode", "qr", "coupon", "kakaotalk", "kidsnote"):
            self.assertIn(key + ":", TEMPLATE)
        for name in (DAMAGED, BARCODE, QR, COUPON, DATE_UNCERTAIN, KAKAOTALK, KIDSNOTE):
            self.assertIn(f'.system-tag-chip[data-tag="{name}"].is-on', TEMPLATE)
        for token in ("var(--danger-soft)", "var(--danger-border)", "var(--accent-soft)",
                      "var(--warning-soft)", "var(--warning-border)", "var(--text-muted)"):
            self.assertIn(token, TEMPLATE)
        self.assertNotRegex(TEMPLATE, r"\.system-tag-chip[^\n]*#(?:[0-9a-fA-F]{3,6})\b")

    def test_existing_no_label_button_and_notes_remain(self):
        self.assertIn("facePreviewPhotoNoLabelBtn", TEMPLATE)
        self.assertIn("facePreviewPhotoNoLabel()", TEMPLATE)
        self.assertIn("인물라벨링금지", _fn("facePreviewPhotoNoLabel"))
        notes_fn = _fn("photoNotesHtml")
        self.assertIn("isSystemTagName", notes_fn)
        self.assertIn("isSystemTagName", _fn("photoAiHtml"))


if __name__ == "__main__":
    unittest.main()
