# -*- coding: utf-8 -*-
"""웹 대시보드 메인 애플리케이션"""

import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import sqlite3
import io
import hmac
import ipaddress
import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, jsonify, redirect, url_for, session, g, abort, send_file
from pathlib import Path
from contextlib import redirect_stdout

# 프로젝트 루트를 sys.path에 추가
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# content-crawler/utils에 접근하기 위해 경로 추가
content_crawler = project_root / 'content-crawler'
if str(content_crawler) not in sys.path:
    sys.path.insert(0, str(content_crawler))

chatbot_dir = project_root / 'chatbot'
if str(chatbot_dir) not in sys.path:
    sys.path.insert(0, str(chatbot_dir))

from utils.secrets import load_environment
load_environment()

# ngrok_manager의 토큰 관리 함수 import
import ngrok_manager
import json

# 데이터베이스 마이그레이션을 위해 ArchiveManager import
from archive_manager import ArchiveManager

app = Flask(__name__)
app.config['TEMPLATES_AUTO_RELOAD'] = True

# 세션 서명 키. .env 의 FLASK_SECRET_KEY 가 없으면 서버가 시작할 때마다 무작위 키가 바뀌어
# 관리자 로그인이 전부 풀리고, 열어 둔 화면에서 AI 분석·삭제 같은 관리자 요청이 403 Unauthorized 로 실패했습니다.
# 그래서 키가 없으면 처음 한 번 만든 키를 credentials/ 에 0600 으로 저장해 두고 다시 씁니다.
FLASK_SECRET_FILE = project_root / 'credentials' / 'flask_secret_key'


def load_flask_secret_key(path: Path | None = None) -> str:
    """FLASK_SECRET_KEY(환경변수) → 없으면 저장해 둔 키 → 그것도 없으면 새로 만들어 저장."""
    env_key = os.getenv('FLASK_SECRET_KEY', '').strip()
    if env_key:
        return env_key
    key_file = Path(path) if path is not None else FLASK_SECRET_FILE
    try:
        if key_file.exists():
            saved = key_file.read_text(encoding='utf-8').strip()
            if saved:
                return saved
        key_file.parent.mkdir(parents=True, exist_ok=True)
        new_key = secrets.token_hex(32)
        try:
            fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:   # 그사이 다른 프로세스가 먼저 만듦
            return key_file.read_text(encoding='utf-8').strip() or os.urandom(32).hex()
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(new_key)
        return new_key
    except OSError:
        return os.urandom(32).hex()


app.secret_key = load_flask_secret_key()
# 세션 쿠키는 httpOnly·SameSite 로만 보내고 비밀번호는 절대 쿠키·저장소에 넣지 않습니다.
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# 로그인 유지: 브라우저를 닫아도 세션이 바로 사라지지 않게 영속 쿠키(30일)로 보냅니다.
# (관리자 권한은 예전처럼 ADMIN_TIMEOUT_SECONDS 무활동 타임아웃으로 따로 풀립니다 — 보안 정책 그대로)
SESSION_LIFETIME_DAYS = 30
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=SESSION_LIFETIME_DAYS)
_thumbnail_refresh_cache = {}
_admin_login_failures: dict[str, list[float]] = {}
_admin_login_locked_until: dict[str, float] = {}
_admin_login_lock = threading.Lock()
ADMIN_LOGIN_MAX_FAILURES = 5
ADMIN_LOGIN_WINDOW_SECONDS = 15 * 60
ADMIN_LOGIN_LOCK_SECONDS = 30 * 60
# /api/auth/login (아이디·비밀번호 로그인) 시도 제한: IP+아이디 기준 5분에 5회 실패 → 429
_auth_login_failures: dict[str, list[float]] = {}
_auth_login_locked_until: dict[str, float] = {}
_auth_login_lock = threading.Lock()
AUTH_LOGIN_MAX_FAILURES = 5
AUTH_LOGIN_WINDOW_SECONDS = 5 * 60
AUTH_LOGIN_LOCK_SECONDS = 5 * 60
AUTH_INVALID_MESSAGE = '아이디 또는 비밀번호가 올바르지 않습니다.'
ADMIN_INVALID_MESSAGE = '아이디 또는 비밀번호가 올바르지 않습니다.'
# 관리자 로그아웃(무활동 타임아웃): 관리자 세션은 마지막 활동 뒤 이만큼(기본 5분) 지나면 풀립니다.
# DASHBOARD_ADMIN_TIMEOUT_MINUTES 로 분 단위 변경 (예: 10 → 600초).
def _admin_timeout_seconds_from_env() -> int:
    raw = (os.getenv('DASHBOARD_ADMIN_TIMEOUT_MINUTES', '') or '').strip()
    try:
        minutes = float(raw) if raw else 5.0
    except ValueError:
        minutes = 5.0
    return max(1, int(minutes * 60))


ADMIN_TIMEOUT_SECONDS = _admin_timeout_seconds_from_env()
# 화면이 저절로 되풀이해 보내는 '수동 확인' 요청(GET) — 관리자 무활동 시간을 늘리지 않습니다.
# /api/admin/status · /api/health(60초) · /api/office(사무실 폴링) · 크롤 진행 폴링 · /static
ADMIN_TIMEOUT_PASSIVE_PATHS = frozenset({
    '/api/admin/status', '/api/auth/me', '/api/health', '/api/health/pi-metrics', '/api/office',
    '/api/crawl-status', '/api/crawl-progress', '/api/iphone-usb/status', '/api/day-links/status',
})
ADMIN_TIMEOUT_PASSIVE_PREFIXES = ('/static/',)
# 민감 사진은 관리자 로그인(is_admin)만으로 볼 수 있습니다 — 예전 2차 비밀번호는 없앴습니다.
HEALTH_CACHE_SECONDS = 5 * 60   # Telegram·Google 에 실제로 물어보는 검사라 이만큼은 지난 결과를 보여줍니다
_health_cache = {'at': 0.0, 'data': None}
_health_lock = threading.Lock()

# 토큰 저장 파일
_TOKENS_FILE = Path(__file__).parent / '.access_tokens.json'


tools_dir = project_root / 'tools'
if str(tools_dir) not in sys.path:
    sys.path.insert(0, str(tools_dir))

import crawl_runner  # 로컬 크롤러 실행/상태 조회
import disks  # 사진 디스크 상태·Disk 수명
import external_access  # 🌐 외부 접속 시도 감지 → 텔레그램 요약 알림
import ip_block  # 🛡️ 스캔 경로 자동 차단 · IP/CIDR 블랙리스트
import csrf  # 🛡️ CSRF 방어 — 상태 변경 요청 출처 검증 · 로그인 CSRF 토큰
import security_headers  # 🔒 HTTP 보안 헤더 · Server 버전 숨김
import pi_metrics  # Health Check 🌡️ 라즈베리파이 온도·쓰로틀 이력
import gemini_status  # Gemini 한도 도달 기록
import llm_health  # LLM 서버 마지막 성공·끊김 기록 (Health Check)
import gemini_usage  # Gemini API 사용 히스토리 (gemini_usage_log)
import photo_index
import photo_ai
import post_hide_ai  # 비추억 글(착장·쇼핑·리뷰 등) 후보 찾기 (tools/post_hide_ai.py)
import guest_share  # 🔐 URL 초대장 — PIN 필수 + 원본 다운로드 허용 게스트 열람


# ── 서버 버전(배포 확인) ────────────────────────────────────────────
# Settings 탭에 '지금 서버가 어느 커밋으로 떠 있는지'를 보여 줍니다.
# BOOT_GIT_INFO 는 이 Flask 프로세스가 시작할 때 읽은 커밋이라, 그 뒤에 받아 둔
# 커밋(디스크의 HEAD)과 다르면 화면에서 '재시작 필요'로 알려 줄 수 있습니다.
GIT_INFO_MEMO_SECONDS = 30   # 대시보드가 자주 물어봐도 git 을 매번 부르지 않게
_git_info_memo = {'at': 0.0, 'data': None}


def _read_git_info(root: Path | None = None) -> dict:
    """`root`(기본: 프로젝트 루트)의 HEAD 커밋 정보 한 건.
    git 이 없거나 저장소가 아니어도 예외를 던지지 않고 available=False 로 돌려줍니다."""
    target = str(root or project_root)
    try:
        out = subprocess.run(
            ['git', '-C', target, '-c', 'core.quotepath=false', 'log', '-1',
             '--format=%h%n%H%n%ci%n%D%n%s'],
            capture_output=True, text=True, timeout=3,
        )
    except FileNotFoundError:
        return {'available': False, 'error': 'git 명령을 찾을 수 없음'}
    except subprocess.TimeoutExpired:
        return {'available': False, 'error': 'git 응답 없음(3초 초과)'}
    except Exception as exc:
        return {'available': False, 'error': f'{type(exc).__name__}: {exc}'}

    if out.returncode != 0:
        lines = [line for line in (out.stderr or '').strip().splitlines() if line.strip()]
        detail = lines[-1] if lines else f'git 종료 코드 {out.returncode}'
        if 'not a git repository' in detail or 'filesystem boundary' in detail:
            detail = 'git 저장소 아님'
        elif 'cannot change to' in detail or 'No such file or directory' in detail:
            detail = '프로젝트 폴더를 찾을 수 없음'
        elif 'dubious ownership' in detail:
            detail = 'git 저장소 소유자가 달라 읽을 수 없음'
        return {'available': False, 'error': detail}

    parts = (out.stdout or '').strip('\n').split('\n', 4)
    if len(parts) < 5 or not parts[0].strip():
        return {'available': False, 'error': 'git log 출력을 해석하지 못함'}

    short, full, committed, refs, subject = (
        parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip(), parts[4].strip())
    branch = ''
    for ref in refs.split(','):
        ref = ref.strip()
        if ref.startswith('HEAD -> '):
            branch = ref[len('HEAD -> '):].strip()
        elif not branch and ref and 'tag: ' not in ref:
            branch = ref
    return {
        'available': True,
        'short': short,
        'full': full,
        'committed': committed,                     # 2026-12-18 01:36:44 +0900
        'committed_display': committed[:16],        # 2026-12-18 01:36
        'subject': subject,
        'branch': branch,
    }


def _current_git_info(force: bool = False) -> dict:
    """디스크에 있는 지금 HEAD (pull 로 새 커밋이 왔는지 보려는 용도). 짧게 캐시합니다."""
    now = time.time()
    memo = _git_info_memo
    if not force and memo['data'] is not None and now - memo['at'] < GIT_INFO_MEMO_SECONDS:
        return memo['data']
    data = _read_git_info()
    memo['data'], memo['at'] = data, now
    return data


BOOT_GIT_INFO = _read_git_info()   # 이 프로세스가 시작할 때의 커밋 (배포 확인 기준)


