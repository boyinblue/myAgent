# MyAgent 사진 업로더 (MyAgentUploader.exe) — v1.1.6

Windows PC에 꽂은 **외장하드의 사진·동영상**을 myAgent 서버의 사진 보관함과 파일 내용(`sha256`)으로 대조해

| 분류 | 뜻 | 할 수 있는 일 |
|---|---|---|
| **업로드 대상** | 서버에 없는 사진 (sha256 불일치) | 체크한 항목을 서버로 업로드 |
| **삭제 가능** | 서버에 이미 있는 사진 (**sha256 100% 일치**) | 체크한 항목을 외장하드에서 삭제 (기본: Windows 휴지통) |
| **서버에서 지운 사진** | 서버 정리함(`photo_trash`)에서 지운 사진 | 다시 올리지 않도록 별도 표시 · **기본 체크 해제** · 체크 후 **⬆ 선택 강제 업로드**(Yes/No 확인) 또는 **🗑 선택 파일 삭제**(외장하드 로컬 정리) |

으로 나눠 보여 주는 가벼운 데스크톱 앱입니다. Python 표준 라이브러리(tkinter)만 써서 단일 `.exe`로 빌드합니다.
현재 버전은 창 제목(`MyAgent 사진 업로더 v1.1.6`)과 상단 헤더에 표시되고, 새 버전은 앱 안에서 확인·교체합니다.
버전의 단일 진실 공급원은 `version.py` 의 `APP_VERSION` 입니다.

## 받기 · 실행

1. GitHub 저장소 → **Releases** 의 최신 릴리스(`v1.1.6` 이상)에서 `MyAgentUploader.exe` 를 내려받습니다.
   (Actions 실행의 아티팩트 **`MyAgentUploader-exe`** 에도 같은 파일이 올라옵니다 — 이쪽은 GitHub 로그인이 필요합니다.)
2. `MyAgentUploader.exe` 를 두 번 눌러 실행합니다. 설치가 필요 없습니다. (Windows 10/11 64비트)
3. 처음 실행하면 창이 열리고, 토큰·주소는 이 PC의 로컬 설정 파일에만 저장됩니다:
   `%APPDATA%\MyAgentUploader\config.json` (저장소에는 절대 올리지 않습니다)

> Windows SmartScreen 이 "알 수 없는 앱" 경고를 띄우면 "추가 정보 → 실행"을 누르면 됩니다 (서명하지 않은 개인용 실행 파일).
> 앱을 한 번 실행한 뒤부터는 시작할 때 최신 릴리스를 조용히 확인하고, 새 버전이 있으면 업데이트할지 물어봅니다.

## 사용법

### 1) 서버 연결

- **서버 주소**: 기본 `https://boyinblue.duckdns.org`.
  집에서 파이와 직결 LAN(10.42.0.1)으로 붙을 때는 목록에서 `https://10.42.0.1` 을 고르고
  **"자체 서명 인증서 허용"** 을 체크하세요 (파이의 자체 서명 HTTPS 인증서용).
- **기기 토큰**을 이미 알고 있으면 붙여 넣고 **연결 확인**을 누릅니다.
- 토큰이 없으면 대시보드 → 설정의 **📱 아이폰 앱 QR 연결** 창을 열어 **PC 앱 코드**를 확인한 뒤
  앱의 **페어링 코드로 연결**을 눌러 입력하세요. 코드는 5분 안에 한 번만 쓸 수 있고, 성공하면 기기 토큰을 받아 저장합니다.
- **연결 확인**은 `GET /api/phone/ping` 으로 토큰과 서버 저장 매체 상태를 확인합니다.

### 2) 외장하드 스캔

**📁 폴더 선택…** 으로 외장하드(또는 사진 폴더)를 고르고 **🔍 스캔 시작**.
- 하위 폴더까지 재귀 스캔합니다. 확장자: JPG/JPEG/PNG/HEIC/HEIF/GIF/WEBP/BMP/TIF/TIFF, RAW(DNG/CR2/CR3/NEF/ARW/ORF/RW2), 동영상(MP4/MOV/M4V/3GP/AVI/MKV/MTS/M2TS/WMV/MPG/MPEG/WEBM)
- `$RECYCLE.BIN` · `System Volume Information` · `.photo_trash` · `.incoming` · 점(`.`)으로 시작하는 숨김 폴더/파일은 건너뜁니다.
- 파일마다 `sha256` 을 계산하고, 서버 `POST /api/phone/check-hashes` 에 **500개씩 배치**로 물어 세 목록으로 나눕니다.
  서버는 해시의 존재/삭제 여부만 돌려주며 경로·파일 이름·민감/숨김 정보는 보내지 않습니다.
