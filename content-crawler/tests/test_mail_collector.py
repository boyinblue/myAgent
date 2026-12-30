# -*- coding: utf-8 -*-
"""content-crawler/mail_collector.py: 파일 이름 규칙·증분 동기화·중복 방지 단위 테스트.

실제 IMAP 서버에는 접속하지 않고 가짜 IMAP 연결(FakeIMAP)으로 확인합니다.
"""

import base64
import email
import email.policy
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_collector as mc  # noqa: E402


# ---------------------------------------------------------------- 도우미

def raw_mail(subject="테스트 제목", from_addr="보낸이 <sender@example.com>",
             date="Mon, 28 Dec 2026 04:00:00 +0900", msgid="<abc123@example.com>",
             body="안녕하세요"):
    lines = [f"From: {from_addr}", "To: 받는이 <me@example.com>", f"Date: {date}",
             f"Subject: {subject}"]
    if msgid:
        lines.append(f"Message-ID: {msgid}")
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", body]
    return "\r\n".join(lines).encode("utf-8")


def parse(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


class FakeIMAP:
    """collect_mailbox 가 쓰는 select / response / uid / logout 만 흉내 냅니다."""

    def __init__(self, messages=None, uidvalidity=5, uidnext=None):
        self.messages = list(messages or [])      # [(uid, raw bytes), ...]
        self.uidvalidity = uidvalidity
        self.uidnext = uidnext
        self.broken = set()                        # UID FETCH 가 실패하는 UID
        self.logged_out = False

    def select(self, mailbox, readonly=False):
        assert mailbox == "INBOX"
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name):
        if name == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uidvalidity).encode()]
        if name == "UIDNEXT":
            next_uid = self.uidnext if self.uidnext is not None else (max([u for u, _ in self.messages] or [0]) + 1)
            return "UIDNEXT", [str(next_uid).encode()]
        return None, [None]

    def uid(self, command, *args):
        if command == "SEARCH":
            criteria = args[1]
            uids = sorted(u for u, _ in self.messages)
            if criteria.startswith("UID "):
                start = int(criteria.split()[1].split(":")[0])
                # 실제 IMAP 처럼 `UID n:*` 는 n 보다 큰 UID 가 없어도 마지막 메일을 돌려준다
                picked = [u for u in uids if u >= start] or uids[-1:]
            else:
                picked = uids
            return "OK", [" ".join(str(u) for u in picked).encode()]
        if command == "FETCH":
            uid = int(args[0])
            if uid in self.broken:
                return "NO", [b"temporary failure"]
            for u, raw in self.messages:
                if u == uid:
                    return "OK", [(b"1 (UID %d BODY[] {%d}" % (uid, len(raw)), raw), b")"]
            return "NO", [b"not found"]
        raise AssertionError(command)

    def logout(self):
        self.logged_out = True


# ---------------------------------------------------------------- 파일 이름

def test_build_filename_uses_date_sender_subject():
    name = mc.build_filename(parse(raw_mail(subject="테스트 제목")))
    assert name == "20261228_0400_sender@example.com_테스트 제목.eml"


def test_build_filename_decodes_encoded_subject():
    encoded = "=?UTF-8?B?" + base64.b64encode("안녕 제목".encode("utf-8")).decode() + "?="
    name = mc.build_filename(parse(raw_mail(subject=encoded)))
    assert "안녕 제목" in name


def test_build_filename_replaces_forbidden_chars():
    name = mc.build_filename(parse(raw_mail(subject='[공지] a/b\\c:d*e?f"g<h>i|j')))
    for ch in '/\\:*?"<>|':
        assert ch not in name
    assert name.endswith(".eml")


def test_build_filename_empty_subject_uses_placeholder():
    name = mc.build_filename(parse(raw_mail(subject="")))
    assert name.endswith("_[제목없음].eml")


def test_build_filename_caps_total_bytes():
    name = mc.build_filename(parse(raw_mail(subject="가" * 200)))
    assert len(name.encode("utf-8")) <= mc.FILENAME_MAX_BYTES
    assert name.endswith(".eml")


