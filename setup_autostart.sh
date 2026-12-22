#!/usr/bin/env bash
set -e

# 프로젝트 루트 경로 자동 감지
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ ! -d "$PROJECT_ROOT" ]; then
    echo "Error: 프로젝트 루트를 찾을 수 없습니다: $PROJECT_ROOT"
    exit 1
fi

# 가상환경 파이썬 경로 확인
PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python"
if [ ! -f "$PYTHON_BIN" ]; then
    echo "Error: Python 환경을 찾을 수 없습니다: $PYTHON_BIN"
    exit 1
fi

echo ""
echo "=== myAgent 리눅스 자동 시작 서비스 등록 (systemd user) ==="

# systemd 유저 디렉토리 및 로그 디렉토리 생성
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"

LOG_DIR="$HOME/.local/share/myAgent/logs"
mkdir -p "$LOG_DIR"

# ─────────────────────────────────────────────
# 1. 텔레그램 봇 서비스 등록 (항상 자동 재시작)
# ─────────────────────────────────────────────
echo "[*] 텔레그램 봇 서비스 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-telegram.service"
[Unit]
Description=myAgent Telegram Bot (Auto-restart)
After=network.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN chatbot/telegram_bot.py
Restart=always
RestartSec=10
StandardOutput=append:$LOG_DIR/telegram_bot.log
StandardError=append:$LOG_DIR/telegram_bot.log

[Install]
WantedBy=default.target
EOF

