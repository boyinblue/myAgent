#!/bin/bash
# 라즈베리파이에 USB 로 연결한 아이폰의 사진·동영상(DCIM)을 새 파일만 골라 myAgent 사진 매체(SSD)로 복사합니다.
#   - 아이폰은 읽기만 합니다. 아이폰 안의 파일을 지우거나 바꾸지 않습니다.
#   - 이미 복사한 파일은 이름·크기(및 기록 파일)로 판단해 건너뛰고, 복사 중 끊긴 파일은 숨김 .part 로 받다가
#     끝까지 받은 뒤에만 본 이름으로 바꿉니다(사진 스캔은 .part 를 보지 않음).
#   - 저장 위치는 <DEST_DIR>/<YY년도>/<YYYYMM>/<파일명> (촬영일 EXIF 우선·없으면 mtime, 예: Pictures/26년도/202612/).
#     Wi-Fi 업로드(아이폰 앱)와 같은 사진 폴더 규칙이고, 같은 이름이 이미 있으면 덮어쓰지 않습니다
#     (내용이 같으면 건너뜀, 다르면 _2 … 를 붙임).
#   - ifuse 는 -s(단일 스레드 FUSE)로 마운트하고, 복사한 .part 는 256 KiB 블록 중복(비-0)을 검사해
#     손상이 보이면 버리고 COPY_ATTEMPTS 번까지 다시 받습니다 (정상 파일만 본 이름으로 rename).
#   - 사진 인덱스 DB(photo_index.db)의 photos.sha256 · photo_files 행 전체 · phone_uploads.sha256(앱 업로드
#     원본 해시) · photo_trash.sha256(정리함으로 옮긴 사진)을 읽기 전용으로 한 번 읽어 두고, 새 파일의 SHA-256 이
#     이미 있으면(Pictures 등에 이미 있는 사진) 복사본을 버리고 건너뜁니다 (DEDUPE_INDEX_DB=1 기본).
#     이번 실행에서 복사한 해시는 메모리(KNOWN_SHA)에 더해 같은 배치 안의 같은 내용도 한 번만 복사합니다.
#     DB·python3·sqlite3 를 쓸 수 없으면 한 번 알리고 평소처럼 복사합니다.
#   - 설정은 환경 변수 → /etc/myagent-iphone-sync.conf(또는 --config) 순으로 읽으며 환경 변수가 우선합니다.
#   - udev 규칙(99-myagent-iphone-sync.rules)이 케이블을 꽂을 때 myagent-iphone-sync.service 로 자동 실행합니다.
#   - 기기마다 UDID 로 구분해 대시보드가 관리하는 기기 등록부(DEVICES_FILE)의 별칭·하위 폴더·자동 복사 설정을 따르고,
#     이미 복사한 기록만 기기별 파일(<DEST_DIR>/.iphone-usb-sync.<하위 폴더>.state)로 둡니다.
#     진행 상황은 STATUS_FILE 에 JSON 으로 원자적(임시 파일 → rename)으로 기록해 대시보드·Porter 가 읽습니다.
#
# 사용법: iphone-usb-sync.sh [--dry-run] [--source DIR] [--udid UDID] [--config FILE] [--help]
# 종료 코드: 0 정상(또는 복사할 아이폰 없음) · 1 대상/복사 오류 · 2 설정·페어링(잠금/신뢰) 오류
set -euo pipefail
umask 022

usage() {
  cat <<EOF
사용법: $PROG [옵션]
  --dry-run, -n     복사하지 않고 복사할 파일만 보여 줍니다
  --source DIR      아이폰 마운트 없이 DIR 안의 DCIM 폴더에서 복사합니다 (수동 시험용)
  --udid UDID       연결된 기기 중 이 UDID 의 아이폰만 복사합니다 (생략하면 연결된 모든 기기)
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
CLI_UDID=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run|-n) CLI_DRY_RUN=1 ;;
    --source)
      [ "$#" -ge 2 ] || { echo "--source 에는 경로가 필요합니다" >&2; exit 2; }
      CLI_SOURCE_DIR="$2"; shift ;;
    --source=*) CLI_SOURCE_DIR="${1#*=}" ;;
    --udid)
      [ "$#" -ge 2 ] || { echo "--udid 에는 UDID 가 필요합니다" >&2; exit 2; }
      CLI_UDID="$2"; shift ;;
    --udid=*) CLI_UDID="${1#*=}" ;;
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
  DRY_RUN SOURCE_DIR DEVICES_FILE STATUS_FILE AUTO_TRIGGER AUTO_SYNC_DEFAULT
  DEDUPE_INDEX_DB PHOTO_INDEX_DB PHOTO_INDEX_CONFIG COPY_ATTEMPTS
)
declare -A _ENV_KEEP=()
for _key in "${CONFIG_KEYS[@]}"; do
  # 환경 변수가 빈 값이라도 정해졌으면(예: DEST_MOUNT=) 설정 파일보다 우선합니다
  if [ "${!_key+x}" = "x" ]; then _ENV_KEEP["$_key"]="${!_key}"; fi
done
unset _key

# 기본값 (기계마다 다른 값은 넣지 않습니다 — /etc/myagent-iphone-sync.conf 에서 채웁니다)
# DEST_DIR 은 사진 폴더(Pictures)의 뿌리입니다. 그 아래 <YY>년도/<YYYYMM>/ 에 저장합니다.
DEST_DIR="/mnt/data1/Pictures"
REQUIRE_MOUNT=1
DEST_MOUNT=""
LAYOUT="pictures"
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
DEVICES_FILE=""
STATUS_FILE=""
AUTO_TRIGGER=0
AUTO_SYNC_DEFAULT=""
DEDUPE_INDEX_DB=1
PHOTO_INDEX_DB=""
PHOTO_INDEX_CONFIG=""
COPY_ATTEMPTS=3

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

# REPO_DIR 이 비어 있으면 이 스크립트의 실제 위치(심볼릭 링크는 풀어서)에서 저장소 루트를 찾습니다.
# 설치본(/usr/local/bin/iphone-usb-sync.sh → 저장소 스크립트 심볼릭 링크)도 저장소를 바로 찾아
# config.json 의 photo_index.db 경로로 내용 중복 확인을 할 수 있습니다.
# --config 로 설정 파일을 직접 지정한 실행에서는 추측하지 않습니다.
if [ -z "${REPO_DIR:-}" ] && [ -z "$CLI_CONFIG" ]; then
  _self="${BASH_SOURCE[0]:-$0}"
  if command -v readlink >/dev/null 2>&1; then
    _self="$(readlink -f -- "$_self" 2>/dev/null || printf '%s' "$_self")"
  fi
  _dir="$(cd "$(dirname "$_self")" 2>/dev/null && pwd || true)"
  _root="$(cd "${_dir}/../../.." 2>/dev/null && pwd || true)"
  if [ -n "$_root" ] && [ -f "$_root/tools/photo_index.py" ]; then REPO_DIR="$_root"; fi
  unset _self _dir _root
fi

# 대시보드가 읽는 런타임 파일의 기본 위치: <REPO_DIR>/data/ (저장소 루트의 data/ 는 .gitignore)
if [ -z "$DEVICES_FILE" ] && [ -n "${REPO_DIR:-}" ]; then DEVICES_FILE="$REPO_DIR/data/iphone_usb_devices.json"; fi
if [ -z "$STATUS_FILE" ] && [ -n "${REPO_DIR:-}" ]; then STATUS_FILE="$REPO_DIR/data/iphone_usb_status.json"; fi

