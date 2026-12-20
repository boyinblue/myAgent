#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""📷 사진 상세보기 카메라 이름 클릭 → 그 카메라로 찍은 사진 보기 회귀 테스트

- 뷰어 메타 정보의 '카메라' 줄은 camera_model 이 있을 때만 클릭 가능한 버튼(.photo-camera-link,
  title="이 카메라로 찍은 사진 보기")이고 openPhotoCamera(this.dataset.camera) 를 부릅니다.
- openPhotoCamera(camera): 뷰어 닫기 → 사진 탭 전환 필터 초기화 → #photoCamera 에서 그 camera_model 선택
  (옵션에 없으면 옵션을 추가한 뒤 선택) → setPhotoMode('all', true) 로 목록을 다시 불러옵니다.
- #photoCamera 옵션 value 는 서버 facets 의 camera_model(또는 'none')과 같은 형식입니다 (/api/photos?camera=).

실행: cd web-dashboard && python3 -m unittest discover -s tests -v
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


class PhotoCameraFilterTemplateTest(unittest.TestCase):
    def test_viewer_camera_row_and_helper_wired(self):
        for needle in ("photo-camera-link", "openPhotoCamera(this.dataset.camera)",
                       'title="이 카메라로 찍은 사진 보기"', "function openPhotoCamera(camera)",
                       "data-camera=\"${escapeHtml(d.camera_model)}\"",
                       "const cameraRow = cameraText",
                       "${row('형식', d.format)}${cameraRow}${row('렌즈', d.lens_model)}",
                       "sel.insertAdjacentHTML('beforeend', `<option value=\"${escapeHtml(cam)}\">${escapeHtml(cam)}</option>`)",
                       ".photo-viewer-info button.photo-camera-link:hover",
                       "setPhotoMode('all', true);"):
            self.assertIn(needle, TEMPLATE, f"템플릿에 {needle!r} 가 없습니다")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_camera_row_renders_button_only_with_camera_model(self):
        body = _fn("openPhotoViewer")
        start = body.index("const hasFile = d.files.some")
        end = body.index("const adminVoteBtns")
        snippet = "function renderCam(d) {\n" + body[start:end] + "\n      return cameraRow;\n    }"
        ctx = quickjs.Context()
        ctx.eval("var escapeHtml = function (s) { return String(s == null ? '' : s).replace(/[&<>\"']/g, "
                 "function (c) { return ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'})[c]; }); };")
        ctx.eval(snippet)
        html = ctx.eval("renderCam({files: [], camera_make: 'Apple', camera_model: 'iPhone 15 Pro'})")
        self.assertIn("<dt>카메라</dt>", html)
        self.assertIn("photo-camera-link", html)
        self.assertIn('data-camera="iPhone 15 Pro"', html)
        self.assertIn("openPhotoCamera(this.dataset.camera)", html)
        self.assertIn('title="이 카메라로 찍은 사진 보기"', html)
        self.assertIn(">Apple iPhone 15 Pro</button>", html)
        model_only = ctx.eval("renderCam({files: [], camera_model: 'Canon EOS R6'})")
        self.assertIn('data-camera="Canon EOS R6"', model_only)
        self.assertIn(">Canon EOS R6</button>", model_only)
        # 모델이 없으면 링크 없이 글자만 (카메라 정보가 아예 없으면 줄 자체가 없음)
        make_only = ctx.eval("renderCam({files: [], camera_make: 'Apple', camera_model: null})")
        self.assertIn("<dt>카메라</dt><dd>Apple</dd>", make_only)
        self.assertNotIn("photo-camera-link", make_only)
        self.assertEqual(ctx.eval("renderCam({files: [], camera_make: null, camera_model: null})"), "")

    @unittest.skipUnless(quickjs is not None, "quickjs 없음")
    def test_js_open_photo_camera_selects_or_adds_option_and_reloads(self):
        ctx = quickjs.Context()
        ctx.eval("""
          var escapeHtml = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return c; }); };
          var __calls = [];
          var __sel = {
            value: '',
            options: [{ value: '' }, { value: 'Canon EOS R6' }],
            inserted: [],
            insertAdjacentHTML: function (pos, html) {
              this.inserted.push(html);
              var m = html.match(/value="([^"]*)"/);
              if (m) this.options.push({ value: m[1] });
            },
          };
          var document = { getElementById: function (id) { return id === 'photoCamera' ? __sel : null; } };
          function closePhotoViewer() { __calls.push('close'); }
          function resetPhotoFilterInputs() { __calls.push('reset'); }
          function onPhotoYearChange(r) { __calls.push('year:' + r); }
          function setPhotoMode(m, k) { __calls.push('mode:' + m + ':' + k); }
        """)
        ctx.eval(_fn("openPhotoCamera"))
        # 이미 옵션에 있는 카메라: 옵션 추가 없이 선택 + 목록 다시 부르기
        ctx.eval("__calls = []; __sel.value = ''; openPhotoCamera('Canon EOS R6');")
        self.assertEqual(ctx.eval("__sel.value"), "Canon EOS R6")
        self.assertEqual(ctx.eval("__sel.inserted.length"), 0)
        self.assertEqual(ctx.eval("__calls.join(',')"), "close,reset,year:false,mode:all:true")
        # 옵션에 없는 카메라: 옵션을 추가한 뒤 선택
        ctx.eval("__calls = []; __sel.value = ''; openPhotoCamera('iPhone 15 Pro');")
        self.assertEqual(ctx.eval("__sel.value"), "iPhone 15 Pro")
        self.assertEqual(ctx.eval("__sel.inserted.length"), 1)
        self.assertIn('value="iPhone 15 Pro"', ctx.eval("__sel.inserted[0]"))
        self.assertEqual(ctx.eval("__calls.join(',')"), "close,reset,year:false,mode:all:true")
        # 빈 값은 아무것도 하지 않음
        ctx.eval("__calls = []; openPhotoCamera(''); openPhotoCamera(null);")
        self.assertEqual(ctx.eval("__calls.length"), 0)


if __name__ == "__main__":
    unittest.main()
