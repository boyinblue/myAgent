#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🎬 동영상 자르기 미리보기(모달 안 <video> · 선택 구간 타임라인 · 슬라이더 실시간 시크) 회귀 테스트

- 템플릿 구조: `.video-trim-body` 폭 확장(min(760px, 100%)), 모달 안 `#videoTrimVideo`(controls·playsinline·preload=metadata),
  선택 구간 하이라이트·플레이헤드가 있는 타임라인 바, 두 슬라이더의 oninput/onchange 실시간 시크 연결.
- JS 동작(정적 검사): openVideoTrim 이 뒤쪽 #photoViewerVideo 를 pause 하고 기존 스트리밍 URL
  (`/api/photos/${id}/video?x=1${sens}`, 재생 불가 형식이면 /video/compat/status → /video/compat)을 연결하며
  포스터는 photoImgUrl(id,'l',0). 슬라이더 oninput/onchange 는 videoTrimVideo.currentTime 을 시크(끝 슬라이더는 val-0.05),
  timeupdate 로 플레이헤드·선택 구간을 갱신, setVideoTrimFromCurrent 는 videoTrimVideo || photoViewerVideo 의 currentTime 사용,
  closeVideoTrim 은 pause + removeAttribute('src') + load() 로 정리.
- Playwright 렌더 테스트: 실제 WebM(4초, Range 206 서빙)을 열어 미리보기·슬라이더 시크·타임라인 클릭 시크·
  현재 위치 → 시작/끝·닫기 정리를 눈으로(JS 상태로) 확인.
