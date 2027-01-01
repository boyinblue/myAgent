# 웹 대시보드

포트포워딩 없이 ngrok을 통해 임시로 웹 대시보드에 접속할 수 있습니다.

또한 Windows 환경에서는 작업 스케줄러를 이용하여 웹 대시보드를 백그라운드에서 자동 실행할 수 있습니다.

## 사전 요구사항

### 1. ngrok 설치

```powershell
# Windows (Chocolatey)
choco install ngrok

# 또는 https://ngrok.com/download 에서 다운로드
```

기본으로 무료 계정의 고정 dev 도메인 `angelia-nonpapistic-interregionally.ngrok-free.dev`에 터널을 열기 때문에 대시보드를 다시 시작해도 같은 주소로 접속됩니다. 다른 고정 도메인을 쓰려면 `.env`에 `NGROK_DOMAIN=내도메인.ngrok-free.dev`를 넣습니다(`https://`와 앞뒤 공백은 자동으로 정리). ngrok agent v3.16.0 이상은 `--url`, 그 이전 v3는 `--domain` 플래그를 자동으로 고릅니다(`--domain`은 v3.16.0부터 deprecated이지만 모든 v3 agent에서 계속 동작).

### 2. Python 패키지 설치

```powershell
pip install Flask requests python-dotenv
```

### 3. 환경 변수 설정

프로젝트 루트의 `.env` 파일에 다음 내용을 추가합니다.

```env
FLASK_SECRET_KEY=your-secret-key-here
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_CHAT_ID=your-chat-id
```

## 파일 구조

```text
myAgent/
├── .venv/
│   └── Scripts/
│       ├── python.exe
│       └── pythonw.exe
│
└── web-dashboard/
    ├── app.py
    ├── start.py
    ├── launch_hidden.py
    └── start.log
```

| 파일 | 설명 |
|------|------|
| `app.py` | Flask 웹 대시보드 애플리케이션 |
| `start.py` | 웹 서버 시작 스크립트. DB 마이그레이션 및 시작 시 자동 크롤링 확인 수행 |
| `launch_hidden.py` | 콘솔 창 없이 웹 서버를 백그라운드에서 실행하는 런처 |
| `office.py` | Dashboard 탭 사무실 API (`/api/office`). 서비스별 작업 중·취침·퇴근 상태 |
| `static/office.js` | 3D 사무실 화면 (three.js CDN 사용) |
| `backup.py` | Settings 탭 Drive 백업·복원 API (`/api/backup`, ⚙️ 백업 드라이브 설정 `/api/backup/config`·`/api/disks/config`·📁 `/api/disks/browse`, 관리자 전용). 실제 작업은 `tools/drive_backup.py` |
| `static/backup.js` | Settings 탭 Drive 백업·복원 및 ⚙️ 백업 드라이브 설정 화면 |
| `external_access.py` | 🌐 외부 접속 시도 감지 → 1시간 주기 텔레그램 요약 알림, 관리자 설정 API (`/api/external-alert/config`) |
| `ip_block.py` | 🛡️ 스캔 경로 자동 차단(`before_request`, 403) · IP/CIDR 블랙리스트 관리자 API (`/api/ip-block/*`) |
| `access_log.py` | 🕘 외부 접속 시도 이력(최대 500건·30일 보관) 조회·비우기 관리자 API (`/api/external-access/history`) |
| `history.py` | History 탭 API (`/api/history`). 가족 연표의 인물·시점 |
| `static/history.js` | History 탭 화면 (연표 그래프, 시점 등록 창) |
| `iphone_usb.py` | Settings 탭 📱 iPhone USB 자동 복사 API (`/api/iphone-usb/*`, 관리자 전용). UDID 별 별칭·하위 폴더·자동 복사 설정, 진행 상태, 수동 복사 |
| `static/iphone_usb.js` | Settings 탭 iPhone USB 자동 복사 화면 (Porter 상태도 이 상태 JSON 을 읽습니다) |
| `mails.py` | 메일 탭 API (`/api/mails`, 관리자 전용). Data 디스크 `Mails` 폴더의 `.eml` 을 색인·검색하고, 관리자가 메일을 삭제 |
| `static/mails.js`·`mails.css` | 메일 탭 화면 |
| `photo_albums.py` | 📚 앨범 API (`/api/photos/albums`). 연도·월은 촬영일로 저절로, 주제 앨범은 관리자가 이름+태그로 만듭니다(사진 › 👁 보기 › 📚 앨범). 아이폰 앱의 앨범 보기·키워드 검색·삭제·삭제 동기화(`/api/phone/albums*`·`/api/phone/photos/*`·`/api/phone/deleted`)도 여기 있습니다. 앱 로그인(`/api/phone/login`·`/api/phone/session`)은 `app.py`에 있습니다 |
| `pc_inbox.py` | 📥 받은 파일함 API (`GET`·`PUT /api/phone/file`, 기기 토큰). PC 탐색기의 'myAgent로 전송'(toolbox 저장소)이 보낸 일반 파일을 폴더 구조 그대로 저장합니다. 사진·동영상은 `/api/phone/upload`로 갑니다. 위치는 `config.json`의 `pc_inbox`(`medium`·`dir`), 없으면 여유가 가장 많은 사진 매체의 `받은파일/`. 사진·동영상 업로드(아이폰·PC·웹)도 같은 방식으로 여유가 가장 많은 매체에 저장하며, `phone_upload.medium`을 적으면 그 매체로 고정합니다 |
| `voice.py` | 🎙️ 아이폰 앱 녹음 업로드·음성 메모 API (`/api/voice/*`). 업로드는 Bearer 기기 토큰·로그인 사용자, 목록·재생·재전사·삭제는 관리자 전용 |
| `static/voice_notes.js`·`voice_notes.css` | Settings 탭 🎙️ 음성 메모 카드 (목록·재생·전사 글·복사·재전사·삭제) |
| `homepage.py`·`templates/homepage/` | `/homepage` 옛 제로보드 홈페이지 복원 |
| `start.log` | 백그라운드 실행 시 시작 메시지, 서버 로그 및 오류 기록 |
| `python.exe` | 일반 Python 실행 파일. 콘솔 창 표시 |
| `pythonw.exe` | 콘솔 창 없이 Python 프로그램 실행 |

## Dashboard 탭의 사무실

이 PC에서 도는 서비스를 직원으로 보여줍니다. 작업이 있으면 출근해서 일하고, 끝나면 5분 동안 자리에서 자다가
그 사이 새 작업이 없으면 퇴근합니다. 직원을 추가하려면 `office.py`의 `STAFF`와 `static/office.js`의 `LOOKS`에 넣습니다 (자리는 5칸×2줄 = 10개라, 더 늘리려면 `office.js`의 `ROWS`에 줄을 추가).

| 직원 | 서비스 | 작업 중으로 보는 기준 |
|------|--------|------|
| Crawler | 콘텐츠 수집 | `.runtime/crawler.lock` |
| Pixel | 이미지 분석 | `.runtime/photo_ai.lock` |
| Scout | 사진 스캔 | `.runtime/photo_scan.lock` |
| Reel | 동영상 변환 | `.runtime/video_transcode.lock`, 재생용 변환 |
| Cloud | Drive·SD카드 백업 | `.runtime/drive_backup.lock`, `.runtime/disk_backup.lock` |
| Porter | 아이폰 사진 접수 | 최근 1분 안에 받은 사진 |
| Echo | 텔레그램 응대 | 최근 20초 안의 챗봇 응답 |
| Scribe | 동영상 음성 자막 | `.runtime/photo_stt.lock` |
| Face | 인물 라벨링(얼굴 스캔) | 얼굴 스캔 진행 상태 (PC GPU + Pi CPU 병렬 / 폴백) |
| 보안관 | 네트워크 보안 | 최근 1시간 차단(경계) 또는 외부 접속 알림·자동 차단 가동(감시 중). 외부 IP 상세는 관리자만 |

Pixel이 분석하는 동안에는 지금 보고 있는 사진을 작게 줄여 생각 말풍선에 보여줍니다 (`.runtime/photo_ai_current`에 적힌 사진, 민감 사진은 제외).
Porter는 받고 있는 사진 대신 직전에 받은 사진·동영상을 생각 말풍선에 보여줍니다 (`phone_uploads`에서 가장 최근 것, 민감 사진은 제외).
아이폰 앱이 새 사진·동영상을 보내면 Porter가 바로 인덱싱해 `Pixel`(동영상은 `Scribe`도)에게 건네고, 3D 사무실에서 Porter 책상에서 대상 직원 책상으로 패킷이 날아갑니다.
동시에 `photo_ai`(AI 분석)·`photo_stt`(동영상 음성 인식)가 실제로 돌고, 이미 작업 중이면 중복 실행하지 않습니다. 자리는 `Pixel`–`Porter`–`Scribe` 순으로 나란히 앉습니다.

자리(또는 목록의 "부르기")를 누르면 그 서비스를 바로 시작합니다. 할 일이 없으면 와서 자다가 5분 뒤 퇴근합니다.
Crawler·Porter·Echo 외에는 관리자 로그인이 필요합니다. Porter와 Echo는 각각 아이폰 앱과 텔레그램에서 일이 들어와야 합니다.

사무실 아래에는 사진 디스크(`config.json`의 `photo_index.media`)의 용량·상태와 Health Check 결과를 간략하게 보여줍니다.
디스크 이름 옆의 USB 2.0/3.0은 디스크 규격이 아니라 지금 맺어진 연결 속도입니다. 2.0 허브에 꽂으면 2.0으로 나옵니다.
SSD 용량 막대는 90%부터 노란색, 95%부터 빨간색입니다. Health Check는 서버가 5분마다 새로 검사한 결과를 누구나 보고, "다시 검사"는 관리자만 할 수 있습니다.

