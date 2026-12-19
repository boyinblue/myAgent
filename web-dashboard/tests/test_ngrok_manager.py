#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ngrok_manager 고정 도메인·안내 문구 단위 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import ngrok_manager

DEFAULT_DOMAIN = 'angelia-nonpapistic-interregionally.ngrok-free.dev'


class FakeProcess:
    def __init__(self, returncode=None, stderr=''):
        self._returncode = returncode
        self._stderr = stderr

    def poll(self):
        return self._returncode

    def communicate(self, timeout=None):
        return '', self._stderr

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


class NormalizeDomainTest(unittest.TestCase):
    def test_strips_whitespace_scheme_and_path(self):
        self.assertEqual(
            ngrok_manager.normalize_ngrok_domain('  https://angelia-nonpapistic-interregionally.ngrok-free.dev/  '),
            DEFAULT_DOMAIN,
        )
        self.assertEqual(
            ngrok_manager.normalize_ngrok_domain('http://example.ngrok-free.dev/some/path'),
            'example.ngrok-free.dev',
        )
        self.assertEqual(ngrok_manager.normalize_ngrok_domain(' example.ngrok-free.dev   '), 'example.ngrok-free.dev')

    def test_empty_value_normalizes_to_empty_string(self):
        self.assertEqual(ngrok_manager.normalize_ngrok_domain(None), '')
        self.assertEqual(ngrok_manager.normalize_ngrok_domain('   '), '')

    def test_get_ngrok_domain_uses_env_then_default(self):
        with mock.patch.dict(os.environ, {'NGROK_DOMAIN': ''}):
            self.assertEqual(ngrok_manager.get_ngrok_domain(), DEFAULT_DOMAIN)
        with mock.patch.dict(os.environ, {'NGROK_DOMAIN': 'https://my-fixed.ngrok-free.dev'}):
            self.assertEqual(ngrok_manager.get_ngrok_domain(), 'my-fixed.ngrok-free.dev')