def test_message_datetime_converts_to_kst():
    # 03:00 UTC → 12:00 KST
    message = parse(raw_mail(date="Mon, 28 Dec 2026 03:00:00 +0000"))
    assert mc.message_datetime(message).strftime("%Y%m%d_%H%M") == "20261228_1200"


def test_message_datetime_falls_back_when_header_missing():
    from datetime import datetime

    message = parse(raw_mail(date=""))
    fallback = datetime(2000, 1, 2, 3, 4, tzinfo=mc.KST)
    assert mc.message_datetime(message, fallback=fallback) == fallback


# ---------------------------------------------------------------- 증분 수집

def test_collect_mailbox_saves_then_skips_when_unchanged(tmp_path):
    conn = FakeIMAP([(10, raw_mail(subject="첫째", msgid="<m1@example.com>")),
                     (20, raw_mail(subject="둘째", msgid="<m2@example.com>"))])
    state = {}
    first = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert (first["saved"], first["duplicates"], first["failed"]) == (2, 0, 0)
    assert len(list(tmp_path.glob("*.eml"))) == 2
    assert state["mailboxes"]["Gmail:INBOX"]["last_uid"] == 20
    assert set(state["message_ids"]) == {"<m1@example.com>", "<m2@example.com>"}

    second = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert second["unchanged"] is True and second["saved"] == 0
    assert len(list(tmp_path.glob("*.eml"))) == 2


def test_collect_mailbox_fetches_only_new_uids(tmp_path):
    conn = FakeIMAP([(10, raw_mail(subject="첫째", msgid="<m1@example.com>"))])
    state = {}
    mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)

    conn.messages.append((30, raw_mail(subject="셋째", msgid="<m3@example.com>")))
    conn.uidnext = 31
    res = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert res["checked"] == 1 and res["saved"] == 1
    assert state["mailboxes"]["Gmail:INBOX"]["last_uid"] == 30


def test_uidvalidity_change_rescans_without_duplicates(tmp_path):
    conn = FakeIMAP([(10, raw_mail(subject="첫째", msgid="<m1@example.com>")),
                     (20, raw_mail(subject="둘째", msgid="<m2@example.com>"))], uidvalidity=5)
    state = {}
    mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)

    # 서버가 UIDVALIDITY 를 바꿔 UID 가 다시 매겨지고 새 메일이 하나 붙은 경우
    conn.uidvalidity = 9
    conn.messages = [(1, raw_mail(subject="첫째", msgid="<m1@example.com>")),
                     (2, raw_mail(subject="둘째", msgid="<m2@example.com>")),
                     (3, raw_mail(subject="새 메일", msgid="<m9@example.com>"))]
    res = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert (res["saved"], res["duplicates"]) == (1, 2)
    assert len(list(tmp_path.glob("*.eml"))) == 3
    assert state["mailboxes"]["Gmail:INBOX"]["uidvalidity"] == 9


def test_same_name_different_mail_gets_suffix(tmp_path):
    conn = FakeIMAP([
        (1, raw_mail(subject="같은 제목", msgid="<a@example.com>")),
        (2, raw_mail(subject="같은 제목", msgid="<b@example.com>", body="다른 본문")),
    ])
    state = {}
    res = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert res["saved"] == 2
    names = sorted(p.name for p in tmp_path.glob("*.eml"))
    assert names[0].endswith("_같은 제목.eml") and names[1].endswith("_같은 제목_2.eml")


def test_mail_without_message_id_uses_content_hash(tmp_path):
    conn = FakeIMAP([(1, raw_mail(subject="아이디 없음", msgid=""))])
    state = {}
    res = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert res["saved"] == 1
    assert list(state["message_ids"])[0].startswith("sha256:")


