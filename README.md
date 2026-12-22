# myAgent

개인 자동화 에이전트와 운영 도구를 모아 둔 저장소입니다. 주요 구성은 다음과 같습니다.

- `content-crawler`: 블로그/영상 콘텐츠 수집 및 아카이브
- `chatbot` 및 `AI_Skills`: 텔레그램 챗봇과 Autopilot 스킬 실행
- `email-agent`: Daum 메일 정리 보조 도구
- `web-dashboard`: 아카이브 조회/관리 웹 대시보드 (ngrok 기반)
- `ollama`, `tools`, `network`: 로컬 어시스턴트와 공용 운영/유틸리티 도구

## 제공 기능

- **콘텐츠 수집 및 아카이빙**: 네이버 블로그, Tistory, GitHub Pages, YouTube 콘텐츠를 수집해 연도별로 저장하고 검색 인덱스를 관리합니다.
- **텔레그램 자동화**: 자연어 요청과 슬래시 명령으로 아카이브 검색·검증, URL 저장, GitHub 이슈 등록, 대시보드 실행 등을 처리합니다.
- **기념일 다이제스트**: 과거 같은 날짜의 글과 Random Post 3개를 텔레그램으로 보냅니다. Windows PC 로그인 시 하루 한 번 확인합니다.
- **아카이브 대시보드**: 웹에서 아카이브를 검색·조회하고 통계를 확인하거나 크롤링을 실행할 수 있습니다.
- **메일 정리 보조**: Daum 메일 발신자를 분석하고 수신 거부 후보를 제안합니다. 기본은 미리보기이며, 실제 실행 전 확인을 받습니다.
- **로컬 문서 비서**: Ollama 기반 대화와 문서 검색(RAG)을 제공합니다.
- **운영 도구**: Google Drive 연동, 일기, 게시물 검색, 아카이브 무결성 점검, 네트워크 검사 등을 제공합니다.

## Directory Structure

주요 소스와 설정 파일의 구조입니다. 비밀값, 캐시, 로그 등 로컬·실행 데이터는 제외했습니다.

```text
.
├── AI_Skills/
│   └── SKILLS.md             # 챗봇 스킬 정의
├── archive/                  # 연도별 아카이브 및 검색 인덱스
├── chatbot/
│   ├── autopilot.py          # 요청 라우팅 및 자동 실행
│   └── telegram_bot.py       # 텔레그램 봇 진입점
├── content-crawler/
│   ├── crawlers/             # 블로그·영상 플랫폼별 수집기
│   ├── utils/                # 공용 수집 유틸리티
│   ├── main.py
│   └── README.md
├── docs/                     # 설정·운영 문서와 작업 목록
│   ├── GDRIVE_SETUP.md
│   └── TODO.md
├── email-agent/
│   ├── email_agent/          # 메일 처리 로직
│   ├── main.py
│   └── README.md
├── network/
│   └── network_scanner.py
├── ollama/                   # 로컬 LLM 어시스턴트
├── tools/                    # 아카이브·대시보드·자동화 도구
│   ├── run_daily_digest.ps1  # 로그인 시 하루 한 번 다이제스트 실행
│   └── setup_daily_digest.ps1
├── web-dashboard/
│   ├── templates/
│   ├── app.py
│   └── README.md
├── .gitignore
├── .env.example              # 비밀값 설정 예시
├── config.json               # 루트 통합 설정(비보안)
├── setup_autostart.ps1       # Windows 자동 시작 태스크 등록
├── start_bot.ps1             # 텔레그램 봇 실행 스크립트
├── start_bot_auto_restart.ps1
└── README.md
```

## Config Policy

- 비보안 실행 설정은 `config.json`에 둡니다.
- 비밀번호·토큰·키는 `.env`와 `credentials/`에만 둡니다. 위치와 재발급 방법은 [인증 정보 목록](docs/CREDENTIALS.md)을 봅니다.
- `.env`는 자동 수정하지 않고, 변경 템플릿은 `.env.example`로 관리합니다.

## Autopilot Notes

- Heuristic 우선: URL 아카이브/검색/무결성 검사는 LLM 우회 실행
- LLM 라우팅은 `SKILLS.md`만 참조
- `skills_prompt_max_chars`로 스킬 컨텍스트 길이 보호(과도한 프롬프트 방지)

