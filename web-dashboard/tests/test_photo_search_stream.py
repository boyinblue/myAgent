#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""⚡ 사진 검색(q=...) 속도 개선 — taken_at 인덱스 스캔 · COUNT 생략 · NDJSON 스트리밍 회귀 테스트

- GET /api/photos?q=... (sort 없음) 기본 정렬 = 최신 촬영순(taken_desc):
  ORDER BY p.taken_at DESC, p.id DESC → idx_photos_taken 인덱스 스캔(SCAN p USING INDEX idx_photos_taken),
  TEMP B-TREE 없음 · ORDER BY 에 natural_key 상관 서브쿼리 없음.
  같은 초(taken_at 동률)의 파일 이름 자연 숫자순은 받아온 페이지 안에서만 맞춥니다.
- sort 를 명시적으로 준 요청(sort=uploaded_desc 등)은 그 정렬을 존중하고, q 없이 들어온 기본 정렬도 예전처럼 최근 업로드순.
- 검색(q=...)은 COUNT(*) 전수 스캔을 하지 않고 per_page+1 조회로 has_more 를 정확히 판정합니다(total=None).
  q 없는 일반 목록·필터는 total 을 그대로 계산하고 has_more 도 함께 내려 줍니다.
- GET /api/photos/stream: NDJSON(meta → batch → done)으로 찾은 순서(=최신 촬영순)대로
  첫 5장 → 이후 15장 배치를 흘려보냅니다. 인증·관리자/권한·민감·숨김·allowed_tags 필터는 /api/photos 와 같습니다.
  has_more·total 판정, 다른 sort → 400 unsupported_sort, 잘린 스트림(클라이언트 disconnect) 시 연결 정리, 오류 이벤트.
- dashboard.html: 검색 시 ReadableStream + AbortController 로 배치를 도착하는 대로 붙이고(배너 "검색 중… N장" → "N장"/"N장+"),
  스트림 실패 시 /api/photos 로 폴백. 검색어 + 기본 정렬(uploaded_desc)이면 sort=taken_desc 로 요청.

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_photo_search_stream.py' -v
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
from _login_helper import assert_login_required, login_viewer, logout  # noqa: E402
import photo_index as pix  # noqa: E402
import photos  # noqa: E402

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    match = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if match is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return match.group(0)


