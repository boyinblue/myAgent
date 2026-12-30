#!/bin/bash
# MyPassport(HDD)를 쓸 때만 켜지게 하고, 대시보드의 디스크 켜기/끄기가 부르는 스크립트를 설치합니다. sudo 로 실행하세요.
# 되돌리기: /etc/fstab.before-disk-power 를 /etc/fstab 으로 복사하고 systemctl daemon-reload, 재부팅
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요" >&2; exit 1; }
cd "$(dirname "$0")"
IDLE=${IDLE:-10min}
command -v hdparm >/dev/null || { echo "hdparm 이 필요합니다: apt install hdparm" >&2; exit 1; }

# 디스크 파일시스템 UUID 는 기계마다 다릅니다. 환경 변수(SSD_UUID·MYPASSPORT_UUID) → 기존
# /etc/myagent-disk.conf → 이미 있으면 /etc/fstab 의 /mnt/data1·/mnt/mypassport 항목 순으로 읽습니다.
# 설치하면서 읽은 값을 /etc/myagent-disk.conf 에 적어 두어 myagent-disk 가 그대로 쓰게 합니다.
#   /etc/myagent-disk.conf 예:
#     SSD_UUID=<ssd 파티션의 파일시스템 UUID>              (선택 — data1(/mnt/data1) on/off 를 쓸 때)
#     BACKUP_UUID=<backup 파티션의 파일시스템 UUID>        (선택 — backup1(/mnt/backup1) 분리·켜기를 쓸 때)
#     BACKUP2_UUID=<backup2 파티션의 파일시스템 UUID>      (선택 — backup2(/mnt/backup2) 분리·켜기를 쓸 때)
#     MYPASSPORT_UUID=<mypassport 파티션의 파일시스템 UUID> (필수)
#     VIDEOS_UUID=<videos 파티션의 파일시스템 UUID>        (선택 — data2(/mnt/data2) 켜기·분리를 쓸 때)
#     TOSHIBA_UUID=<toshiba 파티션의 파일시스템 UUID>      (선택 — Toshiba(/mnt/toshiba) 절전·분리를 쓸 때)
CONF=/etc/myagent-disk.conf
_ENV_SSD_UUID=${SSD_UUID:-}
_ENV_BACKUP_UUID=${BACKUP_UUID:-}
_ENV_BACKUP2_UUID=${BACKUP2_UUID:-}
_ENV_MYPASSPORT_UUID=${MYPASSPORT_UUID:-}
_ENV_VIDEOS_UUID=${VIDEOS_UUID:-}
_ENV_TOSHIBA_UUID=${TOSHIBA_UUID:-}
if [ -r "$CONF" ]; then . "$CONF"; fi
SSD_UUID=${_ENV_SSD_UUID:-${SSD_UUID:-}}
BACKUP_UUID=${_ENV_BACKUP_UUID:-${BACKUP_UUID:-}}
BACKUP2_UUID=${_ENV_BACKUP2_UUID:-${BACKUP2_UUID:-}}
MYPASSPORT_UUID=${_ENV_MYPASSPORT_UUID:-${MYPASSPORT_UUID:-}}
VIDEOS_UUID=${_ENV_VIDEOS_UUID:-${VIDEOS_UUID:-}}
TOSHIBA_UUID=${_ENV_TOSHIBA_UUID:-${TOSHIBA_UUID:-}}

# 자리표시자(YOUR_...)는 없는 것으로 칩니다
case "$SSD_UUID" in YOUR_*|'') SSD_UUID="" ;; esac
case "$BACKUP_UUID" in YOUR_*|'') BACKUP_UUID="" ;; esac
case "$BACKUP2_UUID" in YOUR_*|'') BACKUP2_UUID="" ;; esac
case "$MYPASSPORT_UUID" in YOUR_*|'') MYPASSPORT_UUID="" ;; esac
case "$VIDEOS_UUID" in YOUR_*|'') VIDEOS_UUID="" ;; esac
case "$TOSHIBA_UUID" in YOUR_*|'') TOSHIBA_UUID="" ;; esac

