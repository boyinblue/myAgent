#!/bin/bash
# MyPassport(HDD)를 쓸 때만 켜지게 하고, 대시보드의 디스크 켜기/끄기가 부르는 스크립트를 설치합니다. sudo 로 실행하세요.
# 되돌리기: /etc/fstab.before-disk-power 를 /etc/fstab 으로 복사하고 systemctl daemon-reload, 재부팅
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요" >&2; exit 1; }
cd "$(dirname "$0")"
IDLE=${IDLE:-10min}
UUID=D674AA3E74AA20EB
command -v hdparm >/dev/null || { echo "hdparm 이 필요합니다: apt install hdparm" >&2; exit 1; }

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
LINE="UUID=$UUID /mnt/mypassport ntfs noauto,nofail,x-systemd.automount,x-systemd.idle-timeout=$IDLE,x-systemd.device-timeout=15s,uid=1002,gid=1002,umask=022 0 0"
awk -v u="UUID=$UUID" -v line="$LINE" '$1 == u { if (!d) print line; d = 1; next } { print } END { if (!d) print line }' /etc/fstab > /etc/fstab.new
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
