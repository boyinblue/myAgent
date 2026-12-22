"""카카오톡 알림: 토큰 갱신·글자 수 제한·꺼짐 상태와 기존 텔레그램 발송을 확인합니다 (실제 요청은 보내지 않음)."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for folder in ("tools", "content-crawler"):
    sys.path.insert(0, str(ROOT / folder))
import disk_backup  # noqa: E402
import drive_backup  # noqa: E402
import kakao_login  # noqa: E402
from utils import kakao_notifier as kn  # noqa: E402
from utils import secrets as app_secrets  # noqa: E402
from utils import telegram_notifier as tn  # noqa: E402

DAY = 86400


def reply(status=200, **body):
    return mock.Mock(status_code=status, ok=status < 400, json=mock.Mock(return_value=body))


SENT = {"result_code": 0}


class KakaoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, "kakao", "token.json")
        env = {"KAKAO_REST_API_KEY": "key", "KAKAO_CLIENT_SECRET": "sec",
               "TELEGRAM_BOT_TOKEN": "tg", "TELEGRAM_CHAT_ID": "1"}
        for patcher in (mock.patch.dict(os.environ, env), mock.patch.object(kn, "TOKEN_PATH", self.path),
                        mock.patch.object(app_secrets, "load_environment")):
            patcher.start()
            self.addCleanup(patcher.stop)
        # 두 알림 모듈은 같은 requests 를 쓰므로 한 번만 바꿔도 모든 요청이 막힙니다
        patcher = mock.patch.object(kn.requests, "post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def save(self, **changes):
        data = {"access_token": "a1", "expires_at": time.time() + 3600,
                "refresh_token": "r1", "refresh_expires_at": time.time() + 50 * DAY, **changes}
        kn.KakaoNotifier()._save(data)

    def saved(self):
        return json.loads(self.path.read_text())

    def urls(self):
        return [c.args[0] for c in self.post.call_args_list]

    def text(self):
        return json.loads(self.post.call_args.kwargs["data"]["template_object"])["text"]

    def test_silent_when_not_configured(self):
        self.assertFalse(kn.KakaoNotifier().send_message("x"))   # 로그인 안 함
        self.save()
        with mock.patch.dict(os.environ, {"KAKAO_REST_API_KEY": ""}):
            self.assertFalse(kn.KakaoNotifier().send_message("x"))   # 키 없음
            kn.KakaoNotifier().keep_alive()
        self.post.assert_not_called()
        self.assertEqual(self.out.getvalue(), "")

    def test_plain_text_within_limit(self):
        self.save()
        self.post.return_value = reply(**SENT)
        self.assertTrue(kn.KakaoNotifier().send_message("⚠️ <b>실패</b>\n\n&lt;a&gt; " + "가" * 300))
        self.assertTrue(self.text().startswith("⚠️ 실패\n<a> 가"))
        self.assertEqual(len(self.text()), 200)
        self.assertEqual(self.post.call_args.kwargs["headers"], {"Authorization": "Bearer a1"})

    def test_errors_summary(self):
        self.save()
        self.post.return_value = reply(**SENT)
        self.assertTrue(kn.KakaoNotifier().send_errors([f"<b> 에러 {i}" for i in range(5)]))
        self.assertIn("크롤링 에러 5건\n외 2건\n- <b> 에러 0", self.text())

    def test_refresh_expired_access_token(self):
        self.save(expires_at=0)
        self.post.side_effect = [reply(access_token="a2", expires_in=21600), reply(**SENT)]
        self.assertTrue(kn.KakaoNotifier().send_message("x"))
        self.assertEqual(self.urls(), [kn.TOKEN_URL, kn.SEND_URL])
        self.assertEqual(self.post.call_args_list[0].kwargs["data"]["client_secret"], "sec")
        self.assertEqual((self.saved()["access_token"], self.saved()["refresh_token"]), ("a2", "r1"))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_retry_once_on_401(self):
        self.save()
        self.post.side_effect = [reply(401), reply(access_token="a2", expires_in=1), reply(401)]
        self.assertFalse(kn.KakaoNotifier().send_message("x"))
        self.assertEqual(self.post.call_count, 3)

    def test_uses_token_refreshed_by_other_process(self):
        self.save(access_token="new")
        self.assertEqual(kn.KakaoNotifier()._refresh("old")["access_token"], "new")
        self.post.assert_not_called()

    def test_expired_login_tells_telegram_once(self):
        self.save(expires_at=0)
        self.post.side_effect = [reply(400, error="invalid_grant", error_code="KOE322"), reply(ok=True)]
        self.assertFalse(kn.KakaoNotifier().send_message("x"))
        self.assertIn("api.telegram.org", self.urls()[1])
        self.assertFalse(kn.KakaoNotifier().send_message("x"))
        self.assertEqual(self.post.call_count, 2)

    def test_network_error_keeps_login_and_hides_secrets(self):
        self.save(expires_at=0)
        self.post.side_effect = kn.requests.exceptions.ConnectionError("r1 key sec")
        self.assertFalse(kn.KakaoNotifier().send_message("x"))
        self.assertTrue(kn.KakaoNotifier().is_configured())
        self.assertNotIn("sec", self.out.getvalue())

    def test_keep_alive_only_near_expiry(self):
        self.save()
        kn.KakaoNotifier().keep_alive()
        self.post.assert_not_called()
        self.save(refresh_expires_at=time.time() + 20 * DAY)
        self.post.return_value = reply(access_token="a2", expires_in=1, refresh_token="r2",
                                       refresh_token_expires_in=60 * DAY)
        kn.KakaoNotifier().keep_alive()
        self.assertEqual(self.saved()["refresh_token"], "r2")
        self.assertGreater(self.saved()["refresh_expires_at"], time.time() + 59 * DAY)

    def test_login_and_code_check(self):
        self.assertEqual(kakao_login.code_from_url("http://localhost:8899/kakao?code=c&state=s", "s"), "c")
        for bad in ("http://x/?code=c&state=other", "http://x/?state=s", "http://x/?error=access_denied&state=s"):
            with self.assertRaises(kn.KakaoError):
                kakao_login.code_from_url(bad, "s")
        self.post.return_value = reply(access_token="a", expires_in=1, refresh_token="r", refresh_token_expires_in=9)
        kn.KakaoNotifier().login("c", "http://localhost:8899/kakao")
        self.assertTrue(kn.KakaoNotifier().is_configured())

    def test_login_asks_again_after_wrong_address(self):
        good = "http://localhost:8899/kakao?code=c&state=s"
        self.post.return_value = reply(access_token="a", expires_in=1, refresh_token="r", refresh_token_expires_in=9)
        with mock.patch.object(sys, "argv", ["kakao_login.py"]), mock.patch.object(kakao_login, "load_environment"), \
                mock.patch.object(kakao_login.secrets, "token_urlsafe", return_value="s"), \
                mock.patch.object(kakao_login.getpass, "getpass", side_effect=["", good.replace("state=s", "state=x"), good]):
            self.assertEqual(kakao_login.main(), 0)
        self.assertEqual(self.post.call_count, 1)

    def test_backup_failures_go_to_both_and_telegram_unchanged(self):
        for module in (disk_backup, drive_backup):
            with self.subTest(module.__name__), mock.patch.object(module, "say"):
                self.path.unlink(missing_ok=True)
                self.post.reset_mock()
                self.post.return_value = reply(ok=True, **SENT)
                module.notify_failure("a<b")   # 카카오톡 설정 없음 -> 텔레그램만
                self.assertEqual(self.post.call_count, 1)
                self.assertIn("api.telegram.org", self.urls()[0])
                self.assertTrue(self.post.call_args.kwargs["json"]["text"].endswith("백업 실패</b>\na&lt;b"))
                self.save()
                with mock.patch.object(tn.TelegramNotifier, "send_message", side_effect=RuntimeError):
                    module.notify_failure("a<b")   # 텔레그램이 깨져도 카카오톡은 감
                self.assertEqual(self.urls()[-1], kn.SEND_URL)
                self.assertTrue(self.text().endswith("백업 실패\na<b"))


if __name__ == "__main__":
    unittest.main()
