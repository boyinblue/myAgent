# -*- coding: utf-8 -*-
"""테스트 도우미 — 대시보드는 로그인하지 않으면 아무것도 열리지 않으므로(app._require_login),
화면·API 를 시험하는 테스트는 먼저 일반 사용자로 로그인한 세션을 만들어 둡니다.

role 은 넣지 않습니다: 각 테스트가 admin_authenticated 를 켜고 끄는 것만으로 관리자·비관리자를
오가던 방식(is_admin 은 role 이 없으면 admin 으로 봄)을 그대로 쓰기 위해서입니다.
"""


import atexit
import shutil
import tempfile
from pathlib import Path

import staff_hold
import upload_pause

# 지금 대시보드에서 업로드를 일시 중지했거나 직원을 쉬게 했어도 테스트 결과가 달라지지 않게, 빈 기록을 씁니다.
_state_dir = Path(tempfile.mkdtemp(prefix="myagent-test-"))
atexit.register(shutil.rmtree, _state_dir, ignore_errors=True)
upload_pause.STORE_FILE = _state_dir / "upload_pause.json"
staff_hold.STORE_FILE = _state_dir / "staff_hold.json"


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