- 관리자 전용: 일반 사용자 HTML 에는 미리보기·타임라인·함수가 내려가지 않음.
- 메인 스크립트 esprima 문법 검사(node --check 대체).

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_video_trim_preview.py' -v
"""

import http.server
import json
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

import app as dashboard_app  # noqa: E402

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]

TRIM_MODAL_START = TEMPLATE.index('<div id="videoTrimModal"')
TRIM_MODAL = TEMPLATE[TRIM_MODAL_START:TEMPLATE.index("{% endif %}", TRIM_MODAL_START)]
TRIM_STATE_LINE = re.search(r"\n  const videoTrimState = \{[^\n]*\};", TEMPLATE).group(0).strip()

TRIM_FUNCS = (
    "parseVideoTrimTime", "formatVideoTrimTime", "videoTrimSizeText", "videoTrimRange",
    "updateVideoTrimSummary", "updateVideoTrimTimeline", "seekVideoTrimTimeline",
    "syncVideoTrimRange", "loadVideoTrimCompat", "loadVideoTrimPreview", "openVideoTrim",
    "closeVideoTrim", "setVideoTrimFromCurrent", "onVideoTrimTextInput", "onVideoTrimRangeInput",
)


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class VideoTrimPreviewTemplateTest(unittest.TestCase):
    def test_body_widened_and_preview_video_and_timeline_markup_present(self):
        self.assertIn(".video-trim-body { position: relative;", STYLE)
        self.assertRegex(STYLE, r"\.video-trim-body \{[^}]*width: min\(760px, 100%\);")
        self.assertIn('<video id="videoTrimVideo" controls playsinline preload="metadata"></video>', TRIM_MODAL)
        self.assertIn('id="videoTrimTimeline"', TRIM_MODAL)
        self.assertIn('id="videoTrimSel"', TRIM_MODAL)
        self.assertIn('id="videoTrimPlayhead"', TRIM_MODAL)
        self.assertIn("seekVideoTrimTimeline(event)", TRIM_MODAL)
        # 타임라인·플레이헤드 CSS
        self.assertRegex(STYLE, r"\.video-trim-timeline \{[^}]*position: relative;")
        self.assertRegex(STYLE, r"\.video-trim-sel \{[^}]*position: absolute;")
        self.assertRegex(STYLE, r"\.video-trim-playhead \{[^}]*position: absolute;")
        # 미리보기 <video> 는 자르기 모달 안에만 있음
        self.assertEqual(TEMPLATE.count('id="videoTrimVideo"'), 1)

    def test_sliders_seek_on_input_and_change(self):
        self.assertIn("id=\"videoTrimStartRange\" min=\"0\" max=\"1\" step=\"0.1\" "
                      "oninput=\"onVideoTrimRangeInput('start')\" onchange=\"onVideoTrimRangeInput('start')\"",
                      TRIM_MODAL)
        self.assertIn("id=\"videoTrimEndRange\" min=\"0\" max=\"1\" step=\"0.1\" "
                      "oninput=\"onVideoTrimRangeInput('end')\" onchange=\"onVideoTrimRangeInput('end')\"",
                      TRIM_MODAL)
        body = _fn("onVideoTrimRangeInput")
        self.assertIn("tv.currentTime = t;", body)
        # 끝 슬라이더는 val - 0.05 지점으로 시크
        self.assertIn("which === 'end' ? Math.max(0, val - 0.05)", body)

    def test_open_pauses_viewer_and_loads_same_streaming_url_with_poster(self):
        body = _fn("openVideoTrim")
        self.assertIn("const v = document.getElementById('photoViewerVideo');", body)
        self.assertIn("v.pause();", body)
        self.assertIn("photoImgUrl(id, 'l', 0)", body)
        self.assertIn("loadVideoTrimPreview(d, tv, token);", body)
        preview = _fn("loadVideoTrimPreview")
        self.assertIn("const url = `/api/photos/${d.id}/video?x=1${sens}", preview)
        self.assertIn("tv.src = url;", preview)
        self.assertIn("tv.ontimeupdate = updateVideoTrimTimeline;", preview)
        self.assertIn("canPlayType(codecType)", preview)
        # 재생 불가 형식은 compat 상태 확인 → 변환본 URL (자르기로 해시가 바뀌면 URL 도 달라지도록 &s= 를 붙입니다)
        compat = _fn("loadVideoTrimCompat")
        self.assertIn("`${base}/status?x=1${sens}`", compat)
        self.assertIn("const sha = d.sha256 ? `&s=${encodeURIComponent(String(d.sha256).slice(0, 16))}` : '';", compat)
        self.assertIn("tv.src = `${base}?x=1${sens}${sha}`;", compat)

    def test_timeupdate_updates_playhead_and_selection(self):
        body = _fn("updateVideoTrimTimeline")
        self.assertIn("document.getElementById('videoTrimSel')", body)
        self.assertIn("document.getElementById('videoTrimPlayhead')", body)
        self.assertIn("tv.currentTime", body)
        self.assertIn("head.style.left =", body)
        self.assertIn("sel.style.left =", body)
        summary = _fn("updateVideoTrimSummary")
        self.assertIn("updateVideoTrimTimeline();", summary)

    def test_set_from_current_uses_trim_video_or_viewer(self):
        body = _fn("setVideoTrimFromCurrent")
        self.assertIn("document.getElementById('videoTrimVideo')", body)
        self.assertIn("document.getElementById('photoViewerVideo')", body)
        self.assertIn("Number(v.currentTime)", body)
        self.assertIn("videoTrimState.duration", body)

    def test_close_cleans_up_preview_video(self):
        body = _fn("closeVideoTrim")
        self.assertIn("tv.pause();", body)
        self.assertIn("tv.removeAttribute('src');", body)
        self.assertIn("tv.load();", body)
        self.assertIn("videoTrimState.loadToken", body)

    def test_trim_ui_admin_only_including_preview_and_timeline(self):
        def render(is_admin):
            with dashboard_app.app.test_request_context("/dashboard"):
                from flask import render_template, session
                session["authenticated"] = True
                session["username"] = "boss" if is_admin else "viewer"
                session["display_name"] = "관리자" if is_admin else "일반 사용자"
                session["role"] = "admin" if is_admin else "user"
                session["admin_authenticated"] = bool(is_admin)
                return render_template(
                    "dashboard.html", server_git={},
                    current_user={"username": session["username"], "display_name": session["display_name"],
                                  "role": session["role"]},
                    is_admin_user=is_admin)

        admin_html = render(True)
        viewer_html = render(False)
        for needle in ('id="videoTrimVideo"', 'id="videoTrimTimeline"', 'id="videoTrimPlayhead"',
                       "function openVideoTrim", "function seekVideoTrimTimeline",
                       "function loadVideoTrimPreview", "const videoTrimState"):
            self.assertIn(needle, admin_html)
            self.assertNotIn(needle, viewer_html)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


# ---------------------------------------------------------------- Playwright 렌더 테스트

FUNCS = "\n".join(_fn(n) for n in TRIM_FUNCS)

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>%s</style></head>
<body>
<video id="photoViewerVideo" controls playsinline preload="metadata" style="display:none;"></video>
%s
<script>
var photoState = { viewerId: 1, viewerDetail: null, items: {}, admin: true, compatToken: null };
function photoSensitiveOn() { return false; }
function photoImgUrl(id, size, rot) { return '/poster.jpg'; }
function readApiJson(r) { return r.json(); }
function escapeHtml(s) { return String(s); }
function showPhotoToast(msg, ms) { window.__lastToast = msg; }
%s
%s
</script></body></html>""" % (STYLE, TRIM_MODAL, TRIM_STATE_LINE, FUNCS)


