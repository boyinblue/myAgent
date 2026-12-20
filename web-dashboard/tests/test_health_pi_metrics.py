#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🌡️ Health Check Pi 온도·쓰로틀 그래프 + 제미나이 API · 사진 날짜 짧은 상태 표기 테스트

- vcgencmd get_throttled 파싱(0x0 · 0x50000 · 0x5 · 0x50005 · 잘못된 값/없음)
- 열 센서 sysfs 파싱(48250 → 48.25°C, 파일 없음 → None)
- 샘플러 저장소: 쌓임 · 최대 개수 제한 · 디스크 저장/불러오기 · 도구가 없어도 예외 없음
- 짧은 배지 도우미: Gemini API(한도 도달 · 정상 · 키 없음 · 키 오류 · 오류), 사진 날짜(주의 · 정상)
- GET /api/health/pi-metrics 인증·응답, /api/health 의 pi_metrics 스냅샷 배선
- 템플릿: 그래프 캔버스 · animation:false · 숨김 탭 지연 · 짧은 배지 · 기존 사진 날짜 링크 유지
- 메인 스크립트 esprima 구문 검사

실행: python3 -m unittest discover -s web-dashboard/tests -p "test_health*" -v
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = WEB_DASHBOARD_DIR.parent / "tools"
CHATBOT_DIR = WEB_DASHBOARD_DIR.parent / "chatbot"
for _p in (WEB_DASHBOARD_DIR, TOOLS_DIR, CHATBOT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as dashboard_app  # noqa: E402
import pi_metrics  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


class ThrottledParseTest(unittest.TestCase):
    def test_parse_hex_values(self):
        self.assertEqual(pi_metrics.parse_throttled("throttled=0x0\n"), 0)
        self.assertEqual(pi_metrics.parse_throttled("throttled=0x50000\n"), 0x50000)
        self.assertEqual(pi_metrics.parse_throttled("throttled=0x5"), 0x5)
        self.assertEqual(pi_metrics.parse_throttled("throttled=0x50005"), 0x50005)

    def test_parse_invalid_or_missing(self):
        for bad in (None, "", "   ", "throttled=xyz", "throttled=", "hello"):
            self.assertIsNone(pi_metrics.parse_throttled(bad), f"{bad!r} 는 None 이어야 합니다")

    def test_decode_zero_is_normal(self):
        d = pi_metrics.decode_throttled(0)
        self.assertEqual(d["throttled_hex"], "0x0")
        self.assertFalse(d["throttled_now"])
        self.assertFalse(d["throttled_past"])
        self.assertEqual(d["flags"], [])

    def test_decode_now_flags(self):
        d = pi_metrics.decode_throttled(0x5)
        self.assertEqual(d["throttled_hex"], "0x5")
        self.assertTrue(d["throttled_now"])
        self.assertFalse(d["throttled_past"])
        labels = [f["label"] for f in d["flags"]]
        self.assertIn("저전압", labels)
        self.assertIn("현재 쓰로틀", labels)

    def test_decode_past_only(self):
        d = pi_metrics.decode_throttled(0x50000)
        self.assertEqual(d["throttled_hex"], "0x50000")
        self.assertFalse(d["throttled_now"])
        self.assertTrue(d["throttled_past"])
        labels = [f["label"] for f in d["flags"]]
        self.assertIn("저전압 이력", labels)
        self.assertIn("쓰로틀 이력", labels)
        self.assertNotIn("현재 쓰로틀", labels)

    def test_decode_0x50005_has_now_and_past(self):
        d = pi_metrics.decode_throttled(0x50005)
        self.assertTrue(d["throttled_now"])
        self.assertTrue(d["throttled_past"])
        labels = [f["label"] for f in d["flags"]]
        for expected in ("저전압", "현재 쓰로틀", "저전압 이력", "쓰로틀 이력"):
            self.assertIn(expected, labels)

    def test_decode_none(self):
        d = pi_metrics.decode_throttled(None)
        self.assertIsNone(d["throttled_hex"])
        self.assertIsNone(d["throttled_now"])
        self.assertIsNone(d["throttled_past"])
        self.assertEqual(d["flags"], [])


class ThermalParseTest(unittest.TestCase):
    def test_parse_millidegrees(self):
        self.assertEqual(pi_metrics.parse_temp_millidegrees("48250\n"), 48.25)
        self.assertEqual(pi_metrics.parse_temp_millidegrees("60000"), 60.0)

    def test_parse_invalid(self):
        for bad in (None, "", "abc", "0", "-5000"):
            self.assertIsNone(pi_metrics.parse_temp_millidegrees(bad))

    def test_read_cpu_temp_file_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "temp"
            path.write_text("48250\n", encoding="utf-8")
            self.assertEqual(pi_metrics.read_cpu_temp(path), 48.25)
            self.assertIsNone(pi_metrics.read_cpu_temp(Path(tmp) / "missing"))


class _FakeResult:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class ReadThrottledTest(unittest.TestCase):
    def test_runner_outputs_hex(self):
        def runner(cmd, **kwargs):
            self.assertEqual(cmd, ["vcgencmd", "get_throttled"])
            return _FakeResult("throttled=0x50005\n")

        self.assertEqual(pi_metrics.read_throttled_hex(runner), 0x50005)

    def test_missing_vcgencmd_is_none(self):
        def runner(cmd, **kwargs):
            raise FileNotFoundError("vcgencmd")

        self.assertIsNone(pi_metrics.read_throttled_hex(runner))

    def test_timeout_is_none(self):
        def runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 2)

        self.assertIsNone(pi_metrics.read_throttled_hex(runner))

    def test_failed_exit_is_none(self):
        def runner(cmd, **kwargs):
            return _FakeResult("", returncode=1)

        self.assertIsNone(pi_metrics.read_throttled_hex(runner))


class SamplerStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "pi_metrics.json"
        self.base = datetime(2026, 12, 20, 9, 0, tzinfo=timezone(timedelta(hours=9)))

    def _store(self, max_points=5):
        return pi_metrics.PiMetricsStore(path=self.path, max_points=max_points, interval_seconds=60)

    def test_add_caps_buffer_and_drops_oldest(self):
        store = self._store(max_points=3)
        for i in range(5):
            sample = pi_metrics.take_sample(now=self.base + timedelta(minutes=i), temp=40.0 + i, throttled_raw=0)
            store.add(sample)
        points = store.points()
        self.assertEqual(len(points), 3)
        self.assertEqual([p["temp_c"] for p in points], [42.0, 43.0, 44.0])
        self.assertEqual(store.latest()["temp_c"], 44.0)

    def test_record_saves_and_load_restores(self):
        store = self._store(max_points=3)
        store.record(sample=pi_metrics.take_sample(now=self.base, temp=48.25, throttled_raw=0))
        store.record(sample=pi_metrics.take_sample(now=self.base + timedelta(minutes=1), temp=49.5, throttled_raw=0x50005))
        self.assertTrue(self.path.exists())
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()], ["pi_metrics.json"])

        restored = self._store(max_points=3)
        self.assertEqual(restored.load(), 2)
        self.assertEqual([p["temp_c"] for p in restored.points()], [48.25, 49.5])
        self.assertEqual(restored.latest()["throttled_hex"], "0x50005")

    def test_load_missing_or_corrupt_is_empty(self):
        store = self._store()
        self.assertEqual(store.load(), 0)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.load(), 0)

    def test_take_sample_without_tools_is_graceful(self):
        def runner(cmd, **kwargs):
            raise FileNotFoundError("vcgencmd")

        sample = pi_metrics.take_sample(
            now=self.base, temp_path=Path(self.tmp.name) / "no_such_sensor", runner=runner,
        )
        self.assertIsNone(sample["temp_c"])
        self.assertIsNone(sample["throttled_raw"])
        self.assertIsNone(sample["throttled_now"])
        self.assertFalse(sample["available"])
        self.assertEqual(sample["t"], "2026-12-20T09:00:00+09:00")

    def test_take_sample_with_values(self):
        def runner(cmd, **kwargs):
            return _FakeResult("throttled=0x50005\n")

        sample = pi_metrics.take_sample(now=self.base, temp=48.2, runner=runner)
        self.assertEqual(sample["temp_c"], 48.2)
        self.assertEqual(sample["throttled_hex"], "0x50005")
        self.assertTrue(sample["throttled_now"])
        self.assertTrue(sample["throttled_past"])
        self.assertTrue(sample["available"])

    def test_snapshot_and_payload(self):
        store = self._store()
        empty = pi_metrics.snapshot(store, live_if_empty=False)
        self.assertFalse(empty["available"])
        store.record(sample=pi_metrics.take_sample(now=self.base, temp=47.1, throttled_raw=0))
        cur = pi_metrics.snapshot(store)
        self.assertEqual(cur["temp_c"], 47.1)
        self.assertEqual(cur["throttled_hex"], "0x0")
        self.assertFalse(cur["throttled_now"])
        self.assertTrue(cur["available"])
        data = pi_metrics.payload(store)
        self.assertTrue(data["ok"])
        self.assertEqual(data["sample_count"], 1)
        self.assertEqual(data["max_points"], 5)
        self.assertEqual(len(data["points"]), 1)

    def test_sampler_disabled_by_env_or_testing(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_PI_METRICS_SAMPLER": "0"}):
            self.assertFalse(pi_metrics.sampler_enabled())
        with mock.patch.dict(os.environ, {"DASHBOARD_PI_METRICS_SAMPLER": "1"}):
            app_obj = mock.Mock(config={"TESTING": True})
            self.assertFalse(pi_metrics.sampler_enabled(app_obj))


class ShortHealthLabelTest(unittest.TestCase):
    def test_gemini_quota_is_short(self):
        s = {"name": "Gemini API", "status": "unhealthy",
             "detail": "한도 도달: gemini-2.5-flash (하루 한도, 12-21 00:00 풀림) · 마지막 성공 12-20 09:00"}
        self.assertEqual(dashboard_app.short_health_label(s), "한도 도달")
        partial = {"name": "Gemini API", "status": "warning",
                   "detail": "일부 모델 한도 도달: gemini-2.5-pro (분당 한도, 12-20 12:05 풀림) · 마지막 성공 12-20 12:00"}
        self.assertEqual(dashboard_app.short_health_label(partial), "한도 도달")

    def test_gemini_ok_missing_auth_error(self):
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "Gemini API", "status": "healthy", "detail": "마지막 성공 12-20 09:00"}), "정상")
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "Gemini API", "status": "not_configured", "detail": "GEMINI_API_KEY 가 없습니다"}), "키 없음")
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "Gemini API", "status": "unhealthy",
             "detail": "인증 실패 · 12-20 09:00 · GEMINI_API_KEY 를 확인하세요"}), "키 오류")
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "Gemini API", "status": "unhealthy", "detail": "연결 실패"}), "오류")

    def test_photo_dates_short(self):
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "사진 날짜", "status": "warning", "detail": "복사한 날로 보이는 날짜: 2026-12-19 120장 (DCIM)"}), "주의")
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "사진 날짜", "status": "healthy", "detail": "최근 7일 동안 들어온 사진에 날짜 몰림 없음"}), "정상")
        self.assertEqual(dashboard_app.short_health_label(
            {"name": "사진 날짜", "status": "unhealthy", "detail": "OperationalError"}), "오류")

    def test_other_services_have_no_short_label(self):
        self.assertIsNone(dashboard_app.short_health_label({"name": "Telegram", "status": "healthy", "detail": "@bot"}))