- **Gemini API**: 챗봇과 사진 정리가 Gemini를 부를 때 받은 응답(`tools/gemini_status.py`, `.runtime/gemini_status.json`)으로 한도 도달·인증 실패를 보여줍니다. 검사하려고 따로 호출하지 않으므로 마지막 실제 호출 때의 상태입니다. 다른 모델로 넘어가 성공했으면 "주의"입니다.
- **Disk 수명** (Data 디스크): 디스크 관리자(UDisks)가 읽어 둔 SMART 값입니다. 남은 수명 지표가 10% 이하이거나 누적 쓰기가 보증량의 90%를 넘거나 오류가 있으면 "주의"입니다.
- **사진 날짜**: 최근 7일 동안 들어온 촬영일 없는 사진이 연도를 알 수 없는 폴더에 있고 수정일이 같은 1분 안에 20장 이상 몰려 있으면 "주의"입니다. 복사한 날이 사진 날짜로 쓰인 것이니, `22년도/2211`이나 `2022/11`처럼 연·월이 있는 폴더로 옮기면 그 날짜에서 빠집니다.

## 사진 디스크 백업

`tools/disk_backup.py`가 Data 디스크를 Backup 디스크(`config.json`의 `photo_index.backup`)로 매일 05:30에 복사합니다
(`myagent-disk-backup.timer`, 로그 `logs/disk_backup.log`). 두 디스크의 UUID가 설정과 맞게 마운트되어 있을 때만 실행합니다.
Data에서 폴더 이름을 바꾸거나 옮긴 파일은 다시 복사하지 않고 Backup 디스크에서도 위치만 바꿉니다(이름·크기·수정 시각이 같고 짝이 하나뿐일 때).
지우거나 바꾼 파일은 Backup 디스크의 `.backup_deleted/<시각>/`에 30일 보관하며, 2차 백업까지 성공하면 이 보관분을 2차 디스크로 넘겨 공간을 비웁니다. 한 번에 2,000개 넘게 지워지거나
공간이 모자라면 멈추고 텔레그램으로 알립니다. 확인만 하려면 `--dry-run`, 많은 삭제가 맞다면 `--force`를 붙여 실행하세요.

`photo_index.backup2`(MyPassport)를 설정하면 Data 디스크를 그 디스크의 `myAgent_backup/`으로 한 번 더 복사하고,
`data2/Pictures`는 `myAgent_backup/data2/Pictures/`에 복사합니다(Data의 `Pictures`와 섞이지 않게 나눔). 이 폴더 밖의 파일은 건드리지 않으며, `MyPassport` 파일 공유에도 보이지 않습니다.
Backup 디스크는 Samba에 `Backup`이라는 읽기 전용 공유(`path = /mnt/data`, `read only = yes`)로 엽니다.

사무실의 Cloud가 담당합니다. 팝업에서 마지막 결과를 보여 주고, 부르면 SD카드 백업 뒤에 Drive 백업을 이어서 합니다.

## Drive 백업과 복원

`tools/drive_backup.py`가 글·비공개 글·DB·글 이미지·`config.json`을 매일 12:30에 Google Drive `[Projects]/myAgent_archive`로 올립니다
(`myagent-drive-backup.timer`, rclone의 `gdrive` 리모트 사용). 소스 코드는 GitHub가 맡으므로 올리지 않습니다.
`.env`와 `credentials/`는 어디에도 백업되지 않으니 따로 보관하세요. `config.json`은 Drive에 그대로 올라가므로 비밀번호·토큰은
적지 말고 `.env`에 두세요. 실패하면 텔레그램으로 알립니다.
아이폰 사진을 받는 동안에는 전송이 느려지지 않게 기다렸다가 올립니다 (최대 6시간).

복원은 Settings 탭의 "백업에서 복원하기"나 `python tools/drive_backup.py restore`로 직접 할 때만 합니다. 최근 14일의 시점을 고를 수 있고,
복원 전 데이터는 `backups/restore/`에 보관되어 되돌릴 수 있습니다. `config.json`은 복원 화면에 없으니 필요할 때 Drive의
`config/config.json`(이전 버전은 `_history/<시각>/config/`)을 직접 받아 쓰세요. 크롤링·사진 분석처럼 그 데이터를 쓰는 작업이 있으면 복원하지 않습니다.

Settings 탭 **⚙️ 백업 드라이브 설정**(관리자 전용, `GET/PUT /api/backup/config`·`/api/disks/config`)에서 `config.json`의
`drive_backup` 섹션(없으면 기본값)을 웹으로 바꿀 수 있습니다 — Google Drive rclone 경로(`remote`), `_history` 보관 일수(`keep_days`),
복원 전 안전 사본 개수(`keep_safety`), 급감 보호 비율(`shrink_limit`), 아이폰 전송 종료 대기(`phone_quiet_min`),
자동 백업 켜기(`enabled`, 끄면 `backup --auto`만 정상 스킵). 같은 패널에서 외장 `Backup` 디스크의 라벨·마운트 경로·UUID
(`photo_index.backup`)도 저장만 합니다(포맷·마운트 등 디스크 작업 없음). `MYAGENT_BACKUP_*` 환경변수가 있으면 그 값이 우선합니다.

외장 Backup 디스크 설정의 **📁 /mnt 탐색** 버튼은 `GET /api/disks/browse?path=...`(관리자 전용)로 `/mnt` 아래 폴더와 마운트된
드라이브를 **읽기 전용**으로 둘러봅니다(마운트·언마운트·포맷·삭제 없음). 각 항목은 이름·경로·마운트 여부·파일시스템 유형,
가능하면 라벨·UUID·크기·여유 공간과 디스크 매체 종류(`media_type` `SD`·`NVMe`·`SSD`·`HDD`, `media_label` `SD 카드`·`NVMe SSD`·`SSD`·`HDD` —
확인할 수 없으면 null)를 돌려주고, 항목을 누르면 마운트 경로·라벨·UUID 입력칸에 채워집니다. 사무실 디스크 줄(`/api/office` 의 `storage`)과
탐색 목록 모두 이름 옆에 같은 매체 배지를 보여 줍니다.
`..`·심볼릭 링크로 `/mnt` 밖을 가리키는 경로는 거절·제외합니다. 시험용 기본 루트는 `MYAGENT_DISK_BROWSE_ROOT`.

## 🌐 외부 접속 알림

외부(공인 IP)에서 들어온 접속 시도를 모아 두었다가 1시간(`interval_seconds`, 기본 3600초)마다 텔레그램으로 요약 1통만 보냅니다.
내부 기준은 루프백·사설망(`127/8`·`10/8`·`172.16/12`·`192.168/16`)·`::1`·`fc00::/7`·`fe80::/10` 이고,
`trust_tailscale: true` 면 `100.64.0.0/10` 도 내부로 봅니다. `/static/*`·`/favicon.ico`·`/api/health` 는 제외합니다.
첫 화면(`/`)·`/dashboard`·`/robots.txt`·`/sitemap.xml`·`/ads.txt`·`/.well-known/security.txt` 를 읽기만 하고 정상 응답으로 끝난
흔한 방문도 알리지 않습니다(접속 시도 이력에는 남고, `all_external` 모드에서는 알립니다).
새 IP 자동 차단은 요약을 기다리지 않고 그 자리에서 바로 1통 보냅니다(아래 `ip_block.py`).
`mode` 기본 `unauth_only` 는 미인증 요청·`/api/auth/login` 시도·401/403 차단만 알리고, `all_external` 은 모든 외부 요청을 알립니다.
설정은 `config.json` 의 `external_access_alert` 섹션(또는 Settings 탭 관리자 설정 `GET/PUT /api/external-alert/config`),
발송에는 환경변수 `TELEGRAM_BOT_TOKEN`·`TELEGRAM_CHAT_ID` 를 씁니다(없으면 기록만 하고 조용히 스킵).
주기 발송 데몬 스레드는 `start.py` 가 서버를 시작할 때 켜집니다. 모은 기록과 구간 시작 시각은
`.runtime/external_access_pending.json` 에 보존해, 대시보드가 재시작돼도 이어서 셉니다.

### 🛡️ 스캔 경로 자동 차단 · IP 블랙리스트 (`ip_block.py`)

`/.env`·`/.bash_history`·`/.git/config`·`/wp-admin`·`/xmlrpc.php`·`/phpmyadmin` 처럼 취약점 스캔 경로로
외부 IP 가 들어오면 로그인 관문보다 먼저 실행되는 `before_request` 훅에서 바로 `403 Forbidden` 을 돌려주고
그 IP 를 자동 차단 목록에 올립니다(`/.runtime/ip_blocks.json`, `MYAGENT_IP_BLOCK_PATH` 로 변경).
설정은 `config.json` 의 `ip_block` 섹션(`auto_block_enabled` · `auto_block_hours` 1~8760 · `notify_on_block`)이고,
신규 IP 가 자동 차단될 때만 텔레그램 안내 1통을 보내며 이후에는 알림 없이 403 으로 막습니다.
차단·자동 차단으로 403 을 돌려준 요청은 요약 알림 버퍼에 쌓지 않습니다.
내부망·루프백(Tailscale 옵션 포함) IP 와 관리자 로그인 세션은 차단하지 않으며, 수동 차단에서도 내부 대상은 400 으로 거부합니다.
관리자 API: `GET /api/ip-block/list` · `POST /api/ip-block/add` `{target, hours, reason}` · `POST /api/ip-block/remove` `{target}` ·
`PUT /api/ip-block/config`. Settings 탭 → 🌐 외부 접속 알림 카드(관리자 전용)에서 설정·수동 차단·목록 해제를 할 수 있습니다.