def _load_startup_crawl_policy() -> tuple[bool, int]:
    """시작 시 자동 크롤링 정책을 config/env에서 로드합니다."""
    enabled = os.getenv('CRAWL_AUTO_TRIGGER_ON_STARTUP', '1').strip() not in {'0', 'false', 'False'}
    interval_hours = int(os.getenv('CRAWL_INTERVAL_HOURS', '24').strip() or '24')

    config_path = project_root / 'config.json'
    try:
        if config_path.exists():
            with open(config_path, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            crawler_cfg = cfg.get('crawler', {})
            if isinstance(crawler_cfg, dict):
                if 'auto_trigger_on_startup' in crawler_cfg:
                    enabled = bool(crawler_cfg.get('auto_trigger_on_startup'))
                if 'startup_interval_hours' in crawler_cfg:
                    interval_hours = int(crawler_cfg.get('startup_interval_hours') or interval_hours)
    except Exception as exc:
        print(f"[!] 자동 크롤링 정책 로드 실패: {exc}")

    if interval_hours < 1:
        interval_hours = 1
    return enabled, interval_hours


def auto_trigger_crawl_if_due() -> dict:
    """서비스 시작 시 마지막 완료 시각을 확인해 주기 초과면 크롤링을 실행합니다."""
    enabled, interval_hours = _load_startup_crawl_policy()
    if not enabled:
        return {'triggered': False, 'reason': 'disabled'}

    try:
        running, _owner = crawl_runner.is_running()
        if running:
            return {'triggered': False, 'reason': 'already_running'}

        finished_at = crawl_runner.last_finished_at()
        if finished_at is None:
            ok, msg = crawl_runner.start_crawl('')
            return {'triggered': ok, 'reason': 'no_history', 'message': msg}

        now = datetime.now(finished_at.tzinfo) if finished_at.tzinfo else datetime.now()
        elapsed_hours = (now - finished_at).total_seconds() / 3600.0

        if elapsed_hours >= interval_hours:
            ok, msg = crawl_runner.start_crawl('')
            return {
                'triggered': ok,
                'reason': 'interval_exceeded',
                'elapsed_hours': round(elapsed_hours, 2),
                'threshold_hours': interval_hours,
                'message': msg,
            }

        return {
            'triggered': False,
            'reason': 'interval_not_exceeded',
            'elapsed_hours': round(elapsed_hours, 2),
            'threshold_hours': interval_hours,
        }
    except Exception as exc:
        return {'triggered': False, 'reason': 'error', 'error': str(exc)}


# 로컬 리버스 프록시(Apache·ngrok)가 붙이는 헤더. 하나라도 있으면 프록시 경유 요청입니다.
_PROXY_HEADERS = (
    'X-Forwarded-For',
    'X-Forwarded-Host',
    'X-Forwarded-Proto',
    'Forwarded',
    'X-Real-IP',
)

# 집 LAN 으로 인정하는 주소 범위. ipaddress 의 is_private 는 203.0.113.0/24 같은 문서용 주소까지
# 포함하므로, 루프백·사설망 범위만 직접 적습니다.
_LOCAL_IPV4_NETS = tuple(
    ipaddress.ip_network(n) for n in ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
)
_LOCAL_IPV6_NETS = tuple(ipaddress.ip_network(n) for n in ('::1/128', 'fc00::/7'))


def _is_proxied_request() -> bool:
    """프록시 헤더가 하나라도 들어 있으면 프록시 경유 요청으로 봅니다 (값이 비어 있어도 헤더가 있으면 경유)."""
    return any(name in request.headers for name in _PROXY_HEADERS)


def _parse_ip(value):
    """문자열을 ipaddress 주소로. IPv4-mapped IPv6(::ffff:192.168.0.5)는 IPv4 로 풀어 돌려줍니다."""
    text = str(value or '').strip()
    if text.startswith('[') and text.endswith(']'):
        text = text[1:-1]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _is_local_ip(value) -> bool:
    """루프백이거나 집 LAN 사설망(127/8·10/8·172.16/12·192.168/16·::1·fc00::/7) IP 인지.
    링크 로컬·미지정·멀티캐스트·예약 주소는 제외합니다."""
    ip = _parse_ip(value)
    if ip is None:
        return False
    if ip.is_loopback:               # ::1 은 is_reserved 도 True 라 loopback 을 먼저 봅니다
        return True
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    networks = _LOCAL_IPV4_NETS if ip.version == 4 else _LOCAL_IPV6_NETS
    return any(ip in net for net in networks)


def _strip_host_port(value) -> str:
    """Host 헤더 값에서 포트와 IPv6 대괄호를 떼어 소문자로 돌려줍니다."""
    host = str(value or '').strip().strip('"')
    if host.startswith('['):
        end = host.find(']')
        if end == -1:
            return ''
        host = host[1:end]
    elif host.count(':') == 1:       # 호스트:포트
        host = host.split(':', 1)[0]
    return host.strip().rstrip('.').lower()


def _is_local_host(value) -> bool:
    """Host·X-Forwarded-Host 값 하나가 집 LAN 호스트인지: localhost, *.local, 루프백·사설 IP 만 허용."""
    host = _strip_host_port(value)
    if not host:
        return False
    if host == 'localhost':
        return True
    if host.endswith('.local') and len(host) > len('.local'):
        return True
    return _is_local_ip(host)


def _header_values(*names):
    """헤더 이름들에 담긴 값 전부(헤더 여러 개 + 쉼표 구분 값)를 펼쳐 돌려줍니다."""
    values = []
    for name in names:
        for raw in request.headers.getlist(name):
            for part in str(raw).split(','):
                part = part.strip()
                if part:
                    values.append(part)
    return values


def is_local_mode() -> bool:
    """DASHBOARD_LOCAL_MODE=1 일 때, 토큰 없이 허용할 '집 LAN' 요청인지 (is_lan_request 참고)."""
    return os.getenv('DASHBOARD_LOCAL_MODE', '0').strip() == '1' and is_lan_request()


def is_lan_request() -> bool:
    """'집 LAN' 에서 온 요청인지 접속 IP 와 접속 주소(Host)로 이중 검증합니다.

    1. 연결이 라즈베리파이 자신(127.0.0.1·::1)에서 와야 합니다.
    2. 프록시 헤더가 없으면 127.0.0.1:5000 에 직접 붙은 요청이라 True.
    3. 프록시 헤더가 있으면 Apache 같은 로컬 리버스 프록시를 거친 요청입니다.
       - X-Forwarded-For 의 마지막 IP(프록시가 직접 본 실제 클라이언트)가 루프백·사설 IP 여야 하고,
       - Host·X-Forwarded-Host 의 모든 값이 localhost·*.local·루프백/사설 IP 여야 합니다.
       - ngrok·공인 IP·외부 도메인이 하나라도 보이면 False.
    """
    remote_addr = (request.remote_addr or '').strip()
    if remote_addr not in {'127.0.0.1', '::1'}:
        return False

    if not _is_proxied_request():
        return True

    # 3-1. 프록시가 직접 본 클라이언트 주소(X-Forwarded-For 의 마지막 값)가 집 LAN 이어야 합니다.
    #      X-Forwarded-Proto·Forwarded 만 있고 X-Forwarded-For 가 없으면 여기서 False.
    forwarded_for = _header_values('X-Forwarded-For')
    if not forwarded_for or not _is_local_ip(forwarded_for[-1]):
        return False

    # 3-2. X-Real-IP 가 함께 오면 그것도 집 LAN IP 여야 합니다.
    for value in _header_values('X-Real-IP'):
        if not _is_local_ip(value):
            return False

    # 3-3. Host·X-Forwarded-Host(여러 값이면 전부)가 localhost·*.local·사설 IP 여야 합니다.
    #      ngrok 도메인 같은 외부 호스트가 하나라도 있으면 False.
    hosts = _header_values('Host', 'X-Forwarded-Host')
    if not hosts or not all(_is_local_host(value) for value in hosts):
        return False

    return True


def is_authenticated() -> bool:
    """아이디·비밀번호로 로그인한 사용자이거나, 위젯 전용 범위 안의 기기 토큰 요청이면 True.

    집 LAN(로컬 모드)이나 ?token= 접속 링크만으로는 더 이상 열리지 않습니다 — 반드시 로그인해야 합니다.
    """
    if getattr(g, 'device_widget', False):
        return True
    return bool(session_user())


# 🔒 HTTP 보안 헤더(X-Content-Type-Options · X-Frame-Options · CSP · HSTS 등)를 모든 응답에 붙입니다.
#    before_request 가 403·401 로 막은 응답과 오류 응답에도 after_request 가 그대로 적용됩니다.
security_headers.register_security_headers(app)

# 🛡️ 스캔 경로 자동 차단·IP/CIDR 블랙리스트 — 로그인 관문(_require_login)보다 먼저 등록해
#    차단 대상·스캔 경로 요청은 어느 경로든(로그인 화면 포함) 바로 403 으로 막습니다.
#    (is_admin 은 아래에서 정의되므로 호출 시점에 찾도록 람다로 넘깁니다.)
ip_block.register_ip_block(app, lambda: is_authenticated(), lambda: is_admin())


# 🛡️ CSRF 방어 — 상태 변경 요청(POST·PUT·PATCH·DELETE)의 출처(Origin·Referer·Sec-Fetch-Site)를
#    검사하고, 로그인·로그아웃은 세션에 묶인 CSRF 토큰(X-CSRF-Token)까지 확인합니다.
#    기기 토큰(Bearer)으로 인증하는 아이폰 앱 업로드 경로는 검사하지 않습니다.
csrf.register_csrf(app)


# ---- 로그인 관문 ----
# 로그인하지 않은 요청은 아래 예외를 빼고 전부 막습니다 (페이지·사진·API·정적 파일 모두).
LOGIN_REQUIRED_MESSAGE = '로그인이 필요합니다.'
# 로그인 화면과 로그인 API — 로그인 전 화면(login.html)이 읽어야 하는 테마 자산 2개만 예외입니다.
#   /static/theme.css · /static/theme.js (디자인 토큰·다크 모드 토글). 다른 /static/* 파일은 로그인 뒤에만 열립니다.
LOGIN_PUBLIC_PATHS = frozenset({
    '/', '/api/auth/login', '/api/auth/logout', '/api/auth/me',
    '/api/auth/quick-login', '/api/auth/quick-login/forget',
    '/static/theme.css', '/static/theme.js',
    # 🔐 URL 초대장(guest_share): 랜딩(/i, 토큰은 # 뒤라 GET 만으로 소비되지 않음)과 PIN 교환 API
    '/i', '/api/guest/redeem',
})
# 스스로 인증을 검사하는 경로: 아이폰 앱 업로드(Bearer 기기 토큰), Pi 내부 전용 요청
SELF_AUTH_PREFIXES = ('/api/phone/',)
SELF_AUTH_ROUTES = frozenset({('POST', '/api/voice/upload'), ('POST', '/internal/faces/auto-scan')})
# /api/phone/ 중에서도 관리자 세션(브라우저)으로 부르는 경로 — 로그인 관문·CSRF 검사를 그대로 받습니다
SELF_AUTH_EXCEPTIONS = frozenset({('POST', '/api/phone/pairing/create')})
# 아이폰 위젯이 기기 토큰으로 읽을 수 있는 범위 (읽기 전용·민감/숨김 사진 제외는 photos.py 가 비관리자 기준으로 지킴)
WIDGET_PHOTO_LIMIT = 12
_WIDGET_IMAGE_RE = re.compile(r'^/api/photos/\d+/image$')


def _device_token_ok() -> bool:
    """Authorization: Bearer <PHONE_UPLOAD_TOKEN> (16자 이상, 쉼표로 여러 개) 가 맞는지."""
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return False
    given = header[7:].strip().encode()
    tokens = [t.strip() for t in os.getenv('PHONE_UPLOAD_TOKEN', '').split(',') if len(t.strip()) >= 16]
    return any(hmac.compare_digest(given, t.encode()) for t in tokens)


def _is_widget_scope() -> bool:
    """아이폰 위젯이 쓰는 3가지 GET 요청 모양인지 (그 밖의 질의 조건은 받지 않습니다)."""
    if request.method != 'GET':
        return False
    path = request.path or ''
    args = request.args
    if path == '/api/office':
        return set(args) <= {'fresh'}
    if path == '/api/photos':
        if not set(args) <= {'sort', 'per_page'} or args.get('sort', 'weight') != 'weight':
            return False
        per_page = args.get('per_page', type=int)
        return per_page is not None and 1 <= per_page <= WIDGET_PHOTO_LIMIT
    if _WIDGET_IMAGE_RE.match(path):
        return set(args) <= {'size'} and args.get('size', 's') == 's'
    return False


def _login_required_response():
    path = request.path or ''
    if path.startswith('/api/') or path.startswith('/internal/'):
        return jsonify({'error': LOGIN_REQUIRED_MESSAGE, 'code': 'login_required'}), 401
    if request.method == 'GET' and (path == '/homepage' or path.startswith('/homepage/')):
        # 주소로 바로 들어오는 옛 홈페이지는 로그인한 뒤 그 페이지로 돌려보냅니다
        return redirect(url_for('index', next=request.full_path.rstrip('?')))
    return redirect(url_for('index'))


@app.before_request
def _require_login():
    """로그인하지 않았으면 로그인 화면·로그인 API·자체 인증 경로 말고는 아무것도 보여 주지 않습니다.

    🔐 URL 초대장 게스트(myagent_guest 쿠키)는 로그인 세션과 별개입니다: 게스트로 인증되면 게스트 전용 경로
    (화이트리스트: /guest · /api/guest/* · guest.css/js)만 열리고 기존 대시보드 라우트는 전부 404 입니다.
    """
    g.device_widget = False
    g.guest = None
    path = request.path or ''
    if (request.blueprint == 'homepage' or path == '/homepage' or path.startswith('/homepage/')) and not is_lan_request():
        abort(404)      # 옛 홈페이지는 집 LAN 전용 — 밖에서는 로그인했어도 없는 페이지로 보입니다
    # 🔐 URL 초대장 게스트 세션 — 별도 불투명 쿠키(myagent_guest). 로그인 세션과 분리되어 있습니다.
    #    게스트 쿠키가 유효하면 화이트리스트(랜딩·redeem · /guest · /api/guest/* · guest.css/js) 밖은 전부 404 입니다.
    guest_state = guest_share.resolve_guest_cookie()
    if guest_state == 'valid':
        if path in guest_share.GUEST_PUBLIC_PATHS or guest_share.is_guest_path(path):
            return None
        # 게스트 쿠키로는 로그인 화면·대시보드·관리자·다른 기능을 절대 부를 수 없습니다 — 404
        return guest_share.guest_not_found_response()
    if path in LOGIN_PUBLIC_PATHS:
        return None
    if (path.startswith(SELF_AUTH_PREFIXES) or (request.method, path) in SELF_AUTH_ROUTES) \
            and (request.method, path) not in SELF_AUTH_EXCEPTIONS:
        return None
    if guest_share.is_guest_path(path):
        # 게스트가 아닌데 게스트 전용 경로: /guest → /i, 게스트 API → 401 guest_required
        return guest_share.guest_denied_response(path, expired=(guest_state == 'invalid'))
    if session_user():
        return None
    if _is_widget_scope() and _device_token_ok():
        g.device_widget = True
        return None
    return _login_required_response()


def _admin_last_active_at():
    """세션에 기록된 관리자 마지막 활동 시각(epoch 초). 없으면 None."""
    raw = session.get('admin_last_active')
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _clear_expired_admin_session(now=None) -> bool:
    """관리자 로그인이 ADMIN_TIMEOUT_SECONDS 동안 아무것도 하지 않았으면 권한을 풀어 로그아웃합니다.
    만료를 막 처리했으면 True. admin_last_active 가 없는 예전 세션은 지금 시작한 것으로 봅니다.
    role 이 admin 인 계정은 세션을 통째로 비워 다시 로그인하게 합니다."""
    if session.get('admin_authenticated') is not True:
        return False
    now = time.time() if now is None else now
    last = _admin_last_active_at()
    if last is None or now - last <= ADMIN_TIMEOUT_SECONDS:
        return False
    session.pop('admin_authenticated', None)
    session.pop('admin_last_active', None)
    session.pop('sensitive_until', None)
    if session.get('role') == 'admin':
        # 세션을 통째로 비워도 CSRF 토큰은 남깁니다 — 열려 있는 화면이 들고 있는 토큰으로
        # 다시 로그인할 수 있게 합니다 (토큰은 인증 정보가 아닌 무작위 대조값입니다).
        csrf_token = session.get(csrf.CSRF_SESSION_KEY)
        session.clear()
        if csrf_token:
            session[csrf.CSRF_SESSION_KEY] = csrf_token
    return True


def session_user():
    """로그인한 사용자 정보(안전한 필드만). 로그인하지 않았으면 None.

    비밀번호·해시는 세션에도 넣지 않으며 여기서도 돌려주지 않습니다.
    """
    if not session.get('authenticated'):
        return None
    username = session.get('username')
    if not username:
        return None
    admin = is_admin()   # 관리자 무활동 만료를 여기서도 반영합니다 (만료면 세션이 비워짐)
    if not session.get('authenticated'):
        return None
    role = session.get('role') or 'user'
    return {
        'id': session.get('user_id'),
        'username': username,
        'display_name': session.get('display_name') or '',
        'role': role,
        'source': session.get('auth_source') or 'db',
        'is_admin': admin,
    }


def is_admin() -> bool:
    # 세션 단축키(admin_authenticated)가 True 이고 역할이 admin 일 때만 관리자입니다.
    # 일반(user) 계정이 관리자 권한을 받는 일은 없습니다.
    # ADMIN_TIMEOUT_SECONDS 동안 활동이 없으면 권한을 풀어 다시 로그인하게 합니다.
    if session.get('admin_authenticated') is not True:
        return False
    if _clear_expired_admin_session():
        return False
    return session.get('role', 'admin') == 'admin'


def admin_seconds_left() -> int:
    """관리자 무활동 로그아웃까지 남은 시간(초). 관리자가 아니면 0."""
    if not is_admin():
        return 0
    last = _admin_last_active_at()
    if last is None:
        return int(ADMIN_TIMEOUT_SECONDS)
    return max(0, int(ADMIN_TIMEOUT_SECONDS - (time.time() - last)))


def _is_passive_admin_request() -> bool:
    """화면이 저절로 되풀이해 보내는 상태 확인 요청(GET)인지 — 관리자 무활동 시간을 늘리지 않습니다."""
    if request.method != 'GET':
        return False
    path = request.path or ''
    if path in ADMIN_TIMEOUT_PASSIVE_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in ADMIN_TIMEOUT_PASSIVE_PREFIXES)


@app.before_request
def _track_admin_activity():
    """관리자 세션: 만료됐으면 풀고, 사용자가 실제로 한 요청이면 마지막 활동 시각을 갱신합니다.
    /api/admin/status·/api/health·/api/office 같은 폴링은 갱신하지 않습니다 (5분 타임아웃)."""
    if session.get('admin_authenticated') is not True:
        return None
    if _clear_expired_admin_session():
        return None
    if not _is_passive_admin_request():
        session['admin_last_active'] = time.time()
    return None


def _admin_users_enabled() -> bool:
    return bool(users.env_admin_configured()) or users.has_active_admin()


# 열람(GET)은 로그인한 사람 누구나, 열람 외의 변경·쓰기·삭제·실행은 관리자만.
# 비관리자가 관리자 전용 작업을 부르면 어느 화면에서나 같은 403 본문을 돌려줍니다.
ADMIN_REQUIRED_MESSAGE = '관리자 로그인이 필요합니다. 로그인한 뒤 다시 시도해 주세요.'


def _admin_required():
    return jsonify({'error': ADMIN_REQUIRED_MESSAGE, 'code': 'admin_required'}), 403


@app.errorhandler(500)
def handle_internal_server_error(error):
    """처리되지 않은 예외가 났을 때 /api/ 요청은 HTML 500 페이지 대신 JSON 오류를 돌려줍니다.
    (프론트의 readApiJson 이 JSON 을 기대하므로, HTML 이 내려가면 원인을 알 수 없는 오류가 됩니다."""
    original = getattr(error, 'original_exception', None) or error
    try:
        app.logger.error('Unhandled error on %s %s: %s: %s', request.method, request.path,
                         type(original).__name__, original, exc_info=original)
    except Exception:
        pass
    if (request.path or '').startswith('/api/'):
        detail = f"{type(original).__name__}: {str(original)[:300]}" if str(original) else type(original).__name__
        try:
            admin = is_admin()
        except Exception:
            admin = False
        payload = {'error': '서버 내부 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.', 'code': 'internal_error'}
        if admin:
            payload['detail'] = detail
        return jsonify(payload), 500
    if hasattr(error, 'get_response'):
        return error.get_response()
    return 'Internal Server Error', 500


def require_admin():
    """관리자가 아니면 403 응답(admin_required)을, 관리자면 None 을 돌려줍니다."""
    if not is_authenticated() or not is_admin():
        return _admin_required()
    return None


SENSITIVE_VIEW_SECONDS = 24 * 60 * 60


def sensitive_seconds_left() -> int:
    """민감 사진을 볼 수 있는 남은 시간(초). 관리자 로그인(is_admin)만 있으면 됩니다 (2차 비밀번호 없음).
    관리자가 아니면 0, 관리자면 양수를 돌려줘 예전 화면의 상태 확인과도 호환됩니다."""
    if not is_admin():
        return 0
    return SENSITIVE_VIEW_SECONDS


import users  # 사용자 계정 저장소 (credentials/users.db · 비밀번호는 단방향 해시만)
import config_editor  # Settings 탭 🛠️ config.json 편집 (관리자 전용 · 민감 값 마스킹)


def current_allowed_tags():
    """지금 로그인한 사용자의 허용 사진 태그 목록. 관리자·환경변수 관리자·미설정은 [] (제한 없음).
    세션에 담아 두지 않고 매 요청 users.db 에서 새로 읽어, 관리자가 바꾸면 재로그인 없이 다음 요청부터 바로 적용됩니다."""
    phone_user = getattr(g, 'phone_user', None)   # 아이폰 앱에 로그인한 사용자 (photo_albums 가 채움)
    if phone_user:
        return [] if phone_user['role'] == 'admin' else users.get_allowed_tags(phone_user['id'])
    if is_admin():
        return []
    uid = session.get('user_id')
    if uid is None:
        return []
    return users.get_allowed_tags(uid)