class PiMetricsApiTest(unittest.TestCase):
    def setUp(self):
        self.client = dashboard_app.app.test_client()

    def test_requires_auth(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "0"}):
            resp = self.client.get("/api/health/pi-metrics")
        self.assertEqual(resp.status_code, 403)

    def test_local_mode_returns_payload(self):
        with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}):
            resp = self.client.get("/api/health/pi-metrics")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertIn("current", data)
        self.assertIn("points", data)
        for key in ("temp_c", "throttled_hex", "throttled_now", "throttled_past", "flags"):
            self.assertIn(key, data["current"])

    def test_pi_metrics_endpoint_is_passive_for_admin_timeout(self):
        self.assertIn("/api/health/pi-metrics", dashboard_app.ADMIN_TIMEOUT_PASSIVE_PATHS)

    def test_health_includes_pi_metrics_and_short_labels(self):
        services = [
            {"name": "Gemini API", "status": "unhealthy", "detail": "한도 도달: gemini-2.5-flash", "short": "한도 도달"},
            {"name": "사진 날짜", "status": "warning", "detail": "복사한 날로 보이는 날짜: 2026-12-19 120장",
             "short": "주의", "link_tab": "photo-manage"},
        ]
        saved = dict(dashboard_app._health_cache)
        try:
            with mock.patch.dict(os.environ, {"DASHBOARD_LOCAL_MODE": "1"}), \
                    mock.patch.object(dashboard_app, "_check_services",
                                      return_value={"checked_at": "2026-12-20T12:00:00", "services": services}):
                dashboard_app._health_cache["data"] = None
                dashboard_app._health_cache["at"] = 0.0
                resp = self.client.get("/api/health")
        finally:
            dashboard_app._health_cache.update(saved)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("pi_metrics", data)
        by_name = {s["name"]: s for s in data["services"]}
        self.assertEqual(by_name["Gemini API"]["short"], "한도 도달")
        self.assertEqual(by_name["사진 날짜"]["short"], "주의")
        self.assertEqual(by_name["사진 날짜"]["link_tab"], "photo-manage")


