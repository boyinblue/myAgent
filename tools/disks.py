"""사진 디스크(Data·Backup·MyPassport)의 마운트 상태, 켜기/끄기, Disk 수명.

MyPassport(HDD)는 systemd automount 로 접근할 때만 마운트되고 한동안 안 쓰면 풀린 뒤 회전을 멈춥니다
(scripts/linux/disk-power/install.sh). 마운트된 경로를 조회만 해도 유휴 시간이 다시 시작되므로,
여기서는 경로를 건드리지 않고 /proc 과 /dev 만 보고 상태를 알아냅니다.
"""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

HELPER = "/usr/local/sbin/myagent-disk"
USAGE_CACHE = Path(__file__).resolve().parent.parent / ".runtime" / "disk_usage.json"
ACTIONS = ("on", "sleep", "detach")
SSD_RATED_TBW = 300    # 삼성 860 EVO 500GB 의 보증 쓰기량 (TB)

# 외장 Backup 디스크 설정: config.json 의 photo_index.backup 섹션 (표시 라벨·마운트 경로·파일시스템 UUID).
# 설정값만 검증·저장하며 lsblk/mount/포맷 같은 디스크 작업은 하지 않습니다.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("PHOTO_INDEX_CONFIG") or (PROJECT_ROOT / "config.json"))
SECTION = "photo_index"
BACKUP_DEFAULTS = {"label": "Backup", "path": "", "fs_uuid": ""}
# 2차 백업(백업의 백업) 디스크: photo_index.backup2. path 가 비어 있으면 쓰지 않습니다.
BACKUP2_DEFAULTS = {"label": "MyPassport", "path": "", "fs_uuid": ""}
# SD카드 백업 디스크: photo_index.backup_sd (backup2 — 기존 photo_index.backup2(MyPassport)와 별개 섹션).
SD_BACKUP_DEFAULTS = {"label": "backup2", "path": "", "fs_uuid": ""}
# 동영상 보관 SSD: photo_index.videos (path 가 비어 있으면 대시보드에 표시하지 않습니다).
VIDEOS_DEFAULTS = {"label": "Videos", "path": "", "fs_uuid": ""}
# 3TB 백업 전용 HDD: photo_index.toshiba (평소 절전, 백업 때만 마운트).
TOSHIBA_DEFAULTS = {"label": "Toshiba 3TB", "path": "", "fs_uuid": ""}
_CONFIG_BAD_RE = re.compile(r"[\x00-\x1f\x7f;|&$`<>\"'\\*?]")
_FS_UUID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")


class DiskError(RuntimeError):
    pass


class DiskConfigError(ValueError):
    """외장 Backup 디스크 설정 값이 잘못됐거나 config.json 을 저장하지 못했을 때 (API 400)."""


def _config_file(path=None):
    return Path(path) if path is not None else Path(CONFIG_PATH)


def _read_config_file(path, missing_ok=True):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise DiskConfigError(f"설정 파일을 찾지 못했습니다: {path}")
    except (OSError, ValueError) as exc:
        raise DiskConfigError(f"설정 파일을 읽지 못했습니다: {exc}")
    if not isinstance(data, dict):
        raise DiskConfigError("config.json 형식이 올바르지 않습니다.")
    return data


def _validate_backup_label(value):
    text = str(value if value is not None else "").strip() or BACKUP_DEFAULTS["label"]
    if len(text) > 40 or re.search(r"[\x00-\x1f\x7f<>]", text):
        raise DiskConfigError("디스크 이름은 40자 이하이며 제어 문자·꺾쇠를 쓸 수 없습니다.")
    return text


def _validate_backup_path(value):
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if len(text) > 256 or not text.startswith("/") or text.rstrip("/") == "":
        raise DiskConfigError("마운트 경로는 '/'로 시작하는 절대 경로여야 합니다 (예: /mnt/backup).")
    if ".." in text.split("/") or "//" in text or _CONFIG_BAD_RE.search(text):
        raise DiskConfigError("마운트 경로에 .. 또는 허용되지 않는 문자를 쓸 수 없습니다.")
    return text.rstrip("/")


def _validate_fs_uuid(value):
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if not _FS_UUID_RE.match(text):
        raise DiskConfigError("파일시스템 UUID는 영문·숫자·-·_ 4~64자여야 합니다.")
    return text


