# MyAgent 사진 업로더 (MyAgentUploader.exe)

Windows PC에 꽂은 **외장하드의 사진·동영상**을 myAgent 서버의 사진 보관함과 파일 내용(`sha256`)으로 대조해

| 분류 | 뜻 | 할 수 있는 일 |
|---|---|---|
| **업로드 대상** | 서버에 없는 사진 (sha256 불일치) | 체크한 항목을 서버로 업로드 |
| **삭제 가능** | 서버에 이미 있는 사진 (**sha256 100% 일치**) | 체크한 항목을 외장하드에서 삭제 (기본: Windows 휴지통) |
| **서버에서 지운 사진** | 서버 정리함(`photo_trash`)에서 지운 사진 | 다시 올리지 않도록 별도 표시 · **기본 체크 해제** |

으로 나눠 보여 주는 가벼운 데스크톱 앱입니다. Python 표준 라이브러리(tkinter)만 써서 단일 `.exe`로 빌드합니다.

## 받기 · 실행

1. GitHub 저장소 → **Actions** → `PC 업로더 앱 빌드 (MyAgentUploader.exe)` 실행의 아티팩트 **`MyAgentUploader-exe`** 를 내려받습니다.
2. `MyAgentUploader.exe` 를 두 번 눌러 실행합니다. 설치가 필요 없습니다. (Windows 10/11 64비트)
3. 처음 실행하면 창이 열리고, 토큰·주소는 이 PC의 로컬 설정 파일에만 저장됩니다:
   `%APPDATA%\MyAgentUploader\config.json` (저장소에는 절대 올리지 않습니다)

> Windows SmartScreen 이 "알 수 없는 앱" 경고를 띄우면 "추가 정보 → 실행"을 누르면 됩니다 (서명하지 않은 개인용 실행 파일).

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

### 3) 업로드

- **업로드 대상** 탭에서 올릴 항목을 체크(기본 전체 체크)하고 **⬆ 선택 항목 업로드**.
- 파일을 하나씩 `PUT /api/phone/upload` 로 보냅니다 (진행률·실패 목록 표시, 실패한 파일만 다시 체크해 재시도).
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

### 5) 서버에서 지운 사진

- **서버에서 지운 사진** 탭은 대시보드 정리함(`photo_trash`, 복원되지 않은 것)에 기록이 있는 사진입니다.
  실수로 다시 올라와 되살아나지 않도록 별도로 보여 주고 **기본 체크 해제**합니다.
  (체크해서 올려도 서버가 거절합니다.)

## ⚠ 안전 안내

- **스캔하자마자 자동으로 지우는 일은 없습니다.** 목록 표시 → 사용자가 체크 → 확인 대화상자 → 삭제 순서입니다.
- 삭제는 서버에 같은 내용(`sha256` 100% 일치)이 확인된 파일만 가능합니다.
- 파이가 **인덱싱만 한 외장하드**(예: 파이에 연결해 스캔했던 같은 디스크)를 PC에서 스캔하는 경우, 서버에는 파일 사본이 아니라
  목록만 있을 수 있습니다. 그런 디스크는 삭제 목록을 그대로 지우면 유일한 원본이 사라질 수 있으니 꼭 확인하고 지우세요.
- 기기 토큰은 로컬 설정 파일에만 저장되며, 코드·저장소·로그에 남지 않습니다. 토큰이 새면 대시보드에서 `.env` 의
  `PHONE_UPLOAD_TOKEN` 을 바꾸면 즉시 무효가 됩니다.

## 개발

```bash
# 로직 테스트 (GUI 없이 — 스캔·해시·분류·삭제 전 안전 검증·mock 서버 API·설정 저장)
python3 -m unittest discover -s pc-photo-uploader/tests -p test_scanner.py -v

# 단일 exe 빌드 (Windows)
pip install pyinstaller
cd pc-photo-uploader
pyinstaller --onefile --windowed --name MyAgentUploader --clean --noconfirm myagent_uploader.py
# → dist/MyAgentUploader.exe
```

GitHub Actions `.github/workflows/build-pc-uploader.yml` 이 `windows-latest` 에서 테스트 → PyInstaller 빌드 → 아티팩트
`MyAgentUploader-exe` 업로드를 자동으로 합니다 (`pc-photo-uploader/**` 푸시 시 또는 수동 실행).

### 파일 구성

| 파일 | 역할 |
|---|---|
| `myagent_uploader.py` | 진입점 (`MyAgentUploader.exe` 로 빌드되는 스크립트) |
| `gui.py` | tkinter 한국어 GUI (연결 설정 · 스캔 · 3개 목록 탭 · 업로드/삭제 진행률) |
| `scanner.py` | 재귀 스캔 · sha256 · 3분류 · 삭제 전 안전 검증 (순수 로직) |
| `api_client.py` | `ping` · `check-hashes` · `upload` · `pairing/exchange` (Bearer 기기 토큰, 표준 라이브러리) |
| `deleter.py` | 휴지통 이동(`SHFileOperationW` FOF_ALLOWUNDO / send2trash) · 영구 삭제 |
| `settings_store.py` | 로컬 설정 파일 읽기/쓰기 (`%APPDATA%\MyAgentUploader\config.json`) |
| `tests/test_scanner.py` | 로직 단위 테스트 (mock HTTP 서버 포함) |