from photos import register_photo_routes, monthly_photo_counts  # 사진 탭 API
# 민감 사진 권한은 관리자(is_admin) 하나만 봅니다 — 2차 비밀번호 잠금 해제 함수도 같은 is_admin 을 넘깁니다.
# allowed_tags: 비관리자에게 허용된 사진 태그만 보여 주도록 photos.py 가 모든 조회·파일 경로에서 강제합니다.
register_photo_routes(app, is_authenticated, is_admin, is_admin, allowed_tags=current_allowed_tags)
import photos as _photos  # noqa: E402
import phone_upload
from phone_upload import register_phone_routes  # 아이폰 앱 사진 업로드 API
register_phone_routes(app, start_scan=_photos._start_scan, scan_running=_photos.pix.scan_running,
                      is_authenticated=is_authenticated, is_admin=is_admin)
from pc_inbox import register_pc_inbox_routes  # PC 'myAgent로 전송' 받은 파일함 API
register_pc_inbox_routes(app)
from photo_albums import register_album_routes  # 앨범 · 아이폰 앱 앨범 보기·삭제 동기화 API
register_album_routes(app)
from office import register_office_routes  # Dashboard 탭 사무실(서비스 작업 상태) API
register_office_routes(app, is_authenticated, is_admin)
from history import register_history_routes  # History 탭(가족 연표) API
register_history_routes(app, is_authenticated, is_admin)
from backup import register_backup_routes  # Settings 탭 Drive 백업·복원 API
register_backup_routes(app, is_authenticated, is_admin)
from wol_api import register_wol_routes  # Settings 탭 ⚡ PC 깨우기(Wake-on-LAN) API
register_wol_routes(app, is_authenticated, is_admin)
from iphone_usb import register_iphone_usb_routes  # Settings 탭 📱 iPhone USB 자동 복사 API (관리자 전용)
register_iphone_usb_routes(app, is_authenticated, is_admin)
from storage_overflow import register_storage_overflow_routes  # Settings 탭 💾 저장공간 부족 임시 저장(오버플로) API (관리자 전용)
register_storage_overflow_routes(app, is_authenticated, is_admin)
from faces import register_face_routes  # 사진 관리 탭 👥 인물 라벨링(얼굴) API (관리자 전용)
register_face_routes(app, is_authenticated, is_admin)
from enhance import register_enhance_routes  # 사진 뷰어 ✨ 자동 보정(llm-dashboard /v1/images/enhance) API
register_enhance_routes(app, is_authenticated, is_admin)
from voc import register_voc_routes  # 💬 VOC 등록 → GitHub 이슈 자동 생성 API
register_voc_routes(app, is_authenticated, is_admin, session_user)
from voice import register_voice_routes  # 🎙 아이폰 음성 메모 업로드 API
register_voice_routes(app, is_authenticated, is_admin)
from plugins import register_plugin_routes  # 🧩 플러그인 · 엔진 설치 허브(ffmpeg·rclone 상태 · whisper .venv 설치) API (관리자 전용)
register_plugin_routes(app, is_authenticated, is_admin)
# Settings 탭 Health Check 🌡️ 라즈베리파이 온도·쓰로틀 그래프 API (읽기 전용)
pi_metrics.register_pi_metrics_routes(app, is_authenticated)
from daily_memory import register_daily_memory_routes  # 🎬 매일 오전 8시 N년 전 오늘 추억 영상(ffmpeg, 임시 저장) API
register_daily_memory_routes(app, is_authenticated, is_admin, allowed_tags=current_allowed_tags)
from day_links import register_day_link_routes  # 📝 블로그 사진 ↔ 로컬 사진 pHash 날짜 매칭·날짜별 글 링크 API
register_day_link_routes(app, is_authenticated, is_admin)
from life_logs_api import register_life_log_routes  # 📋 날짜별 로그·몸무게·운동·꼬몽 대화 히스토리 API (관리자 전용)
register_life_log_routes(app, is_authenticated, is_admin)
from mails import register_mail_routes  # 📧 메일 탭 API — Data 디스크의 Mails 폴더 (관리자 전용)
register_mail_routes(app, is_authenticated, is_admin)
from homepage import register_homepage_routes  # 🏠 /homepage — 대학 때 제로보드 홈페이지 복원
register_homepage_routes(app, is_admin, session_user)
from external_access import register_external_access  # 🌐 외부 접속 알림 기록·관리자 설정 API
register_external_access(app, is_authenticated, is_admin)
from guest_share import register_guest_routes  # 🔐 URL 초대장(PIN 필수+다운로드) 게스트 열람 API
register_guest_routes(app)
import access_log  # 🕘 외부 접속 시도 이력 조회·비우기 API (관리자 전용)
access_log.register_access_log(app, is_authenticated, is_admin)
import admin_notifications  # 🔔 관리자 전용 알림 (실제 기록·캐시만 읽음)


def start_external_access_flusher():
    """외부 접속 알림 주기 발송 데몬 스레드를 시작합니다 (start.py·__main__ 이 호출)."""
    try:
        return external_access.start_flusher()
    except Exception as exc:
        print(f"[!] 외부 접속 알림 스레드 시작 실패: {exc}")
        return None


def _client_ip() -> str:
    """접속한 기기의 주소. Apache·ngrok 을 거치면 remote_addr 은 늘 127.0.0.1 이라 X-Forwarded-For 의 마지막 값
    (프록시가 직접 본 주소)을 씁니다. 프록시를 거치지 않은 요청의 헤더는 지어낼 수 있으므로 믿지 않습니다."""
    peer = (request.remote_addr or 'unknown').strip()
    if peer in {'127.0.0.1', '::1'}:
        return request.headers.get('X-Forwarded-For', '').split(',')[-1].strip() or peer
    return peer


def _insecure_transport():
    """비밀번호를 암호화되지 않은 연결로 받지 않습니다. 문제가 없으면 None."""
    loopback = {'127.0.0.1', '::1'}
    proxied_https = request.remote_addr in loopback and request.headers.get('X-Forwarded-Proto', '').lower() == 'https'
    if request.is_secure or proxied_https or _client_ip() in loopback:
        return None
    return jsonify({'error': 'Admin login requires HTTPS or localhost'}), 400


def _too_many_attempts(retry_after):
    response = jsonify({'error': 'Too many failed attempts', 'retry_after': retry_after})
    response.status_code = 429
    response.headers['Retry-After'] = str(retry_after)
    return response


def _password_denied(scope, matches, error_message='Invalid password'):
    """matches() 로 비밀번호를 확인합니다. 맞으면 None, 틀렸거나 여러 번 틀려 잠겼으면 응답. 잠금은 scope 마다 따로 셉니다."""
    key = f"{scope}:{_client_ip()}"
    now = time.time()
    with _admin_login_lock:
        locked_until = _admin_login_locked_until.get(key, 0)
        if locked_until > now:
            return _too_many_attempts(max(1, int(locked_until - now)))
        _admin_login_locked_until.pop(key, None)
    ok = matches()
    with _admin_login_lock:
        if ok:
            _admin_login_failures.pop(key, None)
            return None
        failures = [stamp for stamp in _admin_login_failures.get(key, []) if now - stamp < ADMIN_LOGIN_WINDOW_SECONDS]
        failures.append(now)
        if len(failures) >= ADMIN_LOGIN_MAX_FAILURES:
            _admin_login_locked_until[key] = now + ADMIN_LOGIN_LOCK_SECONDS
            _admin_login_failures.pop(key, None)
            return _too_many_attempts(ADMIN_LOGIN_LOCK_SECONDS)
        _admin_login_failures[key] = failures
    return jsonify({'error': error_message, 'remaining_attempts': ADMIN_LOGIN_MAX_FAILURES - len(failures)}), 401


def _auth_login_limited(key):
    """IP+아이디 기준 로그인 실패가 너무 많으면 429 응답을 돌려줍니다."""
    now = time.time()
    with _auth_login_lock:
        locked_until = _auth_login_locked_until.get(key, 0)
        if locked_until > now:
            return _too_many_attempts(max(1, int(locked_until - now)))
        _auth_login_locked_until.pop(key, None)
    return None


def _auth_login_result(key, ok):
    """성공이면 None, 실패면 401(또는 5회째에 429) 응답. 입력한 비밀번호는 어디에도 기록하지 않습니다."""
    now = time.time()
    with _auth_login_lock:
        if ok:
            _auth_login_failures.pop(key, None)
            _auth_login_locked_until.pop(key, None)
            return None
        failures = [stamp for stamp in _auth_login_failures.get(key, []) if now - stamp < AUTH_LOGIN_WINDOW_SECONDS]
        failures.append(now)
        if len(failures) >= AUTH_LOGIN_MAX_FAILURES:
            _auth_login_locked_until[key] = now + AUTH_LOGIN_LOCK_SECONDS
            _auth_login_failures.pop(key, None)
            return _too_many_attempts(AUTH_LOGIN_LOCK_SECONDS)
        _auth_login_failures[key] = failures
    return jsonify({'error': AUTH_INVALID_MESSAGE,
                    'remaining_attempts': AUTH_LOGIN_MAX_FAILURES - len(failures)}), 401


def reset_auth_login_rate_limit():
    """로그인 시도 제한 메모리 초기화 (테스트·진단용 — 비밀번호는 전혀 저장하지 않음)."""
    with _auth_login_lock:
        _auth_login_failures.clear()
        _auth_login_locked_until.clear()


def clear_auth_login_limits(username):
    """한 계정에 대한 로그인 시도 제한 메모리(IP+아이디)를 지웁니다 (관리자 수동 잠금 해제 시)."""
    uname = str(username or '').strip().lower()
    if not uname:
        return 0
    removed = 0
    with _auth_login_lock:
        for store in (_auth_login_failures, _auth_login_locked_until):
            for key in [k for k in store if k.endswith(':' + uname)]:
                store.pop(key, None)
                removed += 1
    with _admin_login_lock:
        for store in (_admin_login_failures, _admin_login_locked_until):
            for key in [k for k in store if k.startswith('admin:' + uname + ':')]:
                store.pop(key, None)
                removed += 1
    return removed


def _account_locked_response(state):
    """로그인 실패 누적으로 잠긴 계정 — 423 Locked (비밀번호가 맞아도 거절)."""
    remaining = max(1, int(state.get('remaining_seconds') or 1))
    minutes = max(1, int(math.ceil(remaining / 60)))
    message = f'로그인 실패가 누적되어 계정이 일시 잠겼습니다. {minutes}분 후 다시 시도해 주세요.'
    response = jsonify({'error': message, 'code': 'account_locked',
                        'locked_until': state.get('locked_until'), 'retry_after': remaining})
    response.status_code = 423
    response.headers['Retry-After'] = str(remaining)
    return response


def login_lockout_message(username, ip, failed_count, locked_until, lock_seconds):
    """계정 잠금 텔레그램 리포트 문구 — 비밀번호는 절대 포함하지 않습니다."""
    kst = timezone(timedelta(hours=9))
    try:
        unlocked = datetime.fromtimestamp(float(locked_until), tz=kst).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError, OverflowError, OSError):
        unlocked = '-'
    minutes = max(1, int(math.ceil(float(lock_seconds or 0) / 60)))
    return (
        '🔒 로그인 실패 누적 — 계정 일시 잠금\n'
        f'· 계정: {username}\n'
        f'· 요청 IP: {ip}\n'
        f'· 연속 실패: {int(failed_count or 0)}회\n'
        f'· 잠금 해제 예정: {unlocked} KST (약 {minutes}분 후)\n'
        '※ 비밀번호는 기록하지 않습니다.'
    )


def _dispatch_login_lockout_alert(text):
    """텔레그램 발송 (짧은 타임아웃 3초 · 실패해도 계정 잠금은 그대로 유지)."""
    try:
        external_access.send_telegram(text, timeout=3)
    except Exception:
        pass


def notify_login_lockout(result, ip=None):
    """잠금 시작을 텔레그램으로 즉시 알립니다 — 로그인 응답 지연을 막으려고 백그라운드 스레드로 보냅니다."""
    try:
        text = login_lockout_message(result.get('username'), ip or _client_ip(), result.get('failed_count'),
                                     result.get('locked_until'), users.lockout_seconds())
    except Exception:
        return None
    thread = threading.Thread(target=_dispatch_login_lockout_alert, args=(text,),
                              name='login-lockout-alert', daemon=True)
    thread.start()
    return thread


def _invalidate_config_caches():
    """config.json 저장 뒤 관련 캐시를 안전하게 비웁니다 (실패해도 저장 결과에는 영향 없음)."""
    try:
        mod = sys.modules.get('office') or __import__('office')
        fn = getattr(mod, 'invalidate_disk_cache', None)
        if callable(fn):
            fn()
    except Exception:
        pass
    try:
        mod = sys.modules.get('photos') or __import__('photos')
        for name in ('_facets_cache', '_tags_cache', '_tag_weights_cache', '_mount_cache', '_similar_cache'):
            cache = getattr(mod, name, None)
            if isinstance(cache, dict):
                cache.clear()
    except Exception:
        pass


def _apply_login_session(user):
    """로그인에 성공한 사용자로 세션을 채웁니다. 비밀번호·해시는 세션에 넣지 않습니다."""
    token = session.get('token')
    # CSRF 토큰은 로그인 전후로 유지합니다 — 로그인 화면·대시보드가 들고 있던 토큰이
    # 세션을 바꾸는 순간에도 그대로 통해야 합니다 (관리자 로그인 뒤 화면을 새로 그리지 않을 때).
    csrf_token = session.get(csrf.CSRF_SESSION_KEY)
    session.clear()
    if token:
        session['token'] = token
    if csrf_token:
        session[csrf.CSRF_SESSION_KEY] = csrf_token
    # 브라우저를 닫거나 서비스가 재시작돼도(같은 SECRET_KEY) 로그인이 유지되도록 영속 세션으로
    session.permanent = True
    session['authenticated'] = True
    session['user_id'] = user.get('id')
    session['username'] = user['username']
    session['display_name'] = user.get('display_name') or ''
    session['role'] = user.get('role') or 'user'
    session['auth_source'] = user.get('source') or 'db'
    is_admin_role = (user.get('role') == 'admin')
    session['admin_authenticated'] = is_admin_role
    # 관리자로 로그인한 순간부터 무활동 타임아웃(기본 5분)을 셉니다.
    if is_admin_role:
        session['admin_last_active'] = time.time()
    else:
        session.pop('admin_last_active', None)


def _safe_next_url(value) -> str:
    """로그인 뒤 돌아갈 같은 사이트 내부 경로만 허용합니다 (//evil · /\\evil 같은 열린 리다이렉트 차단)."""
    text = str(value or '').strip()
    if not text or len(text) > 500 or not text.startswith('/'):
        return ''
    if text.startswith('//') or '\\' in text or any(ord(ch) < 32 for ch in text):
        return ''
    return text


def _device_cookie_value() -> str:
    """이 브라우저의 myagent_device 쿠키 값 (형식이 맞을 때만, 아니면 빈 문자열)."""
    token = request.cookies.get(users.DEVICE_COOKIE_NAME, '')
    return token.strip() if users.valid_device_token_format(token) else ''


def _set_device_cookie(response, token):
    """myagent_device 쿠키 — HttpOnly · SameSite=Lax · 30일. HTTPS 에서는 Apache 가 Secure 를 붙입니다
    (세션 쿠키와 같은 방식 — 로컬 http 테스트 호환)."""
    response.set_cookie(
        users.DEVICE_COOKIE_NAME, token,
        max_age=users.DEVICE_TOKEN_TTL_SECONDS,
        httponly=True, samesite='Lax', path='/',
    )
    return response


def _remember_device_for_login(response, user):
    """일반 사용자 비밀번호 로그인 성공 시 이 브라우저를 30일 기기 토큰으로 기억합니다.

    · myagent_device 쿠키가 없으면 새로 발급, 있으면 그대로 재사용하며 (token_hash, user_id) 를 upsert.
    · 관리자(.env 관리자 · role == 'admin')는 절대 기기 토큰을 발급·등록하지 않습니다.
    """
    if not user or user.get('role') == 'admin' or user.get('source') == 'env' or user.get('id') is None:
        return response
    token = _device_cookie_value() or users.new_device_token()
    if not users.register_device_login(token, user.get('id'), user_agent=request.headers.get('User-Agent', '')):
        return response
    if token != request.cookies.get(users.DEVICE_COOKIE_NAME):
        _set_device_cookie(response, token)
    return response


