#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📅 촬영일 없는 사진 — AI 텍스트·파일명 기반 날짜 후보 추출·미리보기·일괄 반영 회귀 테스트

- tools/photo_index.py 추출 헬퍼:
  YYYY-MM-DD · YYYY.MM.DD · YYYY/MM/DD · YYYY년 M월 D일(높음), 'YY MM DD · 'YY.MM.DD · YY-MM-DD(보통),
  파일명·폴더명의 YYYYMMDD(높음, allow_compact). 2000-01-01 ~ 오늘 범위 밖(미래·옛날)·잘못된 달력 날짜·
  주민번호/전화번호 안의 숫자는 제외합니다.
  우선순위: text_in_image → caption → filename → folder, caption 은 보통 신뢰도.
- GET  /api/photos/date-candidates (관리자 전용; 비로그인 401, 비관리자 403):
  missing=0 · media_type='image' · taken_at 비어 있는 사진만 대상(EXIF 촬영일 있는 사진·동영상 제외),
  source 필터·limit, 후보 목록(photo_id, file_name, rel_path, candidate_date, source, snippet, confidence, thumb_url…).
- POST /api/photos/date-candidates/apply (관리자 전용): 체크한 [{photo_id, date}]만 taken_at 반영,
  photo_history 에 date_changed 기록(AI 텍스트/파일명 날짜 후보 반영 (<source>: <date>)).
  이미 촬영일이 있는 사진은 덮어쓰지 않고 건너뜁니다. 미래·잘못된 날짜는 400.
