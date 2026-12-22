# 인증 정보 목록

비밀번호·토큰·키가 **어디에 있고 어떻게 다시 받는지** 적은 목록입니다. **값은 절대 적지 않습니다** (이 파일은 Git에 올라갑니다).

여기 있는 것은 Git에도, 매일 하는 Google Drive 백업에도 들어가지 않습니다. 저장장치가 고장 나면 사라지므로
"따로 보관"이 ✅인 것은 비밀번호 관리자 등에 사본을 두세요. 나머지는 다시 받거나 새로 만들면 됩니다.

## 어디에 둘까

| 위치 | 두는 것 | 권한 |
|---|---|---|
| `.env` | 사람이 한 번 적고 잘 바뀌지 않는 값 | 600 |
| `credentials/` | 프로그램이 만들거나 갱신하는 파일 (로그인 토큰, 계정 DB) | 600 |
| `/etc/myagent`, `/etc/ssl/myagent` | root 로 도는 시스템 작업이 쓰는 값 | 600, root |

`config.json`은 Drive에 그대로 백업되므로 비밀 값을 적지 않습니다. 새 인증 정보를 추가하면 이 목록에도 한 줄 추가합니다.

## `.env`

이름과 설명은 `.env.example`에도 있습니다.

| 이름 | 쓰는 곳 | 다시 받는 방법 | 따로 보관 |
|---|---|---|---|
| `DASHBOARD_ADMIN_PASSWORD` | 대시보드 관리자 | 직접 새로 정함 | ✅ |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | 챗봇·알림 | 텔레그램 @BotFather 에서 토큰 확인·재발급 | |
| `KAKAO_REST_API_KEY`, `KAKAO_CLIENT_SECRET` | 카카오톡 알림 | [카카오 개발자](https://developers.kakao.com) 앱 화면 (절차는 [README](../README.md)) | |
| `GEMINI_API_KEY` | 챗봇 | [Google AI Studio](https://aistudio.google.com/apikey) | |
| `GOOGLE_API_KEY` | Google API | [Google Cloud 콘솔](https://console.cloud.google.com/apis/credentials) | |
| `GOOGLE_EMAIL`, `GOOGLE_APP_PASSWORD` | Gmail | [Google 앱 비밀번호](https://myaccount.google.com/apppasswords) 새로 만들기 | |
| `DAUM_EMAIL`, `DAUM_APP_PASSWORD` | Daum 메일 | Daum/카카오 계정 보안 설정에서 앱 비밀번호 새로 만들기 | |
| `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET` | 공개 글 검색 | [네이버 개발자센터](https://developers.naver.com/apps) | |
| `NAVER_COOKIE` | 비공개 글 수집 | `python tools/set_naver_cookie.py` (만료되면 다시) | |
| `GITHUB_TOKEN` | 이슈 등록 | [GitHub 토큰](https://github.com/settings/tokens) 새로 만들기 | |
| `LLM_DASHBOARD_TOKEN` | 사진 분석 | LLM Dashboard 관리자 탭에서 발급 | |
| `PHONE_UPLOAD_TOKEN` | 아이폰 사진 업로드 | `openssl rand -hex 24` 로 새로 만들고 앱에도 다시 입력 | |

`ARCHIVE_ROOT`, `ARCHIVE_DB` 도 `.env`에 있지만 경로일 뿐 비밀이 아닙니다.

## `credentials/`

| 파일 | 내용 | 다시 받는 방법 | 따로 보관 |
|---|---|---|---|
| `kakao/token.json` | 카카오 로그인 토큰 (자동 갱신) | `python tools/kakao_login.py` | |
| `google/google_oauth2_credentials.json` | Google OAuth 앱 정보 | Google Cloud 콘솔 (절차는 [GDRIVE_SETUP](GDRIVE_SETUP.md)) | |
| `google/google_oauth2_token.json` | Google Drive 로그인 토큰 (자동 갱신) | 지우고 `tools/gdrive.py` 로 다시 로그인 | |
| `google/google_service_credentials.json`, `google/token.pickle` | 예전 Google 인증 파일. 지금 코드에서 쓰는 곳을 찾지 못함 | | |
| `users.db` | 대시보드 계정 (비밀번호는 해시) | 계정을 다시 만듦 | ✅ |
| `flask_secret_key` | 로그인 세션 서명 키 | 없으면 자동 생성 (모두 다시 로그인) | |
| `dashboard_sensitive_password` | 예전 2차 비밀번호. 더 이상 쓰지 않음 | | |
| `ngrok/ngrok_recovery_codes.txt` | ngrok 계정 복구 코드 | ngrok 계정 설정에서 재발급 | ✅ |

## 프로젝트 밖 (라즈베리파이)

| 위치 | 내용 | 다시 받는 방법 | 따로 보관 |
|---|---|---|---|
| `/etc/myagent/duckdns.env` | DuckDNS 이름·토큰 (외부 주소의 IP 자동 갱신) | [DuckDNS](https://www.duckdns.org) 로그인 → token 복사 → `sudo myagent-duckdns setup` | |
| `/var/lib/apache2/md/` | 외부 주소의 Let's Encrypt 인증서·키 (Apache `mod_md` 가 자동 발급·갱신) | Apache 설정을 되살리면 자동 발급 | |
| `/etc/ssl/myagent/` | 집 안용 인증서와 자체 인증 기관 키 | `sudo web-dashboard/https/setup.sh` (`ca.key` 를 잃으면 기기마다 인증서를 다시 설치) | ✅ `ca.key`, `ca.crt` |
| `~/.config/rclone/rclone.conf` | Drive 백업용 `gdrive` 로그인 | `rclone config` | |
| `~/snap/ngrok/common/.config/ngrok/ngrok.yml` | ngrok 토큰 | ngrok 대시보드에서 복사 → `ngrok config add-authtoken` | |
| `~/.ssh/id_ed25519` | SSH 개인 키 | `ssh-keygen` 으로 새로 만들고 공개 키를 다시 등록 | |

DuckDNS·외부 주소 설정은 Git에 없고 라즈베리파이에만 있습니다: `/usr/local/sbin/myagent-duckdns`,
`/etc/systemd/system/myagent-duckdns.{service,timer}`, `/etc/apache2/sites-available/myagent-public.conf`,
`/etc/apache2/conf-available/wordpress-lan-only.conf`, `/etc/fail2ban/jail.d/zz-myagent.local`.

## 권한 확인

본인(또는 root)만 읽을 수 있어야 합니다. 아래 명령에 나오는 파일이 있으면 `chmod 600 <파일>` 로 좁힙니다.

```bash
find .env* credentials -type f ! -name .env.example -perm /077
```
