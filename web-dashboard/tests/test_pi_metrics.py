#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📊 Pi 모니터링 확장(CPU 사용률·I/O 대기·메모리·네트워크·디스크 I/O·Load) 회귀 테스트

- /proc/stat · /proc/meminfo · /proc/net/dev · /proc/diskstats 표준 파싱
- delta 계산(CPU % · iowait % · KB/s · MB/s), 첫 샘플 None, 카운터 리셋 None
- 파티션(mmclk0p1·sda1·nvme0n1p1)과 가상 장치(loop·ram·zram·dm) 중복 집계 제외
- 예전 저장 JSON(새 필드 없음) 하위 호환(null 채움)
- Dashboard·Settings 두 탭 배지/미니 그래프(Dashboard 3종 · Settings 4종 — 두 탭 모두 CPU 그래프에 쓰로틀 통합)·공용 Chart.js 헬퍼 배선

실행: cd web-dashboard && python3 -m unittest tests.test_pi_metrics -v
"""

import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
for _p in (WEB_DASHBOARD_DIR, WEB_DASHBOARD_DIR.parent / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pi_metrics  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")

STAT_A = """cpu  100 0 20 800 80 0 0 0 0 0
cpu0 50 0 10 400 40 0 0 0 0 0
intr 12345
"""
STAT_B = """cpu  150 0 40 850 120 0 0 0 0 0
cpu0 75 0 20 425 60 0 0 0 0 0
"""

MEMINFO = """MemTotal:        8000000 kB
MemFree:         1000000 kB
MemAvailable:    2000000 kB
Buffers:          100000 kB
Cached:          1800000 kB
"""

NET_A = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 999999 10 0 0 0 0 0 0 999999 10 0 0 0 0 0 0
  eth0: 102400 10 0 0 0 0 0 0 500 5 0 0 0 0 0 0
 wlan0: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
docker0: 777777 1 0 0 0 0 0 0 777777 1 0 0 0 0 0 0
"""

NET_B = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1999999 20 0 0 0 0 0 0 1999999 20 0 0 0 0 0 0
  eth0: 204800 20 0 0 0 0 0 0 10740 6 0 0 0 0 0 0
 wlan0: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
docker0: 888888 2 0 0 0 0 0 0 888888 2 0 0 0 0 0 0
"""

DISKSTATS = """ 179       0 mmcblk0 100 0 2048 0 50 0 1024 0 0 0 0 0 0 0 0 0 0
 179       1 mmcblk0p1 100 0 99999 0 50 0 99999 0 0 0 0 0 0 0 0 0 0
   8       0 sda 1 0 4096 0 1 0 2048 0 0 0 0 0 0 0 0 0 0
   8       1 sda1 1 0 88888 0 1 0 88888 0 0 0 0 0 0 0 0 0 0
 259       0 nvme0n1 1 0 0 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0
 259       1 nvme0n1p1 1 0 77777 0 1 0 77777 0 0 0 0 0 0 0 0 0 0
   7       0 loop0 1 0 55555 0 1 0 55555 0 0 0 0 0 0 0 0 0 0
 254       0 zram0 1 0 44444 0 1 0 44444 0 0 0 0 0 0 0 0 0 0
   1       0 ram0 1 0 33333 0 1 0 33333 0 0 0 0 0 0 0 0 0 0
 253       0 dm-0 1 0 22222 0 1 0 22222 0 0 0 0 0 0 0 0 0 0
