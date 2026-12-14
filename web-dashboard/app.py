# -*- coding: utf-8 -*-
"""웹 대시보드 메인 애플리케이션"""

import os
import shutil
import subprocess
import sys
import sqlite3
import io
import hmac
import threading
import time
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify, redirect, url_for, session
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
app.secret_key = os.getenv('FLASK_SECRET_KEY', os.urandom(32).hex())
_thumbnail_refresh_cache = {}
_admin_login_failures: dict[str, list[float]] = {}
_admin_login_locked_until: dict[str, float] = {}
_admin_login_lock = threading.Lock()
ADMIN_LOGIN_MAX_FAILURES = 5
ADMIN_LOGIN_WINDOW_SECONDS = 15 * 60
ADMIN_LOGIN_LOCK_SECONDS = 30 * 60

# 토큰 저장 파일
_TOKENS_FILE = Path(__file__).parent / '.access_tokens.json'


tools_dir = project_root / 'tools'
if str(tools_dir) not in sys.path:
    sys.path.insert(0, str(tools_dir))

import crawl_runner  # 로컬 크롤러 실행/상태 조회


def _parse_iso_datetime(iso_str: str) -> datetime | None:
    value = (iso_str or '').strip()
    if not value:
        return None
    value = value.replace('Z', '+00:00')
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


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


def is_local_mode() -> bool:
    if os.getenv('DASHBOARD_LOCAL_MODE', '0').strip() != '1':
        return False

    remote_addr = (request.remote_addr or '').strip()
    return remote_addr in {'127.0.0.1', '::1'}


def is_authenticated() -> bool:
    return is_local_mode() or bool(session.get('authenticated'))


def is_admin() -> bool:
    return bool(session.get('admin_authenticated'))


from photos import register_photo_routes, monthly_photo_counts  # 사진 탭 API
register_photo_routes(app, is_authenticated, is_admin)
import photos as _photos  # noqa: E402
from phone_upload import register_phone_routes  # 아이폰 앱 사진 업로드 API
register_phone_routes(app, start_scan=_photos._start_scan, scan_running=_photos.pix.scan_running)


@app.route('/api/admin/login', methods=['POST'])
def api_admin_login():
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    forwarded_https = request.headers.get('X-Forwarded-Proto', '').lower() == 'https'
    loopback = (request.remote_addr or '') in {'127.0.0.1', '::1'}
    if not (request.is_secure or forwarded_https or loopback):
        return jsonify({'error': 'Admin login requires HTTPS or localhost'}), 400
    expected = os.getenv('DASHBOARD_ADMIN_PASSWORD', '')
    supplied = str((request.get_json(silent=True) or {}).get('password', ''))
    client_ip = (request.remote_addr or 'unknown').strip()
    now = time.time()
    with _admin_login_lock:
        locked_until = _admin_login_locked_until.get(client_ip, 0)
        if locked_until > now:
            retry_after = max(1, int(locked_until - now))
            response = jsonify({'error': 'Too many failed attempts', 'retry_after': retry_after})
            response.status_code = 429
            response.headers['Retry-After'] = str(retry_after)
            return response
        _admin_login_locked_until.pop(client_ip, None)
    if not expected:
        return jsonify({'error': 'Admin password not configured'}), 503
    if not hmac.compare_digest(supplied, expected):
        with _admin_login_lock:
            failures = [stamp for stamp in _admin_login_failures.get(client_ip, []) if now - stamp < ADMIN_LOGIN_WINDOW_SECONDS]
            failures.append(now)
            _admin_login_failures[client_ip] = failures
            remaining = max(0, ADMIN_LOGIN_MAX_FAILURES - len(failures))
            if len(failures) >= ADMIN_LOGIN_MAX_FAILURES:
                _admin_login_locked_until[client_ip] = now + ADMIN_LOGIN_LOCK_SECONDS
                _admin_login_failures.pop(client_ip, None)
                response = jsonify({'error': 'Too many failed attempts', 'retry_after': ADMIN_LOGIN_LOCK_SECONDS})
                response.status_code = 429
                response.headers['Retry-After'] = str(ADMIN_LOGIN_LOCK_SECONDS)
                return response
        return jsonify({'error': 'Invalid admin password', 'remaining_attempts': remaining}), 401
    with _admin_login_lock:
        _admin_login_failures.pop(client_ip, None)
        _admin_login_locked_until.pop(client_ip, None)
    session['admin_authenticated'] = True
    return jsonify({'success': True})