### 🕘 접속 시도 이력 (`access_log.py`)

외부 IP 의 접속 시도를 최대 500건·30일까지 `.runtime/access_log.json`(`MYAGENT_ACCESS_LOG_PATH`)에 남깁니다.
`outcome` 은 `normal`(허용/미인증 — 1분 알림과 같은 기준) · `auto_blocked`(스캔 경로 자동 차단) · `blocked`(차단된 IP 의 재접속)이고,
각 항목은 `ts`·`ip`·`method`·`path`·`status_code`·`outcome`·`user_agent`·`note` 를 가집니다.
관리자 API: `GET /api/external-access/history?limit=100&ip=<검색>&outcome=all|normal|auto_blocked|blocked`(최근 이벤트 + IP별 요약·현재 차단 여부),
`POST /api/external-access/history/clear`(`{ip}` 로 한 IP 만, 빈 본문으로 전체 삭제). 설정 카드의 `IP별 요약` 에서 IP 옆 `차단`/`해제` 버튼으로 바로 블랙리스트에 넣거나 뺄 수 있습니다.

## History 탭 (가족 연표)

사람마다 세로선 하나, 등록한 시점마다 점 하나이고, 점에서 오른쪽으로 선을 이어 대표사진을 보여줍니다.
`＋ 시점 등록`이나 사진 크게 보기의 `📍 History에 등록`으로 넣습니다. 날짜는 `2015`, `2015-03`처럼 아는 데까지만 적어도 됩니다.
이름과 생일은 `인물 설정`에서 고칩니다. `photo_index.db`의 `history_people`·`history_events`·`history_event_people`에 저장합니다.
시점이 몰린 때는 간격을 벌리고 긴 공백은 줄이므로 연도 눈금 간격은 일정하지 않습니다.

## 메일 탭 (관리자 전용)

Data 디스크의 `Mails` 폴더(하위 폴더 포함)에 있는 `.eml` 을 폴더·연도·첨부 여부로 거르고, 제목·사람·본문·첨부 이름으로 검색합니다.
다른 폴더를 쓰려면 `config.json` 에 `"mails": {"path": "/경로"}` 를 넣습니다. 원본 메일은 고치지 않습니다.
모든 `/api/mails/*` 는 관리자 전용입니다 — 비로그인은 401 `login_required`, 로그인한 비관리자는 403 `admin_required` 이며,
비관리자 화면에는 메일 탭·메일 패널·날짜 페이지의 메일 목록이 아예 렌더되지 않습니다.

- 탭을 열면 새로 생기거나 바뀐 메일만 읽어 `.runtime/mails.db` 에 색인합니다(본문 포함, 본인만 읽기 권한). 지워도 다시 만듭니다.
- 날짜 페이지의 **🔗 그날의 링크** 카드에 그날 쓴 글·연결된 블로그 글과 함께 그날 이메일이 나옵니다. 누르면 메일 탭에서 열립니다.
- 내용이 똑같은 파일이 여러 폴더에 있으면 "모든 폴더" 목록에는 한 번만 나옵니다.
- 본문 HTML 은 스크립트·폼을 걷어 내고 스크립트가 막힌 iframe 에 보여 줍니다. 외부 이미지는 발신자가 열람을 알 수 있어
  **이미지 표시** 를 눌러야 불러옵니다.
- **삭제(관리자)**: 메일 상세의 `🗑️ 삭제` 는 확인을 거쳐 `DELETE /api/mails/<id>` 를 부릅니다. 그 메일과 내용이 같은 사본 `.eml` 파일을 모두 지우고
  색인에서 뺍니다. 지운 내용의 해시는 `mails.db` 의 `deleted_mails` 에 남겨, 폴더를 다시 훑어 파일이 다시 나타나도 목록에 되살아나지 않습니다.

## 🎙️ 음성 메모 (관리자 전용)

아이폰 `MyAgentPhotos` 앱의 녹음 탭·위젯이 `POST /api/voice/upload` 로 올린 녹음은
`.runtime/voice_notes/YYYY-MM/voice_YYYYMMDD_HHMMSS_<id>.<ext>` 와 `index.json` 에 저장됩니다.
**설정 → 🔐 관리자 전용 → 🎙️ 음성 메모** 타일을 누르면 목록(최신순)이 열리고, 항목마다
녹음 시각·길이·용량·파일명, 전사 상태 배지(`전사 완료`/`전사 대기`/`전사 실패`),
`<audio controls preload="metadata">` 재생기(`/api/voice/<id>/audio`, Range 지원), 전사 글(펼쳐 보기·📋 복사),
`🔄 재전사`, `🗑️ 삭제` 가 있습니다. `🔄 새로고침` 으로 목록을 다시 읽습니다.

- `/api/voice/list` · `/api/voice/<id>/audio` · `DELETE /api/voice/<id>` · `POST /api/voice/<id>/transcribe` 는
  모두 관리자 전용입니다 — 비로그인은 401 `login_required`, 로그인한 비관리자는 403 `admin_required`.
  비관리자 HTML 에는 타일·카드·`voice_notes.js`·`voice_notes.css` 가 렌더되지 않습니다.
- 업로드 뒤 Whisper(`tools/photo_stt.py`) 전사는 백그라운드에서 시도되고, 실패해도 파일은 그대로 남습니다.
  `🔄 재전사` 는 누른 녹음만 다시 전사하며(`POST .../transcribe`), 같은 녹음이 이미 전사 중이면 409 입니다.
  전사 실패 시 이전 전사 글은 지우지 않고 남깁니다.
- `🗑️ 삭제` 는 확인 창 뒤 녹음 파일·전사 글을 함께 지우며 되돌릴 수 없습니다.
- 관리자 세션이 끝나면 화면이 목록·재생기를 비웁니다.

## 옛 홈페이지 (`/homepage`)

2005~2006년에 제로보드로 운영하던 홈페이지를 `homepage.py`가 옛 스킨 이미지로 다시 보여줍니다. 대시보드 로그인이 필요합니다.

- **집 LAN 전용**: `https://192.168.0.21/homepage`처럼 내부 주소로만 열립니다. 외부 IP나 외부 도메인(duckdns·ngrok)으로 접속하면 관리자여도 404입니다.
- **원본**: `/mnt/mypassport/Homepage` (`config.json`의 `homepage.path`로 변경). 읽기만 하고, 디스크가 꺼져 있으면 첫 화면이 몇 초 늦습니다.
- **글**: 원본에 MySQL 덤프가 없어 첨부파일마다 글을 하나씩 만들었습니다. 제목은 파일 이름, 날짜는 파일 시각(복사하며 9시간 밀린 것은 보정)입니다.
- **권한**: 옛 메뉴의 `[Private]`(Diary·Calendar·Images·Memo·Etc·Link)와 글쓰기·삭제는 관리자만, 방명록과 댓글은 로그인한 사람 누구나 됩니다.
  2005년의 `.exe`·`.zip` 같은 파일은 관리자만 내려받습니다.
- **저장**: 새 글은 `data/homepage.db`, 새 첨부파일은 `data/homepage_files/`. Drive 백업에는 들어가지 않습니다.
- 옛 PHP는 SQL 인젝션과 웹 파일 편집기가 있어 실행하지 않습니다. 디렉터리 탐색·파일 편집·회원 가입은 옮기지 않았습니다.

## 사진 탭의 보기 · 필터 · 날짜 이동

- **👁 보기**: 전체·주차별·폴더·태그·지도, 정렬, 한 줄 개수를 고릅니다. 버튼에 지금 보기 이름이 나옵니다.
- **🔍 필터**: 연도·카메라·폴더·조건·검색·기간 등으로 거릅니다. 적용 중인 필터 수가 버튼에 나옵니다.
- 둘 다 처음에는 접혀 있고, 한 번에 하나만 펼쳐집니다.
- **📅 날짜 칸**: `20260225`처럼 8자리를 입력하면 그날의 하루 보기로 바로 갑니다 (`2026-02-25` + Enter도 됩니다).

### 사진 검색(q=...) — 최신 촬영순 · 점진 로딩

- 검색어를 넣고 정렬을 따로 고르지 않았으면 **최신 촬영순(taken_desc)** 으로 찾습니다 (정렬을 직접 고르면 그 정렬을 그대로).
- `GET /api/photos?q=...` 는 `ORDER BY p.taken_at DESC, p.id DESC` 로 `idx_photos_taken` 인덱스를 그대로 따라가며(SCAN · TEMP B-TREE 없음) 찾은 순서대로 앞쪽 결과를 바로 돌려줍니다. 같은 초(taken_at) 동률의 파일 이름 자연 숫자순은 받아온 페이지 안에서만 맞춥니다.
  - 검색에는 매번 몇 초씩 걸리는 `COUNT(*)` 를 세지 않고 `per_page + 1` 장을 읽어 `has_more` 를 판정합니다 (`total: null`). 검색어가 없는 일반 목록·필터는 예전처럼 `total` 을 계산하고 `has_more` 도 함께 내려 줍니다.
- `GET /api/photos/stream?q=...` (NDJSON, `application/x-ndjson`) — 같은 권한·필터로 찾은 순서대로 `{"type":"meta"}` → `{"type":"batch","items":[...]}` (첫 5장 → 이후 15장) → `{"type":"done","has_more":...,"total":...}` 이벤트를 흘려보냅니다. 끝까지 읽었을 때만 `total` 이 숫자이고 더 있으면 `has_more: true` · `total: null` 입니다. `sort` 를 `taken_desc` 외의 값으로 주면 `400 unsupported_sort`.
- 대시보드는 검색 시 스트림을 `ReadableStream` 으로 읽어 배치가 도착하는 대로 사진 칸을 붙이고, 새 검색을 시작하면 이전 스트림을 `AbortController` 로 끊습니다. 스트림을 못 쓰거나 실패하면 기존 `/api/photos` 로 폴백합니다. 상단 장수는 `검색 중… N장` → `N장`(또는 `N장+`).

