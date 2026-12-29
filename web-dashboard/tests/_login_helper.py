# -*- coding: utf-8 -*-
"""테스트 도우미 — 대시보드는 로그인하지 않으면 아무것도 열리지 않으므로(app._require_login),
화면·API 를 시험하는 테스트는 먼저 일반 사용자로 로그인한 세션을 만들어 둡니다.

role 은 넣지 않습니다: 각 테스트가 admin_authenticated 를 켜고 끄는 것만으로 관리자·비관리자를
오가던 방식(is_admin 은 role 이 없으면 admin 으로 봄)을 그대로 쓰기 위해서입니다.
"""


import atexit
import shutil
import tempfile
import time
from pathlib import Path
from unittest import mock

import disk_detach
import staff_hold
import upload_pause

# 지금 대시보드에서 업로드를 일시 중지했거나 직원을 쉬게 했어도 테스트 결과가 달라지지 않게, 빈 기록을 씁니다.
_state_dir = Path(tempfile.mkdtemp(prefix="myagent-test-"))
atexit.register(shutil.rmtree, _state_dir, ignore_errors=True)
upload_pause.STORE_FILE = _state_dir / "upload_pause.json"
staff_hold.STORE_FILE = _state_dir / "staff_hold.json"
disk_detach.STORE_FILE = _state_dir / "disk_detach.json"


def login_viewer(client, username="tester"):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["username"] = username
    return client


def logout(client):
    """로그인하지 않은 방문자 상태로 되돌립니다."""
    with client.session_transaction() as sess:
        sess.clear()
    return client


def assert_login_required(test, resp):
    """로그인 관문의 응답: 401 + code=login_required (JSON)."""
    test.assertEqual(resp.status_code, 401, resp.get_data(as_text=True)[:200])
    test.assertEqual((resp.get_json() or {}).get("code"), "login_required")


class TelegramGuard:
    """테스트 중 로그인 잠금 알림이 실제 텔레그램 API 로 나가지 못하게 가로챕니다.

    - external_access.send_telegram 을 mock 으로 바꿔 발송 내용을 self.sent 에만 쌓습니다.
    - notify_login_lockout 은 백그라운드 스레드를 띄우므로, 그 스레드를 기록해 두었다가
      테스트가 끝나면 mock 을 해제하기 전에 모두 join 합니다 (해제 뒤 스레드가 깨어
      실제 api.telegram.org 로 요청을 보내는 경쟁 조건을 막습니다).
    """

    def __init__(self, test):
        import app as dashboard_app

        self.sent = []
        self.threads = []
        self._telegram = mock.patch.object(
            dashboard_app.external_access, "send_telegram",
            side_effect=lambda text, **kw: self.sent.append((text, kw)) or True)
        self._telegram.start()
        real_notify = dashboard_app.notify_login_lockout

        def tracked_notify(*args, **kwargs):
            thread = real_notify(*args, **kwargs)
            if thread is not None:
                self.threads.append(thread)
            return thread

        self._notify = mock.patch.object(dashboard_app, "notify_login_lockout", side_effect=tracked_notify)
        self._notify.start()
        test.addCleanup(self.close)

    def wait(self, timeout=2.0):
        """첫 알림이 기록될 때까지 잠깐 기다립니다. 없으면 None."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.sent:
                return self.sent[0]
            time.sleep(0.01)
        return self.sent[0] if self.sent else None

    def close(self):
        for thread in list(self.threads):
            thread.join(timeout=5)
        self._notify.stop()
        self._telegram.stop()


def block_real_telegram(test):
    """setUp 에서 호출해 테스트가 끝날 때까지 실제 텔레그램 발송을 막습니다."""
    return TelegramGuard(test)
