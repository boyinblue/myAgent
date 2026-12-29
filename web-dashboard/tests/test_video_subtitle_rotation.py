#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""🎙 동영상 회전 시 음성 인식 자막 정방향 유지 회귀 테스트

<video> 에 CSS transform: rotate(...) 가 걸리면 브라우저 기본 자막(::cue)도 영상과 함께 돌아갑니다.
그래서 회전된 동영상(90/180/270°)에서는 기본 자막을 숨기고(track.mode='hidden'), 회전하지 않은
틀(.photo-viewer-image) 아래쪽의 HTML 오버레이(#photoVideoSubtitle)에 같은 cue 를 띄웁니다.
회전 0° 는 예전처럼 브라우저 기본 자막을 그대로 씁니다.

1) 템플릿 구조 테스트 — 오버레이 DOM·CSS·동기화/큐 렌더 함수·cuechange 리스너·전체화면 처리
2) Playwright 렌더 테스트 — 실제 WebM + WebVTT <track> 으로 90/180/270° 에서
   - 기본 자막은 hidden 모드(네이티브 ::cue 가 안 보임)
   - 오버레이가 정방향(회전 행렬 아님)·화면 하단 중앙에 뜸
   - 0° 로 되돌리면 다시 기본 자막(showing) 모드이고 오버레이는 숨음

