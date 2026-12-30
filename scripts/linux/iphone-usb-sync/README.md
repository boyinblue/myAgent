# 아이폰 USB 자동 복사 (라즈베리파이)

아이폰을 USB 케이블로 라즈베리파이에 꽂으면 **새 사진·동영상만 골라 SSD(myAgent 사진 매체)로 자동 복사**하고, 필요하면 `photo_index.py scan` 까지 이어서 실행합니다.

- **아이폰은 읽기만 합니다.** 아이폰 안의 파일을 지우거나 바꾸지 않습니다.
- 이미 복사한 파일은 이름·크기와 기록 파일(`.iphone-usb-sync.state` — 기기 모드는 `.iphone-usb-sync.<하위 폴더>.state`)로 판단해 건너뜁니다.
- **저장 위치:** `DEST_DIR/<YY년도>/<YYYYMM>/<파일명>`. 기본 `DEST_DIR=/mnt/data1/Pictures` 라서 예를 들어 2026년 12월 사진은
  `/mnt/data1/Pictures/26년도/202612/IMG_0001.HEIC` 에 저장됩니다. 촬영일은 EXIF `DateTimeOriginal` 우선, 없으면 파일 수정일(mtime) 기준입니다.
  Wi-Fi 업로드(아이폰 앱)와 같은 사진 폴더 규칙이라 USB·Wi-Fi 어느 쪽으로 들어와도 같은 곳에 모입니다.
