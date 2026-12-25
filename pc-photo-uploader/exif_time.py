# -*- coding: utf-8 -*-
"""사진 파일의 EXIF 촬영일 추출 — Python 표준 라이브러리만 씁니다 (Pillow 불필요).

업로드 헤더 `X-Created-At` 에 파일 수정시각(mtime) 대신 **EXIF 촬영일**을 보내기 위한 가벼운
헤더 파서입니다. 외장하드의 옛날 사진은 수정시각이 복사·정리한 날짜(예: 2023-03)로 바뀌어 있어도
EXIF 에는 실제로 찍은 날짜(예: 2008~2010)가 남아 있습니다.

읽는 순서 (EXIF 표준, 앞의 것을 우선):
  1) DateTimeOriginal  (0x9003, Exif SubIFD) — 카메라가 사진을 찍은 시각
  2) DateTimeDigitized (0x9004, Exif SubIFD) — 디지털로 저장한 시각
  3) DateTime          (0x0132, IFD0)        — 파일이 바뀐 시각일 수 있어 마지막 순위

시각 옆에 OffsetTimeOriginal(0x9011) / OffsetTimeDigitized(0x9012) / OffsetTime(0x9010) 오프셋이
있으면 그대로 쓰고, 없으면 이 PC 의 현지 시각으로 해석합니다.

`0000:00:00 00:00:00` · 빈 값 · 비정상 연도(1900 이전 · 현재보다 미래) · 파싱 실패 · 깨진 파일 ·
지원하지 않는 형식은 모두 무시하고, 호출 쪽(`created_at_iso`)이 기존처럼 파일 수정시각(mtime)으로
넘어갑니다.

지원 컨테이너: JPEG(APP1 Exif) · TIFF(II/MM) · PNG(eXIf) · WebP(EXIF). HEIC 등 나머지는 mtime fallback.
"""

from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---- EXIF 태그 ----
TAG_DATETIME = 0x0132             # IFD0 DateTime
TAG_EXIF_IFD = 0x8769             # IFD0 → Exif SubIFD 포인터
TAG_DATETIME_ORIGINAL = 0x9003    # Exif SubIFD DateTimeOriginal (촬영 시각 — 최우선)
TAG_DATETIME_DIGITIZED = 0x9004   # Exif SubIFD DateTimeDigitized
TAG_OFFSET_TIME = 0x9010          # OffsetTime (DateTime 용)
TAG_OFFSET_TIME_ORIGINAL = 0x9011  # OffsetTimeOriginal (DateTimeOriginal 용)
TAG_OFFSET_TIME_DIGITIZED = 0x9012  # OffsetTimeDigitized (DateTimeDigitized 용)

# (날짜 태그, 오프셋 태그) — 우선순위 순서
_DATE_TAGS = (
    (TAG_DATETIME_ORIGINAL, TAG_OFFSET_TIME_ORIGINAL),
    (TAG_DATETIME_DIGITIZED, TAG_OFFSET_TIME_DIGITIZED),
    (TAG_DATETIME, TAG_OFFSET_TIME),
)

# TIFF 필드 타입별 값 1개 크기(바이트)
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
_TYPE_ASCII = 2
_TYPE_SHORT = 3
_TYPE_LONG = 4
_TYPE_IFD = 13

_MAX_IFD_ENTRIES = 512          # 비정상 파일이 과대 할당·무한 루프를 일으키지 않게
_MAX_TAG_CHARS = 64             # 날짜 문자열은 20자(널 포함) — 넉넉히 제한
MAX_READ_BYTES = 512 * 1024     # EXIF APP1 은 최대 64KB. 헤더 앞부분만 넉넉히 읽습니다
MIN_YEAR = 1900                 # 이보다 오래된 연도는 카메라 시계 초기화 등 비정상 값으로 봅니다
MAX_FUTURE_SKEW = timedelta(days=1)   # 시계가 조금 빠른 카메라는 허용, 그보다 먼 미래는 비정상


# ------------------------------------------------------------------ 날짜 문자열 파싱
def _clean_text(value) -> str:
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).split(b"\x00", 1)[0].decode("ascii", "ignore")
    return str(value or "").replace("\x00", "").strip()


