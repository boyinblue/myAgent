# -*- coding: utf-8 -*-
"""사진 미리보기 도우미 — Pillow 로 정방향 썸네일을 만듭니다 (tkinter 없이 시험 가능한 순수 로직).

GUI(gui.py)는 백그라운드 스레드에서 build_preview() 를 부르고, PreviewToken(세대 번호)으로
방향키를 빠르게 훑을 때 늦게 끝난 이전 요청의 결과를 버립니다(v1.1.8).

  - 이미지: Image.open → ImageOps.exif_transpose(정방향) → thumbnail((260, 260))
  - PSD(.psd): Pillow 로 합성 이미지를 읽어 썸네일을 만들고, CMYK·LAB 등은 RGB 로 바꿔 표시 · 못 읽으면 안내 문구로 폴백
  - HEIC/HEIF: pillow_heif 가 설치돼 있을 때만 표시, 없으면 친절한 안내 문구
  - 동영상/RAW: 이미지로 열지 않고 안내 문구
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

# myAgent 사진 인덱서(scanner.MEDIA_EXTENSIONS)와 같은 구분
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".jfif", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".psd"})
HEIF_EXTENSIONS = frozenset({".heic", ".heif"})
VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm",
})
RAW_EXTENSIONS = frozenset({".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2"})

THUMB_SIZE = (260, 260)

KIND_EMPTY = "empty"
KIND_IMAGE = "image"
KIND_VIDEO = "video"
KIND_UNSUPPORTED = "unsupported"
KIND_MISSING = "missing"
KIND_ERROR = "error"

MSG_EMPTY = "행을 선택하면 여기에 미리보기가 표시됩니다"
MSG_VIDEO = "동영상 파일 — 더블클릭으로 재생"
MSG_UNSUPPORTED = "미리보기 미지원 (더블클릭으로 열기)"
MSG_MISSING = "파일이 없습니다"
MSG_ERROR = "미리보기를 불러오지 못했습니다 (더블클릭으로 열기)"

try:   # Pillow — 빌드된 exe 에는 번들됩니다. 소스 실행 환경에 없으면 안내 문구로 대체
    from PIL import Image, ImageOps
    PIL_AVAILABLE = True
except Exception:   # noqa: BLE001 — Pillow 가 없어도 앱은 정상 동작
    Image = None
    ImageOps = None
    PIL_AVAILABLE = False

HEIF_AVAILABLE = False
if PIL_AVAILABLE:
    try:
        import pillow_heif   # noqa: F401 — import 시 Image.open 이 HEIC/HEIF 를 알게 됩니다
        try:
            pillow_heif.register_heif_opener()
        except Exception:   # noqa: BLE001
            pass
        HEIF_AVAILABLE = True
    except Exception:   # noqa: BLE001 — 없으면 HEIC 는 '미리보기 미지원' 안내
        HEIF_AVAILABLE = False


@dataclass
class PreviewResult:
    """미리보기 한 건의 결과 — kind 로 화면 표시 방법을 고릅니다."""

    kind: str = KIND_EMPTY
    message: str = ""
    image: object = None      # PIL.Image (이미 정방향 · thumbnail 된 RGB/RGBA 썸네일)
    width: int = 0            # 원본 해상도 (EXIF 회전 반영 후)
    height: int = 0


class PreviewToken:
    """세대 번호(generation token) — 백그라운드 스레드가 늦게 끝나도 최신 요청만 화면에 반영합니다."""

    def __init__(self):
        self._lock = threading.Lock()
        self._value = 0

    def next(self) -> int:
        with self._lock:
            self._value += 1
            return self._value

    def current(self) -> int:
        with self._lock:
            return self._value

    def is_current(self, token) -> bool:
        try:
            value = int(token)
        except (TypeError, ValueError):
            return False
        with self._lock:
            return value == self._value


def classify_file(path) -> str:
    """확장자로 파일 종류를 구분: image · heif · video · raw · other."""
    ext = Path(str(path)).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in HEIF_EXTENSIONS:
        return "heif"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in RAW_EXTENSIONS:
        return "raw"
    return "other"


def _to_display_mode(img):
    """tkinter PhotoImage 가 다룰 수 있는 RGB/RGBA 로 맞춥니다 (팔레트·CMYK·1비트 등)."""
    if img.mode in ("RGB", "RGBA"):
        return img
    if img.mode == "P" and "transparency" in getattr(img, "info", {}):
        return img.convert("RGBA")
    if img.mode in ("LA", "PA"):
        return img.convert("RGBA")
    if img.mode == "L":
        return img.convert("RGB")
    if img.mode in ("I;16", "I;16B", "I;16L", "I", "F"):
        return img.convert("RGB")
    return img.convert("RGBA" if "A" in img.getbands() else "RGB")


def build_preview(path, max_size=THUMB_SIZE) -> PreviewResult:
    """path 의 미리보기를 만듭니다 — I/O·디코드만 하고 Tk 위젯은 건드리지 않습니다 (워커 스레드용)."""
    target = Path(str(path))
    try:
        exists = target.is_file()
    except OSError:
        exists = False
    if not exists:
        return PreviewResult(KIND_MISSING, MSG_MISSING)

    kind = classify_file(target)
    if kind == "video":
        return PreviewResult(KIND_VIDEO, MSG_VIDEO)
    if kind == "raw":
        return PreviewResult(KIND_UNSUPPORTED, MSG_UNSUPPORTED)
    if kind == "heif":
        if not PIL_AVAILABLE or not HEIF_AVAILABLE:
            return PreviewResult(KIND_UNSUPPORTED, MSG_UNSUPPORTED)
    elif kind != "image":
        return PreviewResult(KIND_UNSUPPORTED, MSG_UNSUPPORTED)
    if not PIL_AVAILABLE:
        return PreviewResult(KIND_UNSUPPORTED, MSG_UNSUPPORTED)

    try:
        with Image.open(target) as raw:
            raw.load()
            # .psd 합성 이미지(CMYK·LAB·팔레트 등)는 RGB 로 바꿔야 미리보기·썸네일이 안전합니다 (LAB 은 변환 미지원)
            is_psd = str(getattr(raw, "format", "") or "").upper() == "PSD"
            base = raw.convert("RGB") if ((is_psd and raw.mode != "RGB") or raw.mode in ("CMYK", "LAB")) else raw
            oriented = ImageOps.exif_transpose(base) or base
            width, height = oriented.size
            display = _to_display_mode(oriented)
            if display is oriented:
                display = oriented.copy()
            display.thumbnail((int(max_size[0]), int(max_size[1])))
            return PreviewResult(KIND_IMAGE, "", display, int(width), int(height))
    except Exception:   # noqa: BLE001 — 손상·미지원 파일은 안내 문구로 폴백
        return PreviewResult(KIND_ERROR, MSG_ERROR)


def describe(path, result=None, *, name=None, size_text="", date_text="") -> str:
    """미리보기 패널 아래 정보 문구: 파일명 · 해상도 · 용량 · 날짜 · 경로."""
    lines = [name or Path(str(path)).name or str(path)]
    if result is not None and result.kind == KIND_IMAGE and result.width and result.height:
        lines.append(f"{result.width}×{result.height}")
    if size_text:
        lines.append(f"용량 {size_text}")
    if date_text:
        lines.append(f"수정 {date_text}")
    lines.append(str(path))
    return "\n".join(lines)