class _TrackedConn:
    """연결이 실제로 닫혔는지 확인하기 위한 얇은 프록시 (스트림이 끝나거나 끊겼을 때 conn.close())."""

    def __init__(self, conn):
        self._conn = conn
        self.closed = False

    def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    def close(self):
        self.closed = True
        try:
            self._conn.close()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _PhotoSearchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "photo_index.db"
        conn = pix.connect(self.db_path)
        conn.execute("INSERT INTO media (id, name, fs_uuid, fs_type, label) VALUES (1, 'SSD', 'u', 'ext4', 'SSD')")
        conn.commit()
        conn.close()
        self.traces = []
        self.connections = []
        self._n = 0
        self.client = dashboard_app.app.test_client()
        login_viewer(self.client)
        p = mock.patch.object(photos, "_db", side_effect=self._fresh_db)
        p.start()
        self.addCleanup(p.stop)

    def _fresh_db(self):
        conn = pix.connect(self.db_path)
        conn.create_function("shuffle_key", 2, pix.shuffle_key, deterministic=True)
        try:
            conn.set_trace_callback(self.traces.append)
        except Exception:
            pass
        tracked = _TrackedConn(conn)
        self.connections.append(tracked)
        return tracked, {"media": [], "db_path": self.db_path}

    def add_photo(self, taken_at, indexed_at=None, file_name=None, *, rel_dir="beach", q_marker=None,
                  tags=(), sensitive=False, hidden=False, caption=None):
        self._n += 1
        sha = hashlib.sha256(f"photo-search-{self._n}".encode()).hexdigest()
        file_name = file_name or f"IMG_{self._n}.JPG"
        rel = f"{rel_dir}/{file_name}"
        conn = pix.connect(self.db_path)
        try:
            pid = conn.execute(
                "INSERT INTO photos (sha256, size_bytes, format, media_type, taken_at, first_indexed_at) "
                "VALUES (?, 100, 'JPEG', 'image', ?, ?)",
                (sha, taken_at, indexed_at or "2026-12-20T00:00:00+00:00")).lastrowid
            conn.execute(
                "INSERT INTO photo_files (photo_id, media_id, rel_path, file_name, missing) VALUES (?, 1, ?, ?, 0)",
                (pid, rel, file_name))
            conn.executemany("INSERT INTO photo_tags (sha256, tag, source) VALUES (?, ?, 'ai')",
                             [(sha, t) for t in tags])
            if caption is not None:
                conn.execute("INSERT INTO photo_ai (sha256, caption) VALUES (?, ?)", (sha, caption))
            if sensitive:
                pix.mark_sensitive(conn, [sha])
            if hidden:
                pix.mark_hidden(conn, [sha])
            conn.commit()
            return pid
        finally:
            conn.close()

    def make_admin(self, on=True):
        with self.client.session_transaction() as sess:
            if on:
                sess["admin_authenticated"] = True
                sess["admin_last_active"] = time.time()
            else:
                sess.pop("admin_authenticated", None)
                sess.pop("admin_last_active", None)

    def call(self, method, path, **kw):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            return getattr(self.client, method)(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, **kw)

    def get_json(self, path):
        resp = self.call("get", path)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300])
        return resp.get_json()

    def plan_text(self, sql):
        conn = pix.connect(self.db_path)
        try:
            rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        finally:
            conn.close()
        return " | ".join(str(r[-1]) for r in rows)

    def stream_events(self, params=None, raw_query=""):
        """NDJSON 스트림 응답을 모두 읽어 이벤트 목록으로 돌려줍니다. 반환: (status, events, resp)."""
        query = raw_query or (urlencode(params) if params else "")
        path = f"/api/photos/stream{('?' + query) if query else ''}"
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get(path, environ_base={"REMOTE_ADDR": "127.0.0.1"}, buffered=False)
            if resp.status_code != 200 or resp.mimetype != "application/x-ndjson":
                return resp.status_code, None, resp
            events = []
            buf = ""
            for chunk in resp.response:
                if isinstance(chunk, bytes):
                    chunk = chunk.decode("utf-8")
                buf += chunk
                lines = buf.split("\n")
                buf = lines.pop()
                for line in lines:
                    if line.strip():
                        events.append(json.loads(line))
            if buf.strip():
                events.append(json.loads(buf))
            return resp.status_code, events, resp


