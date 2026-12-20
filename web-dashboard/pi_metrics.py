# -*- coding: utf-8 -*-
"""Settings 탭 Health Check 의 🌡️ 라즈베리파이 온도 · 쓰로틀(throttled) 수집 · 이력 API.

라즈베리파이에서 60초마다 CPU 온도(/sys/class/thermal/thermal_zone0/temp),
`vcgencmd get_throttled` 결과, (라즈베리파이 5라면) `vcgencmd pmic_read_adc` 의
EXT5V 입력 전압과 보드 전력 추정치를 읽어 최대 24시간(1,440개) 이력을
메모리·디스크에 남기고, 대시보드가 온도 선 그래프 · 쓰로틀 단계 그래프 ·
전력·입력 전압 그래프로 보여 줍니다.

- GET /api/health/pi-metrics   현재 값 + 이력(최대 24시간) JSON
- /api/health 응답에도 현재 스냅샷(pi_metrics)을 함께 붙입니다 (app.py).

런타임 파일: .runtime/pi_metrics.json (gitignore 대상, 원자적으로 저장)
  환경변수로 바꿀 수 있습니다:
    DASHBOARD_PI_METRICS_FILE              저장 경로
    DASHBOARD_PI_METRICS_SAMPLER=0         백그라운드 샘플러 끄기
    DASHBOARD_PI_METRICS_INTERVAL_SECONDS  샘플 간격(초, 기본 60)
라즈베리파이가 아닌 곳(개발 PC)에서는 온도 센서·vcgencmd 가 없어도 예외 없이 null 로 돌아옵니다.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_METRICS_FILE = Path(
    os.environ.get("DASHBOARD_PI_METRICS_FILE") or (PROJECT_ROOT / ".runtime" / "pi_metrics.json")
)
THERMAL_PATH = Path(os.environ.get("DASHBOARD_PI_THERMAL_PATH") or "/sys/class/thermal/thermal_zone0/temp")
VCGENCMD = os.environ.get("DASHBOARD_PI_VCGENCMD") or "vcgencmd"
PROC_DIR = Path(os.environ.get("DASHBOARD_PI_PROC_DIR") or "/proc")

# 새로 추가한 CPU · 메모리 · 네트워크 · 디스크 · Load 지표 (옛 저장 파일에는 없어도 None 으로 채웁니다)
NEW_METRIC_FIELDS = (
    "cpu_pct", "iowait_pct", "mem_pct",
    "net_rx_kbps", "net_tx_kbps",
    "disk_read_mbs", "disk_write_mbs",
    "load1",
)
# /proc/diskstats 에서 뺄 가상 장치 접두사 (loop·ram·zram 등은 실제 디스크 I/O 가 아닙니다)
DISK_SKIP_PREFIXES = ("loop", "ram", "zram", "dm-", "md", "sr", "fd")
# sda1 · vda1 · xvda1 · mmcblk0p1 · nvme0n1p1 · mmcblk0boot0 같은 파티션(부모 디스크와 중복) 이름
PARTITION_RE = re.compile(
    r"^(?:(?:mmcblk\d+|nvme\d+n\d+|(?:sd|vd|hd|xvd)[a-z]+)p?\d+|mmcblk\d+boot\d+)$"
)

MAX_POINTS = 1440                 # 24시간 × 60초
INTERVAL_SECONDS = 60.0
SAMPLER_ENV = "DASHBOARD_PI_METRICS_SAMPLER"
INTERVAL_ENV = "DASHBOARD_PI_METRICS_INTERVAL_SECONDS"
VCGENCMD_TIMEOUT = 2.0
PMIC_TIMEOUT = 2.0

# `vcgencmd get_throttled` 비트 정의 (https://www.raspberrypi.com/documentation/computers/os.html)
# bit 0~3: 지금 발생 중, bit 16~19: 부팅 후 한 번이라도 발생한 이력
FLAG_DEFS = (
    (0x1, "under_voltage", "저전압", False),
    (0x2, "arm_freq_capped", "주파수 제한", False),
    (0x4, "throttled", "현재 쓰로틀", False),
    (0x8, "soft_temp_limit", "과열", False),
    (0x10000, "under_voltage_past", "저전압 이력", True),
    (0x20000, "arm_freq_capped_past", "주파수 제한 이력", True),
    (0x40000, "throttled_past", "쓰로틀 이력", True),
    (0x80000, "soft_temp_limit_past", "과열 이력", True),
)

_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
# `vcgencmd pmic_read_adc` 한 줄: `3V3_SYS_A current(1)=0.23600000A` · `EXT5V_V volt(24)=5.08301600V`
_PMIC_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+)\s+(?:volt|current)\(\d+\)\s*=\s*([-+]?\d+(?:\.\d+)?)\s*([AV])\s*$"
)

bp = Blueprint("pi_metrics", __name__)
_auth = {"is_authenticated": lambda: False}

_sampler_lock = threading.Lock()
_sampler_thread = None
_sampler_stop_event = None


# ---------------------------------------------------------------- 파싱

def parse_throttled(text):
    """`vcgencmd get_throttled` 출력(`throttled=0x50005`)이나 16진 문자열에서 정수를 읽습니다.
    읽을 수 없으면 None."""
    if text is None:
        return None
    if isinstance(text, bool):
        return None
    if isinstance(text, int):
        return text if text >= 0 else None
    raw = str(text).strip()
    if not raw:
        return None
    m = _HEX_RE.search(raw)
    if not m:
        return None
    try:
        return int(m.group(0), 16)
    except ValueError:
        return None


def decode_throttled(value):
    """정수 비트마스크 → 대시보드용 짧은 상태.
    value 가 None 이면 측정 불가 상태를 그대로 null 로 돌려줍니다."""
    if value is None:
        return {
            "throttled_raw": None,
            "throttled_hex": None,
            "throttled_now": None,
            "throttled_past": None,
            "flags": [],
        }
    flags = [
        {"key": key, "bit": hex(bit), "label": label, "past": past}
        for bit, key, label, past in FLAG_DEFS
        if value & bit
    ]
    return {
        "throttled_raw": int(value),
        "throttled_hex": f"0x{int(value):x}",
        "throttled_now": bool(value & 0xF),
        "throttled_past": bool(value & 0xF0000),
        "flags": flags,
    }


def parse_temp_millidegrees(text):
    """열 센서 값(밀리도, 예: `48250`) → 섭씨(48.25). 읽을 수 없으면 None."""
    if text is None:
        return None
    try:
        raw = int(str(text).strip())
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    return round(raw / 1000.0, 2)


def read_cpu_temp(path=None):
    """CPU 온도(°C). 센서 파일이 없거나 읽을 수 없으면 None."""
    p = Path(path) if path is not None else THERMAL_PATH
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return None
    return parse_temp_millidegrees(text)


def read_throttled_hex(runner=None):
    """`vcgencmd get_throttled` 실행 → 비트마스크 정수(또는 None). vcgencmd 가 없으면 None."""
    run = runner or subprocess.run
    try:
        result = run(
            [VCGENCMD, "get_throttled"],
            capture_output=True,
            text=True,
            timeout=VCGENCMD_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(result, "returncode", 0) not in (0, None):
        return None
    return parse_throttled(getattr(result, "stdout", ""))


def parse_pmic_adc(text):
    """`vcgencmd pmic_read_adc` 출력(라즈베리파이 5 PMIC)을 파싱합니다.

    돌려주는 값:
      - ext5v_v: EXT5V_V 입력 전압(V, 소수 셋째 자리까지)
      - power_w: 보드 전력 추정치(W, 소수 둘째 자리까지) — 이름이 같은 `*_V` 와 `*_A` 가
        둘 다 있는 레일마다 V × A 를 더한 값. PMIC 로 읽히지 않는 USB 외장기기는 빠집니다.
    읽을 수 없거나 해당 항목이 없으면 각각 None.
    """
    result = {"ext5v_v": None, "power_w": None}
    if text is None:
        return result
    volts = {}
    currents = {}
    for line in str(text).splitlines():
        m = _PMIC_LINE_RE.match(line.strip())
        if not m:
            continue
        name, raw_value, unit = m.group(1), m.group(2), m.group(3)
        try:
            value = float(raw_value)
        except ValueError:
            continue
        # 줄 끝 단위와 이름 접미사(_V/_A)가 맞는 항목만 씁니다
        if unit == "V" and name.endswith("_V"):
            volts[name[:-2]] = value
            if name == "EXT5V_V":
                result["ext5v_v"] = round(value, 3)
        elif unit == "A" and name.endswith("_A"):
            currents[name[:-2]] = value
    paired = [base for base in volts if base in currents]
    if paired:
        result["power_w"] = round(sum(volts[base] * currents[base] for base in paired), 2)
    return result


def read_pmic_power(runner=None):
    """`vcgencmd pmic_read_adc` 실행 → {'ext5v_v': ..., 'power_w': ...}.
    라즈베리파이 5 가 아니거나 vcgencmd 가 없거나 실패하면 None."""
    run = runner or subprocess.run
    try:
        result = run(
            [VCGENCMD, "pmic_read_adc"],
            capture_output=True,
            text=True,
            timeout=PMIC_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(result, "returncode", 0) not in (0, None):
        return None
    parsed = parse_pmic_adc(getattr(result, "stdout", ""))
    if parsed["ext5v_v"] is None and parsed["power_w"] is None:
        return None
    return parsed


def _read_text_optional(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return None


def parse_proc_stat(text):
    """`/proc/stat` 의 첫 `cpu` 줄 → {"total", "idle", "iowait"} 누적 tick.
    guest·guest_nice 는 user·nice 에 이미 포함되므로 합계에서 뺍니다. 읽을 수 없으면 None."""
    if not text:
        return None
    for line in str(text).splitlines():
        parts = line.split()
        if not parts or parts[0] != "cpu":
            continue
        try:
            values = [int(v) for v in parts[1:]]
        except ValueError:
            return None
        if len(values) < 4:
            return None
        used = values[:8]          # user nice system idle iowait irq softirq steal
        total = sum(used)
        if total <= 0:
            return None
        idle = values[3]
        iowait = values[4] if len(values) > 4 else 0
        return {"total": total, "idle": idle, "iowait": iowait}
    return None


def compute_cpu_usage(prev, curr):
    """`/proc/stat` 두 누적 스냅샷의 차이 → CPU 사용률(%)과 I/O 대기율(%).
    idle+iowait 를 유휴로 보고, 첫 샘플·카운터 리셋이면 각각 None."""
    result = {"cpu_pct": None, "iowait_pct": None}
    if not prev or not curr:
        return result
    dt_total = curr.get("total", 0) - prev.get("total", 0)
    if dt_total <= 0:
        return result
    idle_all = (curr.get("idle", 0) + curr.get("iowait", 0)) - (prev.get("idle", 0) + prev.get("iowait", 0))
    if idle_all < 0:
        return result
    busy = dt_total - idle_all
    result["cpu_pct"] = round(max(0.0, min(100.0, 100.0 * busy / dt_total)), 1)
    dt_iowait = curr.get("iowait", 0) - prev.get("iowait", 0)
    if dt_iowait >= 0:
        result["iowait_pct"] = round(max(0.0, min(100.0, 100.0 * dt_iowait / dt_total)), 1)
    return result


def parse_meminfo_pct(text):
    """`/proc/meminfo` → 메모리 사용률(%). MemTotal·MemAvailable 을 읽지 못하면 None."""
    if not text:
        return None
    info = {}
    for line in str(text).splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        try:
            info[key.strip()] = int(raw.strip().split()[0])
        except (ValueError, IndexError):
            continue
    total = info.get("MemTotal")
    available = info.get("MemAvailable")
    if not total or total <= 0 or available is None:
        return None
    used = max(0, min(total, total - available))
    return round(100.0 * used / total, 1)


def is_physical_net_iface(name):
    """루프백(lo)과 가상 브리지·도커 인터페이스를 뺀 주요 물리 인터페이스(eth*·en*·wl*·usb*)."""
    name = str(name or "")
    return name.startswith(("eth", "en", "wl", "usb"))


def parse_net_dev(text):
    """`/proc/net/dev` → 물리 인터페이스 합산 {"rx_bytes", "tx_bytes"}.
    lo 는 빼고 eth*·en*·wl*·usb* 를 모두 더합니다. 읽을 인터페이스가 없으면 None."""
    if not text:
        return None
    total_rx = 0
    total_tx = 0
    found = 0
    for line in str(text).splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        if not is_physical_net_iface(name):
            continue
        cols = rest.split()
        if len(cols) < 16:
            continue
        try:
            rx_bytes = int(cols[0])
            tx_bytes = int(cols[8])
        except ValueError:
            continue
        total_rx += rx_bytes
        total_tx += tx_bytes
        found += 1
    if not found:
        return None
    return {"rx_bytes": total_rx, "tx_bytes": total_tx}


def is_counted_block_device(name):
    """디스크 I/O 합산에 넣을 실제 블록 장치인지. loop·ram·zram·dm·파티션은 제외."""
    name = str(name or "")
    if not name or name.startswith(DISK_SKIP_PREFIXES):
        return False
    if PARTITION_RE.match(name):
        return False
    return True


def parse_diskstats(text):
    """`/proc/diskstats` → 부모 디스크만 합산 {"read_sectors", "write_sectors"}.
    파티션(mmclk0p1·sda1·nvme0n1p1 등)과 가상 장치는 중복·오집계를 막기 위해 뺍니다."""
    if not text:
        return None
    read_sectors = 0
    write_sectors = 0
    found = 0
    for line in str(text).splitlines():
        cols = line.split()
        if len(cols) < 10:
            continue
        name = cols[2]
        if not is_counted_block_device(name):
            continue
        try:
            sectors_read = int(cols[5])
            sectors_written = int(cols[9])
        except ValueError:
            continue
        read_sectors += sectors_read
        write_sectors += sectors_written
        found += 1
    if not found:
        return None
    return {"read_sectors": read_sectors, "write_sectors": write_sectors}


def read_load1():
    """1분 평균 Load (os.getloadavg()[0]). 지원하지 않는 OS 면 None."""
    try:
        return round(float(os.getloadavg()[0]), 2)
    except (AttributeError, OSError):
        return None


def _delta_rate(prev_value, cur_value, dt, scale, digits):
    if prev_value is None or cur_value is None or dt is None or dt <= 0:
        return None
    delta = cur_value - prev_value
    if delta < 0:                 # 카운터 리셋·인터페이스 제거 → 이번 구간은 측정 불가
        return None
    return round(delta * scale / dt, digits)


def compute_system_metrics(prev, curr):
    """이전·현재 원시 스냅샷 두 개로 새 지표 dict 를 만듭니다 (순수 함수)."""
    result = {field: None for field in NEW_METRIC_FIELDS}
    if not curr:
        return result
    result["mem_pct"] = curr.get("mem_pct")
    result["load1"] = curr.get("load1")
    if not prev:
        return result
    dt = None
    if curr.get("ts") is not None and prev.get("ts") is not None:
        dt = float(curr["ts"]) - float(prev["ts"])
    if dt is None or dt <= 0:
        return result
    result.update(compute_cpu_usage(prev.get("cpu"), curr.get("cpu")))
    pnet, cnet = prev.get("net"), curr.get("net")
    if pnet and cnet:
        result["net_rx_kbps"] = _delta_rate(pnet.get("rx_bytes"), cnet.get("rx_bytes"), dt, 1.0 / 1024.0, 1)
        result["net_tx_kbps"] = _delta_rate(pnet.get("tx_bytes"), cnet.get("tx_bytes"), dt, 1.0 / 1024.0, 1)
    pdisk, cdisk = prev.get("disk"), curr.get("disk")
    if pdisk and cdisk:
        scale = 512.0 / (1024.0 * 1024.0)     # sectors(512B) → MB
        result["disk_read_mbs"] = _delta_rate(pdisk.get("read_sectors"), cdisk.get("read_sectors"), dt, scale, 3)
        result["disk_write_mbs"] = _delta_rate(pdisk.get("write_sectors"), cdisk.get("write_sectors"), dt, scale, 3)
    return result


class SystemStatsCollector:
    """`/proc` 표준 파일에서 CPU 사용률·메모리·네트워크·디스크 I/O·Load 를 읽습니다.

    사용률·대역폭은 직전 샘플과의 누적 카운터 차이로 계산하므로 첫 샘플에서는 None 이고,
    60초 뒤 다음 샘플부터 값이 채워집니다. 파일이 없거나 카운터가 리셋되면 None 으로 안전합니다.
    """

    def __init__(self, proc_dir=None):
        self.proc_dir = Path(proc_dir) if proc_dir is not None else PROC_DIR
        self._lock = threading.Lock()
        self._prev = None

    def _read_raw(self, ts):
        d = self.proc_dir
        return {
            "ts": ts,
            "cpu": parse_proc_stat(_read_text_optional(d / "stat")),
            "mem_pct": parse_meminfo_pct(_read_text_optional(d / "meminfo")),
            "net": parse_net_dev(_read_text_optional(d / "net" / "dev")),
            "disk": parse_diskstats(_read_text_optional(d / "diskstats")),
            "load1": read_load1(),
        }

    def sample(self, ts=None):
        if ts is None:
            ts = datetime.now().astimezone().timestamp()
        raw = self._read_raw(ts)
        with self._lock:
            prev = self._prev
            result = compute_system_metrics(prev, raw)
            self._prev = raw
        return result

    def reset(self):
        """테스트용: 직전 카운터를 지웁니다 (다음 샘플은 첫 샘플처럼 None)."""
        with self._lock:
            self._prev = None


DEFAULT_SYSTEM_COLLECTOR = SystemStatsCollector()


def _now_iso(now=None):
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment


def take_sample(now=None, temp=None, throttled_raw=None, temp_path=None, runner=None,
                ext5v_v=None, power_w=None, system_collector=None):
    """지금 값 하나를 읽어 샘플 dict 로 만듭니다.
    temp / throttled_raw / ext5v_v / power_w 를 넘기면 실제 센서 대신 그 값을 씁니다(테스트용).
    system_collector 를 넘기면 /proc 대신 그 수집기에서 CPU·메모리·네트워크·디스크 값을 읽습니다."""
    moment = _now_iso(now)
    if temp is None:
        temp = read_cpu_temp(temp_path)
    if throttled_raw is None:
        throttled_raw = read_throttled_hex(runner)
    if ext5v_v is None and power_w is None:
        pmic = read_pmic_power(runner)
        if pmic:
            ext5v_v = pmic.get("ext5v_v")
            power_w = pmic.get("power_w")
    collector = system_collector if system_collector is not None else DEFAULT_SYSTEM_COLLECTOR
    try:
        sysm = collector.sample(moment.timestamp()) if collector is not None else {}
    except Exception:
        sysm = {}
    decoded = decode_throttled(throttled_raw)
    sample = {
        "t": moment.isoformat(timespec="seconds"),
        "ts": round(moment.timestamp(), 3),
        "temp_c": temp,
        "throttled_raw": decoded["throttled_raw"],
        "throttled_hex": decoded["throttled_hex"],
        "throttled_now": decoded["throttled_now"],
        "throttled_past": decoded["throttled_past"],
        "flags": decoded["flags"],
        "ext5v_v": ext5v_v,
        "power_w": power_w,
        "available": (temp is not None or decoded["throttled_raw"] is not None
                      or ext5v_v is not None or power_w is not None),
    }
    for field in NEW_METRIC_FIELDS:
        sample[field] = (sysm or {}).get(field)
    return sample


# ---------------------------------------------------------------- 이력 저장소

class PiMetricsStore:
    """스레드 안전한 링 버퍼. 오래된 샘플부터 지워 max_points 개까지만 유지합니다."""

    def __init__(self, path=None, max_points=MAX_POINTS, interval_seconds=INTERVAL_SECONDS):
        self.path = Path(path) if path is not None else DEFAULT_METRICS_FILE
        self.max_points = max(1, int(max_points))
        self.interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._points = []

    def load(self):
        """디스크에 저장해 둔 이력을 읽어 옵니다. 손상·없음은 빈 이력."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        raw_points = data.get("points") if isinstance(data, dict) else data
        if not isinstance(raw_points, list):
            return 0
        points = []
        for item in raw_points:
            if not isinstance(item, dict):
                continue
            if "t" not in item and "ts" not in item:
                continue
            if "available" not in item:
                item = {**item, "available": item.get("temp_c") is not None or item.get("throttled_raw") is not None}
            # PMIC·CPU·네트워크·디스크 필드가 없던 옛 이력 파일도 그대로 읽습니다 (없으면 None)
            if "ext5v_v" not in item or "power_w" not in item:
                item = {**item, "ext5v_v": item.get("ext5v_v"), "power_w": item.get("power_w")}
            missing_new = [field for field in NEW_METRIC_FIELDS if field not in item]
            if missing_new:
                item = {**item, **{field: None for field in missing_new}}
            points.append(item)
        with self._lock:
            self._points = points[-self.max_points:]
            return len(self._points)

    def add(self, sample):
        with self._lock:
            self._points.append(sample)
            if len(self._points) > self.max_points:
                del self._points[: len(self._points) - self.max_points]
        return sample

    def points(self):
        with self._lock:
            return list(self._points)

    def latest(self):
        with self._lock:
            return self._points[-1] if self._points else None

    def clear(self):
        with self._lock:
            self._points = []

    def save(self):
        """임시 파일에 쓰고 os.replace 로 바꿔 끼웁니다 (읽는 쪽이 반쯤 쓴 파일을 보지 않게)."""
        with self._lock:
            payload = {
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "interval_seconds": self.interval_seconds,
                "max_points": self.max_points,
                "points": list(self._points),
            }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                    fh.write("\n")
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            return True
        except OSError:
            return False

    def record(self, now=None, sample=None):
        """샘플을 하나 재고 저장합니다. 디스크 저장이 실패해도 메모리 이력에는 남습니다."""
        item = sample if sample is not None else take_sample(now)
        self.add(item)
        self.save()
        return item


