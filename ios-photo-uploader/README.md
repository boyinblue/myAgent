# myAgent 사진 (아이폰 앱)

아이폰 사진 보관함의 사진·동영상을 myAgent 서버(라즈베리파이)로 보내는 앱입니다.

- **기본은 와이파이에서만** 보냅니다. 설정의 "셀룰러 데이터로도 전송"을 켜면 데이터로도 보냅니다.
  (개인용 핫스팟·저데이터 모드의 와이파이는 데이터로 봅니다.)
- **보관함의 모든 사진**을 최근 것부터 보냅니다. 동영상은 설정에서 끌 수 있습니다.
- **한 번 보낸 사진은 다시 보내지 않습니다.**
  - 앱: 서버가 받았다고 답한 사진의 ID를 기록하고, 앱이 꺼진 사이 진행 중이던 전송도 복구해 겹쳐 보내지 않습니다.
  - 앱을 지웠다 다시 깔아도 기기 ID가 키체인에 남아 있어, 처음 실행 때 서버의 기록(`/api/phone/known`)을 받아 이미 보낸 사진은 건너뜁니다.
  - 서버: (기기 ID, 사진 ID)가 같으면 `already`, 내용(SHA-256)이 이미 사진 인덱스에 있으면 `duplicate` 로 답하고 파일을 다시 저장하지 않습니다.
- **보내는 방식**을 고를 수 있습니다: myAgent API(기본), **SMB**, **SFTP(SSH)**, **FTP**. 아래 "전송 방식" 참고.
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
| 서버 주소 | 집 안: `http://<라즈베리파이 IP>:5000` / 밖에서도: ngrok 등 `https://…` 주소 |
| 토큰 | `.env` 의 `PHONE_UPLOAD_TOKEN` |
| 기기 이름 | 서버 폴더 이름 (기본: 아이폰 이름) |

처음 열면 사진 접근 권한을 묻습니다. **"전체 접근 허용"** 을 골라야 모든 사진을 보냅니다.
http 내부 주소를 쓰면 "로컬 네트워크" 권한도 허용해 주세요.

## 백그라운드 동작

- 앱을 열어 두면 새 사진이 생길 때마다 바로 보냅니다.
- 이미 맡긴 전송은 앱을 닫아도 iOS가 이어서 보냅니다 (와이파이 전용이면 와이파이가 될 때까지 기다림).
- 새로 찍은 사진은 iOS가 틈날 때(주로 충전·와이파이 중) 앱을 깨워 보냅니다. 시각은 iOS가 정합니다.
- 앱 전환기에서 위로 쓸어 올려 강제 종료하면 다음에 앱을 열 때까지 깨우지 않습니다.

## 서버 API

모두 `Authorization: Bearer <PHONE_UPLOAD_TOKEN>` 헤더가 필요합니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/phone/ping` | 연결·저장 매체 상태 |
| POST | `/api/phone/known` | `{device_id, asset_ids}` → 이미 받은 `asset_ids` |
| PUT | `/api/phone/upload` | 본문 = 파일 그대로. 헤더 `X-Device-Id`, `X-Device-Name`, `X-Asset-Id`, `X-File-Name`, `X-Created-At`, `X-Content-Sha256` (퍼센트 인코딩 가능). 응답 `status`: `saved` / `duplicate` / `already` |
| POST | `/api/phone/sync-done` | `{saved: n}` — n > 0 이면 사진 스캔 시작 |