bool01() {
  case "${1:-0}" in
    1|true|TRUE|yes|YES|on|ON) echo 1 ;;
    0|false|FALSE|no|NO|off|OFF|'') echo 0 ;;
    *) echo "" ;;
  esac
}
for _key in REQUIRE_MOUNT EXCLUDE_AAE RUN_INDEX DRY_RUN AUTO_TRIGGER DEDUPE_INDEX_DB; do
  _val="$(bool01 "${!_key}")"
  if [ -z "$_val" ]; then echo "$_key 값이 올바르지 않습니다: ${!_key} (0 또는 1)" >&2; exit 2; fi
  printf -v "$_key" '%s' "$_val"
done
# 비워 두면 기기 등록부(config.auto_sync_default)의 값을 따릅니다
if [ -n "${AUTO_SYNC_DEFAULT:-}" ]; then
  _val="$(bool01 "$AUTO_SYNC_DEFAULT")"
  if [ -z "$_val" ]; then echo "AUTO_SYNC_DEFAULT 값이 올바르지 않습니다: $AUTO_SYNC_DEFAULT (0 또는 1)" >&2; exit 2; fi
  AUTO_SYNC_DEFAULT="$_val"
fi
case "${COPY_ATTEMPTS:-}" in
  ''|*[!0-9]*|0)
    echo "COPY_ATTEMPTS 는 1 이상의 정수여야 합니다: ${COPY_ATTEMPTS:-}" >&2; exit 2 ;;
esac
unset _key _val

case "${DEVICE_WAIT_SECONDS:-}" in
  ''|*[!0-9]*) echo "DEVICE_WAIT_SECONDS 는 0 이상의 정수여야 합니다: ${DEVICE_WAIT_SECONDS:-}" >&2; exit 2 ;;
esac
case "${LAYOUT:-}" in
  pictures|flat) ;;
  dcim) LAYOUT="pictures" ;;   # 예전 이름 (DCIM 구조로 저장하던 설정) → 이제 사진 폴더로 저장
  *) echo "LAYOUT 은 pictures 또는 flat 이어야 합니다: ${LAYOUT:-}" >&2; exit 2 ;;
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
die() { local msg="$1" rc="${2:-1}"; log ERROR "$msg"; status_fail "$msg"; exit "$rc"; }

# ---------------------------------------------------------------- 3b. 대시보드용 상태 JSON·기기 등록부
# 대시보드(web-dashboard/iphone_usb.py)와 Porter 가 읽는 런타임 파일입니다.
#   STATUS_FILE  : 지금 진행 중인 복사 상태 (임시 파일에 쓰고 rename 하는 원자적 쓰기)
#   DEVICES_FILE : UDID 별 별칭·하위 폴더·자동 복사 설정과 마지막 복사 결과
# python3 가 없으면 조용히 건너뜁니다(복사 자체는 계속 진행).
STATUS_ACTIVE=0
STATUS_SET_CONNECTED=0
CONNECTED_UDIDS_STR=""

status_update() {
  # key=value ... — 문자열/숫자/불리언(auto_sync·active·dry_run)/null(__NULL__) 를 합쳐 원자적으로 저장합니다.
  [ -n "${STATUS_FILE:-}" ] || return 0
  command -v python3 >/dev/null 2>&1 || return 0
  MYAGENT_STATUS_SET_CONNECTED="${STATUS_SET_CONNECTED:-0}" \
  MYAGENT_CONNECTED_UDIDS="${CONNECTED_UDIDS_STR:-}" \
  MYAGENT_DEVICES_FILE_FOR_STATUS="${DEVICES_FILE:-}" \
  python3 - "$STATUS_FILE" "$@" <<'PY' 2>/dev/null || true
import datetime, json, os, sys, tempfile

path = sys.argv[1]
args = sys.argv[2:]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        data = {}
except Exception:
    data = {}

defaults = {
    "connected_devices": [], "active": False, "udid": "", "device_name": "", "alias": "",
    "subfolder": "", "state": "idle", "total": 0, "copied": 0, "skipped": 0, "skipped_dup": 0, "failed": 0,
    "current_file": "", "updated_at": "", "last_error": None, "last_sync_at": None,
    "dry_run": False, "pid": 0, "recent": [],
}
for key, value in defaults.items():
    data.setdefault(key, value)

now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
int_keys = {"total", "copied", "skipped", "skipped_dup", "failed", "pid"}
bool_keys = {"active", "dry_run"}
str_keys = {"state", "udid", "device_name", "alias", "subfolder", "current_file",
            "last_error", "last_sync_at", "last_seen", "finished_at"}
log_message, log_level = None, "INFO"

for item in args:
    if "=" not in item:
        continue
    key, value = item.split("=", 1)
    if key == "log":
        log_message = value
    elif key == "log_level":
        log_level = value or "INFO"
    elif key in int_keys:
        try:
            data[key] = int(value)
        except ValueError:
            pass
    elif key in bool_keys:
        data[key] = value in ("1", "true", "True", "yes", "on")
    elif key in str_keys:
        data[key] = None if value == "__NULL__" else value

if os.environ.get("MYAGENT_STATUS_SET_CONNECTED") == "1":
    udids = [line.strip() for line in os.environ.get("MYAGENT_CONNECTED_UDIDS", "").splitlines() if line.strip()]
    devices = {}
    try:
        dev_path = os.environ.get("MYAGENT_DEVICES_FILE_FOR_STATUS", "")
        if dev_path:
            with open(dev_path, encoding="utf-8") as fh:
                devices = (json.load(fh) or {}).get("devices", {}) or {}
    except Exception:
        devices = {}
    connected = []
    for udid in udids:
        entry = devices.get(udid) if isinstance(devices, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        connected.append({"udid": udid, "alias": entry.get("alias") or "",
                          "subfolder": entry.get("subfolder") or ""})
    data["connected_devices"] = connected

if log_message:
    recent = data.get("recent")
    if not isinstance(recent, list):
        recent = []
    recent.append({"at": now, "level": log_level, "message": str(log_message)[:500]})
    data["recent"] = recent[-20:]

data["updated_at"] = now
tmp = ""
try:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".iphone_usb_status.", suffix=".tmp", dir=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
except Exception:
    try:
        if tmp:
            os.unlink(tmp)
    except Exception:
        pass
PY
}

status_fail() {
  local msg="$1"
  STATUS_ACTIVE=0
  status_update active=0 state=error last_error="$msg" current_file="" log="$msg" log_level=ERROR
}

registry_py() {
  # DEVICES_FILE(UDID → 별칭·하위 폴더·자동 복사 등)을 읽고 씁니다. 결과는 \x1f(US) 로 구분한 한 줄.
  [ -n "${DEVICES_FILE:-}" ] || { printf '0\x1f\x1f\x1f1\x1f1\x1f1'; return 0; }
  command -v python3 >/dev/null 2>&1 || { printf '0\x1f\x1f\x1f1\x1f1\x1f1'; return 0; }
  MYAGENT_AUTO_SYNC_DEFAULT="${AUTO_SYNC_DEFAULT:-}" python3 - "$DEVICES_FILE" "$@" <<'PY' 2>/dev/null || true
import datetime, json, os, re, sys, tempfile

path, cmd = sys.argv[1], sys.argv[2]

def load():
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    if not isinstance(data.get("devices"), dict):
        data["devices"] = {}
    cfg = data.get("config")
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("enabled", True)
    cfg.setdefault("auto_sync_default", True)
    data["config"] = cfg
    return data

def save(data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".iphone_usb_devices.", suffix=".tmp", dir=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)

def safe_subfolder(value):
    text = re.sub(r"[\x00-\x1f\x7f/\\]+", "", str(value or "").strip())
    text = text.replace("..", ".")
    text = re.sub(r"[^\w.\- ]+", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "_", text).strip("._-")
    return text[:64]

def udid_short(udid):
    short = re.sub(r"[^A-Za-z0-9]", "", str(udid or ""))[:8]
    return short or "iphone"

def clean(value):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))

