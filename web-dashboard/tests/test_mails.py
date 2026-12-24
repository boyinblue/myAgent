#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📧 메일 탭 회귀 테스트 — 색인·한글 인코딩·검색·본문 정리·첨부·관리자 전용·관리자 삭제

실행: python3 -m unittest discover -s web-dashboard/tests -p 'test_mails.py' -v
"""

import base64
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402
import mails  # noqa: E402
from _login_helper import assert_login_required, login_viewer, logout  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def _b64(data):
    return base64.b64encode(data).decode()


PLAIN = ("From: 김보라 <bora@example.com>\r\nTo: me@example.com\r\nSubject: 점심 100% 먹자\r\n"
         "Date: Tue, 07 Jul 2009 06:49:00 +0000\r\nContent-Type: text/plain\r\n\r\n오후 교육 잘 듣고 있어요\r\n").encode("cp949")

RICH = (
    f"From: =?euc-kr?B?{_b64('상점, 고객센터'.encode('cp949'))}?= <shop@example.com>\r\nTo: me@example.com\r\n"
    # 한 글자('명')가 두 조각에 걸쳐 잘린 제목
    f"Subject: =?ks_c_5601-1987?B?{_b64('이용대금 명'.encode('cp949')[:-1])}?=\r\n"
    f" =?ks_c_5601-1987?B?{_b64('명'.encode('cp949')[-1:] + '세서'.encode('cp949'))}?=\r\n"
    "Date: Mon, 13 Oct 2008 17:48:00 +0900\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
    "--B\r\nContent-Type: text/html; charset=euc-kr\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    + _b64('<html><head><meta http-equiv="refresh" content="0;url=http://evil.example"><script>alert(1)</script></head>'
           '<body bgcolor="#eee" onload="x()"><form action="http://evil.example"><a href="javascript:alert(1)">나쁜</a>'
           '<a href="https://ok.example/">좋은</a><img src="cid:pic@1" onerror="x()"><img src="http://track.example/a.gif">'
           '<iframe src="http://evil.example"></iframe>카드 내역</form></body></html>'.encode("cp949")) +
    f"\r\n--B\r\nContent-Type: application/octet-stream\r\nContent-ID: <pic@1>\r\nContent-Transfer-Encoding: base64\r\n\r\n{_b64(PNG)}"
    f"\r\n--B\r\nContent-Type: image/svg+xml; name=\"=?utf-8?B?{_b64('그림.svg'.encode())}?=\"\r\n"
    f"Content-Disposition: attachment\r\nContent-Transfer-Encoding: base64\r\n\r\n{_b64(b'<svg onload=x()>')}\r\n--B--\r\n"
).encode("ascii")


class MailsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="myagent-mails-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "Mails"
        (self.root / "받은메일함").mkdir(parents=True)
        (self.root / "20090707_1549_bora_점심.eml").write_bytes(PLAIN)
        (self.root / "받은메일함" / "copy.eml").write_bytes(PLAIN)
        (self.root / "받은메일함" / "rich.eml").write_bytes(RICH)
        saved = (mails._root_override, mails.DB_PATH, dict(mails._state))
        self.addCleanup(self._restore, saved)
        mails._root_override, mails.DB_PATH = self.root, self.tmp / "mails.db"
        mails.sync_index()
        mails._state.update(running=False, last=time.monotonic(), error="")   # API 가 배경 색인을 시작하지 않게
        self.client = login_viewer(dashboard_app.app.test_client())
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = True

    @staticmethod
    def _restore(saved):
        mails._root_override, mails.DB_PATH, state = saved
        mails._state.update(state)

    def _list(self, **params):
        resp = self.client.get("/api/mails", query_string=params)
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def _rich(self, query=""):
        mail_id = self._list(q="명세서")["mails"][0]["id"]
        return mail_id, self.client.get(f"/api/mails/{mail_id}{query}").get_json()

    def test_admin_only(self):
        mail_id = self._list()["mails"][0]["id"]
        paths = ["/api/mails", f"/api/mails/{mail_id}", f"/api/mails/{mail_id}/part/0"]
        with self.client.session_transaction() as sess:
            sess["admin_authenticated"] = False
        for path in paths:
            resp = self.client.get(path)
            self.assertEqual((resp.status_code, resp.get_json()["code"]), (403, "admin_required"), path)
        resp = self.client.delete(f"/api/mails/{mail_id}")
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (403, "admin_required"))
        logout(self.client)
        for path in paths:
            assert_login_required(self, self.client.get(path))
        assert_login_required(self, self.client.delete(f"/api/mails/{mail_id}"))
        # 누가 지우려 해도 파일은 그대로 있습니다
        self.assertTrue((self.root / "20090707_1549_bora_점심.eml").exists())

    def test_list_decodes_korean_and_merges_copies(self):
        data = self._list()
        self.assertEqual(data["total"], 2)
        plain, rich = data["mails"]
        self.assertEqual((plain["subject"], plain["from_name"], plain["date"]), ("점심 100% 먹자", "김보라", "2009-07-07 15:49"))
        self.assertEqual((rich["subject"], rich["from_name"], rich["attachments"]), ("이용대금 명세서", "상점, 고객센터", 1))
        self.assertEqual({f["name"]: f["count"] for f in data["folders"]}, {"": 1, "받은메일함": 2})

    def test_filters_and_search(self):
        self.assertEqual(self._list(folder="")["total"], 1)
        self.assertEqual(self._list(folder="받은메일함")["total"], 2)
        self.assertEqual(self._list(year="2008")["total"], 1)
        self.assertEqual(self._list(attach="1")["total"], 1)
        self.assertEqual([m["subject"] for m in self._list(date="2009-07-07")["mails"]], ["점심 100% 먹자"])   # 복사본은 한 번만
        for empty in ("2009-07-08", "2009-07", "", "%"):
            self.assertEqual(self._list(date=empty)["total"], 0, empty)
        self.assertEqual(self._list(q="교육 김보라")["total"], 1)
        self.assertEqual(self._list(q="그림.svg")["total"], 1)
        self.assertEqual(self._list(q="100%")["total"], 1)
        self.assertEqual(self._list(q="1%먹자")["total"], 0)   # % 는 글자 그대로

    def test_html_is_sanitized_and_remote_images_are_opt_in(self):
        mail_id, mail = self._rich()
        for bad in ("<script", "alert(1)", "onload", "onerror", "<form", "<iframe", "evil.example", "track.example", "javascript:"):
            self.assertNotIn(bad, mail["html"])
        self.assertIn("카드 내역", mail["html"])
        self.assertIn('href="https://ok.example/"', mail["html"])
        self.assertIn(f"/api/mails/{mail_id}/part/0?inline=1", mail["html"])
        self.assertIn("default-src 'none'; img-src 'self' data:;", mail["html"])
        self.assertTrue(mail["remote_blocked"])
        _, shown = self._rich("?images=1")
        self.assertIn('src="https://track.example/a.gif"', shown["html"])
        self.assertFalse(shown["remote_blocked"])

    def test_attachments(self):
        mail_id, mail = self._rich()
        self.assertEqual([a["name"] for a in mail["attachments"]], ["그림.svg"])   # 본문 그림은 뺍니다
        inline = self.client.get(f"/api/mails/{mail_id}/part/0?inline=1")
        self.assertEqual((inline.mimetype, inline.data), ("image/png", PNG))
        # SVG 는 inline 으로 불러도 화면에서 열리지 않고 내려받습니다
        svg = self.client.get(f"/api/mails/{mail_id}/part/1?inline=1")
        self.assertEqual(svg.mimetype, "application/octet-stream")
        self.assertTrue(svg.headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(self.client.get(f"/api/mails/{mail_id}/part/9").status_code, 404)
        self.assertEqual(self.client.get("/api/mails/nope").status_code, 404)

    def test_sync_follows_changes_but_survives_missing_disk(self):
        (self.root / "받은메일함" / "rich.eml").unlink()
        (self.root / "20090707_1549_bora_점심.eml").write_bytes(PLAIN.replace("점심".encode("cp949"), "저녁".encode("cp949")))
        mails.sync_index()
        self.assertEqual({m["subject"] for m in self._list()["mails"]}, {"저녁 100% 먹자", "점심 100% 먹자"})
        shutil.rmtree(self.root)
        mails.sync_index()
        data = self._list()
        self.assertEqual((data["total"], data["available"]), (2, False))
        self.assertEqual(self.client.get(f"/api/mails/{data['mails'][0]['id']}").status_code, 404)

    def test_symlinks_are_not_followed_and_index_is_private(self):
        secret = self.tmp / "secret.eml"
        secret.write_bytes(PLAIN.replace("점심".encode("cp949"), "비밀".encode("cp949")))
        os.symlink(secret, self.root / "link.eml")
        mails.sync_index()
        self.assertEqual(self._list(q="비밀")["total"], 0)
        self.assertEqual(mails.DB_PATH.stat().st_mode & 0o777, 0o600)

    def test_tab_is_rendered_for_admin_only(self):
        from flask import render_template, session
        for admin in (True, False):
            with dashboard_app.app.test_request_context("/dashboard"):
                session.update(authenticated=True, username="u", admin_authenticated=admin)
                page = render_template("dashboard.html", server_git={}, is_admin_user=admin,
                                       current_user={"username": "u", "display_name": "", "role": "admin" if admin else "user"})
            for marker in ('data-tab="mails"', 'id="tab-mails"', 'id="dayMails"', 'id="dayMailMore"',
                           "mails.js", "mails.css"):
                self.assertEqual(marker in page, admin, marker)

    def test_day_mail_fetch_is_guarded_for_non_admin(self):
        template = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        head = template.split("async function loadDayMails()", 1)[1].split("try {", 1)[0]
        self.assertIn("if (!SERVER_IS_ADMIN) return;", head)
        self.assertIn("if (!box) return;", head)

    def test_admin_can_delete_mail_and_all_copies(self):
        plain = self._list(q="점심")["mails"][0]
        resp = self.client.delete(f"/api/mails/{plain['id']}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["deleted"], 2)   # 기본 폴더 + 받은메일함 사본
        self.assertFalse((self.root / "20090707_1549_bora_점심.eml").exists())
        self.assertFalse((self.root / "받은메일함" / "copy.eml").exists())
        self.assertEqual(self.client.get(f"/api/mails/{plain['id']}").status_code, 404)
        data = self._list()
        self.assertEqual([m["subject"] for m in data["mails"]], ["이용대금 명세서"])
        self.assertEqual(data["total"], 1)
        self.assertEqual(self._delete(plain["id"]).status_code, 404)
        self.assertEqual(self._delete("nope").status_code, 404)

    def _delete(self, mail_id):
        return self.client.delete(f"/api/mails/{mail_id}")

    def test_deleted_mail_does_not_come_back_after_sync(self):
        plain = self._list(q="점심")["mails"][0]
        self.assertEqual(self._delete(plain["id"]).status_code, 200)
        # 같은 내용의 파일이 다시 들어와도(외부 동기화·복사) 목록에 되살아나지 않습니다
        (self.root / "받은메일함" / "copy_again.eml").write_bytes(PLAIN)
        mails.sync_index()
        data = self._list()
        self.assertEqual(data["total"], 1)
        self.assertNotIn("점심 100% 먹자", [m["subject"] for m in data["mails"]])
        # 다른 메일은 그대로 남아 있습니다
        self.assertEqual(self._list(q="명세서")["total"], 1)

    def test_delete_rejects_cross_origin(self):
        plain = self._list(q="점심")["mails"][0]
        resp = self.client.delete(f"/api/mails/{plain['id']}", headers={
            "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual((resp.status_code, resp.get_json()["code"]), (403, "csrf_failed"))
        self.assertTrue((self.root / "20090707_1549_bora_점심.eml").exists())
        self.assertEqual(self._list(q="점심")["total"], 1)
        # 같은 출처에서 온 삭제는 통과합니다
        resp = self.client.delete(f"/api/mails/{plain['id']}", headers={
            "Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

    def test_delete_refuses_paths_outside_mail_folder(self):
        victim = self.tmp / "victim.eml"
        victim.write_bytes(PLAIN)
        bad_id = "b" * 20
        with closing(mails._connect()) as conn:
            with conn:
                conn.execute("INSERT INTO mails VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (bad_id, b"../victim.eml", "1:1:1", "hash", "", "2009-07-07 15:49",
                              "bad", "", "", "", "", 0, "bad"))
        resp = self._delete(bad_id)
        self.assertEqual(resp.status_code, 500)
        self.assertTrue(victim.exists())
        self.assertEqual(self._list()["total"], 3)   # 보통 메일 2통 + 끼워 넣은 행이 그대로 남아 있습니다

    def test_delete_ui_is_wired(self):
        source = (WEB_DASHBOARD_DIR / "static" / "mails.js").read_text(encoding="utf-8")
        for needle in ("data-delete", "method: 'DELETE'", "confirm(", "/api/mails/${encodeURIComponent(id)}"):
            self.assertIn(needle, source)
        css = (WEB_DASHBOARD_DIR / "static" / "mails.css").read_text(encoding="utf-8")
        self.assertIn(".mail-delete", css)
        self.assertIn("var(--danger", css)

    def test_frame_never_allows_scripts(self):
        source = (WEB_DASHBOARD_DIR / "static" / "mails.js").read_text(encoding="utf-8")
        self.assertIn("setAttribute('sandbox', 'allow-same-origin allow-popups allow-popups-to-escape-sandbox')", source)


if __name__ == "__main__":
    unittest.main()