class StartTunnelCommandTest(unittest.TestCase):
    def run_start_tunnel(self, version_output='ngrok version 3.20.0', env_domain='', config_path=None, port=5000):
        captured = {}

        def fake_popen(command, **kwargs):
            captured['command'] = command
            return FakeProcess()

        version_result = SimpleNamespace(stdout=version_output, stderr='', returncode=0)

        with mock.patch.dict(os.environ, {'NGROK_DOMAIN': env_domain}), \
                mock.patch.object(ngrok_manager, 'TelegramNotifier', return_value=mock.MagicMock()), \
                mock.patch.object(ngrok_manager, 'find_ngrok_exe', return_value='/usr/bin/ngrok'), \
                mock.patch.object(ngrok_manager, 'find_ngrok_config', return_value=config_path), \
                mock.patch.object(ngrok_manager.NgrokManager, '_cleanup_stale_ngrok'), \
                mock.patch.object(ngrok_manager.subprocess, 'run', return_value=version_result) as run_mock, \
                mock.patch.object(ngrok_manager.subprocess, 'Popen', side_effect=fake_popen), \
                mock.patch.object(ngrok_manager.time, 'sleep'), \
                mock.patch.object(ngrok_manager.NgrokManager, '_get_public_url', return_value=f'https://{DEFAULT_DOMAIN}'):
            manager = ngrok_manager.NgrokManager()
            url = manager.start_tunnel(port=port)

        self.assertEqual(url, f'https://{DEFAULT_DOMAIN}')
        run_mock.assert_any_call(
            ['/usr/bin/ngrok', 'version'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return captured['command']

    def test_modern_ngrok_uses_url_flag_with_default_domain(self):
        command = self.run_start_tunnel(version_output='ngrok version 3.20.0')
        self.assertEqual(
            command,
            ['/usr/bin/ngrok', 'http', '5000', f'--url={DEFAULT_DOMAIN}'],
        )

    def test_old_ngrok_uses_domain_flag_with_default_domain(self):
        command = self.run_start_tunnel(version_output='ngrok version 3.15.4')
        self.assertEqual(
            command,
            ['/usr/bin/ngrok', 'http', '5000', f'--domain={DEFAULT_DOMAIN}'],
        )

    def test_unknown_version_falls_back_to_domain_flag(self):
        command = self.run_start_tunnel(version_output='ngrok version unknown')
        self.assertEqual(
            command,
            ['/usr/bin/ngrok', 'http', '5000', f'--domain={DEFAULT_DOMAIN}'],
        )

    def test_env_override_strips_https_and_spaces_modern(self):
        command = self.run_start_tunnel(
            version_output='ngrok version 3.20.0',
            env_domain='  https://my-fixed.ngrok-free.dev/  ',
        )
        self.assertEqual(command, ['/usr/bin/ngrok', 'http', '5000', '--url=my-fixed.ngrok-free.dev'])

    def test_env_override_strips_https_and_spaces_old(self):
        command = self.run_start_tunnel(
            version_output='ngrok version 3.10.0',
            env_domain=' https://my-fixed.ngrok-free.dev ',
        )
        self.assertEqual(command, ['/usr/bin/ngrok', 'http', '5000', '--domain=my-fixed.ngrok-free.dev'])

    def test_config_path_is_kept_after_domain_flag(self):
        command = self.run_start_tunnel(
            version_output='ngrok version 3.20.0',
            config_path='/home/pi/.config/ngrok/ngrok.yml',
            port=5001,
        )
        self.assertEqual(
            command,
            [
                '/usr/bin/ngrok', 'http', '5001', f'--url={DEFAULT_DOMAIN}',
                '--config', '/home/pi/.config/ngrok/ngrok.yml',
            ],
        )


class SendAccessUrlMessageTest(unittest.TestCase):
    def make_manager(self):
        with mock.patch.object(ngrok_manager, 'TelegramNotifier', return_value=mock.MagicMock()):
            manager = ngrok_manager.NgrokManager()
        manager.public_url = f'https://{DEFAULT_DOMAIN}'
        manager.notifier = mock.MagicMock()
        manager.notifier.send_message.return_value = True
        return manager

    def test_explicit_minutes_are_formatted_in_hours_and_kept(self):
        manager = self.make_manager()

        with mock.patch.object(ngrok_manager, 'generate_access_token', return_value='testtoken') as token_mock:
            success = manager.send_access_url(expires_minutes=120, max_uses=5)

        self.assertTrue(success)
        token_mock.assert_called_once_with(expires_minutes=120, max_uses=5)
        message = manager.notifier.send_message.call_args.args[0]
        self.assertIn(f'https://{DEFAULT_DOMAIN}/?token=testtoken', message)
        self.assertIn('최대 5회 사용 가능', message)
        self.assertIn('2시간 후 자동 만료됩니다', message)
        self.assertNotIn('120분', message)
        self.assertNotIn('2시간 세션', message)
        self.assertTrue(message.rstrip().endswith('• 최근 크롤링 로그'))

    def test_default_token_is_30_days_and_100_uses(self):
        manager = self.make_manager()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('NGROK_TOKEN_MINUTES', None)
            os.environ.pop('NGROK_TOKEN_MAX_USES', None)
            with mock.patch.object(ngrok_manager, 'generate_access_token', return_value='testtoken') as token_mock:
                success = manager.send_access_url()

        self.assertTrue(success)
        token_mock.assert_called_once_with(expires_minutes=43200, max_uses=100)
        message = manager.notifier.send_message.call_args.args[0]
        self.assertIn('최대 100회 사용 가능', message)
        self.assertIn('30일 후 자동 만료됩니다', message)
        self.assertNotIn('43200분', message)

    def test_env_overrides_default_token_minutes_and_max_uses(self):
        manager = self.make_manager()

        with mock.patch.dict(os.environ, {'NGROK_TOKEN_MINUTES': '2880', 'NGROK_TOKEN_MAX_USES': '7'}):
            with mock.patch.object(ngrok_manager, 'generate_access_token', return_value='testtoken') as token_mock:
                success = manager.send_access_url()

        self.assertTrue(success)
        token_mock.assert_called_once_with(expires_minutes=2880, max_uses=7)
        message = manager.notifier.send_message.call_args.args[0]
        self.assertIn('최대 7회 사용 가능', message)
        self.assertIn('2일 후 자동 만료됩니다', message)

    def test_invalid_env_values_fall_back_to_defaults(self):
        for minutes, uses in (('', ''), ('abc', 'xyz'), ('0', '-3'), ('  ', '  ')):
            with self.subTest(minutes=minutes, uses=uses):
                with mock.patch.dict(os.environ, {'NGROK_TOKEN_MINUTES': minutes, 'NGROK_TOKEN_MAX_USES': uses}):
                    self.assertEqual(ngrok_manager.get_token_minutes(), 43200)
                    self.assertEqual(ngrok_manager.get_token_max_uses(), 100)


class TokenDefaultsAndFormatTest(unittest.TestCase):
    def test_format_token_expiry_reads_naturally(self):
        cases = {
            43200: '30일 후',
            1440: '1일 후',
            2880: '2일 후',
            120: '2시간 후',
            60: '1시간 후',
            90: '90분 후',
            45: '45분 후',
            1500: '25시간 후',
        }
        for minutes, expected in cases.items():
            with self.subTest(minutes=minutes):
                self.assertEqual(ngrok_manager.format_token_expiry(minutes), expected)

    def test_generate_access_token_uses_30_day_100_use_defaults(self):
        import json
        import tempfile
        from datetime import datetime

        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / '.access_tokens.json'
            with mock.patch.object(ngrok_manager, '_TOKENS_FILE', token_file), \
                    mock.patch.dict(os.environ, {'NGROK_TOKEN_MINUTES': '', 'NGROK_TOKEN_MAX_USES': ''}):
                before = datetime.now()
                token = ngrok_manager.generate_access_token()
                after = datetime.now()

            saved = json.loads(token_file.read_text(encoding='utf-8'))[token]
            expires_at = datetime.fromisoformat(saved['expires_at'])
            self.assertEqual(saved['max_uses'], 100)
            self.assertEqual(saved['used_count'], 0)
            self.assertGreaterEqual(expires_at - before, timedelta(days=30) - timedelta(seconds=2))
            self.assertLessEqual(expires_at - after, timedelta(days=30) + timedelta(seconds=2))

    def test_generate_access_token_honors_env_defaults(self):
        import json
        import tempfile
        from datetime import datetime

        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / '.access_tokens.json'
            with mock.patch.object(ngrok_manager, '_TOKENS_FILE', token_file), \
                    mock.patch.dict(os.environ, {'NGROK_TOKEN_MINUTES': '90', 'NGROK_TOKEN_MAX_USES': '3'}):
                token = ngrok_manager.generate_access_token()

            saved = json.loads(token_file.read_text(encoding='utf-8'))[token]
            expires_at = datetime.fromisoformat(saved['expires_at'])
            self.assertEqual(saved['max_uses'], 3)
            self.assertAlmostEqual((expires_at - datetime.now()).total_seconds(), 90 * 60, delta=10)


if __name__ == '__main__':
    unittest.main()