DEFAULT_STORE = PiMetricsStore()


# ---------------------------------------------------------------- 응답용 스냅샷

def snapshot(store=None, live_if_empty=True):
    """Health Check 카드 상단 배지용 현재 값. 이력이 없으면 한 번 즉석에서 잽니다."""
    store = store or DEFAULT_STORE
    latest = store.latest()
    if latest is None and live_if_empty:
        latest = take_sample()
    if latest is None:
        latest = decode_throttled(None)
        latest.update({"temp_c": None, "ext5v_v": None, "power_w": None,
                       "t": None, "ts": None, "available": False})
    cur = {
        "temp_c": latest.get("temp_c"),
        "throttled_raw": latest.get("throttled_raw"),
        "throttled_hex": latest.get("throttled_hex"),
        "throttled_now": latest.get("throttled_now"),
        "throttled_past": latest.get("throttled_past"),
        "flags": latest.get("flags") or [],
        "ext5v_v": latest.get("ext5v_v"),
        "power_w": latest.get("power_w"),
        "sampled_at": latest.get("t"),
        "available": bool(latest.get("available")),
    }
    for field in NEW_METRIC_FIELDS:
        cur[field] = latest.get(field)
    return cur


def payload(store=None):
    """GET /api/health/pi-metrics 응답."""
    store = store or DEFAULT_STORE
    points = store.points()
    return {
        "ok": True,
        "current": snapshot(store),
        "points": points,
        "sample_count": len(points),
        "max_points": store.max_points,
        "interval_seconds": store.interval_seconds,
    }