def _launch_browser():
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None, None
    root = Path.home() / ".cache" / "ms-playwright"
    exe = None
    for cand in root.glob("chromium-*/chrome-linux*/chrome"):
        exe = str(cand)
        break
    p = sync_playwright().start()
    try:
        browser = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch(args=["--no-sandbox"])
    except Exception:
        p.stop()
        return None, None
    return p, browser


class VideoTrimPreviewPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw, cls.browser = _launch_browser()
        if cls.browser is None:
            raise unittest.SkipTest("Playwright 크로미움을 실행할 수 없어 건너뜁니다")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            cls.browser.close()
            cls.pw.stop()
            raise unittest.SkipTest("ffmpeg 가 없어 테스트 영상을 만들지 못합니다")
        cls.tmp = tempfile.TemporaryDirectory()
        clip = Path(cls.tmp.name) / "clip.webm"
        subprocess.run([
            ffmpeg, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=4",
            "-c:v", "libvpx", "-b:v", "200k", str(clip),
        ], check=True, timeout=60)
        clip_bytes = clip.read_bytes()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                p = self.path.split("?")[0]
                if p == "/":
                    body, ctype = PAGE.encode("utf-8"), "text/html; charset=utf-8"
                elif p == "/api/photos/1/video":
                    rng = self.headers.get("Range")
                    if rng:
                        s, e = rng.replace("bytes=", "").split("-")
                        s = int(s or 0)
                        e = int(e) if e else len(clip_bytes) - 1
                        part = clip_bytes[s:e + 1]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {s}-{e}/{len(clip_bytes)}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Type", "video/webm")
                        self.send_header("Content-Length", str(len(part)))
                        self.end_headers()
                        self.wfile.write(part)
                        return
                    body, ctype = clip_bytes, "video/webm"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.shutdown()
            cls.server.server_close()
            cls.tmp.cleanup()
        finally:
            try:
                cls.browser.close()
            finally:
                cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 800})
        self.addCleanup(self.page.close)
        self.page.goto(f"http://127.0.0.1:{self.port}/")
        self.page.evaluate("""() => {
          photoState.viewerDetail = { id: 1, media_type: 'video', duration: 4.0, size_bytes: 5000000,
            format: 'WEBM', video_codec: 'vp8', sha256: '0123456789abcdef0123', rotation: 0, has_live_file: true };
          window.__viewerPaused = false;
          document.getElementById('photoViewerVideo').pause = () => { window.__viewerPaused = true; };
        }""")

    def open_trim(self):
        self.page.evaluate("() => openVideoTrim(1)")
        self.page.wait_for_function(
            "() => { const v = document.getElementById('videoTrimVideo'); return v.readyState >= 1 && v.videoWidth > 0 "
            "&& Math.abs(videoTrimState.duration - 4.0) < 0.6; }", timeout=15000)

    def test_preview_loads_streaming_url_pauses_viewer_and_shows_poster(self):
        self.open_trim()
        s = self.page.evaluate("""() => {
          const tv = document.getElementById('videoTrimVideo');
          return {
            modal: document.getElementById('videoTrimModal').style.display,
            viewerPaused: window.__viewerPaused,
            src: tv.getAttribute('src') || '',
            poster: tv.getAttribute('poster') || '',
            controls: tv.controls, inline: tv.hasAttribute('playsinline'),
            preload: tv.getAttribute('preload'),
            duration: videoTrimState.duration,
            start: document.getElementById('videoTrimStartText').value,
            end: document.getElementById('videoTrimEndText').value,
            selLeft: parseFloat(document.getElementById('videoTrimSel').style.left),
            selWidth: parseFloat(document.getElementById('videoTrimSel').style.width),
            bodyWidth: document.querySelector('.video-trim-body').getBoundingClientRect().width,
          };
        }""")
        self.assertEqual(s["modal"], "flex")
        self.assertTrue(s["viewerPaused"], "뒤쪽 뷰어 영상은 자동으로 멈춰야 합니다")
        self.assertIn("/api/photos/1/video?x=1", s["src"])
        self.assertIn("&s=0123456789abcdef", s["src"])
        self.assertEqual(s["poster"], "/poster.jpg")
        self.assertTrue(s["controls"])
        self.assertTrue(s["inline"])
        self.assertEqual(s["preload"], "metadata")
        self.assertAlmostEqual(s["duration"], 4.0, delta=0.6)
        self.assertEqual(s["start"], "0:00.0")
        self.assertEqual(s["end"], "0:04.0")
        # 처음에는 전체 구간 선택
        self.assertAlmostEqual(s["selLeft"], 0.0, delta=0.1)
        self.assertAlmostEqual(s["selWidth"], 100.0, delta=0.1)
        # 넓어진 모달 (뷰포트 1280 → 760px)
        self.assertGreater(s["bodyWidth"], 600)

    def test_sliders_seek_video_and_update_timeline_and_current_buttons(self):
        self.open_trim()
        self.page.evaluate("""() => {
          const s = document.getElementById('videoTrimStartRange'); s.value = '1.5'; onVideoTrimRangeInput('start');
          const e = document.getElementById('videoTrimEndRange'); e.value = '3.0'; onVideoTrimRangeInput('end');
        }""")
        self.page.wait_for_function(
            "() => { const v = document.getElementById('videoTrimVideo'); return Math.abs(v.currentTime - 2.95) < 0.1; }",
            timeout=10000)
        s = self.page.evaluate("""() => {
          const tv = document.getElementById('videoTrimVideo');
          const dur = videoTrimState.duration;
          return {
            cur: tv.currentTime, dur: dur,
            start: document.getElementById('videoTrimStartText').value,
            end: document.getElementById('videoTrimEndText').value,
            selLeft: parseFloat(document.getElementById('videoTrimSel').style.left),
            selWidth: parseFloat(document.getElementById('videoTrimSel').style.width),
            headLeft: parseFloat(document.getElementById('videoTrimPlayhead').style.left),
            curText: document.getElementById('videoTrimCurText').textContent,
          };
        }""")
        # 끝 슬라이더는 val - 0.05 지점으로 시크
        self.assertAlmostEqual(s["cur"], 2.95, delta=0.12)
        self.assertEqual(s["start"], "0:01.5")
        self.assertEqual(s["end"], "0:03.0")
        self.assertAlmostEqual(s["selLeft"], 1.5 / s["dur"] * 100, delta=0.6)
        self.assertAlmostEqual(s["selWidth"], 1.5 / s["dur"] * 100, delta=0.6)
        self.assertAlmostEqual(s["headLeft"], s["cur"] / s["dur"] * 100, delta=1.5)
        self.assertTrue(s["curText"].startswith("0:0"))

        # 시작 슬라이더도 실시간 시크 (val 그대로)
        self.page.evaluate("""() => {
          const s = document.getElementById('videoTrimStartRange'); s.value = '0.5'; onVideoTrimRangeInput('start');
        }""")
        self.page.wait_for_function(
            "() => Math.abs(document.getElementById('videoTrimVideo').currentTime - 0.5) < 0.1", timeout=10000)

        # 현재 위치 → 시작/끝 은 미리보기 영상의 currentTime 을 씁니다
        self.page.evaluate("() => setVideoTrimFromCurrent('end')")
        s2 = self.page.evaluate("""() => ({
          endVal: parseVideoTrimTime(document.getElementById('videoTrimEndText').value),
          cur: document.getElementById('videoTrimVideo').currentTime,
        })""")
        self.assertAlmostEqual(s2["endVal"], round(s2["cur"], 1), delta=0.12)
        self.page.evaluate("() => setVideoTrimFromCurrent('start')")
        s3 = self.page.evaluate("""() => ({
          startVal: parseVideoTrimTime(document.getElementById('videoTrimStartText').value),
          cur: document.getElementById('videoTrimVideo').currentTime,
        })""")
        self.assertAlmostEqual(s3["startVal"], round(s3["cur"], 1), delta=0.12)

    def test_timeline_click_seeks_and_close_cleans_up(self):
        self.open_trim()
        bar = self.page.locator("#videoTrimTimeline").bounding_box()
        self.assertIsNotNone(bar)
        self.page.mouse.click(bar["x"] + bar["width"] * 0.25, bar["y"] + bar["height"] / 2)
        self.page.wait_for_function(
            "() => { const v = document.getElementById('videoTrimVideo'); const d = videoTrimState.duration; "
            "return Math.abs(v.currentTime - d * 0.25) < 0.2; }", timeout=10000)

        self.page.evaluate("""() => {
          window.__trimPaused = false;
          const tv = document.getElementById('videoTrimVideo');
          tv.pause = () => { window.__trimPaused = true; };
          closeVideoTrim();
        }""")
        s = self.page.evaluate("""() => {
          const tv = document.getElementById('videoTrimVideo');
          return { modal: document.getElementById('videoTrimModal').style.display,
                   paused: window.__trimPaused, hasSrc: tv.hasAttribute('src'),
                   hasPoster: tv.hasAttribute('poster') };
        }""")
        self.assertEqual(s["modal"], "none")
        self.assertTrue(s["paused"])
        self.assertFalse(s["hasSrc"], "닫을 때 미리보기 영상의 src 를 비워야 합니다")
        self.assertFalse(s["hasPoster"])


if __name__ == "__main__":
    unittest.main()