실행: cd web-dashboard && python3 -m unittest discover -s tests -p 'test_video_subtitle_rotation.py' -v
"""

import http.server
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

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
STYLE = TEMPLATE[TEMPLATE.index("<style>") + len("<style>"):TEMPLATE.index("</style>")]

CUE_TEXT = "첫 번째 자막입니다"


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\([^)]*\)\s*\{{.*?\n  \}}", TEMPLATE, flags=re.S)
    if not m:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class VideoSubtitleTemplateTest(unittest.TestCase):
    def test_overlay_is_sibling_outside_rotated_video(self):
        # <video> 의 형제(회전하지 않은 .photo-viewer-image 안)로 붙어 있어야 회전을 피합니다
        self.assertIn(
            '<video id="photoViewerVideo" controls playsinline preload="metadata" style="display:none;"></video>\n'
            '          <div id="photoVideoSubtitle" class="photo-video-subtitle" hidden></div>',
            TEMPLATE)

    def test_overlay_css_is_unrotated_bottom_centered(self):
        m = re.search(r"\n    \.photo-video-subtitle \{ ([^}]*)\}", STYLE)
        self.assertIsNotNone(m, ".photo-video-subtitle CSS 규칙이 없습니다")
        rule = m.group(1)
        self.assertIn("position: absolute;", rule)
        self.assertIn("bottom: max(14px, 6%);", rule)
        self.assertIn("left: 50%;", rule)
        self.assertIn("transform: translateX(-50%);", rule)
        self.assertIn("pointer-events: none;", rule)
        self.assertNotIn("rotate(", rule)
        self.assertIn(".photo-video-subtitle[hidden] { display: none; }", STYLE)

    def test_sync_switches_native_track_vs_overlay_by_rotation(self):
        body = _fn("syncViewerVideoSubtitle")
        self.assertIn("const deg = ((Number(v.dataset.rotation) || 0) % 360 + 360) % 360;", body)
        self.assertIn("const useOverlay = !!trackEl && deg !== 0 && !nativeFs;", body)
        self.assertIn("trackEl.track.mode = useOverlay ? 'hidden' : 'showing';", body)
        self.assertIn("renderViewerVideoSubtitleCues();", body)
        # 회전 0° 에서는 지금처럼 기본 자막(showing)
        self.assertIn("el.hidden = true;", body)

    def test_render_reads_active_cues_into_overlay_only_when_rotated(self):
        body = _fn("renderViewerVideoSubtitleCues")
        self.assertIn("trackEl.track.activeCues", body)
        self.assertIn("Array.from(cues)", body)
        self.assertIn("el.textContent = text;", body)
        self.assertIn("el.hidden = !text;", body)
        self.assertIn("cues && deg", body)

    def test_apply_rotation_resyncs_subtitles(self):
        body = _fn("applyViewerVideoRotation")
        self.assertIn("syncViewerVideoSubtitle();", body)
        # 빈 크기(early return) 분기에서도 동기화
        self.assertGreaterEqual(body.count("syncViewerVideoSubtitle();"), 2)

    def test_show_video_hooks_cuechange_and_stop_hides_overlay(self):
        show = _fn("showViewerVideo")
        self.assertIn("track.addEventListener('cuechange', renderViewerVideoSubtitleCues);", show)
        self.assertIn("src: `/api/photos/${d.id}/subtitle.vtt?x=1${sens}`, default: true });", show)
        stop = _fn("stopViewerVideo")
        self.assertIn("const sub = document.getElementById('photoVideoSubtitle');", stop)
        self.assertIn("sub.hidden = true;", stop)

    def test_fullscreen_reapply_moves_rotated_video_fullscreen_to_frame(self):
        body = _fn("reapplyViewerVideoRotation")
        self.assertIn("document.fullscreenElement === v", body)
        self.assertIn("box.requestFullscreen()", body)
        self.assertIn("applyViewerVideoRotation(viewerVideoRotation(photoState.viewerDetail || {}));", body)
        setup = _fn("setupViewerZoom")
        self.assertIn("const reapplyVideoRotation = reapplyViewerVideoRotation;", setup)
        self.assertIn("document.addEventListener('fullscreenchange', reapplyVideoRotation);", setup)
        self.assertIn("viewerVideo.addEventListener('webkitbeginfullscreen', reapplyVideoRotation);", setup)
        self.assertIn("viewerVideo.addEventListener('webkitendfullscreen', reapplyVideoRotation);", setup)
        sync = _fn("syncViewerVideoSubtitle")
        self.assertIn("v.webkitDisplayingFullscreen", sync)

    def test_main_script_passes_esprima(self):
        import esprima
        m = re.search(r"<script>\n(.*?)\n</script>", TEMPLATE, re.S)
        self.assertIsNotNone(m, "메인 스크립트를 찾지 못했습니다")
        js = re.sub(r"\{\{.*?\}\}", "null", m.group(1), flags=re.S)
        js = js.replace("?.(", "(").replace("?.[", "[").replace("?.", ".").replace("??", "||")
        esprima.parseScript(js)


# ---------------------------------------------------------------- Playwright 렌더 테스트

FUNCS = "\n".join(_fn(n) for n in (
    "stopViewerVideo", "viewerVideoRotation", "applyViewerVideoRotation", "reapplyViewerVideoRotation",
    "viewerVideoSubtitleTrack", "syncViewerVideoSubtitle", "renderViewerVideoSubtitleCues", "showViewerVideo",
))

VTT_BODY = f"WEBVTT\n\n00:00:00.000 --> 00:00:06.000\n{CUE_TEXT}\n\n"

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>%s</style></head>
<body>
<button type="button" id="fsBtn" style="position:fixed;left:4px;top:4px;z-index:9999;">fullscreen</button>
<div id="photoViewer" class="photo-viewer" style="display:flex;">
  <div class="photo-viewer-body">
    <div class="photo-viewer-image">
      <img id="photoViewerImg" alt="">
      <video id="photoViewerVideo" controls playsinline preload="metadata" style="display:none;"></video>
      <div id="photoVideoSubtitle" class="photo-video-subtitle" hidden></div>
    </div>
  </div>
</div>
<script>
var photoState = { viewerId: null, viewerDetail: null, rot: {}, viewerToken: 1, compatToken: null };
function photoSensitiveOn() { return false; }
function photoImgUrl() { return ''; }
function playCompatVideo() {}
function escapeHtml(s) { return String(s); }
%s
document.addEventListener('fullscreenchange', reapplyViewerVideoRotation);
document.getElementById('fsBtn').addEventListener('click', () => {
  const v = document.getElementById('photoViewerVideo');
  v.requestFullscreen().catch(() => {});
});
</script></body></html>""" % (STYLE, FUNCS)


def _launch_browser():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except Exception:
        return None, None
    from playwright.sync_api import sync_playwright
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