## 사진 선택과 키보드

| 동작 | 결과 |
|---|---|
| 클릭 / 방향키 | 그 사진만 선택하고 커서를 둠 (방향키는 커서가 있을 때만) |
| 고른 사진을 다시 클릭 | 그 사진 선택 해제 |
| 더블클릭 / Enter | 사진 크게 보기 (Esc로 닫기) |
| Ctrl+클릭, 왼쪽 위 동그라미 | 선택에 추가하거나 해제 |
| Shift+방향키, Shift+클릭 | 커서를 둔 사진부터 범위 선택 |
| Esc | 선택 모두 해제 |
| 오른쪽 클릭 | 할 수 있는 동작 메뉴. 고른 사진 위에서 누르면 고른 사진 모두에, 아니면 그 사진에만 적용 |

목록을 열면 맨 윗줄 맨 왼쪽 사진에 커서가 놓입니다 (선택은 하지 않음). 한 장만 골랐을 때는 동그라미를 숨기고, 두 장부터 다시 보여줍니다.
아래로 스크롤하면 다음 사진을 저절로 불러옵니다. `더 보기` 버튼은 불러오지 못했을 때 다시 시도하는 용도입니다.

휴대폰처럼 터치할 때는 한 번 누르면 바로 크게 보고, 동그라미로 하나를 고른 뒤에는 누를 때마다 선택·해제됩니다.

### 모바일 사진 선택
- 사진 탭 툴바의 **`선택`** 버튼을 누르면 선택 모드가 켜지고 버튼이 **`취소`**로 바뀝니다. 선택 모드에서는 사진을 탭하면 뷰어 대신 선택/해제됩니다.
- 선택 모드에서 손가락을 **가로로 끌면** 지나간 사진들이 첫 칸 상태의 반대로 연속 선택/해제됩니다 (세로로 먼저 움직이면 기존처럼 스크롤). 일반 탐색 모드의 스크롤·탭·길게 누르기는 그대로입니다.
- 날짜 페이지의 **`📷 그날의 사진`** 헤더 옆 **`전체`/`해제`** 버튼으로 그날 사진을 한 번에 선택/해제합니다. 휴대폰 폭에서는 같은 헤더의 **`선택`/`취소`** 토글로 선택 모드를 켜고, 2장 이상 고르면 하단 막대의 **`🎞 GIF`** 로 GIF 마법사를 바로 엽니다.
- 휴대폰 폭(≤768px)에서는 사진 셀 테두리·둥근 모서리·그림자를 없애고 간격 1px의 3열 풀블리드(edge-to-edge) 그리드로 보여 줍니다. 선택된 사진은 안쪽 파란 링 + 반투명 오버레이 + 살짝 축소 + ✓ 배지로 표시됩니다. 데스크톱은 기존 스타일 그대로입니다.

### 날짜별 블로그 글 수동 연결 (관리자)
날짜 페이지의 **`📝 이 날의 블로그 글`** 에서 **`+ 글 링크 추가`**를 누르고 키워드를 검색하면 `archive_index.db`의 제목·키워드·태그·본문(`post_bodies`)에서 글을 찾습니다.
**`+ 추가`**를 누르면 `post_day_links`에 `source='manual'`로 연결되고(해제했던 링크도 다시 살아남), 달력·하루씩 보기 배지도 바로 갱신됩니다.
자동 pHash 재스캔(`--force` 포함)은 `source='manual'` 행을 지우거나 덮어쓰지 않습니다. `✕` 해제는 수동 링크에도 적용됩니다.

- `GET /api/day-links/search?q=키워드&day=YYYY-MM-DD` (관리자) — 최신순 최대 25건, 숨김 글 제외, `already_linked` 표시
- `POST /api/day-links/manual` `{"day":"YYYY-MM-DD","post_id":123}` (관리자) — 수동 연결 upsert

## 선호순 정렬 (사진·태그 가중치)

사진 정렬에서 `⭐ 선호순`을 고르면 목록에서 많이 보이고 많이 열어 본 사진·태그를 우선해 정렬합니다.

- **노출수**: 그리드 썸네일이 화면에 50% 이상 보이고 600ms 이상 머문 사진만 세션당 1회 셉니다 (빠른 스크롤 통과 제외). 모았다가 `POST /api/photos/impressions`로 보냅니다.
- **클릭수**: 그리드에서 사진을 열면 `POST /api/photos/<id>/click`을 부릅니다. 노출수보다 클릭수가 많아지지 않게 노출수도 함께 맞춥니다.
- **가중치(베이지안 평균)**: 좋아요 1개를 유효 클릭 3개로 치고, 전체 평균 클릭률(유효 노출 합계 10 미만이면 0.05)을 사전값으로 씁니다.
  - 태그: `(태그 유효 클릭 합 + 20 × 전체 클릭률) / (태그 노출 합 + 20)`
  - 사진: `(클릭 + 3 × 좋아요 + 10 × 전체 클릭률) / (노출 + 10)`
  - 최종 추천 점수: `사진 weight + 0.5 × (소속 태그 weight 상위 3개 평균)` (태그가 없으면 전체 클릭률을 중립값으로)
- 값은 `photo_flags.view_count`·`click_count`에 저장되고(기존 DB는 열 때 자동 `ALTER TABLE`), 태그 weight 집계는 30초 캐시합니다. 노출·클릭·좋아요·태그가 바뀌면 캐시를 비웁니다.

## AI 분석과 제미나이에게 물어보기

사진 한 장을 오른쪽 클릭해 `제미나이에게 물어보기`를 고르면 설명, 태그, 촬영 위치(지명)를 받아 AI 칸에 저장합니다 (관리자). 크게 보기의 사진과 AI 칸의 버튼에서도 됩니다.
위치는 간판·지형과 GPS 좌표로 짐작한 값이라 틀릴 수 있습니다. 사진 검색에서 지명으로도 찾을 수 있습니다.

- **의견 주기**: `제미나이에게 물어보기`와 `다시 분석`(LLM Dashboard)은 의견을 적을 칸을 먼저 엽니다. 이전 결과와 의견을 함께 보내 다시 작성하게 하고, 쓴 의견은 저장해 다음에 다시 보여줍니다. 비워 두어도 됩니다.
- **결과**: 있던 AI 설명·태그를 새 결과로 바꿉니다. 내가 쓴 설명·태그는 그대로입니다.
- **AI생성 태그**: AI 로 만들거나 합성한 이미지·동영상이면 키워드에 `AI생성` 이 붙습니다 (모델이 질감·구도·문자 왜곡·워터마크로 알아보고,
  EXIF `Software`·XMP 에 `ComfyUI`·`Stable Diffusion`·`Midjourney` 같은 도구 이름이 남아 있으면 모델이 빠뜨려도 반드시 붙입니다).
  `AI 생성`·`생성형 AI`·`AI이미지` 처럼 다르게 답해도 한 태그로 모입니다.
- **외부 전송**: 제미나이에는 줄인 사진(긴 변 1536px)과 폴더·파일 이름, 내 설명·태그, 그날 태그, GPS 좌표를 보냅니다. 민감 사진은 보내지 않습니다.
- **설정**: `.env`의 `GEMINI_API_KEY`. 모델은 `config.json`의 `photo_ai.gemini_models`로 바꿀 수 있고, 한도에 걸리면 다음 모델로 넘어갑니다.

## 이미지 복사

사진 크게 보기에서 좋아요 옆의 복사 아이콘(네모 두 개가 겹친 모양)이나, 목록에서 한 장만 골랐을 때 오른쪽 클릭 메뉴의 `이미지 복사`는
사진을 클립보드에 넣습니다 (긴 변 최대 1600px PNG, 돌린 방향 그대로. 동영상은 대표 장면).
브라우저 보안 제한 때문에 localhost나 https 주소로 접속했을 때만 됩니다.

## 사진 다운로드 · 스마트폰 내보내기

- **⬇️ 다운로드**: 사진 크게 보기, 고른 사진의 오른쪽 클릭 메뉴, 다중 선택 바에 있습니다.
  로그인한 사람 누구나 볼 수 있는 사진의 원본 파일을 그대로 내려받습니다 (`GET /api/photos/<id>/download`, `Content-Disposition: attachment` + RFC 5987 `filename*`).
  상세 보기의 ⬇️ 버튼은 원본 매체가 연결되어 있지 않거나 원본 파일이 없으면(Disconnected) 비활성화되고 안내 툴팁을 보여 줍니다.
  2장 이상 고르면 `POST /api/photos/download-zip` `{ids: [...]}` 로 ZIP(최대 50장, `ZIP_STORED`, 같은 파일 이름은 ` (2)` 로 구분)을 받습니다.
  민감(관리자는 `show_sensitive=1`)·숨김(관리자)·`allowed_tags` 밖·원본 매체 연결 끊김·경로 탈출은 모두 404 이고, ZIP 에서는 그런 사진을 조용히 뺍니다(하나도 없으면 404).
- **📤 내보내기**: 스마트폰 공유 시트(`navigator.share({files})` — 사진에 저장 · AirDrop · 카카오톡 · 메시지)로 내보냅니다.
  파일 공유를 지원하는 기기(`navigator.canShare({files})`)에서만 버튼이 보이고 최대 10장까지입니다. 사용자가 공유 시트를 닫은 `AbortError` 는 조용히 무시하고, 실패·미지원은 다운로드로 안내합니다.
  텔레그램 보내기(관리자, `✈️`)와는 별개입니다.

