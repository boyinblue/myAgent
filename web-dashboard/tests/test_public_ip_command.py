"""챗봇 공인IP 조회(/ip, 자연어) 회귀 테스트. 네트워크는 사용하지 않습니다."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "chatbot"))
import autopilot  # noqa: E402


def _response(text):
    return mock.Mock(text=text, raise_for_status=mock.Mock())


class PublicIpTest(unittest.TestCase):
    def test_intent(self):
        for text in ("공인IP 알려줘", "공인 ip 확인할 수 있어?", "외부 아이피 찾아줘",
                     "내 공인IP 뭐야?", "public IP"):
            self.assertTrue(autopilot._has_public_ip_intent(text), text)
        for text in ("공인IP가 뭐야?", "공인IP 접속 알림 버그 이슈 등록", "공인IP 블로그 글 검색해줘",
                     "공인IP와 사설IP 차이", "와인 검색해줘", "public ipad"):
            self.assertFalse(autopilot._has_public_ip_intent(text), text)

    def test_fallback_when_first_service_fails_or_returns_garbage(self):
        for first in (requests.ConnectionError("down"), _response("<html>")):
            with mock.patch.object(autopilot.requests, "get", side_effect=[first, _response("203.0.113.7\n")]):
                self.assertEqual(autopilot._get_public_ip(), "🌐 공인 IP: 203.0.113.7")

    def test_all_services_fail(self):
        with mock.patch.object(autopilot.requests, "get", side_effect=requests.Timeout("slow")):
            self.assertIn("조회하지 못했습니다", autopilot._get_public_ip())

    def test_routing_skips_llm_and_search(self):
        for text in ("/ip", "공인IP 찾아줘"):
            out = io.StringIO()
            with mock.patch.object(autopilot, "_get_public_ip", return_value="IP-OK"), \
                    mock.patch.object(autopilot, "ask_model", side_effect=AssertionError), \
                    mock.patch.object(autopilot, "search_posts", side_effect=AssertionError), \
                    redirect_stdout(out):
                autopilot.autopilot(text)
            self.assertEqual(out.getvalue().strip(), "IP-OK")


if __name__ == "__main__":
    unittest.main()