class PhotoSearchApiTest(_PhotoSearchBase):
    def test_taken_desc_uses_taken_index_without_temp_btree_and_skips_count(self):
        for i in range(5):
            self.add_photo(f"2025-05-0{i + 1}T10:00:00", indexed_at=f"2026-12-0{i + 1}T00:00:00+00:00")
        self.traces.clear()
        data = self.get_json("/api/photos?q=beach&per_page=2")
        traced = list(self.traces)
        selects = [s for s in traced if "ORDER BY p.taken_at DESC, p.id DESC" in s]
        self.assertTrue(selects, "taken_desc 인덱스 순서 쿼리가 실행되지 않았습니다: " + repr(traced[-5:]))
        sql = selects[0]
        order_part = sql.split("ORDER BY", 1)[1]
        self.assertNotIn("natural_key", order_part)
        self.assertNotIn("IS NULL", order_part.split("LIMIT")[0])
        plan = self.plan_text(sql)
        self.assertIn("USING INDEX idx_photos_taken", plan)
        self.assertNotIn("TEMP B-TREE", plan)
        # 검색(q=...)에서는 COUNT(*) 전수 스캔을 하지 않습니다
        self.assertFalse([s for s in traced if s.lstrip().upper().startswith("SELECT COUNT(*) FROM PHOTOS P WHERE")],
                         "검색 요청에서 COUNT(*) 가 실행되었습니다")
        self.assertIsNone(data["total"])
        self.assertTrue(data["has_more"])

    def test_q_defaults_to_taken_desc_and_explicit_sort_is_honored(self):
        newest_taken = self.add_photo("2026-12-20T10:00:00", indexed_at="2026-01-01T00:00:00+00:00")
        newest_uploaded = self.add_photo("2021-01-01T10:00:00", indexed_at="2026-12-24T00:00:00+00:00")
        mid = self.add_photo("2023-06-01T10:00:00", indexed_at="2026-06-01T00:00:00+00:00")

        # q 만 있으면(sort 없음) 최신 촬영순
        got = self.get_json("/api/photos?q=beach&per_page=60")
        self.assertEqual([it["id"] for it in got["items"]], [newest_taken, mid, newest_uploaded])
        # sort 를 명시적으로 준 경우는 그대로 존중
        got = self.get_json("/api/photos?q=beach&sort=uploaded_desc&per_page=60")
        self.assertEqual([it["id"] for it in got["items"]], [newest_uploaded, mid, newest_taken])
        got = self.get_json("/api/photos?q=beach&sort=taken_desc&per_page=60")
        self.assertEqual([it["id"] for it in got["items"]], [newest_taken, mid, newest_uploaded])
        # q 가 없으면 예전 기본 정렬(최근 업로드순) 그대로
        got = self.get_json("/api/photos?per_page=60")
        self.assertEqual([it["id"] for it in got["items"]], [newest_uploaded, mid, newest_taken])

    def test_q_search_has_more_from_per_page_plus_one_and_no_total(self):
        ids = [self.add_photo(f"2025-01-0{i + 1}T09:00:00") for i in range(5)]
        page1 = self.get_json("/api/photos?q=beach&per_page=2&page=1")
        self.assertEqual([it["id"] for it in page1["items"]], [ids[4], ids[3]])
        self.assertIsNone(page1["total"])
        self.assertTrue(page1["has_more"])
        page2 = self.get_json("/api/photos?q=beach&per_page=2&page=2")
        self.assertEqual([it["id"] for it in page2["items"]], [ids[2], ids[1]])
        self.assertTrue(page2["has_more"])
        page3 = self.get_json("/api/photos?q=beach&per_page=2&page=3")
        self.assertEqual([it["id"] for it in page3["items"]], [ids[0]])
        self.assertFalse(page3["has_more"])

        # q 가 없는 일반 목록은 total 을 그대로 계산하고 has_more 도 함께 내려 줍니다 (기존 계약 유지)
        plain = self.get_json("/api/photos?per_page=2&page=1")
        self.assertEqual(plain["total"], 5)
        self.assertTrue(plain["has_more"])
        plain_last = self.get_json("/api/photos?per_page=2&page=3")
        self.assertEqual(plain_last["total"], 5)
        self.assertFalse(plain_last["has_more"])
        self.assertEqual(len(plain_last["items"]), 1)

    def test_q_taken_desc_same_second_natural_filename_tie_break(self):
        a = self.add_photo("2025-06-15T14:45:38", file_name="IMG_99.JPG")
        b = self.add_photo("2025-06-15T14:45:38", file_name="IMG_100.JPG")
        other = self.add_photo("2025-06-15T14:45:39", file_name="IMG_1.JPG")
        got = self.get_json("/api/photos?q=beach&per_page=60")
        self.assertEqual([it["file_name"] for it in got["items"]], ["IMG_1.JPG", "IMG_100.JPG", "IMG_99.JPG"])
        self.assertEqual(got["items"][0]["id"], other)

    def test_q_search_finds_caption_tag_and_note_sources_like_before(self):
        in_name = self.add_photo("2025-01-01T09:00:00", file_name="sunset_beach.JPG")
        in_caption = self.add_photo("2025-01-02T09:00:00", caption="바닷가 beach 풍경")
        in_tag = self.add_photo("2025-01-03T09:00:00", tags=("beach",))
        self.add_photo("2025-01-04T09:00:00", file_name="unrelated.JPG", rel_dir="other", caption="다른 사진")
        got = self.get_json("/api/photos?q=beach&per_page=60")
        self.assertEqual({it["id"] for it in got["items"]}, {in_name, in_caption, in_tag})
        # 결과는 최신 촬영순
        self.assertEqual([it["id"] for it in got["items"]], [in_tag, in_caption, in_name])


