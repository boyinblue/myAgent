#!/bin/bash
# 라즈베리파이에 USB 로 연결한 아이폰의 사진·동영상(DCIM)을 새 파일만 골라 myAgent 사진 매체(SSD)로 복사합니다.
#   - 아이폰은 읽기만 합니다. 아이폰 안의 파일을 지우거나 바꾸지 않습니다.
#   - 이미 복사한 파일은 이름·크기(및 기록 파일)로 판단해 건너뛰고, 복사 중 끊긴 파일은 숨김 .part 로 받다가
#     끝까지 받은 뒤에만 본 이름으로 바꿉니다(사진 스캔은 .part 를 보지 않음).
#   - 설정은 환경 변수 → /etc/myagent-iphone-sync.conf(또는 --config) 순으로 읽으며 환경 변수가 우선합니다.
#   - udev 규칙(99-myagent-iphone-sync.rules)이 케이블을 꽂을 때 myagent-iphone-sync.service 로 자동 실행합니다.
#
# 사용법: iphone-usb-sync.sh [--dry-run] [--source DIR] [--config FILE] [--help]
# 종료 코드: 0 정상(또는 복사할 아이폰 없음) · 1 대상/복사 오류 · 2 설정·페어링(잠금/신뢰) 오류
set -euo pipefail
umask 022

usage() {
  cat <<EOF
사용법: $PROG [옵션]
  --dry-run, -n     복사하지 않고 복사할 파일만 보여 줍니다
  --source DIR      아이폰 마운트 없이 DIR 안의 DCIM 폴더에서 복사합니다 (수동 시험용)
  --config FILE     설정 파일 경로 (기본: \${MYAGENT_IPHONE_SYNC_CONF:-/etc/myagent-iphone-sync.conf})
  --help, -h        이 도움말

설정 항목은 myagent-iphone-sync.conf.example 참고. 환경 변수로 같은 이름을 주면 설정 파일보다 우선합니다.
EOF
}

PROG="$(basename "$0")"
SERVICE_TAG="myagent-iphone-sync"

# ---------------------------------------------------------------- 1. 명령행 인수 (설정을 읽기 전에 --config/--dry-run/--source 만 확인)
CLI_DRY_RUN=""
CLI_SOURCE_DIR=""
CLI_CONFIG=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run|-n) CLI_DRY_RUN=1 ;;
    --source)
      [ "$#" -ge 2 ] || { echo "--source 에는 경로가 필요합니다" >&2; exit 2; }
      CLI_SOURCE_DIR="$2"; shift ;;
    --source=*) CLI_SOURCE_DIR="${1#*=}" ;;
    --config)
      [ "$#" -ge 2 ] || { echo "--config 에는 파일 경로가 필요합니다" >&2; exit 2; }
      CLI_CONFIG="$2"; shift ;;
    --config=*) CLI_CONFIG="${1#*=}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "알 수 없는 옵션: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

CONF_FILE="${CLI_CONFIG:-${MYAGENT_IPHONE_SYNC_CONF:-/etc/myagent-iphone-sync.conf}}"
if [ -n "$CLI_CONFIG" ] && [ ! -r "$CONF_FILE" ]; then
  echo "설정 파일을 읽을 수 없습니다: $CONF_FILE" >&2
  exit 2
fi

# ---------------------------------------------------------------- 2. 설정 (기본값 → 설정 파일 → 환경 변수 → 명령행)
CONFIG_KEYS=(
  DEST_DIR REQUIRE_MOUNT DEST_MOUNT LAYOUT MOUNT_DIR STATE_FILE EXCLUDE_AAE
  DEVICE_WAIT_SECONDS LOCK_FILE LOG_FILE REPO_DIR RUN_INDEX INDEX_MEDIA INDEX_CMD
  DRY_RUN SOURCE_DIR
)
declare -A _ENV_KEEP=()
for _key in "${CONFIG_KEYS[@]}"; do
  # 환경 변수가 빈 값이라도 정해졌으면(예: DEST_MOUNT=) 설정 파일보다 우선합니다
  if [ "${!_key+x}" = "x" ]; then _ENV_KEEP["$_key"]="${!_key}"; fi
done
unset _key

