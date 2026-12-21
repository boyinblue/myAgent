#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📝 블로그 사진 ↔ 로컬 사진 pHash 날짜 매칭(post_day_links) 테스트.

검증 범위
  1) 합성 이미지로 동일 이미지·리사이즈·90도 회전 변형은 매칭되고, 무관한 이미지는 제외
  2) 민감·숨김·missing 사진 제외, 여러 날짜 집계와 max_days 상한
  3) dismissed=1 링크는 재스캔(--force 포함)해도 부활하지 않음, 처리 캐시 스킵과 --force 재계산
  4) 원격 이미지 다운로드 fallback(가짜 세션)과 스티커/프로필 제외 규칙
  5) CLI --dry-run 이 DB 를 쓰지 않고 미리보기를 출력
  6) API: 날짜별 목록·날짜 목록·비관리자 민감 사진 비노출·관리자 전용 실행/해제·중복 실행 방지
  7) dashboard.html 관리자 패널 격리·JS 구문(esprima)

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WEB_DASHBOARD_DIR.parent
for _p in (str(WEB_DASHBOARD_DIR), str(PROJECT_ROOT / "tools"), str(PROJECT_ROOT / "content-crawler")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app as dashboard_app  # noqa: E402
import day_links  # noqa: E402
import image_store as ims  # noqa: E402
import photo_index as pix  # noqa: E402
import post_day_linker as pdl  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
ADMIN_ERROR = "관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요."


# ---------------------------------------------------------------- 합성 이미지·DB 도우미


def make_pattern(seed, size=320):
    """pHash 가 서로 뚜렷이 다른 정사각형 합성 이미지(회전·리사이즈 변형 테스트용)."""
    yy, xx = np.mgrid[0:size, 0:size]
    arr = np.stack([
        (xx / size * 255).astype(np.uint8),
        (yy / size * 255).astype(np.uint8),
        (((xx // 32 + yy // 32) * seed * 37) % 256).astype(np.uint8),
    ], axis=-1)
    img = Image.fromarray(arr, "RGB")
    draw = ImageDraw.Draw(img)
    rng = random.Random(seed)
    for i in range(6):
        x0 = rng.randint(0, size - 90)
        y0 = rng.randint(0, size - 90)
        x1 = x0 + rng.randint(30, 90)
        y1 = y0 + rng.randint(30, 90)
        color = tuple(rng.randint(0, 255) for _ in range(3))
        (draw.rectangle if i % 2 else draw.ellipse)([x0, y0, x1, y1], fill=color)
    return img


def make_archive_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE posts (
            id INTEGER PRIMARY KEY,
            title TEXT,
            url TEXT UNIQUE,
            platform TEXT,
            media_name TEXT,
            category TEXT,
            keywords TEXT,
            tags TEXT,
            images TEXT,
            gdrive_id TEXT,
            file_path TEXT,
            file_hash TEXT,
            comment TEXT,
            score INTEGER DEFAULT 0,
            remind_count INTEGER DEFAULT 0,
            crawler_version TEXT,
            is_parsed BOOLEAN DEFAULT 0,
            archived BOOLEAN DEFAULT 0,
            is_hidden BOOLEAN DEFAULT 0,
            created_at TEXT,
            event_dates TEXT,
            published_date TEXT,
            db_updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_sync_at DATETIME
        );
        """
    )
    conn.commit()
    conn.close()


class PostDayLinkerFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "archive"
        self.root.mkdir(parents=True, exist_ok=True)
        self.archive_db = self.root / "archive_index.db"
        self.photo_db = self.root / "photo_index.db"
        make_archive_db(self.archive_db)
        conn = pix.connect(self.photo_db)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self._photo_n = 0
        self._post_n = 0

    # ---- 사진 ----
    def add_local_photo(self, img, taken_at, *, sensitive=False, hidden=False, missing=False):
        self._photo_n += 1
        ph, dh, pv = pix.perceptual_hashes(img, np)
        sha = hashlib.sha256(f"local-{self._photo_n}".encode()).hexdigest()
        conn = pix.connect(self.photo_db)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, width, height, media_type, taken_at, "
                "phash, dhash, phash_variants, first_indexed_at) VALUES (?, 100, 'JPEG', ?, ?, 'image', ?, ?, ?, ?, ?)",
                (sha, img.width, img.height, taken_at, ph, dh, pv, pix.now_iso()),
            ).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, ?)",
                (pid, f"2026/12/IMG_{pid}.JPG", f"IMG_{pid}.JPG", 1 if missing else 0),
            )
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return {"id": pid, "sha": sha}
        finally:
            conn.close()

    # ---- 글 ----
    def add_post(self, title, url, images, *, published_date="2026-12-20T10:00:00+09:00",
                 media_name="testblog", hidden=False, post_id=None):
        self._post_n += 1
        conn = sqlite3.connect(self.archive_db)
        try:
            payload = json.dumps(images, ensure_ascii=False)
            if post_id is None:
                cur = conn.execute(
                    "INSERT INTO posts (title, url, platform, media_name, images, published_date, created_at, is_hidden) "
                    "VALUES (?, ?, 'NaverBlog', ?, ?, ?, ?, ?)",
                    (title, url, media_name, payload, published_date, published_date, 1 if hidden else 0),
                )
                pid = cur.lastrowid
            else:
                conn.execute(
                    "INSERT INTO posts (id, title, url, platform, media_name, images, published_date, created_at, is_hidden) "
                    "VALUES (?, ?, ?, 'NaverBlog', ?, ?, ?, ?, ?)",
                    (post_id, title, url, media_name, payload, published_date, published_date, 1 if hidden else 0),
                )
                pid = post_id
            conn.commit()
            return pid
        finally:
            conn.close()

    def save_local_asset(self, post_url, media_name, idx, img, *, url=None):
        """ImageStore 가 저장한 것과 같은 폴더·manifest.json 을 만듭니다. url 을 주면 manifest 에 매핑합니다."""
        store = ims.ImageStore(str(self.root))
        folder = store.post_dir("NaverBlog", media_name, post_url)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{idx:03d}.jpg"
        img.save(folder / name, format="JPEG", quality=95)
        manifest = {}
        mp = folder / "manifest.json"
        if mp.is_file():
            try:
                manifest = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                manifest = {}
        if url:
            manifest[ims.image_identity(url)] = name
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return folder / name

    def setup_post_with_local_images(self, post_id, title, img_specs, *, published_date="2026-12-20T10:00:00+09:00",
                                     hidden=False):
        """img_specs: [(PIL.Image, 'same'|'resize'|'rot90'|'rot180'|'mirror'), ...]"""
        url = f"https://blog.naver.com/test/{200000000000 + post_id}"
        images = []
        for idx, (img, mode) in enumerate(img_specs, 1):
            img_url = f"https://blog.naver.com/test/{post_id}{idx:03d}"
            images.append({"url": img_url})
            variant = img
            if mode == "resize":
                variant = img.resize((160, 160), Image.LANCZOS)
            elif mode == "rot90":
                variant = img.rotate(90, expand=True)
            elif mode == "rot180":
                variant = img.rotate(180, expand=True)
            elif mode == "mirror":
                variant = img.transpose(Image.FLIP_LEFT_RIGHT)
            self.save_local_asset(url, "testblog", idx, variant, url=img_url)
        self.add_post(title, url, images, published_date=published_date, hidden=hidden, post_id=post_id)
        return url


class PostDayLinkerCoreTest(PostDayLinkerFixture):
    def test_same_resized_rotated_match_and_unrelated_sensitive_missing_excluded(self):
        normal1 = self.add_local_photo(make_pattern(1), "2025-05-01T09:00:00+09:00")
        normal2 = self.add_local_photo(make_pattern(2), "2025-05-02T10:00:00+09:00")
        sensitive = self.add_local_photo(make_pattern(3), "2025-05-03T11:00:00+09:00", sensitive=True)
        missing = self.add_local_photo(make_pattern(4), "2025-05-04T12:00:00+09:00", missing=True)
        hidden = self.add_local_photo(make_pattern(5), "2025-05-05T13:00:00+09:00", hidden=True)

        # 한 글에 여러 날의 사진(리사이즈 변형 · 90도 회전 변형)
        self.setup_post_with_local_images(
            101, "여행 글", [(make_pattern(1), "resize"), (make_pattern(2), "rot90")],
        )
        # 민감·missing·숨김·무관 이미지는 연결되면 안 됨
        self.setup_post_with_local_images(102, "민감 사진 글", [(make_pattern(3), "same")])
        self.setup_post_with_local_images(103, "누락 사진 글", [(make_pattern(4), "same")])
        self.setup_post_with_local_images(104, "숨김 사진 글", [(make_pattern(5), "same")])
        self.setup_post_with_local_images(105, "무관한 사진 글", [(make_pattern(99), "same")])

        stats = pdl.run_matching(
            self.photo_db, self.archive_db, self.root, max_distance=8, echo=False, use_job_lock=False,
        )
        self.assertEqual(stats["error_count"], 0)
        self.assertEqual(stats["matched_posts"], 1)
        self.assertEqual(stats["matched_links"], 2)

        links_0501 = pdl.list_day_links(self.photo_db, "2025-05-01", include_photo_ids=True, admin_view=True)
        links_0502 = pdl.list_day_links(self.photo_db, "2025-05-02", include_photo_ids=True, admin_view=True)
        self.assertEqual(len(links_0501), 1)
        self.assertEqual(links_0501[0]["post_id"], 101)
        self.assertEqual(links_0501[0]["match_count"], 1)
        self.assertLessEqual(links_0501[0]["best_distance"], 8)
        self.assertEqual(links_0501[0]["matched_photo_ids"], [normal1["id"]])
        self.assertEqual(links_0501[0]["published_at"], "2026-12-20")
        self.assertEqual(links_0502[0]["post_id"], 101)
        self.assertEqual(links_0502[0]["matched_photo_ids"], [normal2["id"]])

        for day, pid in (("2025-05-03", sensitive["id"]), ("2025-05-04", missing["id"]),
                         ("2025-05-05", hidden["id"])):
            got = pdl.list_day_links(self.photo_db, day, include_photo_ids=True, admin_view=True)
            self.assertEqual(got, [], f"{day} 에 제외 대상 사진 {pid} 이 연결되었습니다")

        # 105 무관 이미지 글은 어떤 날짜에도 연결되지 않음
        conn = sqlite3.connect(self.photo_db)
        try:
            linked = conn.execute("SELECT DISTINCT post_id FROM post_day_links").fetchall()
        finally:
            conn.close()
        self.assertEqual({r[0] for r in linked}, {101})

    def test_sensitive_and_hidden_links_are_hidden_from_non_admin_even_after_flag_change(self):
        photo = self.add_local_photo(make_pattern(11), "2025-06-01T09:00:00+09:00")
        self.setup_post_with_local_images(201, "공개되던 글", [(make_pattern(11), "same")])
        pdl.run_matching(self.photo_db, self.archive_db, self.root, echo=False, use_job_lock=False)

        public = pdl.list_day_links(self.photo_db, "2025-06-01", include_photo_ids=False, admin_view=False)
        self.assertEqual(len(public), 1)
        self.assertNotIn("matched_photo_ids", public[0])
        admin = pdl.list_day_links(self.photo_db, "2025-06-01", include_photo_ids=True, admin_view=True)
        self.assertEqual(admin[0]["matched_photo_ids"], [photo["id"]])

        # 나중에 그 사진이 민감으로 바뀌면 비관리자에게는 링크·날짜 배지 모두 숨겨집니다
        conn = pix.connect(self.photo_db)
        try:
            pix.mark_sensitive(conn, [photo["sha"]])
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(pdl.list_day_links(self.photo_db, "2025-06-01", admin_view=False), [])
        self.assertEqual(pdl.list_day_link_dates(self.photo_db, "2025-06-01", "2025-06-01", admin_view=False)["dates"], [])
        self.assertEqual(len(pdl.list_day_links(self.photo_db, "2025-06-01", admin_view=True)), 1)
        self.assertEqual(pdl.list_day_link_dates(self.photo_db, "2025-06-01", "2025-06-01", admin_view=True)["dates"],
                         ["2025-06-01"])

    def test_multiday_limit_and_min_count(self):
        for i, (seed, day) in enumerate(((21, "2025-07-01"), (22, "2025-07-02"), (23, "2025-07-03"))):
            self.add_local_photo(make_pattern(seed), f"{day}T09:00:00+09:00")
        self.setup_post_with_local_images(
            301, "여러 날 글", [(make_pattern(21), "same"), (make_pattern(22), "same"), (make_pattern(23), "same")],
        )
        stats = pdl.run_matching(
            self.photo_db, self.archive_db, self.root, max_days=2, min_count=1, echo=False, use_job_lock=False,
        )
        self.assertEqual(stats["matched_links"], 2)
        conn = sqlite3.connect(self.photo_db)
        try:
            days = [r[0] for r in conn.execute("SELECT day FROM post_day_links WHERE post_id = 301 ORDER BY day")]
        finally:
            conn.close()
        self.assertEqual(len(days), 2)

        # min_count=2 는 하루에 1장뿐이라 연결하지 않음
        pdl.run_matching(
            self.photo_db, self.archive_db, self.root, max_days=10, min_count=2, force=True,
            echo=False, use_job_lock=False,
        )
        conn = sqlite3.connect(self.photo_db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM post_day_links WHERE post_id = 301").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 0)

    def test_dismissed_never_revives_and_cache_skip_force_recompute(self):
        self.add_local_photo(make_pattern(31), "2025-08-01T09:00:00+09:00")
        self.setup_post_with_local_images(401, "캐시·해제 글", [(make_pattern(31), "same")])
        first = pdl.run_matching(self.photo_db, self.archive_db, self.root, echo=False, use_job_lock=False)
        self.assertEqual(first["processed"], 1)

        self.assertTrue(pdl.dismiss_link(self.photo_db, 401, "2025-08-01"))
        self.assertEqual(pdl.list_day_links(self.photo_db, "2025-08-01", admin_view=True), [])

        # 캐시: 두 번째 실행은 건너뜀
        second = pdl.run_matching(self.photo_db, self.archive_db, self.root, echo=False, use_job_lock=False)
        self.assertEqual(second["processed"], 0)
        self.assertEqual(second["skipped"], 1)
        # --force 로 다시 계산해도 dismissed=1 유지
        forced = pdl.run_matching(self.photo_db, self.archive_db, self.root, force=True, echo=False, use_job_lock=False)
        self.assertEqual(forced["processed"], 1)
        conn = sqlite3.connect(self.photo_db)
        try:
            row = conn.execute("SELECT dismissed, match_count FROM post_day_links WHERE post_id = 401 AND day = '2025-08-01'").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], 1)
        self.assertEqual(pdl.list_day_links(self.photo_db, "2025-08-01", admin_view=True), [])
        self.assertEqual(pdl.scan_summary(self.photo_db)["dismissed"], 1)

        # limit=1 은 처리 대상 1개만
        self.setup_post_with_local_images(402, "두 번째 글", [(make_pattern(32), "same")])
        self.add_local_photo(make_pattern(32), "2025-08-02T09:00:00+09:00")
        limited = pdl.run_matching(self.photo_db, self.archive_db, self.root, limit=1, force=True, echo=False, use_job_lock=False)
        self.assertEqual(limited["processed"], 1)
        self.assertEqual(limited["total"], 1)

    def test_remote_download_fallback_and_skip_hosts(self):
        local = self.add_local_photo(make_pattern(41), "2025-09-01T09:00:00+09:00")
        post_url = "https://blog.naver.com/test/500000000001"
        image_url = "https://blog.naver.com/test/500001"
        self.add_post("원격 이미지 글", post_url, [
            {"url": "https://storep-phinf.pstatic.net/sticker.png"},
            {"url": image_url},
        ], post_id=501)
        # 로컬 에셋 없음 → http fallback. 가짜 세션으로 같은 이미지 JPEG 바이트를 돌려줍니다.
        import io
        buf = io.BytesIO()
        make_pattern(41).resize((160, 160), Image.LANCZOS).save(buf, format="JPEG", quality=95)
        jpeg_bytes = buf.getvalue()

        class FakeResp:
            status_code = 200
            headers = {"Content-Type": "image/jpeg"}

            def iter_content(self, chunk_size=65536):
                for i in range(0, len(jpeg_bytes), chunk_size):
                    yield jpeg_bytes[i:i + chunk_size]

            def close(self):
                pass

        class FakeSession:
            def __init__(self):
                self.calls = []

            def get(self, url, headers=None, timeout=None, stream=True):
                self.calls.append(url)
                return FakeResp()

        session = FakeSession()
        stats = pdl.run_matching(
            self.photo_db, self.archive_db, self.root, session=session, echo=False, use_job_lock=False,
        )
        self.assertEqual(stats["error_count"], 0)
        self.assertEqual(stats["downloaded_count"], 1)
        self.assertTrue(session.calls)
        self.assertFalse(any("storep-phinf" in u for u in session.calls), "스티커 호스트는 받지 않아야 합니다")
        got = pdl.list_day_links(self.photo_db, "2025-09-01", include_photo_ids=True, admin_view=True)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["matched_photo_ids"], [local["id"]])

    def test_cli_dry_run_does_not_write_db(self):
        self.add_local_photo(make_pattern(51), "2025-10-01T09:00:00+09:00")
        self.setup_post_with_local_images(601, "미리보기 글", [(make_pattern(51), "same")])
        cfg_path = Path(self.tmp.name) / "config.json"
        cfg_path.write_text(json.dumps({"photo_index": {"db": str(self.photo_db), "media": []}}), encoding="utf-8")
        env = dict(os.environ, PHOTO_INDEX_CONFIG=str(cfg_path), MYAGENT_ARCHIVE_ROOT=str(self.root))
        out = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "tools" / "post_day_linker.py"), "--dry-run"],
            cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("미리보기 글", out.stdout)
        self.assertIn("2025-10-01", out.stdout)
        self.assertIn("DB 쓰기 없음", out.stdout)
        conn = sqlite3.connect(self.photo_db)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertNotIn("post_day_links", tables)
        self.assertNotIn("post_day_scan", tables)


class DayLinksApiTest(PostDayLinkerFixture):
    def setUp(self):
        super().setUp()
        self.normal = self.add_local_photo(make_pattern(61), "2025-11-01T09:00:00+09:00")
        self.sensitive = self.add_local_photo(make_pattern(62), "2025-11-02T09:00:00+09:00", sensitive=True)
        self.paths = {"photo_db": self.photo_db, "archive_db": self.archive_db, "archive_root": self.root}
        p = mock.patch.object(day_links, "_paths", side_effect=lambda: dict(self.paths))
        p.start()
        self.addCleanup(p.stop)
        day_links._reset_run_state()
        self.addCleanup(day_links._reset_run_state)
        self.client = dashboard_app.app.test_client()

    def insert_link(self, post_id, day, ids, *, title, url, published="2026-12-20T10:00:00+09:00",
                    dismissed=0, source="auto_phash"):
        conn = pdl._connect_rw(self.photo_db)
        try:
            conn.execute(
                """INSERT INTO post_day_links
                       (post_id, day, platform, post_title, post_url, published_at, source,
                        match_count, best_distance, matched_photo_ids, all_photo_ids, dismissed, updated_at)
                   VALUES (?, ?, 'NaverBlog', ?, ?, ?, ?, ?, 2, ?, ?, ?, '2026-12-21T00:00:00+00:00')""",
                (post_id, day, title, url, published, source, len(ids), json.dumps(ids), json.dumps(ids), dismissed),
            )
            conn.commit()
        finally:
            conn.close()

    def login(self, admin=False):
        with self.client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["username"] = "boss" if admin else "viewer"
            sess["display_name"] = "관리자" if admin else "일반 사용자"
            sess["role"] = "admin" if admin else "user"
            sess["auth_source"] = "db"
            if admin:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            return getattr(self.client, method)(path, **kw)

    def test_day_links_and_dates_privacy_for_non_admin_vs_admin(self):
        self.insert_link(10, "2025-11-01", [self.normal["id"]], title="공개 글", url="https://blog.naver.com/test/10")
        self.insert_link(11, "2025-11-02", [self.sensitive["id"]], title="민감 사진으로 매칭된 글",
                         url="https://blog.naver.com/test/11")
        self.insert_link(12, "2025-11-03", [self.normal["id"]], title="해제한 글",
                         url="https://blog.naver.com/test/12", dismissed=1)

        # 비로그인 GET 은 로그인 관문에서 401
        resp = self.call("get", "/api/day-links/2025-11-01")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json().get("code"), "login_required")

        # 일반 사용자: 공개 가능한 링크만, 사진 id 없음
        self.login(False)
        resp = self.call("get", "/api/day-links/2025-11-01")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertEqual(item["title"], "공개 글")
        self.assertEqual(item["url"], "https://blog.naver.com/test/10")
        self.assertEqual(item["published_at"], "2026-12-20")
        self.assertEqual(item["match_count"], 1)
        self.assertEqual(item["source"], "auto_phash")
        self.assertNotIn("matched_photo_ids", item)
        self.assertNotIn("matched_photo_ids", resp.get_data(as_text=True))

        # 민감 사진으로만 매칭된 링크는 비관리자에게 빈 목록·id 비노출
        resp = self.call("get", "/api/day-links/2025-11-02")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["items"], [])
        self.assertEqual(resp.get_json()["total"], 0)
        self.assertNotIn("matched_photo_ids", resp.get_data(as_text=True))

        # dismissed=1 은 관리자에게도 목록에서 제외
        resp = self.call("get", "/api/day-links/2025-11-03")
        self.assertEqual(resp.get_json()["items"], [])

        # 날짜 목록: 비관리자에게는 11-01 만
        resp = self.call("get", "/api/day-links/dates?from=2025-11-01&to=2025-11-30")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["dates"], ["2025-11-01"])
        self.assertEqual(resp.get_json()["counts"], {"2025-11-01": 1})

        # 관리자: 민감 사진 링크도 보이고 matched_photo_ids 포함
        self.login(True)
        resp = self.call("get", "/api/day-links/2025-11-02")
        data = resp.get_json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["matched_photo_ids"], [self.sensitive["id"]])
        resp = self.call("get", "/api/day-links/dates?from=2025-11-01&to=2025-11-30")
        self.assertEqual(resp.get_json()["dates"], ["2025-11-01", "2025-11-02"])

        # 잘못된 날짜
        self.assertEqual(self.call("get", "/api/day-links/not-a-day").status_code, 400)
        self.assertEqual(self.call("get", "/api/day-links/dates?from=bad&to=2025-01-01").status_code, 400)

    def test_mutating_endpoints_are_admin_only_and_dismiss_works(self):
        self.insert_link(20, "2025-11-10", [self.normal["id"]], title="해제 대상",
                         url="https://blog.naver.com/test/20")
        self.login(False)
        resp = self.call("post", "/api/day-links/run", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(resp.get_json()["error"], ADMIN_ERROR)
        resp = self.call("post", "/api/day-links/20/2025-11-10/dismiss", json={})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.get_json()["code"], "admin_required")
        self.assertEqual(self.call("get", "/api/day-links/status").status_code, 403)

        self.login(True)
        resp = self.call("post", "/api/day-links/20/2025-11-10/dismiss", json={})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        self.assertEqual(self.call("get", "/api/day-links/2025-11-10").get_json()["items"], [])
        # 이미 해제된 링크는 다시 불러도 200(멱등), 없는 링크는 404
        self.assertEqual(self.call("post", "/api/day-links/20/2025-11-10/dismiss", json={}).status_code, 200)
        self.assertEqual(self.call("post", "/api/day-links/999/2025-11-10/dismiss", json={}).status_code, 404)
        # 잘못된 날짜는 400 (권한 검사 뒤)
        self.assertEqual(self.call("post", "/api/day-links/20/bad/dismiss", json={}).status_code, 400)

    def test_run_background_status_and_duplicate_guard(self):
        self.login(True)
        calls = []
        finished = {}

        def fake_run(**kwargs):
            calls.append(kwargs)
            progress = kwargs.get("progress")
            if progress:
                progress({"total": 2, "processed": 1, "matched_posts": 1, "matched_links": 2,
                          "current_title": "테스트 글"})
            time.sleep(0.05)
            return {"processed": 2, "skipped": 0, "matched_posts": 1, "matched_links": 2, "error_count": 0,
                    "candidate_total": 2, "errors": [], "finished_at": pdl.now_iso()}

        with mock.patch.object(day_links.pdl, "run_matching", side_effect=fake_run):
            resp = self.call("post", "/api/day-links/run", json={"max_distance": 6, "force": True, "limit": 3})
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertTrue(body["success"])
            self.assertFalse(body["already_running"])
            for _ in range(100):
                status = self.call("get", "/api/day-links/status").get_json()
                if not status.get("running") and status.get("finished_at"):
                    break
                time.sleep(0.02)
            finished = status
        self.assertFalse(finished["running"])
        self.assertEqual(finished["processed"], 2)
        self.assertEqual(finished["matched_links"], 2)
        self.assertEqual(finished["matched_posts"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["max_distance"], 6)
        self.assertTrue(calls[0]["force"])
        self.assertEqual(calls[0]["limit"], 3)

        # 중복 실행 방지: 첫 스레드가 도는 동안 두 번째 요청은 already_running=True
        day_links._reset_run_state()
        gate = threading.Event()
        started = threading.Event()

        def slow_run(**kwargs):
            started.set()
            gate.wait(5)
            return {"processed": 0, "skipped": 0, "matched_posts": 0, "matched_links": 0, "error_count": 0,
                    "candidate_total": 0, "errors": [], "finished_at": pdl.now_iso()}

        with mock.patch.object(day_links.pdl, "run_matching", side_effect=slow_run):
            first = self.call("post", "/api/day-links/run", json={})
            self.assertEqual(first.status_code, 200)
            self.assertTrue(started.wait(2))
            second = self.call("post", "/api/day-links/run", json={})
            self.assertEqual(second.status_code, 200)
            self.assertTrue(second.get_json()["already_running"])
            gate.set()
            for _ in range(100):
                status = self.call("get", "/api/day-links/status").get_json()
                if not status.get("running"):
                    break
                time.sleep(0.02)
            self.assertFalse(status.get("running"))

    def test_dashboard_template_wiring_js_syntax_and_non_admin_isolation(self):
        # JS 함수·엔드포인트 배선
        for needle in (
            "function dayLinkHtml(item)", "async function loadDayLinks()", "async function dismissDayLink(postId)",
            "async function refreshDayLinkDates(dayYear)", "async function loadDayLinkStatus()",
            "async function runDayLinkMatching()", "fetch(`/api/day-links/${date}`)",
            "fetch(`/api/day-links/dates?${new URLSearchParams({ from, to })}`)",
            "fetch('/api/day-links/status')", "adminSend('/api/day-links/run'",
            "adminSend(`/api/day-links/${Number(postId)}/${date}/dismiss`",
            "photo-day-blog", "day-linked-post", "작성: ${escapeHtml(pdate)}",
            "사진 ${Number(item.match_count || 0).toLocaleString()}장 일치",
            "📝 이 날의 블로그 글", "📝 블로그 사진-날짜 자동 매칭",
            "id=\"dayBlogLinksSection\"", "id=\"photoDayLinksBox\"",
        ):
            self.assertIn(needle, TEMPLATE, f"dashboard.html 에 {needle!r} 가 없습니다")
        # 관리자 패널은 관리자 블록 안에 있어야 합니다
        idx = TEMPLATE.index('id="photoDayLinksBox"')
        open_if = TEMPLATE.rfind("{% if is_admin_user %}", 0, idx)
        close_if = TEMPLATE.index("{% endif %}", open_if)
        self.assertLess(open_if, idx)
        self.assertLess(idx, close_if)

        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                from flask import render_template, session
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["display_name"] = "관리자" if is_admin else "일반 사용자"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template(
                    "dashboard.html", server_git={},
                    current_user={"username": session["username"], "display_name": session["display_name"],
                                  "role": session["role"]},
                    is_admin_user=is_admin,
                )

        def body_markup(html):
            script_at = html.index("<script>\n")
            style_end = html[:script_at].index("</style>")
            return html[style_end:script_at]

        non_admin_body = body_markup(render(False))
        self.assertIn('id="dayBlogLinksSection"', non_admin_body)
        for hidden in ('id="photoDayLinksBox"', 'id="dayLinksRunBtn"', 'runDayLinkMatching()', '민감'):
            self.assertNotIn(hidden, non_admin_body)
        admin_body = body_markup(render(True))
        for shown in ('id="photoDayLinksBox"', 'id="dayLinksRunBtn"', 'runDayLinkMatching()'):
            self.assertIn(shown, admin_body)

        # 메인 스크립트 esprima 구문 검사 (기존 테스트와 같은 전처리)
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
