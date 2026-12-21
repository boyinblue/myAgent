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

# rclone 로그 수준: 파일마다 한 줄씩 남기는 -v(INFO) 대신 오류·경고와 10분마다 한 줄 진행 요약만 남깁니다.
# (-v 로 돌리던 때 logs/gdrive_sync.log 가 500MB 까지 커짐. 자세히 보려면 GDRIVE_RCLONE_LOG_LEVEL=INFO)
RCLONE_LOG_ARGS=(--log-level "${GDRIVE_RCLONE_LOG_LEVEL:-NOTICE}" --stats 10m --stats-one-line --stats-log-level NOTICE)

# 아이폰 사진을 받는 동안에는 자동 동기화를 다음 주기로 미룹니다 (같은 Wi-Fi를 써서 사진 전송이 10배 가까이 느려짐).
#  - 터미널에서 직접 실행하거나 GDRIVE_SYNC_NOW=1 이면 미루지 않습니다.
#  - 전송이 오래 이어져도 백업이 끊기지 않게, 처음 미룬 뒤 UPLOAD_DEFER_MAX_MIN 분이 지나면 한 번 실행합니다.
UPLOAD_DEFER_MAX_MIN="${UPLOAD_DEFER_MAX_MIN:-360}"
UPLOAD_QUIET_MIN="${UPLOAD_QUIET_MIN:-5}"   # 마지막으로 사진이 들어온 지 이만큼 지나야 전송이 끝난 것으로 봄
DEFER_MARK="${PROJECT_ROOT}/.runtime/gdrive_deferred_since"
AUTO_RUN=1
if [[ -t 1 || "${GDRIVE_SYNC_NOW:-0}" == "1" ]]; then AUTO_RUN=0; fi

phone_upload_dir() {
  # config.json 의 저장 위치 (web-dashboard/phone_upload.py 와 같은 규칙)
  python3 - "${PROJECT_ROOT}/config.json" <<'PY' 2>/dev/null || true
import json, os, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
up = cfg.get("phone_upload") or {}
media = cfg.get("photo_index", {}).get("media", [])
medium = next((m for m in media if m.get("name") == up.get("medium")), media[0])
print(os.path.join(medium["path"], up.get("dir", "iPhone").strip("/") or "iPhone"))
PY
}

# 미뤄야 하면 0(참)
should_defer_for_upload() {
  [[ "$AUTO_RUN" == "1" ]] || return 1
  local dir recent
  dir="$(phone_upload_dir)"
  [[ -n "$dir" && -d "$dir" ]] || return 1
  recent="$(find "$dir" -cmin "-${UPLOAD_QUIET_MIN}" -print -quit 2>/dev/null || true)"
  [[ -n "$recent" ]] || return 1
  if [[ -e "$DEFER_MARK" ]]; then
    if [[ -n "$(find "$DEFER_MARK" -mmin "+${UPLOAD_DEFER_MAX_MIN}" 2>/dev/null)" ]]; then
      return 1
    fi
  else
    mkdir -p "$(dirname "$DEFER_MARK")"
    touch "$DEFER_MARK"
  fi
  return 0
}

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

if should_defer_for_upload; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] 아이폰 사진을 받는 중이라 동기화를 다음 주기로 미룹니다." >> "$LOG_FILE"
  exit 0
fi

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
  # 위의 bisync 가 도는 사이 사진 전송이 시작됐으면 큰 파일(DB)을 올리는 백업은 미룹니다.
  if should_defer_for_upload; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] 아이폰 사진을 받는 중이라 아카이브 백업을 다음 주기로 미룹니다."
    return 0
  fi
  rm -f "$DEFER_MARK"
  # 한 방향 백업이라 로컬에서 실수로 지워도 Drive의 _history에 남습니다.
  rclone sync "${LOCAL_PATH}/archive" "${ARCHIVE_REMOTE}/archive" \
    "${ARCHIVE_EXCLUDES[@]}" \
    --backup-dir "${HISTORY_DIR}/archive" \
    --fast-list "${RCLONE_LOG_ARGS[@]}"
  "$SCRIPT_DIR/prune_history.sh" || echo "[경고] _history 정리 실패"
  if [[ "$BACKUP_SECRET_ARCHIVE" == "1" && -d "${LOCAL_PATH}/archive_secret" ]]; then
    rclone sync "${LOCAL_PATH}/archive_secret" "${ARCHIVE_REMOTE}/archive_secret" \
      "${ARCHIVE_EXCLUDES[@]}" \
      --backup-dir "${HISTORY_DIR}/archive_secret" \
      --fast-list "${RCLONE_LOG_ARGS[@]}"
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
        "${RCLONE_LOG_ARGS[@]}" || echo "[!] bisync 실패 (아카이브 백업은 계속 진행)"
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
        --fast-list "${EXTRA_ARGS[@]}" "${RCLONE_LOG_ARGS[@]}"
      ;;
    copy)
      rclone copy "$REMOTE_PATH" "$LOCAL_PATH" "${EXCLUDES[@]}" --fast-list "${EXTRA_ARGS[@]}" "${RCLONE_LOG_ARGS[@]}"
      ;;
    sync)
      rclone sync "$REMOTE_PATH" "$LOCAL_PATH" "${EXCLUDES[@]}" --fast-list "${EXTRA_ARGS[@]}" "${RCLONE_LOG_ARGS[@]}"
      ;;
    *)
      echo "지원하지 않는 모드입니다: $MODE (bisync | archive-backup | push | copy | sync)" >&2
      exit 1
      ;;
  esac
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] 종료: mode=${MODE}"
} >> "$LOG_FILE" 2>&1
