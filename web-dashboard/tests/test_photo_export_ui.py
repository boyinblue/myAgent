#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📤 사진 내보내기(공유 시트) UI · 내려받기 버튼 배선 회귀 테스트

- 대시보드 UI: 상세 보기(#photoViewer)에 ⬇️ 다운로드 · 📤 내보내기(공유 시트 지원 기기에서만),
  다중 선택 바(#photoSelBar)에 ⬇️ 다운로드 · 📤 내보내기. 텔레그램 보내기(✈️, 관리자)와 구분.
- 오른쪽 클릭 메뉴에도 다운로드(누구나) · 내보내기(지원 기기)가 있습니다.
- JS: 내보내기는 navigator.share({files}), 사용자가 닫은 AbortError 는 조용히 무시,
  미지원·실패는 다운로드 안내. 1장 다운로드는 원본 파일(HEAD 확인 뒤 저장), 2장 이상은 ZIP.

실행: python3 -m unittest discover -s web-dashboard/tests -v
"""

import re
import sys
import unittest
from pathlib import Path

WEB_DASHBOARD_DIR = Path(__file__).resolve().parents[1]
if str(WEB_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DASHBOARD_DIR))

try:
    import quickjs  # noqa: E402
except Exception:  # pragma: no cover
    quickjs = None

TEMPLATE = (WEB_DASHBOARD_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")


def _fn(name):
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(.*?\n  \}}", TEMPLATE, flags=re.S)
    if m is None:
        raise AssertionError(f"{name} 함수를 찾지 못했습니다")
    return m.group(0)


class PhotoDownloadTemplateTest(unittest.TestCase):
    """dashboard.html 배선 · 공유 시트 JS 동작."""

    def test_viewer_has_download_and_export_buttons(self):
        body = _fn("openPhotoViewer")
        self.assertIn('id="photoViewerDownload"', body)
        self.assertIn("onclick=\"downloadViewerPhoto(${d.id}, this)\"", body)
        self.assertIn('">⬇️</button>', body)   # 글자 없이 아이콘만 (이름은 aria-label·툴팁)
        self.assertIn('aria-label="원본 다운로드"', body)
        self.assertIn("photoShareFilesSupported()", body)
        self.assertIn('id="photoViewerExport"', body)
        self.assertIn("onclick=\"exportViewerPhoto(${d.id})\"", body)
        self.assertIn('">📤</button>', body)
        self.assertIn('aria-label="스마트폰으로 내보내기"', body)
        self.assertNotIn("photo-viewer-pill", TEMPLATE)
        # 텔레그램 보내기는 ✈️ 아이콘 + 별도 이름표로 내보내기와 구분합니다
        self.assertIn('id="photoViewerShare"', body)
        self.assertIn("aria-label=\"텔레그램으로 보내기\"", body)
        self.assertIn(">✈️</button>", body)
        # 다운로드·내보내기는 민감·숨김 버튼 구역(관리자 전용 상태 토글) 바깥, 누구나 쓰는 버튼입니다
        admin_vote = body[body.index("const adminVoteBtns"):body.index("const adminBtns")]
        self.assertNotIn("photoViewerDownload", admin_vote)
        self.assertNotIn("photoViewerExport", admin_vote)
        # 다운로드 버튼은 민감 사진에도 숨기지 않습니다 (볼 수 있는 사진이면 내려받기 가능)
        self.assertIn("${downloadBtn}${exportBtn}", body)

    def test_viewer_download_button_disabled_when_original_missing(self):
        """원본 매체가 연결되어 있지 않거나 파일이 없으면(Disconnected) ⬇️ 버튼을 비활성화하고 안내 툴팁을 보여 줍니다."""
        body = _fn("openPhotoViewer")
        self.assertIn("const canDownload = d.has_live_file != null ? !!d.has_live_file : (d.files || []).some((f) => !f.missing);", body)
        self.assertIn("const downloadBtn = canDownload", body)
        disabled_at = body.index('disabled aria-disabled="true"')
        self.assertIn('id="photoViewerDownload" disabled aria-disabled="true"', body)
        self.assertIn('원본 파일이 연결되어 있지 않아 내려받을 수 없습니다', body[disabled_at:disabled_at + 400])
        self.assertNotIn('onclick="downloadViewerPhoto', body[disabled_at:disabled_at + 400])   # 비활성 버튼에는 클릭 핸들러가 없습니다
        # 활성 버튼 툴팁은 '원본 파일 다운로드' 로 명확히
        self.assertIn('data-tip="⬇️ 원본 파일 다운로드"', body)

    def test_selection_bar_has_download_and_export_before_admin_actions(self):
        bulk = TEMPLATE[TEMPLATE.index('id="photoSelBar"'):TEMPLATE.index('id="photoViewer"')]
        self.assertIn('id="photoSelDownload"', bulk)
        self.assertIn("onclick=\"downloadSelectedPhotos()\"", bulk)
        self.assertIn("⬇️ 다운로드", bulk)
        self.assertIn('id="photoSelExport"', bulk)
        self.assertIn("onclick=\"exportSelectedPhotos()\"", bulk)
        self.assertIn("📤 내보내기", bulk)
        self.assertIn('style="display:none;"', bulk)   # 공유 시트를 지원하는 기기에서만 보이게 JS 가 토글
        self.assertLess(bulk.index('id="photoSelDownload"'), bulk.index("photoSelAdmin"))
        self.assertLess(bulk.index('id="photoSelExport"'), bulk.index("photoSelAdmin"))
        # 관리자용 텔레그램 보내기는 그대로 관리자 구역 안에 있습니다
        admin = bulk[bulk.index("photoSelAdmin"):]
        self.assertIn("shareSelectedPhotos()", admin)
        self.assertIn("✈️ 텔레그램", admin)

    def test_update_photo_sel_bar_toggles_export_visibility(self):
        body = _fn("updatePhotoSelBar")
        self.assertIn("photoSelExport", body)
        self.assertIn("photoShareFilesSupported()", body)

    def test_context_menu_offers_download_for_everyone(self):
        body = _fn("onPhotoContextMenu")
        self.assertIn("run: () => downloadPhotos(ids)", body)
        self.assertIn("run: () => exportPhotos(ids)", body)
        self.assertIn("photoShareFilesSupported()", body)

    def test_js_download_single_and_zip_paths(self):
        body = _fn("downloadPhotos")
        self.assertIn("/api/photos/${ids[0]}/download${sens}", body)
        self.assertIn("method: 'HEAD'", body)   # 받을 수 있는지 먼저 확인 → 404 면 알림
        self.assertIn("/api/photos/download-zip${sens}", body)
        self.assertIn("method: 'POST'", body)
        self.assertIn("JSON.stringify({ ids })", body)
        self.assertIn("ids.length === 1", body)
        self.assertIn("ids.length > 50", body)
        self.assertIn("btn.disabled = true", body)
        self.assertIn("btn.disabled = false", body)
        self.assertIn("showPhotoToast(", body)
        self.assertIn("photoFilenameFromDisposition(resp.headers.get('Content-Disposition')", body)

    def test_js_export_uses_share_sheet_and_ignores_abort(self):
        body = _fn("exportPhotos")
        self.assertIn("navigator.canShare({ files })", body)
        self.assertIn("navigator.share({ files })", body)
        self.assertIn("new File([blob], name", body)
        self.assertIn("PHOTO_SHARE_FILE_MAX", body)
        self.assertIn("e.name === 'AbortError'", body)
        abort_at = body.index("e.name === 'AbortError'")
        self.assertIn("return;", body[abort_at:abort_at + 120])   # 취소는 조용히 무시
        # 미지원·실패는 다운로드로 안내합니다
        self.assertIn("이 브라우저는 스마트폰 공유 시트 내보내기를 지원하지 않습니다.", body)
        self.assertIn("⬇️ 다운로드로 받아 주세요.", body)
        self.assertIn("photoDownloadUrl(id)", body)
        self.assertGreaterEqual(body.count("⬇️ 다운로드로 받아 주세요."), 3)
        self.assertIn("스마트폰 공유 시트는 한 번에 ${PHOTO_SHARE_FILE_MAX}장까지", body)

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_share_support_detection(self):
        ctx = quickjs.Context()
        ctx.eval(_fn("photoTouchCapable"))
        ctx.eval(_fn("photoShareFilesSupported"))
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))   # navigator 없음
        ctx.eval("""
          var File = function (parts, name, opts) { this.parts = parts; this.name = name; this.type = (opts || {}).type || ''; };
          var window = { matchMedia: function () { return { matches: false }; } };
          var navigator = {
            share: function () {}, canShare: function (data) { return !!(data && data.files && data.files.length); },
            userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1'
          };
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))   # iPhone Safari
        ctx.eval("navigator.canShare = function () { return false; };")
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))
        ctx.eval("navigator.canShare = function () { throw new Error('no'); };")
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))
        ctx.eval("navigator.share = null;")
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_share_support_detection_mobile_or_touch_only(self):
        """PC 브라우저(Windows 11 Chrome/Edge · macOS Safari)는 canShare 가 true 여도 false → 📤 내보내기 버튼 숨김."""
        ctx = quickjs.Context()
        ctx.eval(_fn("photoTouchCapable"))
        ctx.eval(_fn("photoShareFilesSupported"))
        ctx.eval("""
          var File = function (parts, name, opts) { this.parts = parts; this.name = name; this.type = (opts || {}).type || ''; };
          var window = { matchMedia: function () { return { matches: false }; } };   // hover: hover, pointer: fine
          var navigator = {
            share: function () {}, canShare: function (data) { return !!(data && data.files && data.files.length); },
            userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0',
            userAgentData: { mobile: false }
          };
        """)
        # Windows 11 데스크톱 Edge/Chrome
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))
        # macOS 데스크톱 Safari (userAgentData 없음)
        ctx.eval("""
          delete navigator.userAgentData;
          navigator.userAgent = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15';
        """)
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))
        # Android Chrome — userAgentData.mobile === true + 모바일 UA
        ctx.eval("""
          navigator.userAgent = 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36';
          navigator.userAgentData = { mobile: true };
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))
        # userAgentData.mobile === true 이면 UA 문자열과 무관하게 표시
        ctx.eval("""
          navigator.userAgent = 'CustomBrowser/1.0';
          navigator.userAgentData = { mobile: true };
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))
        # 모바일 UA 정규식 (Android · iPhone · iPad · iPod)
        ctx.eval("""
          delete navigator.userAgentData;
          navigator.userAgent = 'Mozilla/5.0 (Linux; Android 14; SM-S918N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36';
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))
        ctx.eval("""
          navigator.userAgent = 'Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1';
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))
        # 터치 기기((hover: none), (pointer: coarse)) — iPadOS 데스크톱 모드 UA 에서도 표시
        ctx.eval("""
          window.matchMedia = function () { return { matches: true }; };
          navigator.userAgent = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15';
        """)
        self.assertTrue(ctx.eval("photoShareFilesSupported()"))
        # 터치 기기라도 canShare 가 false 면 숨김
        ctx.eval("navigator.canShare = function () { return false; };")
        self.assertFalse(ctx.eval("photoShareFilesSupported()"))

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_filename_from_content_disposition(self):
        ctx = quickjs.Context()
        ctx.eval(_fn("photoFilenameFromDisposition"))
        h = "attachment; filename=\"photo.JPG\"; filename*=UTF-8''%EC%82%AC%EC%A7%84%20%281%29.JPG"
        self.assertEqual(ctx.eval(f"photoFilenameFromDisposition({h!r}, 'fallback.jpg')"), "사진 (1).JPG")
        self.assertEqual(ctx.eval("photoFilenameFromDisposition('attachment; filename=\"IMG_1.jpg\"', 'x')"), "IMG_1.jpg")
        self.assertEqual(ctx.eval("photoFilenameFromDisposition(null, 'photos-2.zip')"), "photos-2.zip")
        self.assertEqual(ctx.eval("photoFilenameFromDisposition('attachment; filename=\"\"', 'x.jpg')"), "x.jpg")


if __name__ == "__main__":
    unittest.main()