- **✕ 취소**로 언제든 중단할 수 있습니다.
- **🧹 빈 폴더 정리** — 지금 고른 폴더 아래의 **빈 디렉토리**(파일·하위 폴더가 없고, 하위 빈 폴더를 함께 지우면 비게 되는 폴더)를 깊은 폴더부터(`os.rmdir`) 정리합니다. 개수와 샘플 경로를 확인 대화상자로 보여 주고, 확인해야만 지웁니다. 맨 위 폴더(루트)와 `$RECYCLE.BIN` · `System Volume Information` · `.Spotlight-V100` · `.Trashes` 같은 시스템 폴더는 건드리지 않습니다. 완료 후 `N개 빈 폴더 삭제 (실패 M개)` 를 표시합니다.
- 목록(업로드 대상 · 삭제 가능 · 서버에서 지운 사진)의 **행을 더블클릭**하면 그 로컬 파일을 Windows 기본 연결 프로그램으로 엽니다 (사진·동영상 바로 보기). **‘선택’ 칸 더블클릭은 체크 토글**이며 파일을 열지 않습니다. 파일이 이미 없으면 안내만 띄웁니다.

### 3) 업로드

- **업로드 대상** 탭에서 올릴 항목을 체크(기본 전체 체크)하고 **⬆ 선택 항목 업로드**.
- 파일을 하나씩 `PUT /api/phone/upload` 로 보냅니다 (진행률·실패 목록 표시, 실패한 파일만 다시 체크해 재시도).
- **촬영 시각(`X-Created-At`)**: 사진 파일의 **EXIF 촬영일**(`DateTimeOriginal` → `DateTimeDigitized` → `DateTime` 순)을 먼저 보내고, EXIF 가 없거나 `0000:00:00 00:00:00`·비정상 연도·깨진 파일이면 기존처럼 파일 수정시각(`mtime`)으로 넘어갑니다. 서버는 이 시각으로 저장 폴더(`<YY>년도/<YYYYMM>/`)를 정하므로, 옛날 외장하드 사진도 실제 촬영 연/월 폴더로 들어갑니다. (JPEG · TIFF · PNG(eXIf) · WebP(EXIF) 지원, 표준 라이브러리만 사용)
- 서버가 중복(`duplicate`)이나 정리함에서 지운 사진(`deleted`)으로 거절한 파일은 저장되지 않습니다.
- 업로드에 성공한 사진은 서버에 생겼으므로 자동으로 **삭제 가능** 목록으로 옮겨집니다.

### 4) 외장하드에서 삭제

- **삭제 가능** 탭은 **기본 체크 해제**입니다. 지울 항목을 직접 체크하고 **🗑 선택 항목 삭제**.
- **확인 대화상자**가 반드시 뜨고, 확인해야만 지웁니다. 대화상자에 개수·줄어드는 공간·휴지통/영구 삭제 여부가 나옵니다.
- 기본은 **Windows 휴지통으로 이동**(되돌릴 수 있음, `SHFileOperationW` + `FOF_ALLOWUNDO`).
  **"영구 삭제"** 체크박스를 켰을 때만 완전히 지웁니다 — 되돌릴 수 없습니다.
- 삭제 직전에 세 가지를 다시 확인합니다:
  1. 서버에 **지금도** 그 해시가 있는지 한 번 더 대조 (`check-hashes`)
  2. 스캔한 폴더 안의 일반 파일인지 (폴더 밖 경로·심볼릭 링크 거부)
  3. 파일의 `sha256` 을 **다시 계산**해 스캔 때와 같을 때만 (스캔 뒤 내용이 바뀐 파일은 건너뜀)
- 휴지통 이동은 Windows 휴지통을 비워야 디스크 공간이 완전히 회수됩니다.
- **삭제한 항목은 성공하는 즉시** 메모리 목록 · 체크 집합 · 목록 화면 · 스캔 캐시(`scan_cache.db`)에서 빠집니다. 실패한 항목만 목록에 남고 사유가 결과 창에 나열됩니다.

### 5) 서버에서 지운 사진

