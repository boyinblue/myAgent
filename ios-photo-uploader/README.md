# myAgent 사진 (아이폰 앱)

아이폰 사진 보관함의 사진·동영상을 myAgent 서버(라즈베리파이)로 보내는 앱입니다.

- **기본은 와이파이에서만** 보냅니다. 설정의 "셀룰러 데이터로도 전송"을 켜면 데이터로도 보냅니다.
  (개인용 핫스팟·저데이터 모드의 와이파이는 데이터로 봅니다.)
- **보관함의 모든 사진**을 **최신 촬영일순(`creationDate DESC`)** 으로 보냅니다. 동영상은 설정에서 끌 수 있습니다.
- 집 LAN 주소에 2~3초 안에 닿지 않으면 **외부(ngrok) 주소로 자동 전환**해 계속 보냅니다. (`ngrok-skip-browser-warning: 1` 헤더 + 같은 기기 토큰)
- 홈 화면에 **가상 사무실 · 추천 사진 위젯**(WidgetKit)을 추가할 수 있습니다 → [WIDGET_SETUP.md](WIDGET_SETUP.md)
- **한 번 보낸 사진은 다시 보내지 않습니다.**
  - 앱: 서버가 받았다고 답한 사진의 ID를 기록하고, 앱이 꺼진 사이 진행 중이던 전송도 복구해 겹쳐 보내지 않습니다.
  - 앱을 지웠다 다시 깔아도 기기 ID가 키체인에 남아 있어, 처음 실행 때 서버의 기록(`/api/phone/known`)을 받아 이미 보낸 사진은 건너뜁니다.
  - 서버: (기기 ID, 사진 ID)가 같으면 `already`, 내용(SHA-256)이 이미 사진 인덱스에 있으면 `duplicate` 로 답하고 파일을 다시 저장하지 않습니다.
- **설정 › 원본 파일명 동기화**: 이미 서버에 올라간 사진의 내용(SHA-256)과 아이폰 원래 파일 이름만 보내서(`POST /api/phone/sync-filenames`), 서버에 `IMG_1234.JPG` 같은 카메라 기본 이름으로 저장된 파일을 원래 이름으로 바꿉니다. 사진을 다시 올리지 않으며, 장소·내용을 붙인 이름(`IMG_6861_지스타치킨.JPG` 등)은 그대로 두고 같은 이름이 있으면 덮어쓰지 않습니다.
- **보내는 방식을 고를 수 있습니다**: myAgent API(기본), **SMB**, **SFTP(SSH)**, **FTP**. 아래 "전송 방식" 참고.
- 편집한 사진은 원본을, 라이브 포토는 사진 부분만 보냅니다. iCloud에만 있는 원본은 내려받아 보냅니다.

## 전송 방식

| 방식 | 앱을 닫아도 계속 전송 | 다시 보내지 않는 장치 | 이 라즈베리파이에 넣을 값 |
|---|---|---|---|
| myAgent (기본) | O (iOS 백그라운드 전송) | 앱 기록 + 서버 기록(기기·사진 ID, SHA-256) | `http://192.168.0.21:5000` + 토큰 |
| SMB | 앱이 열려 있거나 iOS가 백그라운드 시간을 줄 때만 | 앱 기록 + 같은 경로·같은 크기 파일 확인 | 주소 `192.168.0.21`, 공유 `SSD`, 폴더 `iPhone`, 사용자 `parksejin` + Samba 비밀번호 |
| SFTP | 〃 | 〃 | 주소 `192.168.0.21`, 폴더 `/mnt/ssd/iPhone`, 사용자 `parksejin` + 로그인 비밀번호 |
| FTP | 〃 (암호화 없음, 집 안에서만) | 〃 | 주소 `192.168.0.21`, 폴더 `/mnt/ssd/iPhone`, 사용자 `parksejin` + 로그인 비밀번호 |

- 어느 방식이든 `<저장 폴더>/<기기 이름>/<연>/<월>/<원래 파일 이름>` 에 저장합니다.
- SMB·SFTP·FTP 는 `<이름>.part` 로 쓴 뒤 이름을 바꿔, 끊긴 파일이 완성본처럼 남지 않습니다.
  같은 이름인데 크기가 다른 파일이 있으면 `<이름>_<해시 8자리>` 로 저장합니다.
