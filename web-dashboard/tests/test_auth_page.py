#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""접속 토큰 403 안내 카드 페이지 단위 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app


class AuthErrorPageTest(unittest.TestCase):
    """토큰 없음·만료·유효하지 않음·사용 횟수 초과마다 403 HTML 카드를 돌려줍니다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tokens_file = Path(self._tmp.name) / '.access_tokens.json'
        self._token_patch = mock.patch.object(dashboard_app, '_TOKENS_FILE', self.tokens_file)
        self._token_patch.start()
        self._env_patch = mock.patch.dict(os.environ, {'DASHBOARD_LOCAL_MODE': '0'})
        self._env_patch.start()
        dashboard_app.app.config['TESTING'] = True
        self.client = dashboard_app.app.test_client()

    def tearDown(self):
        self._env_patch.stop()
        self._token_patch.stop()
        self._tmp.cleanup()

    # ── 도우미 ──────────────────────────────────────────────────────

    def write_tokens(self, **tokens):
        self.tokens_file.write_text(json.dumps(tokens), encoding='utf-8')

    def token_entry(self, expires_in_minutes=60, used_count=0, max_uses=1):
        expires_at = (datetime.now() + timedelta(minutes=expires_in_minutes)).isoformat()
        return {
            'created_at': datetime.now().isoformat(),
            'expires_at': expires_at,
            'used': used_count >= max_uses,
            'used_count': used_count,
            'max_uses': max_uses,
        }

    def assert_html_403(self, resp):
        self.assertEqual(resp.status_code, 403)
        self.assertIn('text/html', resp.headers.get('Content-Type', ''))
        html = resp.get_data(as_text=True)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1.0">', html)
        self.assertIn('class="card"', html)
        self.assertNotIn('⛔ 접속 토큰이 필요합니다', html)
        return html

    # ── 사유별 안내 카드 ────────────────────────────────────────────

    def test_first_page_without_login_shows_login_screen(self):
        # 첫 페이지는 토큰이 없어도 로그인 창(login.html)이 HTTP 200 으로 바로 뜹니다
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('text/html', resp.headers.get('Content-Type', ''))
        html = resp.get_data(as_text=True)
        self.assertIn('아카이브 대시보드', html)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)
        self.assertIn('type="password"', html)
        self.assertIn('autocomplete="off"', html)
        self.assertIn('로그인', html)
        self.assertIn('비밀번호는 단방향 해시로만 검증되며, 로컬에 저장하지 않습니다.', html)
        self.assertNotIn('localStorage', html)
        self.assertNotIn('sessionStorage', html)

    def test_empty_token_query_is_treated_as_missing(self):
        resp = self.client.get('/?token=')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="username"', resp.get_data(as_text=True))

    def test_unknown_token_shows_invalid_card(self):
        self.write_tokens()
        html = self.assert_html_403(self.client.get('/?token=not-a-real-token'))
        self.assertIn('유효하지 않은 접속 링크예요', html)
        self.assertIn('🔐', html)

    def test_missing_token_file_shows_invalid_card(self):
        # 아직 한 번도 토큰을 만든 적이 없어도 500 없이 안내 카드가 나옵니다
        html = self.assert_html_403(self.client.get('/?token=whatever'))
        self.assertIn('유효하지 않은 접속 링크예요', html)

    def test_expired_token_shows_expired_card_and_is_removed(self):
        self.write_tokens(old=self.token_entry(expires_in_minutes=-5), other=self.token_entry())
        html = self.assert_html_403(self.client.get('/?token=old'))
        self.assertIn('접속 링크가 만료됐어요', html)
        self.assertIn('⏳', html)
        saved = json.loads(self.tokens_file.read_text(encoding='utf-8'))
        self.assertNotIn('old', saved)
        self.assertIn('other', saved)

    def test_used_up_token_shows_used_card(self):
        self.write_tokens(spent=self.token_entry(used_count=1, max_uses=1))
        html = self.assert_html_403(self.client.get('/?token=spent'))
        self.assertIn('접속 링크를 다 사용했어요', html)
        self.assertIn('사용 횟수를 모두 사용했어요', html)
        self.assertIn('🚫', html)

    def test_token_is_not_reflected_into_page(self):
        payload = '<script>alert(1)</script>'
        resp = self.client.get('/?token=' + payload)
        html = self.assert_html_403(resp)
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('alert(1)', html)

    # ── 정상 토큰 · API 는 기존 동작 유지 ───────────────────────────

    def test_valid_token_does_not_log_in_and_still_shows_login_screen(self):
        # 유효한 토큰도 로그인을 대신하지 않습니다 — 세션에 아무것도 남기지 않고 로그인 창을 보여 줍니다
        self.write_tokens(good=self.token_entry(max_uses=2))
        resp = self.client.get('/?token=good')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)
        saved = json.loads(self.tokens_file.read_text(encoding='utf-8'))
        self.assertEqual(saved['good']['used_count'], 1)
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get('authenticated'))
            self.assertIsNone(sess.get('token'))
        self.assertEqual(self.client.get('/api/stats').status_code, 401)

    def test_token_allowed_until_max_uses_then_blocked(self):
        self.write_tokens(limited=self.token_entry(max_uses=2))

        first = self.client.get('/?token=limited')
        self.assertEqual(first.status_code, 200)
        second = self.client.get('/?token=limited')
        self.assertEqual(second.status_code, 200)
        third = self.client.get('/?token=limited')

        html = self.assert_html_403(third)
        self.assertIn('접속 링크를 다 사용했어요', html)

    def test_unauthenticated_dashboard_redirects_to_login_screen(self):
        resp = self.client.get('/dashboard')
        self.assertEqual(resp.status_code, 302)
        followed = self.client.get('/dashboard', follow_redirects=True)
        self.assertEqual(followed.status_code, 200)
        html = followed.get_data(as_text=True)
        self.assertIn('name="username"', html)
        self.assertIn('name="password"', html)

    def test_api_endpoints_keep_json_401_login_required(self):
        for path in ('/api/stats', '/api/admin/status', '/api/health', '/api/posts'):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(resp.mimetype, 'application/json')
                self.assertEqual(resp.get_json()['code'], 'login_required')

    # ── 디자인 제약 ────────────────────────────────────────────────

    def test_page_is_self_contained_without_external_assets(self):
        html = self.assert_html_403(self.client.get('/?token=not-a-real-token'))
        self.assertNotIn('<link rel="stylesheet"', html)
        self.assertNotIn('<script', html)
        self.assertNotIn('src=', html)
        self.assertNotIn('http://', html.replace('http://www.w3.org/2000/svg', ''))
        self.assertNotIn('https://', html)
        self.assertIn('border-radius: 20px', html)
        # 새 미니멀 테마 토큰 (옛 보라 #667eea → #764ba2 그라데이션 제거) + invalid 사유 강조색
        self.assertIn('--bg-page: #f6f7f9;', html)
        self.assertIn('--accent: #64748b;', html)

    def test_each_reason_has_its_own_title(self):
        titles = {key: page['title'] for key, page in dashboard_app.AUTH_ERROR_PAGES.items()}
        self.assertEqual(set(titles), {'missing', 'expired', 'used', 'invalid'})
        self.assertEqual(len(set(titles.values())), len(titles))


if __name__ == '__main__':
    unittest.main()
