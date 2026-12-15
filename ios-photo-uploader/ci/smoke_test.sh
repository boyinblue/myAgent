#!/bin/bash
# 시뮬레이터에 Release 빌드를 설치·실행하고 15초 뒤에도 살아 있는지 확인합니다. 죽으면 크래시 로그를 출력합니다.
set -euo pipefail
bundle=com.myagent.photos
udid=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
devices = json.load(sys.stdin)["devices"]
phones = [(rt, d["udid"]) for rt, ds in devices.items() if "iOS" in rt for d in ds if d["name"].startswith("iPhone")]
print(sorted(phones)[-1][1])')
echo "시뮬레이터: $udid"

xcodebuild build -quiet -project MyAgentPhotos.xcodeproj -scheme MyAgentPhotos -configuration Release \
  -destination "id=$udid" -derivedDataPath build-sim CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual

xcrun simctl bootstatus "$udid" -b
xcrun simctl install "$udid" build-sim/Build/Products/Release-iphonesimulator/MyAgentPhotos.app
pid=$(xcrun simctl launch "$udid" "$bundle" | awk '{print $NF}')
echo "실행됨: pid $pid"
sleep 15
if kill -0 "$pid" 2>/dev/null; then
  echo "15초 뒤에도 실행 중 — 정상"
  exit 0
fi
echo "::error::앱이 실행 직후 종료되었습니다"
sleep 5
for f in "$HOME"/Library/Logs/DiagnosticReports/MyAgentPhotos-*.ips; do
  [ -f "$f" ] && head -c 20000 "$f"
done
exit 1