def test_failed_fetch_is_retried_next_run(tmp_path):
    conn = FakeIMAP([(1, raw_mail(msgid="<r1@example.com>"))])
    state = {}
    assert mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)["saved"] == 1

    conn.messages.append((5, raw_mail(subject="다음 메일", msgid="<r5@example.com>")))
    conn.broken = {5}
    failed = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert failed["failed"] == 1 and failed["saved"] == 0
    assert state["mailboxes"]["Gmail:INBOX"]["retry_uids"] == [5]

    # UIDNEXT 가 그대로여도 실패해 둔 UID 가 있으면 다시 시도합니다
    conn.broken = set()
    retried = mc.collect_mailbox(conn, state, "Gmail:INBOX", tmp_path)
    assert retried["saved"] == 1
    assert state["mailboxes"]["Gmail:INBOX"]["retry_uids"] == []


def test_collect_mailbox_leaves_no_temp_files(tmp_path):
    conn = FakeIMAP([(1, raw_mail(msgid="<t@example.com>"))])
    mc.collect_mailbox(conn, {}, "Naver:INBOX", tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["20261228_0400_sender@example.com_테스트 제목.eml"]


# ---------------------------------------------------------------- 계정·전체 흐름

def test_collect_account_skips_when_credentials_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("T_MAIL_USER", raising=False)
    monkeypatch.delenv("T_MAIL_PASS", raising=False)
    account = {"key": "Gmail", "host": "imap.gmail.com", "port": 993,
               "email_env": "T_MAIL_USER", "password_env": "T_MAIL_PASS"}
    res = mc.collect_account(account, tmp_path, {}, connect=lambda *a: pytest.fail("접속하면 안 됩니다"))
    assert res["skipped"] is True and res["saved"] == 0


def test_collect_account_login_error_is_reported_not_raised(monkeypatch, tmp_path):
    monkeypatch.setenv("T_MAIL_USER", "u@example.com")
    monkeypatch.setenv("T_MAIL_PASS", "dummy")
    account = {"key": "Daum", "host": "imap.daum.net", "port": 993,
               "email_env": "T_MAIL_USER", "password_env": "T_MAIL_PASS"}

    def broken_connect(*_args):
        raise OSError("연결 실패")

    res = mc.collect_account(account, tmp_path, {}, connect=broken_connect)
    assert res["saved"] == 0 and res["error"] == "OSError"


def test_collect_mail_writes_eml_state_and_status(monkeypatch, tmp_path):
    monkeypatch.setenv("T_MAIL_USER", "u@example.com")
    monkeypatch.setenv("T_MAIL_PASS", "dummy")
    monkeypatch.setattr(mc, "STATE_PATH", tmp_path / ".runtime" / "mail_sync_state.json")
    monkeypatch.setattr(mc, "STATUS_PATH", tmp_path / ".runtime" / "mail_sync_status.json")
    account = {"key": "Naver", "host": "imap.naver.com", "port": 993,
               "email_env": "T_MAIL_USER", "password_env": "T_MAIL_PASS"}
    conn = FakeIMAP([(1, raw_mail(subject="네이버 메일", msgid="<n1@example.com>"))])
    config = {"photo_index": {"media": [{"path": str(tmp_path)}]}}

    result = mc.collect_mail(config, accounts=[account], connect=lambda *a: conn)

    assert result["saved"] == 1
    saved = list((tmp_path / "Mails" / "Naver").glob("*.eml"))
    assert len(saved) == 1 and "네이버 메일" in saved[0].name
    assert conn.logged_out is True
    state = mc.load_state()
    assert state["mailboxes"]["Naver:INBOX"]["last_uid"] == 1
    assert (tmp_path / ".runtime" / "mail_sync_status.json").exists()

    # 다시 실행하면 새 메일 0통 (중복 0)
    again = mc.collect_mail(config, accounts=[account], connect=lambda *a: conn)
    assert again["saved"] == 0


def test_mail_root_prefers_config_then_media():
    assert mc.mail_root({"mail_sync": {"root": "/x/Mails"}}) == Path("/x/Mails")
    assert mc.mail_root({"photo_index": {"media": [{"path": "/mnt/data1"}]}}) == Path("/mnt/data1/Mails")
    assert mc.mail_root({}) == Path("/mnt/data1/Mails")


def test_collect_mail_disabled_by_config():
    res = mc.collect_mail({"mail_sync": {"enabled": False}})
    assert res["disabled"] is True and res["saved"] == 0