@app.route('/api/admin/status')
def api_admin_status():
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    return jsonify({'authenticated': is_admin(), 'configured': bool(os.getenv('DASHBOARD_ADMIN_PASSWORD'))})


@app.route('/api/admin/logout', methods=['POST'])
def api_admin_logout():
    session.pop('admin_authenticated', None)
    return jsonify({'success': True})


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
    if not is_authenticated() or not is_admin():
        return jsonify({'error': 'Admin authentication required'}), 403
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
        add_log_file(log_dir / 'gdrive_sync.log', 'Google Drive Sync Log')
        add_log_file(log_dir / 'gdrive.log', 'Google Drive Tool Log')
        for p in sorted(log_dir.glob('*gdrive*.log')):
            if p.name not in {'gdrive_sync.log', 'gdrive.log'}:
                add_log_file(p, p.name)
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


def validate_token(token):
    """토큰 유효성 검증 (파일 기반, 제한 횟수 사용)"""
    try:
        if not _TOKENS_FILE.exists():
            return False

        with open(_TOKENS_FILE, 'r') as f:
            all_tokens = json.load(f)

        if token not in all_tokens:
            return False

        token_info = all_tokens[token]

        expires_at = datetime.fromisoformat(token_info['expires_at'])
        if datetime.now() > expires_at:
            del all_tokens[token]
            with open(_TOKENS_FILE, 'w') as f:
                json.dump(all_tokens, f)
            return False

        used_count = int(token_info.get('used_count', 0))
        max_uses = int(token_info.get('max_uses', 1))

        if 'used_count' not in token_info and 'used' in token_info:
            used_count = 1 if bool(token_info.get('used')) else 0
            max_uses = 1

        if used_count >= max_uses:
            return False

        token_info['used_count'] = used_count + 1
        token_info['max_uses'] = max_uses
        token_info['used'] = token_info['used_count'] >= token_info['max_uses']
        all_tokens[token] = token_info
        with open(_TOKENS_FILE, 'w') as f:
            json.dump(all_tokens, f)

        return True
    except Exception as e:
        print(f"[!] 토큰 검증 실패: {e}")
        return False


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


DATE_EXPR = "date(COALESCE(NULLIF(published_date, ''), NULLIF(published_date, 'None'), created_at))"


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


def _extract_first_image(value: str) -> str:
    """images 컬럼이 JSON 배열([{"url": "..."}])이면 첫 번째 URL을 반환, 아니면 그대로 반환."""
    if not value:
        return ''
    if value.startswith('['):
        try:
            items = json.loads(value)
            if items and isinstance(items, list):
                first = items[0]
                if isinstance(first, dict):
                    url = first.get('url', '')
                else:
                    url = str(first)
                return _fix_naver_image_url(url)
        except Exception:
            pass
    return _fix_naver_image_url(value)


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
    img = _extract_first_image(row.get('representative_image') or '')
    if not img and row.get('platform') == 'YouTube':
        img = _get_youtube_thumbnail(row.get('url') or '')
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
    """접속 토큰 검증"""
    if is_local_mode():
        session['authenticated'] = True
        return redirect(url_for('dashboard'))

    token = request.args.get('token')

    if not token:
        return "⛔ 접속 토큰이 필요합니다. 텔레그램 봇에서 URL을 요청하세요.", 403

    if not validate_token(token):
        return "⛔ 유효하지 않거나 만료된 토큰입니다.", 403

    session['authenticated'] = True
    session['token'] = token

    return redirect(url_for('dashboard'))