now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
data = load()

if cmd == "get":
    udid = sys.argv[3]
    entry = data["devices"].get(udid)
    registered = isinstance(entry, dict)
    entry = entry if registered else {}
    alias = clean(entry.get("alias") or "")
    sub = safe_subfolder(entry.get("subfolder") or "") or safe_subfolder(alias) or udid_short(udid)
    auto_sync = bool(entry.get("auto_sync", True)) if registered else True
    override = os.environ.get("MYAGENT_AUTO_SYNC_DEFAULT", "")
    if override != "":
        auto_default = override in ("1", "true", "True", "yes", "on")
    else:
        auto_default = bool(data["config"].get("auto_sync_default", True))
    enabled = bool(data["config"].get("enabled", True))
    print("\x1f".join([
        "1" if registered else "0", alias, sub, "1" if auto_sync else "0",
        "1" if enabled else "0", "1" if auto_default else "0",
    ]))
elif cmd == "upsert":
    udid = sys.argv[3]
    entry = data["devices"].get(udid)
    if not isinstance(entry, dict):
        entry = {"alias": "", "subfolder": "", "auto_sync": True, "device_name": "",
                 "last_seen": None, "last_sync_at": None, "last_copied": 0,
                 "last_skipped": 0, "last_failed": 0, "last_error": None}
        entry["registered_at"] = now
    for item in sys.argv[4:]:
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        if key in ("last_copied", "last_skipped", "last_failed"):
            try:
                entry[key] = int(value)
            except ValueError:
                pass
        elif key == "auto_sync":
            entry[key] = value in ("1", "true", "True", "yes", "on")
        elif key == "last_error":
            entry[key] = None if value == "__NULL__" else value
        elif key in ("alias", "subfolder", "device_name", "last_seen", "last_sync_at"):
            if key == "subfolder":
                value = safe_subfolder(value)
            entry[key] = clean(value)
    if not str(entry.get("subfolder") or "").strip():
        entry["subfolder"] = safe_subfolder(entry.get("alias") or "") or udid_short(udid)
    entry["updated_at"] = now
    data["devices"][udid] = entry
    save(data)
    print(entry.get("subfolder", ""))
PY
}

# ---------------------------------------------------------------- 4. 잠금 (udev 이벤트가 겹쳐도 한 번에 하나만)
if ! exec 9>"$LOCK_FILE"; then
  die "잠금 파일을 열 수 없습니다: $LOCK_FILE" 1
fi
if ! flock -n 9; then
  log INFO "이미 복사가 실행 중입니다 — 이번 실행은 건너뜁니다 ($LOCK_FILE)"
  exit 0
fi

# 💾 디스크 안전 분리(대시보드에서 분리를 누르고 진행 중 작업이 끝나기를 기다리는 중)면 새 복사를 시작하지 않습니다
if [ -n "${REPO_DIR:-}" ] && [ -f "$REPO_DIR/tools/disk_detach.py" ]; then
  _dd_py="python3"
  if [ -x "$REPO_DIR/.venv/bin/python" ]; then _dd_py="$REPO_DIR/.venv/bin/python"; fi
  if ( cd "$REPO_DIR" && "$_dd_py" "$REPO_DIR/tools/disk_detach.py" active ) 9>&- >/dev/null 2>&1; then
    log INFO "디스크 분리 준비 중이라 이번 아이폰 USB 복사는 건너뜁니다"
    exit 0
  fi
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
  if [ -n "${DEDUPE_TMP_DIR:-}" ]; then
    rm -rf -- "$DEDUPE_TMP_DIR" 2>/dev/null || true
    DEDUPE_TMP_DIR=""
  fi
  if [ -n "${MOUNTED_DIR:-}" ]; then
    unmount_dir "$MOUNTED_DIR"
    if [ "${MOUNT_TEMP_CREATED:-0}" = "1" ]; then
      rmdir "$MOUNTED_DIR" 2>/dev/null || true
    fi
    MOUNTED_DIR=""
  fi
  # 상태 JSON 이 아직 진행 중(active)으로 남아 있으면 실패/완료로 닫아 줍니다 (대시보드가 계속 "복사 중"으로 보지 않게)
  if [ "${STATUS_ACTIVE:-0}" = "1" ]; then
    STATUS_ACTIVE=0
    if [ "$rc" -eq 0 ]; then
      status_update active=0 state=done finished_at="$(date '+%Y-%m-%dT%H:%M:%S%z')" current_file=""
    else
      status_update active=0 state=error last_error="복사 작업이 비정상 종료되었습니다 (코드 $rc)" current_file="" log="복사 작업이 비정상 종료되었습니다 (코드 $rc)" log_level=ERROR
    fi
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

# ---------------------------------------------------------------- 6b. 내용 중복 확인 (photo_index.db SHA-256)
# photo_index.db(tools/photo_index.py 가 만든 사진 인덱스)의 해시 집합을 복사 시작 때 한 번만
# 읽기 전용(mode=ro)으로 읽어 메모리(KNOWN_SHA)에 올립니다. 새 파일을 .part 로 받아 그 SHA-256 이 이미 집합에 있으면
# (Wi-Fi 업로드 Pictures/ 등에 이미 있는 사진) 복사본을 버리고 건너뜁니다.
# 집합에는 photos.sha256 뿐 아니라 실제 행이 남아 있는 photo_files 전체, 앱이 보낸 원본 해시(phone_uploads),
# 정리함으로 옮긴 사진(photo_trash)의 해시도 들어갑니다.
# 이번 실행에서 복사한 파일의 해시도 집합에 더해(seen_sha256), 한 아이폰의 두 DCIM 폴더에 같은 파일이 있어도 한 번만 복사합니다.
# DB·python3·sqlite3 가 없거나 읽지 못하면 한 번 알리고 평소처럼 복사합니다 (백업을 막지 않음).
DEDUPE_INIT_DONE=0
DEDUPE_READY=0
DEDUPE_DB_PATH=""
DEDUPE_COUNT=0
DEDUPE_TMP_DIR=""
declare -A KNOWN_SHA=()

dedupe_python() {
  local py="${REPO_DIR:-}/.venv/bin/python"
  if [ -n "${REPO_DIR:-}" ] && [ -x "$py" ]; then printf '%s' "$py"; return 0; fi
  command -v python3 2>/dev/null || true
}