_BACKUP_VALIDATORS = {"label": _validate_backup_label, "path": _validate_backup_path, "fs_uuid": _validate_fs_uuid}


def load_backup_config(path=None, key="backup", defaults=None):
    """config.json 의 photo_index.<key> 섹션을 기본값과 합쳐 돌려줍니다. 깨진 값은 기본값으로 대체."""
    try:
        raw = _read_config_file(_config_file(path))
    except DiskConfigError:
        raw = {}
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    current = sec.get(key) if isinstance(sec.get(key), dict) else {}
    out = dict(BACKUP_DEFAULTS if defaults is None else defaults)
    for field, fn in _BACKUP_VALIDATORS.items():
        if field in current:
            try:
                out[field] = fn(current[field])
            except DiskConfigError:
                pass
    return out


def load_backup2_config(path=None):
    """2차 백업 디스크 설정 (photo_index.backup2)."""
    return load_backup_config(path, "backup2", BACKUP2_DEFAULTS)


def load_backup_sd_config(path=None):
    """SD카드 백업 디스크 설정 (photo_index.backup_sd — /mnt/backup2 등)."""
    return load_backup_config(path, "backup_sd", SD_BACKUP_DEFAULTS)


def load_videos_config(path=None):
    """동영상 보관 디스크 설정 (photo_index.videos — /mnt/data2 등)."""
    return load_backup_config(path, "videos", VIDEOS_DEFAULTS)


def load_toshiba_config(path=None):
    """3TB 백업 전용 디스크 설정 (photo_index.toshiba — /mnt/toshiba 등)."""
    return load_backup_config(path, "toshiba", TOSHIBA_DEFAULTS)


def backup_config_view(path=None):
    cfg = load_backup_config(path)
    return {"config": cfg, "defaults": dict(BACKUP_DEFAULTS), "configured": bool(cfg.get("path"))}