# 기본값 (기계마다 다른 값은 넣지 않습니다 — /etc/myagent-iphone-sync.conf 에서 채웁니다)
DEST_DIR="/mnt/ssd/iPhone_USB"
REQUIRE_MOUNT=1
DEST_MOUNT=""
LAYOUT="dcim"
MOUNT_DIR=""
STATE_FILE=""
EXCLUDE_AAE=1
DEVICE_WAIT_SECONDS=30
LOCK_FILE="/tmp/myagent-iphone-sync.lock"
LOG_FILE=""
REPO_DIR=""
RUN_INDEX=1
INDEX_MEDIA=""
INDEX_CMD=""
DRY_RUN=0
SOURCE_DIR=""

if [ -r "$CONF_FILE" ]; then
  # shellcheck disable=SC1090
  . "$CONF_FILE"
fi

for _key in "${!_ENV_KEEP[@]}"; do
  printf -v "$_key" '%s' "${_ENV_KEEP[$_key]}"
done
unset _key _ENV_KEEP

if [ -n "$CLI_DRY_RUN" ]; then DRY_RUN=1; fi
if [ -n "$CLI_SOURCE_DIR" ]; then SOURCE_DIR="$CLI_SOURCE_DIR"; fi

bool01() {
  case "${1:-0}" in
    1|true|TRUE|yes|YES|on|ON) echo 1 ;;
    0|false|FALSE|no|NO|off|OFF|'') echo 0 ;;
    *) echo "" ;;
  esac
}
for _key in REQUIRE_MOUNT EXCLUDE_AAE RUN_INDEX DRY_RUN; do
  _val="$(bool01 "${!_key}")"
  if [ -z "$_val" ]; then echo "$_key 값이 올바르지 않습니다: ${!_key} (0 또는 1)" >&2; exit 2; fi
  printf -v "$_key" '%s' "$_val"
done
unset _key _val

case "${DEVICE_WAIT_SECONDS:-}" in
  ''|*[!0-9]*) echo "DEVICE_WAIT_SECONDS 는 0 이상의 정수여야 합니다: ${DEVICE_WAIT_SECONDS:-}" >&2; exit 2 ;;
esac
case "${LAYOUT:-}" in
  dcim|flat) ;;
  *) echo "LAYOUT 은 dcim 또는 flat 이어야 합니다: ${LAYOUT:-}" >&2; exit 2 ;;
esac
# ---- (설정 검증 끝)

# ---------------------------------------------------------------- 3. 로그
log() {
  local level="$1"; shift
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') [$level] $*"
  printf '%s\n' "$line"
  if [ -n "${LOG_FILE:-}" ]; then
    printf '%s\n' "$line" >> "$LOG_FILE" 2>/dev/null || true
  fi
  if command -v logger >/dev/null 2>&1; then
    logger -t "$SERVICE_TAG" -- "[$level] $*" 2>/dev/null || true
  fi
}
die() { local msg="$1" rc="${2:-1}"; log ERROR "$msg"; exit "$rc"; }

# ---------------------------------------------------------------- 4. 잠금 (udev 이벤트가 겹쳐도 한 번에 하나만)
if ! exec 9>"$LOCK_FILE"; then
  die "잠금 파일을 열 수 없습니다: $LOCK_FILE" 1
fi
if ! flock -n 9; then
  log INFO "이미 복사가 실행 중입니다 — 이번 실행은 건너뜁니다 ($LOCK_FILE)"
  exit 0
fi

# ---------------------------------------------------------------- 5. 정리(항상 마운트 해제·임시 파일 삭제)
MOUNTED_DIR=""
MOUNT_TEMP_CREATED=0
CURRENT_TMP=""