class PhotoSearchStreamTest(_PhotoSearchBase):
    def test_stream_requires_auth_and_admin_only_filters(self):
        logout(self.client)
        resp = self.call("get", "/api/photos/stream?q=beach")
        assert_login_required(self, resp)
        login_viewer(self.client)
        for params in ({"hidden_only": "1"}, {"sensitive_only": "1"}, {"has": "hidden"},
                       {"has": "sensitive"}, {"has": "missing"}):
            resp = self.call("get", f"/api/photos/stream?{urlencode(params)}")
            self.assertEqual(resp.status_code, 403, params)
            self.assertEqual((resp.get_json() or {}).get("code"), "admin_required", params)

    def test_stream_rejects_unsupported_sort(self):
        resp = self.call("get", "/api/photos/stream?q=beach&sort=name_asc")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual((resp.get_json() or {}).get("code"), "unsupported_sort")

    def test_stream_batches_progressively_and_reports_has_more(self):
        ids = [self.add_photo(f"2025-03-01T10:{i:02d}:00") for i in range(23)]
        status, events, resp = self.stream_events({"q": "beach", "per_page": 60})
        self.assertEqual(status, 200)
        self.assertEqual(resp.mimetype, "application/x-ndjson")
        self.assertEqual(events[0], {"type": "meta", "page": 1, "per_page": 60, "sort": "taken_desc"})
        batches = [e for e in events if e["type"] == "batch"]
        self.assertEqual([len(b["items"]) for b in batches], [5, 15, 3])   # 첫 5장 → 이후 15장
        self.assertEqual([b["count"] for b in batches], [5, 20, 23])
        streamed = [it["id"] for b in batches for it in b["items"]]
        self.assertEqual(streamed, list(reversed(ids)))   # 최신 촬영순 = 찾은 순서 그대로
        self.assertEqual(events[-1], {"type": "done", "page": 1, "count": 23, "has_more": False, "total": 23})

        # per_page 보다 더 있으면 has_more=True · total=null (COUNT 생략)
        status, events, _ = self.stream_events({"q": "beach", "per_page": 20})
        self.assertEqual(status, 200)
        batches = [e for e in events if e["type"] == "batch"]
        self.assertEqual([len(b["items"]) for b in batches], [5, 15])
        self.assertEqual(events[-1], {"type": "done", "page": 1, "count": 20, "has_more": True, "total": None})

        # 다음 페이지는 이어서 — 같은 순서의 21~23번째
        status, events, _ = self.stream_events({"q": "beach", "per_page": 20, "page": 2})
        self.assertEqual(status, 200)
        items = [it["id"] for e in events if e["type"] == "batch" for it in e["items"]]
        self.assertEqual(items, list(reversed(ids))[20:])
        self.assertEqual(events[-1]["has_more"], False)
        self.assertEqual(events[-1]["total"], 3)

        # 정확히 per_page 장이면 per_page+1 번째 한 장으로 has_more 를 정확히 판정
        for i in range(2):
            self.add_photo(f"2025-04-0{i + 1}T10:00:00", rel_dir="beach2")
        status, events, _ = self.stream_events({"q": "beach2", "per_page": 2})
        self.assertEqual([len(e["items"]) for e in events if e["type"] == "batch"], [2])
        self.assertEqual(events[-1], {"type": "done", "page": 1, "count": 2, "has_more": False, "total": 2})

    def test_stream_same_second_natural_filename_tie_break(self):
        self.add_photo("2025-06-15T14:45:38", file_name="IMG_99.JPG")
        self.add_photo("2025-06-15T14:45:38", file_name="IMG_100.JPG")
        status, events, _ = self.stream_events({"q": "beach", "per_page": 60})
        self.assertEqual(status, 200)
        names = [it["file_name"] for e in events if e["type"] == "batch" for it in e["items"]]
        self.assertEqual(names, ["IMG_100.JPG", "IMG_99.JPG"])

    def test_stream_matches_plain_list_visibility_and_allowed_tags(self):
        normal1 = self.add_photo("2025-02-01T10:00:00")
        normal2 = self.add_photo("2025-02-02T10:00:00")
        sens = self.add_photo("2025-02-03T10:00:00", sensitive=True)
        hid = self.add_photo("2025-02-04T10:00:00", hidden=True)
        allowed = self.add_photo("2025-02-05T10:00:00", tags=("선우",))
        tagged_other = self.add_photo("2025-02-06T10:00:00", tags=("다른사람",))

        def plain_ids(**params):
            params.setdefault("q", "beach")
            params.setdefault("per_page", 60)
            data = self.get_json("/api/photos?" + urlencode(params))
            return [it["id"] for it in data["items"]]

        def stream_ids(**params):
            params.setdefault("q", "beach")
            params.setdefault("per_page", 60)
            status, events, _ = self.stream_events(params)
            self.assertEqual(status, 200)
            return [it["id"] for e in events if e["type"] == "batch" for it in e["items"]]

        # 비관리자 기본: 민감·숨김 제외 — /api/photos 와 같은 결과·같은 순서
        expected = [tagged_other, allowed, normal2, normal1]
        self.assertEqual(plain_ids(), expected)
        self.assertEqual(stream_ids(), expected)
        self.assertNotIn(sens, stream_ids())
        self.assertNotIn(hid, stream_ids())
        # show_sensitive=1 · show_hidden=1 은 비관리자에게 무시됩니다 (두 엔드포인트 모두)
        self.assertEqual(stream_ids(show_sensitive=1, show_hidden=1), plain_ids(show_sensitive=1, show_hidden=1))
        self.assertEqual(stream_ids(show_sensitive=1, show_hidden=1), expected)

        # 관리자: 함께 보기 옵션을 준 만큼만 같게 열립니다
        self.make_admin(True)
        for params in ({}, {"show_sensitive": 1}, {"show_hidden": 1}, {"show_sensitive": 1, "show_hidden": 1},
                       {"hidden_only": 1}, {"sensitive_only": 1}):
            self.assertEqual(stream_ids(**params), plain_ids(**params), params)
        self.assertIn(hid, stream_ids(hidden_only=1))
        self.assertIn(sens, stream_ids(sensitive_only=1))

        # 비관리자 허용 태그(allowed_tags): 허용 태그가 붙은 사진만 (두 엔드포인트 모두 같음)
        self.make_admin(False)
        with mock.patch.dict(photos._auth, {"allowed_tags": lambda: ["선우"]}):
            self.assertEqual(stream_ids(), [allowed])
            self.assertEqual(plain_ids(), [allowed])
        # 관리자는 allowed_tags 와 무관하게 전체 — 검색(q)에는 민감 사진도 잠긴 카드로 함께 나옵니다
        self.make_admin(True)
        with mock.patch.dict(photos._auth, {"allowed_tags": lambda: ["선우"]}):
            self.assertEqual(stream_ids(), plain_ids())
            self.assertEqual(set(stream_ids()), set(expected) | {sens})

    def test_admin_search_includes_locked_sensitive_and_blurred_route(self):
        normal = self.add_photo("2025-02-01T10:00:00")
        sens = self.add_photo("2025-02-03T10:00:00", sensitive=True)
        hid_sens = self.add_photo("2025-02-04T10:00:00", sensitive=True, hidden=True)

        # 비관리자: 검색(q=...)에도 민감 사진은 0건, show_sensitive=1 은 무시
        for params in ({"q": "beach"}, {"q": "beach", "show_sensitive": 1}):
            data = self.get_json("/api/photos?" + urlencode(params))
            self.assertNotIn(sens, [it["id"] for it in data["items"]])

        self.make_admin(True)
        # 관리자 검색: 민감 사진이 sensitive·locked_sensitive 로 포함, 숨김 민감은 제외
        data = self.get_json("/api/photos?" + urlencode({"q": "beach", "per_page": 60}))
        by_id = {it["id"]: it for it in data["items"]}
        self.assertIn(sens, by_id)
        self.assertIn(normal, by_id)
        self.assertNotIn(hid_sens, by_id)
        self.assertEqual((by_id[sens]["sensitive"], by_id[sens]["locked_sensitive"]), (True, True))
        self.assertEqual((by_id[normal]["sensitive"], by_id[normal]["locked_sensitive"]), (False, False))
        # 스트림도 같은 결과
        status, events, _ = self.stream_events({"q": "beach", "per_page": 60})
        self.assertEqual(status, 200)
        stream_items = {it["id"]: it for e in events if e["type"] == "batch" for it in e["items"]}
        self.assertEqual((stream_items[sens]["sensitive"], stream_items[sens]["locked_sensitive"]), (True, True))
        self.assertNotIn(hid_sens, stream_items)

        # show_sensitive=1 이면 잠금이 풀린 것으로 표시 (locked_sensitive=False)
        data = self.get_json("/api/photos?" + urlencode({"q": "beach", "show_sensitive": 1}))
        by_id = {it["id"]: it for it in data["items"]}
        self.assertEqual((by_id[sens]["sensitive"], by_id[sens]["locked_sensitive"]), (True, False))
        # sensitive_only·has=sensitive 는 예전처럼 show_sensitive 와 같음
        for params in ({"sensitive_only": 1}, {"has": "sensitive"}):
            data = self.get_json("/api/photos?" + urlencode(params))
            items = {it["id"]: it for it in data["items"]}
            self.assertIn(sens, items)
            self.assertEqual((items[sens]["sensitive"], items[sens]["locked_sensitive"]), (True, False))

        # q 없이 관리자 일반 목록은 예전처럼 민감 사진이 빠짐 (잠긴 카드 기능은 검색에만)
        data = self.get_json("/api/photos?" + urlencode({"per_page": 60}))
        self.assertNotIn(sens, [it["id"] for it in data["items"]])

    def test_blurred_route_admin_only_no_store(self):
        sens = self.add_photo("2025-02-03T10:00:00", sensitive=True)
        normal = self.add_photo("2025-02-04T10:00:00")
        self.make_admin(True)
        with mock.patch.object(photos, "blurred_preview", return_value=b"\xff\xd8\xff\xe0blur") as blur:
            resp = self.call("get", f"/api/photos/{sens}/blurred")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/jpeg")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertTrue(resp.get_data().startswith(b"\xff\xd8"))
        self.assertEqual(blur.call_args[0][2], sens)
        # 민감 사진이 아닌 사진· 만들 수 없는 사진은 404
        with mock.patch.object(photos, "blurred_preview", return_value=None):
            self.assertEqual(self.call("get", f"/api/photos/{normal}/blurred").status_code, 404)
        # 비관리자 로그인 사용자는 403 admin_required, 미로그인은 401 login_required (로그인 관문)
        self.make_admin(False)
        resp = self.call("get", f"/api/photos/{sens}/blurred")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual((resp.get_json() or {}).get("code"), "admin_required")
        logout(self.client)
        resp = self.call("get", f"/api/photos/{sens}/blurred")
        assert_login_required(self, resp)

    def test_stream_truncated_client_closes_generator_and_connection(self):
        for i in range(12):
            self.add_photo(f"2025-05-01T10:{i:02d}:00")
        self.connections.clear()
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/photos/stream?q=beach&per_page=60",
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"}, buffered=False)
            self.assertEqual(resp.status_code, 200)
            it = resp.response.__iter__()
            first = next(it)
            self.assertIn(b'"type":"meta"', first if isinstance(first, bytes) else first.encode("utf-8"))
            first_batch = next(it)
            self.assertIn(b'"type":"batch"', first_batch if isinstance(first_batch, bytes) else first_batch.encode("utf-8"))
            self.assertTrue(self.connections and all(not c.closed for c in self.connections))
            resp.close()   # 클라이언트가 스트림을 중간에 끊음 → GeneratorExit → finally 가 연결을 닫아야 합니다
        self.assertTrue(self.connections)
        self.assertTrue(all(c.closed for c in self.connections), "끊긴 스트림의 DB 연결이 닫히지 않았습니다")

    def test_stream_yields_error_event_when_query_fails_mid_stream(self):
        self.add_photo("2025-05-01T10:00:00")
        real = photos._photo_summaries

        def boom(conn, rows, admin, weights=None, cfg=None):
            raise photos.sqlite3.OperationalError("database is locked")

        with mock.patch.object(photos, "_photo_summaries", side_effect=boom):
            status, events, _ = self.stream_events({"q": "beach", "per_page": 60})
        self.assertEqual(status, 200)
        self.assertEqual(events[0]["type"], "meta")
        self.assertEqual(events[-1]["type"], "error")
        self.assertEqual(events[-1]["code"], "db_busy")
        self.assertIs(photos._photo_summaries, real if not isinstance(real, mock.Mock) else photos._photo_summaries)
        # 오류 뒤에도 연결은 정리됩니다
        self.assertTrue(all(c.closed for c in self.connections))