def _password_login():
    """요청 본문의 아이디·비밀번호 확인 (웹·아이폰 앱 공용: HTTPS 확인 · 시도 제한 · 계정 잠금 · 잠금 알림).
    (user, None) 또는 (None, 거절 응답)."""
    # CSRF 방어: 브라우저 <form> 이 보낼 수 있는 form-urlencoded·multipart·text/plain 본문은 받지 않습니다.
    if not request.is_json:
        return None, (jsonify({'error': 'JSON 형식의 요청만 허용됩니다.', 'code': 'json_required'}), 415)
    body = request.get_json(silent=True) or {}
    username = str(body.get('username', '')).strip().lower()
    password = str(body.get('password', ''))
    if denied := _insecure_transport():
        return None, denied
    if not username or not password:
        return None, (jsonify({'error': AUTH_INVALID_MESSAGE}), 401)
    key = f"{_client_ip()}:{username}"
    if denied := _auth_login_limited(key):
        return None, denied
    result = users.authenticate_ex(username, password)
    if result.get('status') == 'locked':
        return None, _account_locked_response(result)   # 잠금 중에는 비밀번호가 맞아도 423
    if result.get('locked_now'):
        notify_login_lockout(result)   # 5회째 실패로 잠금 시작 → 텔레그램 즉시 리포트 (비동기)
    if denied := _auth_login_result(key, result.get('status') == 'ok'):
        return None, denied
    return result['user'], None


@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    """첫 페이지 로그인 창 — 아이디·비밀번호 로그인."""
    user, denied = _password_login()
    if denied:
        return denied
    _apply_login_session(user)
    session.pop('sensitive_until', None)
    response = jsonify({'success': True, 'user': session_user()})
    # 일반 사용자만 이 브라우저 기기 토큰에 기억합니다 (관리자는 제외).
    _remember_device_for_login(response, user)
    return response


def _phone_user_json(user):
    return {'username': user['username'], 'display_name': user.get('display_name') or '', 'role': user['role']}


@app.route('/api/phone/login', methods=['POST'])
def api_phone_login():
    """아이폰 앱 로그인 (기기 토큰 + 대시보드 아이디·비밀번호). 앱은 받은 session 을 X-App-Session 헤더로 보냅니다."""
    if not _device_token_ok():
        return phone_upload._deny()
    user, denied = _password_login()
    if denied:
        return denied
    return jsonify({'session': users.create_app_session(user), 'user': _phone_user_json(user)})


@app.route('/api/phone/session', methods=['GET', 'DELETE'])
def api_phone_session():
    """아이폰 앱 로그인 확인(GET) · 로그아웃(DELETE)."""
    if not _device_token_ok():
        return phone_upload._deny()
    token = request.headers.get(users.APP_SESSION_HEADER, '')
    if request.method == 'DELETE':
        users.revoke_app_session(token)
        return jsonify({'ok': True})
    user = users.verify_app_session(token)
    if user is None:
        return jsonify({'error': LOGIN_REQUIRED_MESSAGE, 'code': 'login_required'}), 401
    return jsonify({'user': _phone_user_json(user)})


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    """로그아웃 — 세션만 비웁니다. 1클릭 로그인용 myagent_device 쿠키·토큰은 유지해서
    로그아웃 뒤에도 기억된 계정으로 다시 들어가거나 다른 계정으로 바꿀 수 있게 합니다."""
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/auth/quick-login', methods=['POST'])
def api_auth_quick_login():
    """이 브라우저에 기억된 일반 계정으로 비밀번호 없이 1클릭 로그인 (기기 토큰 30일).

    · CSRF: csrf.py 가 X-CSRF-Token · Sec-Fetch-Site/Origin 을 검사합니다(브라우저 신호가 있는 POST).
    · JSON 외 본문은 415. admin(role == 'admin' · 환경변수 관리자)은 무조건 403 거부.
    """
    if not request.is_json:
        return jsonify({'error': 'JSON 형식의 요청만 허용됩니다.', 'code': 'json_required'}), 415
    body = request.get_json(silent=True) or {}
    username = str(body.get('username') or '').strip().lower()
    user_id = body.get('user_id')
    next_url = _safe_next_url(body.get('next') or request.args.get('next'))
    if not username and user_id in (None, ''):
        return jsonify({'error': '로그인할 계정을 지정해 주세요.', 'code': 'quick_login_invalid'}), 400
    token = _device_cookie_value()
    result = users.verify_device_login(token, username=username or None, user_id=user_id)
    if result.get('status') == 'admin':
        return jsonify({'error': '관리자 계정은 1클릭 로그인을 사용할 수 없습니다.',
                        'code': 'admin_not_allowed'}), 403
    if result.get('status') == 'locked':
        return _account_locked_response(result)
    if result.get('status') != 'ok':
        return jsonify({'error': '기기 로그인이 만료되었거나 사용할 수 없습니다. 비밀번호로 다시 로그인해 주세요.',
                        'code': 'quick_login_denied'}), 401
    user = result['user']
    if user.get('role') == 'admin' or user.get('source') == 'env':
        return jsonify({'error': '관리자 계정은 1클릭 로그인을 사용할 수 없습니다.',
                        'code': 'admin_not_allowed'}), 403
    _apply_login_session(user)
    session.pop('sensitive_until', None)
    users.touch_device_login(token, user['id'])
    return jsonify({'success': True, 'user': session_user(), 'next': next_url or '/'})


@app.route('/api/auth/quick-login/forget', methods=['POST'])
def api_auth_quick_login_forget():
    """이 브라우저에서 기억된 계정 하나만 잊습니다 — 그 (token_hash, user_id) 레코드만 삭제.
    남은 계정이 0개면 myagent_device 쿠키도 지웁니다."""
    if not request.is_json:
        return jsonify({'error': 'JSON 형식의 요청만 허용됩니다.', 'code': 'json_required'}), 415
    body = request.get_json(silent=True) or {}
    username = str(body.get('username') or '').strip().lower()
    user_id = body.get('user_id')
    if not username and user_id in (None, ''):
        return jsonify({'error': '잊을 계정을 지정해 주세요.', 'code': 'quick_login_invalid'}), 400
    token = _device_cookie_value()
    remaining = users.forget_device_account(token, username=username or None, user_id=user_id) if token else 0
    response = jsonify({'ok': True, 'remaining': remaining})
    if remaining == 0:
        response.delete_cookie(users.DEVICE_COOKIE_NAME, path='/')
    return response


@app.route('/api/auth/me')
def api_auth_me():
    user = session_user()
    return jsonify({'authenticated': bool(user), 'user': user})


@app.route('/api/admin/login', methods=['POST'])
def api_admin_login():
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    if not request.is_json:
        return jsonify({'error': 'JSON 형식의 요청만 허용됩니다.', 'code': 'json_required'}), 415
    body = request.get_json(silent=True) or {}
    username = str(body.get('username') or session.get('username') or users.env_admin_username()).strip().lower()
    supplied = str(body.get('password', ''))
    if denied := _insecure_transport():
        return denied
    if not _admin_users_enabled():
        return jsonify({'error': 'Admin password not configured'}), 503
    # 계정이 잠겨 있으면 비밀번호가 맞아도 423 (IP 시도 제한 실패 횟수에 포함하지 않음)
    lock = users.lock_state(username)
    if lock and lock.get('status') == 'locked':
        return _account_locked_response(lock)
    matched = {'user': None, 'locked': None}

    def matches():
        result = users.authenticate_ex(username, supplied)
        if result.get('status') == 'locked':
            matched['locked'] = result
            return False
        if result.get('status') == 'ok' and result['user'].get('role') == 'admin':
            matched['user'] = result['user']
            return True
        if result.get('locked_now'):
            notify_login_lockout(result)
        return False

    denied = _password_denied(f'admin:{username}', matches, ADMIN_INVALID_MESSAGE)
    if matched['locked']:
        return _account_locked_response(matched['locked'])
    if denied:
        return denied
    _apply_login_session(matched['user'])
    session.pop('sensitive_until', None)
    return jsonify({'success': True, 'user': session_user()})


@app.route('/api/admin/status')
def api_admin_status():
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    current = session_user()
    return jsonify({
        'authenticated': is_admin(),
        'configured': _admin_users_enabled(),
        'username': current['username'] if current else None,
        'role': current['role'] if current else None,
        **({'sensitive_unlocked': True,
            'sensitive_configured': True,
            'sensitive_seconds_left': sensitive_seconds_left()} if is_admin() else {}),
        'admin_seconds_left': admin_seconds_left(),
        'admin_timeout_seconds': int(ADMIN_TIMEOUT_SECONDS),
    })