unmount_dir() {
  local mnt="${1:-}" i
  [ -n "$mnt" ] || return 0
  if mountpoint -q "$mnt" 2>/dev/null; then
    for i in 1 2 3; do
      if command -v fusermount3 >/dev/null 2>&1 && fusermount3 -u "$mnt" 2>/dev/null; then break; fi
      if command -v fusermount >/dev/null 2>&1 && fusermount -u "$mnt" 2>/dev/null; then break; fi
      if umount "$mnt" 2>/dev/null; then break; fi
      sleep 1
    done
    if mountpoint -q "$mnt" 2>/dev/null; then
      log WARN "마운트를 정상으로 풀지 못해 지연 해제를 시도합니다: $mnt"
      umount -l "$mnt" 2>/dev/null || true
    fi
  fi
  return 0
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [ -n "${CURRENT_TMP:-}" ]; then
    rm -f -- "$CURRENT_TMP" 2>/dev/null || true
    CURRENT_TMP=""
  fi
  if [ -n "${MOUNTED_DIR:-}" ]; then
    unmount_dir "$MOUNTED_DIR"
    if [ "${MOUNT_TEMP_CREATED:-0}" = "1" ]; then
      rmdir "$MOUNTED_DIR" 2>/dev/null || true
    fi
    MOUNTED_DIR=""
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ---------------------------------------------------------------- 6. 대상 확인 (SSD 미마운트면 SD카드에 채우지 않도록 중단)
check_dest() {
  if [ -z "${DEST_DIR:-}" ]; then die "DEST_DIR 이 비어 있습니다" 2; fi
  case "$DEST_DIR" in
    /*) ;;
    *) die "DEST_DIR 은 절대 경로여야 합니다: $DEST_DIR" 2 ;;
  esac

  if [ "$REQUIRE_MOUNT" = "1" ]; then
    local target="" probe="$DEST_DIR" fstype=""
    if [ -n "${DEST_MOUNT:-}" ]; then
      if ! mountpoint -q "$DEST_MOUNT" 2>/dev/null; then
        die "대상 디스크가 마운트되어 있지 않습니다 (DEST_MOUNT=$DEST_MOUNT). SD카드에 복사하지 않도록 중단합니다." 1
      fi
      if command -v findmnt >/dev/null 2>&1; then
        fstype="$(findmnt -n -o FSTYPE -T "$DEST_MOUNT" 2>/dev/null | head -n 1 || true)"
        if [ "$fstype" = "autofs" ]; then
          # x-systemd.automount 같은 자동 마운트 지점이면 한 번 접근해 실제 디스크 마운트를 깨웁니다
          ls "$DEST_MOUNT" >/dev/null 2>&1 || true
          sleep 1
          fstype="$(findmnt -n -o FSTYPE -T "$DEST_MOUNT" 2>/dev/null | head -n 1 || true)"
          if [ "$fstype" = "autofs" ]; then
            die "대상 디스크가 마운트되어 있지 않습니다 (DEST_MOUNT=$DEST_MOUNT, 자동 마운트 대기 중). SD카드에 복사하지 않도록 중단합니다." 1
          fi
        fi
      fi
    else
      while [ ! -e "$probe" ] && [ "$probe" != "/" ]; do probe="$(dirname "$probe")"; done
      if command -v findmnt >/dev/null 2>&1; then
        target="$(findmnt -n -o TARGET -T "$probe" 2>/dev/null | head -n 1 || true)"
        fstype="$(findmnt -n -o FSTYPE -T "$probe" 2>/dev/null | head -n 1 || true)"
        if [ "$fstype" = "autofs" ]; then
          ls "$probe" >/dev/null 2>&1 || true
          sleep 1
          target="$(findmnt -n -o TARGET -T "$probe" 2>/dev/null | head -n 1 || true)"
          fstype="$(findmnt -n -o FSTYPE -T "$probe" 2>/dev/null | head -n 1 || true)"
        fi
        if [ "$fstype" = "autofs" ]; then target=""; fi
      else
        local p="$probe"
        while [ "$p" != "/" ] && [ -n "$p" ]; do
          if mountpoint -q "$p" 2>/dev/null; then target="$p"; break; fi
          p="$(dirname "$p")"
        done
      fi
      if [ -z "$target" ] || [ "$target" = "/" ]; then
        die "대상 디스크가 마운트되어 있지 않습니다 ($DEST_DIR). SD카드에 복사하지 않도록 중단합니다. (REQUIRE_MOUNT=1)" 1
      fi
      log INFO "대상 마운트 확인: $probe → $target${fstype:+ ($fstype)}"
    fi
  fi

  if [ "$DRY_RUN" != "1" ]; then
    if ! mkdir -p -- "$DEST_DIR"; then
      die "대상 폴더를 만들 수 없습니다: $DEST_DIR" 1
    fi
  fi
}

# ---------------------------------------------------------------- 7. 복사 (마운트된 아이폰 루트 하나에서 DCIM 을 읽어 새 파일만 복사)
RESULT_NEW=0
RESULT_SKIPPED=0
RESULT_EXCLUDED=0
RESULT_FAILED=0
RESULT_BYTES=0

sync_from_root() {
  local root="$1"
  local dcim="$root/DCIM"
  RESULT_NEW=0; RESULT_SKIPPED=0; RESULT_EXCLUDED=0; RESULT_FAILED=0; RESULT_BYTES=0

  if [ ! -d "$dcim" ]; then
    log WARN "DCIM 폴더를 볼 수 없습니다 (아이폰 잠금 상태이거나 사진이 없을 수 있음): $dcim"
    RESULT_FAILED=1
    return 1
  fi

  local state="${STATE_FILE:-$DEST_DIR/.iphone-usb-sync.state}"
  local -A STATE_SIZE=() STATE_DEST=()
  if [ -r "$state" ]; then
    local srel ssize sdest stime
    while IFS=$'\t' read -r srel ssize sdest stime; do
      [ -n "${srel:-}" ] || continue
      STATE_SIZE["$srel"]="$ssize"
      STATE_DEST["$srel"]="${sdest:-}"
    done < "$state" || true
    log INFO "이미 복사한 기록: $state (${#STATE_SIZE[@]}개)"
  fi

  local new=0 skipped=0 excluded=0 failed=0 bytes=0 fail_streak=0
  local src rel base size rel_dir dest_dir dest dest_rel candidate dsize ext stem n
  local skip_existing state_prev copied_at tmp tsize

  while IFS= read -r -d '' src; do
    base="${src##*/}"
    rel="${src#"$dcim"/}"

    # 숨김 파일(.DS_Store 등)과 AppleDouble(._*) 은 복사하지 않습니다
    case "$base" in
      .*|._*) excluded=$((excluded + 1)); continue ;;
    esac
    if [ "$EXCLUDE_AAE" = "1" ]; then
      case "${base,,}" in
        *.aae) excluded=$((excluded + 1)); continue ;;
      esac
    fi

    size="$(stat -c '%s' -- "$src" 2>/dev/null || true)"
    if [ -z "$size" ]; then
      log WARN "원본을 읽을 수 없습니다: DCIM/$rel (아이폰 연결·잠금 확인)"
      failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
      if [ "$fail_streak" -ge 3 ]; then
        log ERROR "연속 실패로 중단합니다 (아이폰 연결이 끊긴 것 같습니다)"
        break
      fi
      continue
    fi

    # 저장 위치
    if [ "$LAYOUT" = "flat" ]; then
      dest_dir="$DEST_DIR"
      dest="$DEST_DIR/$base"
    else
      rel_dir=""
      case "$rel" in */*) rel_dir="${rel%/*}" ;; esac
      if [ -n "$rel_dir" ]; then dest_dir="$DEST_DIR/DCIM/$rel_dir"; else dest_dir="$DEST_DIR/DCIM"; fi
      dest="$dest_dir/$base"
    fi

    # 1) 기록 파일에 같은 원본·크기로 적혀 있고 그 대상이 그대로 있으면 바로 건너뜀
    if [ -n "${STATE_SIZE["$rel"]:-}" ] && [ "${STATE_SIZE["$rel"]}" = "$size" ]; then
      state_prev="${STATE_DEST["$rel"]:-}"
      if [ -n "$state_prev" ] && [ -f "$DEST_DIR/$state_prev" ]; then
        dsize="$(stat -c '%s' -- "$DEST_DIR/$state_prev" 2>/dev/null || true)"
        if [ "$dsize" = "$size" ]; then
          skipped=$((skipped + 1))
          continue
        fi
      fi
    fi

    # 2) 대상 자리에 같은 크기의 파일이 이미 있으면 건너뜀.
    #    이름은 같은데 크기가 다르면 기존 백업을 덮지 않고 IMG_0001.1.HEIC 처럼 새 이름으로 저장.
    candidate="$dest"
    skip_existing=0
    n=1
    while [ -e "$candidate" ] || [ -L "$candidate" ]; do
      dsize="$(stat -c '%s' -- "$candidate" 2>/dev/null || true)"
      if [ "$dsize" = "$size" ]; then
        skip_existing=1
        break
      fi
      ext="${base##*.}"; stem="${base%.*}"
      if [ "$ext" = "$base" ]; then candidate="$dest_dir/${stem}.${n}"; else candidate="$dest_dir/${stem}.${n}.${ext}"; fi
      n=$((n + 1))
      if [ "$n" -gt 99 ]; then
        log WARN "같은 이름 파일이 너무 많아 건너뜁니다: DCIM/$rel"
        failed=$((failed + 1)); candidate=""
        break
      fi
    done
    if [ "$skip_existing" = "1" ]; then
      skipped=$((skipped + 1))
      continue
    fi
    if [ -z "$candidate" ]; then
      fail_streak=$((fail_streak + 1))
      continue
    fi
    dest="$candidate"
    dest_rel="${dest#"$DEST_DIR"/}"

    if [ "$DRY_RUN" = "1" ]; then
      log INFO "[dry-run] 복사 예정: DCIM/$rel → $dest_rel ($size bytes)"
      new=$((new + 1)); bytes=$((bytes + size))
      continue
    fi

    if ! mkdir -p -- "$dest_dir"; then
      log WARN "폴더를 만들지 못했습니다: $dest_dir"
      failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
      if [ "$fail_streak" -ge 3 ]; then log ERROR "연속 실패로 중단합니다"; break; fi
      continue
    fi

    # 숨김 .part 로 끝까지 받은 뒤에만 본 이름으로 rename (사진 스캔은 .part 확장자를 무시)
    tmp="$dest_dir/.${dest##*/}.part"
    CURRENT_TMP="$tmp"
    rm -f -- "$tmp" 2>/dev/null || true
    if ! cp -p -- "$src" "$tmp" 2>/dev/null; then
      log WARN "복사 실패: DCIM/$rel (아이폰 연결 확인)"
      rm -f -- "$tmp" 2>/dev/null || true
      CURRENT_TMP=""
      failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
      if [ "$fail_streak" -ge 3 ]; then
        log ERROR "연속 실패로 중단합니다 (아이폰 연결이 끊긴 것 같습니다)"
        break
      fi
      continue
    fi
    tsize="$(stat -c '%s' -- "$tmp" 2>/dev/null || true)"
    if [ "$tsize" != "$size" ]; then
      log WARN "복사된 크기가 원본과 다릅니다: DCIM/$rel ($tsize != $size)"
      rm -f -- "$tmp" 2>/dev/null || true
      CURRENT_TMP=""
      failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
      if [ "$fail_streak" -ge 3 ]; then log ERROR "연속 실패로 중단합니다"; break; fi
      continue
    fi
    if ! mv -f -- "$tmp" "$dest"; then
      log WARN "파일 이름을 바꾸지 못했습니다: $dest"
      rm -f -- "$tmp" 2>/dev/null || true
      CURRENT_TMP=""
      failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
      continue
    fi
    CURRENT_TMP=""
    fail_streak=0
    new=$((new + 1)); bytes=$((bytes + size))
    log INFO "복사: DCIM/$rel → $dest_rel ($size bytes)"

    copied_at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
    if ! printf '%s\t%s\t%s\t%s\n' "$rel" "$size" "$dest_rel" "$copied_at" >> "$state" 2>/dev/null; then
      log WARN "기록 파일에 쓰지 못했습니다: $state"
    fi
    STATE_SIZE["$rel"]="$size"
    STATE_DEST["$rel"]="$dest_rel"
  done < <(find "$dcim" -type f -print0 2>/dev/null | sort -z)

  RESULT_NEW=$new; RESULT_SKIPPED=$skipped; RESULT_EXCLUDED=$excluded
  RESULT_FAILED=$failed; RESULT_BYTES=$bytes
  log INFO "복사 결과: 새 파일 ${new}개 (${bytes} bytes), 이미 있음 ${skipped}개, 제외 ${excluded}개, 실패 ${failed}개"
  if [ "$failed" -eq 0 ]; then return 0; else return 1; fi
}

