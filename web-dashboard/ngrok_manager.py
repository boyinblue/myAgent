#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ngrok 터널 관리자 및 텔레그램 알림"""

import os
import re
import sys
import time
import subprocess
import requests
import secrets
import json
from pathlib import Path
from datetime import datetime, timedelta
import shutil
import signal

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# content-crawler/utils에 접근하기 위해 경로 추가
content_crawler = project_root / 'content-crawler'
if str(content_crawler) not in sys.path:
    sys.path.insert(0, str(content_crawler))

from utils.telegram_notifier import TelegramNotifier

# 토큰 저장 파일 (프로세스 간 공유용)
_TOKENS_FILE = Path(__file__).parent / '.access_tokens.json'

# 일회용 토큰 저장소
active_tokens = {}


def find_ngrok_config():
    """Find an existing ngrok config, including pre-Snap/default locations."""
    configured = os.getenv('NGROK_CONFIG', '').strip()
    candidates = [
        Path(configured).expanduser() if configured else None,
        Path.home() / 'snap' / 'ngrok' / 'common' / '.config' / 'ngrok' / 'ngrok.yml',
        Path.home() / '.config' / 'ngrok' / 'ngrok.yml',
        Path(os.environ.get('APPDATA', '')) / 'ngrok' / 'ngrok.yml',
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return str(candidate)
    return None


def find_ngrok_exe():
    """ngrok 실행 파일 경로 찾기"""
    # 1. shutil.which로 PATH에서 찾기
    ngrok_path = shutil.which('ngrok')
    if ngrok_path:
        return ngrok_path

    # 2. 설치된 경로들에서 찾기 (Windows)
    possible_paths = [
        Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'ngrok' / 'ngrok.exe',
        Path(os.environ.get('ProgramFiles', 'C:\\Program Files')) / 'ngrok' / 'ngrok.exe',
        Path('C:\\Program Files (x86)') / 'ngrok' / 'ngrok.exe',
        Path(os.environ.get('USERPROFILE', '')) / 'ngrok' / 'ngrok.exe',
    ]

    for path in possible_paths:
        if path.exists():
            return str(path)

    return None


# 고정 ngrok 도메인 (무료 계정 dev domain). 재시작해도 같은 주소로 열립니다.
DEFAULT_NGROK_DOMAIN = 'angelia-nonpapistic-interregionally.ngrok-free.dev'


def normalize_ngrok_domain(value):
    """도메인 문자열에서 앞뒤 공백과 https:// 같은 스킴·경로를 떼어냅니다."""
    domain = (value or '').strip()
    if '://' in domain:
        domain = domain.split('://', 1)[1]
    return domain.split('/', 1)[0].strip()


def get_ngrok_domain():
    """NGROK_DOMAIN 환경변수(없으면 기본 도메인)를 정리해 돌려줍니다."""
    return normalize_ngrok_domain(os.getenv('NGROK_DOMAIN')) or DEFAULT_NGROK_DOMAIN


def _ngrok_uses_url_flag(ngrok_exe):
    """ngrok agent 버전에 맞는 고정 도메인 플래그를 고릅니다.

    - v3.16.0 이상: --url (--domain 은 deprecated)
    - v3.16.0 미만: --domain (--url 없음)
    버전을 확인하지 못하면 모든 v3 agent 에서 동작하는 --domain 을 씁니다.
    """
    try:
        result = subprocess.run(
            [ngrok_exe, 'version'],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = f"{result.stdout or ''} {result.stderr or ''}"
        match = re.search(r'(\d+)\.(\d+)\.\d+', output)
        if not match:
            return False
        return (int(match.group(1)), int(match.group(2))) >= (3, 16)
    except Exception:
        return False


def build_ngrok_command(ngrok_exe, port, config_path=None):
    """ngrok http 명령어 목록을 만듭니다 (고정 도메인 포함)."""
    domain = get_ngrok_domain()
    flag = '--url' if _ngrok_uses_url_flag(ngrok_exe) else '--domain'
    command = [ngrok_exe, 'http', str(port), f'{flag}={domain}']
    if config_path:
        command.extend(['--config', config_path])
    return command


# 접속 토큰 기본 유효시간(분)·사용 횟수. .env의 NGROK_TOKEN_MINUTES·NGROK_TOKEN_MAX_USES 로 바꿀 수 있습니다.
DEFAULT_TOKEN_MINUTES = 43200   # 30일
DEFAULT_TOKEN_MAX_USES = 100


def _positive_int_env(name, default):
    """양의 정수 환경변수를 읽습니다. 비었거나 해석할 수 없으면 기본값."""
    raw = str(os.getenv(name, '') or '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def get_token_minutes():
    """접속 토큰 기본 유효시간(분). NGROK_TOKEN_MINUTES, 기본 43200(30일)."""
    return _positive_int_env('NGROK_TOKEN_MINUTES', DEFAULT_TOKEN_MINUTES)


def get_token_max_uses():
    """접속 토큰 기본 최대 사용 횟수. NGROK_TOKEN_MAX_USES, 기본 100."""
    return _positive_int_env('NGROK_TOKEN_MAX_USES', DEFAULT_TOKEN_MAX_USES)


def format_token_expiry(expires_minutes):
    """만료 안내 문구를 사람이 읽기 좋게 돌려줍니다.

    1440분 이상이고 하루 단위면 'N일 후', 60분 이상이고 시간 단위면 'N시간 후', 그 외에는 'N분 후'.
    예: 43200 → '30일 후', 120 → '2시간 후', 90 → '90분 후'
    """
    minutes = int(expires_minutes)
    if minutes >= 1440 and minutes % 1440 == 0:
        return f'{minutes // 1440}일 후'
    if minutes >= 60 and minutes % 60 == 0:
        return f'{minutes // 60}시간 후'
    return f'{minutes}분 후'


def generate_access_token(expires_minutes=None, max_uses=None):
    """접속 토큰 생성 및 파일 저장 (제한 횟수 사용)

    기본 유효시간·횟수는 NGROK_TOKEN_MINUTES(43200분 = 30일)·NGROK_TOKEN_MAX_USES(100회).
    """
    if expires_minutes is None:
        expires_minutes = get_token_minutes()
    if max_uses is None:
        max_uses = get_token_max_uses()
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now() + timedelta(minutes=expires_minutes)

    token_data = {
        'created_at': datetime.now().isoformat(),
        'expires_at': expires_at.isoformat(),
        'used': False,
        'used_count': 0,
        'max_uses': max_uses,
    }

    # 메모리에 저장
    active_tokens[token] = token_data

    # 파일에 저장 (프로세스 간 공유용)
    try:
        all_tokens = {}
        if _TOKENS_FILE.exists():
            with open(_TOKENS_FILE, 'r', encoding='utf-8') as f:
                all_tokens = json.load(f)
        all_tokens[token] = token_data
        with open(_TOKENS_FILE, 'w', encoding='utf-8') as f:
            json.dump(all_tokens, f)
    except Exception as e:
        print(f"[!] 토큰 파일 저장 실패: {e}")

    return token


class NgrokManager:
    """ngrok 터널 관리"""

    def __init__(self):
        self.process = None
        self.public_url = None
        self.notifier = TelegramNotifier()

    def _cleanup_stale_ngrok(self):
        """이전 ngrok 잔여 프로세스 정리"""
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/IM', 'ngrok.exe'], check=False, capture_output=True)
            else:
                subprocess.run(['pkill', '-f', 'ngrok'], check=False, capture_output=True)
        except Exception:
            pass

    def start_tunnel(self, port=5000):
        """ngrok 터널 시작"""
        print(f"[*] ngrok 터널 시작 (포트: {port})...")

        # ngrok 실행 파일 찾기
        ngrok_exe = find_ngrok_exe()
        if not ngrok_exe:
            print("[!] ngrok을 찾을 수 없습니다.")
            print("[!] 설치해주세요: https://ngrok.com/download")
            return None

        print(f"[*] ngrok 경로: {ngrok_exe}")

        # 이전 ngrok 프로세스가 남아있으면 정리
        self._cleanup_stale_ngrok()

        # ngrok 프로세스 시작 (고정 도메인: 재시작해도 같은 주소로 열림)
        try:
            config_path = find_ngrok_config()
            command = build_ngrok_command(ngrok_exe, port, config_path)
            print(f"[*] 실행 명령: {' '.join(command)}")
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except Exception as e:
            print(f"[!] ngrok 실행 실패: {e}")
            return None

        # 짧은 시간 대기 후 프로세스가 즉시 종료되었는지 확인 (=ngrok 오류)
        time.sleep(0.5)
        if self.process.poll() is not None:
            _, stderr = self.process.communicate(timeout=2)
            if 'authentication failed' in stderr or 'authtoken' in stderr:
                print("[!] ngrok 인증 실패: authtoken이 설정되지 않았습니다.")
                return None
            if 'unknown flag' in stderr.lower() or 'flag provided but not defined' in stderr.lower():
                print("[!] ngrok agent가 고정 도메인 플래그를 지원하지 않습니다. ngrok을 최신 버전으로 업데이트해주세요.")
            print(f"[!] ngrok 프로세스 오류:\n{stderr}")
            return None

        # ngrok API가 준비될 때까지 재시도 (최대 10초)
        max_retries = 10
        for i in range(max_retries):
            time.sleep(1)
            self.public_url = self._get_public_url()
            if self.public_url:
                print(f"[+] ngrok 터널 생성됨: {self.public_url}")
                return self.public_url
            if i < max_retries - 1:
                print(f"[*] ngrok API 재시도... ({i+1}/{max_retries})")

        print("[!] ngrok URL을 가져올 수 없습니다.")
        return None

    def _get_public_url(self):
        """ngrok 로컬 API에서 public URL 가져오기"""
        try:
            resp = requests.get('http://localhost:4040/api/tunnels', timeout=5)
            resp.raise_for_status()
            tunnels = resp.json().get('tunnels', [])

            if not tunnels:
                return None

            # HTTPS URL 우선
            for tunnel in tunnels:
                if tunnel.get('proto') == 'https':
                    return tunnel.get('public_url')

            # 없으면 첫 번째 URL
            return tunnels[0].get('public_url')

        except Exception as e:
            print(f"[!] ngrok API 오류: {e}")
            return None

    def send_access_url(self, expires_minutes=None, max_uses=None):
        """토큰이 포함된 접속 URL을 텔레그램으로 전송

        기본 유효시간·횟수는 NGROK_TOKEN_MINUTES(43200분 = 30일)·NGROK_TOKEN_MAX_USES(100회).
        """
        if not self.public_url:
            print("[!] ngrok URL이 없습니다.")
            return False

        if expires_minutes is None:
            expires_minutes = get_token_minutes()
        if max_uses is None:
            max_uses = get_token_max_uses()

        token = generate_access_token(expires_minutes=expires_minutes, max_uses=max_uses)
        access_url = f"{self.public_url}/?token={token}"

        message = f"""🌐 **웹 대시보드 접속 URL**

{access_url}

⚠️ **보안 안내**
- 제한 횟수 URL입니다 (최대 {max_uses}회 사용 가능)
- {format_token_expiry(expires_minutes)} 자동 만료됩니다
- URL을 타인과 공유하지 마세요

📊 **대시보드 기능**
• 아카이브 포스트 검색/조회
• 플랫폼별 통계 및 차트
• 크롤링 수동 트리거
• 최근 크롤링 로그"""

        success = self.notifier.send_message(message)

        if success:
            print("[+] 텔레그램으로 접속 URL 전송 완료")
            print(f"[+] 토큰: {token[:16]}...")
        else:
            print("[!] 텔레그램 전송 실패")
            print(f"[!] 수동 접속 URL: {access_url}")

        return success

    def stop_tunnel(self):
        """ngrok 터널 종료"""
        if self.process:
            print("[*] ngrok 터널 종료 중...")
            self.process.terminate()
            self.process.wait(timeout=5)
            print("[+] ngrok 터널 종료됨")


def main():
    """메인 함수 - Flask 앱과 ngrok 동시 실행"""
    import threading
    remote_port = int(os.getenv('DASHBOARD_REMOTE_PORT', '5000'))

    # app.py를 여기서 import (순환 참조 방지)
    import app as flask_app

    def run_flask():
        flask_app.app.run(host='127.0.0.1', port=remote_port, debug=False, use_reloader=False)

    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    time.sleep(2)

    manager = NgrokManager()
    url = manager.start_tunnel(port=remote_port)

    if url:
        manager.send_access_url()

        print("\n" + "=" * 60)
        print("웹 대시보드가 시작되었습니다.")
        print("Ctrl+C를 눌러 종료하세요.")
        print("=" * 60 + "\n")

        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[*] 종료 신호 받음...")
            manager.stop_tunnel()
    else:
        error_message = """❌ **웹 대시보드 실행 실패**

ngrok 터널을 생성할 수 없습니다.

**확인 사항:**
1. ngrok이 설치되었는지 확인
2. ngrok authtoken이 설정되었는지 확인:
<code>ngrok config add-authtoken YOUR_TOKEN</code>

3. authtoken 발급: https://dashboard.ngrok.com/get-started/your-authtoken

설정 후 다시 시도해주세요."""

        try:
            manager.notifier.send_message(error_message)
            print("[+] 오류 메시지를 텔레그램으로 전송했습니다.")
        except Exception as e:
            print(f"[!] 텔레그램 전송 실패: {e}")
            print(f"[!] 오류 내용:\n{error_message}")

        print("[!] ngrok 터널을 시작할 수 없습니다.")


if __name__ == '__main__':
    main()