dedupe_init() {
  DEDUPE_READY=0
  if [ "${DEDUPE_INDEX_DB:-1}" != "1" ]; then
    log INFO "photo_index.db 내용 중복 확인 꺼짐 (DEDUPE_INDEX_DB=0)"
    return 0
  fi
  if [ "${DRY_RUN:-0}" = "1" ]; then
    return 0   # 미리보기는 파일 내용을 읽지 않으므로 내용 중복은 실제 복사 때 확인합니다
  fi
  local py hash_file meta status db_path count detail
  py="$(dedupe_python)"
  if [ -z "$py" ]; then
    log WARN "python3 가 없어 photo_index.db 내용 중복 확인 없이 복사합니다"
    return 0
  fi
  DEDUPE_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/myagent-iphone-dedupe.XXXXXX" 2>/dev/null || true)"
  if [ -z "$DEDUPE_TMP_DIR" ]; then
    log WARN "임시 폴더를 만들지 못해 photo_index.db 내용 중복 확인 없이 복사합니다"
    return 0
  fi
  hash_file="$DEDUPE_TMP_DIR/sha256.txt"
  meta="$("$py" - "${REPO_DIR:-}" "$PHOTO_INDEX_DB" "${PHOTO_INDEX_CONFIG:-}" "$hash_file" 2>/dev/null <<'PY' || true
import json, os, sys
from pathlib import Path

repo_dir, explicit_db, config_env, hash_file = sys.argv[1:5]

def clean(value):
    return " ".join(str(value or "").replace("\t", " ").split())[:300]

def resolve_db():
    if explicit_db:
        path = explicit_db
        if not os.path.isabs(path):
            path = os.path.join(repo_dir or ".", path)
        return os.path.abspath(path)
    if not repo_dir:
        return ""
    cfg_path = config_env or os.path.join(repo_dir, "config.json")
    if not os.path.isabs(cfg_path):
        cfg_path = os.path.join(repo_dir, cfg_path)
    configured = ""
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        db = (cfg.get("photo_index") or {}).get("db") or "./archive/photo_index.db"
        configured = os.path.abspath(db if os.path.isabs(db) else os.path.join(repo_dir, db))
    except Exception:
        configured = ""
    candidates = []
    if configured:
        candidates.append(configured)
    candidates.append(os.path.join(repo_dir, "photo_index.db"))
    candidates.append(os.path.join(repo_dir, "archive", "photo_index.db"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return configured or os.path.abspath(os.path.join(repo_dir, "archive", "photo_index.db"))

db_path = resolve_db()
if not db_path:
    print("NOREPO\t\t")
    raise SystemExit(0)
if not os.path.isfile(db_path):
    print("MISSING\t%s\t" % db_path)
    raise SystemExit(0)
try:
    import sqlite3
except Exception as exc:
    print("NOPY\t\t%s" % clean(exc))
    raise SystemExit(0)
counts = {}
hashes = set()
try:
    uri = Path(db_path).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "photos" not in tables:
            raise RuntimeError("photos 테이블이 없습니다")
        # photos.sha256 뿐 아니라 실제로 저장된 photo_files 행 전체(사라짐 표시 포함),
        # 앱이 보낸 업로드 원본 해시(phone_uploads — 인덱싱이 EXIF 를 고치기 전 내용일 수 있음),
        # 정리함으로 옮긴 사진(photo_trash — 사용자가 이미 뺀 중복을 다시 가져오지 않게)까지 모두 대조합니다.
        sources = [("photos", "SELECT sha256 FROM photos WHERE sha256 IS NOT NULL")]
        if "photo_files" in tables:
            sources.append(("files", "SELECT p.sha256 FROM photo_files f JOIN photos p ON p.id = f.photo_id "
                                    "WHERE p.sha256 IS NOT NULL"))
        if "phone_uploads" in tables:
            sources.append(("uploads", "SELECT sha256 FROM phone_uploads WHERE sha256 IS NOT NULL"))
        if "photo_trash" in tables:
            sources.append(("trash", "SELECT sha256 FROM photo_trash WHERE sha256 IS NOT NULL"))
        for label, sql in sources:
            n = 0
            for (sha,) in conn.execute(sql):
                text = str(sha or "").strip().lower()
                if len(text) == 64:
                    hashes.add(text)
                    n += 1
            counts[label] = n
    finally:
        conn.close()
except Exception as exc:
    print("ERROR\t%s\t%s" % (db_path, clean(exc)))
    raise SystemExit(0)
count = 0
try:
    with open(hash_file, "w", encoding="utf-8") as fh:
        for text in sorted(hashes):
            fh.write(text + "\n")
            count += 1
except Exception as exc:
    print("ERROR\t%s\t%s" % (db_path, clean(exc)))
    raise SystemExit(0)
source_detail = " · ".join("%s %d" % (label, counts.get(label, 0)) for label in ("photos", "files", "uploads", "trash"))
print("OK\t%s\t%d\t%s" % (db_path, count, source_detail))
PY
  )"
  IFS=$'\t' read -r status db_path count detail <<< "${meta//$'\n'/ }"
  if [ -r "$hash_file" ] && [ "${status:-}" = "OK" ]; then
    local _sha
    while IFS= read -r _sha; do
      [ -n "$_sha" ] && KNOWN_SHA["$_sha"]=1
    done < "$hash_file"
  fi
  rm -rf -- "$DEDUPE_TMP_DIR" 2>/dev/null || true
  DEDUPE_TMP_DIR=""
  case "${status:-}" in
    OK)
      DEDUPE_READY=1
      DEDUPE_DB_PATH="$db_path"
      DEDUPE_COUNT="${count:-0}"
      log INFO "내용 중복 확인 준비: photo_index.db 해시 ${DEDUPE_COUNT}개 ($DEDUPE_DB_PATH, 읽기 전용${detail:+ · $detail})"
      ;;
    MISSING)
      log WARN "photo_index.db 파일이 없어 내용 중복 확인 없이 복사합니다: ${db_path:-경로 미확인} (PHOTO_INDEX_DB 로 경로를 지정할 수 있습니다)"
      ;;
    NOREPO)
      log WARN "photo_index.db 경로를 찾지 못해 내용 중복 확인 없이 복사합니다 (REPO_DIR 또는 PHOTO_INDEX_DB 설정 필요)"
      ;;
    ERROR)
      log WARN "photo_index.db 를 읽지 못해 내용 중복 확인 없이 복사합니다: ${db_path:-} (${detail:-오류})"
      ;;
    *)
      log WARN "photo_index.db 내용 중복 확인을 준비하지 못해 그대로 복사합니다 (${detail:-python3/sqlite3 확인 필요})"
      ;;
  esac
  return 0
}

file_sha256() {
  # 파일의 SHA-256 (16진수 64자리). 계산하지 못하면 빈 문자열.
  local path="$1" py="${2:-}" sha=""
  if command -v sha256sum >/dev/null 2>&1; then
    sha="$(sha256sum -- "$path" 2>/dev/null | cut -d' ' -f1 || true)"
  fi
  if [ -z "$sha" ] && [ -n "$py" ]; then
    sha="$("$py" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    for chunk in iter(lambda: fh.read(4 << 20), b""):
        h.update(chunk)
print(h.hexdigest())' "$path" 2>/dev/null || true)"
  fi
  case "$sha" in
    *[!0-9a-f]*) sha="" ;;
  esac
  if [ "${#sha}" = "64" ]; then printf '%s' "$sha"; fi
}

dedupe_suffix() {
  # 건너뜀 표시 뒤에 붙일 내용 중복 개수 (DEDUPE_INDEX_DB 를 실제로 읽은 실행일 때만)
  if [ "${DEDUPE_READY:-0}" = "1" ]; then printf ' (내용 중복 %s개)' "${1:-0}"; fi
}