def _parse_offset(value) -> timezone | None:
    """'+09:00' · '-0500' → timezone. 비었거나 형식이 이상하면 None."""
    text = _clean_text(value)
    if len(text) >= 6 and text[0] in "+-" and text[3] == ":":
        text = text[:3] + text[4:6]
    if len(text) != 5 or text[0] not in "+-" or not text[1:].isdigit():
        return None
    hours, minutes = int(text[1:3]), int(text[3:5])
    if hours > 23 or minutes > 59:
        return None
    sign = 1 if text[0] == "+" else -1
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_exif_datetime(value, offset=None, *, now=None) -> datetime | None:
    """EXIF 날짜 문자열('YYYY:MM:DD HH:MM:SS')을 datetime 으로.

    `0000:00:00 00:00:00` · 빈 값 · 1900년 이전 · 현재보다 하루 넘게 미래 · 파싱 실패는 None.
    오프셋(+09:00)이 있으면 timezone 을 붙이고, 없으면 naive datetime(현지 시각으로 해석)을 돌려줍니다.
    """
    text = _clean_text(value)
    if not text or text.startswith("0000"):
        return None
    try:
        dt = datetime.strptime(text[:19], "%Y:%m:%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    current = now or datetime.now()
    if dt.year < MIN_YEAR or dt > current + MAX_FUTURE_SKEW:
        return None
    tz = _parse_offset(offset)
    if tz is not None:
        dt = dt.replace(tzinfo=tz)
    return dt


# ------------------------------------------------------------------ TIFF(EXIF) 읽기
def _parse_ifd(tiff: bytes, offset: int, endian: str) -> dict:
    """IFD 하나 → {tag: (type, count, value_offset, nbytes)}. 경계를 벗어나면 그만 읽습니다."""
    if offset < 8 or offset + 2 > len(tiff):
        return {}
    (count,) = struct.unpack_from(endian + "H", tiff, offset)
    count = min(count, _MAX_IFD_ENTRIES)
    entries = {}
    pos = offset + 2
    for _ in range(count):
        if pos + 12 > len(tiff):
            break
        tag, typ, cnt = struct.unpack_from(endian + "HHI", tiff, pos)
        size = _TYPE_SIZES.get(typ)
        if size and cnt <= (1 << 20):
            nbytes = size * cnt
            if nbytes <= 4:
                value_off = pos + 8
            else:
                (value_off,) = struct.unpack_from(endian + "I", tiff, pos + 8)
            entries[tag] = (typ, cnt, value_off, nbytes)
        pos += 12
    return entries


def _ascii_value(tiff: bytes, entry) -> str | None:
    if not entry:
        return None
    typ, cnt, off, nbytes = entry
    if typ != _TYPE_ASCII or cnt <= 0 or off < 0:
        return None
    end = min(off + nbytes, len(tiff), off + _MAX_TAG_CHARS)
    if off >= len(tiff) or end <= off:
        return None
    raw = tiff[off:end]
    return raw.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()


def _int_value(tiff: bytes, entry, endian: str) -> int | None:
    if not entry:
        return None
    typ, cnt, off, nbytes = entry
    if cnt < 1 or off < 0:
        return None
    try:
        if typ in (_TYPE_LONG, _TYPE_IFD) and off + 4 <= len(tiff):
            return struct.unpack_from(endian + "I", tiff, off)[0]
        if typ == _TYPE_SHORT and off + 2 <= len(tiff):
            return struct.unpack_from(endian + "H", tiff, off)[0]
    except struct.error:
        return None
    return None


def _read_tiff_tags(tiff: bytes) -> dict:
    """TIFF 블록 → {tag: 문자열/정수}. 깨진 파일이면 빈 dict."""
    if len(tiff) < 8:
        return {}
    order = tiff[:2]
    if order == b"II":
        endian = "<"
    elif order == b"MM":
        endian = ">"
    else:
        return {}
    try:
        magic = struct.unpack_from(endian + "H", tiff, 2)[0]
        ifd0_offset = struct.unpack_from(endian + "I", tiff, 4)[0]
    except struct.error:
        return {}
    if magic != 42:
        return {}
    ifd0 = _parse_ifd(tiff, ifd0_offset, endian)
    if not ifd0:
        return {}

    tags = {}
    for tag in (TAG_DATETIME, TAG_OFFSET_TIME):
        text = _ascii_value(tiff, ifd0.get(tag))
        if text:
            tags[tag] = text

    # Exif SubIFD (0x8769 포인터)
    exif_offset = _int_value(tiff, ifd0.get(TAG_EXIF_IFD), endian)
    if exif_offset:
        exif_ifd = _parse_ifd(tiff, exif_offset, endian)
        for tag in (TAG_DATETIME_ORIGINAL, TAG_DATETIME_DIGITIZED,
                    TAG_OFFSET_TIME_ORIGINAL, TAG_OFFSET_TIME_DIGITIZED):
            text = _ascii_value(tiff, exif_ifd.get(tag))
            if text:
                tags[tag] = text
    return tags


# ------------------------------------------------------------------ 컨테이너별 EXIF 블록 찾기
def _jpeg_exif(data: bytes) -> bytes | None:
    """JPEG 의 APP1 'Exif\\0\\0' 세그먼트 → TIFF 블록."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    pos, n = 2, len(data)
    while pos + 2 <= n:
        if data[pos] != 0xFF:
            return None                       # 마커 구조가 깨짐
        while pos < n and data[pos] == 0xFF:  # FF 채움 바이트
            pos += 1
        if pos >= n:
            return None
        marker = data[pos]
        pos += 1
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            continue                          # 길이 없는 독립 마커
        if marker in (0xD9, 0xDA):
            return None                       # EOI · SOS(이미지 데이터 시작) — EXIF 없음
        if pos + 2 > n:
            return None
        (length,) = struct.unpack_from(">H", data, pos)
        if length < 2 or pos + length > n:
            return None
        if marker == 0xE1:
            payload = data[pos + 2:pos + length]
            if payload.startswith(b"Exif\x00\x00"):
                return payload[6:]
        pos += length
    return None


def _png_exif(data: bytes) -> bytes | None:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos, n = 8, len(data)
    while pos + 8 <= n:
        (length,) = struct.unpack_from(">I", data, pos)
        ctype = data[pos + 4:pos + 8]
        start, end = pos + 8, pos + 8 + length
        if end > n:
            return None
        if ctype == b"eXIf":
            chunk = data[start:end]
            return chunk[6:] if chunk.startswith(b"Exif\x00\x00") else chunk
        if ctype == b"IEND":
            return None
        pos = end + 4
    return None


def _webp_exif(data: bytes) -> bytes | None:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    pos, n = 12, len(data)
    while pos + 8 <= n:
        fourcc = data[pos:pos + 4]
        (length,) = struct.unpack_from("<I", data, pos + 4)
        start, end = pos + 8, pos + 8 + length
        if end > n:
            return None
        if fourcc == b"EXIF":
            chunk = data[start:end]
            return chunk[6:] if chunk.startswith(b"Exif\x00\x00") else chunk
        pos = end + (length & 1)              # RIFF 청크는 2바이트 정렬
    return None


def _exif_tiff_block(data: bytes) -> bytes | None:
    """파일 앞부분 → TIFF(EXIF) 블록. 지원하지 않는 형식이면 None."""
    if data[:2] == b"\xff\xd8":
        return _jpeg_exif(data)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _png_exif(data)
    if data[:4] == b"RIFF":
        return _webp_exif(data)
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return data                           # TIFF 파일 자체
    return None


# ------------------------------------------------------------------ 공개 함수
def exif_datetime_from_bytes(data: bytes, *, now=None) -> datetime | None:
    """파일 앞부분 바이트에서 EXIF 촬영일을 읽습니다. 없거나 비정상이면 None."""
    if not data:
        return None
    tiff = _exif_tiff_block(data)
    if not tiff:
        return None
    tags = _read_tiff_tags(tiff)
    if not tags:
        return None
    for date_tag, offset_tag in _DATE_TAGS:
        value = tags.get(date_tag)
        if not value:
            continue
        dt = parse_exif_datetime(value, tags.get(offset_tag), now=now)
        if dt is not None:
            return dt
    return None


def exif_datetime(path, *, now=None) -> datetime | None:
    """파일의 EXIF 촬영일. 헤더 앞부분만 읽으므로 작은 파일도 빠릅니다.

    오프셋 태그가 있으면 aware datetime, 없으면 naive datetime(현지 시각으로 해석).
    읽지 못하거나 EXIF 가 없으면 None.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_READ_BYTES)
    except (OSError, ValueError, TypeError):
        return None
    return exif_datetime_from_bytes(data, now=now)


def created_at_iso(path, mtime=None, *, fallback_mtime: bool = True, now=None) -> str | None:
    """업로드 헤더 `X-Created-At` 값 (ISO 8601, 초 단위).

    EXIF 촬영일이 있으면 그것을 우선 쓰고, 없거나 비정상이면 기존처럼 mtime 으로 넘어갑니다.
    오프셋이 없는 EXIF 시각은 이 PC 의 현지 시각(예: +09:00)으로 붙여 보냅니다.
    """
    dt = exif_datetime(path, now=now)
    if dt is not None:
        if dt.tzinfo is None:
            dt = dt.astimezone()              # naive → 이 PC 의 현지 timezone
        return dt.isoformat(timespec="seconds")
    if fallback_mtime and mtime is not None:
        try:
            value = float(mtime)
            if value > 0:
                return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError, TypeError):
            return None
    return None


__all__ = [
    "exif_datetime",
    "exif_datetime_from_bytes",
    "parse_exif_datetime",
    "created_at_iso",
    "MAX_READ_BYTES",
]