- **손상 방지:** `ifuse -u <UDID> -s <마운트>` (단일 스레드 FUSE, libimobiledevice/ifuse#107 대응)로 마운트하고,
  복사한 `.part` 를 256 KiB 블록으로 나눠 내용이 같은 비-0 블록이 두 번 이상 나오면(읽기 밀림 서명) `.part` 를 버리고
  `COPY_ATTEMPTS`(기본 3)번까지 다시 받습니다. 정상 파일만 본 이름으로 옮깁니다.
- **이름 충돌:** 같은 폴더에 같은 이름이 이미 있으면 덮어쓰지 않습니다 — 내용(sha256)이 같으면 건너뛰고, 다르면 `IMG_0001_2.HEIC` 처럼 `_2`, `_3` … 을 붙입니다.
- **내용 중복 건너뜀:** 사진 인덱스 DB(`photo_index.db`)의 해시를 읽기 전용으로 한 번 읽어 두고,
  새 파일의 SHA-256 이 이미 있으면(`Pictures/`·Wi-Fi 업로드 등) 복사본을 버리고 건너뜁니다
  (`DEDUPE_INDEX_DB=1`, 기본). 대조하는 해시는 `photos.sha256`, 실제 행이 남아 있는 `photo_files`, 앱이 보낸 업로드 원본의
  `phone_uploads.sha256`(인덱싱이 EXIF 를 고친 경우의 원본 해시), 정리함으로 옮긴 `photo_trash.sha256`(이미 뺀 중복을 다시 가져오지 않게)입니다.
  같은 실행 안에서 복사한 파일의 해시도 메모리에 더해, 한 아이폰의 두 DCIM 폴더에 같은 파일이 있어도 한 번만 복사합니다.
  DB·`python3`·`sqlite3` 가 없거나 DB 를 읽지 못하면 경고를 한 번 남기고 평소처럼 복사합니다 (백업을 막지 않음).
- 복사 중 케이블이 빠지면 숨김 `.part` 파일만 남고 본 이름으로 바뀌지 않아, 다음 실행 때 다시 받습니다. (사진 스캔은 `.part` 를 보지 않습니다.)
- SSD 가 마운트되지 않았으면 **SD카드를 채우지 않도록 중단**합니다 (`REQUIRE_MOUNT=1`).
- udev 이벤트가 겹쳐도 `flock` 잠금으로 한 번에 하나만 실행합니다.

## 동작 순서

1. 아이폰을 꽂으면 udev 규칙(`ATTR{idVendor}=="05ac"`)이 `myagent-iphone-sync.service` 를 시작합니다.
2. `usbmuxd` 에 아이폰이 나타나고 신뢰(`idevicepair validate`)가 확인될 때까지 잠깐(기본 30초) 기다립니다.
3. `ifuse -s` 로 임시 폴더에 마운트 → `DCIM/` 아래 새 파일만 `.incoming` 의 `.part` 로 받아 검증 → `DEST_DIR/<YY년도>/<YYYYMM>/` 로 이동 → 마운트 해제·임시 폴더 정리(`trap EXIT`, 실패해도 항상).
4. 새 파일이 있으면 `REPO_DIR/tools/photo_index.py scan` 을 실행합니다 (실패해도 복사는 성공으로 처리).

## 준비물과 설치

라즈베리파이에서 (저장소 루트 기준):

```bash
sudo apt-get update && sudo apt-get install -y usbmuxd libimobiledevice-utils ifuse
cd scripts/linux/iphone-usb-sync
sudo ./install.sh
```

한 줄로 하면:

```bash
sudo bash scripts/linux/iphone-usb-sync/install.sh
```

패키지가 없으면 `install.sh` 가 apt 명령을 안내합니다. 자동 설치를 원하면 `sudo INSTALL_DEPS=1 ./install.sh`.

설치되는 파일:

| 파일 | 위치 |
| --- | --- |
| 복사 스크립트 | `/usr/local/bin/iphone-usb-sync.sh` (저장소 스크립트를 가리키는 심볼릭 링크 — `git pull` 만으로 최신이 됩니다) |
| 설정 | `/etc/myagent-iphone-sync.conf` (이미 있으면 **덮어쓰지 않음**) |
| udev 규칙 | `/etc/udev/rules.d/99-myagent-iphone-sync.rules` |
| systemd 서비스 | `/etc/systemd/system/myagent-iphone-sync.service` (`User=` 는 `sudo` 를 부른 계정) |

## 아이폰 최초 연결

1. 아이폰을 USB **데이터 케이블**로 연결하고 잠금을 해제합니다.
2. 폰 화면에 뜨는 **"이 컴퓨터 신뢰"** 를 누릅니다.
3. 한 번만 페어링을 저장해 둡니다 (계정에서 한 번):

   ```bash
   idevicepair pair
   idevicepair validate     # OK 가 나오면 준비 완료
   ```

> 잠금 상태에서는 `idevicepair validate` 가 실패하고 서비스가 "잠금 해제·신뢰" 안내를 남긴 뒤 끝납니다. 잠금 해제 후 다시 꽂거나 `iphone-usb-sync.sh` 를 직접 실행하세요.

## 여러 기기(UDID) · 대시보드 제어

아이폰마다 고유한 `UDID` 가 있어 대시보드에서 기기별로 별칭·자동 복사 여부를 관리합니다.
사진은 기기와 상관없이 `Pictures/<YY년도>/<YYYYMM>/` 에 모으고, 이미 복사한 기록만 기기별 상태 파일로 둡니다.

```
/mnt/data1/Pictures/
├── 26년도/202612/IMG_0001.HEIC     ← 여러 기기에서 온 사진이 촬영일별로 모임
├── 25년도/202510/IMG_0002.MOV
├── .iphone-usb-sync.00008110.state  ← UDID 00008110… 기기의 복사 기록 (하위 폴더 이름 = 대시보드에서 바꿀 수 있음)
└── .iphone-usb-sync.00008030.state  ← UDID 00008030… (자동 복사 꺼 두면 udev 자동 실행에서 건너뜀)
```

- 다른 기기가 같은 이름·같은 내용의 사진을 보내면 기존 사진을 덮어쓰지 않고 건너뜁니다. 이름이 같아도 내용이 다르면 `_2` 를 붙여 저장합니다.
- **기기별 복사 기록**의 파일 이름에 쓰는 하위 폴더(subfolder)는 사진 경로가 아니라 이 상태 파일 이름에만 쓰입니다.

- 기기 등록부·진행 상태는 `REPO_DIR/data/` 아래 `iphone_usb_devices.json` · `iphone_usb_status.json` 에 원자적으로 기록됩니다
  (`.gitignore` 됨). `DEVICES_FILE` · `STATUS_FILE` 로 위치를 바꿀 수 있습니다.
- 대시보드 **Settings → 📱 iPhone USB 자동 복사** (관리자 전용)에서 기기별 **별칭 · 저장 하위 폴더 · 자동 복사 ON/OFF**,
  **지금 복사 / 미리보기(dry-run)**, 전역 켜기/끄기, 새 기기 자동 복사 기본값을 관리합니다.
  진행 중이면 Porter 가 `USB 복사 중 (내 iPhone) · 12/80장` 처럼 실시간으로 보여 줍니다.
- `AUTO_TRIGGER=1` (systemd 서비스에 설정) 인 udev 자동 실행에서는 `auto_sync: false` 인 기기를 건너뜁니다.
  대시보드의 수동 복사(`--udid`, `AUTO_TRIGGER=0`)는 꺼 두어도 실행됩니다.
- 새 기기는 `auto_sync_default` 가 켜져 있으면 자동 등록되고(하위 폴더 이름 기본값 = UDID 앞 8자리),
  꺼져 있으면 건너뜁니다. 등록은 수동 `iphone-usb-sync.sh --udid <UDID>` 로도 할 수 있습니다.
- 상태 JSON(`iphone_usb_status.json`): `connected_devices`, `active`, `udid`, `device_name`, `alias`, `state`
  (`idle`·`waiting`·`mounting`·`copying`·`indexing`·`error`·`done`), `total`, `copied`, `skipped`, `failed`,
  `current_file`, `updated_at`, `last_error`, `last_sync_at`, `recent`(최근 20줄).
- 기존에 설치한 라즈베리파이에서는 한 번 다시 설치해야 `/usr/local/bin/iphone-usb-sync.sh` 가 저장소 스크립트의
  심볼릭 링크(이후 `git pull` 로 자동 갱신)가 되고 서비스의 `AUTO_TRIGGER=1` · SHA-256 중복 스킵이 반영됩니다:
  `sudo bash scripts/linux/iphone-usb-sync/install.sh` (기존 `/etc` 설정은 유지).
- `REPO_DIR` 설정이 비어 있어도 설치본(심볼릭 링크)이나 저장소 안 스크립트에서 실행되면 스크립트의 실제 위치로
  저장소를 찾아 `config.json`의 `photo_index.db` 로 내용 중복 확인을 합니다 (`--config` 로 설정을 직접 지정한 실행 제외).

## 설정 (`/etc/myagent-iphone-sync.conf`)

처음 설치하면 `myagent-iphone-sync.conf.example` 이 복사됩니다. 주요 항목:

| 항목 | 기본값 | 설명 |
| --- | --- | --- |
| `DEST_DIR` | `/mnt/data1/Pictures` | 사진 폴더의 뿌리. 아래 `<YY년도>/<YYYYMM>/` 에 저장 |
| `REQUIRE_MOUNT` | `1` | SSD 미마운트 시 중단 |
| `DEST_MOUNT` | `""` | 확인할 마운트 지점(예: `/mnt/data1`). 비우면 `DEST_DIR` 이 `/` 가 아닌 마운트 위인지 자동 확인 |
| `LAYOUT` | `pictures` | `pictures`=`DEST_DIR/<YY년도>/<YYYYMM>/`, `flat`=`DEST_DIR` 바로 아래 파일만 (`dcim` 은 예전 이름으로 pictures 와 같음) |
| `MOUNT_DIR` | `""` | 비우면 `/tmp` 임시 폴더 사용·자동 정리 |
| `STATE_FILE` | `""` | 비우면 `--source` 는 `DEST_DIR/.iphone-usb-sync.state`, 기기 모드는 `DEST_DIR/.iphone-usb-sync.<하위 폴더>.state` |
| `EXCLUDE_AAE` | `1` | `.AAE` 보정 파일 건너뜀 (`0` 이면 복사) |
| `DEVICE_WAIT_SECONDS` | `30` | 아이폰·신뢰 확인 대기 시간 |
| `REPO_DIR` | 설치 시 자동 | myAgent 저장소 경로 (사진 인덱스 실행용) |
| `RUN_INDEX` | `1` | 새 파일이 있을 때 `photo_index.py scan` 실행 |
| `INDEX_MEDIA` | `""` | 특정 매체만 스캔(예: `SSD`). 비우면 config.json 의 모든 매체 |
| `INDEX_CMD` | `""` | scan 대신 직접 실행할 명령 (선택) |
| `DEDUPE_INDEX_DB` | `1` | `photo_index.db` 의 SHA-256 으로 이미 있는 사진(다른 기기·Wi-Fi 업로드 등)은 복사하지 않고 건너뜀 (`0` 이면 끔) |
| `PHOTO_INDEX_DB` | `""` | `photo_index.db` 경로 (선택). 비우면 `REPO_DIR/config.json` 의 `photo_index.db` → `REPO_DIR/photo_index.db` → `REPO_DIR/archive/photo_index.db` 순으로 찾음 |
| `COPY_ATTEMPTS` | `3` | 복사 직후 256 KiB 중복 블록(손상)을 찾으면 `.part` 를 버리고 다시 받는 최대 횟수 |
| `DRY_RUN` | `0` | `1` 이면 복사 없이 목록만 |
| `AUTO_TRIGGER` | `0` | `1` 이면 udev 자동 실행 — `auto_sync: false` 기기는 건너뜀 (서비스에 설정됨) |
| `AUTO_SYNC_DEFAULT` | `""` | 새 기기 자동 복사 기본값. 비우면 대시보드 설정(`config.auto_sync_default`) |
| `DEVICES_FILE` | `REPO_DIR/data/iphone_usb_devices.json` | UDID 별 별칭·하위 폴더·자동 복사 설정 |
| `STATUS_FILE` | `REPO_DIR/data/iphone_usb_status.json` | 진행 상태 JSON (대시보드·Porter 가 읽음) |

설정을 바꾼 뒤 서비스 재시작은 필요 없습니다(꽂을 때마다 새로 읽음). 환경 변수는 설정 파일보다 우선합니다:

```bash
sudo DEST_DIR=/mnt/data1/Pictures RUN_INDEX=0 /usr/local/bin/iphone-usb-sync.sh --dry-run
```

## 수동 시험

아이폰을 연결한 상태에서:

```bash
/usr/local/bin/iphone-usb-sync.sh --dry-run      # 무엇을 복사할지만 출력
/usr/local/bin/iphone-usb-sync.sh                # 연결된 모든 아이폰 복사 + 인덱스
/usr/local/bin/iphone-usb-sync.sh --udid <UDID>  # 특정 기기만 복사
```

아이폰 없이 복사 로직만 시험하려면:

```bash
/usr/local/bin/iphone-usb-sync.sh --source /경로/가짜아이폰루트   # 그 안에 DCIM/ 이 있어야 함
```

## 자동 동작 확인

```bash
journalctl -u myagent-iphone-sync -f
systemctl status myagent-iphone-sync.service
```

성공 로그 예:

```
[INFO] 시작 (DEST_DIR=/mnt/data1/Pictures, LAYOUT=pictures, DRY_RUN=0)
[INFO] 대상 마운트 확인: /mnt/data1/Pictures → /mnt/data1
[INFO] 아이폰 감지: <UDID>
[INFO] 아이폰 마운트 완료: /tmp/myagent-iphone.XXXXXX
[INFO] 복사: DCIM/100APPLE/IMG_0001.HEIC → 26년도/202612/IMG_0001.HEIC (2345678 bytes)
[INFO] 복사 결과: 새 파일 1개 (2345678 bytes), 이미 있음 12개, 제외 13개, 실패 0개
[INFO] 사진 인덱스 실행: ... tools/photo_index.py scan
```

## 저장 구조와 사진 인덱스

```
/mnt/data1/
└── Pictures/                        ← Wi-Fi 업로드(아이폰 앱)와 USB 자동 복사가 함께 쓰는 사진 폴더
    ├── 26년도/
    │   └── 202612/
    │       ├── IMG_0001.HEIC
    │       └── IMG_0002.MOV
    ├── 25년도/202510/…
    ├── .incoming/                   ← 받는 중인 .part 임시 파일 (스캔 제외, 하루 지난 조각은 정리)
    └── .iphone-usb-sync.<하위 폴더>.state   ← 기기별 복사 기록
```

- `photo_index.py` 는 `/mnt/data1` 전체를 스캔하므로 복사 후 새 사진이 대시보드에 나타납니다.
- **Wi-Fi 업로드와 병행해도 중복 저장을 줄입니다.** USB 복사는 `photo_index.db` 의 SHA-256 을 보고 다른 곳에 이미 인덱싱된 사진과 내용이 같으면 복사하지 않습니다 (`DEDUPE_INDEX_DB=1`). 다만 사진 인덱스에 아직 없는 사진은 두 곳에 생길 수 있으니, `RUN_INDEX=1` 로 복사 뒤 인덱스를 이어서 실행하는 것이 좋습니다.
- USB 복사본은 파일 이름 그대로(`IMG_0001.HEIC`)이고 촬영일은 EXIF·파일 이름에서 읽습니다. 내용이 같은 사진을 건너뛴 경우 기록 파일(`.iphone-usb-sync.state`)에 `DEDUP:<sha256>` 으로 남고, 다음 연결에서는 다시 받지 않고 건너뜁니다.
- **iCloud "iPhone 저장 공간 최적화" 주의:** 원본이 iCloud 에만 있고 기기에는 썸네일만 있는 사진은 USB(DCIM)로 가져올 수 없습니다. 전부 받으려면 설정 → 사진 → **"원본 다운로드"** (또는 최적화 끄기)로 기기에 원본을 받아 둔 뒤 연결하세요.

## 문제 해결

| 증상 | 확인·해결 |
| --- | --- |
| `아이폰을 사용할 수 없습니다 — 잠금을 해제…` | 잠금 해제 후 "이 컴퓨터 신뢰". 처음이면 `idevicepair pair`. `idevicepair validate` 로 상태 확인 |
| `usbmuxd 에 보이는 iOS 기기가 없습니다` | 다른 Apple 기기(이어폰·키보드)일 수 있음. `systemctl status usbmuxd`, `idevice_id -l` 확인, USB 재연결 |
| `ifuse 로 마운트하지 못했습니다` | 잠금 해제 상태인지 확인. `sudo apt-get install -y ifuse libimobiledevice-utils usbmuxd` |
| `256 KiB 중복 블록(손상 의심) … 복사본 폐기하고 다시 받습니다` | ifuse 읽기 손상(#107) 서명이 걸린 복사본을 버리고 다시 받는 중. 계속 실패하면 `COPY_ATTEMPTS` 를 늘리거나 기기를 다시 연결 |
| `대상 디스크가 마운트되어 있지 않습니다` | SSD 마운트(`lsblk`, `mountpoint /mnt/data1`) 확인 후 다시 꽂기. 마운트 지점이 다르면 `DEST_MOUNT`·`DEST_DIR` 수정 |
| 자동 실행이 안 됨 | `udevadm control --reload-rules`, `udevadm monitor` 로 이벤트 확인, `journalctl -u myagent-iphone-sync` 확인 |
| `REPO_DIR 에 tools/photo_index.py 가 없어…` | `/etc/myagent-iphone-sync.conf` 의 `REPO_DIR` 을 저장소 경로로 맞추기 |
| 사진이 iCloud 에만 있음 | 위 iCloud "원본 다운로드" 참고 |

## 제거

```bash
sudo rm -f /etc/udev/rules.d/99-myagent-iphone-sync.rules \
           /etc/systemd/system/myagent-iphone-sync.service \
           /usr/local/bin/iphone-usb-sync.sh
sudo udevadm control --reload-rules
sudo systemctl daemon-reload
# 설정·기록도 지우려면: sudo rm -f /etc/myagent-iphone-sync.conf /mnt/data1/Pictures/.iphone-usb-sync.*.state
```

복사해 둔 사진은 지워지지 않습니다.

## 파일 목록

- `iphone-usb-sync.sh` — 복사 스크립트
- `myagent-iphone-sync.conf.example` — 설정 예시
- `99-myagent-iphone-sync.rules` — udev 규칙
- `myagent-iphone-sync.service` — systemd 서비스 (oneshot)
- `install.sh` — 설치 스크립트