@app.route('/api/admin/notifications')
def api_admin_notifications():
    """🔔 관리자 전용 알림 — 실제 기록·캐시에서 모은 지금 확인이 필요한 알림 목록 (관리자만).
    비로그인은 로그인 관문이 401 login_required, 로그인한 비관리자는 403 admin_required."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    if not is_admin():
        return _admin_required()
    try:
        items = admin_notifications.collect()
    except Exception:
        items = []
    return jsonify({'ok': True, 'notifications': items, 'count': len(items)})


@app.route('/api/admin/users', methods=['GET'])
def api_admin_users_list():
    if denied := require_admin():
        return denied
    rows = users.list_users()
    if users.env_admin_configured():
        rows.append({
            'id': None,
            'username': users.env_admin_username(),
            'display_name': users.ENV_ADMIN_DISPLAY_NAME,
            'role': 'admin',
            'is_active': True,
            'created_at': None,
            'updated_at': None,
            'last_login_at': None,
            'allowed_tags': [],
            'failed_login_count': 0,
            'locked_until': None,
            'locked_until_iso': None,
            'is_locked': False,
            'lock_remaining_seconds': 0,
            'source': 'env',
            'readonly_password': True,
        })
    return jsonify({'users': rows})


@app.route('/api/admin/users', methods=['POST'])
def api_admin_users_create():
    if denied := require_admin():
        return denied
    body = request.get_json(silent=True) or {}
    try:
        created = users.create_user(
            body.get('username'), body.get('password'),
            display_name=body.get('display_name', ''),
            role=body.get('role', 'user'),
            allowed_tags=body.get('allowed_tags') if 'allowed_tags' in body else None,
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'user': created}), 201


@app.route('/api/admin/users/<int:user_id>', methods=['PATCH'])
def api_admin_users_update(user_id):
    if denied := require_admin():
        return denied
    body = request.get_json(silent=True) or {}
    try:
        updated = users.update_user(
            user_id,
            display_name=body.get('display_name') if 'display_name' in body else None,
            role=body.get('role') if 'role' in body else None,
            is_active=body.get('is_active') if 'is_active' in body else None,
            password=body.get('password') if 'password' in body else None,
            allowed_tags=body.get('allowed_tags') if 'allowed_tags' in body else users._UNSET,
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if updated is None:
        return jsonify({'error': '계정을 찾을 수 없습니다.'}), 404
    return jsonify({'user': updated})


@app.route('/api/admin/users/<int:user_id>/photo-tags', methods=['PUT'])
def api_admin_users_photo_tags(user_id):
    """사용자별 허용 사진 태그 설정 (관리자 전용). body: {allowed_tags: ["선우", "가족"]} 또는 "선우, 가족".
    빈 목록·빈 문자열이면 제한 해제(전체 열람). 저장하면 로그인 세션에 캐시하지 않으므로 다음 요청부터 바로 적용됩니다."""
    if denied := require_admin():
        return denied
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or ('allowed_tags' not in body and 'tags' not in body):
        return jsonify({'error': 'allowed_tags 값이 필요합니다.'}), 400
    raw = body.get('allowed_tags') if 'allowed_tags' in body else body.get('tags')
    try:
        updated = users.update_user(user_id, allowed_tags=raw)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if updated is None:
        return jsonify({'error': '계정을 찾을 수 없습니다.'}), 404
    return jsonify({'ok': True, 'user': updated})


@app.route('/api/admin/users/<int:user_id>/unlock', methods=['POST'])
def api_admin_users_unlock(user_id):
    """🔓 계정 잠금 해제 (관리자 전용) — 연속 로그인 실패 횟수와 잠금 시각을 초기화합니다."""
    if denied := require_admin():
        return denied
    unlocked = users.unlock_user(user_id)
    if unlocked is None:
        return jsonify({'error': '계정을 찾을 수 없습니다.'}), 404
    clear_auth_login_limits(unlocked['username'])
    return jsonify({'ok': True, 'user': unlocked})


@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
def api_admin_users_delete(user_id):
    if denied := require_admin():
        return denied
    current = session_user()
    try:
        deleted = users.delete_user(user_id, acting_username=(current or {}).get('username'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not deleted:
        return jsonify({'error': '계정을 찾을 수 없습니다.'}), 404
    return jsonify({'ok': True})


@app.route('/api/admin/config-file', methods=['GET'])
def api_admin_config_file_get():
    """🛠️ config.json 편집 (관리자 전용). 기본은 민감 값(token·secret·password·key)을 가려서, ?reveal=1 이면 원본을 돌려줍니다."""
    if denied := require_admin():
        return denied
    reveal = request.args.get('reveal') == '1'
    try:
        return jsonify(config_editor.config_view(reveal=reveal))
    except config_editor.ConfigEditError as exc:
        return jsonify({'error': str(exc), 'code': exc.code}), exc.status


@app.route('/api/admin/config-file', methods=['PUT'])
def api_admin_config_file_put():
    """🛠️ config.json 저장 (관리자 전용). JSON 검증 후 마스킹 센티널은 기존 원본 값을 보존하고, .bak 백업 뒤 원자적으로 저장합니다."""
    if denied := require_admin():
        return denied
    raw = request.get_json(silent=True)
    if not isinstance(raw, dict):
        return jsonify({'error': '요청 본문이 JSON 객체가 아닙니다.', 'code': 'invalid_json'}), 400
    reveal = bool(raw.get('reveal'))
    try:
        if isinstance(raw.get('text'), str):
            incoming = config_editor.parse_config_text(raw['text'])
        elif 'data' in raw:
            incoming = raw['data']
        else:
            incoming = raw   # 본문 자체가 설정 JSON
        config_editor.save_config(incoming)
    except config_editor.ConfigEditError as exc:
        return jsonify({'error': str(exc), 'code': exc.code}), exc.status
    _invalidate_config_caches()
    return jsonify(config_editor.config_view(reveal=reveal))


@app.route('/api/admin/gemini-usage')
def api_admin_gemini_usage():
    """📊 Gemini API 사용 히스토리 (관리자 전용).
    GET ?days=30&limit=50 → {ok, days, summary, by_feature, by_model, recent}.
    API 키·프롬프트·이미지 데이터는 기록하지 않습니다."""
    denied = require_admin()
    if denied:
        return denied
    try:
        days = int(request.args.get('days', 30))
    except (TypeError, ValueError):
        days = 30
    try:
        limit = int(request.args.get('limit', 50))
    except (TypeError, ValueError):
        limit = 50
    days = max(1, min(days, 365))
    limit = max(1, min(limit, 200))

    conn, _ = _photos._db()
    try:
        data = gemini_usage.gemini_usage_summary(conn, days=days, limit=limit) if conn is not None \
            else gemini_usage.empty_summary(days)
    finally:
        if conn is not None:
            conn.close()
    summary = {key: data[key] for key in (
        'total_calls', 'ok', 'error', 'rate_limit', 'auth_error',
        'prompt_tokens', 'output_tokens', 'total_tokens', 'avg_latency_ms',
    )}
    summary['days'] = days
    return jsonify({
        'ok': True,
        'days': days,
        'summary': summary,
        'by_feature': data['by_feature'],
        'by_model': data['by_model'],
        'recent': data['recent'],
    })


@app.route('/api/admin/logout', methods=['POST'])
def api_admin_logout():
    session.pop('admin_authenticated', None)
    session.pop('admin_last_active', None)
    session.pop('sensitive_until', None)
    return jsonify({'success': True})


@app.route('/api/admin/sensitive/unlock', methods=['POST'])
def api_sensitive_unlock():
    """예전 민감 사진 2차 비밀번호 잠금 해제 자리. 이제 2차 비밀번호 없이 관리자 로그인만으로 볼 수 있어
    관리자에게는 성공만 돌려줍니다 (예전 화면과의 호환용)."""
    denied = require_admin()
    if denied:
        return denied
    return jsonify({'success': True, 'seconds_left': sensitive_seconds_left()})


def _service_restart_command(service: str) -> list[str] | None:
    if os.name == 'nt':
        task_names = {
            'telegram': 'myAgent_TelegramBot',
            'dashboard': 'myAgent_WebDashboard',
            'crawler': 'myAgent_Crawler',
        }
        task = task_names.get(service)
        return ['schtasks', '/Run', '/TN', task] if task else None
    units = {
        'telegram': ('restart', 'myagent-telegram.service'),
        'dashboard': ('restart', 'myagent-dashboard.service'),
        'crawler': ('start', 'myagent-crawler.service'),
    }
    action_unit = units.get(service)
    return ['systemctl', '--user', *action_unit] if action_unit else None


@app.route('/api/admin/restart-service', methods=['POST'])
def api_admin_restart_service():
    denied = require_admin()
    if denied:
        return denied
    service = str((request.get_json(silent=True) or {}).get('service', '')).strip().lower()
    command = _service_restart_command(service)
    if not command:
        return jsonify({'error': 'Unsupported service'}), 400

    def restart_later():
        try:
            subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        except Exception:
            app.logger.exception('Service restart failed: %s', service)

    timer = threading.Timer(1.0, restart_later)
    timer.daemon = True
    timer.start()
    return jsonify({'success': True, 'service': service, 'message': 'Restart scheduled'})


DASHBOARD_SERVICE_UNIT = 'myagent-dashboard.service'
RESTART_DELAY_SECONDS = 0.4


def _run_dashboard_restart() -> None:
    """대시보드 서비스(myagent-dashboard.service)를 재시작합니다.
    systemctl 이 없거나 0 이 아닌 코드로 끝나도 예외를 밖으로 던지지 않고 로그만 남깁니다."""
    try:
        proc = subprocess.Popen(
            ['systemctl', '--user', 'restart', DASHBOARD_SERVICE_UNIT],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    except FileNotFoundError:
        app.logger.error('Dashboard restart failed: systemctl not found')
        return
    except Exception:
        app.logger.exception('Dashboard restart failed')
        return
    try:
        _, err = proc.communicate(timeout=30)
        if proc.returncode != 0:
            app.logger.error('Dashboard restart failed (%s): %s', proc.returncode, (err or '').strip())
    except Exception:
        # 재시작으로 이 프로세스가 먼저 종료될 수 있습니다 — 그 자체는 실패가 아닙니다.
        app.logger.exception('Dashboard restart command did not finish cleanly')


def _schedule_restart(delay: float = RESTART_DELAY_SECONDS) -> None:
    """응답을 보낸 뒤 잠시 기다렸다가 대시보드 서비스를 재시작합니다 (daemon 스레드). 테스트에서 mock 합니다."""
    timer = threading.Timer(delay, _run_dashboard_restart)
    timer.daemon = True
    timer.start()


@app.route('/api/admin/restart', methods=['POST'])
def api_admin_restart():
    """대시보드 서버 재시작 (관리자 전용). 응답을 바로 보낸 뒤 백그라운드에서 서비스를 재시작합니다."""
    denied = require_admin()
    if denied:
        return denied
    try:
        _schedule_restart()
    except Exception:
        app.logger.exception('Failed to schedule dashboard restart')
        return jsonify({'ok': False, 'error': '서버 재시작을 예약하지 못했습니다.'}), 500
    return jsonify({'ok': True, 'message': '서버를 재시작하고 있습니다.'})


def _tail_text_file(path: Path, lines: int = 120) -> str:
    if not path.exists() or not path.is_file():
        return ''
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        all_lines = f.read().splitlines()
    return '\n'.join(all_lines[-lines:])


def _collect_service_logs(service: str, lines: int = 120) -> dict:
    """서비스별 최근 동작/오류 로그를 수집합니다."""
    normalized = (service or '').strip().lower()
    log_dir = project_root / 'logs'
    sources: list[dict] = []

    def add_journal_unit(unit_name: str, title: str):
        if os.name == 'nt':
            return
        try:
            proc = subprocess.run(
                ['journalctl', '--user', '-u', unit_name, '-n', str(lines), '--no-pager', '--output=short-iso'],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            content = (proc.stdout or '').strip()
            if content:
                sources.append({'source': title, 'content': content})
        except Exception as exc:
            sources.append({'source': title, 'content': f'[journalctl 조회 실패] {exc}'})

    def add_log_file(file_path: Path, title: str):
        content = _tail_text_file(file_path, lines=lines)
        if content:
            sources.append({'source': f'{title} ({file_path.relative_to(project_root)})', 'content': content})

    if normalized == 'google_drive':
        add_log_file(log_dir / 'drive_backup.log', 'Google Drive Backup Log')
        add_log_file(log_dir / 'gdrive.log', 'Google Drive Tool Log')
        add_journal_unit('myagent-dashboard.service', 'Dashboard Service (journalctl)')
        add_journal_unit('myagent-telegram.service', 'Telegram Service (journalctl)')
    elif normalized == 'dashboard':
        add_journal_unit('myagent-dashboard.service', 'Dashboard Service (journalctl)')
        for p in sorted(log_dir.glob('*dashboard*.log')):
            add_log_file(p, p.name)
    elif normalized == 'telegram':
        add_journal_unit('myagent-telegram.service', 'Telegram Service (journalctl)')
        for p in sorted(log_dir.glob('*telegram*.log')) + sorted(log_dir.glob('*bot*.log')):
            add_log_file(p, p.name)
    elif normalized == 'crawler':
        add_journal_unit('myagent-crawler.service', 'Crawler Service (journalctl)')
        for p in sorted(log_dir.glob('*crawl*.log')):
            add_log_file(p, p.name)
    elif normalized == 'ngrok':
        for p in sorted(log_dir.glob('*ngrok*.log')):
            add_log_file(p, p.name)
        add_journal_unit('myagent-dashboard.service', 'Dashboard Service (journalctl)')
    elif normalized == 'archive_db':
        for p in sorted(log_dir.glob('*db*.log')) + sorted(log_dir.glob('*archive*.log')):
            add_log_file(p, p.name)
        add_journal_unit('myagent-dashboard.service', 'Dashboard Service (journalctl)')
    else:
        return {'error': 'Unsupported service log target', 'status_code': 400}

    if not sources:
        return {
            'service': normalized,
            'lines': lines,
            'logs': f'[{normalized}] 표시할 로그가 없습니다. (logs 디렉터리 또는 systemd 저널 확인 필요)',
            'sources': [],
        }

    merged = []
    for item in sources:
        merged.append(f"=== {item['source']} ===\n{item['content']}")

    return {
        'service': normalized,
        'lines': lines,
        'logs': '\n\n'.join(merged),
        'sources': [item['source'] for item in sources],
    }


@app.route('/api/admin/service-logs')
def api_admin_service_logs():
    if not is_authenticated() or not is_admin():
        return jsonify({'error': 'Admin authentication required'}), 403
    service = str(request.args.get('service', '')).strip().lower()
    try:
        lines = int(request.args.get('lines', 120))
    except ValueError:
        lines = 120
    lines = max(20, min(lines, 500))

    result = _collect_service_logs(service, lines=lines)
    if 'error' in result:
        code = result.pop('status_code', 400)
        return jsonify(result), code

    result['fetched_at'] = datetime.now().isoformat(timespec='seconds')
    return jsonify(result)


def validate_token_detail(token):
    """토큰 유효성 검증 (파일 기반, 제한 횟수 사용). (성공 여부, 사유)를 돌려줍니다.

    사유: 'ok' · 'expired'(만료) · 'used'(사용 횟수 초과) · 'invalid'(없거나 읽을 수 없음)
    """
    try:
        if not _TOKENS_FILE.exists():
            return False, 'invalid'

        with open(_TOKENS_FILE, 'r') as f:
            all_tokens = json.load(f)

        if token not in all_tokens:
            return False, 'invalid'

        token_info = all_tokens[token]

        expires_at = datetime.fromisoformat(token_info['expires_at'])
        if datetime.now() > expires_at:
            del all_tokens[token]
            with open(_TOKENS_FILE, 'w') as f:
                json.dump(all_tokens, f)
            return False, 'expired'

        used_count = int(token_info.get('used_count', 0))
        max_uses = int(token_info.get('max_uses', 1))

        if 'used_count' not in token_info and 'used' in token_info:
            used_count = 1 if bool(token_info.get('used')) else 0
            max_uses = 1

        if used_count >= max_uses:
            return False, 'used'

        token_info['used_count'] = used_count + 1
        token_info['max_uses'] = max_uses
        token_info['used'] = token_info['used_count'] >= token_info['max_uses']
        all_tokens[token] = token_info
        with open(_TOKENS_FILE, 'w') as f:
            json.dump(all_tokens, f)

        return True, 'ok'
    except Exception as e:
        print(f"[!] 토큰 검증 실패: {e}")
        return False, 'invalid'


# 브라우저로 대시보드에 들어올 때 토큰 문제로 403이 나면 보여 줄 안내 카드 (사유별 문구·색)
AUTH_ERROR_PAGES = {
    'missing': {
        'icon': '🔒',
        'title': '아카이브 대시보드',
        'lead': '외부 접속은 보안 토큰이 필요해요.',
        'accent': '#2563eb',
        'accent_soft': '#eff6ff',
        'accent_ring': 'rgba(37, 99, 235, 0.16)',
    },
    'expired': {
        'icon': '⏳',
        'title': '접속 링크가 만료됐어요',
        'lead': '보안을 위해 접속 링크는 정해진 시간이 지나면 자동으로 만료돼요.',
        'accent': '#d97706',
        'accent_soft': '#fef3e2',
        'accent_ring': 'rgba(217, 119, 6, 0.16)',
    },
    'used': {
        'icon': '🚫',
        'title': '접속 링크를 다 사용했어요',
        'lead': '이 접속 링크는 정해진 사용 횟수를 모두 사용했어요.',
        'accent': '#e11d48',
        'accent_soft': '#ffe9ee',
        'accent_ring': 'rgba(225, 29, 72, 0.15)',
    },
    'invalid': {
        'icon': '🔐',
        'title': '유효하지 않은 접속 링크예요',
        'lead': '링크가 잘렸거나 더 이상 존재하지 않는 접속 토큰이에요.',
        'accent': '#64748b',
        'accent_soft': '#eef2f7',
        'accent_ring': 'rgba(100, 116, 139, 0.16)',
    },
}


def render_auth_error(reason):
    """HTML로 접속한 브라우저에 토큰 오류 안내 카드 페이지(403)를 돌려줍니다."""
    key = reason if reason in AUTH_ERROR_PAGES else 'invalid'
    page = dict(AUTH_ERROR_PAGES[key], reason=key)
    return render_template('auth_error.html', **page), 403


def get_db_connection():
    """아카이브 DB 연결"""
    db_path = project_root / 'archive' / 'archive_index.db'
    if not db_path.exists():
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # 본문 검색 테이블 (크롤러가 채움). 아직 없으면 빈 테이블을 만들어 검색 쿼리가 깨지지 않게 합니다.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS post_bodies (url TEXT PRIMARY KEY, body TEXT NOT NULL DEFAULT '', updated_at TEXT)"
    )
    return conn


# 앞 10자리(글이 쓰인 현지 날짜)만 씁니다. 시간대까지 넘기면 SQLite 가 UTC 로 바꿔 오전 9시 전 글이 하루 앞으로 갑니다.
DATE_EXPR = "date(substr(COALESCE(NULLIF(published_date, ''), NULLIF(published_date, 'None'), created_at), 1, 10))"


def _build_posts_select_sql(conn):
    """posts 테이블에서 사용 가능한 컬럼으로 SELECT 구문 생성"""
    rows = conn.execute("PRAGMA table_info(posts)").fetchall()
    columns = {row['name'] for row in rows}

    base_columns = [
        'id',
        'title',
        'url',
        'platform',
        'media_name',
        'published_date',
        'created_at',
        'keywords',
        'tags',
    ]

    select_parts = [f'"{col}"' for col in base_columns if col in columns]

    image_candidates = [
        'representative_image',
        'thumbnail_url',
        'thumbnail',
        'image_url',
        'image',
        'og_image',
        'images',
    ]
    image_col = next((col for col in image_candidates if col in columns), None)
    if image_col:
        select_parts.append(f'"{image_col}" AS representative_image')
    else:
        select_parts.append("'' AS representative_image")

    if 'summary' in columns:
        select_parts.append('"summary"')
    else:
        select_parts.append("'' AS summary")

    return ', '.join(select_parts)


def _build_search_platform_where(search, platform):
    where_clauses = []
    params = []

    # 공백으로 나눈 단어가 모두 (제목/키워드/태그/본문 중 어딘가에) 들어 있는 글
    for term in (search or '').split():
        like = f'%{term}%'
        where_clauses.append(
            '(title LIKE ? OR keywords LIKE ? OR tags LIKE ? '
            'OR url IN (SELECT url FROM post_bodies WHERE body LIKE ?))'
        )
        params.extend([like, like, like, like])

    if platform:
        where_clauses.append('platform = ?')
        params.append(platform)

    return where_clauses, params


def _post_hidden_filter_clause(search, show_hidden=False):
    """글 목록·달력의 숨김 필터 조건 (검색어가 없을 때만 숨긴 글을 거릅니다).

    - 검색어가 있으면 숨긴 글도 결과에 포함합니다 (숨김 때문에 찾는 글이 안 보이지 않게).
    - 검색어가 없으면 관리자가 show_hidden=1 로 요청했을 때만 포함하고, 그 외에는 제외합니다.
    - None 이면 조건을 붙이지 않습니다 (숨김 포함).
    """
    if search or (show_hidden and is_admin()):
        return None
    return "(is_hidden IS NULL OR is_hidden = 0)"


def _build_calendar_day_map(rows):
    """날짜별 count / titles(최대 3개)로 재구성"""
    days = {}
    for row in rows:
        day = row['day']
        if not day:
            continue

        if day not in days:
            days[day] = {'count': 0, 'titles': []}

        days[day]['count'] += 1

        if len(days[day]['titles']) < 3:
            days[day]['titles'].append({
                'title': row['title'] or '(제목 없음)',
                'url': row['url'] or '',
            })

    return days


def _fix_naver_image_url(url: str) -> str:
    """Naver 이미지 URL을 브라우저에서 로드 가능한 고해상도 URL로 변환."""
    import re
    url = url.replace('type=w80_blur', 'type=w800').replace('type=w2_blur', 'type=w800')
    if 'blogthumb.pstatic.net' in url and 'mblogthumb-phinf' not in url:
        # blogthumb 원본 호스트는 외부 Referer(대시보드)를 403으로 막으므로 mblogthumb-phinf로 바꿉니다.
        # mblogthumb-phinf는 s3 같은 정사각 썸네일 타입을 404로 돌려주므로 type도 w800으로 맞춥니다.
        url = url.replace('blogthumb.pstatic.net', 'mblogthumb-phinf.pstatic.net')
        url = re.sub(r'type=[A-Za-z0-9_]+', 'type=w800', url)
    if 'type=w2' in url:
        url = url.replace('type=w2', 'type=w800')
    return url


def _first_image_url(value: str) -> str:
    """images 컬럼이 JSON 배열([{"url": "..."}])이면 첫 번째 URL을 그대로 반환, 아니면 그대로 반환."""
    if not value:
        return ''
    if value.startswith('['):
        try:
            items = json.loads(value)
            if items and isinstance(items, list):
                first = items[0]
                if isinstance(first, dict):
                    return str(first.get('url') or '')
                return str(first)
        except Exception:
            pass
    return value


def _extract_first_image(value: str) -> str:
    """images 컬럼이 JSON 배열([{"url": "..."}])이면 첫 번째 URL을 브라우저용으로 보정해 반환"""
    return _fix_naver_image_url(_first_image_url(value))


# ---- 글 본문 사진 로컬 보관본(archive/assets) ----
# content-crawler/image_store.py 가 글의 본문 사진을 archive/assets/<platform>/<media>/<post-key>/NNN.ext
# 와 manifest.json(원래 이미지 주소 identity → 파일 이름)으로 보관합니다. 티스토리 CDN 서명 URL 은
# 월 단위로 만료되므로, 로컬 보관본이 있으면 만료와 상관없이 이 영구 주소를 먼저 씁니다.
POST_ASSET_EXTS = frozenset({'.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.bmp'})
POST_ASSET_MIMETYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif',
    '.webp': 'image/webp', '.heic': 'image/heic', '.bmp': 'image/bmp',
}
_POST_ASSET_NAME_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z._-]{0,80}$')


def _is_safe_post_asset_name(name: str) -> bool:
    """글 로컬 사진 파일 이름으로 안전한지 — 한 조각짜리 이름 + 사진 확장자만 (경로 이탈 차단)."""
    if not isinstance(name, str) or not _POST_ASSET_NAME_RE.match(name) or '..' in name:
        return False
    return Path(name).suffix.lower() in POST_ASSET_EXTS


def _post_asset_dir(row):
    """글의 로컬 본문 사진 폴더(archive/assets/<platform>/<media>/<post-key>). 없으면 None.
    경로는 content-crawler/image_store.py 의 post_dir 와 같은 규약이고, assets 밖으로 나가면 None."""
    platform = (row.get('platform') or '').strip()
    media = (row.get('media_name') or '').strip()
    url = (row.get('url') or '').strip()
    if not (platform and media and url):
        return None
    try:
        from image_store import _safe, post_key
        assets_root = (project_root / 'archive' / 'assets').resolve()
        folder = (assets_root / _safe(platform) / _safe(media) / post_key(url)).resolve()
        folder.relative_to(assets_root)
    except Exception:
        return None
    return folder if folder.is_dir() else None


def _first_numbered_post_asset(folder: Path) -> str:
    """manifest 대응이 없을 때 대표로 쓸 폴더의 첫 번째 사진 파일(001.jpg → 002.png 순)."""
    best = None
    try:
        entries = list(folder.iterdir())
    except OSError:
        return ''
    for entry in entries:
        if not entry.is_file() or not _is_safe_post_asset_name(entry.name):
            continue
        m = re.match(r'^(\d+)', entry.name)
        key = (0, int(m.group(1)), entry.name) if m else (1, 0, entry.name)
        if best is None or key < best[0]:
            best = (key, entry.name)
    return best[1] if best else ''


def _local_post_asset_filename(row, image_urls=None) -> str:
    """글 대표 이미지로 쓸 로컬 보관 사진 파일 이름. 로컬 보관본이 없으면 ''.
    manifest.json 에서 대표 이미지 URL 들의 identity(host+path)를 먼저 찾고,
    대응이 없으면(옛 보관본·빈 manifest) 폴더의 첫 번째 사진 파일을 씁니다."""
    folder = _post_asset_dir(row)
    if folder is None:
        return ''
    manifest = {}
    try:
        loaded = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
        if isinstance(loaded, dict):
            manifest = loaded
    except Exception:
        manifest = {}
    if manifest:
        try:
            from image_store import image_identity
        except Exception:
            image_identity = None
        if image_identity is not None:
            for url in image_urls or []:
                if not url:
                    continue
                name = manifest.get(image_identity(url))
                if isinstance(name, str) and _is_safe_post_asset_name(name) and (folder / name).is_file():
                    return name
    return _first_numbered_post_asset(folder)


def _normalize_relative_date(value: str) -> str:
    """'N시간 전', 'N분 전', 'N일 전' 형태의 상대 시간을 ISO datetime으로 변환"""
    if not value:
        return value
    from datetime import timezone
    import re
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    m = re.match(r'(\d+)\s*시간\s*전', value)
    if m:
        return (now - timedelta(hours=int(m.group(1)))).isoformat()
    m = re.match(r'(\d+)\s*분\s*전', value)
    if m:
        return (now - timedelta(minutes=int(m.group(1)))).isoformat()
    m = re.match(r'(\d+)\s*일\s*전', value)
    if m:
        return (now - timedelta(days=int(m.group(1)))).isoformat()
    return value


def _get_youtube_thumbnail(url: str) -> str:
    """YouTube URL에서 video ID를 추출해 썸네일 URL 반환"""
    import re
    if not url or 'youtube' not in url.lower():
        return ''
    m = re.search(r'[?&]v=([a-zA-Z0-9_-]{11})', url)
    if m:
        return f"https://img.youtube.com/vi/{m.group(1)}/hqdefault.jpg"
    m = re.search(r'/shorts/([a-zA-Z0-9_-]{11})', url)
    if m:
        return f"https://img.youtube.com/vi/{m.group(1)}/hqdefault.jpg"
    m = re.search(r'youtu\.be/([a-zA-Z0-9_-]{11})', url)
    if m:
        return f"https://img.youtube.com/vi/{m.group(1)}/hqdefault.jpg"
    return ''


def _to_post_preview(row):
    pub = row.get('published_date') or ''
    created = row.get('created_at') or ''
    raw_img = _first_image_url(row.get('representative_image') or '')
    img = _fix_naver_image_url(raw_img)
    if not img and row.get('platform') == 'YouTube':
        img = _get_youtube_thumbnail(row.get('url') or '')
    # 1순위: 로컬 보관본(archive/assets)이 있으면 만료 없는 영구 로컬 자산 주소
    local_name = _local_post_asset_filename(row, [raw_img, img])
    if local_name:
        img = f"/api/posts/{row.get('id')}/asset/{local_name}"
    return {
        'id': row.get('id'),
        'title': row.get('title') or '(제목 없음)',
        'url': row.get('url') or '',
        'platform': row.get('platform') or '',
        'media_name': row.get('media_name') or '',
        'published_date': _normalize_relative_date(pub),
        'created_at': _normalize_relative_date(created),
        'representative_image': img,
    }


def _refresh_tistory_thumbnail(preview):
    """Expired Tistory CDN thumbnails are refreshed from the public post page."""
    if preview.get('platform') != 'Tistory':
        return preview

    image_url = preview.get('representative_image') or ''
    if image_url and 'blog.kakaocdn.net/' not in image_url:
        return preview

    import re
    from urllib.parse import urlsplit

    expires_match = re.search(r'[?&]expires=(\d+)', image_url)
    if image_url and not expires_match:
        return preview
    if expires_match and int(expires_match.group(1)) > int(datetime.now().timestamp()):
        return preview

    post_url = preview.get('url') or ''
    parsed_url = urlsplit(post_url)
    hostname = (parsed_url.hostname or '').lower()
    if parsed_url.scheme != 'https' or not (hostname == 'tistory.com' or hostname.endswith('.tistory.com')):
        return preview

    now = datetime.now().timestamp()
    cached = _thumbnail_refresh_cache.get(post_url)
    if cached and cached[0] > now:
        preview['representative_image'] = cached[1]
        return preview

    try:
        import requests
        from bs4 import BeautifulSoup

        response = requests.get(
            post_url,
            headers={'User-Agent': 'Mozilla/5.0 (compatible; ArchiveDashboard/1.0)'},
            timeout=4,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'html.parser')
        meta = (
            soup.find('meta', attrs={'property': 'og:image'})
            or soup.find('meta', attrs={'name': 'twitter:image'})
        )
        fresh_url = (meta.get('content') or '').strip() if meta else ''
        if fresh_url.startswith('//'):
            fresh_url = 'https:' + fresh_url
        if fresh_url.startswith('https://'):
            preview['representative_image'] = fresh_url
            if len(_thumbnail_refresh_cache) >= 256:
                _thumbnail_refresh_cache.clear()
            _thumbnail_refresh_cache[post_url] = (now + 900, fresh_url)
    except Exception:
        pass
    return preview


@app.route('/')
def index():
    """첫 페이지 — 로그인하지 않았으면 아이디·비밀번호 로그인 창(login.html)을 보여 줍니다."""
    # 예전 텔레그램 접속 링크(?token=)는 잘못된 링크만 안내하고, 맞는 링크라도 로그인을 대신하지 않습니다.
    token = request.args.get('token')
    if token and not session_user():
        ok, reason = validate_token_detail(token)
        if not ok:
            return render_auth_error(reason)

    if not session_user():
        # 로그인 폼 CSRF 토큰 — 세션에 묶어 페이지의 <meta name="csrf-token"> 로 넘깁니다.
        # 이 브라우저의 기기 토큰(myagent_device)으로 1클릭 로그인할 수 있는 일반 계정 목록
        # (username · display_name 만 — 관리자·해시·민감 정보는 절대 내려가지 않습니다).
        remembered = users.list_device_accounts(request.cookies.get(users.DEVICE_COOKIE_NAME))
        return render_template(
            'login.html',
            csrf_token=csrf.get_csrf_token(),
            remembered_accounts=remembered,
            next_url=_safe_next_url(request.args.get('next')),
        )

    return redirect(url_for('dashboard'))


@app.route('/dashboard')
def dashboard():
    """메인 대시보드 (로그인한 사용자만)"""
    if not is_authenticated() or not session_user():
        return redirect(url_for('index'))

    return render_template(
        'dashboard.html',
        server_git=BOOT_GIT_INFO,
        current_user=session_user(),
        is_admin_user=is_admin(),
        csrf_token=csrf.get_csrf_token(),
    )


@app.route('/api/stats')
def api_stats():
    """통계 데이터 API"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        total = conn.execute('SELECT COUNT(*) as count FROM posts').fetchone()['count']

        platform_stats = conn.execute('''
            SELECT platform, COUNT(*) as count
            FROM posts
            GROUP BY platform
            ORDER BY count DESC
        ''').fetchall()

        recent = conn.execute('''
            SELECT COUNT(*) as count
            FROM posts
            WHERE created_at >= datetime('now', '-30 days')
        ''').fetchone()['count']

        # 월별 포스트 수 (발행일 문자열 앞 7자리 = 작성 시점 현지 기준 YYYY-MM)
        monthly_posts = {
            row['ym']: row['count'] for row in conn.execute(f'''
                SELECT substr(COALESCE(NULLIF(published_date, ''), NULLIF(published_date, 'None'), created_at), 1, 7) AS ym,
                       COUNT(*) AS count
                FROM posts
                WHERE (is_hidden IS NULL OR is_hidden = 0)
                  AND {DATE_EXPR} IS NOT NULL
                GROUP BY ym
            ''')
        }

        return jsonify({
            'total_posts': total,
            'recent_posts': recent,
            'platform_stats': [dict(row) for row in platform_stats],
            'monthly': {'posts': monthly_posts, 'photos': monthly_photo_counts()},
        })
    finally:
        conn.close()