- **서버에서 지운 사진** 탭은 대시보드 정리함(`photo_trash`, 복원되지 않은 것)에 기록이 있는 사진입니다.
  실수로 다시 올라와 되살아나지 않도록 별도로 보여 주고 **기본 체크 해제**합니다.
  (그냥 올리면 서버가 거절합니다.)
- 정말 다시 올리고 싶으면 이 탭에서 항목을 체크하고 **⬆ 선택 강제 업로드** 를 누릅니다.
  - **Yes / No 확인 창** — `선택한 N개 파일은 예전에 서버에서 지운 기록이 있습니다. 정말 다시 업로드할까요?`
  - **No** 를 고르면 아무 것도 하지 않습니다. **Yes** 를 고르면 `X-Force-Upload: 1` 헤더로 업로드합니다.
  - 서버는 정리함(photo_trash) 기록이 있어도 그 사진을 다시 저장하고 그 정리함 기록을 되돌림(restored_at)으로 닫습니다.
  - 성공한 사진은 **서버에서 지운 사진** 목록 · 체크 집합 · 스캔 캐시에서 빠지고 **삭제 가능** 목록으로 옮겨집니다.
  - 체크한 항목이 없으면 안내만 띄웁니다.
- 서버 정리함에 그대로 남아 있는 사진은 외장하드에서도 지울 수 있습니다 — 이 탭에서 항목을 체크하고 **🗑 선택 파일 삭제**.
  - **확인 대화상자**가 반드시 뜨고, 위에 쓴 것과 같은 **영구 삭제** 체크박스(두 탭이 함께 바뀜)를 공유합니다. 대화상자에 개수·줄어드는 공간·`휴지통으로 이동` / `영구 삭제` 여부가 나옵니다 (기본은 휴지통으로 이동).
  - 지우기 전에 서버에 다시 물어 **정리함(`photo_trash`, deleted)에 여전히 있고 살아 있는 사본(`uploaded`)에는 없는 해시**만 지웁니다. 그 사이 서버에서 복원·재업로드된 사진은 지우지 않고 실패 사유(`서버에서 복원·재업로드되어 지금은 서버에 있습니다`)에 표시합니다.
  - 로컬 안전 검사(스캔한 폴더 안 · 심볼릭 링크 아님 · 일반 파일 · `sha256` 재계산 일치)를 통과한 파일만 지우고, 성공한 항목은 목록·체크 집합·스캔 캐시에서 즉시 빠집니다.

### 6) 로컬 스캔 캐시 (`scan_cache.db`)

스캔 결과를 PC의 SQLite 파일 **`%APPDATA%\MyAgentUploader\scan_cache.db`** 에 저장합니다.

- 파일별로 **경로 + 크기(size) + 수정시각(mtime) → `sha256`**, 마지막 분류·서버 상태를 기억합니다.
- **앱을 다시 켜면** 직전 스캔 폴더의 캐시된 목록을 바로 복원해 보여 줍니다 (스캔 상태 줄에 복원된 항목 수 · 마지막 스캔 시각).
- 다시 **🔍 스캔 시작** 을 누르면 `path + size + mtime` 이 바뀌지 않은 파일은 `sha256` 을 다시 계산하지 않고 캐시를 재사용합니다.
  **새 파일 · 변경된 파일만** 해시합니다 (진행 문구에 `캐시 재사용 N개 · 새로 계산 M개` 표시).
  삭제·이동된 파일(현재 스캔에 없는 경로)은 캐시에서 정리됩니다. 서버 대조(`check-hashes`)는 매번 새로 합니다.
- **업로드 완료** 시 캐시의 해당 파일을 즉시 '삭제 가능'으로, **외장하드 삭제 완료** 시 캐시에서 즉시 제거합니다.
- 작은 버튼: **🧹 캐시 지우고 다시 스캔** (캐시를 비우고 모든 파일 sha256 새로 계산) · **캐시 비우기** (목록과 캐시를 비움).
- 캐시 파일을 못 열어도 앱은 캐시 없이 정상 동작합니다 (`캐시 비어 있음` 대신 안내 문구 표시).

### 7) 버전 표시 · 자동 업데이트