- 방식을 바꿔도 앱의 "보낸 사진" 기록은 같이 씁니다. 한 방식으로 보낸 사진은 다른 방식으로 다시 보내지 않습니다.
- SFTP 는 처음 접속한 서버의 호스트 키를 기억하고, 바뀌면 접속을 거부합니다 (설정의 "SSH 호스트 키 초기화"로 다시 기억).
- SMB·SFTP·FTP 로 보낼 때도 myAgent 서버 주소·토큰을 넣어 두면, 전송 뒤 대시보드 사진 스캔을 바로 요청합니다.
  비워 두면 매일 04:30 스캔 때 사진 탭에 나타납니다.
- 백그라운드 URLSession 은 HTTP 만 지원해서, 사진이 많을 때 "앱을 닫아도 계속"이 되는 건 myAgent 방식뿐입니다.

## 서버 준비 (라즈베리파이)

1. 토큰을 만들어 프로젝트 루트 `.env` 에 넣습니다.
   ```bash
   echo "PHONE_UPLOAD_TOKEN=$(openssl rand -hex 24)" >> ~/project/myAgent/.env
   ```
2. 대시보드를 다시 시작합니다 (새 API `/api/phone/*` 를 불러오도록).
3. (선택) 저장 위치는 기본으로 `config.json` 의 첫 번째 사진 매체(`/mnt/ssd`) 아래 `iPhone/<기기 이름>/<연>/<월>/` 입니다.
   바꾸려면 `config.json` 에:
   ```json
   "phone_upload": { "medium": "SSD", "dir": "iPhone" }
   ```
   매체가 연결되어 있지 않으면 서버가 503을 돌려주고 앱은 다음에 다시 시도합니다 (SD카드에 쓰지 않음).
4. 앱이 한 차례 전송을 마치면 서버가 사진 스캔을 시작해 대시보드 사진 탭에 나옵니다.

## 앱 빌드 — Mac 없이 (GitHub Actions + Sideloadly)

1. `ios-photo-uploader/` 를 고쳐 main 에 push 하면 GitHub Actions 의 **iOS 사진 앱 빌드** 워크플로가 돕니다.
   (GitHub › Actions › "iOS 사진 앱 빌드" › Run workflow 로 직접 돌려도 됩니다.)
2. 끝난 실행 화면 아래 Artifacts 의 `MyAgentPhotos-ipa-<번호>` 를 받아 압축을 풀면 `.ipa` 가 나옵니다.
   서명하지 않은 파일이라 그대로는 설치되지 않습니다.
3. Windows PC 에 **iTunes**(애플 웹사이트판, Microsoft Store판 말고)와 **Sideloadly**(sideloadly.io)를 설치합니다.
4. 아이폰을 USB 로 연결하고 Sideloadly 에 `.ipa` 를 끌어 넣은 뒤 Apple ID 를 입력하고 Start.
   - 본인 Apple ID 로 서명해 설치합니다 (무료 계정이면 앱 3개까지, **7일 유효**).
5. 아이폰 › 설정 › 일반 › VPN 및 기기 관리 › 내 Apple ID › **신뢰**.
   iOS 16 이상이면 설정 › 개인정보 보호 및 보안 › **개발자 모드** 도 켜고 재시동해야 합니다.
6. 7일이 지나기 전에 같은 방법으로 다시 설치하면 됩니다. 앱 데이터(전송 기록)는 그대로 남습니다.
   (Sideloadly 의 자동 갱신을 켜 두면 PC 와 아이폰이 같은 와이파이에 있을 때 알아서 연장합니다.)

## 앱 빌드 — Mac 이 있으면

```bash
brew install xcodegen
cd ios-photo-uploader
xcodegen generate
open MyAgentPhotos.xcodeproj
```

Xcode에서 MyAgentPhotos 타깃 › Signing & Capabilities › Team 에 본인 Apple ID를 고르고,
번들 ID(`com.myagent.photos`)가 겹치면 바꾼 뒤 아이폰을 연결해 실행합니다.
무료 Apple ID로 설치한 앱은 7일마다 다시 설치해야 하고, 유료 개발자 계정(또는 TestFlight)은 그런 제한이 없습니다.

## 앱 설정