# ---------------------------------------------------------------- 6c. 저장 폴더(촬영일) · 256 KiB 중복 블록 검사
photo_folder_for() {
  # 파일의 촬영일 폴더(예: 26년도/202604)를 stdout 으로. EXIF DateTimeOriginal 우선, 없으면 파일 수정일(로컬 시각).
  local path="$1" py="${2:-}" out=""
  [ -n "$py" ] || py="$(command -v python3 2>/dev/null || true)"
  if [ -n "$py" ]; then
    out="$("$py" - "$path" <<'PY' 2>/dev/null || true
import datetime, os, sys
path = sys.argv[1]
dt = None
try:
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    with Image.open(path) as im:
        exif = im.getexif()
        vals = {}
        try:
            for k, v in exif.items():
                vals[k] = v
        except Exception:
            pass
        try:
            for k, v in exif.get_ifd(0x8769).items():
                vals.setdefault(k, v)
        except Exception:
            pass
        raw = None
        for tag in (36867, 36868, 306):   # DateTimeOriginal · DateTimeDigitized · DateTime
            v = vals.get(tag)
            if isinstance(v, bytes):
                v = v.decode("utf-8", "ignore")
            if v:
                raw = str(v).strip()
                break
        if raw and not raw.startswith("0000"):
            dt = datetime.datetime.strptime(raw[:19], "%Y:%m:%d %H:%M:%S")
except Exception:
    dt = None
if dt is None:
    dt = datetime.datetime.fromtimestamp(os.stat(path).st_mtime)
print("%02d년도/%04d%02d" % (dt.year % 100, dt.year, dt.month))
PY
)"
  fi
  case "$out" in
    [0-9][0-9]년도/[0-9][0-9][0-9][0-9][0-9][0-9]) printf '%s' "$out"; return 0 ;;
  esac
  # python3·PIL 을 못 썼으면 파일 수정일로라도 폴더를 정합니다.
  out="$(date -r "$path" '+%y년도/%Y%m' 2>/dev/null || true)"
  case "$out" in
    [0-9][0-9]년도/[0-9][0-9][0-9][0-9][0-9][0-9]) printf '%s' "$out"; return 0 ;;
  esac
  printf '%s' "$(date '+%y년도/%Y%m')"
}

chunk256_duplicate() {
  # 파일을 256 KiB(262,144 B) 블록으로 나눠, 내용이 같은 비-0 블록이 두 번 이상 나오면 1 을 돌려줍니다.
  # ifuse 가 읽기 요청을 경합할 때 뒤 블록 내용이 앞 블록 자리에 겹쳐 쓰이는 손상의 서명입니다(README 참고).
  # 정상 0 · 검사 도구(python3) 없음 2. 중복이 있으면 "앞=뒤;..." 를 stdout 에 씁니다.
  local path="$1" py="${2:-}"
  [ -n "$py" ] || py="$(command -v python3 2>/dev/null || true)"
  [ -n "$py" ] || return 2
  "$py" - "$path" <<'PY'
import hashlib, sys
CHUNK = 256 * 1024
seen = {}
dups = []
with open(sys.argv[1], "rb") as fh:
    i = 0
    while True:
        chunk = fh.read(CHUNK)
        if not chunk:
            break
        if any(chunk):                      # all-zero 블록은 정상(빈 영역)이라 건너뜁니다
            digest = hashlib.sha256(chunk).digest()
            if digest in seen:
                dups.append("%d=%d" % (seen[digest], i))
                if len(dups) >= 5:
                    break
            else:
                seen[digest] = i
        i += 1
if dups:
    print(";".join(dups))
    sys.exit(1)
sys.exit(0)
PY
}

copy_verified() {
  # 원본 하나를 .part 로 받아 크기와 256 KiB 중복 블록을 검사합니다. 손상이면 .part 를 버리고 다시 받습니다.
  # 성공: 0 (검증된 복사본이 tmp 에 남음) · 실패: 1 (tmp 없음)
  local src="$1" tmp="$2" rel="$3" size="$4" py="${5:-}"
  local attempt=0 tsize dup_info dup_rc
  while [ "$attempt" -lt "$COPY_ATTEMPTS" ]; do
    attempt=$((attempt + 1))
    rm -f -- "$tmp" 2>/dev/null || true
    if ! cp -p -- "$src" "$tmp" 2>/dev/null; then
      log WARN "복사 실패: DCIM/$rel (아이폰 연결 확인)"
      rm -f -- "$tmp" 2>/dev/null || true
      return 1
    fi
    tsize="$(stat -c '%s' -- "$tmp" 2>/dev/null || true)"
    if [ "$tsize" != "$size" ]; then
      log WARN "복사된 크기가 원본과 다릅니다: DCIM/$rel ($tsize != $size) — 다시 받습니다 ($attempt/$COPY_ATTEMPTS)"
      rm -f -- "$tmp" 2>/dev/null || true
      continue
    fi
    dup_info=""; dup_rc=0
    dup_info="$(chunk256_duplicate "$tmp" "$py")" || dup_rc=$?
    if [ "$dup_rc" -eq 1 ]; then
      log WARN "256 KiB 중복 블록(손상 의심): DCIM/$rel — 복사본 폐기하고 다시 받습니다 ($attempt/$COPY_ATTEMPTS) [$dup_info]"
      rm -f -- "$tmp" 2>/dev/null || true
      continue
    fi
    if [ "$dup_rc" -ne 0 ]; then
      log WARN "python3 가 없어 256 KiB 중복 블록 검사 없이 복사합니다: DCIM/$rel"
    fi
    return 0
  done
  log WARN "손상된 복사본이 계속 생겨 건너뜁니다: DCIM/$rel ($COPY_ATTEMPTS번 시도, 정상 파일만 저장)"
  rm -f -- "$tmp" 2>/dev/null || true
  return 1
}

# ---------------------------------------------------------------- 7. 복사 (마운트된 아이폰 루트 하나에서 DCIM 을 읽어 새 파일만 복사)
RESULT_NEW=0
RESULT_SKIPPED=0
RESULT_EXCLUDED=0
RESULT_FAILED=0
RESULT_BYTES=0
RESULT_DEDUP=0