# ---------------------------------------------------------------- 8. 사진 인덱스 (새 파일이 있을 때만, 실패해도 복사는 성공)
run_index() {
  local new_total="${RESULT_NEW:-0}"
  if [ "$new_total" -le 0 ]; then return 0; fi
  if [ "$RUN_INDEX" != "1" ]; then
    log INFO "사진 인덱스 자동 실행이 꺼져 있습니다 (RUN_INDEX=0)"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    log INFO "[dry-run] 새 파일 ${new_total}개 — 실제 실행이면 사진 인덱스를 실행합니다"
    return 0
  fi
  if [ -n "${INDEX_CMD:-}" ]; then
    log INFO "사진 인덱스 실행 (INDEX_CMD): $INDEX_CMD"
    if NEW_FILES="$new_total" DEST_DIR="$DEST_DIR" bash -c "$INDEX_CMD" 9>&-; then
      log INFO "사진 인덱스 완료"
    else
      log WARN "사진 인덱스 실행 실패 — 복사는 끝났습니다 (다음 스캔 때 반영됩니다)"
    fi
    return 0
  fi
  if [ -z "${REPO_DIR:-}" ] || [ ! -f "$REPO_DIR/tools/photo_index.py" ]; then
    log WARN "REPO_DIR 에 tools/photo_index.py 가 없어 사진 인덱스를 건너뜁니다 (REPO_DIR='${REPO_DIR:-}')"
    return 0
  fi
  local py="$REPO_DIR/.venv/bin/python"
  if [ ! -x "$py" ]; then py="python3"; fi
  local args=(scan)
  if [ -n "${INDEX_MEDIA:-}" ]; then args+=(--media "$INDEX_MEDIA"); fi
  log INFO "사진 인덱스 실행: ${py} tools/photo_index.py ${args[*]} (새 파일 ${new_total}개)"
  if ( cd "$REPO_DIR" && "$py" "$REPO_DIR/tools/photo_index.py" "${args[@]}" ) 9>&-; then
    log INFO "사진 인덱스 완료"
  else
    log WARN "사진 인덱스 실행 실패 — 복사는 끝났습니다 (대시보드에서 다시 스캔할 수 있습니다)"
  fi
  return 0
}