- 현재 버전(`version.py` 의 `APP_VERSION`)을 **창 제목**과 **상단 헤더 라벨**(`v1.1.3`)에 표시합니다.
- 최신 버전 소스는 공개 **GitHub Releases API** 입니다 (토큰 불필요):
  `https://api.github.com/repos/boyinblue/myAgent/releases/latest`
  — 릴리스 자산 `MyAgentUploader.exe` 와, 있으면 `latest.json`(`{"version", "sha256", "size", "notes"}`)을 읽습니다.
  (`latest.json` 이 없으면 자산의 `digest` 필드에서 sha256 을 읽습니다.)
- **앱 시작 시** 백그라운드로 확인하고(네트워크 오류·릴리스 없음은 조용히 무시), **🔄 업데이트 확인** 버튼으로도 확인합니다.
- 새 버전이 있으면 `새 버전 vX.Y.Z가 있습니다. 지금 업데이트할까요?` 확인 팝업 → 승인 시
  1) `.exe` 를 임시 폴더(`%APPDATA%\MyAgentUploader\update`)로 내려받고
  2) `sha256` 을 검증한 뒤 (제공된 경우)
  3) 작은 `.bat` 도우미(`apply_update.bat`)로 현재 프로세스(PID) 종료를 기다렸다가(최대 약 30초) 기존 `.exe` 를 교체하고 새 `.exe` 를 다시 실행합니다.
  - `.bat` 은 부모 실행 파일(PyInstaller `--onefile`)이 물려준 런타임 환경변수(`_MEIPASS2` · `PYTHONHOME` · `PYTHONPATH` · `TCL_LIBRARY` · `TK_LIBRARY` · `PATH` 의 `_MEIxxxxx` 항목)를 지운 상태로 새 `.exe` 를 띄우고, 새 실행 파일이 있는 폴더를 작업 디렉터리(`/D`)로 지정합니다 (`v1.1.3`).
  - `.bat` 은 숨은 콘솔(`CREATE_NO_WINDOW`)로 실행해 검은 창이 뜨지 않습니다 (`v1.1.5`). 교체는 **업데이트 전 버전**의 코드가 하므로,
    `v1.1.4` 이하에서 자동 업데이트할 때는 검은 창이 마지막으로 한 번 더 뜰 수 있습니다 — 피하려면 `.exe` 를 직접 내려받아 바꾸세요.
  - 진행 상황(시작 · 대기 · 교체 · 재실행 시각과 결과)은 `apply_update.bat` 과 같은 폴더의 `apply_update.log` 에 남습니다.
- **PyInstaller `--onefile` 실행 파일일 때만** 교체합니다. 소스 실행(`python myagent_uploader.py`)에서는 안내만 표시합니다.

## ⚠ 안전 안내

- **스캔하자마자 자동으로 지우는 일은 없습니다.** 목록 표시 → 사용자가 체크 → 확인 대화상자 → 삭제 순서입니다.
- 삭제는 서버에 같은 내용(`sha256` 100% 일치)이 확인된 파일만 가능합니다.
- 파이가 **인덱싱만 한 외장하드**(예: 파이에 연결해 스캔했던 같은 디스크)를 PC에서 스캔하는 경우, 서버에는 파일 사본이 아니라
  목록만 있을 수 있습니다. 그런 디스크는 삭제 목록을 그대로 지우면 유일한 원본이 사라질 수 있으니 꼭 확인하고 지우세요.
- 기기 토큰은 로컬 설정 파일에만 저장되며, 코드·저장소·로그에 남지 않습니다. 토큰이 새면 대시보드에서 `.env` 의
  `PHONE_UPLOAD_TOKEN` 을 바꾸면 즉시 무효가 됩니다.

## 개발

```bash
# 전체 로직 테스트 (GUI 없이 — 스캔·해시·분류·삭제 안전 검증·mock 서버 API·설정 저장·스캔 캐시·업데이트)
python3 -m unittest discover -s pc-photo-uploader/tests -p "test_*.py" -v

# 단일 exe 빌드 (Windows)
pip install pyinstaller
cd pc-photo-uploader
pyinstaller --onefile --windowed --name MyAgentUploader --clean --noconfirm myagent_uploader.py
# → dist/MyAgentUploader.exe
```

GitHub Actions `.github/workflows/build-pc-uploader-2.yml` 이 `windows-latest` 에서 테스트 → PyInstaller 빌드 → 아티팩트
`MyAgentUploader-exe` 업로드를 자동으로 합니다 (`pc-photo-uploader/**` 푸시 시 또는 수동 실행).

### 새 버전 내보내기 (릴리스)