sync_from_root() {
  local root="$1"
  local dcim="$root/DCIM"
  RESULT_NEW=0; RESULT_SKIPPED=0; RESULT_EXCLUDED=0; RESULT_FAILED=0; RESULT_BYTES=0; RESULT_DEDUP=0

  if [ "${DEDUPE_INIT_DONE:-0}" != "1" ]; then
    dedupe_init
    DEDUPE_INIT_DONE=1
  fi

  if [ ! -d "$dcim" ]; then
    log WARN "DCIM 폴더를 볼 수 없습니다 (아이폰 잠금 상태이거나 사진이 없을 수 있음): $dcim"
    RESULT_FAILED=1
    return 1
  fi

  local state="$TARGET_STATE"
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

  local new=0 skipped=0 excluded=0 failed=0 bytes=0 fail_streak=0 deduped=0
  local src rel base size dest_dir dest dest_rel dsize ext stem n in_dir tmp
  local skip_existing state_prev copied_at sha
  local dedupe_py=""
  if [ "$DEDUPE_READY" = "1" ]; then dedupe_py="$(dedupe_python)"; fi
  local -a eligible=()
  local total_count=0 current_label="" last_status_ts=0

  # 대상 파일 목록을 먼저 모아 전체 개수를 상태 JSON 에 알립니다 (숨김·AppleDouble·AAE 제외).
  while IFS= read -r -d '' src; do
    base="${src##*/}"
    case "$base" in
      .*|._*) excluded=$((excluded + 1)); continue ;;
    esac
    if [ "$EXCLUDE_AAE" = "1" ]; then
      case "${base,,}" in
        *.aae) excluded=$((excluded + 1)); continue ;;
      esac
    fi
    eligible+=("$src")
  done < <(find "$dcim" -type f -print0 2>/dev/null | sort -z)
  total_count="${#eligible[@]}"
  log INFO "복사 대상: ${total_count}개 (제외 ${excluded}개)"

  touch_status_progress() {
    local force="${1:-0}" now_ts
    [ -n "${STATUS_FILE:-}" ] || return 0
    now_ts="$(date +%s)"
    if [ "$force" = "1" ] || [ "$now_ts" != "$last_status_ts" ]; then
      last_status_ts="$now_ts"
      status_update state="copying" total="$total_count" copied="$new" skipped="$skipped" \
        skipped_dup="$deduped" failed="$failed" current_file="$current_label"
    fi
  }
  touch_status_progress 1

  if [ "${#eligible[@]}" -gt 0 ]; then
    for src in "${eligible[@]}"; do
      base="${src##*/}"
      rel="${src#"$dcim"/}"

      size="$(stat -c '%s' -- "$src" 2>/dev/null || true)"
      if [ -z "$size" ]; then
        log WARN "원본을 읽을 수 없습니다: DCIM/$rel (아이폰 연결·잠금 확인)"
        failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
        touch_status_progress 1
        if [ "$fail_streak" -ge 3 ]; then
          log ERROR "연속 실패로 중단합니다 (아이폰 연결이 끊긴 것 같습니다)"
          break
        fi
        continue
      fi

      # 1) 기록 파일에 같은 원본·크기로 적혀 있고 그 대상이 그대로 있으면 바로 건너뜀
      if [ -n "${STATE_SIZE["$rel"]:-}" ] && [ "${STATE_SIZE["$rel"]}" = "$size" ]; then
        state_prev="${STATE_DEST["$rel"]:-}"
        case "$state_prev" in
          DEDUP:*)
            # 예전에 아는 사진과 내용이 같아 건너뛴 파일. 기록을 믿고 다시 꺼내지 않습니다.
            skipped=$((skipped + 1)); deduped=$((deduped + 1))
            touch_status_progress 0
            continue
            ;;
          *)
            if [ -n "$state_prev" ] && [ -f "$TARGET_DIR/$state_prev" ]; then
              dsize="$(stat -c '%s' -- "$TARGET_DIR/$state_prev" 2>/dev/null || true)"
              if [ "$dsize" = "$size" ]; then
                skipped=$((skipped + 1))
                touch_status_progress 0
                continue
              fi
            fi
            ;;
        esac
      fi

      current_label="DCIM/$rel"
      touch_status_progress 1

      # 미리보기: 저장 위치는 TARGET_DIR/<YY>년도/<YYYYMM>/<파일명> (촬영일 EXIF 우선·없으면 mtime)
      if [ "$DRY_RUN" = "1" ]; then
        if [ "$LAYOUT" = "flat" ]; then
          dest_dir="$TARGET_DIR"; dest="$TARGET_DIR/$base"
        else
          dest_dir="$TARGET_DIR/$(photo_folder_for "$src" "$dedupe_py")"; dest="$dest_dir/$base"
        fi
        dest_rel="${dest#"$TARGET_DIR"/}"
        log INFO "[dry-run] 복사 예정: DCIM/$rel → $dest_rel ($size bytes)"
        new=$((new + 1)); bytes=$((bytes + size))
        current_label="DCIM/$rel"
        touch_status_progress 1
        continue
      fi

      # 숨김 .incoming 폴더의 .part 로 끝까지 받은 뒤에만 본 이름으로 옮깁니다 (사진 스캔은 점으로 시작하는 폴더·.part 를 무시)
      in_dir="$TARGET_DIR/.incoming"
      if ! mkdir -p -- "$in_dir"; then
        log WARN "임시 폴더를 만들지 못했습니다: $in_dir"
        failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
        touch_status_progress 1
        if [ "$fail_streak" -ge 3 ]; then log ERROR "연속 실패로 중단합니다"; break; fi
        continue
      fi
      tmp="$in_dir/.${base}.part"
      CURRENT_TMP="$tmp"

      # 복사 → 크기 확인 → 256 KiB 중복 블록 검사. 손상이면 .part 를 버리고 다시 받습니다 (정상 파일만 rename).
      if ! copy_verified "$src" "$tmp" "$rel" "$size" "$dedupe_py"; then
        CURRENT_TMP=""
        failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
        touch_status_progress 1
        if [ "$fail_streak" -ge 3 ]; then
          log ERROR "연속 실패로 중단합니다 (아이폰 연결이 끊긴 것 같거나 읽은 내용이 계속 손상됩니다)"
          break
        fi
        continue
      fi

      # 2) 내용 중복 확인: 받아 둔 .part 의 SHA-256 이 photo_index.db(또는 이번 실행에서 이미 복사한 파일)에
      #    있으면 복사본을 버리고 건너뜁니다.
      sha=""
      if [ "$DEDUPE_READY" = "1" ]; then
        sha="$(file_sha256 "$tmp" "$dedupe_py")"
        if [ -n "$sha" ] && [ -n "${KNOWN_SHA[$sha]:-}" ]; then
          rm -f -- "$tmp" 2>/dev/null || true
          CURRENT_TMP=""
          deduped=$((deduped + 1)); skipped=$((skipped + 1)); fail_streak=0
          copied_at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
          if ! printf '%s\t%s\t%s\t%s\n' "$rel" "$size" "DEDUP:$sha" "$copied_at" >> "$state" 2>/dev/null; then
            log WARN "기록 파일에 쓰지 못했습니다: $state"
          fi
          STATE_SIZE["$rel"]="$size"
          STATE_DEST["$rel"]="DEDUP:$sha"
          log INFO "중복 건너뜀: DCIM/$rel — 이미 있는 사진과 같은 내용 (sha256 ${sha:0:16}…)"
          current_label=""
          touch_status_progress 1
          continue
        fi
        if [ -z "$sha" ]; then
          log WARN "SHA-256 을 계산하지 못해 중복 확인 없이 복사합니다: DCIM/$rel"
        fi
      fi

      # 3) 저장 위치: pictures = TARGET_DIR/<YY년도>/<YYYYMM>/<파일명> (촬영일 EXIF 우선·없으면 mtime)
      if [ "$LAYOUT" = "flat" ]; then
        dest_dir="$TARGET_DIR"
      else
        dest_dir="$TARGET_DIR/$(photo_folder_for "$tmp" "$dedupe_py")"
      fi
      dest="$dest_dir/$base"

      # 4) 같은 이름 충돌: 덮어쓰지 않습니다 — 내용(sha256)이 같으면 중복으로 건너뛰고, 다르면 _2, _3 … 을 붙입니다.
      n=1
      skip_existing=0
      while [ -e "$dest" ] || [ -L "$dest" ]; do
        dsize="$(stat -c '%s' -- "$dest" 2>/dev/null || true)"
        if [ "$dsize" = "$size" ]; then
          if [ -z "$sha" ]; then sha="$(file_sha256 "$tmp" "$dedupe_py")"; fi
          dsha="$(file_sha256 "$dest" "$dedupe_py")"
          if [ -n "$sha" ] && [ "$sha" = "$dsha" ]; then
            skip_existing=1
            break
          fi
        fi
        ext="${base##*.}"; stem="${base%.*}"
        n=$((n + 1))
        if [ "$ext" = "$base" ]; then dest="$dest_dir/${stem}_$n"; else dest="$dest_dir/${stem}_$n.${ext}"; fi
        if [ "$n" -gt 999 ]; then
          log WARN "같은 이름 파일이 너무 많아 건너뜁니다: DCIM/$rel"
          failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
          dest=""
          break
        fi
      done
      if [ "$skip_existing" = "1" ]; then
        # 같은 이름·같은 내용의 파일이 이미 있습니다 (다른 기기·다른 DCIM 폴더에서 온 같은 사진 등).
        rm -f -- "$tmp" 2>/dev/null || true
        CURRENT_TMP=""
        fail_streak=0
        skipped=$((skipped + 1))
        dest_rel="${dest#"$TARGET_DIR"/}"
        copied_at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
        if ! printf '%s\t%s\t%s\t%s\n' "$rel" "$size" "$dest_rel" "$copied_at" >> "$state" 2>/dev/null; then
          log WARN "기록 파일에 쓰지 못했습니다: $state"
        fi
        STATE_SIZE["$rel"]="$size"
        STATE_DEST["$rel"]="$dest_rel"
        log INFO "같은 이름·같은 내용이 이미 있어 건너뜀: DCIM/$rel → $dest_rel"
        current_label=""
        touch_status_progress 1
        continue
      fi
      if [ -z "$dest" ]; then
        CURRENT_TMP=""
        touch_status_progress 1
        if [ "$fail_streak" -ge 3 ]; then log ERROR "연속 실패로 중단합니다"; break; fi
        continue
      fi
      dest_rel="${dest#"$TARGET_DIR"/}"

      if ! mkdir -p -- "$dest_dir"; then
        log WARN "폴더를 만들지 못했습니다: $dest_dir"
        rm -f -- "$tmp" 2>/dev/null || true
        CURRENT_TMP=""
        failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
        touch_status_progress 1
        if [ "$fail_streak" -ge 3 ]; then log ERROR "연속 실패로 중단합니다"; break; fi
        continue
      fi
      if ! mv -f -- "$tmp" "$dest"; then
        log WARN "파일 이름을 바꾸지 못했습니다: $dest"
        rm -f -- "$tmp" 2>/dev/null || true
        CURRENT_TMP=""
        failed=$((failed + 1)); fail_streak=$((fail_streak + 1))
        touch_status_progress 1
        continue
      fi
      CURRENT_TMP=""
      fail_streak=0
      if [ -n "$sha" ]; then KNOWN_SHA["$sha"]=1; fi
      new=$((new + 1)); bytes=$((bytes + size))
      log INFO "복사: DCIM/$rel → $dest_rel ($size bytes)"

      copied_at="$(date '+%Y-%m-%dT%H:%M:%S%z')"
      if ! printf '%s\t%s\t%s\t%s\n' "$rel" "$size" "$dest_rel" "$copied_at" >> "$state" 2>/dev/null; then
        log WARN "기록 파일에 쓰지 못했습니다: $state"
      fi
      STATE_SIZE["$rel"]="$size"
      STATE_DEST["$rel"]="$dest_rel"
      current_label=""
      touch_status_progress 1
    done
  fi

  RESULT_NEW=$new; RESULT_SKIPPED=$skipped; RESULT_EXCLUDED=$excluded
  RESULT_FAILED=$failed; RESULT_BYTES=$bytes; RESULT_DEDUP=$deduped
  log INFO "복사 결과: 새 파일 ${new}개 (${bytes} bytes), 이미 있음 ${skipped}개$(dedupe_suffix "$deduped"), 제외 ${excluded}개, 실패 ${failed}개"
  touch_status_progress 1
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