## 로그인과 민감 사진 잠금

### 🔑 기억된 계정 1클릭 로그인 (비관리자 · 기기 토큰 30일)

일반 사용자가 아이디·비밀번호로 로그인하면 이 브라우저에 `myagent_device` 쿠키(`HttpOnly · SameSite=Lax · 30일`; 운영 HTTPS 는 Apache 가 `Secure` 추가)를 발급합니다.
쿠키에는 불투명 랜덤 토큰만 넣고, `credentials/users.db` 의 `device_login_tokens` 표에는 **SHA-256 해시(`token_hash`)만** `(token_hash, user_id)` 복합 키로 저장합니다(한 브라우저에서 여러 일반 계정을 기억).
로그아웃해도 이 쿠키는 유지되고, 로그인 화면(`/`)에 이 브라우저에서 로그인한 적 있는 일반 계정(이니셜 아바타 · 표시 이름 · `@username` · `×`)이 나옵니다.

- 카드 클릭 → `POST /api/auth/quick-login` `{username}`: 비밀번호 없이 세션 발급 + `last_used_at`·`expires_at` 30일 연장 + `next` 반환.
- `×` 클릭 → `POST /api/auth/quick-login/forget` `{username}`: 그 브라우저의 `(token_hash, user_id)` 레코드만 삭제, 남은 계정이 0개면 쿠키도 삭제.
- **관리자 제외**: `role == 'admin'` · `.env` 관리자 계정은 토큰을 발급·등록하지 않고 목록에 나오지 않으며, 1클릭 로그인 요청은 403 `admin_not_allowed` 입니다.
- 만료 · 비활성 · 삭제된 계정, 로그인 실패로 잠긴 계정, **비밀번호가 바뀐 계정**(`password_fingerprint` 불일치)은 목록에서 빠지고 1클릭 로그인도 거부됩니다.
- 두 API 모두 기존 CSRF 규칙(`X-CSRF-Token` 필수 · 출처 검증 · JSON 외 415)을 따릅니다(`csrf.py` `TOKEN_REQUIRED_PATHS`).

오른쪽 위 `🔑 로그인`에 관리자 비밀번호(`.env`의 `DASHBOARD_ADMIN_PASSWORD`)를 넣으면 관리자 권한을 받습니다.
민감 사진은 관리자(`is_admin`)이면 2차 비밀번호 없이 볼 수 있습니다 — 민감 사진 보기·필터·지정·해제·검토는 모두 관리자 로그인만 확인합니다.
관리자가 아니면 민감 사진은 목록·상세·이미지 어디에도 나오지 않고, `sensitive_only=1`·`has=sensitive` 요청은 403 `admin_required` 로 막힙니다.
예전 2차 비밀번호(`credentials/dashboard_sensitive_password`, `DASHBOARD_SENSITIVE_MINUTES`)는 더 이상 쓰지 않습니다.

## 서버 재시작 (관리자)

Settings 탭 위쪽의 `🔄 서버 재시작` 버튼(`#restartServerBtn`)과 `새 커밋 있음 — 서버 재시작 필요` 경고 옆 버튼으로
대시보드 서버(`myagent-dashboard.service`)를 다시 시작할 수 있습니다 (`POST /api/admin/restart`, 관리자 전용).
응답을 보낸 뒤 백그라운드에서 `systemctl --user restart myagent-dashboard.service` 를 실행하고, 화면은 2초 뒤부터
`/api/admin/status` 가 다시 200 OK 를 돌려줄 때까지 1.5초마다 확인한 뒤 새로고침합니다 (최대 30초).

## 라벨링 안 함 · 사람 숨기기

설정 → `인물 라벨링` (관리자)에서 사람 단위로 정합니다. 둘 다 같은 화면 아래쪽 접힌 목록에서 되돌릴 수 있습니다.

- **🚷 라벨링 안 함**: 이름·인물 태그를 붙이지 않습니다. 사진은 그대로 보입니다. 새 사진에 같은 얼굴이 나와도 계속 제외하려고 얼굴 특징값은 보관합니다 (`people.no_label`).
- **🙈 숨기기**: 등록된 사람을 목록·태그에서 빼고 그 사람이 나온 사진(함께 찍은 사진 포함)도 숨깁니다 (`people.hidden`). 새로 스캔한 사진도 숨깁니다.
  숨김을 풀면 이 기능이 숨긴 사진만 다시 보이고, 원래 숨겨져 있던 사진은 그대로 둡니다 (`photo_person_hidden`).
  사진 하나만 직접 숨김 해제하면 그 사진은 계속 보입니다. 얼굴을 찾지 못한 사진(뒷모습 등)과 동영상은 숨겨지지 않습니다.

## 비슷한 사진 정리 · 연속 사진 GIF

설정 → `같은 사진 · 비슷한 사진 · 휴지통 정리` → `🪞 비슷한 사진 정리` (관리자)에서 이어서 찍은 사진과 그 밖의 비슷한 사진을 한 목록으로 보고, 묶음마다 고릅니다
(`tools/photo_burst.py`, `GET /api/photos/similar`, `POST /api/photos/cleanup/similar`, `POST /api/photos/bursts/gif`, `POST /api/photos/bulk/delete`).

- **📌 대표만 남기기** · **🎞 GIF 만들기**(이어서 찍은 묶음만) · **🗑 모두 삭제**. 정리·삭제한 원본은 휴지통에서 되돌릴 수 있고, `✕ 제외`한 사진은 무엇을 골라도 그대로 둡니다.
- 위의 `전체 / 연속으로 찍은 사진 / 그 밖의 비슷한 사진`으로 골라 봅니다. 사진 한 장은 한 묶음에만 나옵니다 (`그림이 같은 사본` 보기는 따로).
- **🔍 무엇이 다른지** (`tools/photo_diff.py`): 묶음 제목과 사진 아래에 적습니다. 연속 사진은 `첫 장 / +2.3초`, 그 밖의 사진은 추천 대표와 비교해 `그림 같음`, `줄인 사본 1024×681`, `그림이 다름 · 5분 뒤`처럼 보여 줍니다.
  실제 그림은 원본을 읽어 비교하므로(`POST /api/photos/similar/compare`, 요청마다 약 3초) 처음에는 `비교 중`으로 나왔다가 채워지고, 결과는 `photo_pair_checks`에 남아 다음에는 바로 나옵니다.
- **🟰 그림이 같은 사본**: 크기와 그림이 같고 파일만 다른 사진(촬영 정보가 지워졌거나 다시 저장한 사진)만 모아 봅니다. 줄인 사본은 넣지 않습니다. 이 묶음은 다른 보기의 묶음과 겹칩니다.
- **🔔 새 사본 알림**: 사진 스캔이 끝날 때마다 새 사진의 그림을 비교하고(한 번에 약 1분, 남으면 다음 스캔), 사본을 찾으면 관리자 알림으로 알립니다. 누르면 `그림이 같은 사본` 보기가 열립니다. 촬영 정보만 다르고 그림 데이터가 바이트까지 같은 JPG 는 아래 자동 정리가 켜져 있으면 저절로 정리됩니다. 찾은 기록은 `자동 처리 히스토리`에 남습니다.
- **♻️ 크기가 같은 JPG 자동 정리** (`tools/photo_auto_dedupe.py`, `config.json`의 `photo_index.auto_dedupe`): 스캔이 끝날 때 촬영 정보(EXIF 등)를 뺀 그림 데이터가 바이트까지 같은 JPG는 한 장만 남기고 휴지통으로 옮깁니다.
  좋아요 → 직접 쓴 설명·태그 → 촬영 시각 → 위치 → 이름 붙인 폴더 → 촬영 정보가 많은 것 순으로 남기며, 화면 추천도 같습니다. 설명·회전·자르기 등이 서로 다르면 옮기지 않고 알립니다.
  민감·숨김 사진도 두 장의 지정이 같으면 정리하고, 다르면 그대로 두며 알림은 보내지 않습니다.
- **추천 대표**: 더 큰 사진이 함께 있으면 줄인 사본은 추천하지 않습니다. 좋아요한 사진이 있으면 그 안에서 고릅니다.
  사진 두 장짜리 묶음에서 한 장만 HEIC이면 크기나 선명도와 상관없이 HEIC를 추천합니다 (다른 한 장만 좋아요했으면 그 사진, `그림이 같은 사본` 보기에서는 직접 쓴 설명·태그가 있는 사진이 먼저).
- **함께 비슷한 사진**: 연속 묶음과 비슷하지만 이어서 찍지 않은 사진(사본·편집본 등). GIF에는 넣지 않고, 다른 날 찍은 사진은 처음에 제외해 둡니다.

### 연속 사진을 묶는 기준과 GIF

- **묶는 기준**: 같은 카메라, 촬영 간격 30초 이내(10초·2분 선택 가능), pHash가 비슷한 사진. 촬영 시각을 모르는 사진은 묶지 않습니다.
- **간격이 짧으면 덜 비슷해도 묶음**: 3초 이내는 pHash ≤ 18, 10초 이내는 pHash ≤ 14 (둘 다 dHash ≤ 20). `비슷한 정도`를 `거의 같음`으로 두면 쓰지 않습니다.
  이렇게 묶인 묶음에는 `⚠ 덜 비슷한 사진 포함`이 붙습니다.