# ---------------------------------------------------------------- 9. 아이폰 연결 (usbmuxd 대기 → 신뢰 확인 → ifuse 마운트)
collect_udids() {
  { idevice_id -l 2>/dev/null || true; } | tr -d '\r' | sed '/^[[:space:]]*$/d'
}

wait_for_udids() {
  local deadline=$((SECONDS + DEVICE_WAIT_SECONDS)) out=""
  while :; do
    out="$(collect_udids || true)"
    if [ -n "$out" ]; then printf '%s\n' "$out"; return 0; fi
    if [ "$SECONDS" -ge "$deadline" ]; then return 1; fi
    sleep 1
  done
}

LAST_PAIR_ERROR=""
validate_device() {
  local udid="$1" deadline=$((SECONDS + DEVICE_WAIT_SECONDS)) err=""
  while :; do
    if err="$(idevicepair -u "$udid" validate 2>&1)"; then
      LAST_PAIR_ERROR=""
      return 0
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then break; fi
    sleep 2
  done
  LAST_PAIR_ERROR="$(printf '%s' "$err" | tr '\n' ' ' | cut -c 1-300)"
  return 1
}

mount_iphone() {
  local udid="$1" mnt="" err=""
  if [ -n "${MOUNT_DIR:-}" ]; then
    mnt="$MOUNT_DIR"
    if mountpoint -q "$mnt" 2>/dev/null; then
      log WARN "이전에 남은 마운트를 먼저 해제합니다: $mnt"
      unmount_dir "$mnt"
    fi
    if ! mkdir -p -- "$mnt"; then
      log ERROR "마운트 폴더를 만들지 못했습니다: $mnt"
      return 1
    fi
    MOUNT_TEMP_CREATED=0
  else
    mnt="$(mktemp -d "${TMPDIR:-/tmp}/myagent-iphone.XXXXXX")"
    MOUNT_TEMP_CREATED=1
  fi
  MOUNTED_DIR="$mnt"

  if ! err="$(ifuse -u "$udid" "$mnt" 2>&1 9>&-)"; then
    log ERROR "ifuse 로 아이폰을 마운트하지 못했습니다: $(printf '%s' "$err" | tr '\n' ' ' | cut -c 1-300)"
    log ERROR "  아이폰 잠금을 해제했는지, '이 컴퓨터 신뢰'를 눌렀는지 확인해 주세요."
    unmount_dir "$mnt"
    if [ "$MOUNT_TEMP_CREATED" = "1" ]; then rmdir "$mnt" 2>/dev/null || true; fi
    MOUNTED_DIR=""; MOUNT_TEMP_CREATED=0
    return 1
  fi
  if [ ! -d "$mnt/DCIM" ]; then
    log ERROR "마운트는 됐지만 DCIM 폴더를 볼 수 없습니다 ($mnt). 아이폰 잠금을 해제했는지 확인해 주세요."
    unmount_dir "$mnt"
    if [ "$MOUNT_TEMP_CREATED" = "1" ]; then rmdir "$mnt" 2>/dev/null || true; fi
    MOUNTED_DIR=""; MOUNT_TEMP_CREATED=0
    return 1
  fi
  log INFO "아이폰 마운트 완료: $mnt"
  return 0
}

