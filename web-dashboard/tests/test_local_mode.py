#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""is_local_mode() 이중 검증 단위 테스트 (집 LAN 허용 · ngrok/외부 차단)

로그인 관문이 생긴 뒤로 로컬 모드는 로그인을 대신하지 않으므로, 판정 함수를 요청 문맥에서 직접 확인합니다.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app

NGROK_HOST = 'angelia-nonpapistic-interregionally.ngrok-free.dev'
APACHE_LAN_HEADERS = {
    'X-Forwarded-For': '192.168.0.55',
    'X-Forwarded-Host': '192.168.0.21',
    'X-Forwarded-Proto': 'https',
}


class LocalModeTest(unittest.TestCase):
    """is_local_mode() 를 요청 문맥 안에서 직접 불러 집 LAN/외부 판정을 확인합니다."""

    def setUp(self):
        self.client = dashboard_app.app.test_client()

    def request(self, headers=None, remote_addr='127.0.0.1', local_mode='1', path='/api/photos'):
        with mock.patch.dict(os.environ, {'DASHBOARD_LOCAL_MODE': local_mode}):
            return self.client.get(path, headers=headers or {}, environ_base={'REMOTE_ADDR': remote_addr})

    def local_mode(self, headers=None, remote_addr='127.0.0.1', local_mode='1'):
        with mock.patch.dict(os.environ, {'DASHBOARD_LOCAL_MODE': local_mode}), \
             dashboard_app.app.test_request_context('/', headers=headers or {},
                                                    environ_base={'REMOTE_ADDR': remote_addr}):
            return dashboard_app.is_local_mode()

    def assert_local(self, headers=None, **kwargs):
        self.assertTrue(self.local_mode(headers=headers, **kwargs))

    def assert_blocked(self, headers=None, **kwargs):
        self.assertFalse(self.local_mode(headers=headers, **kwargs))

    # ── 기본 조건 ────────────────────────────────────────────────────

    def test_local_mode_off_direct_loopback_blocked(self):
        self.assert_blocked(headers={}, local_mode='0')

    def test_direct_loopback_without_proxy_headers_allowed(self):
        self.assert_local(headers={})

    def test_non_loopback_peer_blocked_even_without_proxy_headers(self):
        self.assert_blocked(headers={}, remote_addr='192.168.0.55')

    def test_non_loopback_peer_blocked_even_with_lan_headers(self):
        self.assert_blocked(headers=APACHE_LAN_HEADERS, remote_addr='192.168.0.55')

    # ── Apache 경유 집 LAN (허용) ────────────────────────────────────

    def test_apache_lan_ip_allowed(self):
        self.assert_local(headers=APACHE_LAN_HEADERS)

    def test_apache_lan_hostname_allowed(self):
        self.assert_local(headers={
            'X-Forwarded-For': '192.168.0.55',
            'X-Forwarded-Host': 'raspberrypi.local',
            'X-Forwarded-Proto': 'https',
        })

    def test_private_and_loopback_client_addresses_allowed(self):
        for ip in ('10.0.0.12', '172.16.0.9', '172.31.255.254', '192.168.1.20',
                   '127.0.0.1', '::1', '::ffff:192.168.0.55', 'fd12:3456::1', '[::1]'):
            with self.subTest(ip=ip):
                self.assert_local(headers={'X-Forwarded-For': ip, 'X-Forwarded-Host': '192.168.0.21'})

    def test_local_host_forms_allowed(self):
        for host in ('localhost', 'LOCALHOST', 'localhost:5000', 'raspberrypi.local',
                     '192.168.0.21:8443', '10.1.2.3', '[::1]:5000', 'fd00::1'):
            with self.subTest(host=host):
                self.assert_local(headers={'X-Forwarded-For': '192.168.0.55', 'X-Forwarded-Host': host})

    def test_private_x_real_ip_allowed(self):
        self.assert_local(headers={
            **APACHE_LAN_HEADERS,
            'X-Real-IP': '192.168.0.55',
        })

    # ── ngrok·외부 (차단) ───────────────────────────────────────────

    def test_ngrok_external_blocked(self):
        self.assert_blocked(headers={
            'X-Forwarded-For': '203.0.113.10',
            'X-Forwarded-Host': NGROK_HOST,
            'X-Forwarded-Proto': 'https',
        })

    def test_ngrok_spoofed_left_xff_blocked(self):
        # 앞쪽에 사설 IP 를 끼워 넣어도 프록시가 직접 본 마지막 IP 가 공인이면 차단
        self.assert_blocked(headers={
            'X-Forwarded-For': '192.168.0.5, 203.0.113.10',
            'X-Forwarded-Host': '192.168.0.21',
        })

    def test_ngrok_domain_with_private_xff_blocked(self):
        self.assert_blocked(headers={
            'X-Forwarded-For': '192.168.0.5',
            'X-Forwarded-Host': NGROK_HOST,
        })

    def test_ngrok_domain_in_host_header_only_blocked(self):
        self.assert_blocked(headers={
            'X-Forwarded-For': '192.168.0.5',
            'Host': NGROK_HOST,
        })

    def test_ngrok_domain_in_any_x_forwarded_host_blocked(self):
        self.assert_blocked(headers={
            'X-Forwarded-For': '192.168.0.5',
            'X-Forwarded-Host': f'192.168.0.21, {NGROK_HOST}',
        })

    def test_other_public_domains_blocked(self):
        for host in ('example.ngrok.io', 'example.ngrok.app', 'myagent.example.com',
                     '1.2.3.4', '8.8.8.8', '169.254.1.1', '100.64.0.1', '.local'):
            with self.subTest(host=host):
                self.assert_blocked(headers={'X-Forwarded-For': '192.168.0.55', 'X-Forwarded-Host': host})

    def test_public_x_forwarded_for_blocked(self):
        for ip in ('203.0.113.10', '8.8.8.8', 'is-an-invalid-ip', '169.254.1.1', '::ffff:203.0.113.10'):
            with self.subTest(ip=ip):
                self.assert_blocked(headers={'X-Forwarded-For': ip, 'X-Forwarded-Host': '192.168.0.21'})

    def test_missing_empty_or_forwarded_only_headers_blocked(self):
        cases = {
            'X-Forwarded-Proto only': {'X-Forwarded-Proto': 'https'},
            'Forwarded only': {'Forwarded': 'for=192.168.0.5;proto=https;host=192.168.0.21'},
            'X-Real-IP only': {'X-Real-IP': '192.168.0.55', 'X-Forwarded-Host': '192.168.0.21'},
            'empty X-Forwarded-For': {'X-Forwarded-For': '', 'X-Forwarded-Host': '192.168.0.21'},
            'blank X-Forwarded-For value': {'X-Forwarded-For': ' , ', 'X-Forwarded-Host': '192.168.0.21'},
        }
        for label, headers in cases.items():
            with self.subTest(case=label):
                self.assert_blocked(headers=headers)

    def test_public_x_real_ip_blocked(self):
        self.assert_blocked(headers={
            'X-Forwarded-For': '192.168.0.55',
            'X-Forwarded-Host': '192.168.0.21',
            'X-Real-IP': '203.0.113.10',
        })

    # ── /api/photos 엔드포인트: 로컬 모드여도 로그인 없이는 열리지 않음 ──────────

    def test_api_photos_needs_login_even_from_apache_lan(self):
        resp = self.request(headers=APACHE_LAN_HEADERS, path='/api/photos')
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()['code'], 'login_required')

    def test_api_photos_needs_login_from_ngrok(self):
        resp = self.request(headers={
            'X-Forwarded-For': '203.0.113.10',
            'X-Forwarded-Host': NGROK_HOST,
            'X-Forwarded-Proto': 'https',
        }, path='/api/photos')
        self.assertEqual(resp.status_code, 401)


if __name__ == '__main__':
    unittest.main()