@app.route('/dashboard')
def dashboard():
    """메인 대시보드"""
    if not is_authenticated():
        return redirect(url_for('index'))

    return render_template('dashboard.html')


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
    """Return a secret-free health summary for dashboard dependencies."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    if not is_admin():
        return jsonify({'error': 'Admin authentication required'}), 403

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

    return jsonify({
        'checked_at': datetime.now().isoformat(timespec='seconds'),
        'services': services,
    })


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
            'posts': [_to_post_preview(dict(row)) for row in posts]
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


def _day_notes_conn():
    conn = get_db_connection()
    if conn is not None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS day_notes (date TEXT PRIMARY KEY, note TEXT NOT NULL, updated_at TEXT)"
        )
    return conn


def _valid_day(value):
    try:
        return datetime.strptime(value or '', '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError:
        return None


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
    """그날의 기록 읽기·저장. PUT body: {note}. 빈 내용으로 저장하면 지웁니다."""
    if not is_authenticated():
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
            if note:
                conn.execute(
                    """INSERT INTO day_notes (date, note, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(date) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at""",
                    (day, note, datetime.now().isoformat(timespec='seconds')))
            else:
                conn.execute('DELETE FROM day_notes WHERE date = ?', (day,))
            conn.commit()
        row = conn.execute('SELECT note, updated_at FROM day_notes WHERE date = ?', (day,)).fetchone()
        return jsonify({'date': day, 'note': row['note'] if row else '', 'updated_at': row['updated_at'] if row else None})
    finally:
        conn.close()


@app.route('/api/discover')
def api_discover():
    """대시보드 추천 목록 API (과거 오늘 N년 전 + 랜덤 3개)"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

    search = request.args.get('search', '').strip()
    platform = request.args.get('platform', '').strip()
    exclude_ids_raw = request.args.get('exclude_ids', '').strip()
    try:
        exclude_ids = [
            int(x) for x in exclude_ids_raw.split(',')
            if x.strip().isdigit()
        ]
    except ValueError:
        exclude_ids = []

    try:
        random_limit = int(request.args.get('random_limit', 3))
    except ValueError:
        random_limit = 3

    random_limit = max(0, min(random_limit, 3))

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database not found'}), 500

    try:
        select_sql = _build_posts_select_sql(conn)
        today = datetime.now().date()
        month_day = today.strftime('%m-%d')
        current_year = today.strftime('%Y')

        where_clauses, base_params = _build_search_platform_where(search, platform)

        history_where = [
            f"strftime('%m-%d', {DATE_EXPR}) = ?",
            f"strftime('%Y', {DATE_EXPR}) < ?",
            "title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')",
            "(is_hidden IS NULL OR is_hidden = 0)",
        ] + where_clauses
        history_params = [month_day, current_year] + base_params

        random_where = ["title IS NOT NULL AND title NOT IN ('', 'untitled', '제목 없음')", "(is_hidden IS NULL OR is_hidden = 0)"]
        if where_clauses:
            random_where.extend(where_clauses)
        else:
            random_where.append('1=1')
        random_params = base_params[:]

        if exclude_ids:
            placeholders = ','.join('?' for _ in exclude_ids)
            random_where.append(f"id NOT IN ({placeholders})")
            random_params.extend(exclude_ids)

        history_rows = conn.execute(
            f'''
            SELECT {select_sql}, strftime('%Y', {DATE_EXPR}) as post_year
            FROM posts
            WHERE {' AND '.join(history_where)}
            ORDER BY {DATE_EXPR} DESC
            LIMIT 3
            ''',
            history_params,
        ).fetchall()

        random_rows = conn.execute(
            f'''
            SELECT {select_sql}
            FROM posts
            WHERE {' AND '.join(random_where)}
            ORDER BY RANDOM()
            LIMIT ?
            ''',
            random_params + [random_limit],
        ).fetchall()

        history_posts = []
        for row in history_rows:
            row_dict = dict(row)
            post_year_raw = row_dict.pop('post_year', None)
            preview = _to_post_preview(row_dict)
            try:
                years_ago = max(1, today.year - int(post_year_raw))
            except (TypeError, ValueError):
                years_ago = 1
            preview['years_ago'] = years_ago
            history_posts.append(_refresh_tistory_thumbnail(preview))

        random_posts = [
            _refresh_tistory_thumbnail(_to_post_preview(dict(row)))
            for row in random_rows
        ]

        return jsonify({
            'today_history': history_posts,
            'random_posts': random_posts,
        })
    finally:
        conn.close()


@app.route('/api/trigger-crawl', methods=['POST'])
def api_trigger_crawl():
    """크롤링 트리거 (이 PC에서 content-crawler 백그라운드 실행)"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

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
    """포스트 숨김/표시 토글"""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403
    if not is_admin():
        return jsonify({'error': 'Admin authentication required'}), 403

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


@app.route('/api/chat', methods=['POST'])
def api_chat():
    """웹 대시보드에서 챗봇 질의를 처리합니다."""
    if not is_authenticated():
        return jsonify({'error': 'Unauthorized'}), 403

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

    app.run(host='0.0.0.0', port=5000, debug=True)