def save_backup_config(values, path=None):
    """외장 Backup 디스크 설정을 검증해 config.json 의 photo_index.backup 에 원자적으로 저장합니다."""
    if not isinstance(values, dict):
        raise DiskConfigError("잘못된 요청입니다.")
    unknown = sorted(set(values) - set(BACKUP_DEFAULTS))
    if unknown:
        raise DiskConfigError(f"알 수 없는 설정 항목입니다: {', '.join(unknown)}")
    file_path = _config_file(path)
    raw = _read_config_file(file_path, missing_ok=True)
    sec = raw.get(SECTION) if isinstance(raw.get(SECTION), dict) else {}
    current = sec.get("backup") if isinstance(sec.get("backup"), dict) else {}
    merged = dict(BACKUP_DEFAULTS)
    for key, fn in _BACKUP_VALIDATORS.items():   # 일부 항목만 보내도 저장돼 있던 나머지는 유지
        if key in current:
            try:
                merged[key] = fn(current[key])
            except DiskConfigError:
                pass
    for key, value in values.items():
        merged[key] = _BACKUP_VALIDATORS[key](value)
    saved = dict(sec)
    saved["backup"] = {**current, **merged}
    raw[SECTION] = saved
    tmp = file_path.with_name(file_path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, file_path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise DiskConfigError(f"설정을 저장하지 못했습니다: {exc}")
    return merged


def mount_info(path, mountinfo="/proc/self/mountinfo"):
    """{"auto": automount 대상인지, "source", "fs_type", "mount_id": 실제 마운트 (없으면 None)}"""
    info = {"auto": False, "source": None, "fs_type": None, "mount_id": None}
    try:
        lines = Path(mountinfo).read_text(encoding="utf-8").splitlines()
    except OSError:   # 윈도우 등
        return info
    for line in lines:
        left, _, right = line.partition(" - ")
        fields, fs = left.split(), right.split()
        if len(fields) < 5 or len(fs) < 2 or fields[4].replace("\\040", " ") != str(path).rstrip("/"):
            continue
        if fs[0] == "autofs":
            info["auto"] = True
        else:
            info.update(fs_type=fs[0], source=fs[1], mount_id=fields[0])
    return info


def state(m):
    """매체 설정 하나의 상태. (상태, mount_info)
    on 켜짐 / standby 꺼져 있지만 접근하면 켜짐 / off 분리됨(꽂혀 있음) / absent 꽂혀 있지 않음"""
    info = mount_info((m.get("path") or "").strip())
    uuid = (m.get("fs_uuid") or "").strip()
    device = os.path.realpath(f"/dev/disk/by-uuid/{uuid}") if uuid and os.path.exists(f"/dev/disk/by-uuid/{uuid}") else None
    if info["source"]:
        if uuid and info["source"] != device:   # 뽑혔거나 다른 디스크가 마운트됨
            return "absent", info
        return "on", info
    if uuid and device is None:
        return "absent", info
    return ("standby" if info["auto"] else "off"), info


def usb_link(m, by_uuid="/dev/disk/by-uuid", sys_block="/sys/class/block"):
    """USB 로 연결된 디스크의 현재 연결 {"version": "3.0", "mbps": 5000}. USB 가 아니거나 꽂혀 있지 않으면 None.
    디스크 성능이 아니라 실제로 맺어진 속도라, USB 3.0 디스크도 2.0 허브에 꽂으면 2.0 으로 나옵니다.
    /sys 만 읽으므로 꺼진 디스크를 켜지 않습니다."""
    uuid = (m.get("fs_uuid") or "").strip()
    link = Path(by_uuid, uuid)
    if not uuid or not link.exists():
        return None
    node = Path(sys_block, os.path.basename(os.path.realpath(link))).resolve()
    for folder in node.parents:
        # USB 장치 폴더에만 speed 와 busnum 이 함께 있습니다
        if (folder / "speed").is_file() and (folder / "busnum").is_file():
            try:
                mbps = int(float((folder / "speed").read_text().strip()))
            except (OSError, ValueError):
                return None
            version = "3.0" if mbps == 5000 else "3.1+" if mbps > 5000 else "2.0" if mbps == 480 else "1.x"
            return {"version": version, "mbps": mbps}
    return None


# ---------------------------------------------------------------- 디스크 종류 (SD / NVMe / SSD / HDD)
# /sys 와 /dev 만 읽어 판별합니다 (읽기 전용, 디스크를 깨우지 않음).
MEDIA_LABELS = {"SD": "SD 카드", "NVMe": "NVMe SSD", "SSD": "SSD", "HDD": "HDD"}
SYS_BLOCK = "/sys/block"
_SPECIAL_BLOCK_RE = re.compile(r"^(?:loop|ram|zram|sr|fd|dm-|md|nbd|drbd)")


def _block_disk_name(device):
    """블록 디바이스 경로·이름에서 부모 디스크 이름을 구합니다.
    '/dev/mmcblk0p2' → 'mmcblk0', '/dev/nvme0n1p1' → 'nvme0n1', '/dev/sda1' → 'sda'.
    루프백·가상·알 수 없는 이름은 None (추측하지 않음)."""
    raw = str(device or "").strip()
    if not raw:
        return None
    if raw.startswith("/"):
        try:
            raw = os.path.basename(os.path.realpath(raw))
        except (OSError, ValueError):
            return None
    else:
        raw = raw.rstrip("/").rsplit("/", 1)[-1]
    if not raw or _SPECIAL_BLOCK_RE.match(raw):
        return None
    m = re.match(r"^(mmcblk\d+)(?:p\d+)?$", raw)
    if m:
        return m.group(1)
    m = re.match(r"^(nvme\d+n\d+)(?:p\d+)?$", raw)
    if m:
        return m.group(1)
    m = re.match(r"^((?:sd|hd|vd|xvd)[a-z]+?)\d*$", raw)
    if m:
        return m.group(1)
    return None


UDEV_DATA_ROOT = "/run/udev/data"


def _udev_rotation_type(disk, base, udev_data=None):
    """udev 데이터베이스의 ATA 회전 속도( ID_ATA_ROTATION_RATE_RPM )로 SSD(0) / HDD(>0) 를 판별합니다.
    JMicron 같은 USB-SATA 브리지는 SSD 도 queue/rotational=1 로 보고하므로, 커널 값보다 ATA 조회 값을 우선합니다.
    /sys 와 /run/udev/data 만 읽으며 디스크를 깨우지 않습니다. 확인할 수 없으면 None."""
    try:
        majmin = (base / disk / "dev").read_text(encoding="utf-8").strip()
        major, minor = majmin.split(":", 1)
    except (OSError, ValueError):
        return None
    root = Path(udev_data) if udev_data is not None else Path(UDEV_DATA_ROOT)
    try:
        text = (root / f"b{major}:{minor}").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("E:ID_ATA_ROTATION_RATE_RPM="):
            rate = line.split("=", 1)[1].strip()
            if rate.isdigit():
                return "SSD" if int(rate) == 0 else "HDD"
            break
    return None


def media_type(device, sys_block=None, udev_data=None):
    """디스크 매체 종류: 'SD' | 'NVMe' | 'SSD' | 'HDD' | None.
    mmcblk*→SD, nvme*→NVMe, sd/hd/vd/xvd 는 /sys/block/<disk>/removable 이 1 이면 USB 카드리더기(SD 카드),
    그 다음 udev 의 ATA 회전 속도(0=SSD, >0=HDD), 그것이 없으면 /sys/block/<disk>/queue/rotational (0=SSD, 1=HDD).
    USB 외장 HDD(MyPassport 등)는 removable=0 이라 회전 속도대로 HDD 가 됩니다.
    확인할 수 없으면 None — 추측하지 않습니다."""
    disk = _block_disk_name(device)
    if not disk:
        return None
    if disk.startswith("mmcblk"):
        return "SD"
    if disk.startswith("nvme"):
        return "NVMe"
    base = Path(sys_block) if sys_block is not None else Path(SYS_BLOCK)
    try:
        removable = (base / disk / "removable").read_text(encoding="utf-8").strip()
    except OSError:
        removable = ""
    if removable == "1":   # USB microSD 카드리더기는 sd* + ROTA=1 로 잡히므로 removable 을 먼저 봅니다
        return "SD"
    by_udev = _udev_rotation_type(disk, base, udev_data)
    if by_udev:
        return by_udev
    try:
        rotational = (base / disk / "queue" / "rotational").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return {"0": "SSD", "1": "HDD"}.get(rotational)


def media_info(device, sys_block=None, udev_data=None):
    """{"media_type", "media_label"} — 알 수 없으면 둘 다 None."""
    kind = media_type(device, sys_block, udev_data)
    return {"media_type": kind, "media_label": MEDIA_LABELS.get(kind) if kind else None}


def device_for(m, mount=None, by_uuid="/dev/disk/by-uuid"):
    """설정 항목(m)과 상태 mount_info 로 디스크 디바이스 경로를 찾습니다 (/dev/sda1 등). 없으면 None.
    마운트된 경로는 건드리지 않고 mountinfo 의 source 와 /dev/disk/by-uuid 링크만 봅니다."""
    source = str((mount or {}).get("source") or "").strip()
    if source.startswith("/dev/"):
        try:
            real = os.path.realpath(source)
        except (OSError, ValueError):
            real = source
        if real.startswith("/dev/"):
            return real
    uuid = (m.get("fs_uuid") or "").strip()
    if uuid:
        link = Path(by_uuid, uuid)
        try:
            if link.exists():
                return os.path.realpath(str(link))
        except OSError:
            pass
    return None


def wake(m):
    """꺼져 있는 디스크를 켭니다 (automount). 켜졌으면 True. HDD 가 다시 도는 데 몇 초 걸립니다."""
    try:
        os.listdir(m["path"])
    except OSError:
        return False
    return state(m)[0] == "on"


def _is_hdd(m, info):
    """마운트 경로는 건드리지 않고 /sys·/dev 정보만으로 HDD 회전 디스크인지 봅니다."""
    try:
        return media_type(device_for(m, info)) == "HDD"
    except Exception:
        return False


def usage(m):
    """용량 {total, used, free}. 저절로 꺼지는 디스크(MyPassport·Toshiba 같은 절전 HDD)는 켜질 때(새 마운트) 한 번 재서
    저장해 두고 그 값을 씁니다. 모르면 None.

    켜져 있는 동안 주기적으로 다시 재지 않습니다 — 마운트된 경로를 조회(statvfs)만 해도 유휴 시간이 다시 시작되어
    디스크가 절전에 들어가지 못하기 때문입니다. 마운트가 새로 생겼을 때(mount_id 가 바뀜)만 잽니다.
    HDD 는 automount 설정 여부와 상관없이 항상 이 방식으로 재서, 15초 주기로 용량을 읽다가 디스크를 깨우는 일이 없게 합니다."""
    st, info = state(m)
    cache_mode = bool(info.get("auto")) or (st != "absent" and _is_hdd(m, info))
    if not cache_mode:
        return shutil.disk_usage(m["path"])._asdict() if st == "on" else None
    try:
        cache = json.loads(USAGE_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    name = m.get("name") or m["path"]
    old = cache.get(name) or {}
    if st == "on" and old.get("mount_id") != info["mount_id"]:
        old = {**shutil.disk_usage(m["path"])._asdict(), "mount_id": info["mount_id"], "at": time.time()}
        cache[name] = old
        USAGE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = USAGE_CACHE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, USAGE_CACHE)
    return {k: old[k] for k in ("total", "used", "free")} if "total" in old else None


def control(m, action):
    """디스크 켜기/끄기. 실패하면 DiskError (사용 중인 프로그램 이름 포함)."""
    if action not in ACTIONS:
        raise DiskError("지원하지 않는 동작입니다")
    if not os.path.exists(HELPER):
        raise DiskError("scripts/linux/disk-power/install.sh 를 먼저 실행하세요")
    try:
        r = subprocess.run(["sudo", "-n", HELPER, action, str(m.get("name") or "").lower()],
                           capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise DiskError("디스크가 1분 안에 응답하지 않았습니다")
    if r.returncode:
        raise DiskError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else "실패했습니다")


# ---------------------------------------------------------------- SSD 수명

def _busctl(*args):
    r = subprocess.run(["busctl", "--json=short", *args], capture_output=True, text=True, timeout=10)
    if r.returncode:
        raise DiskError(r.stderr.strip()[:200] or "busctl 실패")
    return json.loads(r.stdout)["data"]


def ssd_health(m):
    """디스크 관리자(UDisks)가 주기적으로 읽어 둔 SMART 값. {wear_left, written_tb, rated_tb, hours, errors, failing, temperature}"""
    part = os.path.realpath(f"/dev/disk/by-uuid/{m['fs_uuid']}")
    disk = Path(f"/sys/class/block/{os.path.basename(part)}").resolve().parent.name
    svc, ata = "org.freedesktop.UDisks2", "org.freedesktop.UDisks2.Drive.Ata"
    drive = _busctl("get-property", svc, f"/org/freedesktop/UDisks2/block_devices/{disk}", f"{svc}.Block", "Drive")
    return parse_smart(_busctl("call", svc, drive, ata, "SmartGetAttributes", "a{sv}", "0")[0],
                       _busctl("get-property", svc, drive, ata, "SmartFailing"))


def parse_smart(attributes, failing=False):
    a = {row[0]: row for row in attributes}   # (id, 이름, 플래그, 현재 값, 최악, 기준, 원본 값, 단위)
    raw = lambda i: a[i][6] if i in a else None
    return {"wear_left": a[177][3] if 177 in a else None,
            "written_tb": raw(241) * 512 / 1e12 if 241 in a else None, "rated_tb": SSD_RATED_TBW,
            "hours": raw(9) // 3_600_000 if 9 in a else None,
            # 재할당 섹터, 쓰기 실패, 삭제 실패, 불량 블록, 복구 못 한 오류
            "errors": sum(raw(i) or 0 for i in (5, 181, 182, 183, 187) if i in a),
            "failing": bool(failing)}


# ---------------------------------------------------------------- /mnt 드라이브 탐색 (읽기 전용)
# Settings 탭의 외장 Backup 디스크 설정에서 /mnt 아래 폴더·마운트된 드라이브를 둘러보기만 합니다.
# 마운트·언마운트·포맷·삭제 같은 변경 작업은 이 코드에 없습니다.

DISK_BROWSE_ROOT_ENV = "MYAGENT_DISK_BROWSE_ROOT"
DEFAULT_BROWSE_ROOT = "/mnt"
MOUNTINFO_PATH = "/proc/self/mountinfo"
LSBLK_TIMEOUT_SECONDS = 5


class DiskBrowseError(ValueError):
    """드라이브 탐색 요청이 잘못됐거나 허용 범위(/mnt) 밖일 때 (API 4xx)."""

    def __init__(self, message, status=400, code="invalid_path"):
        super().__init__(message)
        self.status = status
        self.code = code


def browse_root():
    """탐색 기본 루트. 기본은 /mnt 이고 MYAGENT_DISK_BROWSE_ROOT 로 바꿀 수 있습니다 (시험용)."""
    raw = (os.environ.get(DISK_BROWSE_ROOT_ENV) or "").strip()
    return Path(raw) if raw else Path(DEFAULT_BROWSE_ROOT)


def _unescape_mount(value):
    return (value.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def read_mount_table(mountinfo=None):
    """{마운트 경로: {"fstype", "source", "auto"}} — /proc/self/mountinfo 를 읽기만 합니다."""
    table = {}
    try:
        text = Path(mountinfo or MOUNTINFO_PATH).read_text(encoding="utf-8")
    except OSError:
        return table
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        fields, fs = left.split(), right.split()
        if len(fields) < 5 or len(fs) < 2:
            continue
        mp = _unescape_mount(fields[4]).rstrip("/") or "/"
        fstype, source = fs[0], fs[1]
        cur = table.get(mp)
        if fstype == "autofs":   # automount 대기 중인 자리 — 실제 마운트는 아님
            table[mp] = {"fstype": (cur or {}).get("fstype"), "source": (cur or {}).get("source"),
                         "auto": True}
        else:
            table[mp] = {"fstype": fstype, "source": source, "auto": bool(cur and cur.get("auto"))}
    return table


def _int_or_none(value):
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _walk_lsblk(nodes, out):
    if not isinstance(nodes, list):
        return
    for node in nodes:
        if not isinstance(node, dict):
            continue
        name = str(node.get("name") or "").strip()
        info = {
            "label": (str(node.get("label") or "").strip() or None),
            "uuid": (str(node.get("uuid") or "").strip() or None),
            "fstype": (str(node.get("fstype") or "").strip() or None),
            "size": _int_or_none(node.get("size")),
            "device": (f"/dev/{name}" if name else None),
        }
        mountpoints = node.get("mountpoints")
        candidates = list(mountpoints) if isinstance(mountpoints, list) else []
        if isinstance(node.get("mountpoint"), str):
            candidates.append(node["mountpoint"])
        for mp in candidates:
            if isinstance(mp, str) and mp:
                out[mp.rstrip("/") or "/"] = dict(info)
        _walk_lsblk(node.get("children"), out)


def lsblk_table():
    """{마운트 경로: {"label", "uuid", "fstype", "size", "device"}} — lsblk -J -b 결과 (실패하면 {})."""
    try:
        result = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,LABEL,UUID,FSTYPE,SIZE,MOUNTPOINT"],
            capture_output=True, text=True, timeout=LSBLK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode:
        return {}
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return {}
    out = {}
    if isinstance(data, dict):
        _walk_lsblk(data.get("blockdevices"), out)
    return out


def _dev_link_map(kind):
    """{realpath(/dev/...): 이름} — /dev/disk/by-uuid · by-label (읽을 수 없으면 {})."""
    out = {}
    try:
        for item in (Path("/dev/disk") / kind).iterdir():
            try:
                out[os.path.realpath(str(item))] = item.name
            except OSError:
                pass
    except OSError:
        pass
    return out


def _real_device(source):
    if not source:
        return None
    try:
        return os.path.realpath(source)
    except (OSError, ValueError):
        return None


def _browse_meta(path, mounts, lsblk, dev_uuid=None, dev_label=None):
    """한 경로의 읽기 전용 메타데이터. 마운트되지 않은 폴더면 mounted=False, 나머지는 None."""
    mp = str(path).rstrip("/") or "/"
    m = mounts.get(mp) or {}
    ls = lsblk.get(mp) or {}
    source = m.get("source")
    if not ls and source:
        real_source = _real_device(source)
        for info in lsblk.values():
            dev = info.get("device")
            if dev and (dev == source or (real_source and _real_device(dev) == real_source)):
                ls = info
                break
    mounted = bool(m.get("fstype") or (ls and mp in lsblk))
    info = {"mounted": mounted, "fs_uuid": None, "label": None,
            "size_bytes": None, "free_bytes": None, "fstype": None,
            "media_type": None, "media_label": None}
    if not mounted:
        return info
    fstype = m.get("fstype") or ls.get("fstype")
    info["fstype"] = fstype or None
    info.update(media_info(ls.get("device") or source))
    uuid, label = ls.get("uuid"), ls.get("label")
    real_source = _real_device(source)
    if real_source:
        uuid = uuid or (dev_uuid or {}).get(real_source)
        label = label or (dev_label or {}).get(real_source)
    info["fs_uuid"] = uuid or None
    info["label"] = label or None
    size = ls.get("size")
    try:
        st = os.statvfs(mp)
        total = int(st.f_blocks * st.f_frsize)
        free = int(st.f_bavail * st.f_frsize)
        info["size_bytes"] = int(size) if size else (total or None)
        info["free_bytes"] = free
    except OSError:
        info["size_bytes"] = int(size) if size else None
    return info


def browse_dir(path="", root=None, mountinfo=None, lsblk=None):
    """`root`(기본 /mnt) 안의 한 디렉터리를 읽기 전용으로 둘러봅니다.

    - `..` 구성요소나 심볼릭 링크로 root 밖을 가리키는 경로는 거절/제외합니다.
    - 반환: {root, path, parent, entries: [...], current: {...}}
    - 각 항목: {name, path, is_dir, mounted, fs_uuid, label, size_bytes, free_bytes, fstype, media_type, media_label}
    """
    root_path = Path(root) if root is not None else browse_root()
    try:
        root_resolved = root_path.resolve(strict=False)
    except OSError:
        root_resolved = root_path
    raw = "" if path is None else str(path).strip()
    if "\x00" in raw:
        raise DiskBrowseError("경로가 올바르지 않습니다.", 400, "invalid_path")
    if raw and any(part == ".." for part in raw.replace("\\", "/").split("/")):
        raise DiskBrowseError("탐색 범위 밖으로 나가는 경로(..)는 볼 수 없습니다.", 400, "invalid_path")
    if not raw or raw == "/":
        target = root_resolved
    else:
        cleaned = raw.rstrip("/")
        candidate = Path(cleaned) if cleaned.startswith("/") else (root_resolved / cleaned)
        try:
            target = candidate.resolve(strict=False)
        except OSError:
            raise DiskBrowseError("경로를 확인하지 못했습니다.", 400, "invalid_path")
    if target != root_resolved and root_resolved not in target.parents:
        raise DiskBrowseError("이 디렉터리 밖의 경로는 탐색할 수 없습니다.", 403, "outside_root")
    try:
        if not target.exists() or not target.is_dir():
            raise DiskBrowseError("디렉터리를 찾을 수 없습니다.", 404, "not_found")
    except OSError:
        raise DiskBrowseError("디렉터리를 찾을 수 없습니다.", 404, "not_found")

    mounts = read_mount_table(mountinfo or MOUNTINFO_PATH)
    lsblk_map = lsblk_table() if lsblk is None else lsblk
    dev_uuid, dev_label = _dev_link_map("by-uuid"), _dev_link_map("by-label")

    entries = []
    try:
        with os.scandir(target) as scan:
            for item in scan:
                try:
                    child = Path(item.path)
                    is_symlink = item.is_symlink()
                    resolved = child.resolve(strict=False) if is_symlink else child
                    # /mnt 밖을 가리키는 심볼릭 링크는 목록에도 올리지 않습니다
                    if resolved != root_resolved and root_resolved not in resolved.parents:
                        continue
                    is_dir = resolved.is_dir()
                    if is_symlink and not resolved.exists():
                        continue
                except OSError:
                    continue
                meta = _browse_meta(resolved if is_symlink else child, mounts, lsblk_map, dev_uuid, dev_label)
                entries.append({"name": item.name, "path": str(child), "is_dir": is_dir, **meta})
    except OSError as exc:
        raise DiskBrowseError(f"디렉터리를 읽지 못했습니다: {exc.strerror or exc}", 403, "not_readable")

    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    parent = str(target.parent) if target != root_resolved else None
    current = {"name": target.name or str(target), "path": str(target), "is_dir": True,
               **_browse_meta(target, mounts, lsblk_map, dev_uuid, dev_label)}
    return {"root": str(root_resolved), "path": str(target), "parent": parent,
            "entries": entries, "current": current}
