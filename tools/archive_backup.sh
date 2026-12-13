#!/usr/bin/env bash
# 아카이브 일일 스냅샷 백업 (archive/, archive_secret/)
#
#   tools/archive_backup.sh              # 지금 스냅샷 1개 만들기
#   KEEP_DAYS=30 tools/archive_backup.sh # 보관 기간 변경 (기본 14일)
#
# - 저장 위치: ~/backups/myAgent/<YYYYmmdd-HHMMSS>/  (MYAGENT_BACKUP_ROOT로 변경 가능)
# - 바뀌지 않은 파일은 이전 스냅샷과 하드링크로 공유하므로 매일 받아도 용량이 거의 늘지 않습니다.
# - DB는 sqlite 백업 API로 일관된 사본을 만듭니다.
# - 크롤러가 실행 중이면 끝날 때까지 기다립니다(최대 2시간).
#
# 복구 예: rsync -a ~/backups/myAgent/<스냅샷>/archive/ ~/project/myAgent/archive/
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKUP_ROOT="${MYAGENT_BACKUP_ROOT:-$HOME/backups/myAgent}"
KEEP_DAYS="${KEEP_DAYS:-14}"
STAMP="$(date '+%Y%m%d-%H%M%S')"
DEST="$BACKUP_ROOT/$STAMP"
LATEST="$BACKUP_ROOT/latest"
PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="python3"

mkdir -p "$BACKUP_ROOT" "$PROJECT_ROOT/.runtime"

# 크롤러와 같은 잠금 (>> 로 열어 크롤러가 적어 둔 실행 정보를 지우지 않음)
exec 9>>"$PROJECT_ROOT/.runtime/crawler.lock"
if ! flock -w 7200 9; then
  echo "[!] 크롤러가 2시간 넘게 실행 중이라 백업을 건너뜁니다."
  exit 1
fi

echo "[*] 스냅샷 생성: $DEST"
for dir in archive archive_secret; do
  src="$PROJECT_ROOT/$dir"
  [[ -d "$src" ]] || continue
  mkdir -p "$DEST/$dir"
  link_args=()
  [[ -d "$LATEST/$dir" ]] && link_args=(--link-dest "$LATEST/$dir")
  rsync -a "${link_args[@]}" \
    --exclude '*.db' --exclude '*.db-wal' --exclude '*.db-shm' --exclude '*.db-journal' \
    "$src/" "$DEST/$dir/"
  for db in "$src"/*.db; do
    [[ -f "$db" ]] || continue
    "$PYTHON_BIN" - "$db" "$DEST/$dir/$(basename "$db")" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
  done
done

ln -sfn "$DEST" "$LATEST"
echo "[+] 완료: $(du -sh "$DEST" 2>/dev/null | cut -f1) (하드링크 포함 표시 크기)"

# 오래된 스냅샷 정리
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime +"$KEEP_DAYS" -print -exec rm -rf {} +