- **어둡거나 흐린 사진**(평균 밝기 50 미만 또는 선명도 200 미만): 다른 사진도 pHash가 비슷하게 나오므로 10초가 넘으면 묶지 않습니다.
- **GIF를 만들고 대표 1장만 남기기**(마법사 3단계에서 고름): 대표 사진까지 포함한 전체를 GIF로 만듭니다 (10장 → 10장면 GIF + 대표 사진 1장). GIF를 저장·등록한 뒤에만 나머지 원본을 정리함(`.photo_trash`)으로 옮깁니다. 휴지통에서 되돌릴 수 있습니다.
- **고른 사진으로 GIF 만들기**: 사진 탭·그날보기에서 2장 이상 고르면 하단 선택 막대(관리자)의 **`🎞 GIF`** 나 우클릭 메뉴의 **`🎞️ GIF 만들기`** 로 같은 마법사를 엽니다 (동영상·움직이는 GIF 는 제외 안내).
- **방향**: EXIF 방향과 대시보드에서 돌린 각도를 반영한 뒤, 그래도 누워 있는 장면은 대표 사진과 비교해 같은 방향으로 돌립니다. 원본 파일은 돌리지 않습니다.
- GIF는 대표 사진과 같은 폴더에 `YYYYMMDD_HHMMSS_연속사진_N장.gif`로 저장합니다. 민감·숨김 사진이 한 장이라도 들어가면 GIF도 민감·숨김이 됩니다.

### 📎 HEIC·JPG 짝 정리 (관리자)

설정 → `같은 사진 · 비슷한 사진 · 휴지통 정리` → `📎 HEIC·JPG 짝`에서 HEIC 원본과 JPG 변환본을 나란히 보고, 고른 JPG만 휴지통으로 옮깁니다. 열 때마다 새로 찾으므로 새로 올린 사진도 바로 나옵니다.

- **짝의 기준**: 촬영 시각이 소수점 이하 초(EXIF `SubsecTimeOriginal`)까지 같고 카메라 기종이 같은 HEIC와 JPG. 파일 이름은 보지 않습니다. 메신저로 받아 촬영 정보가 지워진 사진은 나오지 않습니다(`🪞 비슷한 사진 정리`에서 확인).
- **✅ 정리해도 되는 JPG**: pHash 거리가 6 이하이고, 원본끼리 실제 그림을 비교해도 같은 사진.
- **그림 비교**: pHash는 색 보정이나 작은 글자를 구분하지 못해 원본을 직접 비교합니다. 새 짝은 화면을 열 때 몇 초씩 나누어 비교하며, 끝날 때까지 '확인 필요'에 둡니다. 결과는 `photo_pair_checks`에 남아 같은 짝은 다시 비교하지 않습니다.
- **⚠️ 확인 필요**: 색·글자·방향·비율 등 그림이 다르거나 이름이 `IMG_E…`인 편집본, JPG 해상도가 더 큰 사진, JPG에만 얼굴 이름·자르기·보기 회전·음성 메모 등이 있는 사진, 촬영 월 폴더가 아닌 폴더(예: `20260201_여행`)에 JPG만 있어 정리하면 그 폴더에서 빠지는 사진. 이유를 함께 표시합니다.
- **정리할 때**: HEIC 원본의 SHA-256을 다시 확인한 뒤 옮깁니다. JPG에 붙인 설명·제목·태그·링크·좋아요·민감·숨김은 HEIC에 없는 것만 복사합니다. `⛔ 완전 삭제`는 복사한 뒤 휴지통에 남기지 않고 바로 지웁니다(`삭제` 입력 필요, 되돌릴 수 없음).

### ⛔ 완전 삭제 — 휴지통을 거치지 않고 바로 지우기 (관리자)

사진 목록에서 사진을 고르고 아래 막대의 `⛔ 완전 삭제`, 우클릭 메뉴의 `완전 삭제 (휴지통 안 거침)`, 또는 **Shift+Delete**를 씁니다(그냥 Delete 는 휴지통으로 이동).
지울 파일 수·크기를 확인하고 `삭제`를 입력해야 지웁니다. 사진의 모든 사본이 함께 지워지고 되돌릴 수 없습니다. 지운 기록은 남아 같은 사진의 재업로드는 계속 막습니다.

### 🗑 휴지통 보기 (관리자)

설정 → `같은 사진 · 비슷한 사진 · 휴지통 정리` → `🗑 휴지통`에서 정리함(`.photo_trash`)에 있는 사진·동영상을 봅니다.

- **파일 보기**: 최근에 버린 것부터 썸네일로 보여 주고, 누르면 크게 보거나 재생합니다. 사진·동영상만 골라 볼 수 있고 한 장씩 되돌릴 수 있습니다.
- **사본·유사 표시**: 사진 목록에 같은 내용(SHA-256)의 파일이 있으면 `✅ 사본 있음`, 비슷한 사진(정리할 때 대신 남긴 사진, 또는 pHash 거리 4 이하)이 있으면 `🪞 유사한 사진 있음`(누르면 버린 사진과 나란히 비교하고, 남아 있는 사진을 누르면 크게 엽니다)으로 표시하고 골라 볼 수 있습니다. 동영상처럼 비교할 정보가 없으면 `유사 여부 모름`입니다.
- **골라서 비우기**: 체크하거나 Ctrl+클릭(한 장씩)·Shift+클릭(범위)으로 고른 파일이나 `☑ 보이는 파일 모두 선택`(지금 화면에 나와 있는 파일만, `더 보기`로 불러오지 않은 파일은 제외)으로 고른 파일만 완전히 지웁니다. Delete 키로도 비울 수 있고 Esc 는 선택 해제입니다. 필터를 바꾸면 선택은 풀립니다.
- **묶음 보기**: 한 번에 정리한 묶음 단위로 보고 되돌립니다.
- **🧹 휴지통 비우기**: 버린 지 30일·7일 지난 파일 또는 전체를 완전히 지웁니다. 개수·크기와 사본·유사한 사진이 없는 파일 수를 보여 주고, `비우기`를 입력해야 지웁니다. 되돌릴 수 없습니다. 지운 기록은 남아 같은 사진의 재업로드는 계속 막습니다.
- 브라우저가 못 여는 동영상은 사진 뷰어처럼 H.264로 변환해 재생합니다. 민감 사진은 🔒 민감 사진 보기를 켜야 보입니다.

## 오래된 사진은 숨김 사진으로

`config.json`의 `photo_index.hide_until_year`(지금 2015) 해까지 찍은 사진은 스캔할 때 숨김 사진(`hidden = 1`)으로 지정합니다. 예전 이름인 `photo_index.sensitive_until_year`만 있어도 그대로 읽어 숨김으로 지정합니다.
촬영일이 없으면 파일 이름의 날짜, `15년도` 같은 폴더 이름, 파일 수정일로 판단합니다. 이미 `photo_flags`에 표시가 있는 사진(직접 숨김을 풀었거나 민감·좋아요 등이 붙은 사진)은 건드리지 않고, `sensitive` 값은 바꾸지 않습니다.
이미 있는 사진에 한꺼번에 적용하려면 `python tools/photo_index.py mark-old --apply`를 실행합니다 (`--apply`가 없으면 몇 장인지만 보여줍니다).

## 민감 사진 검토 — 자동 해제 금지 · 관리자 승인 후 해제

민감 사진도 AI 분석을 합니다(`config.json`의 `photo_ai.skip_sensitive`가 false일 때). AI 분석은 민감 표시를 **붙이기만** 합니다
(나체로 보이면 `sensitive = 1`). 민감 표시를 `1` → `0` 으로 자동으로 푸는 일은 없습니다.

사람이 안 찍혔다고 AI 가 본 민감 사진은 🛠 사진 관리 → `🛡️ 민감 사진 검토`의 **민감 해제 추천**(관리자)에 올라가고,
관리자가 체크해서 승인한 사진만 잠금이 풀립니다 (`선택 해제 승인`). `유지 (추천 제외)`를 고르면 잠긴 그대로 두고 추천 목록에서 빠집니다.

추천에 넣지 않는(사람 사진으로 보는) 기준은 다음과 같습니다:
- 키워드(ai·user 모두)에 사람 관련 낱말 — `인물`·`증명사진`·`여권사진`·`셀카`·`커플`·`연인`·`신부`·`신랑`·`웨딩`·`결혼식`·`가족`·`친구들`·`동료`·`아내`·`남편`·`아이`·`아기`·`할머니`·`학생`·`군인`·`남자`·`여자` 등
- 모델 원본 응답(JSON)의 `has_person == true`, `people` 이 비어 있지 않음, `category` 에 `인물`(예: `풍경·인물`)
- 사진 설명(caption)에 사람을 가리키는 낱말 — 단, `사람이 없는 해변`·`인물이 없는 풍경` 처럼 사람이 없다고 말한 부분은 빼고 봅니다
- 모델이 나체라고 답한 사진(`sensitive=true`), AI 분석이 없거나 실패한 사진

예전에 자동으로 풀린 사진(`photo_auto_log` 의 `auto_unmark_sensitive`)은 같은 화면의 **🔄 자동 해제된 민감 사진 복구**에서 골라 다시 잠급니다.
명령줄에서는 `python tools/photo_ai.py restore-auto-unmarked [--dry-run | --apply]`(기본은 미리보기),
`python tools/photo_ai.py unmark-non-people [--dry-run | --apply]`(기본은 미리보기, `--apply` 는 관리자 승인으로 모두 해제)입니다.
풀린 사진은 사진 목록·검색에 다시 나오고, 되돌리려면 그 사진을 골라 `🔒 민감`을 누르면 됩니다.

## 파일 이름의 시각을 촬영일(EXIF)로

편집 도구·메신저를 거치며 촬영일(EXIF `DateTimeOriginal`)이 사라져도 파일 이름에는 찍은 시각이 남아 있는 사진이 많습니다
(`2019-08-01-15-07-42.jpg`, `20190823_212041.jpg`, `2024-05-10 14-30-22.jpg` — 날짜와 시각 사이가 공백이어도 됩니다).
이런 사진은 스캔할 때 원본 파일에 그 시각을 촬영일로 넣습니다.