| 항목 | 값 |
|---|---|
| 집 LAN 주소 | 집 안: `https://192.168.0.21` (또는 `http://192.168.0.21:5000`) — 먼저 2~3초 확인 |
| 외부 주소 (ngrok) | 밖에서도 보낼 때 쓰는 `https://…ngrok-free.dev` (기본값 `https://angelia-nonpapistic-interregionally.ngrok-free.dev`) |
| 토큰 | `.env` 의 `PHONE_UPLOAD_TOKEN` (Bearer 기기 토큰) |
| 대시보드 접속 토큰 (선택) | 위젯이 집 밖에서 사무실·추천 사진을 갱신할 때 쓰는 텔레그램 링크의 `?token=` 값 |
| 기기 이름 | 서버 폴더 이름 (기본: 아이폰 이름) |

집 LAN 주소에 응답이 없으면 외부(ngrok) 주소로 자동 전환합니다. 집 밖(셀룰러)에서 ngrok 으로 보내려면 설정의 **셀룰러 데이터로도 전송**을 켜 두어야 합니다.

처음 열면 사진 접근 권한을 묻습니다. **"전체 접근 허용"** 을 골라야 모든 사진을 보냅니다.
http 내부 주소를 쓰면 "로컬 네트워크" 권한도 허용해 주세요.

## 전송 화면

- **전송 시작 / 일시 정지** 버튼 하나로 켜고 끕니다. 와이파이를 기다리는 중에도 "일시 정지"로 보입니다.
  - 일시 정지하면 보내던 사진도 멈추고, 다시 시작하면 그 사진부터 처음부터 보냅니다.
  - 일시 정지한 상태는 앱을 다시 열어도 유지됩니다. "전송 시작"을 눌러야 다시 보냅니다.
  - "전송 시작"은 여러 번 실패해 건너뛰던 사진도 다시 시도합니다.
- "보내는 중" 목록에 사진마다 미리보기와 진행률이 나옵니다.
- **전송 완료** 줄을 누르면 보관함이 격자로 열립니다. 보낸 사진에는 초록 체크가 붙고, 보낸 것·안 보낸 것만 골라 볼 수 있습니다.
- 서버가 재시작 중이거나(502) 잠시 안 닿으면 실패로 세지 않고 10초 뒤 다시 보냅니다 (계속 안 되면 최대 5분 간격). myAgent 방식만 해당.

## 백그라운드 동작

- 앱을 열어 두면 새 사진이 생길 때마다 바로 보냅니다.
- 이미 맡긴 전송은 앱을 닫아도 iOS가 이어서 보냅니다 (와이파이 전용이면 와이파이가 될 때까지 기다림).
- myAgent 방식은 사진을 미리 꺼내 **최대 200장 · 합계 약 2GB** 까지 iOS에 맡겨 둡니다. 동시에 전송하는 것은 2장입니다.
  맡긴 것이 다 끝나면 iOS가 앱을 잠깐 깨우고, 앱은 다음 묶음을 맡긴 뒤 다시 멈춥니다 (깨우는 시각은 iOS가 정함).
  - 맡겨 둔 만큼 아이폰 임시 공간을 씁니다. 여유 공간이 1GB 이하면 2장씩만 맡깁니다.
- 새로 찍은 사진은 iOS가 틈날 때(주로 충전·와이파이 중) 앱을 깨워 보냅니다. 시각은 iOS가 정합니다.
- 앱 전환기에서 위로 쓸어 올려 강제 종료하면 다음에 앱을 열 때까지 깨우지 않습니다.

## 정리 탭 (`🧹 정리`)

사진 보관함의 중복·비슷한 사진과 연속 사진을 묶음으로 보여 주고, 대표 1장만 남기고 나머지를 아이폰의 **최근 삭제된 항목**(30일 복구 가능)으로 옮깁니다.
**사용자가 묶음의 버튼을 누르고 확인 Alert 에서 승인했을 때만** 지웁니다. 서버에 이미 올라간 파일은 지우지 않습니다.

- **중복·유사** — 서버 분석 결과(`GET /api/phone/cleanup/groups`, 같은 SHA-256 완전 중복 · pHash 비슷한 사진)를 `asset_id` 로 맞춰 보여 주고,
  아직 서버에 없거나 오프라인일 때는 기기에서 **같은 촬영 시각(초) + 같은 화소 크기** 후보를 찾고,
  그 후보에만 온디바이스 **dHash(64비트, 해밍 거리 ≤ 8)** 시각 유사도 검증을 더해 실제로 비슷한 사진끼리만 묶어 보여 줍니다
  (iCloud 전용·단색 사진은 로컬 썸네일을 못 읽어 보류 — 잘못 묶지 않음).
  대표(기본: 서버 추천 / 가장 큰 해상도)를 고르고 **선택 외 정리** → 확인 → `PHAssetChangeRequest.deleteAssets`.
  카드의 보조 빨간 테두리 버튼 **모두 정리**는 남기는 사진 없이 묶음 전체를 지웁니다(확인 창에서 한 번 더 묻습니다).