# ─────────────────────────────────────────────
# 2. 웹 대시보드 서비스 등록
# ─────────────────────────────────────────────
echo "[*] 웹 대시보드 서비스 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-dashboard.service"
[Unit]
Description=myAgent Web Dashboard (http://127.0.0.1:5000)
After=network.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN web-dashboard/start.py
Restart=always
RestartSec=10
StandardOutput=append:$LOG_DIR/dashboard.log
StandardError=append:$LOG_DIR/dashboard.log

[Install]
WantedBy=default.target
EOF

# ─────────────────────────────────────────────
# 2-1. 대시보드 코드가 바뀌면 자동 재시작 (git pull·커밋·편집 후 새 코드 반영)
#      폴더 전체를 감시하면 대시보드가 실행 중에 쓰는 .access_tokens.json·로그 때문에
#      재시작이 반복되므로, 코드 파일만 하나씩 감시합니다.
# ─────────────────────────────────────────────
echo "[*] 대시보드 코드 변경 감시 등록 중..."
WATCH_LINES=""
for f in "$PROJECT_ROOT"/web-dashboard/*.py "$PROJECT_ROOT"/web-dashboard/templates/*.html \
         "$PROJECT_ROOT"/tools/photo_index.py "$PROJECT_ROOT"/tools/crawl_runner.py \
         "$PROJECT_ROOT"/content-crawler/archive_manager.py; do
    [ -e "$f" ] && WATCH_LINES+="PathChanged=$f"$'\n'
done
cat << EOF > "$SYSTEMD_USER_DIR/myagent-dashboard-reload.path"
[Unit]
Description=Restart myAgent Web Dashboard when its code changes

[Path]
${WATCH_LINES}Unit=myagent-dashboard-reload.service

[Install]
WantedBy=default.target
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-dashboard-reload.service"
[Unit]
Description=Restart myAgent Web Dashboard (code changed)

[Service]
Type=oneshot
# 여러 파일이 연달아 바뀌는 동안(git pull 등) 잠깐 기다렸다가 한 번만 재시작
ExecStartPre=/bin/sleep 5
ExecStart=/usr/bin/systemctl --user restart myagent-dashboard.service
EOF

# ─────────────────────────────────────────────
# 3. Content Crawler 서비스 및 타이머 등록 (매일 03:30 전체 크롤링)
#    대시보드 실행과 겹치면 main.py 잠금(--wait-lock)으로 끝날 때까지 기다립니다.
# ─────────────────────────────────────────────
echo "[*] 콘텐츠 크롤러 스케줄(타이머) 등록 중..."
mkdir -p "$PROJECT_ROOT/logs"
cat << EOF > "$SYSTEMD_USER_DIR/myagent-crawler.service"
[Unit]
Description=myAgent Content Crawler Job

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN -u content-crawler/main.py --wait-lock
StandardOutput=append:$PROJECT_ROOT/logs/crawler.log
StandardError=append:$PROJECT_ROOT/logs/crawler.log
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-crawler.timer"
[Unit]
Description=Run myAgent Content Crawler daily at 03:30

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# 4. 기념일 다이제스트 서비스 및 타이머 등록 (매일 08:00 텔레그램 발송)
# ─────────────────────────────────────────────
echo "[*] 기념일 다이제스트 타이머 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-digest.service"
[Unit]
Description=myAgent Anniversary Digest

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=/usr/bin/env bash $PROJECT_ROOT/scripts/linux/run_daily_digest.sh
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-digest.timer"
[Unit]
Description=Send myAgent Anniversary Digest daily at 08:00

[Timer]
OnCalendar=*-*-* 08:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# 5. 아카이브 스냅샷 백업 타이머 (매일 03:00, 크롤링 전)
# ─────────────────────────────────────────────
echo "[*] 아카이브 백업 타이머 등록 중..."
chmod +x "$PROJECT_ROOT/tools/archive_backup.sh"
cat << EOF > "$SYSTEMD_USER_DIR/myagent-backup.service"
[Unit]
Description=myAgent Archive Snapshot Backup

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=/usr/bin/env bash $PROJECT_ROOT/tools/archive_backup.sh
StandardOutput=append:$PROJECT_ROOT/logs/archive_backup.log
StandardError=append:$PROJECT_ROOT/logs/archive_backup.log
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-backup.timer"
[Unit]
Description=Snapshot myAgent archive daily at 03:00

[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# 6. 사진 인덱스 자동 스캔 (매일 04:30, 크롤링 뒤)
#    직접 지우거나 옮긴 사진을 DB에 반영합니다. 대시보드의 "스캔" 버튼도 이 서비스를 실행하며,
#    photo_index.py 의 잠금 때문에 두 스캔이 겹치면 나중 것은 건너뜁니다.
# ─────────────────────────────────────────────
echo "[*] 사진 자동 스캔 타이머 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-photoscan.service"
[Unit]
Description=myAgent Photo Index Scan

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN -u tools/photo_index.py scan
Nice=10
IOSchedulingClass=idle
StandardOutput=append:$PROJECT_ROOT/logs/photo_scan.log
StandardError=append:$PROJECT_ROOT/logs/photo_scan.log
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-photoscan.timer"
[Unit]
Description=Scan myAgent photo index daily at 04:30

[Timer]
OnCalendar=*-*-* 04:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# 7. Google Drive 백업 (매일 12:30, 새벽·아침 작업이 끝난 뒤). 복원은 대시보드 Settings 탭에서만 합니다.
#    예전에 crontab 에 넣었던 sync_gdrive.sh 줄은 crontab -e 로 지우세요.
# ─────────────────────────────────────────────
echo "[*] Google Drive 백업 타이머 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-drive-backup.service"
[Unit]
Description=myAgent Google Drive Backup

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN -u tools/drive_backup.py backup --auto
Nice=10
IOSchedulingClass=idle
StandardOutput=append:$PROJECT_ROOT/logs/drive_backup.log
StandardError=append:$PROJECT_ROOT/logs/drive_backup.log
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-drive-backup.timer"
[Unit]
Description=Back up myAgent data to Google Drive daily at 12:30

[Timer]
OnCalendar=*-*-* 12:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# 8. 사진 디스크(Data) → Backup 디스크 복사 (매일 05:30, 사진 스캔 뒤)
#    config.json 의 photo_index.backup 에 path·fs_uuid 를 적어야 동작합니다.
# ─────────────────────────────────────────────
echo "[*] 사진 디스크 백업 타이머 등록 중..."
cat << EOF > "$SYSTEMD_USER_DIR/myagent-disk-backup.service"
[Unit]
Description=myAgent Photo Disk Backup (Data to Backup disk)

[Service]
Type=oneshot
WorkingDirectory=$PROJECT_ROOT
ExecStart=$PYTHON_BIN -u tools/disk_backup.py --auto
Nice=10
IOSchedulingClass=idle
StandardOutput=append:$PROJECT_ROOT/logs/disk_backup.log
StandardError=append:$PROJECT_ROOT/logs/disk_backup.log
EOF

cat << EOF > "$SYSTEMD_USER_DIR/myagent-disk-backup.timer"
[Unit]
Description=Back up myAgent photo disk daily at 05:30

[Timer]
OnCalendar=*-*-* 05:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ─────────────────────────────────────────────
# systemd 데몬 리로드 및 서비스 활성화
# ─────────────────────────────────────────────
systemctl --user daemon-reload

systemctl --user enable --now myagent-telegram.service
systemctl --user enable --now myagent-dashboard.service
systemctl --user enable --now myagent-dashboard-reload.path
systemctl --user enable --now myagent-crawler.timer
systemctl --user enable --now myagent-digest.timer
systemctl --user enable --now myagent-backup.timer
systemctl --user enable --now myagent-photoscan.timer
systemctl --user enable --now myagent-drive-backup.timer
if "$PYTHON_BIN" -c 'import sys; sys.path.insert(0, "'"$PROJECT_ROOT"'/tools"); import disks; sys.exit(not disks.load_backup_config()["path"])'; then
    systemctl --user enable --now myagent-disk-backup.timer
else
    echo "[i] Backup 디스크가 설정되지 않아 사진 디스크 백업은 켜지 않았습니다 (config.json 의 photo_index.backup)"
fi

echo ""
# 로그인하지 않아도 부팅 시 서비스가 켜지도록 (실패해도 나머지 설정은 유지)
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "[!] 부팅 시 자동 시작을 켜지 못했습니다. 직접 실행하세요: sudo loginctl enable-linger $USER"
fi

echo "완료! 서비스가 등록되었으며 즉시 백그라운드에서 실행됩니다."
echo ""
echo "=== 등록된 서비스 상태 확인 ==="
echo "  systemctl --user status myagent-telegram"
echo "  systemctl --user status myagent-dashboard"
echo "  systemctl --user status myagent-dashboard-reload.path   # 코드 변경 시 자동 재시작"
echo "  systemctl --user status myagent-crawler.timer"
echo "  systemctl --user status myagent-digest.timer"
echo "  systemctl --user status myagent-backup.timer"
echo "  systemctl --user status myagent-photoscan.timer"
echo "  systemctl --user start myagent-photoscan     # 지금 바로 사진 스캔"
echo "  systemctl --user start myagent-crawler     # 지금 바로 전체 크롤링"
echo ""
echo "서비스를 중지/비활성화하려면:"
echo "  systemctl --user stop myagent-telegram"
echo "  systemctl --user disable myagent-telegram"