- dashboard.html: 설정 → 🛠 사진 관리 → 사진 스캔 · 날짜 보정 카드 안의 📅 사진 속 텍스트 날짜 후보 찾기 섹션(관리자 전용 HTML).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_date_candidates.py' -v
"""

import hashlib
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import _login_helper  # noqa: E402,F401
import photo_index as pix  # noqa: E402
import photos  # noqa: E402
import users  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 23, 9, 0, tzinfo=KST)
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


def _dates(text, **kw):
    return [c["candidate_date"] for c in pix.extract_date_candidates_from_text(text, now=NOW, **kw)]


# ---------------------------------------------------------------- 1. 날짜 추출

class DateExtractionTest(unittest.TestCase):
    def test_full_date_formats(self):
        cases = {
            "2023-06-15": "2023-06-15",
            "촬영일 2023.06.15 14:32": "2023-06-15",
            "2023/6/5": "2023-06-05",
            "2023년 6월 15일 공원": "2023-06-15",
            "2000-01-01": "2000-01-01",
            "2026-12-23": "2026-12-23",     # 오늘은 허용
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                cands = pix.extract_date_candidates_from_text(text, now=NOW)
                self.assertTrue(cands, text)
                self.assertEqual(cands[0]["candidate_date"], expected)
                self.assertEqual(cands[0]["confidence"], "높음")

    def test_short_two_digit_year_requires_clear_separator(self):
        for text in ("'23 06 15", "'23.06.15", "'23-06-15", "23.06.15", "23-06-15", "23/06/15"):
            with self.subTest(text=text):
                cands = pix.extract_date_candidates_from_text(text, now=NOW)
                self.assertEqual([c["candidate_date"] for c in cands], ["2023-06-15"], text)
                self.assertEqual(cands[0]["confidence"], "보통")
        # 구분자 없는 230615 는 짧은 연도 패턴으로 읽지 않습니다
        self.assertEqual(_dates("230615_foo.jpg"), [])

    def test_compact_yymmdd_only_for_filename_or_folder(self):
        self.assertEqual(_dates("20230615_123456.jpg", allow_compact=True), ["2023-06-15"])
        self.assertEqual(_dates("IMG_20230615", allow_compact=True), ["2023-06-15"])
        self.assertEqual(pix.extract_date_candidates_from_text("20230615_123456.jpg", now=NOW,
                                                                allow_compact=True)[0]["confidence"], "높음")
        self.assertEqual(_dates("20230615_123456.jpg"), [])   # 글(사진 속 글자·설명)에는 YYYYMMDD 를 쓰지 않습니다

    def test_rejects_future_invalid_and_old_dates(self):
        rejected = [
            "2026-12-24",        # 내일 — 미래
            "2099-01-01",        # 미래
            "1999-12-31",        # 2000-01-01 이전
            "2023-02-30",        # 달력에 없는 날짜
            "2023-13-01",        # 13월
            "2023-00-10",        # 0월
            "2023-06-00",        # 0일
            "20230230",          # 잘못된 YYYYMMDD
            "'99 01 01",         # 2099년 — 미래
        ]
        for text in rejected:
            with self.subTest(text=text):
                self.assertEqual(_dates(text, allow_compact=True), [], text)

    def test_excludes_numbers_inside_resident_and_phone_patterns(self):
        for text in ("주민번호 900101-1234567", "전화 010-1234-5678", "02-23-06-15", "1.23.06.15",
                     "900101-1234567", "010-1234-5678"):
            with self.subTest(text=text):
                self.assertEqual(_dates(text), [], text)
        # 날짜와 전화번호가 함께 있으면 날짜만 찾습니다
        cands = pix.extract_date_candidates_from_text("문의 010-1234-5678 / 촬영 2023.06.15", now=NOW)
        self.assertEqual([c["candidate_date"] for c in cands], ["2023-06-15"])

    def test_full_date_inside_datetime_is_not_duplicated_by_short_pattern(self):
        cands = pix.extract_date_candidates_from_text("2023-06-15 14:30:00", now=NOW)
        self.assertEqual([(c["candidate_date"], c["confidence"]) for c in cands], [("2023-06-15", "높음")])

    def test_priority_and_confidence_between_sources(self):
        cand = pix.pick_date_candidate({
            "text_in_image": "2022.01.02",
            "caption": "2021년 3월 4일의 사진",
            "filename": ["20230615_1.jpg"],
            "folder": ["2020/2019-05-06"],
        }, now=NOW)
        self.assertEqual((cand["candidate_date"], cand["source"], cand["confidence"]),
                         ("2022-01-02", "text_in_image", "높음"))
        self.assertEqual(cand["source_label"], "사진 속 글자")

        # caption 은 전체 날짜라도 설명 기반이라 보통
        cand = pix.pick_date_candidate({"caption": "2021년 3월 4일 공원", "filename": ["20230615_1.jpg"]}, now=NOW)
        self.assertEqual((cand["candidate_date"], cand["source"], cand["confidence"]),
                         ("2021-03-04", "caption", "보통"))
        self.assertEqual(cand["source_label"], "AI 설명")

        cand = pix.pick_date_candidate({"caption": "날짜 없음", "filename": ["20210918_123456.jpg"],
                                        "folder": ["2020-03-05 여행"]}, now=NOW)
        self.assertEqual((cand["candidate_date"], cand["source"], cand["confidence"], cand["source_label"]),
                         ("2021-09-18", "filename", "높음", "파일명"))

        cand = pix.pick_date_candidate({"filename": ["IMG_0001.jpg"], "folder": ["2020-03-05 여행"]}, now=NOW)
        self.assertEqual((cand["candidate_date"], cand["source"], cand["confidence"], cand["source_label"]),
                         ("2020-03-05", "folder", "높음", "폴더명"))
        self.assertIsNone(pix.pick_date_candidate({"text_in_image": "날짜 없음", "filename": ["a.jpg"]}, now=NOW))


# ---------------------------------------------------------------- 2. API

class DateCandidatesApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.users_db = Path(self.tmp.name) / "users.db"
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        p = mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1", "USERS_DB_PATH": str(self.users_db)})
        p.start()
        self.addCleanup(p.stop)
        self.client = dashboard_app.app.test_client()
        p2 = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p2.start()
        self.addCleanup(p2.stop)
        users.create_user("boss", "boss-pw-123", role="admin", db_path=self.users_db)
        users.create_user("viewer", "viewer-pw-123", role="user", db_path=self.users_db)
        self._n = 0

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        return conn, {"media": [], "db_path": self.db_path}

    def call(self, method, path, **kw):
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        return getattr(self.client, method)(path, **kw)

    def login(self, username, password):
        resp = self.call("post", "/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])

    def logout(self):
        self.call("post", "/api/auth/logout")
        with self.client.session_transaction() as sess:
            sess.clear()

    def add_photo(self, *, taken_at=None, media_type="image", missing=0, file_name=None, rel_path=None,
                  text_in_image=None, caption=None):
        self._n += 1
        sha = hashlib.sha256(f"date-candidate-{self._n}".encode()).hexdigest()
        name = file_name or f"IMG_{self._n}.JPG"
        rel = rel_path or f"2026/12/{name}"
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', ?, ?, ?)", (sha, media_type, taken_at, pix.now_iso())).lastrowid
            conn.execute("INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) "
                         "VALUES (?, 1, ?, ?, ?)", (pid, rel, name, missing))
            if text_in_image is not None or caption is not None:
                conn.execute("INSERT INTO photo_ai (sha256, model, caption, text_in_image, analyzed_at) "
                             "VALUES (?, 'gemma3:4b', ?, ?, ?)",
                             (sha, caption, text_in_image, pix.now_iso()))
            conn.commit()
            return {"id": pid, "sha256": sha, "file_name": name, "rel_path": rel}
        finally:
            conn.close()

    def query_one(self, sql, params=()):
        conn = pix.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def seed_candidates(self):
        a = self.add_photo(file_name="IMG_001.jpg", text_in_image="영수증 2023.06.15 14:32\n합계 12,000원")
        b = self.add_photo(file_name="IMG_002.jpg", caption="2022년 8월 9일 바다에서 찍은 사진")
        c = self.add_photo(file_name="20210918_123456.jpg", rel_path="Pictures/2021/20210918_123456.jpg")
        d = self.add_photo(file_name="IMG_0004.jpg", rel_path="Pictures/2020-03-05 여행/IMG_0004.jpg")
        i = self.add_photo(file_name="IMG_0009.jpg", text_in_image="'23 04 05 노을")
        e = self.add_photo(file_name="20230615_already.jpg", taken_at="2024-01-01T09:00:00",
                           text_in_image="2023-06-15", rel_path="Pictures/2023-06-15/20230615_already.jpg")
        f = self.add_photo(file_name="20230615_video.mp4", media_type="video",
                           text_in_image="2023-06-15", rel_path="Pictures/2023-06-15/20230615_video.mp4")
        g = self.add_photo(file_name="20230615_missing.jpg", missing=1,
                           rel_path="Pictures/2023-06-15/20230615_missing.jpg")
        h = self.add_photo(file_name="IMG_0008.jpg",
                           text_in_image="주민번호 900101-1234567 전화 010-1234-5678 2099-01-01 2023-02-30")
        return {"a": a, "b": b, "c": c, "d": d, "i": i, "e": e, "f": f, "g": g, "h": h}

    # ---- 권한 ----

    def test_requires_login_401(self):
        self.seed_candidates()
        resp = self.call("get", "/api/photos/date-candidates")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual((resp.get_json() or {}).get("code"), "login_required")
        resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": []})
        self.assertEqual(resp.status_code, 401)

    def test_non_admin_gets_403_admin_required(self):
        self.seed_candidates()
        self.login("viewer", "viewer-pw-123")
        resp = self.call("get", "/api/photos/date-candidates")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})
        resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": []})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json(), {"error": ADMIN_ERROR, "code": "admin_required"})
        # 비관리자 호출은 아무것도 바꾸지 않습니다
        self.assertIsNone(self.query_one("SELECT taken_at FROM photos WHERE id = ?", (1,))["taken_at"])

    # ---- 목록 ----

    def test_admin_lists_candidates_only_for_missing_taken_at_images(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        resp = self.call("get", "/api/photos/date-candidates?limit=200&source=all")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        by_id = {c["photo_id"]: c for c in data["candidates"]}
        expected_ids = {photos_map[k]["id"] for k in ("a", "b", "c", "d", "i")}
        self.assertEqual(set(by_id), expected_ids)
        self.assertEqual(data["count"], 5)
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["scanned"], 6)   # 촬영일 없는 이미지(a,b,c,d,i,h) — h 는 후보 없음

        for key in ("e", "f", "g", "h"):
            self.assertNotIn(photos_map[key]["id"], by_id, key)

        a = by_id[photos_map["a"]["id"]]
        self.assertEqual((a["candidate_date"], a["source"], a["source_label"], a["confidence"]),
                         ("2023-06-15", "text_in_image", "사진 속 글자", "높음"))
        self.assertIn("2023.06.15", a["snippet"])
        self.assertEqual(a["file_name"], "IMG_001.jpg")
        self.assertEqual(a["rel_path"], "2026/12/IMG_001.jpg")
        self.assertIn(f"/api/photos/{a['photo_id']}/image?size=s", a["thumb_url"])
        self.assertTrue(a["thumb_url"].startswith("/api/photos/"))
        for field in ("photo_id", "file_name", "rel_path", "candidate_date", "source", "snippet",
                      "confidence", "thumb_url", "source_label", "taken_at"):
            self.assertIn(field, a, field)
        self.assertIsNone(a["taken_at"])

        b = by_id[photos_map["b"]["id"]]
        self.assertEqual((b["candidate_date"], b["source"], b["source_label"], b["confidence"]),
                         ("2022-08-09", "caption", "AI 설명", "보통"))
        c = by_id[photos_map["c"]["id"]]
        self.assertEqual((c["candidate_date"], c["source"], c["source_label"], c["confidence"]),
                         ("2021-09-18", "filename", "파일명", "높음"))
        d = by_id[photos_map["d"]["id"]]
        self.assertEqual((d["candidate_date"], d["source"], d["source_label"], d["confidence"]),
                         ("2020-03-05", "folder", "폴더명", "높음"))
        i = by_id[photos_map["i"]["id"]]
        self.assertEqual((i["candidate_date"], i["source"], i["confidence"]),
                         ("2023-04-05", "text_in_image", "보통"))
        # 높음 신뢰도가 먼저, 같으면 출처 우선순위(text_in_image → caption → filename → folder) 순
        self.assertEqual([c["photo_id"] for c in data["candidates"]],
                         [photos_map["a"]["id"], photos_map["c"]["id"], photos_map["d"]["id"],
                          photos_map["i"]["id"], photos_map["b"]["id"]])
        self.assertEqual(data["counts"], {"text_in_image": 2, "caption": 1, "filename": 1, "folder": 1})

    def test_source_filter_limit_and_invalid_source(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        resp = self.call("get", "/api/photos/date-candidates?source=filename")
        data = resp.get_json()
        self.assertEqual([c["photo_id"] for c in data["candidates"]], [photos_map["c"]["id"]])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["counts"]["text_in_image"], 2)   # counts 는 전체 출처 집계

        resp = self.call("get", "/api/photos/date-candidates?source=caption")
        self.assertEqual([c["photo_id"] for c in resp.get_json()["candidates"]], [photos_map["b"]["id"]])
        resp = self.call("get", "/api/photos/date-candidates?source=folder")
        self.assertEqual([c["photo_id"] for c in resp.get_json()["candidates"]], [photos_map["d"]["id"]])
        resp = self.call("get", "/api/photos/date-candidates?source=text_in_image")
        self.assertEqual({c["photo_id"] for c in resp.get_json()["candidates"]},
                         {photos_map["a"]["id"], photos_map["i"]["id"]})
        # 별칭 text 도 받습니다
        resp = self.call("get", "/api/photos/date-candidates?source=text")
        self.assertEqual(resp.status_code, 200)

        resp = self.call("get", "/api/photos/date-candidates?limit=1")
        data = resp.get_json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["limit"], 1)

        resp = self.call("get", "/api/photos/date-candidates?limit=99999")
        self.assertEqual(resp.get_json()["limit"], 1000)

        resp = self.call("get", "/api/photos/date-candidates?source=bogus")
        self.assertEqual(resp.status_code, 400)

    # ---- 반영 ----

    def test_apply_only_checked_photos_and_records_history(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        items = [
            {"photo_id": photos_map["a"]["id"], "date": "2023-06-15", "source": "text_in_image"},
            {"photo_id": photos_map["c"]["id"], "date": "2021-09-18"},
        ]
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": items})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["applied_count"], 2)
        self.assertEqual(data["skipped_count"], 0)
        self.assertEqual({a["photo_id"] for a in data["applied"]},
                         {photos_map["a"]["id"], photos_map["c"]["id"]})
        self.assertEqual(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                        (photos_map["a"]["id"],))["taken_at"], "2023-06-15")
        self.assertEqual(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                        (photos_map["c"]["id"],))["taken_at"], "2021-09-18")
        # 체크하지 않은 사진은 그대로
        self.assertIsNone(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                         (photos_map["b"]["id"],))["taken_at"])

        ev = self.query_one("SELECT event_type, actor, detail FROM photo_history WHERE photo_id = ?",
                            (photos_map["a"]["id"],))
        self.assertEqual(ev["event_type"], "date_changed")
        self.assertEqual(ev["actor"], "관리자")
        self.assertEqual(ev["detail"], "AI 텍스트/파일명 날짜 후보 반영 (text_in_image: 2023-06-15)")
        ev2 = self.query_one("SELECT detail FROM photo_history WHERE photo_id = ?", (photos_map["c"]["id"],))
        self.assertEqual(ev2["detail"], "AI 텍스트/파일명 날짜 후보 반영 (filename: 2021-09-18)")

        # 이미 반영된 사진은 다시 목록에 나오지 않습니다
        resp = self.call("get", "/api/photos/date-candidates")
        ids = {c["photo_id"] for c in resp.get_json()["candidates"]}
        self.assertNotIn(photos_map["a"]["id"], ids)
        self.assertNotIn(photos_map["c"]["id"], ids)
        self.assertIn(photos_map["b"]["id"], ids)

    def test_apply_accepts_bare_list_and_user_edited_date(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.call("post", "/api/photos/date-candidates/apply",
                             json=[{"photo_id": photos_map["d"]["id"], "date": "2020-03-06",
                                    "source": "folder"}])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["applied_count"], 1)
        self.assertEqual(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                        (photos_map["d"]["id"],))["taken_at"], "2020-03-06")

    def test_apply_never_overwrites_existing_taken_at_and_skips_ineligible(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        items = [
            {"photo_id": photos_map["e"]["id"], "date": "2023-06-15", "source": "text_in_image"},
            {"photo_id": photos_map["f"]["id"], "date": "2023-06-15", "source": "text_in_image"},
            {"photo_id": photos_map["g"]["id"], "date": "2023-06-15", "source": "filename"},
            {"photo_id": 999999, "date": "2023-06-15", "source": "filename"},
            {"photo_id": photos_map["b"]["id"], "date": "2022-08-09", "source": "caption"},
        ]
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": items})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        data = resp.get_json()
        self.assertEqual(data["applied_count"], 1)
        self.assertEqual(data["skipped_count"], 4)
        skipped = {s["photo_id"]: s["reason"] for s in data["skipped"]}
        self.assertEqual(skipped[photos_map["e"]["id"]], "already_has_taken_at")
        self.assertEqual(skipped[photos_map["f"]["id"]], "not_image")
        self.assertEqual(skipped[photos_map["g"]["id"]], "no_live_file")
        self.assertEqual(skipped[999999], "not_found")
        # 기존 촬영일은 그대로입니다 (덮어쓰지 않음)
        self.assertEqual(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                        (photos_map["e"]["id"],))["taken_at"], "2024-01-01T09:00:00")
        self.assertEqual(self.query_one("SELECT COUNT(*) FROM photo_history WHERE photo_id = ?",
                                        (photos_map["e"]["id"],))[0], 0)

    def test_apply_rejects_invalid_or_future_dates_without_partial_writes(self):
        photos_map = self.seed_candidates()
        self.login("boss", "boss-pw-123")
        for bad_date in ("2099-01-01", "1999-12-31", "2023-02-30", "2023-6-5", ""):
            with self.subTest(bad_date=bad_date):
                items = [{"photo_id": photos_map["a"]["id"], "date": "2023-06-15"},
                         {"photo_id": photos_map["b"]["id"], "date": bad_date}]
                with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
                    resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": items})
                self.assertEqual(resp.status_code, 400, bad_date)
                # 앞 항목도 반영되지 않습니다 (전체 검증 뒤 쓰기)
                self.assertIsNone(self.query_one("SELECT taken_at FROM photos WHERE id = ?",
                                                 (photos_map["a"]["id"],))["taken_at"])
        # 형식이 틀린 본문
        resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": "nope"})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": []})
        self.assertEqual(resp.status_code, 400)
        resp = self.call("post", "/api/photos/date-candidates/apply", json={"items": [{"photo_id": "x", "date": "2023-06-15"}]})
        self.assertEqual(resp.status_code, 400)


# ---------------------------------------------------------------- 3. UI (관리자 격리)

def _render_body(is_admin):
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


class DateCandidatesTemplateTest(unittest.TestCase):
    def test_section_lives_inside_photo_scan_card_and_admin_block(self):
        self.assertIn("📅 사진 속 텍스트 날짜 후보 찾기", TEMPLATE)
        box_idx = TEMPLATE.index('id="photoDateCandidatesBox"')
        card_idx = TEMPLATE.index('id="settingsCardPhotoScan"')
        card_end = TEMPLATE.index("</article>", card_idx)
        self.assertLess(card_idx, box_idx)
        self.assertLess(box_idx, card_end, "후보 섹션이 사진 스캔·날짜 보정 카드 안에 없습니다")
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, box_idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, box_idx)
        self.assertLess(box_idx, close_if, "후보 섹션이 관리자 전용 블록 밖에 있습니다")
        card_html = TEMPLATE[card_idx:card_end]
        for needle in ('id="photoDateCandSource"', 'id="photoDateCandLoadBtn"', "후보 불러오기",
                       'id="photoDateCandApplyBtn"', "선택한 날짜 반영", 'id="photoDateCandList"',
                       'id="photoDateCandStatus"', 'id="photoDateCandCount"',
                       'id="photoDateCandCheckAll"', "togglePhotoDateCandidatesAll(this.checked)",
                       "photoDateCandLoadClick()", "applyPhotoDateCandidates()"):
            self.assertIn(needle, card_html, needle)
        for label in ("사진 속 글자", "AI 설명", "파일명", "폴더명"):
            self.assertIn(label, card_html, label)

    def test_non_admin_html_has_no_candidate_section(self):
        admin_body = _render_body(True)
        self.assertIn('id="photoDateCandidatesBox"', admin_body)
        self.assertIn("📅 사진 속 텍스트 날짜 후보 찾기", admin_body)
        non_admin_body = _render_body(False)
        for needle in ('id="photoDateCandidatesBox"', "사진 속 텍스트 날짜 후보 찾기",
                       "photoDateCandList", "photo-date-cand-"):
            self.assertNotIn(needle, non_admin_body, needle)

    def test_js_functions_and_endpoints_are_wired(self):
        for name in ("photoDateCandLoadClick", "loadPhotoDateCandidates", "renderPhotoDateCandidates",
                     "togglePhotoDateCandidatesAll", "updatePhotoDateCandApplyBtn", "applyPhotoDateCandidates"):
            self.assertIn(f"function {name}(", TEMPLATE, name)
        for needle in ("/api/photos/date-candidates?", "/api/photos/date-candidates/apply",
                       "photo-date-cand-check", "photo-date-cand-thumb", "photo-date-cand-date",
                       "candidate_date", "source_label", "confidence", "thumb_url",
                       "items.push({ photo_id: photoId, date, source: el.dataset.source || '' })",
                       "ensurePhotoAdmin"):
            self.assertIn(needle, TEMPLATE, needle)

    def test_main_script_passes_esprima(self):
        import re
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