class TemplateWiringTest(unittest.TestCase):
    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
        self.assertIsNotNone(m, f"{name} 함수를 찾지 못했습니다")
        return m.group(0)

    def test_pi_metrics_card_and_canvases_exist_in_settings_tab(self):
        settings_start = TEMPLATE.index('id="tab-settings"')
        card = TEMPLATE.index('id="piMetricsCard"')
        self.assertLess(settings_start, card)
        self.assertIn('id="piTempBadge"', TEMPLATE)
        self.assertIn('id="piThrottleBadge"', TEMPLATE)
        self.assertIn('id="piTempChart"', TEMPLATE)
        self.assertIn('id="piThrottleChart"', TEMPLATE)
        self.assertIn("🌡️ 라즈베리파이 온도 · 쓰로틀", TEMPLATE)

    def test_load_health_uses_short_badge_and_loads_pi_metrics(self):
        body = self._fn("loadHealth")
        self.assertIn("service.short || labels[service.status]", body)
        self.assertIn("loadPiMetrics();", body)

    def test_switch_tab_settings_loads_pi_metrics(self):
        body = self._fn("switchTab")
        m = re.search(r"else if \(tabName === 'settings'\) \{(.*?)\} else if", body, flags=re.S)
        self.assertIsNone(m)   # settings 는 마지막 분기
        m = re.search(r"else if \(tabName === 'settings'\) \{(.*?)\n    \}", body, flags=re.S)
        self.assertIsNotNone(m)
        self.assertIn("loadPiMetrics();", m.group(1))
        self.assertIn("loadHealth();", m.group(1))

    def test_pi_charts_disable_animation_and_defer_hidden_tab(self):
        body = self._fn("drawPiMetricsCharts")
        self.assertIn("if (!isSettingsTabActive()) return;", body)
        self.assertIn("animation: false,", body)
        self.assertIn("animations: { colors: false, x: false, y: false },", body)
        self.assertIn("transitions: { resize: { animation: { duration: 0 } } },", body)
        self.assertIn("piMetricsRaf = requestAnimationFrame(", body)
        self.assertIn("piTempChart.update('none');", body)
        self.assertIn("piThrottleChart.update('none');", body)
        self.assertIn("stepped: 'middle'", body)
        self.assertNotIn("piTempChart.destroy()", TEMPLATE)

    def test_pi_load_fetches_endpoint_and_fills_badges(self):
        body = self._fn("loadPiMetrics")
        self.assertIn("fetch('/api/health/pi-metrics')", body)
        self.assertIn("renderPiMetricsBadges(data.current || {});", body)
        badges = self._fn("renderPiMetricsBadges")
        self.assertIn("쓰로틀 (${cur.throttled_hex})", badges)
        self.assertIn("정상 (${cur.throttled_hex})", badges)
        self.assertIn("${Number(temp).toFixed(1)}°C", badges)

    def test_photo_date_links_still_present(self):
        body = self._fn("loadHealth")
        self.assertIn("openPhotoDateManage()", body)
        self.assertIn("openPhotoNoDateFilter()", body)
        self.assertIn("🛠 사진 관리에서 처리 →", body)
        self.assertIn("📅 날짜 없는 사진 보기", body)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        # esprima 4 는 ?. / ?? 를 모르므로 구문 검사용으로만 바꿔 넣습니다
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


if __name__ == "__main__":
    unittest.main()