# ---------------------------------------------------------------- 백그라운드 샘플러

def _running_under_test_runner():
    """단위 테스트(unittest/pytest) 안에서는 백그라운드 샘플러를 띄우지 않습니다."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None)
    if str(getattr(spec, "name", "") or "").split(".")[0] in ("unittest", "pytest"):
        return True
    main_file = os.path.basename(getattr(main_mod, "__file__", "") or "")
    if main_file.startswith("test_") or main_file.endswith("_test.py") or main_file in ("pytest", "py.test"):
        return True
    return False


def sampler_enabled(app=None):
    if str(os.environ.get(SAMPLER_ENV, "1")).strip() == "0":
        return False
    if app is not None and bool(getattr(app, "config", {}).get("TESTING")):
        return False
    if _running_under_test_runner():
        return False
    return True


def sampler_interval():
    raw = str(os.environ.get(INTERVAL_ENV, "") or "").strip()
    try:
        value = float(raw) if raw else INTERVAL_SECONDS
    except ValueError:
        value = INTERVAL_SECONDS
    return max(1.0, value)


def _sampler_loop(stop_event, interval, store):
    # 첫 샘플은 start_sampler 가 바로 남기고, 여기서는 간격마다 이어서 남깁니다.
    while not stop_event.wait(interval):
        try:
            store.record()
        except Exception:
            pass   # 샘플러 스레드는 어떤 오류에도 죽지 않습니다


def start_sampler(app=None, store=None, immediate=True):
    """60초마다 한 샘플씩 남기는 데몬 스레드를 앱당 하나만 띄웁니다 (중복 방지).
    시작하자마자 1개를 바로 남겨 그래프가 바로 그려지게 합니다."""
    global _sampler_thread, _sampler_stop_event
    if not sampler_enabled(app):
        return None
    with _sampler_lock:
        if _sampler_thread is not None and _sampler_thread.is_alive():
            return _sampler_thread
        target_store = store or DEFAULT_STORE
        if immediate:
            try:
                target_store.record()
            except Exception:
                pass
        stop_event = threading.Event()
        interval = sampler_interval()
        target_store.interval_seconds = interval
        thread = threading.Thread(
            target=_sampler_loop, args=(stop_event, interval, target_store),
            name="pi-metrics-sampler", daemon=True,
        )
        _sampler_stop_event = stop_event
        _sampler_thread = thread
        thread.start()
        return thread


def stop_sampler(timeout=2.0):
    """샘플러 스레드를 멈춥니다 (종료·테스트용)."""
    global _sampler_thread, _sampler_stop_event
    with _sampler_lock:
        thread, event = _sampler_thread, _sampler_stop_event
        _sampler_thread = None
        _sampler_stop_event = None
    if event is not None:
        event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    return thread is None or not thread.is_alive()


# ---------------------------------------------------------------- 라우트

@bp.route("/api/health/pi-metrics")
def api_pi_metrics():
    if not _auth["is_authenticated"]():
        return jsonify({"error": "Unauthorized"}), 403
    return jsonify(payload(DEFAULT_STORE))


def register_pi_metrics_routes(app, is_authenticated):
    """Blueprint 를 붙이고 저장된 이력을 읽어 둔 뒤 샘플러를 시작합니다."""
    _auth["is_authenticated"] = is_authenticated
    app.register_blueprint(bp)
    if not DEFAULT_STORE.points():
        DEFAULT_STORE.load()
    DEFAULT_STORE.interval_seconds = sampler_interval()
    start_sampler(app, DEFAULT_STORE)