1. `pc-photo-uploader/version.py` 의 `APP_VERSION` 을 올립니다 (예: `1.1.0` → `1.2.0`).
2. 커밋·푸시하면 `PC 업로더 앱 빌드` 워크플로가 테스트·빌드를 돌고 아티팩트 `MyAgentUploader-exe` 를 만듭니다.
3. 아티팩트의 `MyAgentUploader.exe` 를 GitHub **Release** 태그 `vX.Y.Z` 에 자산으로 올립니다.
   함께 `latest.json` 을 올리면 좋습니다:
   `{"version": "X.Y.Z", "sha256": "<exe의 sha256>", "size": <바이트>, "notes": "변경 내용"}`
4. 게시(publish)하면 이전 버전 앱의 시작 시 확인·🔄 업데이트 확인에서 새 버전을 찾습니다.

### 파일 구성

| 파일 | 역할 |
|---|---|
| `myagent_uploader.py` | 진입점 (`MyAgentUploader.exe` 로 빌드되는 스크립트) |
| `version.py` | 버전 단일 진실 공급원 (`APP_VERSION`, `window_title()`, 릴리스 저장소/자산 이름) |
| `gui.py` | tkinter 한국어 GUI (버전 헤더 · 연결 설정 · 스캔/캐시 · 빈 폴더 정리 · 3개 목록 탭(더블클릭으로 열기) · 업로드/삭제 진행률 · 업데이트 확인) |
| `scanner.py` | 재귀 스캔 · sha256 · 3분류 · 삭제 전 안전 검증 (순수 로직) |
| `exif_time.py` | EXIF 촬영일 추출(JPEG·TIFF·PNG·WebP, 표준 라이브러리) → `X-Created-At` 값(ISO 8601), 없으면 mtime fallback |
| `scan_cache.py` | SQLite 로컬 스캔 캐시 (`path+size+mtime` → sha256 · 마지막 분류/서버 상태, 복원·재사용·정리) |
| `updater.py` | GitHub Releases 확인 · SHA-256 검증 다운로드 · `.bat` 교체 스크립트 |
| `api_client.py` | `ping` · `check-hashes` · `upload` · `pairing/exchange` (Bearer 기기 토큰, 표준 라이브러리) |
| `deleter.py` | 휴지통 이동(`SHFileOperationW` FOF_ALLOWUNDO / send2trash) · 영구 삭제 |
| `empty_dirs.py` | 빈 디렉토리 bottom-up 탐색 · 시스템 폴더 제외 · `os.rmdir` 제거 (순수 로직) |
| `settings_store.py` | 로컬 설정 파일 읽기/쓰기 (`%APPDATA%\MyAgentUploader\config.json`) |
| `tests/test_scanner.py` | 로직 단위 테스트 (mock HTTP 서버 포함) |
| `tests/test_exif_time.py` | EXIF 촬영일 추출 우선순위 · `0000:00:00`/미래 연도 무시 · 손상/미지원 파일 mtime fallback · `X-Created-At` 전달 테스트 |
| `tests/test_gui_checked_sets.py` | GUI 체크 집합(전체 선택/해제·토글) 회귀 테스트 |
| `tests/test_scan_cache.py` | 스캔 캐시 저장·복원·변경 감지·삭제 정리·상태 갱신 테스트 |
| `tests/test_updater.py` | 버전 비교 · 릴리스 응답 해석 · 업데이트 확인 · 다운로드 검증 · `.bat` 테스트 |
| `tests/test_gui_force_upload.py` | '서버에서 지운 사진' 강제 업로드(Yes/No 확인·`X-Force-Upload` 헤더·목록/캐시 이동) 테스트 |
| `tests/test_gui_deleted_cleanup.py` | '서버에서 지운 사진' 로컬 삭제(확인 문구·서버 재확인·복원 시 차단·휴지통/영구 삭제·목록/캐시 즉시 제거) 테스트 |
| `tests/test_gui_cache_update.py` | GUI 버전 표시 · 캐시 복원/갱신 · 업데이트 확인 대화 흐름 테스트 |
| `tests/test_gui_delete_open.py` | 삭제 후 목록/체크/캐시 제거 · 실패 항목 유지 · 더블클릭 열기(체크 칸 제외) · 빈 폴더 정리 대화 테스트 |
| `tests/test_empty_dirs.py` | 빈 폴더 bottom-up 탐색/제거 · 파일 있는 폴더·루트·시스템 폴더 보존 테스트 |