# ---------------------------------------------------------------- 10. 실행
main() {
  log INFO "시작 (DEST_DIR=$DEST_DIR, LAYOUT=$LAYOUT, DRY_RUN=$DRY_RUN)"
  check_dest

  # (A) --source: 마운트 없이 로컬 폴더의 DCIM 으로 복사 로직만 시험
  if [ -n "${SOURCE_DIR:-}" ]; then
    if [ ! -d "$SOURCE_DIR" ]; then die "--source 경로가 없습니다: $SOURCE_DIR" 2; fi
    log INFO "수동/시험 모드: 마운트 없이 $SOURCE_DIR 에서 복사합니다"
    local rc=0
    sync_from_root "$SOURCE_DIR" || rc=$?
    run_index
    exit "$rc"
  fi

  # (B) 실제 아이폰: 필요한 도구 확인
  local tool missing=()
  for tool in idevice_id idevicepair ifuse; do
    if ! command -v "$tool" >/dev/null 2>&1; then missing+=("$tool"); fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    die "필요한 도구가 없습니다 (${missing[*]}): sudo apt-get install -y usbmuxd libimobiledevice-utils ifuse" 1
  fi

  local udids=""
  if ! udids="$(wait_for_udids)"; then
    log INFO "usbmuxd 에 보이는 iOS 기기가 없습니다 (${DEVICE_WAIT_SECONDS}초 기다림) — AirPods·키보드 같은 다른 Apple USB 기기일 수 있습니다"
    exit 0
  fi

  local total_new=0 total_failed=0 total_rc=0 udid brc mnt
  while IFS= read -r udid; do
    [ -n "$udid" ] || continue
    log INFO "아이폰 감지: $udid"

    if ! validate_device "$udid"; then
      log ERROR "아이폰($udid)을(를) 사용할 수 없습니다 — 잠금을 해제하고 '이 컴퓨터 신뢰'를 눌러 주세요."
      log ERROR "  · 처음 연결이라면 먼저 페어링: idevicepair -u $udid pair  (그다음 폰 화면에서 '신뢰')"
      log ERROR "  · 응답: ${LAST_PAIR_ERROR:-없음}"
      total_rc=2
      continue
    fi

    if ! mount_iphone "$udid"; then
      if [ "$total_rc" -eq 0 ]; then total_rc=1; fi
      continue
    fi
    mnt="$MOUNTED_DIR"
    brc=0
    sync_from_root "$mnt" || brc=$?
    total_new=$((total_new + RESULT_NEW))
    total_failed=$((total_failed + RESULT_FAILED))
    if [ "$brc" -ne 0 ] && [ "$total_rc" -eq 0 ]; then total_rc=$brc; fi

    unmount_dir "$mnt"
    if [ "$MOUNT_TEMP_CREATED" = "1" ]; then rmdir "$mnt" 2>/dev/null || true; fi
    MOUNTED_DIR=""
    MOUNT_TEMP_CREATED=0
  done <<< "$udids"

  RESULT_NEW=$total_new
  run_index

  if [ "$total_failed" -gt 0 ]; then
    log WARN "일부 파일을 복사하지 못했습니다 (실패 ${total_failed}개) — 다음 연결 때 다시 시도합니다"
  fi
  exit "$total_rc"
}

main "$@"