@app.route('/api/health')
def api_health():
    """서비스 상태. 5분 안의 결과는 다시 쓰고, ?refresh=1 (바로 다시 검사)은 관리자만 할 수 있습니다.
    관리자가 아니면 정상·주의인 서비스의 상세 내용(계정·폴더 이름 등)은 빼고 줍니다."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    admin = is_admin()
    refresh = request.args.get('refresh') == '1'
    if refresh and not admin:
        return jsonify({'error': 'Admin authentication required'}), 403
    with _health_lock:
        if refresh or _health_cache['data'] is None or time.time() - _health_cache['at'] > HEALTH_CACHE_SECONDS:
            _health_cache['data'] = _check_services()
            _health_cache['at'] = time.time()
        data = _health_cache['data']
    # 5분 캐시와 상관없이 서버 버전은 항상 최신으로 붙입니다 (배포 확인용)
    # 🌡️ 라즈베리파이 온도·쓰로틀 현재 스냅샷도 캐시 없이 최신 샘플로 붙입니다.
    data = {**data, 'git': BOOT_GIT_INFO, 'git_head': _current_git_info(),
            'pi_metrics': pi_metrics.snapshot()}
    # LLM 서버 카드는 마지막 성공·끊김 시각을 늘 최신 상태로 보여 주도록 지금 다시 만듭니다 (프로브는 45초 캐시)
    if any(s.get('name') == llm_health.SERVICE_NAME for s in data.get('services', [])):
        try:
            llm_service = llm_health.service_status()
        except Exception as exc:
            llm_service = {'name': llm_health.SERVICE_NAME, 'status': 'unhealthy', 'short': '응답 없음',
                           'detail': f'{type(exc).__name__}: {exc}'}
        data = {**data, 'services': [llm_service if s.get('name') == llm_health.SERVICE_NAME else s
                                     for s in data['services']]}
    if not admin:
        data = {**data, 'services': [
            {'name': s['name'], 'status': s['status'], 'detail': '' if s['status'] in ('healthy', 'warning') else s['detail'],
             **({'link_tab': s['link_tab']} if s.get('link_tab') else {}),
             **({'short': s['short']} if s.get('short') else {}),
             **({'llm_health': s['llm_health']} if s.get('llm_health') else {})}
            for s in data['services']]}
    return jsonify(data)


def short_health_label(service: dict):
    """Health Check 카드의 짧은 상태 표기. 지금은 Gemini API · 사진 날짜만 짧게 보여 줍니다.
    카드 배지에는 이 짧은 표기를, 전체 설명은 detail·title 로 남깁니다."""
    name = (service.get('name') or '').strip()
    status = service.get('status') or ''
    detail = service.get('detail') or ''
    if name in ('Gemini API', '제미나이 API'):
        if status == 'not_configured':
            if 'GEMINI_API_KEY' in detail or '키' in detail:
                return '키 없음'
            return '확인 전'
        if status == 'healthy':
            return '정상'
        low = detail.lower()
        if '한도' in detail or 'quota' in low or '429' in detail:
            return '한도 도달'
        if '인증' in detail or 'API_KEY' in detail or '401' in detail or '403' in detail:
            return '키 오류'
        return '오류'
    if name == '사진 날짜':
        if status == 'healthy':
            return '정상'
        if status == 'warning':
            return '주의'
        if status == 'not_configured':
            return '설정 안 됨'
        return '오류'
    return None


def _check_photo_dates() -> dict:
    """촬영일 없는 사진이 복사한 날짜로 잘못 들어갔는지 (photo_index.bulk_date_warnings).
    이 카드에는 직접 처리 버튼을 두지 않고, 사진 관리(🛠 사진 관리 · 📅 파일명 날짜 채우기)로 가는 링크만 보여 줍니다 (link_tab)."""
    service = {'name': '사진 날짜', 'link_tab': 'photo-manage'}
    try:
        db_path = photo_index.load_config()['db_path']
        if not db_path.exists():
            return {**service, 'status': 'not_configured', 'detail': '사진 DB 없음'}
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=60.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 60000")
        try:
            found = photo_index.bulk_date_warnings(conn)
        finally:
            conn.close()
    except Exception as exc:
        return {**service, 'status': 'unhealthy', 'detail': f'{type(exc).__name__}: {exc}'}
    if not found:
        return {**service, 'status': 'healthy', 'detail': f'최근 {photo_index.BULK_RECENT_DAYS}일 동안 들어온 사진에 날짜 몰림 없음'}
    return {**service, 'status': 'warning', 'detail': '복사한 날로 보이는 날짜: ' + ' / '.join(
        f"{w['day']} {w['count']:,}장 ({', '.join(w['folders'])})" for w in found[:3])}


def _check_ssd() -> dict:
    """Data 디스크의 수명 (SMART). 디스크 관리자가 읽어 둔 값이라 디스크에 부담을 주지 않습니다."""
    service = {'name': 'Disk 수명'}
    try:
        h = disks.ssd_health(photo_index.load_config()['media'][0])
    except Exception as exc:
        return {**service, 'status': 'not_configured', 'detail': f'SMART 정보를 읽지 못함 ({type(exc).__name__})'}
    parts = []
    if h['wear_left'] is not None:
        parts.append(f"남은 수명 지표 {h['wear_left']}%")
    worn = h['wear_left'] is not None and h['wear_left'] <= 10
    if h['written_tb'] is not None:
        parts.append(f"누적 쓰기 {h['written_tb']:.1f}TB / 보증 {h['rated_tb']}TB ({h['written_tb'] / h['rated_tb'] * 100:.0f}%)")
        worn = worn or h['written_tb'] >= h['rated_tb'] * 0.9
    if h['hours'] is not None:
        parts.append(f"사용 {h['hours']:,}시간")
    parts.append(f"오류 {h['errors']}")
    status = 'unhealthy' if h['failing'] else 'warning' if worn or h['errors'] else 'healthy'
    return {**service, 'status': status, 'detail': ('고장 예고 · ' if h['failing'] else '') + ' · '.join(parts)}


def _check_services() -> dict:
    """대시보드가 쓰는 서비스를 실제로 검사합니다 (몇 초 걸릴 수 있음)."""
    services = []

    services.append({
        'name': 'Dashboard Runtime',
        'status': 'healthy',
        'detail': f'PID {os.getpid()}',
        'restart_key': 'dashboard',
        'log_key': 'dashboard',
    })

    db_path = project_root / 'archive' / 'archive_index.db'
    try:
        with sqlite3.connect(db_path) as conn:
            post_count = conn.execute('SELECT COUNT(*) FROM posts').fetchone()[0]
            integrity = conn.execute('PRAGMA quick_check').fetchone()[0]
            db_ok = integrity == 'ok'
            services.append({
                'name': 'Archive DB',
                'status': 'healthy' if db_ok else 'unhealthy',
                'detail': f'{post_count:,} posts · quick_check: {integrity}',
                'log_key': 'archive_db',
            })
    except Exception as exc:
        services.append({
            'name': 'Archive DB',
            'status': 'unhealthy',
            'detail': str(exc),
            'log_key': 'archive_db',
        })

    try:
        running, owner = crawl_runner.is_running()
        last = crawl_runner.last_run()
        if running:
            services.append({'name': 'Crawler', 'status': 'healthy', 'detail': f'실행 중 · {owner}', 'log_key': 'crawler'})
        elif not last:
            services.append({'name': 'Crawler', 'status': 'not_configured', 'detail': '실행 기록 없음', 'log_key': 'crawler'})
        else:
            status = 'healthy' if last.get('ok') else 'unhealthy'
            result = '성공' if last.get('ok') else '실패'
            services.append({'name': 'Crawler', 'status': status, 'detail': f"마지막 완료 {last.get('finished_at', '-')} · {result}", 'log_key': 'crawler'})
    except Exception as exc:
        services.append({'name': 'Crawler', 'status': 'unhealthy', 'detail': f'{type(exc).__name__}: {exc}', 'log_key': 'crawler'})

    telegram_token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    telegram_chat_id = os.getenv('TELEGRAM_CHAT_ID', '').strip()
    if not telegram_token or not telegram_chat_id:
        services.append({'name': 'Telegram', 'status': 'not_configured', 'detail': 'bot token or chat ID not configured', 'log_key': 'telegram'})
    else:
        try:
            import requests
            response = requests.get(
                f'https://api.telegram.org/bot{telegram_token}/getMe',
                timeout=5,
            )
            response.raise_for_status()
            body = response.json()
            if not body.get('ok'):
                raise RuntimeError(body.get('description', 'Telegram API returned ok=false'))
            username = (body.get('result') or {}).get('username', 'bot')
            services.append({
                'name': 'Telegram',
                'status': 'healthy',
                'detail': f'@{username}',
                'restart_key': 'telegram',
                'log_key': 'telegram',
            })
        except Exception as exc:
            services.append({
                'name': 'Telegram',
                'status': 'unhealthy',
                'detail': f'{type(exc).__name__}: API check failed',
                'restart_key': 'telegram',
                'log_key': 'telegram',
            })

    gemini_state, gemini_detail = gemini_status.summary(bool(os.getenv('GEMINI_API_KEY', '').strip()))
    services.append({'name': 'Gemini API', 'status': gemini_state, 'detail': gemini_detail})

    services.append(_check_photo_dates())
    services.append(_check_ssd())

    try:
        services.append(llm_health.service_status())
    except Exception as exc:
        services.append({'name': llm_health.SERVICE_NAME, 'status': 'unhealthy', 'short': '응답 없음',
                         'detail': f'{type(exc).__name__}: {exc}'})

    # 제미나이 API · 사진 날짜는 배지에 짧은 상태(한도 도달 · 주의 등)를 함께 보여 줍니다.
    for service in services:
        if service['name'] in ('Gemini API', '제미나이 API', '사진 날짜'):
            short = short_health_label(service)
            if short:
                service['short'] = short

    credentials_dir = project_root / 'credentials' / 'google'
    drive_credentials = credentials_dir / 'google_oauth2_credentials.json'
    drive_token = credentials_dir / 'google_oauth2_token.json'
    if not drive_credentials.exists() or not drive_token.exists():
        services.append({
            'name': 'Google Drive',
            'status': 'not_configured',
            'detail': 'OAuth credentials or token not found',
            'log_key': 'google_drive',
        })
    else:
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from googleapiclient.discovery import build
            scopes = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/drive.readonly']
            creds = Credentials.from_authorized_user_file(str(drive_token), scopes)
            if not creds.valid and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            if not creds.valid:
                raise RuntimeError('OAuth token is invalid')
            drive = build('drive', 'v3', credentials=creds, cache_discovery=False)
            user = drive.about().get(fields='user(displayName,emailAddress)').execute().get('user', {})
            services.append({
                'name': 'Google Drive',
                'status': 'healthy',
                'detail': user.get('emailAddress') or user.get('displayName') or 'connected',
                'log_key': 'google_drive',
            })
        except Exception as exc:
            services.append({
                'name': 'Google Drive',
                'status': 'unhealthy',
                'detail': f'{type(exc).__name__}: API check failed',
                'log_key': 'google_drive',
            })

    ngrok_exe = shutil.which('ngrok')
    if not ngrok_exe:
        services.append({'name': 'ngrok', 'status': 'not_configured', 'detail': 'executable not found', 'log_key': 'ngrok'})
    else:
        config_path = ngrok_manager.find_ngrok_config()
        if not config_path:
            services.append({'name': 'ngrok', 'status': 'not_configured', 'detail': 'config file not found', 'log_key': 'ngrok'})
        else:
            try:
                result = subprocess.run(
                    [ngrok_exe, 'config', 'check', '--config', config_path],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                )
                detail = (result.stdout or 'configuration valid').strip().splitlines()[-1]
                services.append({'name': 'ngrok', 'status': 'healthy', 'detail': detail, 'log_key': 'ngrok'})
            except Exception as exc:
                services.append({
                    'name': 'ngrok',
                    'status': 'unhealthy',
                    'detail': f'{type(exc).__name__}: configuration check failed',
                    'log_key': 'ngrok',
                })

    return {
        'checked_at': datetime.now().isoformat(timespec='seconds'),
        'services': services,
    }


@app.route('/api/posts')
def api_posts():
    """포스트 목록 API"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 20))
    search = request.args.get('search', '').strip()
    platform = request.args.get('platform', '').strip()
    published_on = request.args.get('published_on', '').strip()
    hidden_only = request.args.get('hidden_only', '0') == '1'
    if hidden_only and not is_admin():
        return jsonify({'error': 'Admin authentication required'}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        select_sql = _build_posts_select_sql(conn)

        where_clauses, params = _build_search_platform_where(search, platform)
        where_clauses.append("title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')")
        if not search:
            # 검색 중에는 숨긴 글도 결과에 포함합니다 (숨김 글을 찾아 다시 표시할 수 있게).
            # 검색어가 없을 때만 숨김 토글(hidden_only)을 그대로 따릅니다.
            where_clauses.append(
                "(is_hidden = 1)" if hidden_only else "(is_hidden IS NULL OR is_hidden = 0)"
            )

        if published_on:
            where_clauses.append(f"{DATE_EXPR} = date(?)")
            params.append(published_on)

        where_sql = ' AND '.join(where_clauses) if where_clauses else '1=1'

        count_sql = f'SELECT COUNT(*) as count FROM posts WHERE {where_sql}'
        total = conn.execute(count_sql, params).fetchone()['count']

        offset = (page - 1) * per_page
        posts_sql = f'''
            SELECT {select_sql}
            FROM posts
            WHERE {where_sql}
            ORDER BY datetime(COALESCE(NULLIF(published_date, ''), NULLIF(published_date, 'None'), created_at)) DESC, id DESC
            LIMIT ? OFFSET ?
        '''
        params.extend([per_page, offset])
        posts = conn.execute(posts_sql, params).fetchall()

        return jsonify({
            'total': total,
            'page': page,
            'per_page': per_page,
            'posts': _to_previews(posts)
        })
    finally:
        conn.close()


@app.route('/api/calendar')
def api_calendar():
    """월별 캘린더 집계 API (날짜별 count + 상위 3개 제목)"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    now = datetime.now()
    year = int(request.args.get('year', now.year))
    month = int(request.args.get('month', now.month))
    search = request.args.get('search', '').strip()
    platform = request.args.get('platform', '').strip()
    show_hidden = request.args.get('show_hidden', '0') == '1'

    if month < 1 or month > 12:
        return jsonify({'error': 'Invalid month'}), 400

    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1

    month_start = f'{year:04d}-{month:02d}-01'
    next_month_start = f'{next_year:04d}-{next_month:02d}-01'

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        where_clauses, params = _build_search_platform_where(search, platform)
        where_clauses.insert(0, f"{DATE_EXPR} >= date(?)")
        where_clauses.insert(1, f"{DATE_EXPR} < date(?)")
        where_clauses.append("title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')")
        hidden_clause = _post_hidden_filter_clause(search, show_hidden)
        if hidden_clause:
            where_clauses.append(hidden_clause)
        params = [month_start, next_month_start] + params
        where_sql = ' AND '.join(where_clauses)

        rows = conn.execute(
            f'''
            SELECT
                {DATE_EXPR} AS day,
                title,
                url
            FROM posts
            WHERE {where_sql}
            ORDER BY day ASC, datetime(COALESCE(NULLIF(published_date, ''), created_at)) DESC
            ''',
            params,
        ).fetchall()

        days = _build_calendar_day_map(rows)

        return jsonify({
            'year': year,
            'month': month,
            'days': days,
        })
    finally:
        conn.close()


@app.route('/api/calendar/week')
def api_calendar_week():
    """주간 캘린더 API (7일)"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    search = request.args.get('search', '').strip()
    platform = request.args.get('platform', '').strip()
    show_hidden = request.args.get('show_hidden', '0') == '1'
    reference_date_str = request.args.get('date', '').strip()

    if reference_date_str:
        try:
            ref_date = datetime.strptime(reference_date_str, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid date format. Use YYYY-MM-DD'}), 400
    else:
        ref_date = datetime.now().date()

    week_start = ref_date - timedelta(days=ref_date.weekday())
    week_end = week_start + timedelta(days=6)

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        where_clauses, params = _build_search_platform_where(search, platform)
        where_clauses.insert(0, f"{DATE_EXPR} >= date(?)")
        where_clauses.insert(1, f"{DATE_EXPR} <= date(?)")
        where_clauses.append("title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')")
        hidden_clause = _post_hidden_filter_clause(search, show_hidden)
        if hidden_clause:
            where_clauses.append(hidden_clause)
        params = [week_start.isoformat(), week_end.isoformat()] + params
        where_sql = ' AND '.join(where_clauses)

        rows = conn.execute(
            f'''
            SELECT
                {DATE_EXPR} AS day,
                title,
                url
            FROM posts
            WHERE {where_sql}
            ORDER BY day ASC, datetime(COALESCE(NULLIF(published_date, ''), created_at)) DESC
            ''',
            params,
        ).fetchall()

        day_map = _build_calendar_day_map(rows)
        ordered_days = []
        for offset in range(7):
            current = week_start + timedelta(days=offset)
            key = current.isoformat()
            info = day_map.get(key, {'count': 0, 'titles': []})
            ordered_days.append({
                'date': key,
                'count': info['count'],
                'titles': info['titles'],
            })

        return jsonify({
            'week_start': week_start.isoformat(),
            'week_end': week_end.isoformat(),
            'days': ordered_days,
        })
    finally:
        conn.close()


# ---------------------------------------------------------------- 날짜별 기록 (날짜 페이지의 메모)
DAY_NOTE_MAX = 20000


DAY_NOTE_HISTORY_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS day_note_history ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "  date TEXT NOT NULL, "
    "  author TEXT NOT NULL, "
    "  action TEXT NOT NULL, "
    "  old_note TEXT, "
    "  new_note TEXT, "
    "  created_at TEXT NOT NULL)"
)
DAY_NOTE_HISTORY_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_day_note_history_date ON day_note_history(date, id DESC)"
)


