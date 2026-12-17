#!/bin/bash
# MyPassport 의 Samba 공유가 꺼진 디스크를 깨우지 않게 합니다. install.sh 다음에 sudo 로 실행하세요.
# 윈도우는 연결된 네트워크 드라이브의 용량을 10초쯤마다 물어보므로, 공유가 디스크를 바로 가리키면 꺼질 수 없습니다.
# 그래서 공유는 디스크 안 폴더들로 가는 링크만 있는 폴더를 가리킵니다. PC 에서 보는 경로(\\서버\MyPassport\Pictures)는 그대로입니다.
# 되돌리기: /etc/samba/smb.conf.before-disk-power 를 smb.conf 로 복사하고 systemctl reload smbd
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요" >&2; exit 1; }
cd "$(dirname "$0")"
CONF=/etc/samba/smb.conf
SHARE=/srv/mypassport-share
install -o root -g root -m 755 myagent-disk-dfree /usr/local/bin/myagent-disk-dfree
install -d -o root -g root -m 755 "$SHARE"   # root 소유: 공유 맨 위(SD카드)에는 실수로 파일을 넣을 수 없음
rm -f "$SHARE/files"
ls /mnt/mypassport/ >/dev/null   # 켜서 링크를 만듭니다
/usr/local/sbin/myagent-disk links mypassport
[ -e "$CONF.before-disk-power" ] || cp -p "$CONF" "$CONF.before-disk-power"
python3 -I - "$CONF" "$SHARE" <<'P'
import re, sys
conf, share = sys.argv[1:]
s = open(conf, encoding="utf-8").read()
# 심볼릭 링크를 따라가는 것은 이 공유에서만 켭니다 (wide links 는 공유별, 아래 전역 값은 그것을 허용만 함)
if "allow insecure wide links" not in s:
    s = re.sub(r"(?m)^\[global\][^\n]*\n", lambda m: m[0] + "   allow insecure wide links = yes\n", s, count=1)
m = re.search(r"(?ms)^\[MyPassport\]\n.*?(?=^\[|\Z)", s)
sec = re.sub(r"(?m)^\s*(wide links|dfree command)\s*=.*\n", "", m[0])
sec = re.sub(r"(?m)^(\s*)path\s*=.*$", rf"\1path = {share}\n\1wide links = yes\n\1dfree command = /usr/local/bin/myagent-disk-dfree", sec)
open(conf + ".new", "w", encoding="utf-8").write(s[:m.start()] + sec + s[m.end():])
P
testparm -s "$CONF.new" >/dev/null 2>&1 || { testparm -s "$CONF.new"; rm "$CONF.new"; exit 1; }
chmod --reference="$CONF" "$CONF.new"; mv "$CONF.new" "$CONF"
systemctl reload smbd
smbcontrol smbd close-share MyPassport   # 연결돼 있던 PC 는 새 설정으로 저절로 다시 연결됩니다
echo "적용했습니다."
