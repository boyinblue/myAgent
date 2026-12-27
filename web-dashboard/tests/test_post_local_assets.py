#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🖼️ 글 대표 이미지 — 로컬 보관본(archive/assets) 우선 서빙 · 영구 로컬 자산 라우트 테스트

검증 범위
  1) `/api/posts` 목록: 로컬 보관본(manifest.json 또는 폴더의 첫 사진)이 있으면 만료되는 CDN 주소 대신
     `/api/posts/<id>/asset/<파일>` 영구 로컬 URL 을 최우선 반환
  2) 로컬 보관본이 없으면 만료된 Tistory 썸네일은 기존처럼 `/api/posts/<id>/thumbnail` 지연 주소
  3) `/api/posts/<id>/thumbnail` 은 로컬 보관본이 있으면 외부 페이지를 부르지 않고 로컬 자산 URL 로 302
  4) `/api/posts/<id>/asset/<파일>`: 로그인 사용자만, 실제 사진 파일을 `image/*` 로 200 서빙,
     경로 이탈(`..`, `/`, `manifest.json`)·없는 파일·없는 글은 404, 비로그인은 로그인 관문 401
  5) manifest 에 대응이 없으면(빈 manifest·옛 보관본) 가장 앞 번호 사진 파일로 폴백
  6) 네이버 blogthumb→mblogthumb 보정 후 identity 가 manifest 와 일치하면 그 파일을 우선

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_post_local_assets.py' -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = WEB_DASHBOARD_DIR.parent
for _p in (WEB_DASHBOARD_DIR, PROJECT_ROOT / "tools", PROJECT_ROOT / "content-crawler"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import assert_login_required, login_viewer  # noqa: E402

POSTS_SCHEMA = """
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

EXPIRED_CDN = (
    "https://blog.kakaocdn.net/dna/bHh79V/btrG9VwzY6f/AAAAAAAAAAAAAAAAAAAAANwQhnz2ZDR5/img.jpg"
    "?credential=x&expires=1796050799&signature=abc"
)
FRESH_CDN = (
    "https://blog.kakaocdn.net/dna/bHh79V/btrG9VwzY6f/AAAAAAAAAAAAAAAAAAAAANwQhnz2ZDR5/img.jpg"
    "?credential=x&expires=9999999999&signature=def"
)
CDN_IDENTITY = "blog.kakaocdn.net/dna/bHh79V/btrG9VwzY6f/AAAAAAAAAAAAAAAAAAAAANwQhnz2ZDR5/img.jpg"
PNO = b"\x89PNG\r\n\x1a\nPNGDATA"
JPG = b"\xff\xd8\xff\xe0JPEGDATA"


class PostLocalAssetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "archive").mkdir(parents=True)
        self.assets = self.root / "archive" / "assets"
        self.db_path = self.root / "archive" / "archive_index.db"
        conn = sqlite3.connect(self.db_path)
        conn.executescript(POSTS_SCHEMA)
        conn.commit()
        conn.close()
        patch = mock.patch.object(dashboard_app, "project_root", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)

    # ---- 도우미 ----
    def call(self, path, client=None, **kwargs):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return (client or self.client).get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kwargs)

    def add_post(self, post_id, *, platform="Tistory", media="frankler",
                 url="https://frankler.tistory.com/1753", images=None, title="파손된 레이 도어 커버 셀프 수리",
                 hidden=False, published_date="2022-07-13T09:00:00+09:00"):
        payload = json.dumps(images if images is not None else [{"url": EXPIRED_CDN, "description": "", "blog": media}],
                             ensure_ascii=False)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO posts (id, title, url, platform, media_name, images, published_date, created_at, is_hidden) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, title, url, platform, media, payload, published_date, published_date, 1 if hidden else 0),
            )
            conn.commit()
        finally:
            conn.close()

    def add_asset(self, rel_dir, files, manifest=None):
        folder = self.assets / rel_dir
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (folder / name).write_bytes(data)
        if manifest is not None:
            (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return folder

    # ---- 1) 목록 대표 이미지: 로컬 보관본 최우선 ----
    def test_posts_list_prefers_local_asset_from_manifest(self):
        self.add_post(2369)
        self.add_asset("Tistory/frankler/1753", {"001.jpg": JPG, "002.png": PNO},
                       manifest={CDN_IDENTITY: "001.jpg", "blog.kakaocdn.net/other/img.png": "002.png"})
        resp = self.call("/api/posts?search=파손된 레이 도어")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        posts = resp.get_json()["posts"]
        self.assertEqual(posts[0]["id"], 2369)
        self.assertEqual(posts[0]["representative_image"], "/api/posts/2369/asset/001.jpg")

        # 로컬 자산 라우트: 실제 파일을 image/jpeg 200 으로
        img = self.call(posts[0]["representative_image"])
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.mimetype, "image/jpeg")
        self.assertEqual(img.data, JPG)
        self.assertIn("private", img.headers.get("Cache-Control", ""))
        img.close()

    def test_posts_list_falls_back_to_thumbnail_url_when_no_local_asset(self):
        self.add_post(2369)
        resp = self.call("/api/posts?search=파손된 레이 도어")
        self.assertEqual(resp.status_code, 200)
        preview = resp.get_json()["posts"][0]
        self.assertEqual(preview["representative_image"], "/api/posts/2369/thumbnail")

    def test_valid_remote_thumbnail_kept_when_no_local_asset(self):
        self.add_post(2369, images=[{"url": FRESH_CDN}])
        preview = self.call("/api/posts?search=파손된 레이 도어").get_json()["posts"][0]
        self.assertEqual(preview["representative_image"], FRESH_CDN)

    # ---- 2) thumbnail: 로컬 보관본 있으면 외부 요청 없이 로컬로 302 ----
    def test_thumbnail_redirects_to_local_asset_without_external_fetch(self):
        self.add_post(2369)
        self.add_asset("Tistory/frankler/1753", {"001.jpg": JPG}, manifest={CDN_IDENTITY: "001.jpg"})
        with mock.patch("requests.get", side_effect=AssertionError("로컬 보관본이 있으면 외부 페이지를 부르지 않아야 함")):
            resp = self.call("/api/posts/2369/thumbnail")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/api/posts/2369/asset/001.jpg")
        followed = self.call(resp.headers["Location"])
        self.assertEqual(followed.status_code, 200)
        self.assertTrue(followed.mimetype.startswith("image/"))
        followed.close()

    def test_thumbnail_still_refreshes_expired_remote_when_no_local_asset(self):
        self.add_post(2369)

        def fake_refresh(preview):
            return {**preview, "representative_image": FRESH_CDN}

        with mock.patch.object(dashboard_app, "_refresh_tistory_thumbnail", side_effect=fake_refresh):
            resp = self.call("/api/posts/2369/thumbnail")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], FRESH_CDN)

    # ---- 3) 로컬 자산 라우트 검증 ----
    def test_asset_route_serves_png_and_rejects_unsafe_or_missing(self):
        self.add_post(2369)
        self.add_asset("Tistory/frankler/1753", {"001.jpg": JPG, "002.png": PNO},
                       manifest={CDN_IDENTITY: "001.jpg"})
        ok = self.call("/api/posts/2369/asset/002.png")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.mimetype, "image/png")
        self.assertEqual(ok.data, PNO)
        self.assertEqual(ok.headers["X-Content-Type-Options"], "nosniff")
        ok.close()

        # manifest.json · 없는 파일 · 하위 경로 · 경로 이탈 · 사진이 아닌 확장자
        for name in ("manifest.json", "009.jpg", "sub/001.jpg", "../archive_index.db", "..%2F..%2Farchive_index.db",
                     "%2e%2e%2fmanifest.json", "001.txt"):
            r = self.call(f"/api/posts/2369/asset/{name}")
            self.assertIn(r.status_code, (404,), f"{name}: {r.status_code}")
        # 없는 글 · 로컬 보관본이 없는 글
        self.add_post(9999, url="https://frankler.tistory.com/9999")
        self.assertEqual(self.call("/api/posts/9999/asset/001.jpg").status_code, 404)
        self.assertEqual(self.call("/api/posts/123456/asset/001.jpg").status_code, 404)

    def test_asset_route_requires_login_like_thumbnail(self):
        self.add_post(2369)
        self.add_asset("Tistory/frankler/1753", {"001.jpg": JPG}, manifest={CDN_IDENTITY: "001.jpg"})
        anon = dashboard_app.app.test_client()
        assert_login_required(self, self.call("/api/posts/2369/asset/001.jpg", client=anon))
        assert_login_required(self, self.call("/api/posts/2369/thumbnail", client=anon))

    def test_asset_dir_cannot_escape_assets_root(self):
        # DB 값이 조작돼도 assets 밖을 보면 None
        row = {"platform": "Tistory", "media_name": "frankler", "url": "https://frankler.tistory.com/1753"}
        self.assertIsNone(dashboard_app._post_asset_dir(row))
        self.assertIsNone(dashboard_app._post_asset_dir({**row, "platform": "..", "media_name": ".."}))
        self.assertIsNone(dashboard_app._post_asset_dir({"platform": "", "media_name": "", "url": ""}))

    # ---- 4) manifest 폴백 · 네이버 보정 identity ----
    def test_fallback_to_first_numbered_file_without_manifest_match(self):
        # GitHubPages 처럼 images 가 비어 있는 글도 로컬 보관본의 첫 사진을 씁니다
        self.add_post(8123, platform="GitHubPages", media="boyinblue-GitHubPages",
                      url="https://boyinblue.github.io/diary/2024/05/13/test.html", images=[],
                      title="30분 단위 시간관리")
        self.add_asset("GitHubPages/boyinblue-GitHubPages/test", {"001.jpg": JPG, "002.png": PNO},
                       manifest={"boyinblue.github.io/assets/icon/menu.svg": "001.jpg"})
        preview = self.call("/api/posts?search=30분 단위 시간관리").get_json()["posts"][0]
        self.assertEqual(preview["representative_image"], "/api/posts/8123/asset/001.jpg")
        img = self.call(preview["representative_image"])
        self.assertEqual(img.status_code, 200)
        img.close()

        # 옛 보관본처럼 manifest 가 비어 있어도 가장 앞 번호 파일로 폴백
        self.add_post(5058, platform="NaverBlog", media="boyinblue",
                      url="https://blog.naver.com/boyinblue/223000000001",
                      images=[{"url": "https://blogthumb.pstatic.net/OLD/thumb.png"}], title="옛 네이버 글")
        self.add_asset("NaverBlog/boyinblue/223000000001", {"002.png": PNO, "003.jpg": JPG}, manifest={})
        preview = self.call("/api/posts?search=옛 네이버 글").get_json()["posts"][0]
        self.assertEqual(preview["representative_image"], "/api/posts/5058/asset/002.png")

    def test_naver_fixed_host_identity_matches_manifest(self):
        self.add_post(5059, platform="NaverBlog", media="boyinblue",
                      url="https://blog.naver.com/boyinblue/223000000002",
                      images=[{"url": "https://blogthumb.pstatic.net/AbC/123.png?type=w80_blur"}],
                      title="네이버 보정 대조")
        self.add_asset("NaverBlog/boyinblue/223000000002", {"002.png": PNO, "003.png": PNO},
                       manifest={"mblogthumb-phinf.pstatic.net/AbC/123.png": "003.png"})
        preview = self.call("/api/posts?search=네이버 보정 대조").get_json()["posts"][0]
        # 첫 번호 파일(002)이 아니라 보정된 identity 가 가리키는 003 을 고릅니다
        self.assertEqual(preview["representative_image"], "/api/posts/5059/asset/003.png")

    def test_worldclassproduct_skin_post_key_path(self):
        self.add_post(4147, platform="Tistory", media="worldclassproduct",
                      url="https://worldclassproduct.tistory.com/entry/abc-def", title="세곡달빛병원 와이파이",
                      images=[{"url": EXPIRED_CDN}])
        self.add_asset("Tistory/worldclassproduct/abc-def", {"001.png": PNO}, manifest={CDN_IDENTITY: "001.png"})
        preview = self.call("/api/posts?search=세곡달빛병원 와이파이").get_json()["posts"][0]
        self.assertEqual(preview["representative_image"], "/api/posts/4147/asset/001.png")
        img = self.call(preview["representative_image"])
        self.assertEqual(img.mimetype, "image/png")
        img.close()


if __name__ == "__main__":
    unittest.main()