def _ensure_day_notes_schema(conn):
    """day_notes · day_note_history 테이블을 만들고, 옛 day_notes 에는 author 컬럼을 추가합니다.
    author: user=사용자가 직접 쓴 기록, ai=AI가 정리한 기록."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS day_notes "
        "(date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT, "
        "author TEXT NOT NULL DEFAULT 'user')"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(day_notes)")}
    if 'author' not in cols:
        conn.execute("ALTER TABLE day_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'user'")
    conn.execute(DAY_NOTE_HISTORY_SCHEMA)
    conn.execute(DAY_NOTE_HISTORY_INDEX)
    conn.commit()


def _day_notes_conn():
    conn = get_db_connection()
    if conn is not None:
        _ensure_day_notes_schema(conn)
    return conn


def _valid_day(value):
    try:
        return datetime.strptime(value or '', '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError:
        return None


def _record_day_note_history(conn, day, *, author, action, old_note, new_note, created_at):
    """day_note_history 에 작성·수정·삭제 한 건을 남깁니다 (호출 쪽에서 커밋합니다)."""
    conn.execute(
        "INSERT INTO day_note_history (date, author, action, old_note, new_note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (day, author, action, old_note, new_note, created_at))


@app.route('/api/day-notes/<day>/history')
def api_day_note_history(day):
    """그날의 기록 이력 — 최신 순. 로그인한 사람 누구나 읽습니다 (GET)."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    day = _valid_day(day)
    if not day:
        return jsonify({'error': '날짜는 YYYY-MM-DD 형식이어야 합니다'}), 400
    limit = min(200, max(1, request.args.get('limit', 50, type=int)))
    conn = _day_notes_conn()
    if not conn:
        return jsonify({'date': day, 'items': []})
    try:
        rows = conn.execute(
            'SELECT id, date, author, action, old_note, new_note, created_at '
            'FROM day_note_history WHERE date = ? ORDER BY id DESC LIMIT ?', (day, limit)).fetchall()
        return jsonify({'date': day, 'items': [dict(r) for r in rows]})
    finally:
        conn.close()


@app.route('/api/day-notes')
def api_day_notes_range():
    """달력 표시용: 기간 안에 기록이 있는 날짜 목록. ?from=YYYY-MM-DD&to=YYYY-MM-DD"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    start, end = _valid_day(request.args.get('from')), _valid_day(request.args.get('to'))
    if not start or not end:
        return jsonify({'error': 'from, to 는 YYYY-MM-DD 형식이어야 합니다'}), 400
    conn = _day_notes_conn()
    if not conn:
        return jsonify({'dates': []})
    try:
        rows = conn.execute('SELECT date FROM day_notes WHERE date BETWEEN ? AND ? ORDER BY date', (start, end)).fetchall()
        return jsonify({'dates': [r['date'] for r in rows]})
    finally:
        conn.close()


@app.route('/api/day-notes/<day>', methods=['GET', 'PUT'])
def api_day_note(day):
    """그날의 기록 읽기·저장. PUT body: {note}. 빈 내용으로 저장하면 지웁니다.
    GET 은 로그인한 사람 누구나, PUT(저장·삭제)은 관리자만.
    저장(PUT)은 언제나 author='user' 로 기록합니다 — AI가 정리한 글이어도 사용자가 고쳐 저장하면 내 기록이 됩니다."""
    if request.method == 'PUT':
        denied = require_admin()
        if denied:
            return denied
    elif not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    day = _valid_day(day)
    if not day:
        return jsonify({'error': '날짜는 YYYY-MM-DD 형식이어야 합니다'}), 400
    conn = _day_notes_conn()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        if request.method == 'PUT':
            note = str((request.get_json(silent=True) or {}).get('note') or '').strip()
            if len(note) > DAY_NOTE_MAX:
                return jsonify({'error': f'기록은 {DAY_NOTE_MAX}자까지 쓸 수 있습니다'}), 400
            now = datetime.now().isoformat(timespec='seconds')
            old = conn.execute('SELECT note, author FROM day_notes WHERE date = ?', (day,)).fetchone()
            old_note = old['note'] if old else None
            old_author = (old['author'] or 'user') if old else None
            if note:
                if old is None:
                    # 새 기록
                    _record_day_note_history(conn, day, author='user', action='created',
                                             old_note=None, new_note=note, created_at=now)
                elif old_note != note or old_author != 'user':
                    # 내용이 바뀌었거나 AI 정리 글을 사용자가 자기 기록으로 바꿔 저장한 경우
                    # (같은 내용을 그대로 다시 저장한 중복은 기록하지 않습니다)
                    _record_day_note_history(conn, day, author='user', action='updated',
                                             old_note=old_note, new_note=note, created_at=now)
                conn.execute(
                    """INSERT INTO day_notes (date, note, updated_at, author) VALUES (?, ?, ?, 'user')
                       ON CONFLICT(date) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at,
                                                       author = 'user'""",
                    (day, note, now))
            else:
                if old is not None:
                    _record_day_note_history(conn, day, author='user', action='deleted',
                                             old_note=old_note, new_note=None, created_at=now)
                conn.execute('DELETE FROM day_notes WHERE date = ?', (day,))
            conn.commit()
        row = conn.execute('SELECT note, updated_at, author FROM day_notes WHERE date = ?', (day,)).fetchone()
        return jsonify({'date': day,
                        'note': row['note'] if row else '',
                        'updated_at': row['updated_at'] if row else None,
                        'author': (row['author'] or 'user') if row else None})
    finally:
        conn.close()


VISIBLE_POST_SQL = ("title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음') "
                    "AND (is_hidden IS NULL OR is_hidden = 0)")


def _thumbnail_expired(preview):
    """Tistory 글인데 썸네일이 없거나 CDN 주소의 유효기간이 지났으면 True."""
    if preview['platform'] != 'Tistory':
        return False
    image_url = preview['representative_image']
    if not image_url:
        return True
    expires = re.search(r'[?&]expires=(\d+)', image_url)
    return 'blog.kakaocdn.net/' in image_url and bool(expires) and int(expires.group(1)) <= time.time()


def _to_previews(rows):
    """목록용 요약. 새로 받아야 하는 썸네일은 목록을 늦추지 않도록 /api/posts/<id>/thumbnail 주소로 바꿉니다."""
    previews = [_to_post_preview(dict(row)) for row in rows]
    for preview in previews:
        if _thumbnail_expired(preview):
            preview['representative_image'] = f"/api/posts/{preview['id']}/thumbnail"
    return previews


@app.route('/api/posts/<int:post_id>/thumbnail')
def api_post_thumbnail(post_id):
    """만료된 Tistory 썸네일을 글 페이지에서 새로 찾아 그 주소로 보냅니다.
    로컬 보관본(archive/assets)이 있으면 만료와 상관없이 영구 로컬 자산 주소로 보냅니다."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        row = conn.execute(f'SELECT {_build_posts_select_sql(conn)} FROM posts WHERE id = ?', (post_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({'error': 'Post not found'}), 404
    preview = _to_post_preview(dict(row))
    if preview['representative_image'] and not _thumbnail_expired(preview):
        response = redirect(preview['representative_image'])
        response.headers['Cache-Control'] = 'private, max-age=600'
        return response
    preview = _refresh_tistory_thumbnail(preview)
    if not preview['representative_image'] or _thumbnail_expired(preview):
        return jsonify({'error': 'No thumbnail'}), 404
    response = redirect(preview['representative_image'])
    response.headers['Cache-Control'] = 'private, max-age=600'
    return response