- **화질 그대로**: JPEG 는 EXIF(APP1) 영역만, PNG 는 `eXIf` 청크만 바꿔 끼웁니다. 픽셀(압축) 데이터는 다시 만들지 않습니다.
  기존 EXIF(제조사·회전·GPS·MakerNote·썸네일)는 값 그대로 옮기고 위치만 다시 계산합니다. WebP 는 이미 EXIF 가 있는 파일만 고치고,
  HEIC·TIFF·RAW 등은 건너뜁니다 (사유를 로그에 남깁니다).
- **기록 이동**: 파일 내용이 바뀌어 SHA-256 이 바뀌므로 태그·좋아요·설명·회전·AI 분석·관련 링크를 새 내용으로 옮깁니다.
  같은 사진이 다른 매체(정리함·연결 안 된 디스크)에 남아 있으면 그 사본의 기록은 그대로 두고 이 파일만 새 사진으로 뺍니다.
  같은 내용의 사진이 이미 있으면 그 사진으로 합칩니다.
- **건드리지 않는 것**: 이미 촬영일이 있는 사진(대시보드에서 직접 고친 값 포함)과 파일 이름에 날짜·시각이 없는 사진.
- **한꺼번에**: 🛠 사진 관리 → `📅 파일명 날짜 채우기`(관리자, 확인 후 백그라운드 실행) 또는
  `python tools/photo_index.py fill-exif-dates [--media SSD] [--dry-run] [--limit N]` (`--dry-run`은 바꿀 파일만 보여 줍니다).
- **끄기**: 스캔할 때 자동으로 채우지 않으려면 `config.json`의 `photo_index`에 `"fill_exif_dates": false`.

## 자동 처리 히스토리

스캔·AI 분석이 사람 손 없이 처리한 일을 남깁니다. 나중에 "이 사진 왜 민감으로 잠겼지?", "이 파일이 언제 DB에서 빠졌지?"를
되짚어 볼 수 있습니다. 🛠 사진 관리 화면의 `📜 자동 처리 히스토리`(관리자)에서 종류별로 걸러 보고, 같은 내용이
`logs/photo_auto.log` 에도 한 줄씩 쌓입니다 (5MB를 넘으면 `.1` 로 한 번 돌려 둠). DB 에는 `photo_auto_log` 표로 들어갑니다.

| 종류 | 남기는 때 |
| --- | --- |
| `exif_fill` | 파일 이름의 시각을 원본 EXIF 촬영일로 썼을 때 (스캔·`📅 파일명 날짜 채우기`) |
| `old_mark_hidden` | `hide_until_year`(`sensitive_until_year`) 까지 찍은 사진을 스캔이 숨김으로 지정했을 때 |
| `old_mark_sensitive` | (예전) `sensitive_until_year` 까지 찍은 사진을 스캔이 민감으로 지정했을 때 |
| `missing_delete` | 스캔에서 보이지 않는 파일을 DB 에서 지웠을 때 |
| `auto_mark_sensitive` | AI 분석이 나체로 보인다고 해서 민감으로 지정했을 때 |
| `auto_unmark_sensitive` | (예전) AI 분석에서 사람이 안 찍혔다고 나와 민감 표시를 자동으로 풀었을 때 — 지금은 자동 해제 안 함 |
| `restore_sensitive` | 자동으로 풀린 민감 사진을 관리자가 복구해 다시 잠갔을 때 |
| `manual_approve_unmark_sensitive` | 관리자가 민감 해제 추천에서 고른 사진을 승인해 잠금을 풀었을 때 |

사람이 직접 바꾼 일(좋아요·태그·직접 민감 지정 등)은 남기지 않습니다. 민감 사진의 경로는 관리자에게만 보입니다.

## 디스크 켜기/끄기

MyPassport는 2026-12-17에 사진 DB와 `config.json`의 `photo_index.media`에서 뺐습니다. 아래 MyPassport 설명은 다시 등록했을 때의 동작입니다.

HDD인 MyPassport는 접근할 때만 저절로 켜지고, 10분 동안 안 쓰면 마운트를 푼 뒤 회전을 멈춥니다. 처음 열 때는 6초쯤 걸립니다.

```bash
sudo scripts/linux/disk-power/install.sh   # 처음 한 번 (/etc/fstab 원본은 /etc/fstab.before-disk-power 에 보관)
sudo scripts/linux/disk-power/share.sh     # 선택: 공유 맨 위 쓰기 대신 절전 우선 (/etc/samba/smb.conf 원본은 smb.conf.before-disk-power 에 보관)
```

- Dashboard 탭의 디스크 목록에서 관리자가 **켜기**, **끄기**(MyPassport만, 쓰면 다시 켜짐), **분리**(디스크를 뽑을 때, 켜기를 누르거나 재부팅할 때까지 꺼짐)를 할 수 있습니다. 작업 중이거나 열린 파일이 있으면 거절합니다.
- **백업 디스크(Backup · MyPassport)도 같은 버튼으로 켜기·분리**합니다(같은 `POST /api/disks`, `myagent-disk ... backup|mypassport`). 백업 디스크 분리 때 막는 작업은 **SD카드 백업** 하나뿐이고(실행 중이면 systemctl SIGTERM 정지 요청 뒤 분리), **사진 업로드는 멈추지 않습니다**(Data SSD 분리와 달리 `upload_pause.detached` 도 켜지 않음). 끄기(sleep)는 회전을 멈출 수 있는 HDD(MyPassport)만 보여 줍니다.
- 절전 HDD 의 용량은 **새로 마운트될 때(mount_id 변경) 한 번만** 재고, 켜져 있는 동안에는 주기적으로 다시 재지 않습니다 — 마운트 경로를 조회만 해도 유휴 시간이 다시 시작되어 디스크가 절전에 못 들기 때문입니다(`tools/disks.py` `usage`). 꺼져/절전(standby·off) 중인 디스크는 상태·용량 조회에서 경로를 건드리지 않습니다.
- USB 전원을 끊는 것은 아닙니다.
- MyPassport 공유는 2026-12-24부터 `/mnt/mypassport`를 직접 가리킵니다. 공유 맨 위에도 폴더·파일을 만들 수 있지만, 윈도우가 용량을 계속 물어보므로 PC가 연결돼 있는 동안에는 디스크가 거의 꺼지지 않습니다. `myAgent_backup`은 실수로 지우지 않게 `veto files`로 숨깁니다.
- 절전을 우선하려면 `share.sh`를 다시 실행합니다. 공유가 디스크 각 폴더로 가는 링크만 있는 `/srv/mypassport-share`를 가리켜 폴더를 열 때만 디스크가 켜지는 대신, 공유 맨 위에는 쓸 수 없습니다.
- 꺼져 있는 동안 용량은 마지막으로 켜졌을 때의 값입니다. 같은 사진이 SSD에도 있으면 SSD의 파일을 씁니다.
- 매일 스캔은 꺼져 있는 MyPassport를 7일에 한 번만 켭니다(`photo_index.media`의 `scan_every_days`). 바로 하려면 `python tools/photo_index.py scan --media MyPassport`.

## ✂️ 동영상 실제 자르기 (용량 줄이기)

사진 뷰어에서 동영상을 열고 관리자가 **✂️ 영상 자르기** 버튼을 누르면 구간을 골라 실제로 파일을 잘라 용량을 줄입니다.

- **POST `/api/photos/<id>/trim`** (관리자 전용) — body `{start_sec, end_sec, mode, target}`
  - `start_sec >= 0`, `end_sec > start_sec`, `end_sec`는 ffprobe로 잰 영상 길이 이내 (아주 조금 넘는 반올림 값은 길이로 맞춥니다)
  - `mode`: `copy`(기본, `-c copy` 무손실·고속 — 키프레임 경계에서 시작해 몇 초 오차가 있을 수 있음) / `reencode`(`libx264` + `aac` · `crf 23` · `preset veryfast`, 정확한 초 단위, 오래 걸림, mp4·mov·m4v·3gp·mkv·avi 만)
  - `target`: `replace`(기본, 원본 교체) / `new`(같은 폴더에 `<이름>_trim<확장자>` 로 새 파일 저장 · 새 사진 행)
- **원본 교체(replace)** — 기존 원본은 매체의 정리함 `.photo_trash/<YYYYMMDD-HHMMSS-trim>/` 으로 옮겨 두고(`photo_trash.reason='trim'`), 잘린 파일을 원래 자리에 원자적으로 배치합니다.
  - 심볼릭 링크(`photo_index.linked_roots`, 예: `/mnt/mypassport/Videos`)면 링크를 따라간 실제 대상의 같은 디렉토리에서 작업하고, 대상 파일만 바꿉니다(링크 유지). 정리함도 그 linked root 안에 만듭니다.
  - DB `photos`(sha256·size_bytes·duration·video_codec·width·height) · `photo_files`(size_bytes·changed_at) 를 갱신하고, 좋아요·메모·제목·태그·설정은 새 내용(sha256)으로 옮깁니다. 수정 시각과 `taken_at` 은 그대로 둡니다.
  - 정리함의 옛 원본은 🔒 민감 사진 보기 없이도 정리함 탭에서 재생·내려받기 됩니다. 다만 그 자리에 잘린 파일이 남아 있어 한 번에 되돌리기(복원)는 "원래 위치에 이미 파일이 있음"으로 건너뜁니다.
- **안전장치** — ffmpeg·ffprobe 는 인자 리스트만 사용(셸 없음), 결과 파일 존재·크기 >0·동영상 스트림·길이 >0 검증을 통과해야만 반영, 실패하면 원본 무변경과 임시 파일(`.trimtmp-`) 삭제. 같은 동영상을 동시에 두 번 자르면 409 `trim_busy`.
- 사진 이력에 `trimmed`("동영상 자르기")가 남고, 스캔은 임시 파일 `.trimtmp-` 를 건너뜁니다.

