#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

LOCK_FILE="/tmp/myagent_gdrive_sync.lock"
LOG_FILE="${PROJECT_ROOT}/logs/gdrive_sync.log"
mkdir -p "${PROJECT_ROOT}/logs"

MODE="${1:-bisync}"
shift || true
EXTRA_ARGS=("$@")

if [[ -e "$LOCK_FILE" ]]; then
  LOCK_PID="$(cat "$LOCK_FILE" 2>/dev/null || true)"
  if [[ -n "$LOCK_PID" ]] && kill -0 "$LOCK_PID" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] 이미 다른 gdrive 동기화 작업이 실행 중입니다. (PID: $LOCK_PID)"
    echo "--- 관련 프로세스 (ps aux) ---"
    ps aux | grep -E "sync_gdrive|sync_all|rclone" | grep -v grep || true
    echo "--- 최근 로그 (tail -n 10) ---"
    tail -n 10 "$LOG_FILE" 2>/dev/null || echo "로그 파일이 없습니다."
    exit 0
  else
    rm -f "$LOCK_FILE"
  fi
fi

echo "$$" > "$LOCK_FILE"
trap 'rm -f "$LOCK_FILE"' EXIT

LOCAL_PATH="$PROJECT_ROOT"
REMOTE_PATH="gdrive:[Projects]/myAgent"

EXCLUDES=(
  --exclude "credentials/**"
  --exclude ".credentials/**"
  --exclude "logs/**"
  --exclude ".logs/**"
  --exclude ".db/**"
  --exclude ".runtime/**"
  --exclude ".venv/**"
  --exclude "venv/**"
  --exclude ".git/**"
  --exclude "**/__pycache__/**"
  --exclude "*.pyc"
  --exclude "*.pyo"
  --exclude "*.bak.*"
  --exclude ".env*"
  --exclude "*credential*.json"
  --exclude "*token*.json"
  --exclude "client_secret*.json"
  --exclude "service_account*.json"
  --exclude "*.log"
  --exclude "*.jsonl"
  --exclude "*.db"
  --exclude "*.db-wal"
  --exclude "*.db-shm"
  --exclude "*.db-journal"
  --exclude "*.sqlite"
  --exclude "*.sqlite3"
  --exclude ".DS_Store"
  --exclude "Thumbs.db"
  --exclude "*.swp"
  --exclude "*.swo"
  --exclude "*~"
  --exclude "*.tmp"
  --exclude "*.temp"
  --exclude ".pytest_cache/**"
  --exclude ".ruff_cache/**"
  --exclude ".mypy_cache/**"
  --exclude ".cache/**"
  --exclude ".vscode/**"
  --exclude ".vscode-server/**"
  --exclude ".codex/**"
  --exclude "actions-runner/**"
  --exclude "node_modules/**"
  # 아카이브는 bisync 대상이 아닙니다. 아래 archive-backup(한 방향 백업)이 담당합니다.
  --exclude "archive/**"
  --exclude "archive_secret/**"
  --exclude "temp/**"
)

# 아카이브 백업: 로컬 → Drive 한 방향. 바뀌거나 지워진 파일은 _history/<시각>/ 으로 옮겨 보관합니다.
ARCHIVE_REMOTE="gdrive:[Projects]/myAgent_archive"
HISTORY_DIR="${ARCHIVE_REMOTE}/_history/$(date '+%Y%m%d-%H%M%S')"
ARCHIVE_EXCLUDES=(
  --exclude "*.db-wal"
  --exclude "*.db-shm"
  --exclude "*.db-journal"
  --exclude ".DS_Store"
)
# 비공개 글(archive_secret)까지 Drive에 백업하려면 1로 바꾸세요.
BACKUP_SECRET_ARCHIVE="${BACKUP_SECRET_ARCHIVE:-0}"
# 사진(archive/assets, 수 GB 가능)까지 Drive에 백업하려면 1로 바꾸세요. Drive 용량을 먼저 확인하세요.
BACKUP_ARCHIVE_IMAGES="${BACKUP_ARCHIVE_IMAGES:-0}"
if [[ "$BACKUP_ARCHIVE_IMAGES" != "1" ]]; then
  ARCHIVE_EXCLUDES+=(--exclude "assets/**")
fi

run_archive_backup() {
  # 크롤러가 쓰는 중이면 다음 주기로 미룹니다.
  local crawler_lock="${LOCAL_PATH}/.runtime/crawler.lock"
  if [[ -f "$crawler_lock" ]] && command -v flock >/dev/null 2>&1 && ! flock -n "$crawler_lock" true; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] 크롤러 실행 중이라 아카이브 백업을 다음 주기로 미룹니다."
    return 0
  fi
  # 한 방향 백업이라 로컬에서 실수로 지워도 Drive의 _history에 남습니다.
  rclone sync "${LOCAL_PATH}/archive" "${ARCHIVE_REMOTE}/archive" \
    "${ARCHIVE_EXCLUDES[@]}" \
    --backup-dir "${HISTORY_DIR}/archive" \
    --fast-list -v
  "$SCRIPT_DIR/prune_history.sh" || echo "[경고] _history 정리 실패"
  if [[ "$BACKUP_SECRET_ARCHIVE" == "1" && -d "${LOCAL_PATH}/archive_secret" ]]; then
    rclone sync "${LOCAL_PATH}/archive_secret" "${ARCHIVE_REMOTE}/archive_secret" \
      "${ARCHIVE_EXCLUDES[@]}" \
      --backup-dir "${HISTORY_DIR}/archive_secret" \
      --fast-list -v
  fi
}

{
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] 시작: mode=${MODE}, local=${LOCAL_PATH}, remote=${REMOTE_PATH}"
  case "$MODE" in
    bisync)
      rclone bisync "$LOCAL_PATH" "$REMOTE_PATH" \
        "${EXCLUDES[@]}" \
        --conflict-resolve newer \
        --create-empty-src-dirs \
        --max-delete 10 \
        --fast-list \
        "${EXTRA_ARGS[@]}" \
        -v || echo "[!] bisync 실패 (아카이브 백업은 계속 진행)"
      run_archive_backup
      ;;
    archive-backup)
      run_archive_backup
      ;;
    push)
      # 로컬을 기준으로 Drive를 맞춥니다 (인증 복구 후 bisync --resync 전에 1회 실행).
      # Drive에서 바뀌거나 지워질 파일은 _history로 옮겨 보관합니다.
      rclone sync "$LOCAL_PATH" "$REMOTE_PATH" "${EXCLUDES[@]}" \
        --backup-dir "gdrive:[Projects]/myAgent_history/$(date '+%Y%m%d-%H%M%S')" \
        --fast-list "${EXTRA_ARGS[@]}" -v
      ;;
    copy)
      rclone copy "$REMOTE_PATH" "$LOCAL_PATH" "${EXCLUDES[@]}" --fast-list "${EXTRA_ARGS[@]}" -v
      ;;
    sync)
      rclone sync "$REMOTE_PATH" "$LOCAL_PATH" "${EXCLUDES[@]}" --fast-list "${EXTRA_ARGS[@]}" -v
      ;;
    *)
      echo "지원하지 않는 모드입니다: $MODE (bisync | archive-backup | push | copy | sync)" >&2
      exit 1
      ;;
  esac
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] 종료: mode=${MODE}"
} >> "$LOG_FILE" 2>&1