## Quick Start

1) 의존성 설치(각 프로젝트별)
2) 루트 `.env` 작성 (`.env.example` 참고)
3) 루트 `config.json` 확인
4) 실행:

- 콘텐츠 크롤러: `python content-crawler/main.py`
- 챗봇(텔레그램): `python chatbot/telegram_bot.py`
- 이메일 에이전트: `python email-agent/main.py`
- 웹 대시보드: 텔레그램 봇에게 "웹 대시보드 시작" 또는 `python web-dashboard/start.py`

## 카카오톡 알림 (선택)

실패·경고 알림을 텔레그램과 함께 카카오톡 "나와의 채팅"으로도 받습니다. 설정하지 않으면 꺼져 있고,
텔레그램 알림은 카카오톡 설정과 관계없이 그대로 갑니다.

- **보내는 알림**: Drive·사진 디스크 자동 백업 실패, 크롤링 에러 요약, 네이버 로그인 쿠키 만료
- **제한**: 한 통에 200자까지라 긴 내용은 줄입니다. 전체 내용은 텔레그램에서 확인합니다.

준비 ([카카오 개발자 사이트](https://developers.kakao.com)에서 본인 계정으로):

1. 앱을 만들고 [카카오 로그인]을 켭니다.
2. [카카오 로그인] > [동의항목]에서 "카카오톡 메시지 전송"(`talk_message`)을 사용하도록 설정합니다.
3. [앱] > [플랫폼 키] > [REST API 키]에서 리다이렉트 URI `http://localhost:8899/kakao`를 등록합니다.
   다른 주소를 등록했다면 `.env`의 `KAKAO_REDIRECT_URI`에 똑같이 적습니다.
4. 같은 화면의 REST API 키와 클라이언트 시크릿을 루트 `.env`의 `KAKAO_REST_API_KEY`, `KAKAO_CLIENT_SECRET`에 넣습니다.
5. 로그인하고 시험 메시지를 보냅니다.

```bash
python tools/kakao_login.py
python tools/kakao_login.py --test
```

토큰은 git에서 제외된 `credentials/kakao/token.json`에 저장합니다. 로그인은 약 두 달 유효하며, 만료 한 달 전부터
매일 크롤링이 끝날 때 자동으로 연장합니다. 만료되면 카카오톡 알림만 꺼지고 텔레그램으로 한 번 알려 줍니다.
상태는 `python tools/kakao_login.py --status`로 확인합니다. 끄려면 `credentials/kakao/token.json`을 지웁니다.

## Gemini 소스 편집 CLI

`GEMINI_API_KEY`를 루트 `.env`에 설정한 뒤 다음 명령으로 실행합니다.

```bash
python chatbot/local_gemini_chat.py
```

대화창에서 `/edit <요청>`을 입력하면 Gemini가 편집용 Python 스크립트를 생성합니다.
스크립트는 `.runtime/gemini_generated_edit.py`에 저장되고, 프로젝트 내부 파일만 접근할 수
있는 제한된 환경에서 실행됩니다. 실행 결과의 diff를 확인하고 `y`를 입력해야 실제 파일에
반영됩니다. 생성된 스크립트가 파싱·검증·실행에 실패하거나 변경 사항을 만들지 못하면 오류를
Gemini에 전달해 최대 3회까지 자동으로 다시 생성합니다.

```text
/edit chatbot/post_search.py의 검색 결과가 없을 때 안내 문구를 개선해줘
```

## Web Dashboard

포트포워딩 없이 내부망에서 웹 대시보드를 사용할 수 있습니다.

- **실행**: 텔레그램 봇에게 "웹 대시보드 시작" 메시지 전송
- **접속**: 텔레그램으로 받은 일회용 URL로 접속 (ngrok 터널)
- **보안**: 접속 토큰(기본 30일·100회, `NGROK_TOKEN_MINUTES`·`NGROK_TOKEN_MAX_USES`로 변경), 고정 ngrok 주소
- **기능**: 아카이브 조회/검색, 통계, 크롤링 트리거

자세한 내용은 [web-dashboard/README.md](web-dashboard/README.md) 참고