@app.route('/api/posts/<int:post_id>/asset/<path:filename>')
def api_post_asset(post_id, filename):
    """글 본문 사진의 로컬 영구 보관본(archive/assets/<platform>/<media>/<post-key>/)을 서빙합니다.
    인증 정책은 /api/posts/<id>/thumbnail 과 같습니다(로그인 사용자). 경로 이탈·다른 확장자는 404."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    if not _is_safe_post_asset_name(filename):
        return jsonify({'error': 'Asset not found'}), 404
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        row = conn.execute('SELECT id, url, platform, media_name FROM posts WHERE id = ?', (post_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({'error': 'Post not found'}), 404
    folder = _post_asset_dir(dict(row))
    if folder is None:
        return jsonify({'error': 'Asset not found'}), 404
    target = (folder / filename).resolve()
    try:
        target.relative_to(folder)
    except ValueError:
        return jsonify({'error': 'Asset not found'}), 404
    if not target.is_file():
        return jsonify({'error': 'Asset not found'}), 404
    response = send_file(
        str(target),
        mimetype=POST_ASSET_MIMETYPES.get(target.suffix.lower(), 'application/octet-stream'),
        conditional=True,
    )
    response.headers['Cache-Control'] = 'private, max-age=86400'
    return response


@app.route('/api/dashboard/today')
def api_dashboard_today():
    """N년 전 오늘 쓴 글과 찍은 사진을 해마다 묶어 최근 해부터 반환합니다."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    today = datetime.now().date()
    try:
        rows = conn.execute(
            f'''
            SELECT {_build_posts_select_sql(conn)}, strftime('%Y', {DATE_EXPR}) AS post_year
            FROM posts
            WHERE strftime('%m-%d', {DATE_EXPR}) = ? AND strftime('%Y', {DATE_EXPR}) < ? AND {VISIBLE_POST_SQL}
            ORDER BY {DATE_EXPR} DESC
            LIMIT 60
            ''',
            (today.strftime('%m-%d'), today.strftime('%Y')),
        ).fetchall()
    finally:
        conn.close()

    years = defaultdict(lambda: {'posts': [], 'photos': [], 'photo_total': 0})
    for row, preview in zip(rows, _to_previews(rows)):
        years[int(row['post_year'])]['posts'].append(preview)
    for year, found in _photos.photos_on_this_day(today).items():
        years[year].update(photos=found['items'], photo_total=found['total'])

    return jsonify({
        'date': today.isoformat(),
        'years': [{'year': year, 'years_ago': today.year - year, 'date': f"{year}-{today.strftime('%m-%d')}", **years[year]}
                  for year in sorted(years, reverse=True)],
    })


@app.route('/api/random-posts')
def api_random_posts():
    """무작위 글. limit(1~10), exclude_ids(이미 보여준 글, 쉼표 구분)."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    limit = max(1, min(request.args.get('limit', 3, type=int), 10))
    exclude_ids = [int(x) for x in request.args.get('exclude_ids', '').split(',') if x.strip().isdigit()][:500]
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        rows = conn.execute(
            f'''
            SELECT {_build_posts_select_sql(conn)} FROM posts
            WHERE {VISIBLE_POST_SQL} AND id NOT IN ({','.join('?' * len(exclude_ids))})
            ORDER BY RANDOM() LIMIT ?
            ''',
            exclude_ids + [limit],
        ).fetchall()
    finally:
        conn.close()
    return jsonify({'posts': _to_previews(rows)})


# ---- 랜덤 키워드 (Contents 탭) ----
KEYWORD_POSTS = 3
KEYWORD_CACHE_SECONDS = 600
# 태그가 없는 글(Tistory 등)은 제목의 단어를 키워드로 씁니다. 너무 흔한 단어와 뜻이 없는 말은 뺍니다.
TITLE_WORD_MIN, TITLE_WORD_MAX = 5, 120
TITLE_WORD_RE = re.compile(r'[가-힣A-Za-z][가-힣A-Za-z0-9]+')
KEYWORD_STOPWORDS = {
    'private', '__private__', '__secret__',  # 비공개 글 표시용 태그
    '가격', '가격정보', '그리고', '내돈내산', '놀라운', '누구', '두번째', '마지막회', '만원대', '모두',
    '무료', '방법', '방송', '브랜드', '아름다워', '알아보기', '알아봐요', '어디', '어디꺼',
    '어디제품', '어디제품인지', '얼마', '문제', '안내', '오늘부터', '첫방송', '영업시간', '의상정보', '의상협찬',
    '이상한', '정보', '제품', '전화번호', '착용', '착용한', '착장', '착장정보', '착장한',
    '착장협찬', '추천', '패션', '패션정보', '패션착용', '확인하기', '협찬',
}
_keyword_cache = {}


def _keyword_index(conn, platform):
    """{키워드: [글 id]}. 글이 KEYWORD_POSTS 개 이상인 키워드만 (10분 캐시)."""
    cached = _keyword_cache.get(platform)
    if cached and cached[0] > time.time():
        return cached[1]
    tags, words = defaultdict(set), defaultdict(set)
    where, params = ('AND platform = ?', [platform]) if platform else ('', [])
    for row in conn.execute(f'SELECT id, title, tags FROM posts WHERE {VISIBLE_POST_SQL} {where}', params):
        try:
            names = [str(t).strip() for t in json.loads(row['tags'] or '[]')]
        except (ValueError, TypeError):
            names = []
        if names:
            for name in names:
                tags[name].add(row['id'])
        else:
            for word in TITLE_WORD_RE.findall(row['title']):
                if not word.endswith(('은', '는', '을', '를', '의', '에서')):  # 조사가 붙은 말
                    words[word].add(row['id'])
    index = {k: v for k, v in words.items() if TITLE_WORD_MIN <= len(v) <= TITLE_WORD_MAX}
    index.update({k: v for k, v in tags.items() if len(v) >= KEYWORD_POSTS})
    index = {k: sorted(v) for k, v in index.items() if k and k not in KEYWORD_STOPWORDS}
    if len(_keyword_cache) > 20:
        _keyword_cache.clear()
    _keyword_cache[platform] = (time.time() + KEYWORD_CACHE_SECONDS, index)
    return index


@app.route('/api/keyword-posts')
def api_keyword_posts():
    """무작위 키워드와 그 키워드의 글 3개씩. count(1~8), platform, exclude(이미 보여준 키워드, 쉼표 구분)."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    count = max(1, min(request.args.get('count', 4, type=int), 8))
    exclude = {k.strip() for k in request.args.get('exclude', '').split(',')}
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        index = _keyword_index(conn, request.args.get('platform', '').strip())
        candidates = [k for k in index if k not in exclude]
        random.shuffle(candidates)
        groups, used = [], set()
        for keyword in candidates:
            if len(groups) == count:
                break
            ids = [i for i in index[keyword] if i not in used]
            ids = random.sample(ids, min(len(ids), 200))
            rows = conn.execute(
                f'''
                SELECT {_build_posts_select_sql(conn)} FROM posts
                WHERE id IN ({','.join('?' * len(ids))}) AND {VISIBLE_POST_SQL}
                ORDER BY RANDOM() LIMIT ?
                ''',
                ids + [KEYWORD_POSTS],
            ).fetchall()
            if len(rows) < KEYWORD_POSTS:
                continue
            used.update(row['id'] for row in rows)
            groups.append({'keyword': keyword, 'total': len(index[keyword]), 'rows': rows})
    finally:
        conn.close()

    previews = iter(_to_previews([row for group in groups for row in group['rows']]))
    for group in groups:
        group['posts'] = [next(previews) for _ in group.pop('rows')]
    return jsonify({'groups': groups})


@app.route('/api/trigger-crawl', methods=['POST'])
def api_trigger_crawl():
    """크롤링 트리거 (이 PC에서 content-crawler 백그라운드 실행, 관리자)"""
    denied = require_admin()
    if denied:
        return denied

    body = request.get_json(silent=True) or {}
    target_url = str(body.get('url', '')).strip()

    ok, message = crawl_runner.start_crawl(target_url)
    if not ok:
        return jsonify({'error': message}), 409
    return jsonify({'success': True, 'message': message})


@app.route('/api/crawl-status')
def api_crawl_status():
    """현재 크롤링 실행 상태 조회"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    running, owner = crawl_runner.is_running()
    last = crawl_runner.last_run()
    return jsonify({
        'configured': True,
        'running': running,
        'owner': owner,
        'last_run': last,
        'message': f'크롤링이 실행 중입니다. ({owner})' if running else '현재 실행 중인 크롤링이 없습니다.',
    })


@app.route('/api/crawl-progress')
def api_crawl_progress():
    """크롤러 로그 마지막 부분과 실행 상태를 반환합니다."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    try:
        lines = max(20, min(int(request.args.get('lines', 80)), 500))
    except ValueError:
        lines = 80

    running, owner = crawl_runner.is_running()
    return jsonify({
        'running': running,
        'owner': owner,
        'last_run': crawl_runner.last_run(),
        'log': crawl_runner.tail_log(lines),
    })


@app.route('/api/toggle-hide', methods=['POST'])
def api_toggle_hide():
    """포스트 숨김/표시 토글 (관리자)"""
    denied = require_admin()
    if denied:
        return denied

    payload = request.get_json(silent=True) or {}
    post_id = payload.get('id')
    if not post_id:
        return jsonify({'error': 'id is required'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        row = conn.execute('SELECT is_hidden FROM posts WHERE id = ?', (post_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Post not found'}), 404

        current_hidden = row['is_hidden'] if row['is_hidden'] is not None else 0
        new_hidden = 1 - current_hidden

        conn.execute('UPDATE posts SET is_hidden = ? WHERE id = ?', (new_hidden, post_id))
        conn.commit()

        return jsonify({
            'success': True,
            'id': post_id,
            'is_hidden': new_hidden,
            'status': '숨김' if new_hidden else '표시'
        })
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    finally:
        conn.close()


@app.route('/api/posts/hide-candidates', methods=['POST'])
def api_post_hide_candidates():
    """비추억 글(착장·쇼핑·리뷰·정보성 메모 등) 후보 찾기 (관리자). DB 는 바꾸지 않는 미리보기입니다.
    네이버 블로그 글은 후보에서 항상 제외합니다(직접 숨긴 예시 is_hidden=1 은 유지).
    body: {limit: 최신 몇 개 글을 살펴볼지(0=전체), min_confidence: 0~1, batch_size, engine: 'gemini'|'local', model} """
    denied = require_admin()
    if denied:
        return denied

    payload = request.get_json(silent=True) or {}
    try:
        limit = int(payload.get('limit', 200) or 0)
        batch_size = int(payload.get('batch_size', post_hide_ai.DEFAULT_BATCH_SIZE) or post_hide_ai.DEFAULT_BATCH_SIZE)
        min_conf = float(payload.get('min_confidence', post_hide_ai.DEFAULT_MIN_CONFIDENCE))
    except (TypeError, ValueError):
        return jsonify({'error': 'limit·batch_size·min_confidence 는 숫자여야 합니다'}), 400
    engine = payload.get('engine') or 'gemini'
    if engine not in ('gemini', 'local'):
        return jsonify({'error': "engine 은 'gemini' 또는 'local' 이어야 합니다"}), 400
    limit = max(0, min(limit, 5000))
    batch_size = max(1, min(batch_size, 40))
    min_conf = max(0.0, min(min_conf, 1.0))

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        result = post_hide_ai.find_hide_candidates(
            conn, limit=limit, batch_size=batch_size, min_confidence=min_conf,
            engine=engine, model=payload.get('model') or None)
        # 이중 방어: 응답 직전에도 네이버 블로그 글은 후보 목록에서 제외합니다.
        result['candidates'] = [c for c in result.get('candidates', [])
                                if not post_hide_ai.is_naver_blog(c.get('platform'), c.get('url'))]
    except photo_ai.LLMError as exc:
        return jsonify({'error': str(exc)}), 502
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    finally:
        conn.close()
    return jsonify({'success': True, **result})


@app.route('/api/posts/bulk-hide', methods=['POST'])
def api_post_bulk_hide():
    """고른 글들을 한꺼번에 숨김(또는 다시 표시) 처리 (관리자). body: {ids: [...], hidden: true}"""
    denied = require_admin()
    if denied:
        return denied

    payload = request.get_json(silent=True) or {}
    raw = payload.get('ids')
    if not isinstance(raw, list):
        return jsonify({'error': 'ids 배열이 필요합니다'}), 400
    ids = []
    for v in raw:
        if isinstance(v, bool):
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in ids:
            ids.append(n)
    if not ids:
        return jsonify({'error': '숨길 글을 하나 이상 골라 주세요'}), 400
    if len(ids) > post_hide_ai.MAX_BULK_IDS:
        return jsonify({'error': f'한 번에 {post_hide_ai.MAX_BULK_IDS}개까지 처리할 수 있습니다'}), 400
    hidden = payload.get('hidden', True)
    hidden = bool(hidden)

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500
    try:
        updated = post_hide_ai.set_posts_hidden(conn, ids, hidden=hidden)
        return jsonify({'success': True, 'hidden': hidden, 'updated': len(updated), 'ids': updated})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    finally:
        conn.close()


@app.route('/api/chat', methods=['POST'])
def api_chat():
    """웹 대시보드에서 챗봇 질의를 처리합니다 (자동화 실행이 섞일 수 있어 관리자만)."""
    denied = require_admin()
    if denied:
        return denied

    payload = request.get_json(silent=True) or {}
    message = (payload.get('message') or '').strip()
    if not message:
        return jsonify({'error': 'message is required'}), 400

    try:
        import autopilot

        captured = io.StringIO()
        with redirect_stdout(captured):
            autopilot.autopilot(message)
        reply = captured.getvalue().strip() or '✅ 처리 완료 (출력 없음)'
        return jsonify({'success': True, 'reply': reply})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


if __name__ == '__main__':
    try:
        _archive_manager = ArchiveManager()
        print("[*] DB 마이그레이션 완료")
    except Exception as e:
        print(f"[!] DB 마이그레이션 실패: {e}")

    print(f"[*] startup auto-crawl check: {auto_trigger_crawl_if_due()}")

    start_external_access_flusher()
    # 🔒 개발 서버 응답의 Server 헤더에서 버전(Werkzeug/x.y.z Python/x.y)을 숨깁니다
    security_headers.harden_wsgi_server()
    app.run(host='127.0.0.1', port=5000, debug=True)
