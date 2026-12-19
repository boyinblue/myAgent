#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ngrok_manager 고정 도메인·안내 문구 단위 테스트

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import sys
import unittest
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
    def test_two_hour_session_notice_removed_and_token_expiry_kept(self):
        with mock.patch.object(ngrok_manager, 'TelegramNotifier', return_value=mock.MagicMock()):
            manager = ngrok_manager.NgrokManager()
        manager.public_url = f'https://{DEFAULT_DOMAIN}'
        manager.notifier = mock.MagicMock()
        manager.notifier.send_message.return_value = True

        with mock.patch.object(ngrok_manager, 'generate_access_token', return_value='testtoken') as token_mock:
            success = manager.send_access_url(expires_minutes=120, max_uses=5)

        self.assertTrue(success)
        token_mock.assert_called_once_with(expires_minutes=120, max_uses=5)
        message = manager.notifier.send_message.call_args.args[0]
        self.assertIn(f'https://{DEFAULT_DOMAIN}/?token=testtoken', message)
        self.assertIn('최대 5회 사용 가능', message)
        self.assertIn('120분 후 자동 만료됩니다', message)
        self.assertNotIn('최대 2시간', message)
        self.assertNotIn('2시간', message)
        self.assertTrue(message.rstrip().endswith('• 최근 크롤링 로그'))


if __name__ == '__main__':
    unittest.main()
