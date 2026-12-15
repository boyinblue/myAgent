#!/bin/bash
# 앱과 내장 프레임워크가 쓰는 @rpath 라이브러리가 모두 앱의 Frameworks 폴더에 있는지 확인합니다.
# 빠져 있으면 빌드는 성공해도 아이폰에서 실행하자마자 죽습니다.
set -euo pipefail
app="$1"
exe="$app/$(basename "$app" .app)"
test -f "$exe"
missing=0

check() {
  local deps lib
  deps=$(otool -L "$1")
  while read -r lib; do
    [ -n "$lib" ] || continue
    case "$lib" in @rpath/libswift*) continue ;; esac   # iOS에 들어 있는 Swift 런타임
    if [ -e "$app/Frameworks/${lib#@rpath/}" ]; then
      echo "OK    $lib"
    else
      echo "없음  $lib ($(basename "$1") 가 사용)"
      missing=1
    fi
  done <<< "$(printf '%s\n' "$deps" | awk '$1 ~ /^@rpath\// {print $1}' | sort -u)"
}

check "$exe"
for fw in "$app"/Frameworks/*.framework; do
  [ -d "$fw" ] || continue
  check "$fw/$(basename "$fw" .framework)"
done
if [ "$missing" -ne 0 ]; then
  echo "::error::앱에 들어 있지 않은 동적 라이브러리가 있습니다 (project.yml 의 embed: true 확인)"
  exit 1
fi