class PhotoSearchFrontendTest(unittest.TestCase):
    def test_template_wires_stream_abort_and_fallback(self):
        load = _fn("loadPhotoSearchStream")
        self.assertIn("/api/photos/stream?", load)
        self.assertIn("new AbortController()", load)
        self.assertIn("controller.signal", load)
        self.assertIn("resp.body.getReader()", load)
        self.assertIn("new TextDecoder('utf-8')", load)
        self.assertIn("{ stream: true }", load)
        self.assertIn("ev.type === 'batch'", load)
        self.assertIn("ev.type === 'done'", load)
        self.assertIn("ev.type === 'error'", load)
        self.assertIn("AbortError", load)
        self.assertIn("return 'fallback'", load)
        self.assertIn("검색 중… ${shown.toLocaleString()}장", load)
        self.assertIn("${shown.toLocaleString()}장+", load)
        # 이전 검색은 AbortController 로 취소 · reloadPhotos 가 먼저 스트림을 끊습니다
        cancel = _fn("cancelPhotoSearchStream")
        self.assertIn("photoState.searchAbort.abort()", cancel)
        self.assertIn("photoState.searchSeq", cancel)
        self.assertIn("cancelPhotoSearchStream();", _fn("reloadPhotos"))
        # loadMorePhotos: 검색 + taken_desc 면 스트림, 실패 시 /api/photos 로 안전 폴백
        load_more = _fn("loadMorePhotos")
        self.assertIn("loadPhotoSearchStream(reset)", load_more)
        self.assertIn("loadPhotoSearchJson(true)", load_more)
        self.assertIn("photoEffectiveSort() === 'taken_desc'", load_more)
        json_load = _fn("loadPhotoSearchJson")
        self.assertIn("/api/photos?", json_load)
        self.assertIn("data.has_more", json_load)
        self.assertIn("${data.items.length.toLocaleString()}장+", json_load)

    def test_locked_sensitive_blurred_card_click_and_temp_unlock(self):
        cell = _fn("photoCell")
        # 잠긴 민감 카드는 서버 흐린 미리보기(/blurred)를 쓰고 클릭 안내 배지를 붙입니다
        self.assertIn("locked-sensitive", cell)
        self.assertIn("/api/photos/${item.id}/blurred", cell)
        self.assertIn("🔒 클릭해서 보기", cell)
        self.assertIn("lockedSensitive ? '' : photoGifPreviewAttrs(gifItem)", cell)
        self.assertIn(".photo-cell.locked-sensitive", TEMPLATE)
        self.assertIn(".photo-cell .photo-lock-badge", TEMPLATE)
        click = _fn("onPhotoClick")
        self.assertIn("locked_sensitive", click)
        self.assertIn("trackPhotoClick(id);", click)
        self.assertIn("openPhotoViewer(id);", click)
        opener = _fn("openPhotoViewer")
        self.assertIn("photoState.showSensitive = true;", opener)
        self.assertIn("photoState.viewerTempSensitive = true;", opener)
        self.assertLess(opener.index("viewerTempSensitive"), opener.index("loadViewerNeighbors(id, token)"))
        self.assertLess(opener.index("viewerTempSensitive"), opener.index("showViewerImage(id"))
        closer = _fn("closePhotoViewer")
        self.assertIn("if (photoState.viewerTempSensitive)", closer)
        self.assertIn("photoState.showSensitive = false;", closer)
        self.assertIn("renderPhotoLock();", closer)

    def test_photo_params_sends_taken_desc_for_search_default_sort(self):
        params = _fn("photoParams")
        self.assertIn("['sort', 'photoSort']", params)   # 기존 목록 항목 유지
        self.assertIn("val('photoSort') === 'uploaded_desc' && !photoState.sortPicked", params)
        self.assertIn("p.set('sort', 'taken_desc')", params)
        # 정렬을 직접 고르면 표시(캡처 단계 — 인라인 onchange 보다 먼저)
        self.assertIn("e.target.id === 'photoSort') photoState.sortPicked = true", TEMPLATE)
        self.assertIn("photoState.sortPicked = false;", _fn("resetPhotoFilterInputs"))
        eff = _fn("photoEffectiveSort")
        self.assertIn("return 'taken_desc';", eff)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_new_stream_js_functions_parse_and_effective_sort(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var elVals = { photoSort: {value: 'uploaded_desc'}, photoQuery: {value: 'beach'} };
          var document = { getElementById: function (id) { return elVals[id] || null; } };
          var photoState = { sortPicked: false, searchAbort: null, searchSeq: 0 };
        """)
        for name in ("photoEffectiveSort", "photoStreamSupported", "cancelPhotoSearchStream",
                     "photoSetSearchBanner", "loadPhotoSearchStream", "loadPhotoSearchJson"):
            ctx.eval(_fn(name))   # 문법 오류가 있으면 여기서 실패
        self.assertEqual(ctx.eval("photoEffectiveSort()"), "taken_desc")
        ctx.eval("photoState.sortPicked = true;")
        self.assertEqual(ctx.eval("photoEffectiveSort()"), "uploaded_desc")
        ctx.eval("photoState.sortPicked = false; elVals.photoSort.value = 'name_asc';")
        self.assertEqual(ctx.eval("photoEffectiveSort()"), "name_asc")
        ctx.eval("elVals.photoQuery.value = '';")
        self.assertEqual(ctx.eval("photoEffectiveSort()"), "name_asc")
        # 취소하면 진행 중이던 AbortController 를 abort 하고 세대 번호를 올립니다
        ctx.eval("var __aborted = false; photoState.searchAbort = { abort: function () { __aborted = true; } }; photoState.searchSeq = 3;")
        ctx.eval("cancelPhotoSearchStream();")
        self.assertTrue(ctx.eval("__aborted"))
        self.assertIsNone(ctx.eval("photoState.searchAbort"))
        self.assertEqual(ctx.eval("photoState.searchSeq"), 4)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_photo_params_quickjs_search_sort_override(self):
        ctx = quickjs.Context()
        ctx.eval("""
          function URLSearchParams(init) { this._p = {}; if (init) Object.keys(init).forEach(function (k) { this._p[k] = String(init[k]); }, this); }
          URLSearchParams.prototype.set = function (k, v) { this._p[k] = String(v); };
          URLSearchParams.prototype.toString = function () {
            var self = this;
            return Object.keys(self._p).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(self._p[k]); }).join('&');
          };
          var elVals = {};
          ['photoYear','photoMonth','photoCamera','photoFolder','photoSort','photoQuery',
           'photoFrom','photoTo','photoType','photoTag','photoHas','photoDistance'].forEach(function (id) {
            elVals[id] = { value: '' };
          });
          elVals.photoSort.value = 'uploaded_desc';
          elVals.photoQuery.value = '세진';
          var document = { getElementById: function (id) { return elVals[id] || null; } };
          var photoState = { mode: 'all', seed: 123, dir: null, admin: false, showSensitive: false, showHidden: false };
          function photoSensitiveOn() { return false; }
          function photoHiddenOn() { return false; }
        """)
        ctx.eval(_fn("photoParams"))
        # 검색어 + 기본 정렬(uploaded_desc) → 최신 촬영순(taken_desc)으로 요청
        out = ctx.eval("photoParams()")
        self.assertIn("sort=taken_desc", out)
        self.assertIn("q=", out)
        # 사용자가 정렬을 직접 고르면 그 정렬을 그대로
        ctx.eval("photoState.sortPicked = true;")
        self.assertIn("sort=uploaded_desc", ctx.eval("photoParams()"))
        ctx.eval("photoState.sortPicked = false; elVals.photoSort.value = 'name_asc';")
        self.assertIn("sort=name_asc", ctx.eval("photoParams()"))
        # 검색어가 없으면 기본 정렬 그대로
        ctx.eval("elVals.photoSort.value = 'uploaded_desc'; elVals.photoQuery.value = '';")
        self.assertIn("sort=uploaded_desc", ctx.eval("photoParams()"))
        self.assertNotIn("sort=taken_desc", ctx.eval("photoParams()"))


if __name__ == "__main__":
    unittest.main()
