#!/bin/bash
# 아이폰 USB 자동 복사(myagent-iphone-sync)를 라즈베리파이에 설치합니다. 일반 사용자 계정에서 sudo 로 실행하세요.
#   sudo ./install.sh
# 설치하는 것:
#   /usr/local/bin/iphone-usb-sync.sh       (저장소 스크립트를 가리키는 심볼릭 링크)
#   /etc/myagent-iphone-sync.conf                 (이미 있으면 덮어쓰지 않음)
#   /etc/udev/rules.d/99-myagent-iphone-sync.rules
#   /etc/systemd/system/myagent-iphone-sync.service (User= 를 실행한 사용자 계정으로 채움)
# 환경 변수:
#   INSTALL_DEPS=1   필요한 apt 패키지가 없으면 자동으로 설치합니다 (sudo apt-get update && install)
#   SERVICE_USER=... systemd User= 로 쓸 계정 (기본: sudo 를 부른 계정)
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요: sudo $0" >&2; exit 1; }
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SRC_DIR"

CONF=/etc/myagent-iphone-sync.conf
BIN=/usr/local/bin/iphone-usb-sync.sh
RULES=/etc/udev/rules.d/99-myagent-iphone-sync.rules
UNIT=/etc/systemd/system/myagent-iphone-sync.service

SERVICE_USER=${SERVICE_USER:-${SUDO_USER:-}}
if [ -z "$SERVICE_USER" ] || [ "$SERVICE_USER" = root ]; then
  echo "일반 사용자 계정에서 'sudo ./install.sh' 로 실행하세요 (systemd 서비스를 그 계정으로 돌립니다)." >&2
  exit 1
fi
id "$SERVICE_USER" >/dev/null 2>&1 || { echo "사용자 계정을 찾을 수 없습니다: $SERVICE_USER" >&2; exit 1; }

# 필요한 패키지: usbmuxd(아이폰 통신) · libimobiledevice-utils(idevice_id/idevicepair) · ifuse(DCIM 마운트)
NEED_APT=0
command -v usbmuxd >/dev/null 2>&1 || NEED_APT=1
command -v idevice_id >/dev/null 2>&1 || NEED_APT=1
command -v idevicepair >/dev/null 2>&1 || NEED_APT=1
command -v ifuse >/dev/null 2>&1 || NEED_APT=1
if [ "$NEED_APT" = 1 ]; then
  if [ "${INSTALL_DEPS:-0}" = 1 ]; then
    apt-get update
    apt-get install -y usbmuxd libimobiledevice-utils ifuse
  else
    echo "필요한 패키지가 없습니다: usbmuxd · libimobiledevice-utils · ifuse" >&2
    echo "  sudo apt-get update && sudo apt-get install -y usbmuxd libimobiledevice-utils ifuse" >&2
    echo "  (또는 sudo INSTALL_DEPS=1 $0 로 다시 실행)" >&2
    exit 1
  fi
fi

# 복사 스크립트는 저장소 파일을 가리키는 심볼릭 링크로 둡니다 (저장소가 git pull 로 갱신되면
# 다시 설치하지 않아도 udev 자동 실행 스크립트가 바로 최신이 됩니다).
REPO_SCRIPT="$SRC_DIR/iphone-usb-sync.sh"
ln -sfn "$REPO_SCRIPT" "$BIN"

# 설정 파일은 처음 한 번만 설치합니다. 이미 있으면 사용자가 고친 내용을 절대 덮어쓰지 않습니다.
if [ -e "$CONF" ]; then
  echo "[i] 기존 설정을 유지합니다: $CONF"
else
  # 설치 위치에서 myAgent 저장소 루트를 찾아 REPO_DIR 를 채워 둡니다 (사진 인덱스 자동 실행용)
  REPO_DIR_FOUND="$(cd "$SRC_DIR/../../.." && pwd)"
  if [ -f "$REPO_DIR_FOUND/tools/photo_index.py" ]; then
    tmp="$(mktemp)"
    sed "s|^REPO_DIR=.*|REPO_DIR=\"$REPO_DIR_FOUND\"|" myagent-iphone-sync.conf.example > "$tmp"
    install -o root -g root -m 644 "$tmp" "$CONF"
    rm -f "$tmp"
  else
    install -o root -g root -m 644 myagent-iphone-sync.conf.example "$CONF"
  fi
  echo "[+] 설정 파일을 만들었습니다: $CONF"
fi

install -o root -g root -m 644 99-myagent-iphone-sync.rules "$RULES"

tmp="$(mktemp)"
sed "s|@SERVICE_USER@|$SERVICE_USER|g" myagent-iphone-sync.service > "$tmp"
install -o root -g root -m 644 "$tmp" "$UNIT"
rm -f "$tmp"

udevadm control --reload-rules
systemctl daemon-reload
systemctl enable --now usbmuxd.service >/dev/null 2>&1 || true

cat <<EOF
설치했습니다. (서비스 사용자: $SERVICE_USER)

다음 순서:
  1) 아이폰을 USB 케이블로 연결하고 잠금을 해제한 뒤 폰 화면에서 "이 컴퓨터 신뢰"를 누릅니다.
     처음 한 번은 페어링을 저장합니다:  idevicepair pair
  2) 설정 확인:  sudo nano $CONF
     (DEST_DIR · DEST_MOUNT · REPO_DIR · RUN_INDEX 등을 확인하세요)
  3) 수동 시험:  $BIN --dry-run
     실제 복사 시험:  $BIN
  4) 자동 실행 기록 보기:  journalctl -u myagent-iphone-sync -f
EOF
