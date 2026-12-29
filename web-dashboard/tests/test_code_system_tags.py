#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏷️ 바코드·QR·쿠폰 시스템 태그 회귀 테스트

- 레지스트리: '바코드' · 'QR'(qr/qr코드/큐알) · '쿠폰' 정식 이름과 별칭 정규화.
- 쿠폰 문구: 강한 키워드·기간+단서·실제 코드+문구 조합은 통과, 일반 영수증·카드·간판·교환기는 차단.
- OpenCV: 합성 EAN-13 바코드·QR 이미지에서 실제 검출 성공, 흰 이미지·깨진 파일은 검출 안 함.
  디코드된 값(번호·URL)은 결과에 남기지 않습니다 (불리언만).
- zxing-cpp 보조 디코더: 1D(Code128 등)는 바코드 · QR/2D 는 QR 로 분류, cv2 실패를 구제,
  미설치·오류 시 OpenCV 단독 폴백 안전성, 원문 미반환.
- DB: source='system' 부여 · user 유지 · ai→system 승격 · 멱등 · 쿠폰 문구 dry-run 백필.
- 스캔: photo_code_scan 캐시 · 후보 선택 · scan_codes() · 새 사진 index_file 자동 태그.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_code_system_tags.py' -v
"""

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import photo_ai  # noqa: E402
import photo_index as pix  # noqa: E402
import photo_system_tags as pst  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BARCODE_PNG = FIXTURES / "barcode_ean13.png"
QR_PNG = FIXTURES / "qr_test.png"
TAG_BARCODE = "바코드"
TAG_QR = "QR"
TAG_COUPON = "쿠폰"

try:
    import cv2  # noqa: F401
    HAS_CV2 = True
except Exception:
    HAS_CV2 = False

try:
    import zxingcpp  # noqa: F401
    HAS_ZXING = True
except Exception:
    HAS_ZXING = False


def _sha(path):
    h = hashlib.sha256()
    h.update(Path(path).read_bytes())
    return h.hexdigest()


class CouponRuleTest(unittest.TestCase):
    def test_strong_keywords(self):
        for text in ("스타벅스 기프티콘", "모바일쿠폰 1매", "문화상품권 교환권", "주차 할인권",
                     "5만원 금액권", "무료쿠폰 증정", "교환처: 올리브영", "첫 이용 쿠폰"):
            self.assertTrue(pst.coupon_text_match(text), text)

    def test_period_and_code_combinations(self):
        self.assertTrue(pst.coupon_text_match("유효기간: 2027.01.25\n교환처: 스타벅스"))
        self.assertTrue(pst.coupon_text_match("사용기간 30일 / 무료 주차"))
        self.assertTrue(pst.coupon_text_match("유효기간 2027.01.25", has_barcode=True))
        self.assertTrue(pst.coupon_text_match("할인 10%", has_barcode=True))
        self.assertTrue(pst.coupon_text_match("스타벅스 아메리카노 교환", has_qr=True))

    def test_general_receipts_signs_and_card_screens_are_not_coupons(self):
        for text in (
            "2026-12-29 합계 12,000원 카드 결제 승인",
            "2023-06-15 14:32 합계 12,000원",
            "카드명, 잔액, 유효기간",
            "유통기한, 제품 정보",
            "신차교환 서비스 3년",
            "열 교환기 청소 방법",
            "기저귀교환대",
            "성남사랑상품권 1만원권 지급",
            "스타벅스, 카페라떼, Tall",
            "매주 월요일 할인입니다",
            "QR 코드, 상품 정보, 이벤트 안내문",
        ):
            self.assertFalse(pst.coupon_text_match(text), text)
        # 브랜드 이름 하나만으로는 실제 코드가 있어도 쿠폰이 아닙니다
        self.assertFalse(pst.coupon_text_match("스타벅스, 카페라떼, Tall", has_barcode=True))

    def test_visual_coupon_requires_coupon_text_and_code(self):
        self.assertTrue(pst.coupon_text_match("상품명: 아메리카노 R 2잔\n교환처: 투썸플레이스", has_barcode=True))
        self.assertFalse(pst.coupon_text_match("영수증 합계 12,000원", has_barcode=True))
        self.assertFalse(pst.coupon_text_match("QR 코드", has_qr=True))
        # 상품명이 있는 일반 예매 QR 화면도 쿠폰이 아닙니다
        self.assertFalse(pst.coupon_text_match(
            "예매번호, 예매자, 예약일시, 상품명, 이용 날짜, 좌석 정보, QR코드", has_qr=True))


class VisualDetectionTest(unittest.TestCase):
    def test_detect_codes_returns_only_boolean_flags(self):
        if not HAS_CV2:
            self.skipTest("cv2 없음")
        self.assertTrue(BARCODE_PNG.is_file(), BARCODE_PNG)
        self.assertTrue(QR_PNG.is_file(), QR_PNG)

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_synthetic_ean13_barcode_is_detected_without_storing_payload(self):
        res = pst.detect_codes_in_image(BARCODE_PNG)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["barcode"], res)
        self.assertFalse(res["qr"], res)
        # 디코드 원문(5901234123457)은 결과에 담지 않습니다
        self.assertNotIn("5901234123457", json.dumps(res, ensure_ascii=False))
        self.assertEqual(set(res), {"ok", "barcode", "qr", "error", "elapsed_ms"})

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_synthetic_qr_is_detected_without_storing_payload(self):
        res = pst.detect_codes_in_image(QR_PNG)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["qr"], res)
        self.assertFalse(res["barcode"], res)
        self.assertNotIn("TEST-QR-12345", json.dumps(res, ensure_ascii=False))

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_blank_and_corrupt_images_do_not_produce_codes(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            blank = Path(td) / "blank.png"
            Image.new("RGB", (320, 320), "white").save(blank)
            res = pst.detect_codes_in_image(blank)
            self.assertTrue(res["ok"], res)
            self.assertFalse(res["barcode"])
            self.assertFalse(res["qr"])
            broken = Path(td) / "broken.jpg"
            broken.write_bytes(b"not an image")
            bad = pst.detect_codes_in_image(broken)
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["error"])
            self.assertFalse(bad["barcode"])
            self.assertFalse(bad["qr"])


class ZxingFallbackTest(unittest.TestCase):
    class _FakeFormat:
        def __init__(self, name=None, text=None):
            self.name = name
            self._text = text or ""

        def __str__(self):
            return self._text

    class _FakeBarcode:
        def __init__(self, fmt, text="", valid=True, raw=b""):
            self.format = fmt
            self.text = text
            self.valid = valid
            self.bytes = raw

    class _FakeZxing:
        def __init__(self, items=None, exc=None):
            self.items = items or []
            self.exc = exc
            self.calls = 0

        def read_barcodes(self, image):
            self.calls += 1
            if self.exc:
                raise self.exc
            return self.items

    def test_zxing_format_kind_maps_linear_to_barcode_and_2d_to_qr(self):
        for name in ("Code128", "Code39", "Code93", "ITF", "ITF14", "Codabar",
                     "EAN13", "EAN8", "UPCA", "UPCE", "DataBar", "DataBarExp"):
            self.assertEqual(pst._zxing_format_kind(self._FakeFormat(name)), "barcode", name)
        for name in ("QRCode", "QRCodeModel1", "QRCodeModel2", "MicroQRCode", "RMQRCode",
                     "DataMatrix", "Aztec", "PDF417", "MaxiCode"):
            self.assertEqual(pst._zxing_format_kind(self._FakeFormat(name)), "qr", name)
        self.assertIsNone(pst._zxing_format_kind(self._FakeFormat("NONE")))
        self.assertIsNone(pst._zxing_format_kind(None))

        class _StrFormat:
            def __str__(self):
                return "BarcodeFormat.Code128"

        self.assertEqual(pst._zxing_format_kind(_StrFormat()), "barcode")

    def test_zxing_detect_returns_only_boolean_flags(self):
        secret = "SECRET-NUMBER-99887766"
        fake = self._FakeZxing([self._FakeBarcode(self._FakeFormat("Code128"), text=secret)])
        with mock.patch.object(pst, "_zxing_load", return_value=fake):
            res = pst._zxing_detect("dummy-image")
        self.assertEqual(res, (True, False))
        self.assertNotIn(secret, repr(res))

        fake = self._FakeZxing([self._FakeBarcode(self._FakeFormat("QRCode"), text="https://secret.example")])
        with mock.patch.object(pst, "_zxing_load", return_value=fake):
            self.assertEqual(pst._zxing_detect("dummy"), (False, True))

        # 체크섬 무효(valid=False) · 빈 내용은 세지 않습니다
        fake = self._FakeZxing([
            self._FakeBarcode(self._FakeFormat("Code128"), text="1234", valid=False),
            self._FakeBarcode(self._FakeFormat("QRCode"), text="", raw=b""),
        ])
        with mock.patch.object(pst, "_zxing_load", return_value=fake):
            self.assertEqual(pst._zxing_detect("dummy"), (False, False))

        # read_barcodes 예외 · 모듈 없음도 조용히 (False, False)
        fake = self._FakeZxing(exc=RuntimeError("boom"))
        with mock.patch.object(pst, "_zxing_load", return_value=fake):
            self.assertEqual(pst._zxing_detect("dummy"), (False, False))
        with mock.patch.object(pst, "_zxing_load", return_value=None):
            self.assertEqual(pst._zxing_detect("dummy"), (False, False))

    def test_zxing_load_returns_none_when_not_installed(self):
        with mock.patch.dict(sys.modules, {"zxingcpp": None}):
            self.assertIsNone(pst._zxing_load())

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_zxing_payload_is_never_put_into_detect_result(self):
        from PIL import Image
        secret = "SECRET-BARCODE-5566778899"
        fake = self._FakeZxing([self._FakeBarcode(self._FakeFormat("Code128"), text=secret)])
        with tempfile.TemporaryDirectory() as td:
            blank = Path(td) / "blank.png"
            Image.new("RGB", (320, 320), "white").save(blank)
            with mock.patch.object(pst, "_zxing_load", return_value=fake):
                res = pst.detect_codes_in_image(blank)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["barcode"], res)
        self.assertFalse(res["qr"], res)
        self.assertNotIn(secret, json.dumps(res, ensure_ascii=False))
        self.assertEqual(set(res), {"ok", "barcode", "qr", "error", "elapsed_ms"})

    @unittest.skipUnless(HAS_CV2 and HAS_ZXING, "cv2/zxingcpp 없음")
    def test_real_zxing_detects_what_opencv_mock_fails_to_decode(self):
        with mock.patch.object(pst, "_barcode_decoded", return_value=False), \
             mock.patch.object(pst, "_qr_decoded", return_value=False):
            bc = pst.detect_codes_in_image(BARCODE_PNG)
            qr = pst.detect_codes_in_image(QR_PNG)
        self.assertTrue(bc["ok"], bc)
        self.assertTrue(bc["barcode"], bc)
        self.assertFalse(bc["qr"], bc)
        self.assertTrue(qr["ok"], qr)
        self.assertTrue(qr["qr"], qr)
        self.assertFalse(qr["barcode"], qr)

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_missing_zxing_falls_back_to_opencv(self):
        with mock.patch.object(pst, "_zxing_load", return_value=None):
            bc = pst.detect_codes_in_image(BARCODE_PNG)
            qr = pst.detect_codes_in_image(QR_PNG)
        self.assertTrue(bc["ok"], bc)
        self.assertTrue(bc["barcode"], bc)
        self.assertTrue(qr["ok"], qr)
        self.assertTrue(qr["qr"], qr)

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_when_zxing_finds_nothing_opencv_is_still_consulted(self):
        with mock.patch.object(pst, "_zxing_detect", return_value=(False, False)), \
             mock.patch.object(pst, "_barcode_decoded", return_value=True) as mb, \
             mock.patch.object(pst, "_qr_decoded", return_value=True) as mq:
            res = pst.detect_codes_in_image(BARCODE_PNG)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["barcode"], res)
        self.assertTrue(res["qr"], res)
        self.assertEqual(mb.call_count, 1)
        self.assertEqual(mq.call_count, 1)


class CodeTagDbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self._n = 0

    def add_photo(self, *, text=None, caption=None, tags=()):
        self._n += 1
        sha = hashlib.sha256(f"code-tag-{self._n}".encode()).hexdigest()
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
            "VALUES (?, 100, 'JPEG', 'image', '2026-12-18T09:00:00', ?)",
            (sha, pix.now_iso())).lastrowid
        rel = f"2026-12-18/IMG_{pid}.JPG"
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
            (pid, rel, rel.rsplit("/", 1)[-1]))
        for tag, source in tags:
            self.conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                              (sha, tag, source))
        if text is not None or caption is not None:
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, caption, text_in_image, raw, analyzed_at) "
                "VALUES (?, 'vision', ?, ?, '{}', ?)",
                (sha, caption, text, pix.now_iso()))
        self.conn.commit()
        return {"id": int(pid), "sha256": sha}

    def tags_of(self, sha):
        return {(r[0], r[1]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}

    def test_tag_visual_codes_system_user_ai_idempotent(self):
        p = self.add_photo()
        res = pst.tag_visual_codes_for_sha(
            self.conn, p["sha256"], True, True,
            "스타벅스 아메리카노 교환처: 스타벅스 유효기간: 2027.01.25", commit=True)
        self.assertTrue(res["barcode"]["added"])
        self.assertTrue(res["qr"]["added"])
        self.assertTrue(res["coupon"]["added"])
        self.assertEqual(self.tags_of(p["sha256"]),
                         {(TAG_BARCODE, "system"), (TAG_QR, "system"), (TAG_COUPON, "system")})
        again = pst.tag_visual_codes_for_sha(
            self.conn, p["sha256"], True, True, "할인 쿠폰", commit=True)
        self.assertFalse(again["barcode"]["added"])
        self.assertFalse(again["coupon"]["added"])
        self.assertFalse(again["coupon"]["upgraded"])
        self.assertEqual(len(self.tags_of(p["sha256"])), 3)

        user_p = self.add_photo(tags=[(TAG_COUPON, "user")])
        pst.tag_visual_codes_for_sha(self.conn, user_p["sha256"], False, False, "쿠폰", commit=True)
        self.assertEqual(self.tags_of(user_p["sha256"]), {(TAG_COUPON, "user")})
        ai_p = self.add_photo(tags=[(TAG_BARCODE, "ai")])
        up = pst.tag_visual_codes_for_sha(self.conn, ai_p["sha256"], True, False, "", commit=True)
        self.assertTrue(up["barcode"]["upgraded"])
        self.assertEqual(self.tags_of(ai_p["sha256"]), {(TAG_BARCODE, "system")})

        user_p = self.add_photo(tags=[(TAG_BARCODE, "user")])
        kept = pst.tag_visual_codes_for_sha(self.conn, user_p["sha256"], True, False, "", commit=True)
        self.assertTrue(kept["barcode"]["kept_user"])
        self.assertEqual(self.tags_of(user_p["sha256"]), {(TAG_BARCODE, "user")})

    def test_backfill_coupon_text_dry_run_apply_idempotent(self):
        hit = self.add_photo(text="할인 쿠폰")
        period = self.add_photo(text="유효기간: 2027.01.25\n교환처: 스타벅스")
        receipt = self.add_photo(text="2026-12-29 합계 12,000원 카드 결제 승인")
        card = self.add_photo(text="카드명, 잔액, 유효기간")
        sign = self.add_photo(text="성남사랑상품권 1만원권 지급")
        user_p = self.add_photo(text="기프티콘", tags=[(TAG_COUPON, "user")])
        manifest = Path(self.tmp.name) / "coupon_manifest.json"

        dry = pst.backfill_coupon_text(self.conn, dry_run=True, manifest_path=manifest)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["matched"], 3)
        self.assertEqual((dry["newly_tagged"], dry["already_tagged"], dry["kept_user"]), (2, 1, 1))
        self.assertEqual(dry["photo_ids"], sorted([hit["id"], period["id"], user_p["id"]]))
        self.assertEqual(self.tags_of(hit["sha256"]), set())
        self.assertNotIn("할인 쿠폰", manifest.read_text(encoding="utf-8"))

        stats = pst.backfill_coupon_text(self.conn, dry_run=False, manifest_path=manifest)
        self.assertEqual((stats["matched"], stats["newly_tagged"], stats["already_tagged"]), (3, 2, 1))
        self.assertIn((TAG_COUPON, "system"), self.tags_of(hit["sha256"]))
        self.assertIn((TAG_COUPON, "system"), self.tags_of(period["sha256"]))
        for p in (receipt, card, sign):
            self.assertNotIn(TAG_COUPON, {t for t, _ in self.tags_of(p["sha256"])})
        self.assertEqual(self.tags_of(user_p["sha256"]), {(TAG_COUPON, "user")})
        again = pst.backfill_coupon_text(self.conn, dry_run=False)
        self.assertEqual((again["matched"], again["newly_tagged"], again["already_tagged"]), (3, 0, 3))
        self.assertEqual(self.conn.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_coupon_from_photo_ai_uses_code_cache_and_save_result_tags(self):
        p = self.add_photo()
        pst.save_code_scan_result(self.conn, p["sha256"], True, False, commit=True)
        # 코드가 있어도 브랜드 이름만으로는 쿠폰이 아닙니다
        res = pst.tag_coupon_from_photo_ai(self.conn, p["sha256"], "스타벅스, 카페라떼, Tall")
        self.assertFalse(res["tagged"])
        # 실제 바코드 검출 + 할인 문구 → 쿠폰
        res = pst.tag_coupon_from_photo_ai(self.conn, p["sha256"], "할인 10%", commit=True)
        self.assertTrue(res["added"])
        self.assertIn((TAG_COUPON, "system"), self.tags_of(p["sha256"]))

        saved = self.add_photo()
        photo_ai.save_result(self.conn, saved["sha256"], "vision", {
            "caption": "모바일 쿠폰 화면", "text": "모바일쿠폰 스타벅스 아메리카노",
            "raw": "{}", "tags": [], "sensitive": False}, photo_id=saved["id"])
        self.assertIn((TAG_COUPON, "system"), self.tags_of(saved["sha256"]))
        plain = self.add_photo()
        photo_ai.save_result(self.conn, plain["sha256"], "vision", {
            "caption": "영수증", "text": "2026-12-29 합계 12,000원 카드 결제",
            "raw": "{}", "tags": [], "sensitive": False}, photo_id=plain["id"])
        self.assertNotIn(TAG_COUPON, {t for t, _ in self.tags_of(plain["sha256"])})


class ScanCodesIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "media"
        self.root.mkdir()
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        self.conn = pix.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        self.conn.commit()
        self.cfg = {
            "media": [{"name": "SSD", "path": str(self.root), "fs_uuid": "", "fs_type": "ext4", "label": "SSD"}],
            "extensions": pix.DEFAULT_EXTENSIONS,
            "fill_exif_dates": False,
            "code_scan": {"enabled": True, "max_dim": 1600, "after_scan_limit": 10, "after_scan_budget_seconds": 30},
        }

    def add_media_photo(self, src, name, *, text=None):
        dest = self.root / name
        shutil.copyfile(src, dest)
        sha = _sha(dest)
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, first_indexed_at) "
            "VALUES (?, ?, 'PNG', 'image', 330, 330, ?)", (sha, dest.stat().st_size, pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, missing) "
            "VALUES (?, 1, ?, ?, '.png', 0)", (pid, name, name))
        if text is not None:
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, text_in_image, raw, analyzed_at) VALUES (?, 'vision', ?, '{}', ?)",
                (sha, text, pix.now_iso()))
        self.conn.commit()
        return {"id": int(pid), "sha256": sha, "path": dest}

    def tags_of(self, sha):
        return {(r[0], r[1]) for r in self.conn.execute(
            "SELECT tag, source FROM photo_tags WHERE sha256 = ?", (sha,))}

    def add_big_media_photo(self, name, *, tags=(), text=None):
        """우선순위 테스트용 — 큰(>1600) JPG 한 장을 매체 폴더에 넣고 DB 에 등록합니다."""
        from PIL import Image
        dest = self.root / name
        seed = sum(name.encode("utf-8"))
        Image.new("RGB", (3000, 2000), ((seed * 7) % 256, (seed * 13) % 256, (seed * 29) % 256)).save(dest)
        sha = _sha(dest)
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, first_indexed_at) "
            "VALUES (?, ?, 'JPEG', 'image', 3000, 2000, ?)", (sha, dest.stat().st_size, pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, missing) "
            "VALUES (?, 1, ?, ?, '.jpg', 0)", (pid, name, name))
        for tag, source in tags:
            self.conn.execute("INSERT OR IGNORE INTO photo_tags (sha256, tag, source) VALUES (?, ?, ?)",
                              (sha, tag, source))
        if text is not None:
            self.conn.execute(
                "INSERT INTO photo_ai (sha256, model, text_in_image, raw, analyzed_at) VALUES (?, 'vision', ?, '{}', ?)",
                (sha, text, pix.now_iso()))
        self.conn.commit()
        return {"id": int(pid), "sha256": sha}

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_scan_codes_tags_barcode_qr_coupon_and_caches(self):
        bc = self.add_media_photo(BARCODE_PNG, "barcode.png",
                                  text="교환처: 스타벅스 유효기간: 2027.01.25")
        qr = self.add_media_photo(QR_PNG, "qr.png", text="QR 코드, 상품 정보")
        with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.root}):
            stats = pix.scan_codes(self.conn, self.cfg, quiet=True)
        self.assertEqual(stats["scanned"], 2)
        self.assertEqual(stats["barcode_detected"], 1)
        self.assertEqual(stats["qr_detected"], 1)
        self.assertEqual(stats["code_photos"], 2)
        self.assertTrue({(TAG_BARCODE, "system"), (TAG_COUPON, "system")} <= self.tags_of(bc["sha256"]))
        self.assertNotIn(TAG_QR, {t for t, _ in self.tags_of(bc["sha256"])})
        self.assertIn((TAG_QR, "system"), self.tags_of(qr["sha256"]))
        self.assertNotIn(TAG_COUPON, {t for t, _ in self.tags_of(qr["sha256"])})
        cache = self.conn.execute(
            "SELECT status, barcode, qr FROM photo_code_scan WHERE sha256 = ?", (bc["sha256"],)).fetchone()
        self.assertEqual(tuple(cache), ("ok", 1, 0))
        # 두 번째 실행은 캐시 덕분에 같은 사진을 다시 열지 않습니다
        with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.root}):
            again = pix.scan_codes(self.conn, self.cfg, quiet=True)
        self.assertEqual(again["scanned"], 0)

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_scan_codes_dry_run_does_not_write_tags_or_cache(self):
        bc = self.add_media_photo(BARCODE_PNG, "barcode.png")
        with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.root}):
            stats = pix.scan_codes(self.conn, self.cfg, dry_run=True, quiet=True)
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["barcode_detected"], 1)
        self.assertEqual(self.tags_of(bc["sha256"]), set())
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM photo_code_scan WHERE sha256 = ?", (bc["sha256"],)).fetchone())

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_priority_order_puts_png_and_coupon_candidates_before_recent_photos(self):
        # 최신이지만 큰 JPG 한 장을 먼저 넣고, 오래된 PNG 를 나중에 넣어도 PNG 가 먼저 뽑혀야 합니다.
        big = self.root / "recent.jpg"
        from PIL import Image
        Image.new("RGB", (3000, 2000), "gray").save(big)
        sha = _sha(big)
        pid = self.conn.execute(
            "INSERT INTO photos (sha256, size_bytes, format, media_type, width, height, first_indexed_at) "
            "VALUES (?, ?, 'JPEG', 'image', 3000, 2000, ?)", (sha, big.stat().st_size, pix.now_iso())).lastrowid
        self.conn.execute(
            "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, extension, missing) "
            "VALUES (?, 1, 'recent.jpg', 'recent.jpg', '.jpg', 0)", (pid,))
        png = self.add_media_photo(BARCODE_PNG, "old.png")
        self.conn.commit()
        rows = pix._code_scan_candidates(self.conn, self.cfg, {"SSD": self.root}, prioritize=True)
        self.assertEqual(rows[0]["sha256"], png["sha256"])

    @unittest.skipUnless(HAS_CV2, "cv2 없음")
    def test_index_file_auto_tags_new_barcode_photo(self):
        dest = self.root / "new_barcode.png"
        shutil.copyfile(BARCODE_PNG, dest)
        m = {"name": "SSD", "path": str(self.root)}
        pid = pix.index_file(self.conn, self.cfg, m, self.root, 1, dest,
                             stats=None, actor="테스트")
        self.assertIsNotNone(pid)
        row = self.conn.execute("SELECT sha256 FROM photos WHERE id = ?", (pid,)).fetchone()
        self.assertIn((TAG_BARCODE, "system"), self.tags_of(row[0]))
        cache = self.conn.execute("SELECT status, barcode FROM photo_code_scan WHERE sha256 = ?", (row[0],)).fetchone()
        self.assertEqual(tuple(cache), ("ok", 1))

    def test_priority_order_puts_member_card_tags_and_ocr_before_png(self):
        # 최신 큰 JPG 들 사이에서도 회원증·바코드·쿠폰·기프티콘·QR 태그(사용자·AI)와 OCR 글 사진이 먼저 뽑힙니다.
        self.add_big_media_photo("plain.jpg")
        png = self.add_media_photo(BARCODE_PNG, "old.png")
        member = self.add_big_media_photo("member.jpg", tags=[("도서관회원증", "user")])
        ocr = self.add_big_media_photo("ocr.jpg", text="안양시립도서관 모바일 회원증")
        ai_tag = self.add_big_media_photo("aitag.jpg", tags=[("바코드", "ai")])
        coupon = self.add_big_media_photo("coupon.jpg", tags=[("쿠폰", "user")])
        rows = pix._code_scan_candidates(self.conn, self.cfg, {"SSD": self.root}, prioritize=True)
        first = [r["sha256"] for r in rows[:4]]
        self.assertEqual(set(first), {member["sha256"], ocr["sha256"], ai_tag["sha256"], coupon["sha256"]})
        self.assertEqual(rows[4]["sha256"], png["sha256"])

    def test_version_1_cache_is_ignored_after_version_bump(self):
        self.assertEqual(pst.CODE_SCAN_VERSION, 2)
        bc = self.add_media_photo(BARCODE_PNG, "old_v1.png")
        pst.save_code_scan_result(self.conn, bc["sha256"], False, False, version=1, commit=True)
        rows = pix._code_scan_candidates(self.conn, self.cfg, {"SSD": self.root}, prioritize=True)
        self.assertIn(bc["sha256"], [r["sha256"] for r in rows])
        pst.save_code_scan_result(self.conn, bc["sha256"], True, False, commit=True)  # version 2
        rows2 = pix._code_scan_candidates(self.conn, self.cfg, {"SSD": self.root}, prioritize=True)
        self.assertNotIn(bc["sha256"], [r["sha256"] for r in rows2])
        rows3 = pix._code_scan_candidates(self.conn, self.cfg, {"SSD": self.root},
                                          prioritize=True, recheck=True)
        self.assertIn(bc["sha256"], [r["sha256"] for r in rows3])

    @unittest.skipUnless(HAS_CV2 and HAS_ZXING, "cv2/zxingcpp 없음")
    def test_scan_codes_v2_tags_zxing_detection_and_records_version(self):
        bc = self.add_media_photo(BARCODE_PNG, "libcard.png")
        with mock.patch.object(pix, "_connected_roots", return_value={"SSD": self.root}), \
             mock.patch.object(pst, "_barcode_decoded", return_value=False), \
             mock.patch.object(pst, "_qr_decoded", return_value=False):
            stats = pix.scan_codes(self.conn, self.cfg, quiet=True)
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["barcode_detected"], 1)
        self.assertIn((TAG_BARCODE, "system"), self.tags_of(bc["sha256"]))
        row = self.conn.execute(
            "SELECT version, status, barcode, qr FROM photo_code_scan WHERE sha256 = ?",
            (bc["sha256"],)).fetchone()
        self.assertEqual(tuple(row), (pst.CODE_SCAN_VERSION, "ok", 1, 0))


if __name__ == "__main__":
    unittest.main()