fstab_uuid() {   # $1 = 마운트 지점
  [ -r /etc/fstab ] || return 0
  awk -v mp="$1" '$2 == mp && $1 ~ /^UUID=/ { sub(/^UUID=/, "", $1); print $1; exit }' /etc/fstab
}
[ -n "$MYPASSPORT_UUID" ] || MYPASSPORT_UUID=$(fstab_uuid /mnt/mypassport || true)
if [ -z "$SSD_UUID" ]; then
  SSD_UUID=$(fstab_uuid /mnt/data1 || true)
  case "$SSD_UUID" in YOUR_*) SSD_UUID="" ;; esac
fi
if [ -z "$BACKUP_UUID" ]; then
  BACKUP_UUID=$(fstab_uuid /mnt/backup1 || true)
  case "$BACKUP_UUID" in YOUR_*) BACKUP_UUID="" ;; esac
fi
if [ -z "$BACKUP2_UUID" ]; then
  BACKUP2_UUID=$(fstab_uuid /mnt/backup2 || true)
  case "$BACKUP2_UUID" in YOUR_*) BACKUP2_UUID="" ;; esac
fi
if [ -z "$VIDEOS_UUID" ]; then
  VIDEOS_UUID=$(fstab_uuid /mnt/data2 || true)
  case "$VIDEOS_UUID" in YOUR_*) VIDEOS_UUID="" ;; esac
fi
if [ -z "$TOSHIBA_UUID" ]; then
  TOSHIBA_UUID=$(fstab_uuid /mnt/toshiba || true)
  case "$TOSHIBA_UUID" in YOUR_*) TOSHIBA_UUID="" ;; esac
fi

if [ -z "$MYPASSPORT_UUID" ]; then
  {
    echo "MyPassport 파티션의 파일시스템 UUID(MYPASSPORT_UUID)를 찾지 못했습니다."
    echo "  lsblk -no NAME,UUID   (또는 sudo blkid) 로 MyPassport 파티션의 UUID 를 확인한 뒤"
    echo "    sudo MYPASSPORT_UUID=<UUID> $0"
    echo "  또는 /etc/myagent-disk.conf 에  MYPASSPORT_UUID=<UUID>  를 적어 두고 다시 실행하세요."
  } >&2
  exit 1
fi
if [ -z "$SSD_UUID" ]; then
  echo "[i] SSD_UUID 가 없습니다 — data1(/mnt/data1) 켜기/끄기를 쓰려면 /etc/myagent-disk.conf 에 SSD_UUID=<ssd 파티션 UUID> 를 추가하세요." >&2
fi
if [ -z "$BACKUP_UUID" ]; then
  echo "[i] BACKUP_UUID 가 없습니다 — backup1(/mnt/backup1) 분리·켜기를 쓰려면 /etc/myagent-disk.conf 에 BACKUP_UUID=<backup 파티션 UUID> 를 추가하세요." >&2
fi
if [ -z "$BACKUP2_UUID" ]; then
  echo "[i] BACKUP2_UUID 가 없습니다 — backup2(/mnt/backup2) 분리·켜기를 쓰려면 /etc/myagent-disk.conf 에 BACKUP2_UUID=<backup2 파티션 UUID> 를 추가하세요." >&2
fi
if [ -z "$VIDEOS_UUID" ]; then
  echo "[i] VIDEOS_UUID 가 없습니다 — data2(/mnt/data2) 켜기·분리를 쓰려면 /etc/myagent-disk.conf 에 VIDEOS_UUID=<videos 파티션 UUID> 를 추가하세요." >&2
fi
if [ -z "$TOSHIBA_UUID" ]; then
  echo "[i] TOSHIBA_UUID 가 없습니다 — Toshiba(/mnt/toshiba) 절전·분리를 쓰려면 /etc/myagent-disk.conf 에 TOSHIBA_UUID=<toshiba 파티션 UUID> 를 추가하세요." >&2
fi

