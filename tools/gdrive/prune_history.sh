#!/usr/bin/env bash
# Drive 아카이브 백업의 _history/<YYYYMMDD-HHMMSS>/ 폴더 중 KEEP_DAYS(기본 14)일보다 오래된 것을 지웁니다.
# sync_gdrive.sh 의 아카이브 백업(--backup-dir)이 끝난 뒤 호출합니다.
#
# 사용법: tools/gdrive/prune_history.sh [--dry-run]
#   KEEP_DAYS=30 tools/gdrive/prune_history.sh     # 보관 기간 바꾸기
# 이름이 YYYYMMDD-HHMMSS 형식이 아닌 폴더는 건드리지 않습니다.
set -euo pipefail

HISTORY_REMOTE="${HISTORY_REMOTE:-gdrive:[Projects]/myAgent_archive/_history}"
KEEP_DAYS="${KEEP_DAYS:-14}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY_RUN=1 ;;
    -h|--help) sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "알 수 없는 옵션: $arg (--dry-run 만 지원)" >&2; exit 2 ;;
  esac
done

if ! [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]]; then
  echo "KEEP_DAYS 는 0 이상의 정수여야 합니다: $KEEP_DAYS" >&2
  exit 2
fi

ts() { date '+%Y-%m-%d %H:%M:%S'; }

# 이 시각보다 이른 폴더를 지웁니다. YYYYMMDD-HHMMSS 는 글자순 = 시간순이라 문자열로 비교합니다.
CUTOFF="$(date -d "-${KEEP_DAYS} days" '+%Y%m%d-%H%M%S')"

if ! DIRS="$(rclone lsf --dirs-only "$HISTORY_REMOTE")"; then
  echo "[$(ts)] _history 목록을 읽지 못했습니다: $HISTORY_REMOTE" >&2
  exit 1
fi

kept=0 removed=0 skipped=0 failed=0
while IFS= read -r dir; do
  [[ -z "$dir" ]] && continue
  name="${dir%/}"
  # 형식이 맞고 실제로 있는 날짜·시각인 폴더만 대상으로 삼습니다.
  if ! [[ "$name" =~ ^([0-9]{8})-([0-9]{2})([0-9]{2})([0-9]{2})$ ]] \
     || ! date -d "${BASH_REMATCH[1]} ${BASH_REMATCH[2]}:${BASH_REMATCH[3]}:${BASH_REMATCH[4]}" >/dev/null 2>&1; then
    echo "[건너뜀] $name (YYYYMMDD-HHMMSS 형식이 아님)"
    skipped=$((skipped + 1))
    continue
  fi
  if [[ "$name" < "$CUTOFF" ]]; then
    if (( DRY_RUN )); then
      echo "[삭제 예정] $name"
      removed=$((removed + 1))
    elif rclone purge "${HISTORY_REMOTE}/${name}"; then
      echo "[삭제] $name"
      removed=$((removed + 1))
    else
      echo "[실패] $name" >&2
      failed=$((failed + 1))
    fi
  else
    kept=$((kept + 1))
  fi
done <<< "$DIRS"

label=$([[ $DRY_RUN -eq 1 ]] && echo "삭제 예정" || echo "삭제")
echo "[$(ts)] _history 정리$([[ $DRY_RUN -eq 1 ]] && echo ' (dry-run)'): 기준 ${KEEP_DAYS}일 (${CUTOFF} 이전), ${label} ${removed}, 보관 ${kept}, 건너뜀 ${skipped}, 실패 ${failed}"
(( failed == 0 ))