device_name_for() {
  # ideviceinfo 로 기기 이름을 읽습니다. 도구가 없거나 잠겨 있으면 "iPhone" 으로 대신합니다.
  local udid="$1" name=""
  if command -v ideviceinfo >/dev/null 2>&1; then
    if command -v timeout >/dev/null 2>&1; then
      name="$(timeout 5 ideviceinfo -u "$udid" -k DeviceName 2>/dev/null | tr -d '\r\n' | head -c 80 || true)"
    else
      name="$(ideviceinfo -u "$udid" -k DeviceName 2>/dev/null | tr -d '\r\n' | head -c 80 || true)"
    fi
  fi
  [ -n "$name" ] || name="iPhone"
  printf '%s' "$name"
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

  # -s (단일 스레드 FUSE): ifuse_read 의 seek+read 경합(libimobiledevice/ifuse#107 — 뒤 블록 내용이
  # 앞 블록 자리에 돌아오는 256 KiB 블록 밀림 손상)을 막습니다. 그래도 문제가 있으면 복사본은 256 KiB 중복 검사로 다시 걸러냅니다.
  if ! err="$(ifuse -u "$udid" -s "$mnt" 2>&1 9>&-)"; then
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

  # 대시보드 상태용: 지금 usbmuxd 에 보이는 기기 목록
  if command -v idevice_id >/dev/null 2>&1; then
    CONNECTED_UDIDS_STR="$(collect_udids || true)"
  fi
  STATUS_SET_CONNECTED=1
  status_update active=1 state=waiting pid=$$ udid="" device_name="" alias="" subfolder="" \
    total=0 copied=0 skipped=0 skipped_dup=0 failed=0 current_file="" last_error=__NULL__ dry_run="$DRY_RUN" \
    log="시작 (DRY_RUN=$DRY_RUN)"
  STATUS_ACTIVE=1

  check_dest

  # (A) --source: 마운트 없이 로컬 폴더의 DCIM 으로 복사 로직만 시험 (기존 단일 폴더 구조 그대로)
  if [ -n "${SOURCE_DIR:-}" ]; then
    if [ ! -d "$SOURCE_DIR" ]; then die "--source 경로가 없습니다: $SOURCE_DIR" 2; fi
    log INFO "수동/시험 모드: 마운트 없이 $SOURCE_DIR 에서 복사합니다"
    TARGET_DIR="$DEST_DIR"
    TARGET_STATE="${STATE_FILE:-$DEST_DIR/.iphone-usb-sync.state}"
    local rc=0
    sync_from_root "$SOURCE_DIR" || rc=$?
    local end_iso; end_iso="$(date '+%Y-%m-%dT%H:%M:%S%z')"
    if [ "$RESULT_NEW" -gt 0 ]; then
      status_update state="indexing" current_file=""
      run_index
    fi
    STATUS_ACTIVE=0
    if [ "$rc" -eq 0 ]; then
      status_update active=0 state="done" last_sync_at="$end_iso" finished_at="$end_iso" current_file="" \
        log="복사 완료: 새 파일 ${RESULT_NEW}개, 건너뜀 ${RESULT_SKIPPED}개$(dedupe_suffix "$RESULT_DEDUP")" log_level=INFO
    else
      status_update active=0 state="error" last_error="복사 실패 (코드 $rc)" current_file="" \
        log="복사 실패 (코드 $rc)" log_level=ERROR
    fi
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
  if [ -n "${CLI_UDID:-}" ]; then
    udids="$CLI_UDID"
  elif ! udids="$(wait_for_udids)"; then
    log INFO "usbmuxd 에 보이는 iOS 기기가 없습니다 (${DEVICE_WAIT_SECONDS}초 기다림) — AirPods·키보드 같은 다른 Apple USB 기기일 수 있습니다"
    STATUS_ACTIVE=0
    status_update active=0 state="idle" current_file="" log="연결된 iOS 기기 없음" log_level=INFO
    exit 0
  fi
  CONNECTED_UDIDS_STR="$udids"

  local total_new=0 total_failed=0 total_copied=0 total_skipped=0 total_dedup=0 total_rc=0 udid brc mnt
  local device_name reg_info registered alias subfolder auto_sync enabled auto_default
  local now_iso dev_err
  while IFS= read -r udid; do
    [ -n "$udid" ] || continue
    log INFO "아이폰 감지: $udid"

    device_name="$(device_name_for "$udid")"
    reg_info="$(registry_py get "$udid" "$device_name")"
    IFS=$'\x1f' read -r registered alias subfolder auto_sync enabled auto_default <<< "$reg_info"
    registered="${registered:-0}"; alias="${alias:-}"; subfolder="${subfolder:-}"
    auto_sync="${auto_sync:-1}"; enabled="${enabled:-1}"; auto_default="${auto_default:-1}"

    if [ "$enabled" != "1" ]; then
      log INFO "USB 자동 복사가 꺼져 있어 건너뜁니다: $udid"
      continue
    fi

    now_iso="$(date '+%Y-%m-%dT%H:%M:%S%z')"
    if [ "$registered" != "1" ]; then
      if [ "$auto_default" = "1" ]; then
        subfolder="$(registry_py upsert "$udid" device_name="$device_name" last_seen="$now_iso")"
        registered=1; auto_sync=1
        log INFO "새 기기를 등록했습니다: $udid ($device_name) → $DEST_DIR (기록 ${subfolder:-}) "
      else
        log INFO "등록되지 않은 기기이고 새 기기 자동 복사가 꺼져 있어 건너뜁니다: $udid ($device_name)"
        continue
      fi
    else
      registry_py upsert "$udid" device_name="$device_name" last_seen="$now_iso" >/dev/null
    fi

    if [ "$AUTO_TRIGGER" = "1" ] && [ "$auto_sync" != "1" ]; then
      log INFO "이 기기는 자동 복사가 꺼져 있어 건너뜁니다: ${alias:-$device_name} ($udid)"
      status_update log="자동 복사 꺼짐 — 건너뜀: ${alias:-$device_name}" log_level=INFO
      continue
    fi

    status_update udid="$udid" device_name="$device_name" alias="$alias" subfolder="$subfolder" \
      state="mounting" current_file="" total=0 copied=0 skipped=0 skipped_dup=0 failed=0 dry_run="$DRY_RUN" \
      log="아이폰 연결 준비: ${alias:-$device_name}" log_level=INFO
    log INFO "아이폰 마운트 준비: ${alias:-$device_name} ($udid → $DEST_DIR)"

    if ! validate_device "$udid"; then
      dev_err="아이폰($udid)을(를) 사용할 수 없습니다 — 잠금을 해제하고 '이 컴퓨터 신뢰'를 눌러 주세요."
      log ERROR "$dev_err"
      log ERROR "  · 처음 연결이라면 먼저 페어링: idevicepair -u $udid pair  (그다음 폰 화면에서 '신뢰')"
      log ERROR "  · 응답: ${LAST_PAIR_ERROR:-없음}"
      registry_py upsert "$udid" last_error="$dev_err" >/dev/null
      status_update state="error" last_error="$dev_err" log="$dev_err" log_level=ERROR
      total_rc=2
      continue
    fi

    if ! mount_iphone "$udid"; then
      if [ "$total_rc" -eq 0 ]; then total_rc=1; fi
      registry_py upsert "$udid" last_error="ifuse 로 아이폰을 마운트하지 못했습니다 (잠금 해제 확인)" >/dev/null
      status_update state="error" last_error="ifuse 마운트 실패" log="아이폰 마운트 실패: ${alias:-$device_name}" log_level=ERROR
      continue
    fi
    mnt="$MOUNTED_DIR"

    # 사진은 기기와 상관없이 DEST_DIR/<YY년도>/<YYYYMM>/ 에 저장하고, 이미 복사한 기록만 기기별 파일로 둡니다.
    TARGET_DIR="$DEST_DIR"
    if [ -n "$subfolder" ]; then
      TARGET_STATE="${STATE_FILE:-$DEST_DIR/.iphone-usb-sync.${subfolder}.state}"
    else
      TARGET_STATE="${STATE_FILE:-$DEST_DIR/.iphone-usb-sync.state}"
    fi
    if [ "$DRY_RUN" != "1" ]; then mkdir -p -- "$TARGET_DIR" 2>/dev/null || true; fi
    brc=0
    sync_from_root "$mnt" || brc=$?
    total_new=$((total_new + RESULT_NEW))
    total_copied=$((total_copied + RESULT_NEW))
    total_skipped=$((total_skipped + RESULT_SKIPPED))
    total_dedup=$((total_dedup + RESULT_DEDUP))
    total_failed=$((total_failed + RESULT_FAILED))

    now_iso="$(date '+%Y-%m-%dT%H:%M:%S%z')"
    dev_err=""
    if [ "$RESULT_FAILED" -gt 0 ]; then
      dev_err="일부 파일을 복사하지 못했습니다 (실패 ${RESULT_FAILED}개)"
    fi
    registry_py upsert "$udid" last_sync_at="$now_iso" last_copied="$RESULT_NEW" \
      last_skipped="$RESULT_SKIPPED" last_failed="$RESULT_FAILED" \
      last_error="${dev_err:-__NULL__}" >/dev/null
    status_update last_sync_at="$now_iso" log="복사 결과 (${alias:-$device_name}): 새 파일 ${RESULT_NEW}개, 건너뜀 ${RESULT_SKIPPED}개$(dedupe_suffix "$RESULT_DEDUP"), 실패 ${RESULT_FAILED}개" \
      log_level="$([ "$RESULT_FAILED" -eq 0 ] && echo INFO || echo WARN)"
    if [ "$brc" -ne 0 ] && [ "$total_rc" -eq 0 ]; then total_rc=$brc; fi

    unmount_dir "$mnt"
    if [ "$MOUNT_TEMP_CREATED" = "1" ]; then rmdir "$mnt" 2>/dev/null || true; fi
    MOUNTED_DIR=""
    MOUNT_TEMP_CREATED=0
  done <<< "$udids"

  RESULT_NEW=$total_new
  if [ "$total_new" -gt 0 ]; then
    status_update state="indexing" current_file="" log="사진 인덱스 실행 (새 파일 ${total_new}개)" log_level=INFO
    run_index
  fi

  now_iso="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  STATUS_ACTIVE=0
  if [ "$total_rc" -ne 0 ]; then
    status_update active=0 state="error" current_file="" \
      last_error="일부 기기를 복사하지 못했습니다 (코드 $total_rc)" \
      log="복사 실패 (코드 $total_rc)" log_level=ERROR
  else
    status_update active=0 state="done" last_sync_at="$now_iso" finished_at="$now_iso" current_file="" \
      log="복사 완료: 새 파일 ${total_new}개, 건너뜀 ${total_skipped}개$(dedupe_suffix "$total_dedup")" log_level=INFO
  fi

  if [ "$total_failed" -gt 0 ]; then
    log WARN "일부 파일을 복사하지 못했습니다 (실패 ${total_failed}개) — 다음 연결 때 다시 시도합니다"
  fi
  exit "$total_rc"
}

main "$@"
