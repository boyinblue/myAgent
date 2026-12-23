#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🏠 /homepage (옛 제로보드 홈페이지 복원) 테스트 — 복원·권한·글쓰기·파일 노출 범위

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_homepage.py' -v
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import homepage  # noqa: E402
from _login_helper import login_viewer, logout  # noqa: E402

EPOCH = 1127296374              # 2005-09-21 18:52:54 KST
SHIFT = 9 * 3600                # 원본 디스크처럼 파일 시각이 9시간 밀린 상태
GIF = b"GIF89a" + b"0" * 20


class HomepageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="myagent-homepage-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "Homepage"
        self._file("library.php", b'<? $mysql_password = "topsecret"; ?>')
        self._file("notice.html", "<pre>\n리뉴얼 중입니다.\n<a href=edit.php>[Modify]</a>\n</pre>".encode("cp949"))
        self._file("bbs/skin/bbs/t.gif", GIF)
        self._file("bbs/skin/bbs/setup.php", b"<? secret ?>")
        self._file("bbs/data/__zbSessionTMP/sess_1", b"ip")
        self._file(f"bbs/data/images/{EPOCH}/Han.gif", GIF, EPOCH)
        self._file("bbs/data/study/A.pdf", b"%PDF", EPOCH + 100)
        self._file("bbs/data/study/B.pdf", b"%PDF", EPOCH + 100)
        self._file("bbs/data/pds/연습장.hwp", b"hwp", EPOCH + 200)
        self._file("bbs/data/pds/tool.exe", b"MZ", EPOCH + 300)
        self._file("bbs/data/pds/Thumbs.db", b"x", EPOCH)
        for name, value in {"_root_override": self.root, "DB_PATH": self.tmp / "homepage.db",
                            "UPLOAD_DIR": self.tmp / "files"}.items():
            patch = mock.patch.object(homepage, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = login_viewer(dashboard_app.app.test_client())

    def _file(self, name, data, when=EPOCH):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (when + SHIFT,) * 2)

    def _admin(self, on=True):
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = on

    def _text(self, url, status=200, **kw):
        resp = self.client.get("/homepage" + url, **kw)
        self.assertEqual(resp.status_code, status, url)
        return resp.get_data(as_text=True)

    def _row(self, sql, *args):
        with homepage.open_db() as conn:
            return conn.execute(sql, args).fetchone()

    def _file_id(self, name):
        return self._row("SELECT id FROM files WHERE name = ?", name)["id"]

    def test_login_required_and_returns_after_login(self):
        logout(self.client)
        resp = self.client.get("/homepage/board/study?page=2")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/?next=/homepage/board/study?page%3D2"), resp.headers["Location"])
        self.assertIn("/?next=/homepage", self.client.get("/homepage").headers["Location"])

    def test_import_restores_posts_with_corrected_time(self):
        self.assertIn("리뉴얼 중입니다.", self._text("/"))
        self.assertNotIn("Modify", self._text("/"))
        post = self._row("SELECT * FROM posts WHERE board = 'images'")
        self.assertEqual((post["subject"], post["reg_date"], post["restored"]), ("Han", EPOCH, 1))
        self.assertEqual(self._row("SELECT subject FROM posts WHERE board = 'study'")[0], "A / B")
        self.assertEqual(self._row("SELECT COUNT(*) FROM files")[0], 5)
        self._text("/")     # 다시 열어도 또 복원하지 않습니다
        self.assertEqual(self._row("SELECT COUNT(*) FROM posts")[0], 4)

    def test_missing_disk_then_connected(self):
        homepage._root_override = self.tmp / "nowhere"
        self.assertIn("연결되어 있지 않아", self._text("/"))
        homepage._root_override = self.root
        self.assertIn("연습장", self._text("/board/pds"))

    def test_private_menu_is_admin_only(self):
        self._text("/")
        post = self._row("SELECT id FROM posts WHERE board = 'images'")["id"]
        urls = ["/board/images", "/board/diary", f"/view/{post}", f"/file/{self._file_id('Han.gif')}", "/memo", "/link", "/etc",
                "/etc/mp3", "/etc/colorref", "/write/study"]
        for url in urls:
            self._text(url, 403)
        self.assertEqual(self.client.post(f"/homepage/view/{post}/comment", data={"memo": "x"}).status_code, 403)
        self.assertNotIn("[Private]", self._text("/"))
        self._admin()
        for url in urls[:7]:
            self._text(url)
        self.assertIn("[Private]", self._text("/"))

    def test_only_registered_files_and_skin_images_are_served(self):
        self._text("/")
        self._admin()
        for url in ["/skin/bbs/setup.php", "/skin/../data/images/1127296374/Han.gif", "/skin/%2e%2e/%2e%2e/library.php",
                    "/library.php", "/bbs/data/__zbSessionTMP/sess_1", "/file/999", "/board/nope"]:
            self._text(url, 404)
        self._text("/skin/bbs/t.gif")
        with homepage.open_db() as conn, conn:
            conn.execute("UPDATE files SET path = '../../library.php' WHERE name = 'A.pdf'")
        self._text(f"/file/{self._file_id('A.pdf')}", 404)

    def test_downloads(self):
        self._text("/")
        resp = self.client.get(f"/homepage/file/{self._file_id('연습장.hwp')}")
        self.assertEqual(resp.data, b"hwp")
        self.assertTrue(resp.headers["Content-Disposition"].startswith("attachment"))
        exe = f"/file/{self._file_id('tool.exe')}"
        self._text(exe, 403)
        self._admin()
        self._text(exe)

    def test_admin_writes_and_text_is_escaped(self):
        data = {"subject": "<b>제목</b>", "memo": "<script>alert(1)</script>"}
        self.assertEqual(self.client.post("/homepage/write/study", data=data).status_code, 403)
        self._admin()
        resp = self.client.post("/homepage/write/study", data=data)
        self.assertEqual(resp.status_code, 302)
        url = resp.headers["Location"].split("/homepage", 1)[1]
        self.assertNotIn("<script>alert", self._text(url))
        self._admin(False)
        self.client.post("/homepage" + url + "/comment", data={"memo": "댓글이요"})
        self.assertIn("댓글이요", self._text(url))
        self.assertEqual(self.client.post("/homepage" + url + "/delete").status_code, 403)
        self.assertIn("제목", self._text("/board/study?keyword=제목"))
        self.assertIn("검색 결과가 없습니다", self._text("/board/study?keyword=%25"))
        self._admin()
        self.client.post("/homepage" + url + "/delete")
        self._text(url, 404)

    def test_upload(self):
        self._admin()
        files = [(io.BytesIO(GIF), "../../낙타.gif"), (io.BytesIO(b"<script>"), "x.html"), (io.BytesIO(b"3"), "3.txt")]
        resp = self.client.post("/homepage/write/picture", data={"subject": "사진", "file": files})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._row("SELECT COUNT(*) FROM files WHERE path LIKE 'upload:%'")[0], 2)
        self._admin(False)
        image = self.client.get(f"/homepage/file/{self._file_id('낙타.gif')}")
        self.assertEqual((image.data, image.mimetype), (GIF, "image/gif"))
        page = self.client.get(f"/homepage/file/{self._file_id('x.html')}")
        self.assertEqual(page.mimetype, "application/octet-stream")
        self.assertTrue(page.headers["Content-Disposition"].startswith("attachment"))

    def test_guest_memo_and_link(self):
        self.client.post("/homepage/guest", data={"memo": "안녕하세요"})
        self.assertIn("안녕하세요", self._text("/guest"))
        self.assertEqual(self.client.post("/homepage/guest/1/delete").status_code, 403)
        self.assertEqual(self.client.post("/homepage/memo", data={"memo": "x"}).status_code, 403)
        self._admin()
        self.client.post("/homepage/guest/1/delete")
        self.assertNotIn("안녕하세요", self._text("/guest"))
        link = {"keyword": "n", "title": "네이버", "url": "javascript:alert(1)"}
        self.assertEqual(self.client.post("/homepage/link", data=link).status_code, 400)
        self.client.post("/homepage/link", data=dict(link, url="https://naver.com"))
        self.assertEqual(self.client.get("/homepage/link?keyword=n").headers["Location"], "https://naver.com")

    def test_outside_access_is_404_even_for_admin(self):
        self._text("/")
        self._admin()
        lan = {"X-Forwarded-For": "192.168.0.7", "X-Forwarded-Host": "192.168.0.21"}   # Host 는 테스트 쿠키가 걸린 localhost 그대로
        outside = {
            "외부 IP": dict(lan, **{"X-Forwarded-For": "8.8.8.8"}),
            "앞에 내부 IP 를 위조": dict(lan, **{"X-Forwarded-For": "192.168.0.7, 8.8.8.8"}),
            "외부 도메인": dict(lan, **{"X-Forwarded-Host": "boyinblue.duckdns.org"}),
        }
        urls = ["", "/", "/board/study", f"/file/{self._file_id('A.pdf')}", "/skin/bbs/t.gif"]
        self._text("/", headers=lan)
        for name, headers in outside.items():
            for url in urls:
                with self.subTest(name, url=url):
                    self._text(url, 404, headers=headers)
            self.assertEqual(self.client.post("/homepage/guest", data={"memo": "x"}, headers=headers).status_code, 404)
        logout(self.client)
        self._text("/", 404, headers=outside["외부 IP"])     # 로그인 화면으로 보내지 않아 주소가 있는지도 드러나지 않음

    def test_cross_site_post_is_rejected(self):
        resp = self.client.post("/homepage/guest", data={"memo": "x"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status_code, 403)


if __name__ == "__main__":
    unittest.main()