"""


class ProcStatTest(unittest.TestCase):
    def test_parse_proc_stat_and_cpu_usage(self):
        prev = pi_metrics.parse_proc_stat(STAT_A)
        curr = pi_metrics.parse_proc_stat(STAT_B)
        self.assertEqual(prev, {"total": 1000, "idle": 800, "iowait": 80})
        self.assertEqual(curr, {"total": 1160, "idle": 850, "iowait": 120})
        usage = pi_metrics.compute_cpu_usage(prev, curr)
        # total +160, (idle+iowait) +90 → busy 70/160 = 43.75% → 43.8, iowait 40/160 = 25.0%
        self.assertEqual(usage["cpu_pct"], 43.8)
        self.assertEqual(usage["iowait_pct"], 25.0)

    def test_first_sample_reset_and_garbage_are_none(self):
        self.assertEqual(pi_metrics.compute_cpu_usage(None, pi_metrics.parse_proc_stat(STAT_A)),
                         {"cpu_pct": None, "iowait_pct": None})
        reset = {"total": 100, "idle": 90, "iowait": 1}
        self.assertEqual(pi_metrics.compute_cpu_usage(pi_metrics.parse_proc_stat(STAT_B), reset),
                         {"cpu_pct": None, "iowait_pct": None})
        for bad in (None, "", "no cpu line", "cpu abc def", "cpu 1 2 3"):
            self.assertIsNone(pi_metrics.parse_proc_stat(bad), repr(bad))


class MemInfoTest(unittest.TestCase):
    def test_mem_usage_pct(self):
        self.assertEqual(pi_metrics.parse_meminfo_pct(MEMINFO), 75.0)

    def test_missing_or_bad_is_none(self):
        for bad in (None, "", "MemTotal: 100 kB", "MemTotal: abc\nMemAvailable: 1 kB",
                    "MemTotal: 0 kB\nMemAvailable: 0 kB"):
            self.assertIsNone(pi_metrics.parse_meminfo_pct(bad), repr(bad))


class NetDevTest(unittest.TestCase):
    def test_physical_interfaces_summed_lo_and_docker_excluded(self):
        parsed = pi_metrics.parse_net_dev(NET_A)
        self.assertEqual(parsed, {"rx_bytes": 102400, "tx_bytes": 500})
        self.assertEqual(pi_metrics.parse_net_dev(NET_B), {"rx_bytes": 204800, "tx_bytes": 10740})

    def test_rate_kbps_and_reset(self):
        prev = {"ts": 1000.0, "cpu": None, "mem_pct": 10.0, "load1": 0.1,
                "net": pi_metrics.parse_net_dev(NET_A), "disk": None}
        curr = {"ts": 1002.0, "cpu": None, "mem_pct": 20.0, "load1": 0.2,
                "net": pi_metrics.parse_net_dev(NET_B), "disk": None}
        metrics = pi_metrics.compute_system_metrics(prev, curr)
        # RX +102400 bytes / 2s = 51200 B/s = 50.0 KB/s, TX +10240 / 2s = 5.0 KB/s
        self.assertEqual(metrics["net_rx_kbps"], 50.0)
        self.assertEqual(metrics["net_tx_kbps"], 5.0)
        self.assertEqual(metrics["mem_pct"], 20.0)
        self.assertEqual(metrics["load1"], 0.2)
        reset_curr = dict(curr, net={"rx_bytes": 100, "tx_bytes": 100})
        reset = pi_metrics.compute_system_metrics(prev, reset_curr)
        self.assertIsNone(reset["net_rx_kbps"])
        self.assertIsNone(reset["net_tx_kbps"])

    def test_no_physical_interface_is_none(self):
        only_lo = "lo: 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0 0\n"
        self.assertIsNone(pi_metrics.parse_net_dev(only_lo))


class DiskStatsTest(unittest.TestCase):
    def test_partitions_and_virtual_devices_excluded(self):
        parsed = pi_metrics.parse_diskstats(DISKSTATS)
        # 부모 mmcblk0(2048/1024) + sda(4096/2048) + nvme0n1(0/0) 만 합산
        self.assertEqual(parsed, {"read_sectors": 6144, "write_sectors": 3072})
        for name in ("mmcblk0p1", "sda1", "nvme0n1p1", "loop0", "ram0", "zram0", "dm-0", "mmcblk0boot0", "vda1", "xvda1"):
            self.assertFalse(pi_metrics.is_counted_block_device(name), name)
        for name in ("mmcblk0", "sda", "nvme0n1", "vda", "xvda"):
            self.assertTrue(pi_metrics.is_counted_block_device(name), name)

    def test_disk_mbs_and_reset(self):
        prev = {"ts": 0.0, "net": None, "disk": pi_metrics.parse_diskstats(DISKSTATS)}
        curr = {"ts": 2.0, "net": None,
                "disk": {"read_sectors": 6144 + 6144, "write_sectors": 3072 + 3072}}
        metrics = pi_metrics.compute_system_metrics(prev, curr)
        # 6144 sectors × 512B = 3MB / 2s = 1.5 MB/s, write 1.5MB / 2s = 0.75 MB/s
        self.assertEqual(metrics["disk_read_mbs"], 1.5)
        self.assertEqual(metrics["disk_write_mbs"], 0.75)
        reset = pi_metrics.compute_system_metrics(prev, dict(curr, disk={"read_sectors": 1, "write_sectors": 1}))
        self.assertIsNone(reset["disk_read_mbs"])
        self.assertIsNone(reset["disk_write_mbs"])


class SystemStatsCollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = Path(self.tmp.name)
        (self.proc / "net").mkdir()
        (self.proc / "stat").write_text(STAT_A, encoding="utf-8")
        (self.proc / "meminfo").write_text(MEMINFO, encoding="utf-8")
        (self.proc / "net" / "dev").write_text(NET_A, encoding="utf-8")
        (self.proc / "diskstats").write_text(DISKSTATS, encoding="utf-8")
        self.collector = pi_metrics.SystemStatsCollector(self.proc)

    def test_first_sample_then_second_sample_delta(self):
        with mock.patch.object(pi_metrics, "read_load1", return_value=0.42):
            first = self.collector.sample(1000.0)
            self.assertIsNone(first["cpu_pct"])
            self.assertIsNone(first["iowait_pct"])
            self.assertIsNone(first["net_rx_kbps"])
            self.assertIsNone(first["disk_read_mbs"])
            self.assertEqual(first["mem_pct"], 75.0)
            self.assertEqual(first["load1"], 0.42)

            (self.proc / "stat").write_text(STAT_B, encoding="utf-8")
            (self.proc / "meminfo").write_text(MEMINFO.replace("2000000", "4000000"), encoding="utf-8")
            (self.proc / "net" / "dev").write_text(NET_B, encoding="utf-8")
            second = self.collector.sample(1060.0)
        self.assertEqual(second["cpu_pct"], 43.8)
        self.assertEqual(second["iowait_pct"], 25.0)
        self.assertEqual(second["mem_pct"], 50.0)
        self.assertEqual(second["net_rx_kbps"], round(102400 / 60 / 1024, 1))
        self.assertEqual(second["net_tx_kbps"], round(10240 / 60 / 1024, 1))
        # 디스크 파일은 그대로 → 변화 0
        self.assertEqual(second["disk_read_mbs"], 0.0)
        self.assertEqual(second["disk_write_mbs"], 0.0)

    def test_missing_proc_files_are_graceful(self):
        missing = Path(self.tmp.name) / "nope"
        collector = pi_metrics.SystemStatsCollector(missing)
        with mock.patch.object(pi_metrics, "read_load1", return_value=None):
            sample = collector.sample(1.0)
        self.assertEqual(sample, {field: None for field in pi_metrics.NEW_METRIC_FIELDS})

    def test_take_sample_includes_new_metrics(self):
        with mock.patch.object(pi_metrics, "read_load1", return_value=1.25):
            first = pi_metrics.take_sample(
                now=datetime(2026, 12, 21, 9, 0, tzinfo=timezone(timedelta(hours=9))),
                temp=48.0, throttled_raw=0, ext5v_v=5.08, power_w=3.2,
                system_collector=self.collector,
            )
            second = pi_metrics.take_sample(
                now=datetime(2026, 12, 21, 9, 1, tzinfo=timezone(timedelta(hours=9))),
                temp=49.0, throttled_raw=0, ext5v_v=5.08, power_w=3.3,
                system_collector=self.collector,
            )
        for field in pi_metrics.NEW_METRIC_FIELDS:
            self.assertIn(field, first)
            self.assertIn(field, second)
        self.assertEqual(second["mem_pct"], 75.0)
        self.assertEqual(second["load1"], 1.25)
        self.assertEqual(second["disk_read_mbs"], 0.0)


class BackwardCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "pi_metrics.json"
        self.base = datetime(2026, 12, 20, 9, 0, tzinfo=timezone(timedelta(hours=9)))

    def test_old_history_without_new_fields_loads_with_nulls(self):
        old_points = [{
            "t": "2026-12-19T09:00:00+09:00", "ts": 1766106600.0, "temp_c": 47.5,
            "throttled_raw": 0, "throttled_hex": "0x0", "throttled_now": False,
            "throttled_past": False, "flags": [], "ext5v_v": 5.08, "power_w": 2.9, "available": True,
        }]
        self.path.write_text(json.dumps({"points": old_points}), encoding="utf-8")
        store = pi_metrics.PiMetricsStore(path=self.path, max_points=5, interval_seconds=60)
        self.assertEqual(store.load(), 1)
        point = store.points()[0]
        for field in pi_metrics.NEW_METRIC_FIELDS:
            self.assertIn(field, point)
            self.assertIsNone(point[field], field)
        cur = pi_metrics.snapshot(store)
        for field in pi_metrics.NEW_METRIC_FIELDS:
            self.assertIn(field, cur)
            self.assertIsNone(cur[field], field)
        data = pi_metrics.payload(store)
        self.assertEqual(data["sample_count"], 1)
        self.assertIsNone(data["current"]["cpu_pct"])
        self.assertIsNone(data["points"][0]["net_rx_kbps"])

    def test_snapshot_includes_new_fields(self):
        store = pi_metrics.PiMetricsStore(path=self.path, max_points=5, interval_seconds=60)
        sample = {
            "t": self.base.isoformat(timespec="seconds"), "ts": self.base.timestamp(),
            "temp_c": 47.0, "throttled_raw": 0, "throttled_hex": "0x0",
            "throttled_now": False, "throttled_past": False, "flags": [],
            "ext5v_v": 5.0, "power_w": 3.0, "available": True,
            "cpu_pct": 12.3, "iowait_pct": 4.5, "mem_pct": 62.0,
            "net_rx_kbps": 12.5, "net_tx_kbps": 3.4,
            "disk_read_mbs": 0.125, "disk_write_mbs": 0.05, "load1": 0.77,
        }
        store.record(sample=sample)
        cur = pi_metrics.snapshot(store)
        for field, expected in sample.items():
            if field in pi_metrics.NEW_METRIC_FIELDS:
                self.assertEqual(cur[field], expected, field)
        self.assertEqual(pi_metrics.payload(store)["points"][0]["disk_read_mbs"], 0.125)


class TemplateLayoutTest(unittest.TestCase):
    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_dashboard_card_has_three_mini_charts_and_all_badges(self):
        start = TEMPLATE.index('id="tab-dashboard"')
        end = TEMPLATE.index('id="tab-contents"')
        dash = TEMPLATE[start:end]
        card = dash[dash.index('id="homePiMetricsCard"'):dash.index('id="randomList"')]
        # 별도 쓰로틀·전력 그래프 카드를 빼고 CPU 온도·사용률 그래프에 쓰로틀을 통합해 3종만 그립니다
        for canvas_id in ("homePiTempCpuChart", "homePiNetChart", "homePiDiskChart"):
            self.assertIn(f'<canvas id="{canvas_id}"></canvas>', card, canvas_id)
        self.assertNotIn("homePiThrottlePowerChart", TEMPLATE)
        for label in ("CPU 온도 (°C) · 사용률 (%) · 쓰로틀", "네트워크 대역폭 (RX / TX KB/s)",
                      "디스크 I/O (Read / Write MB/s)"):
            self.assertIn(label, card, label)
        self.assertNotIn("쓰로틀 · 전력 (W · V)", card)
        # 통합된 CPU 그래프는 한 줄 전체(넓은 1열)를 씁니다
        self.assertIn('<div class="pi-chart-block pi-chart-wide">', card)
        for badge_id in ("homePiCpuBadge", "homePiIowaitBadge", "homePiMemBadge", "homePiNetBadge", "homePiDiskBadge", "homePiThrottleBadge"):
            self.assertIn(f'id="{badge_id}"', card, badge_id)

    def test_settings_card_has_new_badges_and_charts(self):
        settings = TEMPLATE[TEMPLATE.index('id="tab-settings"'):]
        for canvas_id in ("piTempChart", "piNetChart", "piDiskChart", "piPowerChart"):
            self.assertIn(f'<canvas id="{canvas_id}"></canvas>', settings, canvas_id)
        # 설정 탭도 별도 쓰로틀 그래프를 없애고 CPU 온도 그래프에 통합합니다
        self.assertNotIn('<canvas id="piThrottleChart"></canvas>', settings)
        self.assertIn('CPU 온도 (°C) · 사용률 (%) · 쓰로틀', settings)
        for badge_id in ("piCpuBadge", "piIowaitBadge", "piMemBadge", "piNetBadge", "piDiskBadge", "piThrottleBadge"):
            self.assertIn(f'id="{badge_id}"', settings, badge_id)

    def test_two_column_grid_with_mobile_single_column(self):
        self.assertIn(".pi-charts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", TEMPLATE)
        self.assertIn("@media (max-width: 640px) { .pi-charts { grid-template-columns: 1fr; } }", TEMPLATE)
        # 메인 대시보드 3종: CPU(쓰로틀 통합)는 wide로 두 칸을 차지하고 네트워크·디스크는 나란히 2열
        self.assertIn(".pi-chart-wide { grid-column: 1 / -1; }", TEMPLATE)
        self.assertIn(".home-side .pi-chart-block.pi-chart-wide canvas { max-height: 185px; }", TEMPLATE)

    def test_badges_render_new_metrics(self):
        badges = self._fn("renderPiMetricsBadges")
        for needle in ("CPU ${cpu.toFixed(0)}%", "I/O 대기 ${iowait.toFixed(0)}%",
                       "메모리 ${mem.toFixed(0)}%", "네트 ↓${rx.toFixed(1)} ↑${tx.toFixed(1)} KB/s",
                       "디스크 R${diskRead.toFixed(2)} W${diskWrite.toFixed(2)} MB/s",
                       "Load ${load.toFixed(2)}"):
            self.assertIn(needle, badges, needle)

    def test_shared_chart_helper_and_both_tabs_draw(self):
        if_visible = self._fn("drawPiMetricsChartsIfVisible")
        self.assertIn("PI_METRICS_VIEW_KEYS.forEach", if_visible)
        self.assertIn("if (piMetricsViewActive(viewKey)) drawPiMetricsCharts(viewKey);", if_visible)
        helper = self._fn("piCreateOrUpdateChart")
        self.assertEqual(helper.count("new Chart("), 1)
        self.assertIn("chart.update('none');", helper)
        self.assertIn("state[key] = chart;", helper)
        for fn_name in ("piTempChartConfig", "piNetChartConfig", "piDiskChartConfig"):
            self.assertNotIn("new Chart(", self._fn(fn_name), fn_name)
        temp_configs = self._fn("piTempChartConfig")
        self.assertIn("label: '쓰로틀'", temp_configs)
        self.assertIn("yAxisID: 'yThr'", temp_configs)
        self.assertIn("fill: 'origin'", temp_configs)
        self.assertIn("pointRadius: (ctx) => (ctx.raw === 1 ? 4 : 0)", temp_configs)
        self.assertIn("scales.yThr = { display: false, min: 0, max: 1 };", temp_configs)
        self.assertIn("piThrottleText(piChartPoints[ctx.dataIndex])", temp_configs)
        draw = self._fn("drawPiMetricsCharts")
        self.assertNotIn("const tempThr = viewKey === 'home' ? thr : null;", draw)
        self.assertIn("piTempChartConfig(labels, temps, cpus, thr, threshold, yMin, yMax, compact)", draw)
        self.assertNotIn("piThrottleChartConfig", TEMPLATE)
        self.assertNotIn("piThrottlePowerChartConfig", TEMPLATE)
        self.assertIn("yAxisID: 'yPower'", TEMPLATE)
        self.assertIn("yAxisID: 'yVolt'", TEMPLATE)

    def test_new_metrics_are_plotted_in_chart_configs(self):
        temp_cfg = self._fn("piTempChartConfig")
        self.assertIn("CPU 사용률", temp_cfg)
        self.assertIn("yAxisID: 'yCpu'", temp_cfg)
        self.assertIn("label: 'CPU 사용률', data: cpus", temp_cfg)
        self.assertIn("netRx", self._fn("piNetChartConfig"))
        self.assertIn("netTx", self._fn("piNetChartConfig"))
        disk_cfg = self._fn("piDiskChartConfig")
        self.assertIn("diskRead", disk_cfg)
        self.assertIn("diskWrite", disk_cfg)
        draw = self._fn("drawPiMetricsCharts")
        for field in ("cpu_pct", "net_rx_kbps", "net_tx_kbps", "disk_read_mbs", "disk_write_mbs"):
            self.assertIn(field, draw, field)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m)
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
