#!/bin/bash
# 집 안에서 쓰는 HTTPS 인증서를 만들고 Apache 에 적용합니다 (라즈베리파이 전용).
#   sudo web-dashboard/https/setup.sh [IP]
# 다시 실행하면 인증 기관(CA)은 그대로 두고 서버 인증서만 새로 만듭니다. 만료 전이나 IP 가 바뀌었을 때
# 실행하면 되고, 기기에 설치한 CA 는 다시 설치하지 않아도 됩니다.
# 개인 키는 /etc/ssl/myagent 에만 둡니다 (root 전용). Git·Drive 백업에 넣지 마세요.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요."; exit 1; }
here=$(dirname "$(readlink -f "$0")")
ip=${1:-$(ip -4 route get 1.1.1.1 | grep -oP 'src \K\S+')}
[[ $ip =~ ^192\.168\.[0-9]+\.[0-9]+$ ]] || { echo "192.168.x.x 주소만 쓸 수 있습니다: $ip"; exit 1; }
host=$(hostname -s)
dir=/etc/ssl/myagent
umask 077
install -d -m 700 "$dir"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

if [ ! -f "$dir/ca.key" ]; then
  # 이름 제한: 이 CA 로는 집 안 주소의 인증서만 만들 수 있어, 키가 유출돼도 다른 사이트를 사칭하지 못합니다
  cat > "$tmp/ca.cnf" <<EOF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = myAgent Home CA ($host)
[ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
nameConstraints = critical,permitted;IP:192.168.0.0/255.255.0.0,permitted;IP:127.0.0.1/255.255.255.255,permitted;DNS:$host,permitted;DNS:$host.local,permitted;DNS:localhost
EOF
  openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/ca.key"
  openssl req -x509 -new -key "$tmp/ca.key" -sha256 -days 3650 -config "$tmp/ca.cnf" -out "$tmp/ca.crt"
  install -m 600 "$tmp/ca.crt" "$dir/ca.crt"
  install -m 600 "$tmp/ca.key" "$dir/ca.key"
fi

cat > "$tmp/server.ext" <<EOF
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = IP:$ip,IP:127.0.0.1,DNS:$host,DNS:$host.local,DNS:localhost
EOF
# 아이폰은 825일이 넘는 서버 인증서를 받아들이지 않습니다
openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/server.key"
openssl req -new -key "$tmp/server.key" -subj "/CN=$ip" -out "$tmp/server.csr"
openssl x509 -req -in "$tmp/server.csr" -CA "$dir/ca.crt" -CAkey "$dir/ca.key" -set_serial "0x$(openssl rand -hex 16)" \
  -days 820 -sha256 -extfile "$tmp/server.ext" -out "$tmp/server.crt" 2>/dev/null
openssl verify -x509_strict -CAfile "$dir/ca.crt" -verify_ip "$ip" "$tmp/server.crt" >/dev/null
install -m 600 "$tmp/server.key" "$dir/server.key"
install -m 600 "$tmp/server.crt" "$dir/server.crt"
install -m 644 "$dir/ca.crt" /var/www/html/myagent-ca.crt   # 기기에 설치할 공개 인증서

site=/etc/apache2/sites-available/000-default.conf
if ! cmp -s "$here/apache.conf" "$site"; then
  backup="$site.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$site" "$backup"
  install -m 644 "$here/apache.conf" "$site"
fi
a2enmod -q ssl headers rewrite proxy proxy_http
if ! apache2ctl configtest; then
  [ -z "${backup:-}" ] || cp -p "$backup" "$site"
  echo "[!] Apache 설정이 잘못되어 적용하지 않았습니다."; exit 1
fi
systemctl reload apache2

echo "[+] https://$ip"
echo "[+] 기기에 설치할 인증서: http://$ip/myagent-ca.crt"
openssl x509 -in "$dir/ca.crt" -noout -fingerprint -sha256
openssl x509 -in "$dir/server.crt" -noout -enddate
