"""사진 디스크(Data·Backup·MyPassport)의 마운트 상태, 켜기/끄기, Disk 수명.

MyPassport(HDD)는 systemd automount 로 접근할 때만 마운트되고 한동안 안 쓰면 풀린 뒤 회전을 멈춥니다
(scripts/linux/disk-power/install.sh). 마운트된 경로를 조회만 해도 유휴 시간이 다시 시작되므로,
여기서는 경로를 건드리지 않고 /proc 과 /dev 만 보고 상태를 알아냅니다.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

HELPER = "/usr/local/sbin/myagent-disk"
USAGE_CACHE = Path(__file__).resolve().parent.parent / ".runtime" / "disk_usage.json"
USAGE_REFRESH = 1800   # 켜져 있는 동안 용량을 다시 재는 간격 (유휴 시간보다 길어야 저절로 꺼질 수 있음)
ACTIONS = ("on", "sleep", "detach")
SSD_RATED_TBW = 300    # 삼성 860 EVO 500GB 의 보증 쓰기량 (TB)


class DiskError(RuntimeError):
    pass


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


def wake(m):
    """꺼져 있는 디스크를 켭니다 (automount). 켜졌으면 True. HDD 가 다시 도는 데 몇 초 걸립니다."""
    try:
        os.listdir(m["path"])
    except OSError:
        return False
    return state(m)[0] == "on"


def usage(m):
    """용량 {total, used, free}. 저절로 꺼지는 디스크는 켜질 때 한 번 재서 저장해 두고 그 값을 씁니다. 모르면 None."""
    st, info = state(m)
    if not info["auto"]:
        return shutil.disk_usage(m["path"])._asdict() if st == "on" else None
    try:
        cache = json.loads(USAGE_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    name = m.get("name") or m["path"]
    old = cache.get(name) or {}
    if st == "on" and (old.get("mount_id") != info["mount_id"] or time.time() - old.get("at", 0) > USAGE_REFRESH):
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