## 동영상 음성 자막

`tools/photo_stt.py`가 LLM Dashboard의 Whisper로 동영상의 말소리를 인식해 `photo_index.db`의 `photos.subtitle`에 저장합니다.
한 줄에 한 마디씩 `00:00:03.200 --> 00:00:05.100 내용` 형식입니다 (NULL은 아직, 빈 문자열은 말소리 없음).
매일 사진 스캔이 끝나면 새 동영상을 이어서 인식합니다. LLM Dashboard 관리자 탭에서 `whisper-large-v3-turbo`를 올려 두어야 합니다.

## 실행 방법

### 1. 텔레그램 봇으로 실행 (권장)

텔레그램 봇에게 다음 메시지를 보냅니다.

```text
웹 대시보드 시작
```

또는

```text
대시보드 열기
```

봇이 자동으로 다음 작업을 수행합니다.

1. Flask 웹 서버 시작
2. ngrok 터널 생성
3. 일회용 접속 URL을 텔레그램으로 전송

종료하려면 다음 메시지를 보냅니다.

```text
대시보드 종료
```

### 2. 수동 실행

프로젝트 루트에서 다음 명령어를 실행합니다.

```powershell
cd web-dashboard
python start.py
```

이 방식은 콘솔 창에서 서버 실행 로그를 직접 확인할 수 있습니다.

서버를 종료하려면 `Ctrl + C`를 누릅니다.

### 3. 백그라운드 실행 (Windows)

Windows에서 콘솔 창 없이 웹 대시보드를 실행하려면 `launch_hidden.py`를 사용합니다.

프로젝트 루트 디렉터리에서 실행합니다.

```powershell
.\.venv\Scripts\pythonw.exe web-dashboard\launch_hidden.py
```

`pythonw.exe`를 사용하므로 별도의 콘솔 창이 표시되지 않습니다.

실행 로그는 다음 파일에 기록됩니다.

```text
web-dashboard/start.log
```

로그 파일을 확인하면 서버 시작 여부, DB 마이그레이션 결과, 자동 크롤링 확인 결과 및 오류 내용을 확인할 수 있습니다.

### 4. Windows 시작 시 자동 실행

Windows 로그인 시 웹 대시보드가 자동으로 실행되도록 작업 스케줄러(Task Scheduler)를 설정합니다.

실행 방법:

1. `Win + R`을 누릅니다.
2. `taskschd.msc`를 입력하여 작업 스케줄러를 실행합니다.
3. 작업 스케줄러 라이브러리에서 새 작업을 생성합니다.
4. 트리거를 `사용자가 로그온할 때`로 설정합니다.
5. 동작을 `프로그램 시작`으로 설정하고 다음 값을 입력합니다.

**프로그램/스크립트**

```text
C:\Users\<사용자명>\Documents\Projects\myAgent\.venv\Scripts\pythonw.exe
```

**인수 추가**

```text
web-dashboard\launch_hidden.py
```

**시작 위치**

```text
C:\Users\<사용자명>\Documents\Projects\myAgent
```

6. 작업을 저장하고 실행하여 정상 동작하는지 확인합니다.

이 설정을 사용하면 Windows 로그인 시 다음과 같이 동작합니다.

- Python 웹 서버가 백그라운드에서 실행됩니다.
- 별도의 검은색 콘솔 창이 표시되지 않습니다.
- 같은 PC에서는 `http://127.0.0.1:5000`으로 접속할 수 있습니다.
- 같은 네트워크의 다른 PC에서는 실행 로그에 출력된 LAN 주소로 접속해 로그인합니다.
- 실행 로그는 `web-dashboard/start.log`에 기록됩니다.

## 보안 특징

- **로그인 필수**: 로그인하지 않으면 첫 화면(로그인 창)과 로그인 API 말고는 페이지·사진·동영상·API·정적 파일이 하나도 열리지 않습니다. 페이지는 첫 화면으로 돌려보내고 `/api/` 요청은 `401 {"code": "login_required"}`를 돌려줍니다 (`app.py`의 `_require_login`).
- **집 LAN·접속 토큰은 로그인을 대신하지 않음**: `DASHBOARD_LOCAL_MODE=1`(집 LAN)이나 `?token=` 접속 링크로 들어와도 아이디·비밀번호 로그인 창이 먼저 나옵니다. 잘못되거나 만료된 링크는 안내 화면을 보여 줍니다.
- **스스로 인증하는 경로**: 아이폰 앱 업로드 `/api/phone/*`·`POST /api/voice/upload`(Bearer 기기 토큰 `PHONE_UPLOAD_TOKEN`)와 Pi 내부 전용 `POST /internal/faces/auto-scan`은 관문을 지나 각자 인증을 검사합니다.
- **아이폰 위젯**: 기기 토큰(Bearer)으로는 위젯이 쓰는 읽기 3가지만 열립니다 — `GET /api/office`, `GET /api/photos?sort=weight&per_page=1~12`, `GET /api/photos/<id>/image?size=s`. 비관리자 기준이라 민감·숨긴 사진은 빠지고, 다른 질의 조건·큰 사진·쓰기는 막힙니다.
- **고정 주소**: ngrok 주소는 `NGROK_DOMAIN`(기본 `angelia-nonpapistic-interregionally.ngrok-free.dev`)으로 고정
- **인터넷 접속**: 포트를 직접 공개하지 않고 ngrok 주소로 들어와 로그인합니다

### 집 안에서 HTTPS로 접속 (라즈베리파이)

`https://192.168.0.21`로 접속합니다. Apache가 HTTPS를 맡고 Flask(5000번)는 라즈베리파이 안에서만 열립니다.
`http://`로 들어오면 `https://`로 넘어갑니다. 아이폰 사진 앱이 쓰는 `/api/phone/`만 `http://`로도 됩니다.

```bash
sudo web-dashboard/https/setup.sh        # 처음 설정, 서버 인증서 갱신(만료 전), IP가 바뀌었을 때
```

자체 인증서라서 기기마다 `http://192.168.0.21/myagent-ca.crt`를 한 번 설치해야 경고가 없어집니다.

- Windows: 파일을 열어 `인증서 설치` → 현재 사용자 → `신뢰할 수 있는 루트 인증 기관`
- 아이폰: Safari로 열어 프로파일을 받고 `설정`에서 설치한 뒤, `설정 → 일반 → 정보 → 인증서 신뢰 설정`에서 켭니다

서버 인증서는 820일짜리입니다. 다시 만들어도 기기에 설치한 인증서는 그대로 씁니다.
인증서의 개인 키는 `/etc/ssl/myagent`에만 있습니다. Git과 Drive 백업에 넣지 마세요.

### 같은 네트워크에서 접속 (Windows)

`python web-dashboard/start.py`를 실행하면 다음 두 주소가 출력됩니다.

```text
로컬 접속: http://127.0.0.1:5000
LAN 접속: http://192.168.x.x:5000/?token=...
```

다른 PC에서는 두 번째 주소로 접속해 아이디·비밀번호로 로그인합니다. Windows 방화벽이 접속을 막으면 관리자
PowerShell에서 사설 네트워크와 로컬 서브넷에만 포트 5000을 허용합니다.

```powershell
New-NetFirewallRule -DisplayName "myAgent Dashboard LAN" -Direction Inbound -Protocol TCP -LocalPort 5000 -Action Allow -Profile Private -RemoteAddress LocalSubnet
```

공유기 포트포워딩으로 5000번 포트를 인터넷에 직접 노출하지 마세요. 인터넷에서는 텔레그램의
`웹 대시보드 시작` 명령으로 생성되는 ngrok URL을 사용합니다.

## 대시보드 기능

- 📊 전체 통계 및 플랫폼별 차트
- 🔍 포스트 검색 (제목, 내용)
- 📋 포스트 목록 조회 (페이지네이션)
- 🔄 크롤링 실행 (이 PC에서 직접 실행, 진행 로그 표시)
- 🎯 플랫폼 필터링

## 주의사항

- 대시보드 접속 URL의 토큰은 기본 30일(43200분) 뒤 만료되고 최대 100회까지 사용할 수 있습니다(`NGROK_TOKEN_MINUTES`·`NGROK_TOKEN_MAX_USES`로 변경). ngrok 주소는 고정 도메인이라 대시보드를 다시 시작해도 바뀌지 않습니다.
- 고정 도메인을 다른 ngrok 계정이 쓰거나 쓸 수 없으면 터널이 실패합니다. 그때는 본인 계정의 dev 도메인으로 `NGROK_DOMAIN`을 바꾸거나 ngrok agent를 최신 버전으로 올리세요.
- URL을 타인과 공유하지 마세요.
- 수동 실행 시 사용 후 `Ctrl + C`로 서버를 종료하세요.
- 백그라운드 실행 시 작업 스케줄러에서 해당 작업을 종료할 수 있습니다.
- 백그라운드 실행 중 문제가 발생하면 `web-dashboard/start.log`를 확인하세요.
- `pythonw.exe`는 콘솔 출력을 표시하지 않으므로 로그 파일을 통해 실행 상태와 오류를 확인해야 합니다.

## 텔레그램 명령어

| 명령어 | 설명 |
|--------|------|
| `웹 대시보드 시작` | 대시보드 실행 및 URL 전송 |
| `대시보드 열기` | 대시보드 실행 및 URL 전송 |
| `대시보드 종료` | 실행 중인 대시보드 종료 |
| `웹 중지` | 실행 중인 대시보드 종료 |