write_disk_conf() {
  local tmp
  tmp=$(mktemp "${CONF}.XXXXXX")
  {
    echo "# myagent-disk · install.sh 가 읽는 디스크 파일시스템 UUID (lsblk -no NAME,UUID 로 확인)"
    echo "MYPASSPORT_UUID=$MYPASSPORT_UUID"
    if [ -n "$SSD_UUID" ]; then
      echo "SSD_UUID=$SSD_UUID"
    else
      echo "# SSD_UUID=<ssd 파티션의 파일시스템 UUID>   # SSD on/off 를 쓸 때 채우세요"
    fi
    if [ -n "$BACKUP_UUID" ]; then
      echo "BACKUP_UUID=$BACKUP_UUID"
    else
      echo "# BACKUP_UUID=<backup 파티션의 파일시스템 UUID>   # backup1(/mnt/backup1) 분리·켜기를 쓸 때 채우세요"
    fi
    if [ -n "$BACKUP2_UUID" ]; then
      echo "BACKUP2_UUID=$BACKUP2_UUID"
    else
      echo "# BACKUP2_UUID=<backup2 파티션의 파일시스템 UUID> # backup2(/mnt/backup2) 분리·켜기를 쓸 때 채우세요"
    fi
    if [ -n "$VIDEOS_UUID" ]; then
      echo "VIDEOS_UUID=$VIDEOS_UUID"
    else
      echo "# VIDEOS_UUID=<videos 파티션의 파일시스템 UUID>   # data2(/mnt/data2) 켜기·분리를 쓸 때 채우세요"
    fi
    if [ -n "$TOSHIBA_UUID" ]; then
      echo "TOSHIBA_UUID=$TOSHIBA_UUID"
    else
      echo "# TOSHIBA_UUID=<toshiba 파티션의 파일시스템 UUID> # Toshiba(/mnt/toshiba) 절전·분리를 쓸 때 채우세요"
    fi
    if [ -r "$CONF" ]; then
      # 이 키들 외에 다른 설정(주석 포함)은 그대로 둡니다
      grep -Ev '^[[:space:]]*(export[[:space:]]+)?(SSD_UUID|BACKUP_UUID|BACKUP2_UUID|MYPASSPORT_UUID|VIDEOS_UUID|TOSHIBA_UUID)=' "$CONF" | grep -Ev '^[[:space:]]*#' || true
    fi
  } > "$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$CONF"
}
write_disk_conf

install -o root -g root -m 755 myagent-disk /usr/local/sbin/myagent-disk

cat > /etc/systemd/system/myagent-hdd-standby.service <<'U'
[Unit]
Description=Spin down MyPassport after it is unmounted

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/myagent-disk standby mypassport
U
cat > /etc/systemd/system/myagent-hdd-links.service <<'U'
[Unit]
Description=Update MyPassport share links after it is mounted
After=mnt-mypassport.mount

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/myagent-disk links mypassport
U
mkdir -p /etc/systemd/system/mnt-mypassport.mount.d
cat > /etc/systemd/system/mnt-mypassport.mount.d/standby.conf <<'U'
[Unit]
OnSuccess=myagent-hdd-standby.service
Wants=myagent-hdd-links.service
U

[ -e /etc/fstab.before-disk-power ] || cp -p /etc/fstab /etc/fstab.before-disk-power
LINE="UUID=$MYPASSPORT_UUID /mnt/mypassport ntfs noauto,nofail,x-systemd.automount,x-systemd.idle-timeout=$IDLE,x-systemd.device-timeout=15s,uid=1002,gid=1002,umask=022 0 0"
awk -v u="UUID=$MYPASSPORT_UUID" -v line="$LINE" '$1 == u { if (!d) print line; d = 1; next } { print } END { if (!d) print line }' /etc/fstab > /etc/fstab.new
findmnt --verify --tab-file /etc/fstab.new >/dev/null || { findmnt --verify --tab-file /etc/fstab.new; rm /etc/fstab.new; exit 1; }
chmod --reference=/etc/fstab /etc/fstab.new
mv /etc/fstab.new /etc/fstab

systemctl daemon-reload
# 파일 공유가 잠깐씩 쓰고 있으면 해제가 실패하므로 몇 번 다시 해 봅니다
for _ in 1 2 3 4 5; do
  systemctl stop mnt-mypassport.automount mnt-mypassport.mount 2>/dev/null || true
  grep -q ' /mnt/mypassport ' /proc/self/mountinfo || break
  sleep 1
done
if grep -q ' /mnt/mypassport ' /proc/self/mountinfo; then
  systemctl start mnt-mypassport.automount || true
  echo "MyPassport 가 사용 중입니다. 쓰는 프로그램을 닫고 다시 실행하세요 (설정은 재부팅하면 적용됩니다)." >&2
  exit 1
fi
systemctl start mnt-mypassport.automount
echo "설치했습니다. 유휴 $IDLE 뒤 꺼집니다."