class VideoSubtitleRotationPlaywrightTest(unittest.TestCase):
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
            ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x336699:s=640x360:r=24:d=6",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "6",
            "-c:v", "libvpx", "-b:v", "300k", "-c:a", "libopus", "-shortest", str(clip),
        ], check=True, timeout=60)
        cls.clip = clip.read_bytes()

        clip_bytes = cls.clip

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
                elif p == "/api/photos/1/subtitle.vtt":
                    body, ctype = VTT_BODY.encode("utf-8"), "text/vtt; charset=utf-8"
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
          photoState.viewerId = 1;
          const d = { id: 1, media_type: 'video', format: 'webm', subtitle: '00:00:00.000 --> 00:00:06.000 ' + %s,
                      has_live_file: true, rotation: 0 };
          photoState.viewerDetail = d;
          showViewerVideo(d, false);
        }""" % __import__("json").dumps(CUE_TEXT))
        self.page.wait_for_function(
            "() => { const v = document.getElementById('photoViewerVideo'); return v.readyState >= 1 && v.videoWidth > 0; }",
            timeout=15000)
        self.page.evaluate("""() => { const v = document.getElementById('photoViewerVideo'); v.muted = true; v.currentTime = 1; return v.play().catch(() => {}); }""")
        self.page.wait_for_function(
            "() => { const v = document.getElementById('photoViewerVideo'); const t = v.querySelector('track'); "
            "return !!(t && t.track && t.track.activeCues && t.track.activeCues.length); }",
            timeout=10000)
        self.page.evaluate("() => document.getElementById('photoViewerVideo').pause()")

    def state(self):
        return self.page.evaluate("""() => {
          const v = document.getElementById('photoViewerVideo');
          const el = document.getElementById('photoVideoSubtitle');
          const track = v.querySelector('track');
          const r = el.getBoundingClientRect(), st = v.parentElement.getBoundingClientRect();
          return {
            mode: track && track.track ? track.track.mode : null,
            hidden: el.hidden, text: el.textContent,
            overlayTransform: getComputedStyle(el).transform,
            videoTransform: getComputedStyle(v).transform,
            rect: { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height },
            stage: { left: st.left, right: st.right, top: st.top, bottom: st.bottom, width: st.width, height: st.height },
          };
        }""")

    def assert_unrotated_overlay(self, s):
        self.assertEqual(s["mode"], "hidden", "회전 중에는 브라우저 기본 자막(::cue)이 꺼져 있어야 합니다")
        self.assertFalse(s["hidden"])
        self.assertEqual(s["text"], CUE_TEXT)
        # 오버레이 변환은 translateX(-50%) 뿐(회전 없음) → 행렬의 회전 성분이 0
        m = re.match(r"matrix\(([^)]+)\)", s["overlayTransform"])
        self.assertIsNotNone(m, s["overlayTransform"])
        a, b, c, d = [float(x) for x in m.group(1).split(",")[:4]]
        self.assertAlmostEqual(a, 1.0, places=3)
        self.assertAlmostEqual(d, 1.0, places=3)
        self.assertAlmostEqual(b, 0.0, places=3)
        self.assertAlmostEqual(c, 0.0, places=3)
        # 글자가 가로로 읽히는 상자(너비 > 높이)
        self.assertGreater(s["rect"]["width"], s["rect"]["height"])
        # 화면(틀) 하단 중앙
        self.assertGreaterEqual(s["rect"]["bottom"], s["stage"]["bottom"] - s["stage"]["height"] * 0.2)
        self.assertLessEqual(s["rect"]["bottom"], s["stage"]["bottom"] + 0.5)
        center = (s["rect"]["left"] + s["rect"]["right"]) / 2
        stage_center = (s["stage"]["left"] + s["stage"]["right"]) / 2
        self.assertAlmostEqual(center, stage_center, delta=2.0)

    def test_rotation_shows_upright_overlay_and_zero_restores_native_track(self):
        s0 = self.state()
        self.assertEqual(s0["mode"], "showing")
        self.assertTrue(s0["hidden"])

        for deg, matrix_part in ((90, "matrix(0, 1, -1, 0"), (180, "matrix(-1, 0, 0, -1"), (270, "matrix(0, -1, 1, 0")):
            self.page.evaluate(f"() => {{ photoState.rot[1] = {deg}; applyViewerVideoRotation({deg}); }}")
            self.page.wait_for_function(
                "() => { const el = document.getElementById('photoVideoSubtitle'); return !el.hidden && el.textContent.length > 0; }",
                timeout=3000)
            s = self.state()
            self.assertTrue(s["videoTransform"].startswith(matrix_part), f"{deg}° 영상 변환: {s['videoTransform']}")
            self.assert_unrotated_overlay(s)

        self.page.evaluate("() => applyViewerVideoRotation(0)")
        self.page.evaluate("() => { photoState.rot[1] = 0; }")
        s0 = self.state()
        self.assertEqual(s0["mode"], "showing")
        self.assertTrue(s0["hidden"])

    def test_rotated_video_fullscreen_switches_to_frame_so_overlay_visible(self):
        self.page.evaluate("() => { photoState.rot[1] = 90; applyViewerVideoRotation(90); }")
        self.page.wait_for_function("() => !document.getElementById('photoVideoSubtitle').hidden", timeout=3000)
        self.page.click("#fsBtn")
        self.page.wait_for_function(
            "() => { const f = document.fullscreenElement; const t = document.querySelector('#photoViewerVideo track'); "
            "return !!f && f.classList.contains('photo-viewer-image') && t && t.track && t.track.mode === 'hidden' "
            "&& !document.getElementById('photoVideoSubtitle').hidden; }",
            timeout=5000)
        s = self.state()
        self.assert_unrotated_overlay(s)
        self.page.evaluate("() => document.exitFullscreen().catch(() => {})")


if __name__ == "__main__":
    unittest.main()