- **연속 사진** — 기기에서 같은 `burstIdentifier` 또는 **2초 이내 · 같은 화소 크기**로 이어진 촬영을 묶습니다(최대 60장 단위로 나눔).
  대표를 고르고 **GIF 만들고 정리** → 확인 → GIF 를 먼저 만든 뒤에만 나머지를 삭제합니다.
  - 묶음 사진이 모두 서버에 올라가 있으면 `POST /api/phone/bursts/gif` 로 **서버에 GIF 저장**(대시보드 사진 목록에 추가).
    서버 기준 연속 묶음이 아니거나 실패하면 **아이폰 안에서 ImageIO 로 GIF 를 만들어 사진 보관함에 저장**합니다.
  - GIF 만들기가 실패하면 사진은 지우지 않습니다.
- 민감·숨김으로 표시된 서버 사진은 중복·유사 묶음에 넣지 않습니다.

## 서버 API

모두 `Authorization: Bearer <PHONE_UPLOAD_TOKEN>` 헤더가 필요합니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/phone/ping` | 연결·저장 매체 상태 |
| POST | `/api/phone/known` | `{device_id, asset_ids}` → 이미 받은 `asset_ids` |
| PUT | `/api/phone/upload` | 본문 = 파일 그대로. 헤더 `X-Device-Id`, `X-Device-Name`, `X-Asset-Id`, `X-File-Name`, `X-Created-At`, `X-Content-Sha256` (퍼센트 인코딩 가능). 응답 `status`: `saved` / `duplicate` / `already` |
| POST | `/api/phone/sync-done` | `{saved: n}` — n > 0 이면 사진 스캔 시작 |
| GET | `/api/phone/cleanup/groups?device_id=…` | 이 기기가 올린 사진을 서버 사진 인덱스와 맞춘 중복(`duplicates`: 같은 SHA-256 `asset_ids`) · 유사(`similar`: pHash 묶음 `asset_ids`, `best_asset_id`) 묶음. 민감·숨김 제외. 묶음만 알려 주고 지우지 않음 |
| POST | `/api/phone/bursts/gif` | `{device_id, asset_ids, keep_asset_id, max_distance?, max_gap?, size?, delay_ms?}` → 연속 사진 묶음으로 서버에 GIF 저장 (`gif_id`, `path`, `existing`, `frames`). 서버 원본은 그대로. 실패 `error_code`: `not_uploaded`(409) · `not_burst`(400) · `source_missing` · `busy` · `db_busy` |

## 홈 화면 위젯 (가상 사무실 · 추천 사진)

- **가상 사무실** (Small/Medium): 일하는 중·취침·퇴근 직원 수와 Pixel · Porter · Scribe 등 주요 직원 상태·역할·진행 문구, 마지막 갱신 시각
- **추천 사진** (Small/Medium): `sort=weight` 선호도 추천 사진 썸네일(로컬 캐시)과 촬영일·대표 태그 한 줄 (민감 사진 제외)
- App Group `group.com.myagent.photos` 로 메인 앱과 캐시를 나누고, 위젯 TimelineProvider 가 15분/30분마다 스스로 갱신합니다.
- 두 위젯 모두 **위젯 편집**(홈 화면 위젯 길게 누르기 › 위젯 편집)에서 집 LAN 주소·외부 주소·기기 토큰·대시보드 토큰을 직접 넣을 수 있습니다. App Group 이 `nil` 인 Sideloadly + 무료 Apple ID 환경에서도 이 값으로 동작하며, 앱 설정의 “위젯 데이터 지금 새로고침” 아래에 `App Group: 연결됨 / 없음` 진단 줄이 표시됩니다.
- 위젯 타깃은 `project.yml` 에 들어 있어 iOS 빌드 워크플로가 앱과 함께 빌드합니다. 자세한 설정·설치는 [WIDGET_SETUP.md](WIDGET_SETUP.md) 에 있습니다.
- 앱을 Sideloadly로 설치할 때는 **Advanced Options › Remove App Extensions** 를 체크 해제해야 위젯 확장(`MyAgentPhotosWidget.appex`)이 들어갑니다.
